"""faststart-bench CLI: argparse, main flow, and the ``--run-trial`` dispatch.

The heavy lifting lives in sibling modules: :mod:`preflight` (provider
construction + capability checks), :mod:`runner` (plan estimation, per-trial
dispatch, run-root artifacts) and :mod:`child` (the per-trial subprocess
entry). ``--dry-run`` / ``--estimate`` print a human-readable plan table and
never construct a provider.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

# Registers workflow_type="faststart" in the kernel registry (idempotent) so
# KernelConfig accepts the label and provider managers stop borrowing
# "coding" -- see bench_core/faststart/workflow.py.
import bench_core.faststart.workflow  # noqa: F401
from bench_core.faststart import child, runner
from bench_core.faststart.config import _boot_spec, expand_plan, load_suite, validate_suite
from bench_core.faststart.model import OPERATIONS, Warmup
from bench_core.faststart.preflight import (
    _build_provider,
    _capability_matrix,
    _preflight_boot,
    _preflight_semantics,
    _provider_class,
)
from bench_core.utils import _atomic_write_text, setup_logging

logger = logging.getLogger(__name__)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="faststart-bench")
    p.add_argument("--suite", help="suite YAML (required unless --run-trial)")
    p.add_argument("--provider", help="override the suite's provider (roster name)")
    p.add_argument("--operations", help="comma list filter, e.g. create,restore")
    p.add_argument("--concurrency", help="comma list filter over concurrency points")
    p.add_argument("--repeats", type=int, help="override every operation's repeats")
    p.add_argument("--isolation", choices=["auto", "process", "inprocess"], default=None)
    p.add_argument("--output-root", default=None, help="run output directory")
    p.add_argument("--verify-stateful", action="store_true", help="bump stateful ops' verify default to sample")
    p.add_argument("--dangerous-cleanup-all", action="store_true", help="global cleanup_existing() after the suite")
    p.add_argument("--strict", action="store_true", help="fail on unsupported operations / boot fields")
    p.add_argument("--estimate", action="store_true", help="print plan size / live peak / requests; no provider calls")
    p.add_argument("--max-live", type=int, default=None, help="fail when the estimated live peak exceeds N")
    p.add_argument(
        "--cooldown-sec", type=float, default=None, help="calm-down between trials (overrides the suite's cooldown_sec)"
    )
    p.add_argument(
        "--warmup",
        type=int,
        default=None,
        metavar="N",
        help="override warmup.requests (same-op per-trial warm-up; 0 disables)",
    )
    p.add_argument("--no-warmup", action="store_true", help="disable the suite's per-trial warm-up")
    p.add_argument("--dry-run", action="store_true", help="validate + plan + preflight only; no provider calls")
    p.add_argument("--run-trial", help="INTERNAL: run one resolved trial JSON as a child process")
    p.add_argument("--no-vm-monitor", action="store_true", help="reserved for the P5 host-monitor bracket")
    p.add_argument("--log-level", default="info", choices=["debug", "info", "warning"])
    return p


def _csv_list(value: str | None) -> list[str] | None:
    return [x.strip() for x in value.split(",") if x.strip()] if value else None


def _int_list(value: str | None) -> list[int] | None:
    vals = _csv_list(value)
    return [int(v) for v in vals] if vals else None


def _plan_json(plan) -> str:
    """plan.json body: dataclasses.asdict recurses into Timeouts/Readiness/
    Verification; enums serialize to their values (stable schema)."""
    import dataclasses
    from enum import Enum

    def _default(obj):
        if isinstance(obj, Enum):
            return obj.value
        return str(obj)

    return json.dumps([dataclasses.asdict(trial) for trial in plan], indent=2, default=_default)


def _plan_report(suite, plan, matrix: dict, estimate: dict) -> str:
    """The dry-run/estimate report: plan table + estimate + capability matrix."""
    lines = ["=" * 70, "faststart-bench plan (dry-run)", "=" * 70]
    lines.append(f"provider: {suite.provider}   trials: {len(plan)}   estimate: {estimate}")
    lines.append("")
    lines.append(
        f"{'operation':12} {'template':10} {'body':4} {'conc':6} {'slots':6} "
        f"{'requests':9} {'iterations':11} {'warmup':9} {'repeat':7}"
    )
    from bench_core.faststart.config import op_body

    for trial in plan:
        body = op_body(suite, trial)
        warmup = f"{trial.warmup.requests}/{trial.warmup.concurrency}" if trial.warmup.enabled else "-"
        lines.append(
            f"{trial.operation:12} {(trial.template or '-'):10} {trial.body_index!s:4} "
            f"{trial.concurrency!s:6} {trial.slots!s:6} "
            f"{trial.requests!s:9} {int(body.get('iterations', 1))!s:11} {warmup:9} {trial.repeat!s:7}"
        )
    lines.append("")
    lines.append(f"capability matrix: {json.dumps(matrix, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    setup_logging(level=getattr(logging, args.log_level.upper()))
    if args.run_trial:
        return child.run_single(Path(args.run_trial))
    if not args.suite:
        logger.error("--suite is required unless --run-trial is used")
        return 2
    suite = load_suite(args.suite)
    if args.provider:
        suite.provider = args.provider
        # Re-derive the boot spec from the overridden provider's block: the
        # shipped suite defaults to fake, and switching to a real backend must
        # pick THAT backend's template/image, not the fake block's.
        suite.boot = _boot_spec(suite.raw, suite.provider)
    if args.isolation:
        suite.isolation = args.isolation
    if args.max_live is not None:
        suite.max_live = args.max_live
    if args.cooldown_sec is not None:
        suite.cooldown_sec = args.cooldown_sec
    if args.no_warmup:
        suite.warmup = Warmup(enabled=False)
    if args.warmup is not None:
        suite.warmup = Warmup(
            enabled=args.warmup > 0,
            requests=max(0, args.warmup),
            concurrency=suite.warmup.concurrency,
        )
    if args.verify_stateful:
        for name, bodies in suite.operations.items():
            if OPERATIONS[name].verify_check.value != "none":
                for body in bodies:
                    body.setdefault("verify", "sample")
    validate_suite(suite)
    # Boot-field preflight: a template/image/resources field the provider
    # cannot honor is a hard error -- a benchmark must not silently measure a
    # different shape.
    provider_cls = _provider_class(suite.provider)
    _preflight_boot(suite, provider_cls)
    plan = expand_plan(
        suite,
        operations=_csv_list(args.operations),
        concurrency=_int_list(args.concurrency),
        repeats=args.repeats,
    )
    if not plan:
        logger.error("plan is empty: check --operations/--concurrency filters")
        return 2
    estimate = runner._estimate(suite, plan)
    if suite.max_live is not None and estimate["live_peak"] > suite.max_live:
        logger.error("estimated live peak %s exceeds max_live %s", estimate["live_peak"], suite.max_live)
        return 2
    out = Path(args.output_root or f"results/faststart/run-{time.strftime('%Y%m%d-%H%M%S')}")
    out.mkdir(parents=True, exist_ok=True)

    matrix = _capability_matrix(suite, plan)
    supported = {name for name, info in matrix.items() if info["supported"]}
    unsupported = sorted({t.operation for t in plan} - supported)
    if unsupported:
        if args.strict:
            logger.error("unsupported operations for %s: %s", suite.provider, unsupported)
            return 2
        logger.warning("skipping unsupported operations for %s: %s", suite.provider, unsupported)
        plan = [t for t in plan if t.operation in supported]
    # Preflight AFTER the skip filter: a restore preflight failure must not
    # hard-fail a run whose restore trials were going to be skipped anyway.
    _preflight_semantics(suite, plan, provider_cls)
    # plan.json reflects what will actually run (post-filter). asdict +
    # an explicit enum encoder keeps the schema stable (a bare __dict__
    # dumps would stringify nested dataclasses through default=str).
    _atomic_write_text(out / "plan.json", _plan_json(plan) + "\n")
    if args.estimate or args.dry_run:
        runner._print_plan_table(suite, plan)
        logger.info("estimate: %s", estimate)
        # Human report for the plan-only modes (the matrix lives in report.txt
        # for every run -- no separate capability-matrix.json).
        _atomic_write_text(
            out / "report.txt",
            _plan_report(suite, plan, matrix, estimate),
        )
        return 0
    if args.no_vm_monitor:
        logger.info("--no-vm-monitor accepted; host monitoring is a P5 bracket and not wired yet")
    rc = runner._run_plan(suite, plan, out, args, estimate)
    if args.dangerous_cleanup_all:
        logger.warning("--dangerous-cleanup-all: running the provider's global cleanup_existing()")
        provider = _build_provider(suite.provider, suite)
        provider.cleanup_existing()
    return rc


if __name__ == "__main__":
    # Entry for `python -m bench_core.faststart.cli` -- the pyproject script
    # goes through main() directly; the -m form is what the per-trial child
    # processes use, so this guard is load-bearing for process isolation.
    sys.exit(main())

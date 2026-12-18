"""Child entry (``--run-trial``): execute one resolved trial JSON in this process.

Spawned by the parent's runner for process-isolated backends. Writes this
batch's artifacts (``ops.jsonl`` / ``summary.json`` / ``sandboxes.csv``) into
its own trial directory; the parent reads the summary and concatenates the
sandbox table into the run-root one.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from bench_core.faststart.artifacts import write_trial_artifacts
from bench_core.faststart.model import (
    Isolation,
    OPERATIONS,
    Readiness,
    Timeouts,
    Trial,
    Verification,
    Warmup,
    Workload,
)
from bench_core.faststart.preflight import _build_provider
from bench_core.faststart.verbs import ProviderVerbs

logger = logging.getLogger(__name__)


def _boot_for(raw: dict):
    """The child's boot spec from the resolved trial payload (resources included)."""
    from env_provider import CreateProfile

    return CreateProfile(template=raw.get("template"), image=raw.get("image"), resources=raw.get("resources"))


def run_single(path: Path) -> int:
    """Execute one resolved trial JSON; returns 0 when the trial is valid."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    from bench_core.faststart.executor import run_trial

    trial = Trial(
        operation=raw["operation"],
        concurrency=int(raw["concurrency"]),
        slots=int(raw.get("slots", 0)),
        requests=int(raw["requests"]),
        repeat=int(raw.get("repeat", 0)),
        isolation=Isolation.INPROCESS,
        timeouts=Timeouts(**raw.get("timeouts", {})),
        readiness=Readiness(**raw.get("readiness", {})),
        verification=Verification(**raw.get("verification", {})),
        warmup=Warmup(**raw.get("warmup", {})),
        body_index=int(raw.get("body_index", 0)),
    )
    provider_name = raw.get("provider", "fake")
    if provider_name == "fake":
        from env_provider.fake import FakeProvider

        provider = FakeProvider()
    else:
        from bench_core.faststart.config import load_suite

        suite = load_suite(raw["suite"])
        if raw.get("base_config"):
            suite.base_config = raw["base_config"]
        provider = _build_provider(provider_name, suite)
    run_id = raw.get("run_id", "local")
    trial_id = raw.get("trial_id", "trial")
    # First line in driver.log: what this child is about to hit (a blank log
    # during a hung first request is undebuggable).
    logger.info(
        "child %s: provider=%s suite=%s base_config=%s api_url=%s",
        trial_id,
        provider_name,
        raw.get("suite", "-"),
        raw.get("base_config", "-"),
        os.environ.get("E2B_API_URL", "-"),
    )
    verbs = ProviderVerbs(
        provider,
        _boot_for(raw),
        {"managed_by": "faststart-bench", "run_id": run_id, "trial_id": trial_id},
        trial.readiness,
        operation=trial.operation,
        run_id=run_id,
        trial_id=trial_id,
    )
    workload = Workload(
        concurrency=trial.concurrency,
        slots=trial.slots,
        requests=trial.requests,
        iterations=int(raw.get("iterations", 1)),
        hold_sec=float(raw.get("hold_sec", 0.0) or 0.0),
        recycle=raw.get("recycle"),
        restore_source=raw.get("restore_source", "shared"),
        verify=trial.verification.mode,
        images=tuple(raw.get("images", ())),
        replicas=int(raw.get("replicas", 1)),
        flat=bool(raw.get("flat", False)),
    )
    result = run_trial(
        OPERATIONS[trial.operation],
        workload,
        verbs,
        trial.timeouts,
        trial.readiness,
        trial.verification,
        trial.warmup,
    )
    write_trial_artifacts(
        path.parent,
        trial.operation,
        trial.concurrency,
        trial.requests,
        trial.repeat,
        result,
        template=raw.get("template"),
        lifetimes=verbs.sandbox_lifetimes,
        verify_mode=trial.verification.mode,
    )
    logger.info(
        "trial %s: %d/%d ok, valid=%s (%s)",
        trial_id,
        result.succeeded,
        result.attempted,
        result.valid,
        result.invalid_reason,
    )
    return 0 if result.valid else 1

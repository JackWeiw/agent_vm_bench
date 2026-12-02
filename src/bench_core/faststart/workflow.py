"""Registers the ``faststart`` workflow so ``workflow_type="faststart"`` is valid.

faststart-bench never dispatches task runners -- it drives providers through
its own executor (:mod:`bench_core.faststart.executor`). The registration
exists purely so:

1. ``KernelConfig(workflow_type="faststart")`` passes the workflow-registry
   gate in ``BaseSandboxManager.__init__`` (previously faststart borrowed the
   ``coding`` label, a hidden coupling: a create path that ever forgot
   ``probe_ready=False`` would silently run coding's ``uname -a`` probe); and
2. :class:`env_provider._ready.ReadyChecker` resolves the faststart probe
   (plain command responsiveness) if readiness dispatch is ever reached.

Registration happens when the faststart package is imported (opt-in -- the
kernel registry only learns ``faststart`` from a process that actually runs
faststart). Importing this module is idempotent via the registry membership
check below.
"""
from __future__ import annotations

from bench_core.workflow_registry import WORKFLOW_REGISTRY, WorkflowSpec, register_workflow
from bench_core.schemas import TaskMetricsBase
from bench_core.workflow_registry import RunContext, TaskRunner


class _NeverDispatched(TaskRunner):
    """Runner stub: faststart drives providers itself, never through runners."""

    def do_run(self) -> None:
        raise NotImplementedError(
            "faststart drives providers through its own executor; workflow "
            "runners are never dispatched for workflow_type=faststart"
        )


class _FaststartMetrics(TaskMetricsBase):
    """Metrics stub (never instantiated -- see :class:`_NeverDispatched`)."""


def _ensure_registered() -> None:
    if "faststart" in WORKFLOW_REGISTRY:
        return
    register_workflow(
        WorkflowSpec(
            name="faststart",
            warmup_runner=_NeverDispatched,
            task_runner=_NeverDispatched,
            round_runner=_NeverDispatched,
            metrics_cls=_FaststartMetrics,
            step_order=(),
            config_section="faststart",
            ready_probe=None,  # probe dispatch lives in ReadyChecker (command probe)
            config_cls=None,  # faststart config lives in its own suite loader
            report_formatters=None,
        )
    )


_ensure_registered()

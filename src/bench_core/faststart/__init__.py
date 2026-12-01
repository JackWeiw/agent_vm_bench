"""faststart-bench: sandbox control-plane lifecycle-operation benchmark.

Measures per-call latency/throughput of sandbox lifecycle operations
(create / snapshot / restore / rollback / clone / pause / resume /
multi-image) against any :class:`env_provider.EnvironmentProvider`. The
kernel spine (``bench_core.bench``), the workflow registry, and the
oversub sweep driver are untouched -- this package is a fourth workload
shape: a request queue + concurrency gradient, not a fixed fleet running
task streams.

Public surface: see :mod:`bench_core.faststart.cli` (the
``faststart-bench`` entry point) and :mod:`bench_core.faststart.model`
(the single-source operation table).
"""

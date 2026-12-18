"""Tests for faststart suite config: load, validate, plan expansion, isolation."""
from __future__ import annotations

import pytest

from bench_core.faststart.config import (
    expand_plan,
    load_suite,
    resolve_isolation,
    validate_suite,
    workload_for,
)
from bench_core.faststart.model import Isolation


def _suite(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
isolation: auto
fake:
  template: t1
operations:
  create:
    concurrency: [1, 2]
    requests: [10]
  snapshot:
    concurrency: [1]
    repeats: 2
""",
        encoding="utf-8",
    )
    return load_suite(path)


def test_expand_plan_is_cartesian(tmp_path):
    suite = _suite(tmp_path)
    validate_suite(suite)
    plan = expand_plan(suite)
    # create: 2 concurrency x 1 requests; snapshot: 1 x 2 repeats.
    assert len(plan) == 4
    assert {t.operation for t in plan} == {"create", "snapshot"}
    assert all(t.slots == 0 for t in plan if t.operation == "create")
    assert all(t.slots == 1 for t in plan if t.operation == "snapshot")


def test_expand_plan_filters(tmp_path):
    suite = _suite(tmp_path)
    plan = expand_plan(suite, operations=["create"], concurrency=[2])
    assert len(plan) == 1
    assert plan[0].concurrency == 2


def test_invalid_hold_on_create_fails(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  create: {concurrency: [1], requests: [1], hold_sec: 10}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    with pytest.raises(ValueError, match="hold_sec"):
        validate_suite(suite)


def test_invalid_verify_on_create_fails(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  create: {concurrency: [1], requests: [1], verify: sample}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    with pytest.raises(ValueError, match="verify"):
        validate_suite(suite)


def test_pause_requests_must_not_exceed_slots(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  pause: {concurrency: [2], requests: [4]}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    with pytest.raises(ValueError, match="slots"):
        validate_suite(suite)


def test_unknown_operation_key_fails(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  create: {concurrency: [1], requests: [1], nonsense: 1}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    with pytest.raises(ValueError, match="unknown keys"):
        validate_suite(suite)


def test_multi_image_list_bodies_expand_per_entry(tmp_path):
    images = tmp_path / "images.txt"
    images.write_text("img-a\nimg-b\n", encoding="utf-8")
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  multi_image:
    - image_list_file: images.txt
      replicas: 2
      concurrency: 4
    - image_pattern: "registry/img-{i}"
      image_count: 3
      replicas: 1
      concurrency: 2
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    validate_suite(suite)
    plan = expand_plan(suite)
    assert len(plan) == 2
    requests = {t.body_index: t.requests for t in plan}
    assert requests == {0: 4, 1: 3}  # 2 images x 2 replicas; 3 pattern images x 1


def test_zip_grid_pairs_concurrency_and_requests(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  create:
    concurrency: [1, 10]
    requests: [5, 50]
    grid: zip
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    plan = expand_plan(suite)
    assert [(t.concurrency, t.requests) for t in plan] == [(1, 5), (10, 50)]


def test_auto_isolation_resolution():
    assert resolve_isolation("fake", "auto") is Isolation.INPROCESS
    assert resolve_isolation("docker", "auto") is Isolation.INPROCESS
    assert resolve_isolation("aenv", "auto") is Isolation.PROCESS
    assert resolve_isolation("sandboxsched", "process") is Isolation.PROCESS
    assert resolve_isolation("aenv", "inprocess") is Isolation.INPROCESS


def test_workload_for_reads_its_own_body(tmp_path):
    images = tmp_path / "images.txt"
    images.write_text("img-a\n", encoding="utf-8")
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  multi_image:
    - image_list_file: images.txt
      replicas: 3
      concurrency: 2
  pause:
    concurrency: [2]
    hold_sec: 5
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    plan = expand_plan(suite)
    mi_trial = next(t for t in plan if t.operation == "multi_image")
    pause_trial = next(t for t in plan if t.operation == "pause")
    mi_wl = workload_for(suite, mi_trial)
    assert mi_wl.images == ("img-a",)
    assert mi_wl.replicas == 3
    assert mi_wl.requests == 3
    assert workload_for(suite, pause_trial).hold_sec == 5.0


def test_provider_block_template_is_the_boot_spec(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: aenv
aenv: {template: "snap-123"}
operations:
  create: {concurrency: [1], requests: [1]}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    assert suite.boot.template == "snap-123"
    assert suite.boot.image is None


def test_profiles_key_is_rejected(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
profiles: {s1: {template: t1}}
operations:
  create: {concurrency: [1], requests: [1]}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no longer supported"):
        load_suite(path)


def test_multi_image_only_suite_needs_no_template(tmp_path):
    images = tmp_path / "images.txt"
    images.write_text("img-a\nimg-b\n", encoding="utf-8")
    path = tmp_path / "suite.yaml"
    path.write_text(
        f"""
provider: docker
isolation: inprocess
operations:
  multi_image:
    - image_list_file: {images}
      replicas: 2
      concurrency: 2
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    validate_suite(suite)
    assert suite.boot.template is None
    plan = expand_plan(suite)
    assert [t.operation for t in plan] == ["multi_image"]
    assert workload_for(suite, plan[0]).images == ("img-a", "img-b")


def test_multi_image_pairs_concurrency_with_replicas_via_grid(tmp_path):
    images = tmp_path / "images.txt"
    images.write_text("img-a\nimg-b\n", encoding="utf-8")
    path = tmp_path / "suite.yaml"
    preamble = (
        "provider: fake\nfake: {template: t1}\noperations:\n"
        "  multi_image:\n"
        "    - image_list_file: images.txt\n"
        "      replicas: [1, 3]\n"
        "      concurrency: [2, 4]\n"
    )
    path.write_text(preamble + "      grid: zip\n", encoding="utf-8")
    suite = load_suite(path)
    validate_suite(suite)
    plan = expand_plan(suite)
    # zip pairs elementwise; requests = images(2) x replicas.
    assert [(t.concurrency, t.replicas, t.requests) for t in plan] == [(2, 1, 2), (4, 3, 6)]
    assert workload_for(suite, plan[1]).replicas == 3

    path.write_text(preamble + "      grid: product\n", encoding="utf-8")
    suite = load_suite(path)
    validate_suite(suite)
    plan = expand_plan(suite)
    assert [(t.concurrency, t.replicas) for t in plan] == [(2, 1), (2, 3), (4, 1), (4, 3)]


def test_multi_image_schedule_flat_reaches_the_workload(tmp_path):
    images = tmp_path / "images.txt"
    images.write_text("img-a\nimg-b\n", encoding="utf-8")
    path = tmp_path / "suite.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  multi_image:
    - image_list_file: images.txt
      replicas: 2
      concurrency: 2
      schedule: flat
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    validate_suite(suite)
    wl = workload_for(suite, expand_plan(suite)[0])
    assert wl.flat is True
    assert wl.replicas == 2
    assert wl.images == ("img-a", "img-b")


def test_schedule_is_multi_image_only(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        """
provider: fake
fake: {template: t1}
operations:
  create: {concurrency: [1], requests: [1], schedule: flat}
""",
        encoding="utf-8",
    )
    suite = load_suite(path)
    with pytest.raises(ValueError, match="schedule"):
        validate_suite(suite)


def test_templates_axis_multiplies_trials(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        "provider: fake\n"
        "fake: {template: t0}\n"
        "templates: [t1, t2]\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    suite = load_suite(path)
    validate_suite(suite)
    plan = expand_plan(suite)
    assert [(t.template, t.template_index) for t in plan] == [("t1", 0), ("t2", 1)]


def test_templates_axis_needs_no_provider_block_template(tmp_path):
    path = tmp_path / "suite.yaml"
    path.write_text(
        "provider: fake\n" "templates: [t1]\n" "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    suite = load_suite(path)
    validate_suite(suite)
    plan = expand_plan(suite)
    assert [(t.template, t.template_index) for t in plan] == [("t1", 0)]

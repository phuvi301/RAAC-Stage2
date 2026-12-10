from pathlib import Path

import pytest

from raac.orchestration.store import (
    HandoffNote,
    OrchestrationArtifacts,
    OrchestrationStateError,
    TaskAttempt,
    build_orchestration_provenance,
)
from raac.pre_executor.runtime import PROJECT
from raac.registry.loader import load_registry


def _sample_tasks_data():
    return {
        "execution_order": ["T1", "T2"],
        "tasks": [
            {"id": "T1", "title": "Bootstrap", "kind": "bootstrap", "depends_on": []},
            {"id": "T2", "title": "Auth API", "kind": "feature", "depends_on": ["T1"]},
        ],
    }


def test_init_load_roundtrip_and_gitignore(tmp_path: Path):
    store = OrchestrationArtifacts(tmp_path)
    state = store.init_or_load(_sample_tasks_data(), "sha-aaa", {"registry_version": "0.22.0"})
    assert state.execution_order == ["T1", "T2"]
    assert state.tasks["T1"].status == "pending"
    assert (tmp_path / ".raac" / ".gitignore").read_text(encoding="utf-8") == "*\n"

    state.tasks["T1"].status = "passed"
    state.tasks["T1"].profile = [1, 1, 1, 1]
    state.tasks["T1"].mas_run_id = "chain-111"
    store.save_state(state)

    reloaded = store.init_or_load(_sample_tasks_data(), "sha-aaa", {"registry_version": "0.22.0"})
    assert reloaded.tasks["T1"].status == "passed"
    assert reloaded.tasks["T2"].status == "pending"


def test_resume_rejects_mutated_tasks_json_sha256(tmp_path: Path):
    store = OrchestrationArtifacts(tmp_path)
    store.init_or_load(_sample_tasks_data(), "sha-old", {"registry_version": "0.22.0"})
    with pytest.raises(OrchestrationStateError, match="reset"):
        store.init_or_load(_sample_tasks_data(), "sha-new", {"registry_version": "0.22.0"})


def test_handoffs_reset_and_markdown_summary(tmp_path: Path):
    store = OrchestrationArtifacts(tmp_path)
    state = store.init_or_load(_sample_tasks_data(), "sha-aaa", {"registry_version": "0.22.0"})
    note = HandoffNote(
        task_id="T1", title="Bootstrap", level="L1", mas_run_id="chain-111",
        changed_files=["app/main.py"], diff_stat="1 file changed", verdict="PASS",
        gate_summary="pytest passed (exit 0)", created_at="2026-11-28T00:00:00+00:00",
    )
    store.save_handoff(note)
    assert [h.task_id for h in store.load_handoffs(["T1", "T99"])] == ["T1"]

    state.tasks["T1"].status = "passed"
    state.tasks["T1"].profile = [1, 1, 1, 1]
    state.tasks["T1"].decision = {"level": "L1", "topology": None, "rule_matched": "l1_simple"}
    state.tasks["T1"].attempts.append(TaskAttempt(
        attempt=1, started_at="2026-11-28T00:00:00+00:00", finished_at="2026-11-28T00:01:00+00:00",
        profile=[1, 1, 1, 1], decision={"level": "L1"}, mas_run_id="chain-111",
        mas_status="completed", mas_verdict="PASS", gate_result={"passed": True},
        usage={"prompt_tokens": 100, "completion_tokens": 50, "calls": 2}, error=None,
    ))
    store.save_state(state)
    summary_path = store.write_summary(
        state,
        macro_usage={"prompt_tokens": 500, "completion_tokens": 200, "calls": 4},
        ra_usage={"prompt_tokens": 80, "completion_tokens": 20, "calls": 1},
    )
    md = summary_path.read_text(encoding="utf-8")
    assert "T1" in md and "L1" in md and "chain-111" in md
    assert "Macro" in md and "Micro" in md

    store.reset(task_id="T1")
    after_single = store.load_state()
    assert after_single.tasks["T1"].status == "pending"
    assert store.load_handoff("T1") is None

    store.reset()
    assert store.load_state() is None


def test_provenance_records_registry_version_and_config_hashes():
    registry = load_registry(PROJECT / "registry")
    prov = build_orchestration_provenance(
        PROJECT, registry, PROJECT / "configs/orchestration.yaml", {"force_level": None, "tasks_sha256": "abc"}
    )
    assert prov["registry_version"] == registry.version
    assert "configs/orchestration.yaml" in prov["configs"]
    assert prov["configs"]["configs/orchestration.yaml"]["version"] == "orchestration-v1"
    assert "configs/ra.yaml" in prov["configs"]
    assert "configs/harness.yaml" in prov["configs"]
    assert "configs/llm.yaml" in prov["configs"]
    assert prov["effective_config"]["tasks_sha256"] == "abc"


def test_resume_rejects_config_registry_or_force_level_drift(tmp_path: Path):
    store = OrchestrationArtifacts(tmp_path)
    base_prov = {"registry_version": "0.22.0", "configs": {"configs/orchestration.yaml": {"sha256": "aaa"}}}
    store.init_or_load(_sample_tasks_data(), "sha-tasks", base_prov, force_level=None)

    with pytest.raises(OrchestrationStateError, match="reset"):
        store.init_or_load(
            _sample_tasks_data(), "sha-tasks",
            {"registry_version": "0.22.0", "configs": {"configs/orchestration.yaml": {"sha256": "bbb"}}},
            force_level=None, enforce_provenance=True,
        )

    with pytest.raises(OrchestrationStateError, match="reset"):
        store.init_or_load(
            _sample_tasks_data(), "sha-tasks", base_prov,
            force_level="L1", enforce_provenance=True,
        )


def test_handoff_note_accepts_l4():
    from raac.orchestration.store import HandoffNote

    assert HandoffNote(task_id="T1", title="t", level="L4", created_at="now").level == "L4"

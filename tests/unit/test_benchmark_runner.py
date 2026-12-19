import asyncio
import io
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from raac.benchmark.dataset import load_tasks
from raac.benchmark.run_record import RunRecord
from raac.benchmark.runner import run_task

ROOT = Path(__file__).resolve().parents[2]


def test_preparation_passes_archive_file_path(tmp_path, monkeypatch):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    client = SimpleNamespace(close=lambda: None)
    sandbox = SimpleNamespace(root=tmp_path, config={"repo_cache": "repos"}, client=client,
        run=lambda *args, **kwargs: {"status": "prepared", "image_id": "fixture"})
    session = SimpleNamespace(client=client, __enter__=lambda: None, __exit__=lambda *args: None,
        container=SimpleNamespace(exec_run=lambda *args, **kwargs: SimpleNamespace(exit_code=0)))
    monkeypatch.setattr(module, "DockerSandbox", lambda **kwargs: sandbox)
    monkeypatch.setattr(module, "DockerRunWorkspace", lambda *args, **kwargs: session)
    monkeypatch.setattr(module, "DockerWorkspaceTools", lambda *args: SimpleNamespace(
        max_file_bytes=4194304, baseline_files={"value.py": b"1"}))

    def archive(task, cache, destination, **kwargs):
        assert destination.name == "source.tar"
        with tarfile.open(destination, "w") as stream:
            info = tarfile.TarInfo("value.py")
            info.size = 1
            stream.addfile(info, io.BytesIO(b"1"))

    monkeypatch.setattr(module, "archive_repo", archive)
    module.prepare_workspace(task, ROOT / "configs/benchmark.yaml", tmp_path / "run",
        module.DockerExecutionPolicy(), threading.Event(), time.monotonic() + 60)


@pytest.mark.asyncio
@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("agent_status,evaluation_status", [
    ("rejected", "resolved"), ("aborted", "unresolved"),
    ("completed", "protected_test_error"), ("completed", "timeout"),
])
async def test_runner_grades_candidate_even_if_agent_rejected(tmp_path, monkeypatch, agent_status, evaluation_status, trial):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    removed, evaluated = [], []

    class Session:
        container = SimpleNamespace(id="fixture")

        def __exit__(self, *args):
            removed.append(True)

    class Workspace:
        def export_candidate(self, path):
            path.write_text("candidate fixture")
            return {"path": str(path), "sha256": "b" * 64}

    monkeypatch.setattr(module, "prepare_workspace", lambda *args, **kwargs: (Session(), Workspace(), {"image_id": "fixture"}))

    default_max_tokens = yaml.safe_load((ROOT / "configs/llm.yaml").read_text(encoding="utf-8-sig"))["max_tokens"]

    async def agent(*args, **kwargs):
        assert kwargs["llm_config"].max_tokens == (16384 if trial else default_max_tokens)
        assert kwargs["llm_path"].name == ("llm-output-16384.yaml" if trial else "llm.yaml")
        return {"upstream_error": {"status": 524, "role": "Tester", "turn": 9} if agent_status == "aborted" else None, "status": agent_status, "verdict": "REJECT", "stop_reason": "agent_error" if agent_status == "aborted" else "max_rounds_reached", "usage": {
            "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "calls": 1,
            "usage_complete": True, "cached_tokens": None, "cache_usage_complete": False}, "events": []}

    def evaluate(*args, **kwargs):
        evaluated.append(kwargs)
        return {"status": evaluation_status, "candidate_validation": {"valid": evaluation_status == "resolved"}}

    monkeypatch.setattr(module, "run_chain", agent)
    monkeypatch.setattr(module, "evaluate_candidate", evaluate)
    output = tmp_path / "benchmark-fixture"
    config_path = ROOT / ("configs/experiments/benchmark-no-budget-output-16384.yaml" if trial else "configs/benchmark.yaml")
    result = await run_task(task, level="L3", repetition=1, output_dir=output, config_path=config_path)
    expected_error = agent_status == "aborted" or evaluation_status not in {"resolved", "unresolved"}
    assert result.status == ("error" if expected_error else "completed") and result.agent_status == agent_status
    assert result.evaluation_status == evaluation_status and result.usage.total_tokens == 12
    if expected_error:
        assert result.errors and all(error.get("retryable") == "false" for error in result.errors)
    if agent_status == "aborted":
        cause = next(error for error in result.errors if error["kind"] == "LLMUpstreamError")
        assert cause["status"] == "524" and cause["role"] == "Tester" and cause["turn"] == "9"
    assert removed == [True] and len(evaluated) == 1
    assert RunRecord.model_validate_json((output / "record.json").read_text()).evaluation_status == evaluation_status


@pytest.mark.asyncio
async def test_l1_uses_shared_lifecycle_with_its_own_agent_and_config(tmp_path, monkeypatch):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    removed, evaluated, levels = [], [], []
    session = SimpleNamespace(container=SimpleNamespace(id="fixture"), __exit__=lambda *args: removed.append(True))

    class Workspace:
        def export_candidate(self, path):
            path.write_text("candidate fixture")
            return {"path": str(path), "sha256": "c" * 64}

    monkeypatch.setattr(module, "prepare_workspace", lambda *args, **kwargs: (session, Workspace(), {"image_id": "fixture"}))

    async def chain(*args, **kwargs):
        raise AssertionError("L1 must not run the L3 Chain")

    async def l1(*args, level_config, **kwargs):
        levels.append(level_config["version"])
        return {"status": "completed", "verdict": "PASS", "stop_reason": "tests_and_review_passed",
                "rounds_completed": 1, "events": [{"event": "agent_started", "agent_id": "analyst"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "calls": 1,
                          "usage_complete": True, "cached_tokens": None, "cache_usage_complete": False}}

    monkeypatch.setattr(module, "run_chain", chain)
    monkeypatch.setattr(module, "run_l1", l1)
    monkeypatch.setattr(module, "evaluate_candidate", lambda *args, **kwargs: evaluated.append(kwargs) or {"status": "resolved"})
    output = tmp_path / "benchmark-l1"
    result = await run_task(task, level="L1", repetition=1, output_dir=output, config_path=ROOT / "configs/benchmark.yaml")
    assert result.level == "L1" and result.status == "completed" and result.evaluation_status == "resolved"
    assert levels == ["l1-fixed-v4"] and len(evaluated) == 1 and removed == [True]
    assert "configs/levels/l1_fixed.yaml" in result.provenance["configs"]
    assert "configs/levels/l3_collaboration.yaml" not in result.provenance["configs"]
    assert result.agent_activations == {"analyst": 1} and result.rounds == 1


@pytest.mark.asyncio
async def test_l2_uses_shared_lifecycle_and_records_routing_provenance(tmp_path, monkeypatch):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    removed, evaluated, levels = [], [], []
    session = SimpleNamespace(container=SimpleNamespace(id="fixture"), __exit__=lambda *args: removed.append(True))

    class Workspace:
        def export_candidate(self, path):
            path.write_text("candidate fixture")
            return {"path": str(path), "sha256": "d" * 64}

    monkeypatch.setattr(module, "prepare_workspace", lambda *args, **kwargs: (session, Workspace(), {"image_id": "fixture"}))
    routing = {"source": "router", "selected_roles": ["Coder", "Tester"], "skipped": [
        {"role": "Analyst", "reason": "skip"}, {"role": "Planner", "reason": "skip"}, {"role": "Reviewer", "reason": "skip"}],
        "reason": "minimal", "fallback_reason": None}

    async def l2(*args, level_config, **kwargs):
        levels.append(level_config["version"])
        return {"status": "completed", "verdict": "PASS", "stop_reason": "tests_passed_no_review",
                "rounds_completed": 1, "routing": routing,
                "events": [{"event": "agent_started", "agent_id": "router"},
                           {"event": "agent_started", "agent_id": "coder"},
                           {"event": "agent_started", "agent_id": "tester"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "calls": 3,
                          "usage_complete": True, "cached_tokens": None, "cache_usage_complete": False}}

    monkeypatch.setattr(module, "run_l2", l2)
    monkeypatch.setattr(module, "evaluate_candidate", lambda *args, **kwargs: evaluated.append(kwargs) or {"status": "resolved"})
    output = tmp_path / "benchmark-l2"
    result = await run_task(task, level="L2", repetition=1, output_dir=output, config_path=ROOT / "configs/benchmark.yaml")
    assert result.level == "L2" and result.status == "completed" and result.evaluation_status == "resolved"
    assert levels == ["l2-routing-v2"] and len(evaluated) == 1 and removed == [True]
    assert "configs/levels/l2_routing.yaml" in result.provenance["configs"]
    assert result.provenance["routing"] == routing
    assert result.agent_activations == {"router": 1, "coder": 1, "tester": 1}


@pytest.mark.asyncio
async def test_setup_failure_produces_record_without_fake_zero_usage(tmp_path, monkeypatch):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    notifications = []

    def ready(path):
        assert path.is_file()
        assert '"phase": "setup"' in path.read_text()
        notifications.append(path)

    def fail(*args, **kwargs):
        assert notifications
        raise RuntimeError("private setup detail")

    monkeypatch.setattr(module, "prepare_workspace", fail)
    output = tmp_path / "benchmark-error"
    result = await run_task(task, level="L3", repetition=1, output_dir=output, config_path=ROOT / "configs/benchmark.yaml",
                            on_trace_ready=ready)
    assert result.status == "error" and result.usage.total_tokens is None
    assert result.errors[0]["phase"] == "setup"
    assert "private setup detail" not in (output / "record.json").read_text()
    assert notifications == [output / "llm.jsonl"]


@pytest.mark.asyncio
async def test_unsupported_level_fails_before_creating_output(tmp_path):
    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    with pytest.raises(ValueError):
        await run_task(task, level="L4", repetition=1, output_dir=tmp_path / "run", config_path=ROOT / "configs/benchmark.yaml")
    assert not (tmp_path / "run").exists()


@pytest.mark.asyncio
async def test_cancellation_after_preparation_completes_still_cleans_container(tmp_path, monkeypatch):
    import raac.benchmark.runner as module

    task = next(iter(load_tasks(ROOT / "data/tasks/benchmark105-v1.json").values()))
    removed = []
    session = SimpleNamespace(__exit__=lambda *args: removed.append(True))
    monkeypatch.setattr(module, "prepare_workspace", lambda *args: (session, object(), {}))

    async def cancel_after_done(worker):
        await worker
        raise asyncio.CancelledError

    monkeypatch.setattr(module.asyncio, "shield", cancel_after_done)
    output = tmp_path / "benchmark-cancel"
    with pytest.raises(asyncio.CancelledError):
        await run_task(task, level="L3", repetition=1, output_dir=output, config_path=ROOT / "configs/benchmark.yaml")
    assert removed == [True]
    assert RunRecord.model_validate_json((output / "record.json").read_text()).status == "interrupted"


def test_export_subst_placeholder_lines_do_not_count_as_changed_base_source():
    from raac.benchmark.runner import same_base_source
    assert same_base_source(b"ref-names: $Format:%D$\n", b"ref-names: \n")
    assert same_base_source(b"ref-names: $Format:%D$\n", b"ref-names: tag: v3.4\n")
    assert same_base_source(b"a\nb\n", b"a\nb\n")


def test_other_base_source_differences_are_still_detected():
    from raac.benchmark.runner import same_base_source
    assert not same_base_source(None, b"x")
    assert not same_base_source(b"a = 1\n", b"a = 2\n")
    assert not same_base_source(b"a\n$Format:%D$\nb\n", b"a\nb\n")  # different line count
    assert not same_base_source(b"x = 1\nref $Format:%D$\n", b"x = 2\nref \n")  # a real edit beside a placeholder


def test_setup_error_detail_names_the_failing_git_command_and_the_missing_file():
    import subprocess
    from raac.benchmark.runner import setup_error_detail
    git = subprocess.CalledProcessError(128, ["git", "--git-dir", "cache.git", "rev-list", "abc^{tree}"],
                                        stderr=b"fatal: ambiguous argument 'abc^tree'\n")
    detail = setup_error_detail(git)
    assert "rev-list" in detail and "exited 128" in detail and "ambiguous argument" in detail
    assert setup_error_detail(FileNotFoundError(2, "No such file", "C:/x/missing.txt")) == "not found: C:/x/missing.txt"
    assert setup_error_detail(ValueError("snapshot limit")) == "snapshot limit"
    assert len(setup_error_detail(ValueError("x" * 1000))) == 400
    assert setup_error_detail(RuntimeError("private setup detail")) == ""  # unknown failures keep their type only

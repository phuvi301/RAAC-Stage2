from pathlib import Path

from raac.orchestration import cli
from raac.orchestration.store import OrchestrationArtifacts
from raac.pre_executor.artifacts import Artifacts


def test_cli_status_and_reset(tmp_path: Path, capsys):
    Artifacts(tmp_path).save_request("Build app")
    store = OrchestrationArtifacts(tmp_path)
    store.init_or_load(
        {"execution_order": ["T1"], "tasks": [{"id": "T1", "title": "Init", "kind": "bootstrap", "depends_on": []}]},
        "sha-1",
        {"registry_version": "0.22.0"},
    )
    assert cli.main(["status", "--workspace", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "T1" in out and "pending" in out and "clarify" in out

    assert cli.main(["reset", "--workspace", str(tmp_path)]) == 0
    assert store.load_state() is None


def test_cli_run_forwards_force_level_topology_no_gate_and_maps_exit_codes(tmp_path: Path):
    captured = {}

    async def fake_run_pipeline(workspace, **kwargs):
        captured.update(workspace=workspace, **kwargs)
        return {
            "status": "failed",
            "failed_task": "T1",
            "completed_tasks": [],
            "total_tasks": 2,
            "state_path": str(workspace / ".raac/orchestration/state.json"),
            "summary_path": str(workspace / ".raac/orchestration/summary.md"),
        }

    code = cli.main(
        [
            "run", "--workspace", str(tmp_path), "--force-level", "L3", "--topology", "star",
            "--hub", "rules", "--auto-approve", "--retry-failed", "--skip-task", "T0", "--no-gate",
        ],
        run_pipeline_fn=fake_run_pipeline,
    )
    assert code == 1
    assert captured["force_level"] == "L3"
    assert captured["topology"] == "star"
    assert captured["hub_mode"] == "rules"
    assert captured["auto_approve"] is True
    assert captured["retry_failed"] is True
    assert captured["skip_tasks"] == ("T0",)
    assert captured["config"].task_gate.run_test_command is False


def test_cli_rejects_missing_workspace():
    assert cli.main(["status", "--workspace", "/nonexistent/raac/path/xyz"]) == 2


def test_cli_tui_saves_prompt_and_delegates(tmp_path: Path):
    seen = {}

    def fake_tui(workspace, **kwargs):
        seen.update(workspace=workspace, **kwargs)
        return 0

    code = cli.main(
        ["tui", "--workspace", str(tmp_path), "--prompt", "Build inventory API", "--force-level", "L2"],
        run_tui_fn=fake_tui,
    )
    assert code == 0
    assert Artifacts(tmp_path).request() == "Build inventory API"
    assert seen["force_level"] == "L2"


def test_cli_accepts_l4_for_run_and_tui(tmp_path: Path):
    for command in ("run", "tui"):
        args = cli.build_parser().parse_args([command, "--workspace", str(tmp_path), "--force-level", "L4"])
        assert args.force_level == "L4"

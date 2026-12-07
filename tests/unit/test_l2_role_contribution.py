"""Offline L2 role-contribution aggregation (DyLAN-style ablation infrastructure)."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("l2_role_contribution", ROOT / "scripts/l2_role_contribution.py")
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
contribution_table = _module.contribution_table


def _record(roles, verdict, tokens, complexity=4):
    return {"routing": {"selected_roles": roles}, "verdict": verdict, "usage": {"total_tokens": tokens},
            "requirement_profile": {"complexity": {"score": complexity, "confidence": 0.9}}}


SYNTHETIC_RECORDS = [
    _record(["Planner", "Coder", "Tester"], "PASS", 300),
    _record(["Planner", "Coder", "Tester"], "PASS", 340),
    _record(["Coder", "Tester"], "PASS", 200),
    _record(["Coder", "Tester"], "REJECT", 220),
]


def test_contribution_table_groups_by_role_axis_bucket():
    row = next(r for r in contribution_table(SYNTHETIC_RECORDS)
               if (r["role"], r["axis"], r["bucket"]) == ("Planner", "complexity", "high"))
    assert (row["n_with"], row["n_without"], row["success_with"], row["success_without"]) == (2, 2, 1.0, 0.5)
    assert (row["mean_tokens_with"], row["mean_tokens_without"]) == (320.0, 210.0)
    assert type(row["success_with"]) is float  # JSON must show 1.0, not true


def test_contribution_table_prefers_resolved_and_reads_task_profile():
    record = {"routing": {"selected_roles": ["Coder", "Tester"]}, "verdict": "PASS", "resolved": False,
              "usage": {"total_tokens": 10},
              "task": {"requirement_profile": {"complexity": {"score": 1}}}}
    row = next(r for r in contribution_table([record])
               if (r["role"], r["axis"], r["bucket"]) == ("Planner", "complexity", "low"))
    assert (row["n_without"], row["success_without"]) == (1, 0.0)

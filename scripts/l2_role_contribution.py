"""Aggregate offline L2 role contribution (DyLAN-style ablation) by Requirement Profile bucket.

Usage: python scripts/l2_role_contribution.py RECORD.json... [--out FILE]

Each record is an L2 run result (``result.json``). Success is ``resolved`` when present, else
``verdict == "PASS"``. Compare runs of the same tasks with and without an optional role, e.g.
produced by ``forced_roles`` configs on a dev set kept apart from the evaluation set.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean

# Profile axes each optional role is expected to matter for (T = Testability).
RELEVANT_AXES = {
    "Analyst": ("testability",),
    "Planner": ("complexity", "architecture_impact"),
    "Reviewer": ("testability", "security", "architecture_impact"),
    "Security Reviewer": ("security",),
}


def _bucket(score: int) -> str:
    return "low" if score <= 2 else "mid" if score == 3 else "high"


def _profile(record: dict) -> dict:
    return record.get("requirement_profile") or (record.get("task") or {}).get("requirement_profile") or {}


def _success(record: dict) -> bool:
    return bool(record["resolved"]) if "resolved" in record else record.get("verdict") == "PASS"


def _tokens(record: dict) -> int:
    return int((record.get("usage") or {}).get("total_tokens") or 0)


def contribution_table(records: list[dict]) -> list[dict]:
    rows = []
    for role, axes in RELEVANT_AXES.items():
        for axis in axes:
            groups: dict[str, dict[bool, list[dict]]] = {}
            for record in records:
                score = (_profile(record).get(axis) or {}).get("score")
                if not isinstance(score, int):
                    continue
                used = role in ((record.get("routing") or {}).get("selected_roles") or ())
                groups.setdefault(_bucket(score), {True: [], False: []})[used].append(record)
            for bucket, split in groups.items():
                with_, without = split[True], split[False]
                rows.append({
                    "role": role, "axis": axis, "bucket": bucket,
                    "n_with": len(with_), "n_without": len(without),
                    "success_with": mean(float(_success(r)) for r in with_) if with_ else None,
                    "success_without": mean(float(_success(r)) for r in without) if without else None,
                    "mean_tokens_with": mean(map(_tokens, with_)) if with_ else None,
                    "mean_tokens_without": mean(map(_tokens, without)) if without else None,
                })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("records", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    table = contribution_table([json.loads(path.read_text(encoding="utf-8")) for path in args.records])
    text = json.dumps(table, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


if __name__ == "__main__":
    main()

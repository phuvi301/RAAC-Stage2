"""Rule-based Adaptivity Controller (RAAC v2): ánh xạ (C, T, S, A) -> L1 | L2 | L3 | L4."""

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .config import ControllerRules

VALID_LEVELS = frozenset({"L1", "L2", "L3", "L4"})
VALID_TOPOLOGIES = frozenset({"chain", "chain_review_loop", "star"})
VALID_HUB_MODES = frozenset({"rules", "llm", "hybrid"})


class LevelDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["L1", "L2", "L3", "L4"]
    topology: Literal["chain", "chain_review_loop", "star"] | None = None
    hub_mode: Literal["rules", "llm", "hybrid"] | None = None
    profile: list[int]
    profile_max: int
    profile_sum: int
    rule_matched: str
    rationale: str
    forced: bool = False
    controller_version: str


def _validate_profile(profile: Sequence[int]) -> list[int]:
    if isinstance(profile, (str, bytes)) or len(profile) != 4:
        raise ValueError("Requirement profile must contain exactly 4 integer scores (C, T, S, A)")
    scores = list(profile)
    if any(type(score) is not int or not 1 <= score <= 5 for score in scores):
        raise ValueError("Each score in requirement profile must be an int in [1, 5]")
    return scores


def decide(
    profile: Sequence[int] | None,
    rules: ControllerRules,
    *,
    force_level: str | None = None,
    topology_override: str | None = None,
    hub_mode_override: str | None = None,
) -> LevelDecision:
    """Ánh xạ bộ 4 điểm (C, T, S, A) sang L1/L2/L3/L4; xét lần lượt L1, L4, L3 rồi L2.

    Khi `force_level` được bật, `profile` có thể là `None` (bỏ qua Requirement Analyzer để không tốn token).
    """
    if force_level is not None and force_level not in VALID_LEVELS:
        raise ValueError(f"Invalid force_level {force_level!r}; expected one of {sorted(VALID_LEVELS)}")
    if topology_override is not None and topology_override not in VALID_TOPOLOGIES:
        raise ValueError(f"Invalid topology_override {topology_override!r}; expected one of {sorted(VALID_TOPOLOGIES)}")
    if hub_mode_override is not None and hub_mode_override not in VALID_HUB_MODES:
        raise ValueError(f"Invalid hub_mode_override {hub_mode_override!r}; expected one of {sorted(VALID_HUB_MODES)}")

    if profile is None:
        if force_level is None:
            raise ValueError("Requirement profile is required when force_level is not set")
        scores: list[int] = []
        p_max, p_sum = 0, 0
        level = force_level
        rule_matched = "forced_override"
        rationale = f"Ép chạy {level} theo cờ force_level (bỏ qua Requirement Analyzer)."
        forced = True
    else:
        scores = _validate_profile(profile)
        c, t, s, a = scores
        p_max, p_sum = max(scores), sum(scores)

        if force_level is not None:
            level = force_level
            rule_matched = "forced_override"
            rationale = f"Ép chạy {level} theo cờ force_level (profile C={c}, T={t}, S={s}, A={a}; max={p_max}, sum={p_sum})."
            forced = True
        elif p_max <= rules.l1_max_axis and p_sum <= rules.l1_max_sum:
            level = "L1"
            rule_matched = "l1_simple"
            rationale = (
                f"Chọn L1: C={c}, T={t}, S={s}, A={a} có max={p_max} <= {rules.l1_max_axis} "
                f"và sum={p_sum} <= {rules.l1_max_sum} (task đơn giản)."
            )
            forced = False
        elif (high := sum(score >= rules.l4_min_axis for score in scores)) >= rules.l4_min_high_axes:
            level = "L4"
            rule_matched = "l4_multi_axis"
            rationale = (
                f"Chọn L4: C={c}, T={t}, S={s}, A={a} có {high} trục >= {rules.l4_min_axis} "
                f"(ngưỡng {rules.l4_min_high_axes} trục); task khó ở nhiều mảng cùng lúc, Team Lead lập đội chuyên biệt."
            )
            forced = False
        elif p_max >= rules.l3_min_max_axis or p_sum >= rules.l3_min_sum:
            level = "L3"
            rule_matched = "l3_high_risk"
            rationale = (
                f"Chọn L3: C={c}, T={t}, S={s}, A={a} đạt ngưỡng cao "
                f"(max={p_max} >= {rules.l3_min_max_axis} hoặc sum={p_sum} >= {rules.l3_min_sum})."
            )
            forced = False
        else:
            level = "L2"
            rule_matched = "l2_moderate"
            rationale = (
                f"Chọn L2: C={c}, T={t}, S={s}, A={a} ở mức trung bình (max={p_max}, sum={p_sum}); "
                f"định tuyến gọn các role phù hợp."
            )
            forced = False

    topology = (topology_override or rules.l3_topology) if level == "L3" else None
    hub_mode = (hub_mode_override or rules.l3_hub_mode) if topology == "star" else None
    return LevelDecision(
        level=level,
        topology=topology,
        hub_mode=hub_mode,
        profile=scores,
        profile_max=p_max,
        profile_sum=p_sum,
        rule_matched=rule_matched,
        rationale=rationale,
        forced=forced,
        controller_version=rules.version,
    )

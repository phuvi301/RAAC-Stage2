import itertools
from pathlib import Path

import pytest
from pydantic import ValidationError

from raac.orchestration.config import ControllerRules, load_config
from raac.orchestration.controller import decide


def test_default_yaml_config_loads_raac_v1_star_defaults():
    cfg = load_config()
    assert cfg.version == "orchestration-v1"
    assert cfg.controller.l1_max_axis == 2
    assert cfg.controller.l1_max_sum == 6
    assert cfg.controller.l3_min_max_axis == 4
    assert cfg.controller.l3_min_sum == 12
    assert cfg.controller.l3_topology == "star"
    assert cfg.controller.l3_hub_mode == "llm"
    assert cfg.controller.version == "raac-v2-rules"
    assert cfg.controller.l4_min_axis == 4
    assert cfg.controller.l4_min_high_axes == 2


def test_config_rejects_unknown_keys_and_inverted_thresholds(tmp_path: Path):
    bad_extra = tmp_path / "extra.yaml"
    bad_extra.write_text("version: v1\nunknown_field: 1\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(bad_extra)

    with pytest.raises(ValidationError):
        ControllerRules(l1_max_axis=4, l3_min_max_axis=4)
    with pytest.raises(ValidationError):
        ControllerRules(l1_max_sum=12, l3_min_sum=12)
    with pytest.raises(ValidationError):
        ControllerRules(l4_min_axis=3)
    with pytest.raises(ValidationError):
        ControllerRules(l4_min_high_axes=1)


@pytest.mark.parametrize(
    ("profile", "expected_level", "expected_rule", "expected_topology", "expected_hub"),
    [
        ([1, 1, 1, 1], "L1", "l1_simple", None, None),
        ([2, 2, 1, 1], "L1", "l1_simple", None, None),          # max=2, sum=6 -> L1 boundary
        ([2, 2, 2, 1], "L2", "l2_moderate", None, None),        # max=2, sum=7 -> L2
        ([3, 1, 1, 1], "L2", "l2_moderate", None, None),        # max=3, sum=6 -> L2
        ([3, 3, 3, 2], "L2", "l2_moderate", None, None),        # max=3, sum=11 -> L2 upper boundary
        ([3, 3, 3, 3], "L3", "l3_high_risk", "star", "llm"),    # max=3, sum=12 -> L3 via sum
        ([4, 1, 1, 1], "L3", "l3_high_risk", "star", "llm"),    # max=4, sum=7 -> L3 via max
        ([4, 3, 3, 3], "L3", "l3_high_risk", "star", "llm"),    # one high axis, sum=13 -> still L3
        ([5, 4, 5, 4], "L4", "l4_multi_axis", None, None),
        ([4, 1, 4, 1], "L4", "l4_multi_axis", None, None),      # C and S high -> L4
        ([1, 4, 1, 4], "L4", "l4_multi_axis", None, None),      # T and A high -> L4
    ],
)
def test_raac_v1_rule_boundaries(profile, expected_level, expected_rule, expected_topology, expected_hub):
    decision = decide(profile, ControllerRules())
    assert decision.level == expected_level
    assert decision.rule_matched == expected_rule
    assert decision.topology == expected_topology
    assert decision.hub_mode == expected_hub
    assert decision.profile == profile
    assert decision.profile_max == max(profile)
    assert decision.profile_sum == sum(profile)
    assert decision.forced is False
    assert decision.rationale.strip()


def test_force_level_and_topology_override():
    rules = ControllerRules()
    forced_l1 = decide([5, 5, 5, 5], rules, force_level="L1")
    assert forced_l1.level == "L1" and forced_l1.forced is True and forced_l1.topology is None
    assert forced_l1.rule_matched == "forced_override"

    forced_l3 = decide([1, 1, 1, 1], rules, force_level="L3", topology_override="chain_review_loop")
    assert forced_l3.level == "L3" and forced_l3.forced is True
    assert forced_l3.topology == "chain_review_loop" and forced_l3.hub_mode is None

    assert decide([4, 2, 2, 2], ControllerRules(l3_hub_mode="hybrid")).hub_mode == "hybrid"
    assert decide([4, 2, 2, 2], rules, hub_mode_override="hybrid").hub_mode == "hybrid"
    star_rules = decide([4, 2, 2, 2], rules, hub_mode_override="rules")
    assert star_rules.topology == "star" and star_rules.hub_mode == "rules"


@pytest.mark.parametrize("bad_profile", [[0, 2, 2, 2], [5, 5, 6, 1], [3, 3, 3], [True, 2, 2, 2], ["3", 2, 2, 2]])
def test_decide_rejects_invalid_profile(bad_profile):
    with pytest.raises(ValueError):
        decide(bad_profile, ControllerRules())


def test_decide_rejects_invalid_overrides():
    rules = ControllerRules()
    with pytest.raises(ValueError):
        decide([2, 2, 2, 2], rules, force_level="L5")
    with pytest.raises(ValueError):
        decide([4, 2, 2, 2], rules, topology_override="mesh")
    with pytest.raises(ValueError):
        decide([4, 2, 2, 2], rules, hub_mode_override="invalid")


def test_l4_needs_two_high_axes_and_sits_above_l3():
    rules = ControllerRules()
    for p in itertools.product(range(1, 6), repeat=4):
        decision = decide(list(p), rules)
        high = sum(score >= 4 for score in p)
        assert (decision.level == "L4") == (high >= 2), p
        if decision.level == "L4":
            assert decision.topology is None and decision.hub_mode is None
            assert "C=" in decision.rationale and decision.controller_version == "raac-v2-rules"


def test_force_and_topology_override_with_two_high_axes():
    rules = ControllerRules()
    assert decide([4, 1, 4, 1], rules, force_level="L3").level == "L3"
    auto = decide([4, 1, 4, 1], rules, topology_override="chain")
    assert (auto.level, auto.topology, auto.hub_mode) == ("L4", None, None)
    assert decide([4, 1, 4, 1], ControllerRules(l4_min_high_axes=3)).level == "L3"

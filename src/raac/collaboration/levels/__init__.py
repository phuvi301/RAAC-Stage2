"""Collaboration level implementations."""

from .base import BaseLevel, Level, LevelGraph, Node
from .l1_fixed import (
    L1_FIXED_WORKFLOW,
    L1_LINEAR,
    L1_MAX_ROUNDS,
    L1_REGISTRY_ROLES,
    L1_ROLES,
    L1Config,
    L1Fixed,
    validate_l1_config,
)
from .l2_routing import (
    L2_CATALOG,
    L2_OPTIONAL_ROLES,
    L2_REQUIRED_ROLES,
    L2_ROUTED_LINEAR,
    L2Config,
    L2Routing,
    parse_router_decision,
    validate_l2_config,
)
from .l4_team_formation import L4TeamFormation, TEAM_FORMATION
from .l4_team_policy import L4Config, validate_l4_config

# Levels whose roles are set from the Requirement Analyzer profile: they never run without one.
PROFILE_LEVELS = frozenset({"L2", "L4"})

__all__ = [
    "L1_FIXED_WORKFLOW",
    "L1_LINEAR",
    "L1_MAX_ROUNDS",
    "L1_REGISTRY_ROLES",
    "L1_ROLES",
    "L2_CATALOG",
    "L2_OPTIONAL_ROLES",
    "L2_REQUIRED_ROLES",
    "L2_ROUTED_LINEAR",
    "PROFILE_LEVELS",
    "TEAM_FORMATION",
    "BaseLevel",
    "L1Config",
    "L1Fixed",
    "L2Config",
    "L2Routing",
    "L4Config",
    "L4TeamFormation",
    "Level",
    "LevelGraph",
    "Node",
    "parse_router_decision",
    "validate_l1_config",
    "validate_l2_config",
    "validate_l4_config",
]

"""Macro-Micro orchestration package connecting pre_executor, ra, and collaboration."""

from .config import (
    ControllerRules,
    OrchestrationConfig,
    SnapshotConfig,
    TaskGateConfig,
    load_config,
)
from .controller import LevelDecision, decide
from .runner import auto_approve_handler, run_pipeline, run_single_task
from .store import OrchestrationArtifacts, OrchestrationStateError

__all__ = [
    "ControllerRules",
    "LevelDecision",
    "OrchestrationArtifacts",
    "OrchestrationConfig",
    "OrchestrationStateError",
    "SnapshotConfig",
    "TaskGateConfig",
    "auto_approve_handler",
    "decide",
    "load_config",
    "run_pipeline",
    "run_single_task",
]

"""Backward-compatible re-exports from shared ``raac.collaboration.handoff``."""

from raac.collaboration.handoff import (
    CONTRACT_ROLES,
    IMMUTABLE_CONTRACT_HEADING,
    IMMUTABLE_CONTRACT_HEADINGS,
    _select_task_input,
    extract_immutable_contract,
    prepare_role_request,
    previous_test_summary,
)

__all__ = [
    "CONTRACT_ROLES",
    "IMMUTABLE_CONTRACT_HEADING",
    "IMMUTABLE_CONTRACT_HEADINGS",
    "_select_task_input",
    "extract_immutable_contract",
    "prepare_role_request",
    "previous_test_summary",
]

"""A role may narrate before its report; the report must still satisfy the schema."""

import json

import pytest

from raac.collaboration.levels.l3_collaboration.chain_state import OutputFormatError, parse_role_output

# The Environment role these tests first used was removed (4d2f514); Reviewer has the same kind of
# cross-field rule (approve cannot carry a blocker), so it exercises the same recovery paths.
APPROVE = {"decision": "approve", "summary": "Change verified", "comments": [], "covered_ac_ids": ["AC1"]}


def test_plain_json_is_unchanged():
    assert parse_role_output("Reviewer", json.dumps(APPROVE)).model_dump() == APPROVE


def test_report_after_prose_and_markdown_is_accepted():
    text = ("I've reviewed the change.\n\n**What I checked:**\n- Tests pass in `.venv`\n"
            "- A dict like {\"not\": \"a report\"} appears in the notes.\n\n" + json.dumps(APPROVE))
    assert parse_role_output("Reviewer", text).model_dump() == APPROVE


def test_fenced_json_after_prose_is_accepted():
    text = "Done.\n```json\n" + json.dumps(APPROVE, indent=2) + "\n```\nThat is all."
    assert parse_role_output("Reviewer", text).model_dump() == APPROVE


def test_last_object_that_satisfies_the_schema_wins():
    older = {**APPROVE, "summary": "first attempt"}
    text = json.dumps(older) + "\nCorrection:\n" + json.dumps(APPROVE)
    assert parse_role_output("Reviewer", text).summary == "Change verified"


def test_prose_without_a_report_is_still_an_error():
    with pytest.raises(OutputFormatError):
        parse_role_output("Reviewer", "Everything is fine, trust me.")


def test_object_that_breaks_the_schema_is_still_an_error():
    blocker = {"file": "a.py", "severity": "blocker", "message": "but a blocker"}
    broken = {**APPROVE, "comments": [blocker]}  # approve cannot have blockers
    with pytest.raises(OutputFormatError):
        parse_role_output("Reviewer", "Notes first.\n" + json.dumps(broken))


def test_other_roles_recover_too_and_extra_fields_stay_forbidden():
    advice = {"summary": "ok", "advice": [{"point": "Cache it", "evidence": "a.py:3"}]}
    assert parse_role_output("Advisor", "Here is my advice.\n" + json.dumps(advice)).summary == "ok"
    with pytest.raises(OutputFormatError):
        parse_role_output("Reviewer", "Looks fine.\n" + json.dumps({**APPROVE, "unexpected": 1}))


def test_coder_diff_path_is_not_affected():
    with pytest.raises(OutputFormatError):
        parse_role_output("Coder", "not a diff { \"a\": 1 }")

import json

import pytest

from raac.registry import OutputFormatError, parse_role_output, validate_unified_diff

GOOD_DIFF = (
    "--- a/app/text.py\n"
    "+++ b/app/text.py\n"
    "@@ -10,3 +10,3 @@\n"
    " def slugify(value):\n"
    "-    return value\n"
    "+    return value.strip()\n"
    " \n"
)


# ------------------------------------------------------------------ diff
def test_valid_diff_passes_and_is_normalised():
    assert validate_unified_diff(GOOD_DIFF) == GOOD_DIFF


def test_diff_wrapped_in_a_fence_is_tolerated():
    assert validate_unified_diff("```diff\n" + GOOD_DIFF + "```") == GOOD_DIFF


def test_multi_file_diff_with_git_headers():
    diff = (
        "diff --git a/a.py b/a.py\nindex 111..222 100644\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        "diff --git a/b.py b/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/b.py\n"
        "@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
    )
    assert validate_unified_diff(diff).endswith("+b = 2\n")


def test_no_newline_marker_is_allowed():
    diff = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b\n\\ No newline at end of file\n"
    validate_unified_diff(diff)


@pytest.mark.parametrize(
    "bad, message",
    [
        ("", "empty diff"),
        ("Here is the fix:\n" + GOOD_DIFF, "must start with"),
        (GOOD_DIFF + "\nThat should do it.\n", "unexpected text outside a hunk"),
        ("--- a/f\n+++ b/f\n", "no hunk"),
        ("--- a/f\n@@ -1 +1 @@\n-a\n+b\n", "must be followed by"),
        ("--- a/f\n+++ b/f\n@@ nonsense @@\n-a\n+b\n", "malformed hunk header"),
        ("--- a/f\n+++ b/f\n@@ -1,3 +1,3 @@\n-a\n+b\n", "truncated"),
        ("--- a/f\n+++ b/f\n@@ -1,1 +1,1 @@\n-a\n-b\n+c\n", "more '-' lines"),
        ("--- a/f\n+++ b/f\n@@ -1,1 +1,1 @@\n-a\n+b\n+c\n", "unexpected text outside a hunk"),
        ("--- a/f\n+++ b/f\n@@ -1,1 +1,1 @@\n*a\n", "unexpected line inside hunk"),
    ],
)
def test_invalid_diffs_are_rejected(bad, message):
    with pytest.raises(OutputFormatError, match=message):
        validate_unified_diff(bad)


# ------------------------------------------------------------------ JSON roles
def dump(obj):
    return json.dumps(obj)


ANALYST = {
    "code_context": [{"path": "app/text.py", "symbol": "slugify", "note": "Needs strip"}],
    "conflicts": [],
    "assumptions": [],
    "acceptance_criteria": ["slugify trims whitespace"],
    "constraints": [],
}
PLANNER = {
    "steps": [
        {"id": 1, "description": "a", "files": ["app/text.py"], "ac_ids": ["AC1"]},
        {"id": 2, "description": "b", "files": ["tests/test_text.py"]},
    ]
}
CODER = {"summary": "Trimmed value in slugify", "blockers": []}
TESTER = {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": ["All ok"]}
REVIEWER = {
    "decision": "request_changes",
    "summary": "s",
    "comments": [{"severity": "blocker", "message": "m"}],
}


@pytest.mark.parametrize(
    "role, payload",
    [
        ("analyst", ANALYST),
        ("planner", PLANNER),
        ("coder", CODER),
        ("tester", TESTER),
        ("reviewer", REVIEWER),
    ],
)
def test_valid_json_outputs(role, payload):
    parsed = parse_role_output(role, dump(payload))
    assert parsed.model_dump(exclude_none=False) is not None
    # a single wrapping fence is tolerated
    parse_role_output(role, "```json\n" + dump(payload) + "\n```")


def test_coder_parses_json_contract():
    parsed = parse_role_output("coder", dump(CODER))
    assert parsed.summary == "Trimmed value in slugify"
    assert parsed.blockers == []
    with pytest.raises(OutputFormatError, match="not valid JSON"):
        parse_role_output("coder", GOOD_DIFF)
    with pytest.raises(OutputFormatError, match="Extra inputs"):
        parse_role_output("coder", dump({"summary": "x", "patch": GOOD_DIFF}))


@pytest.mark.parametrize("role", ["analyst", "planner", "coder", "tester", "reviewer"])
def test_non_json_and_non_object_are_rejected(role):
    with pytest.raises(OutputFormatError, match="not valid JSON"):
        parse_role_output(role, "Sure! Here you go")
    with pytest.raises(OutputFormatError, match="must be a JSON object"):
        parse_role_output(role, "[1, 2]")


def test_unknown_role_has_no_contract():
    with pytest.raises(OutputFormatError, match="no output contract"):
        parse_role_output("security", "{}")


def test_analyst_code_anchors_and_empty_defaults():
    empty = parse_role_output("analyst", "{}")
    assert empty.code_context == []
    assert empty.conflicts == []
    with pytest.raises(OutputFormatError):
        parse_role_output("analyst", dump({"code_context": [{"path": "a.py"}]}))


def test_unknown_keys_are_rejected():
    with pytest.raises(OutputFormatError, match="Extra inputs"):
        parse_role_output("analyst", dump({**ANALYST, "notes": "x"}))
    with pytest.raises(OutputFormatError, match="Extra inputs"):
        parse_role_output("tester", dump({**TESTER, "verdict": "pass"}))


def test_planner_ids_and_files():
    with pytest.raises(OutputFormatError, match="consecutive"):
        parse_role_output("planner", dump({"steps": [{"id": 2, "description": "a", "files": ["a.py"]}]}))
    with pytest.raises(OutputFormatError):
        parse_role_output("planner", dump({"steps": [{"id": 1, "description": "a", "files": []}]}))
    with pytest.raises(OutputFormatError):
        parse_role_output("planner", dump({"steps": []}))


def test_tester_failure_scope_validation():
    assert parse_role_output("tester", dump({"failure_scope": "product"})).failure_scope == "product"
    with pytest.raises(OutputFormatError):
        parse_role_output("tester", dump({"failure_scope": "unknown"}))


def test_reviewer_decision_must_match_blockers():
    with pytest.raises(OutputFormatError, match="blocker"):
        parse_role_output("reviewer", dump({"decision": "request_changes", "summary": "s", "comments": []}))
    with pytest.raises(OutputFormatError, match="blocker"):
        parse_role_output(
            "reviewer",
            dump({"decision": "request_changes", "summary": "s", "comments": [{"severity": "minor", "message": "m"}]}),
        )
    blocker = {"decision": "approve", "summary": "s", "comments": [{"severity": "blocker", "message": "m"}]}
    with pytest.raises(OutputFormatError, match="blocker"):
        parse_role_output("reviewer", dump(blocker))
    assert parse_role_output("reviewer", dump({"decision": "approve", "summary": "s"})).comments == []
    assert (
        parse_role_output(
            "reviewer",
            dump({"decision": "approve", "summary": "s", "comments": [{"severity": "minor", "message": "nit"}]}),
        ).decision
        == "approve"
    )
    with pytest.raises(OutputFormatError):
        parse_role_output(
            "reviewer",
            dump({"decision": "request_changes", "summary": "s", "comments": [{"severity": "major", "message": "m"}]}),
        )
    with pytest.raises(OutputFormatError):
        parse_role_output("reviewer", dump({"decision": "maybe", "summary": "s"}))

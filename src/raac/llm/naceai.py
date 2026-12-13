"""Adapter translating between RAAC decision calls and NaceAI's POST /v1/systemone API."""

from __future__ import annotations

import json
from typing import Any

NACE_CLIENT_HEADER = "nace-quickstart/1"
ROUTER_REQUIRED_ROLES = frozenset({"Coder", "Tester"})
ROUTER_ROLE_INSTRUCTIONS = {
    "Analyst": "Should the Analyst role run to specify requirements and acceptance criteria before coding?",
    "Planner": "Should the Planner role run to design a multi-step implementation plan before coding?",
    "Security Reviewer": "Should the Security Reviewer role run to audit security, authentication, permissions, secrets or trust boundaries?",
    "Reviewer": "Should the Reviewer role run to inspect the patch and test report before finishing?",
}
RA_SCALE_CRITERIA = [
    "1 - Minimal",
    "2 - Low",
    "3 - Moderate",
    "4 - High",
    "5 - Very High",
]
HUB_OPTION_CRITERIA = {
    "analyst": "Only if the requirement itself was misread (tests or review contradict the spec); re-running analyst is expensive.",
    "planner": "Create the implementation plan (next step after analyst) or fix a plan that leaves acceptance criteria uncovered.",
    "coder": "Implement the plan or fix failing tests / concrete bugs named by the Reviewer.",
    "tester": "Run tests on the current patch (or re-test after plan/contract changes).",
    "reviewer": "Review the current patch and test results to issue a verdict.",
    "finish": "End the run when work is accepted or more rounds cannot help.",
}


def normalize_nace_usage(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize NaceAI usage counters if returned; SystemOne produces 0 output tokens."""
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    prompt = usage.get("prompt_tokens") if type(usage.get("prompt_tokens")) is int else usage.get("input_tokens")
    completion = usage.get("completion_tokens")
    if type(completion) is not int:
        output_tokens = usage.get("output_tokens")
        completion = output_tokens if type(output_tokens) is int else (0 if type(prompt) is int else None)
    if type(prompt) is not int or prompt < 0 or type(completion) is not int or completion < 0:
        return None
    extra = {
        k: v
        for k, v in usage.items()
        if k not in {"prompt_tokens", "completion_tokens", "input_tokens", "output_tokens"}
    }
    return {"prompt_tokens": prompt, "completion_tokens": completion, **extra}


def _extract_state_and_envelope(messages: list[dict]) -> tuple[Any, dict[str, Any], str]:
    system_chunks: list[str] = []
    user_chunks: list[str] = []
    parsed_envelope: dict[str, Any] = {}
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        if role == "system":
            system_chunks.append(content)
        elif role == "user":
            user_chunks.append(content)
    system_prompt = "\n\n".join(system_chunks).strip()
    raw_user = "\n\n".join(user_chunks).strip()
    if raw_user:
        try:
            candidate = json.loads(raw_user)
            if isinstance(candidate, dict):
                parsed_envelope = candidate
        except ValueError:
            parsed_envelope = {}

    if parsed_envelope:
        # Strip repetitive JSON schema boilerplate from state so Drex focuses on actual task/run state.
        state: Any = {
            key: value
            for key, value in parsed_envelope.items()
            if key not in {"output_format", "output_schema"}
        }
        if system_prompt:
            state["instructions"] = system_prompt
        if not state:
            state = parsed_envelope
    elif len(messages) == 1 and raw_user:
        state = raw_user
    else:
        state = [{"role": m.get("role"), "content": m.get("content")} for m in messages if m.get("content")]
    return state, parsed_envelope, raw_user


def _schema_to_questions(schema: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    questions: dict[str, dict[str, Any]] = {}
    kinds: dict[str, str] = {}
    for name, spec in props.items():
        if not isinstance(spec, dict):
            continue
        desc = str(spec.get("description") or f"Evaluate '{name}'.").strip()
        enum = spec.get("enum")
        if isinstance(enum, list) and 1 <= len(enum) <= 255 and all(isinstance(x, str) for x in enum):
            questions[name] = {
                "type": "choice",
                "instructions": desc,
                "criteria": {opt: opt for opt in enum},
            }
            kinds[name] = "choice"
        elif spec.get("type") == "boolean":
            questions[name] = {"type": "noul", "instructions": desc}
            kinds[name] = "noul"
        elif (
            spec.get("type") == "integer"
            and isinstance(spec.get("minimum"), int)
            and isinstance(spec.get("maximum"), int)
            and 2 <= (spec["maximum"] - spec["minimum"] + 1) <= 255
        ):
            lo, hi = spec["minimum"], spec["maximum"]
            questions[name] = {
                "type": "score",
                "instructions": desc,
                "criteria": [str(i) for i in range(lo, hi + 1)],
            }
            kinds[name] = f"score:{lo}:{hi}"
    return questions, kinds


def _role_slug(role: str) -> str:
    return role.strip().lower().replace(" ", "_")


def _router_catalog(schema: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Derive Router catalog and optional roles from output_schema or agent_contracts.ROUTABLE_ROLES."""
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    selected_spec = props.get("selected_roles") if isinstance(props.get("selected_roles"), dict) else {}
    items = selected_spec.get("items") if isinstance(selected_spec.get("items"), dict) else {}
    enum = items.get("enum")
    if isinstance(enum, list) and enum and all(isinstance(r, str) for r in enum):
        catalog = tuple(enum)
    else:
        from raac.common.agent_contracts import ROUTABLE_ROLES

        catalog = tuple(ROUTABLE_ROLES)
    optional = tuple(role for role in catalog if role not in ROUTER_REQUIRED_ROLES)
    return catalog, optional


def build_systemone_request(payload: dict[str, Any], context: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Build a NaceAI /v1/systemone request body and decoding metadata from a Chat-style payload."""
    model = str(payload["model"])
    messages = list(payload.get("messages") or [])
    state, envelope, raw_user = _extract_state_and_envelope(messages)
    artifacts = envelope.get("artifacts") if isinstance(envelope.get("artifacts"), dict) else {}
    schema = envelope.get("output_schema") if isinstance(envelope.get("output_schema"), dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    role_id = str(context.get("agent_id") or context.get("role") or "").strip().lower()

    explicit_questions = context.get("nace_questions") or payload.get("questions")
    if isinstance(explicit_questions, dict) and explicit_questions:
        return {"model": model, "state": state, "questions": explicit_questions}, "explicit", {}

    if role_id == "hub" or ("next" in props and "allowed" in artifacts):
        allowed = [str(opt) for opt in (artifacts.get("allowed") or ["analyst", "planner", "coder", "tester", "reviewer", "finish"])]
        summary = artifacts.get("summary") if isinstance(artifacts.get("summary"), dict) else {}
        hub_state = dict(state) if isinstance(state, dict) else {"raw": state}
        progress = summary.get("progress") if isinstance(summary.get("progress"), dict) else {}
        hub_state["workflow_progress"] = {
            "spec_ready": "planner" in allowed,
            "plan_ready": progress.get("plan_ready", "coder" in allowed or "tester" in allowed),
            "patch_ready": progress.get("patch_ready", "tester" in allowed),
            "tests_ready": summary.get("tests") is not None,
            "review_ready": summary.get("review") is not None,
        }
        questions = {
            "next": {
                "type": "choice",
                "instructions": "Choose the single best next role from allowed options to move the software engineering workflow forward based on instructions, workflow_progress, and summary.",
                "criteria": {opt: HUB_OPTION_CRITERIA.get(opt, f"Dispatch {opt}") for opt in allowed},
            }
        }
        return {"model": model, "state": hub_state, "questions": questions}, "hub", {"allowed": allowed}

    if role_id == "router" or "selected_roles" in props:
        catalog, optional_roles = _router_catalog(schema)
        questions = {
            f"include_{_role_slug(role)}": {
                "type": "noul",
                "instructions": ROUTER_ROLE_INSTRUCTIONS.get(role, f"Should the {role} role run for this task?"),
            }
            for role in optional_roles
        }
        return (
            {"model": model, "state": state, "questions": questions},
            "router",
            {"catalog": list(catalog), "optional": list(optional_roles)},
        )

    if role_id == "requirement_analyzer" or {
        "complexity",
        "testability",
        "security",
        "architecture_impact",
    }.issubset(props):
        from raac.ra.contracts import AXES, AXIS_FACTORS

        questions = {}
        for axis in AXES:
            label = axis.replace("_", " ")
            questions[f"{axis}_score"] = {
                "type": "score",
                "instructions": f"Rate the {label} of this software task from 1 (Minimal) to 5 (Very High).",
                "criteria": list(RA_SCALE_CRITERIA),
            }
            questions[f"{axis}_factor"] = {
                "type": "choice",
                "instructions": f"Select the primary {label} factor driving this task.",
                "criteria": {factor: factor.replace("_", " ") for factor in AXIS_FACTORS[axis]},
            }
        return {"model": model, "state": state, "questions": questions}, "requirement_analyzer", {"axes": list(AXES)}

    if props:
        questions, kinds = _schema_to_questions(schema)
        if questions:
            return {"model": model, "state": state, "questions": questions}, "schema", {"kinds": kinds}

    prompt_text = raw_user[:1000] if raw_user else "Evaluate the provided state."
    questions = {
        "decision": {
            "type": "noul",
            "instructions": prompt_text,
        }
    }
    return {"model": model, "state": state, "questions": questions}, "generic", {}


def answers_to_completion_payload(
    data: dict[str, Any],
    *,
    model: str,
    mode: str,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Convert NaceAI /v1/systemone JSON response into a standard Completion response payload."""
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise TypeError("NaceAI response is missing 'answers' object")
    answers = data["answers"]
    served_model = str(data.get("model") or model)

    if mode == "hub":
        ans = answers.get("next")
        if not isinstance(ans, dict) or not isinstance(ans.get("choice"), str):
            raise TypeError("NaceAI hub response missing choice")
        choice = ans["choice"]
        confidence = ans.get("confidence")
        conf_txt = f" (confidence={float(confidence):.2f})" if isinstance(confidence, (int, float)) else ""
        content_obj: Any = {
            "next": choice,
            "reason": f"NaceAI {served_model} selected '{choice}'{conf_txt}.",
            "note": "",
        }
    elif mode == "router":
        catalog = tuple(meta.get("catalog") or ())
        optional_roles = tuple(meta.get("optional") or ())
        if not catalog:
            catalog, optional_roles = _router_catalog({})
        selected_optional: set[str] = set()
        skipped: list[dict[str, str]] = []
        scores_summary: list[str] = []
        for role in optional_roles:
            key = f"include_{_role_slug(role)}"
            ans = answers.get(key)
            if not isinstance(ans, dict) or not isinstance(ans.get("noul"), (int, float)):
                raise TypeError(f"NaceAI router response missing noul for '{key}'")
            prob = float(ans["noul"])
            scores_summary.append(f"{role}={prob:.2f}")
            if prob >= 0.5:
                selected_optional.add(role)
            else:
                skipped.append({"role": role, "reason": f"NaceAI {served_model} noul={prob:.2f} < 0.50"})
        selected = [role for role in catalog if role in ROUTER_REQUIRED_ROLES or role in selected_optional]
        content_obj = {
            "selected_roles": selected,
            "skipped": skipped,
            "reason": f"NaceAI {served_model} routing ({', '.join(scores_summary)}).",
        }
    elif mode == "requirement_analyzer":
        from raac.ra.contracts import AXIS_FACTORS

        profile: dict[str, Any] = {}
        parts: list[str] = []
        for axis in meta.get("axes", ()):
            s_ans = answers.get(f"{axis}_score")
            f_ans = answers.get(f"{axis}_factor")
            if not isinstance(s_ans, dict) or not isinstance(s_ans.get("score"), (int, float)):
                raise TypeError(f"NaceAI RA response missing score for '{axis}'")
            if not isinstance(f_ans, dict) or not isinstance(f_ans.get("choice"), str):
                raise TypeError(f"NaceAI RA response missing factor choice for '{axis}'")
            score = max(1, min(5, round(float(s_ans["score"])) + 1))
            factor = f_ans["choice"]
            if factor not in AXIS_FACTORS[axis]:
                raise ValueError(f"NaceAI RA response returned invalid factor {factor!r} for '{axis}'")
            conf = float(s_ans.get("confidence", 0.7))
            conf = max(0.0, min(1.0, conf))
            profile[axis] = {
                "score": score,
                "factors": [factor],
                "evidence": f"NaceAI {served_model} rated {axis}={score}/5 (confidence={conf:.2f}, factor={factor}).",
                "confidence": conf,
            }
            parts.append(f"{axis}={score}")
        profile["summary"] = f"NaceAI {served_model} assessment: {', '.join(parts)}."
        content_obj = profile
    elif mode == "schema":
        out: dict[str, Any] = {}
        for name, kind in meta.get("kinds", {}).items():
            ans = answers.get(name)
            if not isinstance(ans, dict):
                raise TypeError(f"NaceAI schema response missing '{name}'")
            if kind == "choice":
                out[name] = ans["choice"]
            elif kind == "noul":
                out[name] = float(ans["noul"]) >= 0.5
            elif kind.startswith("score:"):
                _, lo_s, hi_s = kind.split(":")
                lo, hi = int(lo_s), int(hi_s)
                out[name] = max(lo, min(hi, round(float(ans["score"])) + lo))
        content_obj = out
    else:
        content_obj = answers

    usage = normalize_nace_usage(data)
    result: dict[str, Any] = {
        "model": served_model,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(content_obj, ensure_ascii=False),
                },
            }
        ],
    }
    if usage is not None:
        result["usage"] = usage
    return result

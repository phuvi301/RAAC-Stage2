"""Tests for ReasoningClient, DecisionClient, 9router provider, and LLMClient routing."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml
from pydantic import SecretStr, ValidationError

from raac.common.errors import RunGuardError
from raac.llm import (
    DECISION_ROLES,
    NACE_DEFAULT_BASE_URL,
    DecisionClient,
    LLMClient,
    LLMConfig,
    LLMError,
    ModelProfile,
    ModelTierConfig,
    NaceAIProvider,
    NineRouterProvider,
    ReasoningClient,
    create_provider,
    infer_model_kind,
    load_dotenv,
    load_llm_config,
)

ROOT = Path(__file__).resolve().parents[3]


def _ctx(agent_id: str = "coder", **extra) -> dict:
    return {
        "run_id": "llm-split-run",
        "task_id": "task-1",
        "level": "L3",
        "agent_id": agent_id,
        "registry_version": "test-v1",
        "prompt_version": "p-v1",
        "provenance": {},
        **extra,
    }


def _ok_response(model_name: str, content: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": f"served-{model_name}",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


def test_decision_falls_back_to_reasoning_when_no_decision_model_configured():
    cfg = LLMConfig(
        model="reason-model",
        temperature=0.3,
        max_tokens=16384,
        base_url="http://127.0.0.1:20128/v1",
        api_key=SecretStr("reason-secret"),
        decision=ModelTierConfig(provider="9router", model=""),
    )
    reasoning = cfg.effective_reasoning()
    decision = cfg.effective_decision()

    assert reasoning.provider == "9router"
    assert reasoning.model == "reason-model"
    assert decision.provider == "9router"
    assert decision.model == "reason-model"
    assert decision.temperature == 0.3
    assert decision.max_tokens == 16384
    assert decision.base_url == "http://127.0.0.1:20128/v1"
    assert decision.api_key.get_secret_value() == "reason-secret"
    assert decision.fallback_to_reasoning is True


def test_deployed_llm_yaml_has_reasoning_9router_and_decision_naceai():
    with patch.dict(os.environ, {"NACE_API_KEY": "nace-test-key"}, clear=True):
        cfg = load_llm_config(ROOT / "configs/llm.yaml")
    reasoning = cfg.effective_reasoning()
    decision = cfg.effective_decision()
    assert reasoning.provider == "9router"
    assert decision.provider == "naceai"
    assert decision.base_url == NACE_DEFAULT_BASE_URL
    assert decision.model == "drex-max-v1.2"
    assert decision.fallback_to_reasoning is False
    assert cfg.resolve_model("default", role_id="router").model == "drex-max-v1.2"
    assert cfg.resolve_model("default", role_id="coder").model == reasoning.model

    # Without NACE_API_KEY / DECISION_LLM_API_KEY, decision falls back to reasoning.
    with patch.dict(os.environ, {"LLM_API_KEY": "router-only-key"}, clear=True):
        fallback_cfg = load_llm_config(ROOT / "configs/llm.yaml")
    fb_reasoning = fallback_cfg.effective_reasoning()
    fb_decision = fallback_cfg.effective_decision()
    assert fb_decision.provider == fb_reasoning.provider == "9router"
    assert fb_decision.base_url == fb_reasoning.base_url
    assert fb_decision.model == fb_reasoning.model
    assert fb_decision.api_key.get_secret_value() == "router-only-key"
    assert fb_decision.fallback_to_reasoning is True
    assert fallback_cfg.resolve_model("default", role_id="router").model == fb_reasoning.model


def test_explicit_decision_model_and_params_override_reasoning():
    cfg = LLMConfig(
        model="cc/claude-opus-5-5",
        temperature=0.2,
        max_tokens=32768,
        decision=ModelTierConfig(
            provider="9router",
            model="ds/deepseek-v4.1-flash",
            temperature=0.0,
            max_tokens=4096,
        ),
    )
    decision = cfg.effective_decision()
    assert decision.fallback_to_reasoning is False
    assert decision.model == "ds/deepseek-v4.1-flash"
    assert decision.temperature == 0.0
    assert decision.max_tokens == 4096

    resolved = cfg.resolve_role_models({
        "router": "default",
        "hub": "default",
        "requirement_analyzer": "default",
        "team_manager": "default",
        "coordinator": "default",
        "coder": "default",
        "analyst": "default",
    })
    for role in DECISION_ROLES:
        assert resolved[role].model == "ds/deepseek-v4.1-flash"
        assert resolved[role].max_tokens == 4096
    assert resolved["coder"].model == "cc/claude-opus-5-5"
    assert resolved["analyst"].max_tokens == 32768


def test_infer_model_kind_and_invalid_values():
    for role in ("router", "hub", "requirement_analyzer", "team_manager", "coordinator", "Router", "HUB"):
        assert infer_model_kind(role) == "decision"
    for role in ("analyst", "planner", "coder", "tester", "reviewer", "environment", "clarifier"):
        assert infer_model_kind(role) == "reasoning"
    assert infer_model_kind("coder", model_kind="decision") == "decision"
    assert infer_model_kind("router", model_kind="reasoning") == "reasoning"
    with pytest.raises(ValueError, match="Unknown model kind"):
        infer_model_kind("coder", model_kind="invalid")


def test_invalid_provider_and_yaml_secrets_are_rejected(tmp_path):
    with pytest.raises(ValidationError):
        LLMConfig(provider="unknown-provider", model="m")
    with pytest.raises(ValidationError):
        LLMConfig(model="m", decision={"provider": "unknown-provider"})

    for section in ("reasoning", "decision"):
        path = tmp_path / f"{section}.yaml"
        path.write_text(yaml.safe_dump({"model": "m", section: {"api_key": "leaked"}}), encoding="utf-8")
        with pytest.raises(ValueError, match="never in YAML"):
            load_llm_config(path)


def test_dotenv_and_load_llm_config_separate_decision_env(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "LLM_API_KEY=reason-key\n"
        "LLM_MODEL=reason-m\n"
        "DECISION_LLM_API_KEY=decision-key\n"
        "DECISION_LLM_BASE_URL=http://127.0.0.1:29999/v1/\n"
        "DECISION_LLM_MODEL=decision-m\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "llm.yaml"
    yaml_path.write_text(yaml.safe_dump({"version": "llm-v4", "model": "yaml-m"}), encoding="utf-8")

    with patch.dict(os.environ, {}, clear=True):
        load_dotenv(dotenv)
        cfg = load_llm_config(yaml_path)

    r = cfg.effective_reasoning()
    d = cfg.effective_decision()
    assert r.model == "reason-m"
    assert r.base_url == "http://127.0.0.1:20128/v1"
    assert r.api_key.get_secret_value() == "reason-key"
    assert d.model == "decision-m"
    assert d.base_url == "http://127.0.0.1:29999/v1"
    assert d.api_key.get_secret_value() == "decision-key"
    assert d.fallback_to_reasoning is False
    assert cfg.all_secrets() == ("reason-key", "decision-key")
    serialized = json.dumps(cfg.model_dump(mode="json"))
    assert "reason-key" not in serialized and "decision-key" not in serialized


@pytest.mark.asyncio
async def test_llm_client_routes_decision_and_reasoning_and_shares_provider_when_identical(tmp_path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), request.headers.get("authorization"), body["model"], body["max_tokens"]))
        return _ok_response(body["model"])

    cfg = LLMConfig(
        model="reason-model",
        max_tokens=8000,
        api_key=SecretStr("shared-secret"),
        decision=ModelTierConfig(model="decision-model", max_tokens=1024),
    )
    client = LLMClient(cfg, log_path=tmp_path / "llm.jsonl", transport=httpx.MockTransport(handler))
    try:
        assert isinstance(client.reasoning, ReasoningClient)
        assert isinstance(client.decision, DecisionClient)
        assert isinstance(client.reasoning.provider, NineRouterProvider)
        assert client.reasoning.provider is client.decision.provider

        await client.complete([], context=_ctx("router"))
        await client.complete([], context=_ctx("coder"))
        await client.complete([], context=_ctx("hub"))
        await client.complete([], context=_ctx("coder"), model_kind="decision")
    finally:
        await client.aclose()

    assert [(m, t) for _, _, m, t in seen] == [
        ("decision-model", 1024),
        ("reason-model", 8000),
        ("decision-model", 1024),
        ("decision-model", 1024),
    ]
    assert client.usage.snapshot(run_id="llm-split-run")["total_tokens"] == 60

    events = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(e["model_kind"], e["provider"], e["fallback_to_reasoning"]) for e in events] == [
        ("decision", "9router", False),
        ("reasoning", "9router", False),
        ("decision", "9router", False),
        ("decision", "9router", False),
    ]
    assert "shared-secret" not in (tmp_path / "llm.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_llm_client_supports_separate_decision_endpoint_and_key_redaction(tmp_path):
    reasoning_calls = []
    decision_calls = []

    def reason_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        reasoning_calls.append((str(request.url), request.headers.get("authorization"), body["model"]))
        return _ok_response(body["model"], content="reason-secret-key leaked")

    def decision_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        decision_calls.append((str(request.url), request.headers.get("authorization"), body["model"]))
        return _ok_response(body["model"], content="decision-secret-key leaked")

    cfg = LLMConfig(
        model="reason-model",
        base_url="http://reason.invalid/v1",
        api_key=SecretStr("reason-secret-key"),
        decision=ModelTierConfig(
            provider="9router",
            base_url="http://decision.invalid/v1",
            api_key=SecretStr("decision-secret-key"),
            model="decision-model",
        ),
    )
    client = LLMClient(
        cfg,
        log_path=tmp_path / "llm.jsonl",
        transport=httpx.MockTransport(reason_handler),
        decision_transport=httpx.MockTransport(decision_handler),
        trace_content=True,
    )
    try:
        assert client.reasoning.provider is not client.decision.provider
        await client.complete([], context=_ctx("requirement_analyzer"))
        await client.complete([], context=_ctx("planner"))
    finally:
        await client.aclose()

    assert decision_calls == [("http://decision.invalid/v1/chat/completions", "Bearer decision-secret-key", "decision-model")]
    assert reasoning_calls == [("http://reason.invalid/v1/chat/completions", "Bearer reason-secret-key", "reason-model")]

    raw_log = (tmp_path / "llm.jsonl").read_text(encoding="utf-8")
    assert "reason-secret-key" not in raw_log
    assert "decision-secret-key" not in raw_log


@pytest.mark.asyncio
async def test_standalone_decision_and_reasoning_clients_and_shared_usage_guard(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m-b"}, {"id": "m-a"}]})
        body = json.loads(request.content)
        return _ok_response(body["model"])

    cfg = LLMConfig(model="reason-only")
    dec = DecisionClient(cfg, log_path=tmp_path / "dec.jsonl", transport=httpx.MockTransport(handler))
    rea = ReasoningClient(cfg, log_path=tmp_path / "rea.jsonl", transport=httpx.MockTransport(handler))
    try:
        assert await dec.list_models() == ["m-a", "m-b"]
        res_d = await dec.complete([], context=_ctx("router"))
        res_r = await rea.complete([], context=_ctx("coder"))
        assert res_d.model == "served-reason-only"
        assert res_r.model == "served-reason-only"
    finally:
        await dec.aclose()
        await rea.aclose()

    dec_log = json.loads((tmp_path / "dec.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert dec_log["model_kind"] == "decision" and dec_log["fallback_to_reasoning"] is True
    rea_log = json.loads((tmp_path / "rea.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rea_log["model_kind"] == "reasoning" and rea_log["fallback_to_reasoning"] is False


@pytest.mark.asyncio
async def test_missing_usage_in_decision_blocks_subsequent_reasoning_call(tmp_path):
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

    cfg = LLMConfig(model="reason-m", decision=ModelTierConfig(model="decision-m"))
    client = LLMClient(cfg, log_path=tmp_path / "llm.jsonl", transport=httpx.MockTransport(handler))
    try:
        await client.complete([], context=_ctx("router"))
        with pytest.raises(RunGuardError):
            await client.complete([], context=_ctx("coder"))
    finally:
        await client.aclose()
    assert calls == 1


def test_create_provider_rejects_unknown_provider():
    tier = LLMConfig(model="m").effective_reasoning().model_copy(update={"provider": "other"})
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        create_provider(tier)
    with pytest.raises(LLMError):
        raise LLMError("safe")


def test_naceai_config_dotenv_and_no_9router_secret_leak(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("LLM_API_KEY=router-only-secret\nNACE_API_KEY=nace-secret-xyz\n", encoding="utf-8")
    with patch.dict(os.environ, {}, clear=True):
        load_dotenv(dotenv)
        cfg = load_llm_config(ROOT / "configs/llm.yaml")
    r = cfg.effective_reasoning()
    d = cfg.effective_decision()
    assert r.provider == "9router" and r.api_key.get_secret_value() == "router-only-secret"
    assert d.provider == "naceai" and d.base_url == "https://console.nace.ai/v1"
    assert d.api_key.get_secret_value() == "nace-secret-xyz"
    assert cfg.all_secrets() == ("router-only-secret", "nace-secret-xyz")

    # Even if provider is naceai, empty decision.model triggers reasoning override.
    fallback_cfg = LLMConfig(
        model="reason-m",
        api_key=SecretStr("router-only-secret"),
        decision=ModelTierConfig(provider="naceai", model=""),
    )
    fb_dec = fallback_cfg.effective_decision()
    assert fb_dec.fallback_to_reasoning is True
    assert fb_dec.provider == "9router"
    assert fb_dec.model == "reason-m"
    assert fb_dec.base_url == "http://127.0.0.1:20128/v1"


@pytest.mark.asyncio
async def test_naceai_provider_direct_evaluate_systemone(tmp_path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((
            request.method,
            str(request.url),
            request.headers.get("authorization"),
            request.headers.get("x-nace-client"),
            json.loads(request.content),
        ))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "is_urgent": {"type": "noul", "noul": 0.94},
                }
            },
        )

    cfg = LLMConfig(
        model="cc/claude-opus-5-5",
        decision=ModelTierConfig(
            provider="naceai",
            base_url="https://console.nace.ai/v1",
            api_key=SecretStr("nace-key-123"),
            model="drex-max-v1.2",
        ),
    )
    client = DecisionClient(cfg, log_path=tmp_path / "dec.jsonl", transport=httpx.MockTransport(handler))
    try:
        assert isinstance(client.provider, NaceAIProvider)
        answers = await client.evaluate(
            "Help! My payouts have been failing for 3 days.",
            {"is_urgent": {"type": "noul", "instructions": "Does this convey urgency?"}},
        )
    finally:
        await client.aclose()

    assert answers == {"is_urgent": {"type": "noul", "noul": 0.94}}
    assert seen == [(
        "POST",
        "https://console.nace.ai/v1/systemone",
        "Bearer nace-key-123",
        "nace-quickstart/1",
        {
            "model": "drex-max-v1.2",
            "state": "Help! My payouts have been failing for 3 days.",
            "questions": {"is_urgent": {"type": "noul", "instructions": "Does this convey urgency?"}},
        },
    )]
    assert "nace-key-123" not in (tmp_path / "dec.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_naceai_bridges_hub_router_ra_and_keeps_9router_reasoning_unblocked(tmp_path):
    nace_requests = []
    router_requests = []

    def nace_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        nace_requests.append(body)
        qs = body["questions"]
        if "next" in qs:
            return httpx.Response(200, json={"answers": {"next": {"type": "choice", "choice": "coder", "confidence": 0.91}}})
        if "include_analyst" in qs:
            return httpx.Response(200, json={"answers": {
                "include_analyst": {"type": "noul", "noul": 0.85},
                "include_planner": {"type": "noul", "noul": 0.20},
                "include_security_reviewer": {"type": "noul", "noul": 0.10},
                "include_reviewer": {"type": "noul", "noul": 0.72},
            }})
        # RequirementAnalyzer 4-axis questions
        answers = {}
        for axis in ("complexity", "testability", "security", "architecture_impact"):
            first_factor = next(iter(qs[f"{axis}_factor"]["criteria"]))
            answers[f"{axis}_score"] = {"type": "score", "score": 2.0, "confidence": 0.88}
            answers[f"{axis}_factor"] = {"type": "choice", "choice": first_factor, "confidence": 0.88}
        return httpx.Response(200, json={"answers": answers})

    def reasoning_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        router_requests.append(body["model"])
        return _ok_response(body["model"], content="reasoning ok")

    cfg = LLMConfig(
        model="cc/claude-opus-5-5",
        api_key=SecretStr("reason-secret"),
        decision=ModelTierConfig(
            provider="naceai",
            api_key=SecretStr("nace-secret"),
            model="drex-max-v1.2",
        ),
    )
    client = LLMClient(
        cfg,
        log_path=tmp_path / "llm.jsonl",
        transport=httpx.MockTransport(reasoning_handler),
        decision_transport=httpx.MockTransport(nace_handler),
    )
    try:
        hub_res = await client.complete(
            [
                {"role": "system", "content": "You are the Hub. Move the run forward."},
                {"role": "user", "content": json.dumps({"artifacts": {"allowed": ["analyst", "planner"], "summary": {"rounds": {"completed": 0, "max": 3}}}})},
            ],
            context=_ctx("hub"),
        )
        router_res = await client.complete(
            [{"role": "user", "content": json.dumps({"requirement": "Fix bug", "output_schema": {"properties": {"selected_roles": {}}}})}],
            context=_ctx("router"),
        )
        ra_res = await client.complete(
            [{"role": "user", "content": json.dumps({"artifacts": {"task": {"id": "T1"}}})}],
            context=_ctx("requirement_analyzer"),
        )
        # Reasoning call after NaceAI decision calls (even without NaceAI usage) must NOT be blocked.
        coder_res = await client.complete([{"role": "user", "content": "Implement fix"}], context=_ctx("coder"))
    finally:
        await client.aclose()

    hub_json = json.loads(hub_res.message["content"])
    assert hub_json["next"] == "coder"
    hub_req = nace_requests[0]
    assert hub_req["state"]["instructions"] == "You are the Hub. Move the run forward."
    assert hub_req["state"]["workflow_progress"]["spec_ready"] is True
    assert hub_req["state"]["workflow_progress"]["plan_ready"] is False
    assert "next step after analyst" in hub_req["questions"]["next"]["criteria"]["planner"]

    router_json = json.loads(router_res.message["content"])
    from raac.common.agent_contracts import RouterOutput

    parsed_router = RouterOutput.model_validate(router_json)
    assert parsed_router.selected_roles == ["Analyst", "Coder", "Tester", "Reviewer"]
    assert [s.role for s in parsed_router.skipped] == ["Planner", "Security Reviewer"]

    ra_json = json.loads(ra_res.message["content"])
    assert ra_json["complexity"]["score"] == 3  # 0-based score 2.0 -> 3 on 1..5 scale
    assert ra_json["security"]["score"] == 3

    assert coder_res.message["content"] == "reasoning ok"
    assert router_requests == ["cc/claude-opus-5-5"]
    assert len(nace_requests) == 3
    snap = client.usage.snapshot(run_id="llm-split-run")
    assert snap["calls"] == 4
    assert snap["usage_complete"] is True
    assert snap["total_tokens"] == 15  # 10 + 5 from reasoning call


def test_naceai_preserves_progress_when_stall_blocks_coder_and_tester():
    from raac.llm.naceai import build_systemone_request

    summary = {"progress": {"plan_ready": True, "patch_ready": True, "coder_stalled": True}}
    envelope = {"artifacts": {"allowed": ["planner", "reviewer"], "summary": summary}}
    body, _, _ = build_systemone_request(
        {"model": "mock", "messages": [{"role": "user", "content": json.dumps(envelope)}]},
        {"agent_id": "hub"},
    )
    assert body["state"]["workflow_progress"]["plan_ready"]
    assert body["state"]["workflow_progress"]["patch_ready"]
    assert body["state"]["artifacts"]["summary"] == summary


def test_naceai_router_derives_roles_dynamically_from_schema():
    from raac.llm.naceai import answers_to_completion_payload, build_systemone_request

    payload = {
        "model": "drex-max-v1.2",
        "messages": [
            {
                "role": "user",
                "content": json.dumps({
                    "requirement": "Optimize query",
                    "output_schema": {
                        "properties": {
                            "selected_roles": {
                                "items": {"enum": ["Analyst", "Coder", "Tester", "Performance Reviewer", "Reviewer"]},
                            }
                        }
                    },
                }),
            }
        ],
    }
    req, mode, meta = build_systemone_request(payload, {"agent_id": "router"})
    assert mode == "router"
    assert set(req["questions"]) == {"include_analyst", "include_performance_reviewer", "include_reviewer"}

    converted = answers_to_completion_payload(
        {
            "answers": {
                "include_analyst": {"type": "noul", "noul": 0.2},
                "include_performance_reviewer": {"type": "noul", "noul": 0.8},
                "include_reviewer": {"type": "noul", "noul": 0.7},
            }
        },
        model="drex-max-v1.2",
        mode=mode,
        meta=meta,
    )
    out = json.loads(converted["choices"][0]["message"]["content"])
    assert out["selected_roles"] == ["Coder", "Tester", "Performance Reviewer", "Reviewer"]
    assert [s["role"] for s in out["skipped"]] == ["Analyst"]



@pytest.mark.asyncio
async def test_reasoning_effort_is_sent_only_for_profiles_that_set_it(tmp_path):
    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        return _ok_response("m")

    config = LLMConfig(model="m", profiles={
        "coder": ModelProfile(model="m", reasoning_effort="medium"), "planner": ModelProfile(model="m")})
    client = LLMClient(config, log_path=tmp_path / "llm.jsonl", transport=httpx.MockTransport(reply))
    for ref in ("coder", "planner"):
        await client.complete([{"role": "user", "content": "hi"}], context=_ctx(), model_ref=ref)
    await client.aclose()

    assert sent[0]["reasoning_effort"] == "medium"
    assert "reasoning_effort" not in sent[1]

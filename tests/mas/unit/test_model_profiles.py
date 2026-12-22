"""Role model resolution, HTTP payloads and shared usage guards."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import yaml
from pydantic import SecretStr, ValidationError

from raac.common.errors import RunGuardError
from raac.llm.client import LLMClient, LLMError
from raac.llm.config import DECISION_ROLES, LLMConfig, ModelProfile, load_dotenv, load_llm_config
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]


def call_context(agent="analyst"):
    return {"run_id": "profiles-run", "task_id": "task", "level": "L3", "agent_id": agent,
            "registry_version": "test", "prompt_version": "test", "provenance": {}}


def test_profile_inherits_parameters_without_changing_default():
    config = LLMConfig(model="base-id", temperature=0.2, max_tokens=1000,
                       profiles={"coding": {"model": "provider/code-id", "temperature": 0.0}})
    assert config.resolve_model("coding").model_dump() == {
        "model": "provider/code-id", "temperature": 0.0, "max_tokens": 1000}
    assert config.resolve_model().model_dump() == {
        "model": "base-id", "temperature": 0.2, "max_tokens": 1000}


def test_named_profiles_can_run_without_a_default_model():
    config = LLMConfig(profiles={"coding": {"model": "code-id"}})
    assert config.resolve_role_models({"coder": "coding"})["coder"].model == "code-id"
    with pytest.raises(ValueError, match="analyst.*LLM_MODEL.*reviewer"):
        config.resolve_role_models({"analyst": "default", "coder": "coding", "reviewer": "missing"})


@pytest.mark.parametrize("profile", [
    {}, {"model": " "}, {"model": 42}, {"model": "id", "max_tokens": 0},
    {"model": "id", "max_tokens": "100"}, {"model": "id", "temperature": 3.0},
    {"model": "id", "temperature": float("nan")},
    {"model": "id", "api_key": "forbidden"}, {"model": "id", "base_url": "http://other"},
])
def test_invalid_or_secret_profile_fields_are_rejected(profile):
    with pytest.raises(ValidationError):
        LLMConfig(profiles={"coding": profile})


@pytest.mark.parametrize("name", ["default", "Bad", "../coding", ""])
def test_profile_names_are_validated_and_default_is_reserved(name):
    with pytest.raises(ValidationError):
        LLMConfig(profiles={name: {"model": "id"}})


def test_cli_and_environment_override_only_default_model(tmp_path):
    path = tmp_path / "llm.yaml"
    path.write_text(yaml.safe_dump({"model": "yaml-model", "profiles": {
        "coding": {"model": "fixed-code", "max_tokens": 8000}}}))
    with patch.dict(os.environ, {"LLM_MODEL": "env-model", "LLM_API_KEY": "test-private"}, clear=True):
        assert load_llm_config(path).resolve_model().model == "env-model"
        config = load_llm_config(path, model="cli-model")
        assert config.resolve_model().model == "cli-model"
        assert config.resolve_model("coding").model == "fixed-code"
        assert config.resolve_model("coding").max_tokens == 8000
        assert "test-private" not in json.dumps(config.model_dump())
    with patch.dict(os.environ, {}, clear=True):
        assert load_llm_config(path).resolve_model().model == "yaml-model"


@pytest.mark.parametrize("model", ["provider/env-model", ""])
def test_deployed_roles_use_default_model_from_dotenv(tmp_path, model):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"LLM_MODEL={model}\n")
    with patch.dict(os.environ, {}, clear=True):
        load_dotenv(dotenv)
        config = load_llm_config(ROOT / "configs/llm.yaml")
        registry = load_registry(ROOT / "registry")
        models = config.resolve_role_models({role.id: role.model.ref for role in registry.roles.values()})
    raw = yaml.safe_load((ROOT / "configs/llm.yaml").read_text())
    expected = model or raw["model"]
    named = {role_id: profile["model"] for role_id, profile in (raw.get("profiles") or {}).items()}
    assert set(models) == set(registry.roles)
    # Without NACE_API_KEY / DECISION_LLM_API_KEY, decision roles fall back to reasoning.
    for role_id, settings in models.items():
        assert settings.model == named.get(role_id, expected)

    with patch.dict(os.environ, {"NACE_API_KEY": "nace-test-key"}, clear=True):
        load_dotenv(dotenv)
        config_with_key = load_llm_config(ROOT / "configs/llm.yaml")
        models_with_key = config_with_key.resolve_role_models({role.id: role.model.ref for role in registry.roles.values()})
    decision_model = (raw.get("decision") or {}).get("model") or expected
    for role_id, settings in models_with_key.items():
        assert settings.model == (decision_model if role_id in DECISION_ROLES else named.get(role_id, expected))


def test_profile_named_after_a_role_applies_when_its_ref_is_default():
    config = LLMConfig(model="shared", profiles={"coder": ModelProfile(model="coder-model")})
    assert config.role_ref("coder", "default") == "coder"
    assert config.resolve_model(config.role_ref("coder", "default")).model == "coder-model"
    assert config.role_ref("tester", "default") == "default"  # no profile: shared model, as before
    assert config.role_ref("coder", "override_coder") == "override_coder"  # explicit refs still win
    overridden, refs = config.with_role_overrides({"coder": "picked-in-ui"})
    assert overridden.resolve_model(refs["coder"]).model == "picked-in-ui"


def test_loader_keeps_named_refs_for_runtime_resolution(tmp_path):
    import shutil
    directory = tmp_path / "registry"
    shutil.copytree(ROOT / "registry", directory)
    path = directory / "roles/core/analyst.yaml"
    data = yaml.safe_load(path.read_text())
    data["model"] = {"ref": "analysis"}
    path.write_text(yaml.safe_dump(data))
    registry = load_registry(directory)
    assert registry.get("Analyst").spec.model.ref == "analysis"
    assert registry.snapshot()["roles"]["analyst"]["model"] == {"ref": "analysis"}


class ProfileClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / "llm.jsonl"

    async def test_models_are_selected_per_call_without_mutating_shared_config(self):
        payloads = []
        def handler(request):
            data = json.loads(request.content)
            payloads.append(data)
            return httpx.Response(200, json={"model": "served-" + data["model"],
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3}})
        config = LLMConfig(model="base-id", api_key=SecretStr("test-private"), profiles={
            "coding": {"model": "code-id", "temperature": 0.4, "max_tokens": 8192}})
        client = LLMClient(config, log_path=self.log, transport=httpx.MockTransport(handler))
        try:
            results = await asyncio.gather(
                client.complete([], context=call_context()),
                client.complete([], context=call_context("coder"), model_ref="coding"),
            )
            await client.complete([], context=call_context("reviewer"))
        finally:
            await client.aclose()
        assert [item["model"] for item in payloads] == ["base-id", "code-id", "base-id"]
        assert payloads[1]["max_tokens"] == 8192
        assert payloads[1]["temperature"] == 0.4
        assert config.model == "base-id"
        assert results[1].model == "served-code-id"
        assert client.usage.snapshot(run_id="profiles-run")["total_tokens"] == 15
        assert client.usage.snapshot(run_id="profiles-run", agent_id="coder")["total_tokens"] == 5
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        assert [event["model_ref"] for event in events] == ["default", "coding", "default"]
        assert events[1]["requested_model"] == "code-id"
        assert events[1]["model_settings"]["max_tokens"] == 8192
        assert "test-private" not in self.log.read_text()

    async def test_unknown_ref_is_rejected_before_http_even_with_valid_default(self):
        def handler(request):
            self.fail("Unknown model profile must not send HTTP")
        client = LLMClient(LLMConfig(model="base-id"), log_path=self.log,
                           transport=httpx.MockTransport(handler))
        try:
            with self.assertRaisesRegex(LLMError, "Unknown model profile"):
                await client.complete([], context=call_context(), model_ref="missing")
        finally:
            await client.aclose()
        assert not self.log.exists()

    async def test_unknown_usage_blocks_other_models_in_the_same_run(self):
        count = 0
        def handler(request):
            nonlocal count
            count += 1
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                "message": {"content": "{}"}}]})
        client = LLMClient(LLMConfig(model="base-id", profiles={"coding": {"model": "code-id"}}),
                           log_path=self.log, transport=httpx.MockTransport(handler))
        try:
            await client.complete([], context=call_context())
            with self.assertRaises(RunGuardError):
                await client.complete([], context=call_context("coder"), model_ref="coding")
        finally:
            await client.aclose()
        assert count == 1


def test_with_role_overrides_creates_per_role_profiles_without_mutating_base():
    base = LLMConfig(model="base-model", temperature=0.1, max_tokens=4096)
    updated, refs = base.with_role_overrides({"coder": "code-model", "analyst": "fast-model", "planner": "  "})
    assert base.profiles == {}
    assert refs == {"coder": "override_coder", "analyst": "override_analyst"}
    resolved = updated.resolve_role_models({
        "analyst": refs.get("analyst", "default"),
        "planner": refs.get("planner", "default"),
        "coder": refs.get("coder", "default"),
    })
    assert resolved["analyst"].model == "fast-model"
    assert resolved["planner"].model == "base-model"
    assert resolved["coder"].model == "code-model"
    assert resolved["coder"].temperature == 0.1 and resolved["coder"].max_tokens == 4096
    with pytest.raises(ValueError, match="Invalid role id"):
        base.with_role_overrides({"../bad": "m"})


def test_agent_runner_sends_role_named_profile_unless_overridden(tmp_path):
    from raac.harness.layer1_lifecycle import AgentRunner
    from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
    from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
    from raac.harness.layer3_execution.tools.workspace import WorkspaceTools

    config = LLMConfig(model="shared", profiles={"coder": ModelProfile(model="coder-model")})
    client = LLMClient(config, log_path=tmp_path / "llm.jsonl")
    (tmp_path / "repo").mkdir()
    (tmp_path / "requirement").mkdir()
    (tmp_path / "requirement/user_chat.txt").write_text("x", encoding="utf-8")
    tools = ToolOrchestrator(WorkspaceTools(tmp_path, LocalExecutor(LocalExecutionPolicy())))
    registry = load_registry(ROOT / "registry")
    runner = AgentRunner(registry, client, tools, provenance={})
    assert runner._model_ref(registry.get_role("coder")) == "coder"
    assert runner._model_ref(registry.get_role("tester")) == "default"
    overridden, refs = config.with_role_overrides({"coder": "picked-in-ui"})
    runner = AgentRunner(registry, LLMClient(overridden, log_path=tmp_path / "llm2.jsonl"), tools,
                         provenance={}, role_model_refs=refs)
    assert runner._model_ref(registry.get_role("coder")) == refs["coder"]

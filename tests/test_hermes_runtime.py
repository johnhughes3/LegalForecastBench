"""Test the pinned Hermes transport, role membership and host tool policy."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from legalforecast.multiharness import hermes_agent, hermes_auth, hermes_runtime
from legalforecast.multiharness.host_environment import (
    build_host_subprocess_environment,
)
from legalforecast.multiharness.spec import (
    TOOL_REQUEST_SCHEMA_VERSION,
    TOOL_RESPONSE_SCHEMA_VERSION,
)

from test_multiharness_hermes_agent import forecast, subscription_config


@pytest.mark.parametrize(
    "mutation", ["endpoint", "provider", "api-key", "pool", "ambient", "link"]
)
def test_native_login_rejects_additional_authority(tmp_path, mutation):
    role = subscription_config(tmp_path)
    path = role / "auth.json"
    store = json.loads(path.read_text())
    pool = store["credential_pool"]["openai-codex"]
    if mutation == "link":
        (role / "logs").symlink_to(tmp_path, target_is_directory=True)
    elif mutation == "ambient":
        (role / ".env").write_text("nothing")
    elif mutation == "provider":
        store["providers"]["other"] = {}
    elif mutation == "endpoint":
        pool[0]["base_url"] = "https://example.invalid"
    elif mutation == "api-key":
        pool[0]["auth_type"] = "api_key"
    else:
        pool.append(pool[0])
    path.write_text(json.dumps(store))
    with pytest.raises(hermes_agent.HermesAdapterError):
        hermes_auth.validate_subscription_config_dir(role)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda role: (role / "credential_pool.json").write_text("{}"),
        lambda role: (role / "auth.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "providers": {
                        "openai-codex": {},
                        "another-provider": {},
                    },
                }
            )
        ),
        lambda role: (role / "auth.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "providers": {
                        "openai-codex": {
                            "tokens": {
                                "access_token": "a",
                                "refresh_token": "b",
                            },
                            "base_url": "https://example.invalid",
                        }
                    },
                }
            )
        ),
    ],
)
def test_subscription_config_rejects_ambiguous_or_routed_state(tmp_path, mutation):
    role = subscription_config(tmp_path)
    mutation(role)
    with pytest.raises(hermes_agent.HermesAdapterError):
        hermes_agent.validate_subscription_config_dir(role)


def test_subscription_config_rejects_existing_profiles(tmp_path):
    role = subscription_config(tmp_path)
    profiles = role / "profiles"
    profiles.mkdir(mode=0o700)
    (profiles / "old").mkdir(mode=0o700)
    with pytest.raises(hermes_agent.HermesAdapterError, match="existing profile"):
        hermes_agent.validate_subscription_config_dir(role)


@pytest.mark.skipif(
    not os.environ.get("LEGALFORECAST_HERMES_CHECKOUT"),
    reason="set LEGALFORECAST_HERMES_CHECKOUT to installed pinned source",
)
def test_pinned_upstream_codex_subscription_with_sdk_fixtures(tmp_path):
    checkout = Path(os.environ["LEGALFORECAST_HERMES_CHECKOUT"])
    interpreter = hermes_agent.validate_checkout(checkout)
    role = tmp_path / "hermes-role"
    role.mkdir(mode=0o700)
    probe = Path(__file__).with_name("hermes_upstream_probe.py")

    def invoke(phase: str, home: Path) -> None:
        work = tmp_path / phase
        work.mkdir(mode=0o700)
        env = build_host_subprocess_environment(work)
        env.update(
            HERMES_HOME=str(home),
            HERMES_IGNORE_RULES="1",
            HERMES_SAFE_MODE="1",
            HERMES_GUEST_ONBOARDING="0",
        )
        subprocess.run(
            [
                str(interpreter),
                "-I",
                str(probe),
                str(checkout),
                phase,
                hermes_runtime.__file__,
            ],
            env=env,
            cwd=work,
            check=True,
            timeout=60,
        )

    invoke("login", role)
    assert hermes_agent.validate_subscription_config_dir(role) == role
    for phase in ("forecast", "again", "batched", "catalog-only", "partial"):
        with hermes_auth.subscription_profile(role) as profile:
            invoke(phase, profile)
        assert hermes_agent.validate_subscription_config_dir(role) == role


class Registry:
    def register(self, **kwargs):
        if not hasattr(self, "registrations"):
            self.registrations = {}
        self.registrations[kwargs["name"]] = kwargs
        if kwargs["name"] == "read_canonical_task":
            self.registration = kwargs


@pytest.mark.parametrize(
    "wrong_response,extra_tool,wrong_route",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ],
)
def test_managed_runtime_tool_callback_uses_host_protocol(
    monkeypatch, wrong_response, extra_tool, wrong_route
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "provider-secret")
    registry = Registry()
    output = io.StringIO()
    options = {}
    closed = []

    class Agent:
        provider = "openai-codex"
        api_mode = "codex_responses"
        base_url = hermes_auth.CODEX_ENDPOINT
        model = "test-model"

        def __init__(self, **kwargs):
            self._fallback_chain = []
            options.update(kwargs)
            if wrong_route:
                self.base_url = "https://example.invalid"
            self.tools = [
                {"function": {"name": "read_canonical_task"}},
                {"function": {"name": "read_release_document"}},
            ]
            if extra_tool:
                self.tools.append({"function": {"name": "terminal"}})

        def run_conversation(self, prompt):
            assert "read_canonical_task" in prompt
            text = registry.registration["handler"]({})
            assert json.loads(text)["text"] == "PRIVATE canonical task"
            return {"completed": True, "final_response": json.dumps(forecast())}

        def close(self):
            closed.append(True)

    incoming = io.StringIO(
        json.dumps(
            {
                "schema_version": "legalforecast.multiharness.tool_response.v1",
                "request_id": "wrong" if wrong_response else "case:hermes-tool:1",
                "status": "succeeded",
                "output": {"text": "PRIVATE canonical task"},
            }
        )
        + "\n"
    )
    config = {
        "request_id": "case",
        "model": "test-model",
        "session_id": "fresh",
        "required_unit_ids": ["count_i"],
        "working_directory": "/private",
        "solver_input_path": "solver-input/prompt.txt",
        "tool_request_schema": TOOL_REQUEST_SCHEMA_VERSION,
        "tool_response_schema": TOOL_RESPONSE_SCHEMA_VERSION,
        "auth_profile": "contributor-subscription",
    }
    if wrong_response or extra_tool or wrong_route:
        with pytest.raises(ValueError):
            hermes_runtime.execute(config, Agent, registry, incoming, output)
    else:
        result = hermes_runtime.execute(config, Agent, registry, incoming, output)
        assert result["tool_call_count"] == 1
        message = json.loads(output.getvalue())
        assert message["operation"] == "read_text"
        assert message["input_paths"] == ["solver-input/prompt.txt"]
        assert "provider-secret" not in output.getvalue()
        assert options["enabled_toolsets"] == ["legalforecast"]
        assert options["provider"] == "openai-codex"
        assert "api_key" not in options
        assert "base_url" not in options
        assert options["fallback_model"] is None
        assert options["reasoning_config"] == {"effort": "high"}
        assert result["reasoning_effort"] == "high"
        assert options["skip_memory"] is options["skip_context_files"] is True
        assert options["max_iterations"] == 200
    assert closed == [True]


@pytest.mark.parametrize("consume_all", [True, False])
def test_large_canonical_task_requires_every_bounded_chunk(monkeypatch, consume_all):
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")
    registry = Registry()
    # Keep the fixture within the existing one-MiB host protocol limit while
    # still exceeding Hermes' per-result and per-turn thresholds.
    original = "start " + '"' * 210000 + " end"
    incoming = io.StringIO(
        json.dumps(
            {
                "schema_version": "legalforecast.multiharness.tool_response.v1",
                "request_id": "case:hermes-tool:1",
                "status": "succeeded",
                "output": {"text": original},
            }
        )
        + "\n"
    )
    outgoing = io.StringIO()
    chunks = []

    class Agent:
        provider = "openai-codex"
        api_mode = "codex_responses"
        base_url = hermes_auth.CODEX_ENDPOINT
        model = "test"

        def __init__(self, **kwargs):
            self._fallback_chain = []
            self.tools = [
                {"function": {"name": "read_canonical_task"}},
                {"function": {"name": "read_release_document"}},
            ]
            self.start_turn = kwargs["step_callback"]

        def run_conversation(self, _prompt):
            offset = 0
            while True:
                self.start_turn()
                encoded = registry.registration["handler"]({"offset": offset})
                assert len(encoded) <= 7500
                chunk = json.loads(encoded)
                chunks.append(chunk["text"])
                offset = chunk["next_offset"]
                if chunk["complete"] or not consume_all:
                    break
            return {"completed": True, "final_response": json.dumps(forecast())}

        def close(self):
            pass

    config = {
        "request_id": "case",
        "model": "test",
        "session_id": "fresh",
        "required_unit_ids": ["count_i"],
        "working_directory": "/private",
        "solver_input_path": "prompt.txt",
        "tool_request_schema": TOOL_REQUEST_SCHEMA_VERSION,
        "tool_response_schema": TOOL_RESPONSE_SCHEMA_VERSION,
        "auth_profile": "contributor-subscription",
    }
    if consume_all:
        result = hermes_runtime.execute(config, Agent, registry, incoming, outgoing)
        assert result["tool_call_count"] == 1
        assert "".join(chunks) == original
        assert outgoing.getvalue().count("\n") == 1
    else:
        with pytest.raises(ValueError, match="complete canonical task"):
            hermes_runtime.execute(config, Agent, registry, incoming, outgoing)


@pytest.mark.parametrize("missing", [False, True])
def test_hermes_usage_projects_cache_inclusive_input_or_unknown(missing):
    agent = SimpleNamespace(
        session_api_calls=2,
        session_input_tokens=0 if missing else 16,
        session_output_tokens=0 if missing else 14,
        session_cache_read_tokens=0 if missing else 8,
        session_cache_write_tokens=0,
        session_total_tokens=0 if missing else 38,
        session_prompt_tokens=0 if missing else 24,
        session_reasoning_tokens=0,
    )
    usage = hermes_runtime._usage_record(agent)
    assert usage["provider_request_count"] == 2
    if missing:
        assert "total_tokens" not in usage
        assert "input_tokens" not in usage
        assert "output_tokens" not in usage
    else:
        assert usage["input_tokens"] == 24
        assert usage["cache_read_tokens"] == 8
        assert (
            usage["total_tokens"]
            == usage["input_tokens"] + usage["output_tokens"]
            == 38
        )

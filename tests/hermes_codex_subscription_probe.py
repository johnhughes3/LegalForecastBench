"""Credential-free pinned Hermes AIAgent probe for native Codex OAuth routing."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path


def _synthetic_jwt() -> str:
    def part(value: object) -> str:
        return (
            base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
            .rstrip(b"=")
            .decode()
        )

    claims = {"sub": "synthetic-chatgpt-subscription", "exp": int(time.time()) + 86400}
    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.synthetic"


class SyntheticResponses:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs: object):
        if kwargs.get("stream") is not True:
            raise AssertionError("Codex transport did not request a stream")
        self.calls.append(dict(kwargs))
        yield {
            "type": "response.output_item.added",
            "item": {
                "type": "message",
                "id": "msg_synthetic",
                "role": "assistant",
                "content": [],
            },
        }
        yield {"type": "response.output_text.delta", "delta": self.text}
        yield {
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "id": "msg_synthetic",
                "role": "assistant",
                "content": [{"type": "output_text", "text": self.text}],
            },
        }
        yield {
            "type": "response.completed",
            "response": {
                "id": "resp_synthetic",
                "status": "completed",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 7,
                    "input_tokens_details": {"cached_tokens": 0},
                },
            },
        }


class SyntheticClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        response_text: str,
        **kwargs: object,
    ) -> None:
        if not api_key or base_url != "https://chatgpt.com/backend-api/codex":
            raise AssertionError(
                f"unexpected client route: {bool(api_key)=} {base_url=}"
            )
        self.api_key = api_key
        self.base_url = base_url
        self.responses = SyntheticResponses(response_text)

    def close(self) -> None:
        return None


def main() -> None:
    checkout = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(checkout))
    for name in (
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_HOME",
        "XDG_CONFIG_HOME",
        "HERMES_SHARED_AUTH_DIR",
    ):
        os.environ.pop(name, None)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

    with tempfile.TemporaryDirectory(prefix="lfb-hermes-codex-probe-") as temp_dir:
        root = Path(temp_dir)
        isolated_home = root / "home"
        role = root / "role"
        profile = role / "profiles" / "fresh"
        isolated_home.mkdir()
        profile.mkdir(parents=True)
        os.environ["HOME"] = str(isolated_home)
        os.environ["HERMES_HOME"] = str(profile)
        os.environ["HERMES_SHARED_AUTH_DIR"] = str(role / "shared")
        (role / "shared").mkdir()
        (role / "auth.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "providers": {
                        "openai-codex": {
                            "tokens": {
                                "access_token": _synthetic_jwt(),
                                "refresh_token": "synthetic-refresh",
                            },
                            "last_refresh": "2026-12-12T00:00:00+00:00",
                            "auth_mode": "chatgpt",
                        }
                    },
                }
            )
        )
        (role / "auth.json").chmod(0o600)
        (profile / "config.yaml").write_text(
            json.dumps(
                {
                    "model": {"provider": "openai-codex", "default": "gpt-5.6-sol"},
                    "memory": {"memory_enabled": False, "user_profile_enabled": False},
                    "plugins": {"enabled": []},
                    "mcp_servers": {},
                    "tools": {"tool_search": {"enabled": "off"}},
                }
            )
        )

        import agent.auxiliary_client as auxiliary_client
        import agent.process_bootstrap as process_bootstrap
        import hermes_cli.auth as auth
        import httpx
        from run_agent import AIAgent
        from tools.registry import registry

        network_attempts: list[object] = []

        def forbid_http(_client: object, *args: object, **kwargs: object) -> None:
            del kwargs
            network_attempts.append(args)
            raise AssertionError("synthetic probe attempted HTTP")

        httpx.Client.request = forbid_http  # type: ignore[method-assign]
        state = auth.get_provider_auth_state("openai-codex")
        assert state is not None and not (profile / "auth.json").exists()

        response_text = '{"case_assessment":"synthetic","predictions":[]}'
        clients: list[SyntheticClient] = []

        def fake_client(**kwargs: object) -> SyntheticClient:
            client = SyntheticClient(response_text=response_text, **kwargs)
            clients.append(client)
            return client

        auxiliary_client.OpenAI = fake_client
        process_bootstrap.OpenAI = fake_client
        registry.register(
            name="read_canonical_task",
            toolset="legalforecast",
            schema={"name": "read_canonical_task", "parameters": {"type": "object"}},
            handler=lambda arguments, **kwargs: (
                '{"text":"synthetic","next_offset":9,"complete":true}'
            ),
        )
        registry.register(
            name="read_release_document",
            toolset="legalforecast",
            schema={"name": "read_release_document", "parameters": {"type": "object"}},
            handler=lambda arguments, **kwargs: (
                '{"text":"synthetic","next_offset":9,"complete":true}'
            ),
        )

        agent = AIAgent(
            model="gpt-5.6-sol",
            provider="openai-codex",
            enabled_toolsets=["legalforecast"],
            max_iterations=200,
            run_budget_seconds=180,
            skip_context_files=True,
            skip_memory=True,
            skip_background_review=True,
            load_soul_identity=False,
            save_trajectories=False,
            quiet_mode=True,
            fallback_model=None,
            session_id="synthetic-session",
            cwd=str(profile),
        )
        try:
            names = sorted(tool["function"]["name"] for tool in agent.tools)
            assert names == ["read_canonical_task", "read_release_document"], names
            assert agent.provider == "openai-codex"
            assert agent.api_mode == "codex_responses"
            assert agent.base_url == "https://chatgpt.com/backend-api/codex"
            assert agent._fallback_chain == []
            result = agent.run_conversation("Return the synthetic JSON response.")
            assert result["completed"] is True
            assert result["final_response"] == response_text
            request = next(
                call
                for client in clients
                for call in client.responses.calls
                if call.get("tools") or (call.get("extra_body") or {}).get("tools")
            )
            wire_body = request.get("extra_body") or request
            assert request["stream"] is True
            assert request["model"] == "gpt-5.6-sol"
            assert len(wire_body["tools"]) == 2
        finally:
            agent.close()
        assert not (profile / "auth.json").exists()
        assert not network_attempts
        print("Hermes Codex subscription transport probe passed")


if __name__ == "__main__":
    main()

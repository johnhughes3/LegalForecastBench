"""Credential-free pinned Hermes AIAgent probe for native Codex OAuth routing."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import sys
import time
from pathlib import Path


def _synthetic_jwt(*, expired=False) -> str:
    def part(value: object) -> str:
        return (
            base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
            .rstrip(b"=")
            .decode()
        )

    claims = {
        "sub": "synthetic-chatgpt-subscription",
        "exp": int(time.time()) + (-60 if expired else 86400),
    }
    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.synthetic"


calls: list[dict[str, object]] = []
task = "Forecast the public test motion " + "x" * 210000 + " END-OF-TASK"
doc = "Public synthetic pleading"
catalog = json.dumps(["documents/motion.md"])


class SyntheticResponses:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = calls

    def create(self, **kwargs: object):
        if kwargs.get("stream") is not True:
            raise AssertionError("Codex transport did not request a stream")
        self.calls.append(dict(kwargs))
        wire = {**kwargs, **kwargs.get("extra_body", {})}
        prior = [
            json.loads(item["output"])
            for item in wire["input"]
            if item.get("type") == "function_call_output"
        ]
        turn = len(self.calls)
        batched = sys.argv[2] == "batched"
        if not prior or (not batched and not prior[-1]["complete"]):
            tools = [
                (
                    "read_canonical_task",
                    {"offset": prior[-1]["next_offset"] if prior else 0},
                )
            ]
            if batched:
                tools.append(("read_canonical_task", {"offset": 6000}))
        elif not batched and prior[-1]["text"] not in {catalog, doc}:
            assert "".join(item["text"] for item in prior) == task
            tools = [("read_release_document", {})]
        elif (
            not batched
            and prior[-1]["text"] == catalog
            and sys.argv[2] != "catalog-only"
        ):
            tools = [("read_release_document", {"path": "documents/motion.md"})]
        else:
            tools = []
        for i, (name, args) in enumerate(tools):
            item = {
                "type": "function_call",
                "id": f"fc_{turn}_{i}",
                "call_id": f"call_{turn}_{i}",
                "name": name,
                "arguments": json.dumps(args),
                "status": "completed",
            }
            yield {
                "type": "response.output_item.added",
                "output_index": i,
                "item": item,
            }
            yield {"type": "response.output_item.done", "output_index": i, "item": item}
        if not tools:
            message = {
                "type": "message",
                "id": "msg_synthetic",
                "role": "assistant",
                "status": "completed",
            }
            yield {
                "type": "response.output_item.added",
                "item": {**message, "content": []},
            }
            yield {"type": "response.output_text.delta", "delta": self.text}
            yield {
                "type": "response.output_item.done",
                "item": {
                    **message,
                    "content": [{"type": "output_text", "text": self.text}],
                },
            }
        yield {
            "type": "response.completed",
            "response": {
                "id": f"resp_{turn}",
                "status": "completed",
                "usage": None
                if sys.argv[2] == "partial" and turn > 1
                else {
                    "input_tokens": 12,
                    "total_tokens": 19,
                    "output_tokens": 7,
                    "input_tokens_details": {"cached_tokens": 4},
                },
            },
        }


def _login() -> None:
    """Let the pinned CLI write the store, substituting only the device grant."""
    from hermes_cli import auth, main

    def device_grant() -> dict[str, object]:
        return {
            "tokens": {
                "access_token": _synthetic_jwt(expired=True),
                "refresh_token": "synthetic-refresh",
            },
            "last_refresh": auth._utc_now_z(),
            "auth_mode": "chatgpt",
            "base_url": auth.DEFAULT_CODEX_BASE_URL,
            "source": "device-code",
        }

    auth._codex_device_code_login = device_grant
    sys.argv = ["hermes", "auth", "add", "openai-codex"]
    main.main()


def main() -> None:
    failures: list[str] = []

    def forbid_network(event: str, _args: object) -> None:
        if event in {"socket.getaddrinfo", "socket.connect", "socket.sendto"}:
            failures.append(event)
            raise AssertionError("synthetic probe attempted network access")

    sys.addaudithook(forbid_network)
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    os.umask(0o077)
    if sys.argv[2] == "login":
        _login()
        assert not failures
        return
    profile = Path(os.environ["HERMES_HOME"])
    role = profile.parent.parent
    (profile / "config.yaml").write_text(
        json.dumps(
            {
                "agent": {"api_max_retries": 1},
                "platform_toolsets": {"cli": ["legalforecast"]},
                "memory": {"memory_enabled": False, "user_profile_enabled": False},
                "plugins": {"enabled": []},
                "mcp_servers": {},
                "tools": {"tool_search": {"enabled": "off"}},
            }
        )
    )

    import agent.model_metadata as model_metadata
    import hermes_cli.auth as auth
    import httpx
    from run_agent import AIAgent
    from tools.registry import registry

    # Context discovery uses requests, separately from the streaming SDK.
    model_metadata.fetch_codex_catalog_entries = lambda _get: (
        [{"slug": "gpt-5.6-sol", "context_window": 128_000}],
        200,
    )
    entries = auth.read_credential_pool("openai-codex")
    expected = json.loads((role / "auth.json").read_text())["credential_pool"][
        "openai-codex"
    ][0]["access_token"]
    assert entries[0]["access_token"] == expected

    rotated = _synthetic_jwt()

    def rotate(access_token, refresh_token):
        assert access_token == expected and refresh_token == "synthetic-refresh"
        return {
            "access_token": rotated,
            "refresh_token": "rotated",
            "last_refresh": auth._utc_now_z(),
        }

    auth.refresh_codex_oauth_pure = rotate
    response_text = '{"case_assessment":"synthetic","predictions":[]}'
    # Keep the real pinned SDK, including URL normalization and SSE decoding.
    responses = SyntheticResponses(response_text)
    credentials = []

    def send(_self, request, *args, **kwargs):
        assert request.method == "POST"
        assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
        credentials.append(request.headers.get("authorization"))
        events = responses.create(**json.loads(request.read()))
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            content=body.encode(),
        )

    httpx.Client.send = send
    spec = importlib.util.spec_from_file_location("bridge", sys.argv[3])
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    config = {
        "request_id": "case",
        "require_release_documents": True,
        "run_budget_seconds": 90,
        "model": "gpt-5.6-sol",
        "auth_profile": "contributor-subscription",
        "session_id": "synthetic-session",
        "required_unit_ids": ["count_i"],
        "working_directory": os.getcwd(),
        "solver_input_path": "prompt.txt",
        "tool_request_schema": "legalforecast.multiharness.tool_request.v1",
        "tool_response_schema": "legalforecast.multiharness.tool_response.v1",
    }

    def reply(number, output):
        return (
            json.dumps(
                {
                    "schema_version": config["tool_response_schema"],
                    "request_id": f"case:hermes-tool:{number}",
                    "status": "succeeded",
                    "output": output,
                }
            )
            + "\n"
        )

    incoming = io.StringIO(
        reply(1, {"text": task})
        + reply(2, {"text": catalog, "next_offset": len(catalog), "complete": True})
        + reply(3, {"text": doc, "next_offset": len(doc), "complete": True})
    )
    outgoing = io.StringIO()
    try:
        result = bridge.execute(config, AIAgent, registry, incoming, outgoing)
    except ValueError as exc:
        if sys.argv[2] == "catalog-only":
            assert "complete release documents" in str(exc), exc
        else:
            assert sys.argv[2] == "batched" and "batched canonical task" in str(exc), (
                exc
            )
    else:
        assert sys.argv[2] not in ("batched", "catalog-only")
        assert (
            result["result"]["completed"]
            and result["result"]["final_response"] == response_text
        )
        assert result["task_chunk_count"] == (len(task) + 5999) // 6000
        assert result["tool_call_count"] == 3
        assert [
            json.loads(line)["operation"] for line in outgoing.getvalue().splitlines()
        ] == ["read_text", "read_release_document", "read_release_document"]
        assert len(calls) == result["task_chunk_count"] + 3
        covered = 1 if sys.argv[2] == "partial" else len(calls)
        assert result["usage"]["provider_request_count"] == len(calls)
        assert result["usage"]["requests_with_usage"] == covered
        assert result["usage"]["input_tokens"] == 12 * covered
        assert result["usage"]["cache_read_tokens"] == 4 * covered
        assert result["usage"]["total_tokens"] == 19 * covered
    assert calls
    for request in calls:
        wire = {**request, **request.get("extra_body", {})}
        assert request["model"] == "gpt-5.6-sol"
        assert wire["reasoning"]["effort"] == "high"
        assert len(wire["tools"]) == 2
    assert not (profile / "auth.json").exists()
    current = json.loads((role / "auth.json").read_text())["credential_pool"][
        "openai-codex"
    ][0]
    assert current["refresh_token"] == "rotated"
    assert credentials and set(credentials) == {"Bearer " + current["access_token"]}
    assert not failures


if __name__ == "__main__":
    main()

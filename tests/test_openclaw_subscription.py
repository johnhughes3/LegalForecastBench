"""One Claude-backed OpenClaw turn using a real pair of host tool sockets."""

from __future__ import annotations

import hashlib
import io
import json
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from legalforecast.multiharness import openclaw_claude, openclaw_runtime, task_worker
from legalforecast.multiharness.openclaw import (
    DOCUMENT_TOOL_NAME,
    TOOL_NAME,
    OpenClawError,
)
from legalforecast.multiharness.spec import RunRequest
from legalforecast.multiharness.tool_protocol import (
    ToolRequest,
    ToolResponse,
    decode_tool_response,
    encode_tool_message,
)

from test_multiharness_openclaw import envelope, request

MODEL = "claude-opus-5-5"


class ReleaseWorker:
    """Exercise the actual JSONL task worker used by release-execute."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def execute(self, request: ToolRequest) -> ToolResponse:
        outgoing = io.BytesIO()
        task_worker.serve(io.BytesIO(encode_tool_message(request)), outgoing, self.root)
        return decode_tool_response(outgoing.getvalue())


def _request() -> RunRequest:
    initial = request()
    return replace(
        initial,
        model_key=f"anthropic:{MODEL}",
        sandbox_policy=replace(initial.sandbox_policy, allowed_provider_env_vars=()),
    )


def test_subscription_requires_exact_model_no_provider_grant_and_documents(
    tmp_path: Path,
) -> None:
    req = _request()
    transport = ReleaseWorker(tmp_path)
    for candidate, enabled, gateway in (
        (req, False, None),
        (replace(req, sandbox_policy=request().sandbox_policy), True, None),
        (replace(req, model_key="anthropic:other"), True, None),
        (req, True, openclaw_runtime.GatewayRuntimeConfig("test", 4096, 1200)),
    ):
        with pytest.raises(OpenClawError, match="subscription"):
            openclaw_runtime.run_openclaw(
                candidate,
                tmp_path,
                transport,
                gateway=gateway,
                documents_enabled=enabled,
                claude_config_dir=tmp_path,
            )


def test_no_auth_probe_before_digest_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from legalforecast.multiharness.local_cli_identity import LocalCliIdentityError

    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\ntouch marker\n")
    binary.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(LocalCliIdentityError, match="digest"):
        openclaw_claude.resolve_login(tmp_path, str(tmp_path))
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("replace_during_status", [False, True])
def test_login_and_launch_use_the_same_pinned_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_during_status: bool
) -> None:
    from legalforecast.multiharness import native_cli_subscription
    from legalforecast.multiharness.local_cli_identity import LocalCliIdentityError

    role = tmp_path / "role"
    role.mkdir(mode=0o700)
    grant = role / ".credentials.json"
    grant.write_bytes(b"dummy")
    grant.chmod(0o600)
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_bytes(b"pinned")
    binary.chmod(0o700)
    pin = replace(
        openclaw_claude.CLAUDE, sha256=hashlib.sha256(binary.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(openclaw_claude, "CLAUDE", pin)
    # The digest resolver skips empty PATH components. A separate shutil.which
    # lookup would pick the current directory's unverified command instead.
    shadow = tmp_path / "claude"
    shadow.write_bytes(b"unverified")
    shadow.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    search_path = f":{binary.parent}"
    monkeypatch.setattr(
        native_cli_subscription,
        "wrap_argv_for_contributor_boundary",
        lambda argv, **kwargs: (argv, {}),
    )

    def status(
        argv: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        assert argv == (str(binary), "auth", "status", "--json")
        if replace_during_status:
            binary.write_bytes(b"changed")
        return subprocess.CompletedProcess(
            argv,
            0,
            b'{"loggedIn":true,"authMethod":"claude.ai","subscriptionType":"max"}',
            b"",
        )

    monkeypatch.setattr(subprocess, "run", status)
    if replace_during_status:
        with pytest.raises(LocalCliIdentityError, match="digest"):
            openclaw_claude.resolve_login(role, search_path)
    else:
        assert openclaw_claude.resolve_login(role, search_path) == str(binary)


def _turn(**fields: object) -> dict[str, Any]:
    return {
        "backend": "lfb-claude-cli",
        "model": MODEL,
        "final": envelope()["final"],
        "usage": {"input": 7, "output": 4, "cacheRead": 3, "cacheWrite": 2},
        **fields,
    }


def test_cli_usage_keeps_unknown_values_and_rejects_non_counts() -> None:
    assert openclaw_claude.usage(None) == {}
    assert openclaw_claude.usage({"input": 7, "output": 4}) == {
        "uncached_input_tokens": 7,
        "output_tokens": 4,
    }
    for raw in ({"input": -5}, {"output": True}, {"cacheWrite": "3"}, []):
        with pytest.raises(ValueError, match="usage"):
            openclaw_claude.usage(raw)


def _answer(fd: int, payload: dict[str, object]) -> dict[str, Any]:
    with socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(3)
        channel.sendall(json.dumps(payload).encode() + b"\n")
        return json.loads(json.loads(channel.makefile("rb").readline())["text"])


@pytest.mark.parametrize("invalid", [None, "backend", "model", "incomplete"])
def test_openclaw_invokes_only_the_pinned_subscription_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str | None
) -> None:
    req = _request()
    role = tmp_path / "private-login"
    role.mkdir(mode=0o700)
    (tmp_path / "prompt.txt").write_text("A blinded question")
    docs = tmp_path / "documents"
    docs.mkdir()
    (docs / "one.txt").write_text("One pleading")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-pass")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "must-not-pass")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "must-not-pass")
    monkeypatch.setattr(
        openclaw_runtime, "verify_runtime", lambda _: tmp_path / "openclaw.mjs"
    )
    monkeypatch.setattr(openclaw_runtime.shutil, "which", lambda _: "/usr/bin/node")
    monkeypatch.setattr(
        openclaw_claude, "resolve_login", lambda root, _: "/opt/bin/claude"
    )

    def simulate(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        env = kwargs["env"]
        assert "must-not-pass" not in env.values()
        assert "CLAUDE_CONFIG_DIR" not in env
        assert argv[-1] == "lfb-subscription"
        base = Path(env["OPENCLAW_CONFIG_PATH"]).parent
        assert not base.is_relative_to(tmp_path)
        assert json.loads((base / "work/docs/docs.json").read_text()) == {}
        cfg = json.loads((base / "config.json").read_text())
        assert cfg["plugins"]["allow"] == ["lfb-container-tool"]
        assert cfg["agents"]["defaults"]["model"]["fallbacks"] == []
        assert "models" not in cfg and "auth" not in cfg
        assert cfg["tools"]["allow"] == [TOOL_NAME, DOCUMENT_TOOL_NAME]
        assert cfg["agents"]["defaults"]["skills"] == []
        plugin = cfg["plugins"]["entries"]["lfb-container-tool"]["config"]
        assert plugin["subscription"] == {
            "configDir": str(role),
            "command": "/opt/bin/claude",
            "model": MODEL,
            "timeoutMs": 20000,
        }
        task, document = kwargs["pass_fds"]
        page = _answer(task, {"page": 0, "receipt": ""})
        assert page["content"] == "A blinded question"
        assert _answer(task, {"page": 1, "receipt": page["receipt"]})["complete"]
        catalog = _answer(document, {"offset": 0})
        if invalid != "incomplete":
            name = json.loads(catalog["text"])[0]
            assert (
                _answer(document, {"path": name, "offset": 0})["text"] == "One pleading"
            )
        turn = _turn()
        if invalid in {"model", "backend"}:
            turn[invalid] = "other"
        (base / "subscription-result.json").write_text(json.dumps(turn))
        kwargs["stdout"].write(b"unrelated startup diagnostics\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(openclaw_runtime.subprocess, "run", simulate)

    def run() -> Any:
        return openclaw_runtime.run_openclaw(
            req,
            tmp_path,
            ReleaseWorker(tmp_path),
            documents_enabled=True,
            claude_config_dir=role,
        )

    if invalid:
        with pytest.raises(OpenClawError, match=r"subscription|complete"):
            run()
        return
    result = run()
    public = result.public_summary
    assert public["tool_call_count"] == 4
    assert public["auth_profile"] == "contributor-subscription"
    assert public["selected_native_runtime"] == "claude-code"
    assert public["cli_backend"] == openclaw_claude.BACKEND
    assert public["estimated_cost"] is None
    assert public["cost_basis"] == "subscription_unallocable"
    assert public["reasoning_effort"] == "high"
    assert public["requested_model"] == MODEL
    assert public["served_model"] is None
    assert (
        public["input_tokens"],
        public["output_tokens"],
        public["total_tokens"],
    ) == (12, 4, 16)
    assert (public["cache_read_tokens"], public["cache_write_tokens"]) == (3, 2)
    assert str(role) not in json.dumps(result.to_record())
    assert not list((tmp_path / "private-logs").glob("openclaw-*/config.json"))

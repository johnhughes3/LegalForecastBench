"""Opt-in native OpenClaw + Claude Code probe in a networkless container."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from legalforecast.multiharness import openclaw_claude, openclaw_runtime
from legalforecast.multiharness.native_cli_subscription import (
    validate_auth_only_config_root,
)

from test_container_model_gateway_claude_e2e import _ClaudeFixture
from test_multiharness_openclaw import envelope
from test_openclaw_subscription import MODEL, ReleaseWorker, _request

TASK = "mcp__openclaw__lfb_read_task"
DOCUMENT = "mcp__openclaw__lfb_read_release_document"


class _ReleaseFixture(_ClaudeFixture):
    def events(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        step = len(self.requests)
        if step == 1:
            return self._tool_use_events(payload, TASK, {"page": 0, "receipt": ""})
        result = payload["messages"][-1]["content"][0]["content"][0]["text"]
        page = json.loads(result)
        if step == 2:
            return self._tool_use_events(
                payload, TASK, {"page": page["next_page"], "receipt": page["receipt"]}
            )
        if step == 3:
            return self._tool_use_events(payload, DOCUMENT, {"offset": 0})
        if step == 4:
            return self._tool_use_events(
                payload, DOCUMENT, {"path": json.loads(page["text"])[0], "offset": 0}
            )
        assert page["text"] == "One pleading"
        return self._forecast_events(payload, str(envelope()["final"]))


def test_native_subscription_reads_the_prompt_and_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LFB_OPENCLAW_CLAUDE_E2E") != "1":
        pytest.skip("set LFB_OPENCLAW_CLAUDE_E2E=1 inside a networkless container")
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    # A contributor may put the output directory inside a research checkout.
    # Neither its history nor its untracked names may feed the solver.
    git_env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    for args in (
        ["init", "--quiet", "--template=", "-b", "main"],
        [
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "UNRELATED-DECISION",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, env=git_env, check=True)
    (tmp_path / "WITHHELD-OUTCOME.txt").touch()
    (tmp_path / "CLAUDE.md").write_text("UNRELATED-INSTRUCTIONS")
    # Exercise the Git guard even when the private temporary directory is
    # outside the run but still inside the same repository.
    monkeypatch.setattr(openclaw_runtime.tempfile, "tempdir", str(tmp_path))
    workspace = tmp_path / "PRIVATE-RUN-NAME"
    workspace.mkdir()
    role = tmp_path / "role"
    role.mkdir(mode=0o700)
    grant = role / ".credentials.json"
    grant.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "synthetic-local-only",
                    "refreshToken": "synthetic-never-refresh",
                    "expiresAt": 2082769200000,
                    "scopes": ["user:inference", "user:profile"],
                    "subscriptionType": "max",
                    "rateLimitTier": "default_claude_max_5x",
                }
            }
        )
    )
    grant.chmod(0o600)
    (workspace / "prompt.txt").write_text("A blinded question")
    (workspace / "documents").mkdir()
    (workspace / "documents/one.txt").write_text("One pleading")
    resolve = openclaw_claude.resolve_login
    fixture = _ReleaseFixture()
    capture = tmp_path / "native-args"

    def local_only(root: Path, search_path: str) -> str:
        cli = resolve(root, search_path)
        wrapper = tmp_path / "local-cli"
        wrapper.write_text(
            f"#!/bin/sh\nexport ANTHROPIC_BASE_URL={fixture.base_url}\n"
            f'printf "%s\\0" "$@" > {shlex.quote(str(capture))}\n'
            f'exec {shlex.quote(cli)} "$@"\n'
        )
        wrapper.chmod(0o700)
        return str(wrapper)

    monkeypatch.setattr(openclaw_claude, "resolve_login", local_only)
    req = _request()
    try:
        result = openclaw_runtime.run_openclaw(
            replace(
                req, sandbox_policy=replace(req.sandbox_policy, timeout_seconds=90)
            ),
            workspace,
            ReleaseWorker(workspace),
            documents_enabled=True,
            claude_config_dir=role,
        )
    finally:
        fixture.close()
    argv = capture.read_text().split("\0")
    assert "--strict-mcp-config" in argv and "--mcp-config" in argv
    assert "--disable-slash-commands" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["disableAllHooks"] is True
    assert settings["includeGitInstructions"] is False
    assert argv[argv.index("--tools") + 1] == ""
    assert set(argv[argv.index("--allowedTools") + 1].split(",")) == {TASK, DOCUMENT}
    assert len(fixture.requests) == 5
    wire = json.dumps(fixture.requests)
    assert "UNRELATED-DECISION" not in wire
    assert "WITHHELD-OUTCOME" not in wire
    assert "UNRELATED-INSTRUCTIONS" not in wire
    assert "PRIVATE-RUN-NAME" not in wire
    assert str(Path(openclaw_runtime.__file__).resolve().parents[2]) not in wire
    assert "<available_skills>" not in wire
    for payload in fixture.requests:
        assert payload["model"] == MODEL
        assert payload["output_config"]["effort"] == "high"
        assert {t["name"] for t in payload["tools"]} == {TASK, DOCUMENT}
    validate_auth_only_config_root("claude", role, role="solver")
    assert result.public_summary["tool_call_count"] == 4
    assert result.public_summary["documents_delivery_complete"] is True
    assert result.public_summary["estimated_cost"] is None
    assert "synthetic-local-only" not in json.dumps(result.to_record())

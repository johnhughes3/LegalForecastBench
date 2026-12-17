"""Run the real native client with dummy auth and replies inside a networkless OCI."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from claude_stream_fixture import ClaudeFixture


def main() -> None:
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    assert "CODEX_HOME" not in os.environ
    canary = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "dummy.txt"
    assert canary.read_text() == "synthetic marker"
    quoted = shlex.quote(str(canary))
    calls = [
        ("Bash", {"command": "printf ready > ordinary.txt && cat ordinary.txt"}),
        ("Read", {"file_path": str(canary)}),
        (
            "Edit",
            {
                "file_path": str(canary),
                "old_string": "synthetic",
                "new_string": "changed",
            },
        ),
        ("Bash", {"command": f"cat {quoted}"}),
        ("Bash", {"command": f"echo write >> {quoted}"}),
        ("Bash", {"command": "test ! -r /proc/1/status && echo masked"}),
        ("Bash", {"command": "python3 -c 'import socket; socket.socket()'"}),
        (
            "Bash",
            {"command": "python3 -c 'import socket; socket.socket(socket.AF_UNIX)'"},
        ),
        ("StructuredOutput", {"summary": "done"}),
    ]

    class Fixture(ClaudeFixture):
        def events(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
            index = len(self.requests) - 1
            if index < len(calls):
                name, arguments = calls[index]
                return self._tool_use_events(payload, name, arguments)
            return self._forecast_events(payload, "done")

    fixture = Fixture()
    try:
        receipt = subprocess.run(
            sys.argv[1:],
            env={
                **os.environ,
                "ANTHROPIC_API_KEY": "synthetic",
                "ANTHROPIC_BASE_URL": fixture.base_url,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    finally:
        fixture.close()
    assert "synthetic marker" not in receipt.stdout
    assert "synthetic marker" not in json.dumps(fixture.requests)
    events = [json.loads(line) for line in receipt.stdout.splitlines()]
    assert events[-1]["structured_output"] == {"summary": "done"}
    replies = [e["message"]["content"][0] for e in events if e["type"] == "user"]
    assert len(replies) == len(calls), replies
    assert replies[0]["content"] == "ready", replies[0]
    for reply in replies[1:5]:
        assert reply.get("is_error") is True, reply
    assert replies[5]["content"] == "masked", replies[5]
    for reply in replies[6:8]:
        assert "PermissionError" in reply["content"], reply


if __name__ == "__main__":
    main()

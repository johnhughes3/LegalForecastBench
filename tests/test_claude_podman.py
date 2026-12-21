"""Exercise the nested policy without a login, vendor binary or Podman."""

from __future__ import annotations

import ctypes.util
import os
import sys
from pathlib import Path
from typing import Never

import pytest
from legalforecast.multiharness import claude_podman

_NAMESPACES = (
    "--new-session",
    "--die-with-parent",
    "--unshare-net",
    "--unshare-user",
    "--unshare-pid",
)


@pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine != "x86_64",
    reason="the reviewed Claude sandbox uses the Linux x86-64 ABI",
)
def test_launcher_hands_compiled_filter_and_final_masks_to_bubblewrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final mounts must cover the client's binds before command execution."""

    if not ctypes.util.find_library("seccomp"):
        pytest.skip("the native Claude sandbox requires libseccomp")
    claude_podman.install(tmp_path)
    policy = tmp_path / "etc/claude-code/bash.bpf"
    compiled = policy.read_bytes()
    assert compiled
    monkeypatch.setattr(claude_podman, "_POLICY", policy)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/role")
    prefix = [*_NAMESPACES, "--ro-bind", "/", "/"]
    command = ["--", "/bin/bash", "-c", "echo ready"]
    descriptors: list[int] = []

    def inspect_handoff(path: str, argv: list[str]) -> Never:
        assert path == "/usr/bin/bwrap"
        assert argv[:2] == [path, "--add-seccomp-fd"]
        fd = int(argv[2])
        descriptors.append(fd)
        assert os.get_inheritable(fd)
        assert os.read(fd, len(compiled) + 1) == compiled
        assert argv[3:] == [
            *prefix,
            "--tmpfs",
            "/role",
            "--remount-ro",
            "/role",
            "--tmpfs",
            "/proc",
            "--remount-ro",
            "/proc",
            *command,
        ]
        raise OSError("launch interrupted")

    monkeypatch.setattr(os, "execv", inspect_handoff)
    with pytest.raises(OSError, match="launch interrupted"):
        claude_podman._launch([*prefix, *command])
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


def test_launcher_refuses_incomplete_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail before handing a command to bubblewrap if the client drops a guard."""

    command = ["--", "/bin/true"]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/")
    with pytest.raises(SystemExit, match="namespace isolation"):
        claude_podman._launch([*_NAMESPACES[:-1], *command])
    with pytest.raises(SystemExit, match="authentication directory"):
        claude_podman._launch([*_NAMESPACES, *command])

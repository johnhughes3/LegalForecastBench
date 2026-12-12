"""A metered LAB command may reach only a listener in its own network."""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

import pytest
from legalforecast.multiharness.harvey_lab.core_process import run_lab_process
from legalforecast.multiharness.harvey_lab.core_runtime import (
    LabCoreError,
    LabCoreRuntime,
)

import test_harvey_lab_gateway as gateway
from test_harvey_lab_gateway import REQUEST, _gateway, _Journal

upstream = gateway.upstream


def test_metered_sdk_never_falls_back_to_the_host_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream
) -> None:
    """Missing isolation support must stop the child before its first request."""
    runtime = LabCoreRuntime(tmp_path, Path(sys.executable))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    run = _gateway(upstream, _Journal()).start(REQUEST, tmp_path)
    with (
        pytest.raises(LabCoreError, match="private network"),
        run.phase("evaluate") as route,
    ):
        runtime.invoke(
            "this",
            (),
            private_root=tmp_path,
            lab_root=tmp_path,
            phase="evaluate",
            timeout=20,
            route=route,
        )
    assert not upstream.requests
    assert not (tmp_path / "evaluate.stdout").read_bytes()


@pytest.mark.skipif(sys.platform != "linux", reason="rootless Linux namespaces")
def test_rejects_runtime_with_podman_control_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream
) -> None:
    runtime = LabCoreRuntime(tmp_path, Path(sys.executable))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    (tmp_path / "podman").mkdir()
    (tmp_path / "podman/podman.sock").touch()
    run = _gateway(upstream, _Journal()).start(REQUEST, tmp_path)
    with (
        pytest.raises(LabCoreError, match="dedicated XDG_RUNTIME_DIR"),
        run.phase("solve") as route,
    ):
        runtime.invoke(
            "this",
            (),
            private_root=tmp_path,
            lab_root=tmp_path,
            phase="solve",
            timeout=20,
            route=route,
        )
    assert not upstream.requests


def test_native_phase_reaches_only_its_gateway(tmp_path: Path, upstream) -> None:
    if os.environ.get("LFB_LAB_NETWORK_E2E") != "1":
        pytest.skip("set LFB_LAB_NETWORK_E2E=1 with dedicated rootless Podman storage")
    run = _gateway(upstream, _Journal()).start(REQUEST, tmp_path)
    runtime = LabCoreRuntime(tmp_path, Path(sys.executable))
    with socket.socket() as host:
        # A private gateway can independently be assigned the same port on .1.
        host.bind(("127.0.0.2", 0))
        host.listen()
        script = tmp_path / "client.py"
        script.write_text(
            """import json, os, socket, sys, urllib.request
assert os.getpid() == 1
assert os.path.samefile("/proc/self/fd/0", os.devnull)
assert {i[1] for i in socket.if_nameindex()} == {"lo"}
assert not os.listdir("/run")
assert "DOCKER_HOST" not in os.environ and "CONTAINER_HOST" not in os.environ
with socket.socket() as c:
    c.settimeout(2)
    assert c.connect_ex(("127.0.0.2", int(sys.argv[1]))) != 0
assert os.environ["ANTHROPIC_API_KEY"] == "run-capability-sentinel"
post = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages",
    headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
    "anthropic-version":"2023-06-01",
    "content-type": "application/json"},
    data=json.dumps({"model":"claude-sonnet-4-6","temperature":0.0,"max_tokens":32,
        "messages":[{"role":"user","content":"offline"}]}).encode())
with urllib.request.urlopen(post, timeout=4) as response:
    print(json.dumps(response.status))
"""
        )
        for phase in ("solve", "evaluate"):
            with run.phase(phase) as route:
                env = runtime.sandbox_environment(tmp_path)
                env["ANTHROPIC_API_KEY"] = route.token
                run_lab_process(
                    [sys.executable, "-I", str(script), str(host.getsockname()[1])],
                    environment=env,
                    private_root=tmp_path,
                    phase=phase,
                    timeout=30,
                    route=route,
                )
            assert json.loads((tmp_path / f"{phase}.stdout").read_text()) == 200
    assert run.evidence["total"]["requests"] == len(upstream.requests) == 2

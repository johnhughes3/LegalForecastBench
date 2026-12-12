"""Exercise the real socket handshake without requiring Podman in CI."""

from __future__ import annotations

import os
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from legalforecast.multiharness.harvey_lab import core_process, network_bootstrap
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError

import test_harvey_lab_gateway as gateway

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux network namespaces"
)
upstream = gateway.upstream
needs_pidfd = pytest.mark.skipif(
    not core_process.supports_pidfd_signaling(), reason="requires libc pidfd signaling"
)


@needs_pidfd
def test_loopback_handoff_survives_closing_the_original_listener(
    tmp_path: Path, upstream
) -> None:
    run = gateway._gateway(upstream, gateway._Journal()).start(
        gateway.REQUEST, tmp_path
    )
    parent, child = socket.socketpair()
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    with parent, child, ThreadPoolExecutor(max_workers=1) as worker:
        child.settimeout(4)
        ready = worker.submit(network_bootstrap._gateway_port, child)
        with run.phase("solve") as route, core_process._ingress(route, parent, 4):
            port = ready.result(timeout=5)
            assert parent.fileno() == -1
            assert gateway._post(route, port, 0.0, "2023-06-01", 0, {}) == 200
    assert run.evidence["total"]["requests"] == len(upstream.requests) == 1
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(("127.0.0.1", port)) != 0


def test_denied_process_handle_does_not_start_the_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream
) -> None:
    run = gateway._gateway(upstream, gateway._Journal()).start(
        gateway.REQUEST, tmp_path
    )
    monkeypatch.setattr(core_process, "open_pidfd", Mock(side_effect=PermissionError))
    parent, child = socket.socketpair()
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    with parent, child, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        socket.send_fds(child, [b"L"], [listener.fileno()])
        with (
            pytest.raises(LabCoreError, match="pidfd signaling"),
            run.phase("solve") as route,
            core_process._ingress(route, parent, 4),
        ):
            pytest.fail("acknowledged a process without a usable handle")
        parent.close()
        child.settimeout(1)
        assert child.recv(1) == b""
    assert not upstream.requests


@pytest.mark.parametrize(
    "failure", ["unbound", "bad handshake", "file", "early exit", "missing credentials"]
)
def test_no_acknowledgment_without_a_loopback_listener(
    tmp_path: Path, upstream, failure: str
) -> None:
    run = gateway._gateway(upstream, gateway._Journal()).start(
        gateway.REQUEST, tmp_path
    )
    parent, child = socket.socketpair()
    with parent, child, socket.socket() as listener, open(os.devnull, "rb") as regular:
        if failure == "early exit":
            child.shutdown(socket.SHUT_WR)
        else:
            fd = regular.fileno() if failure == "file" else listener.fileno()
            message = b"?" if failure == "bad handshake" else b"L"
            if failure != "missing credentials":
                parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            socket.send_fds(child, [message], [fd])
        with (
            pytest.raises(LabCoreError, match=r"listener|startup failed"),
            run.phase("solve") as route,
            core_process._ingress(route, parent, 4),
        ):
            pytest.fail("accepted an invalid listener")
        parent.close()
        child.settimeout(1)
        assert child.recv(1) == b""
    assert not upstream.requests


def test_bootstrap_must_receive_host_acknowledgment() -> None:
    parent, child = socket.socketpair()
    with parent, child, pytest.raises(RuntimeError, match="did not accept"):
        parent.sendall(b"?")
        network_bootstrap._gateway_port(child)


def test_bootstrap_checks_namespaces_before_changing_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only simulate the privileged system state. Never mount or change an
    # interface in the pytest process.
    bootstrap = network_bootstrap
    run = Mock()
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(run=run, DEVNULL=-3))
    monkeypatch.setattr(
        bootstrap,
        "os",
        SimpleNamespace(getpid=lambda: 1, getuid=lambda: 0, readlink=lambda _: "child"),
    )
    monkeypatch.setattr(
        bootstrap, "socket", SimpleNamespace(if_nameindex=lambda: [(1, "lo")])
    )
    files = {
        "/proc/self/uid_map": "0 1001 1\n1 100000 65536",
        "/proc/self/mountinfo": "31 24 0:27 / / rw shared:3 - rootfs / rw",
    }
    monkeypatch.setattr(
        bootstrap, "Path", lambda name: SimpleNamespace(read_text=lambda: files[name])
    )
    with pytest.raises(RuntimeError, match="namespaces"):
        bootstrap._prepare_network("1001", "child", "host")
    with pytest.raises(RuntimeError, match="namespaces"):
        bootstrap._prepare_network("1002", "host", "host")
    with pytest.raises(RuntimeError, match="private mounts"):
        bootstrap._prepare_network("1001", "host", "host")
    run.assert_not_called()
    files["/proc/self/mountinfo"] = "31 24 0:27 / / rw - rootfs / rw"
    bootstrap._prepare_network("1001", "host", "host")
    mount, loopback = run.call_args_list
    assert mount.args[0][0] == "mount" and mount.args[0][-2:] == ["tmpfs", "/run"]
    assert loopback.args[0] == ["ip", "link", "set", "dev", "lo", "up"]
    assert mount.kwargs["check"] and loopback.kwargs["check"]


def test_early_launcher_exit_cannot_execute_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream
) -> None:
    # The placeholder launcher exits before the process-handle handshake.
    monkeypatch.setattr(core_process, "supports_pidfd_signaling", lambda: True)
    for name in ("podman", "ip", "mount", "unshare"):
        (tmp_path / name).symlink_to("/bin/false")
    if os.getuid() == 0:
        monkeypatch.setattr(os, "getuid", lambda: 1001)
    env = dict(
        PATH=str(tmp_path),
        XDG_RUNTIME_DIR=str(tmp_path),
        DOCKER_HOST="ignored",
        CONTAINER_HOST="ignored",
    )
    run = gateway._gateway(upstream, gateway._Journal()).start(
        gateway.REQUEST, tmp_path
    )
    with (
        pytest.raises(LabCoreError, match="startup failed"),
        run.phase("solve") as route,
    ):
        core_process.run_lab_process(
            [sys.executable, "-c", "print('uncontained')"],
            environment=env,
            private_root=tmp_path,
            timeout=5,
            phase="solve",
            route=route,
        )
    assert "DOCKER_HOST" not in env and "CONTAINER_HOST" not in env
    assert not (tmp_path / "solve.stdout").read_bytes()
    assert not upstream.requests


@needs_pidfd
@pytest.mark.parametrize(
    ("fault", "failure"), [("interrupt", "timeout"), ("error", "exited 7")]
)
def test_child_failure_after_binding_closes_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream, fault: str, failure: str
) -> None:
    # Test cleanup with a real subprocess and fd transfer. Only the native
    # replay exercises the Podman launch and the private namespaces.
    wrapper = """import os, signal, subprocess, sys
signal.signal(signal.SIGINT, lambda *_: os._exit(1))
sys.exit(subprocess.call(sys.argv[1:]))
"""
    monkeypatch.setattr(
        core_process,
        "_isolated_argv",
        lambda argv, env: [sys.executable, "-I", "-c", wrapper, *argv],
    )
    script = """import runpy, signal, socket, sys, time
with socket.socket(fileno=0) as channel:
    port = runpy.run_path(sys.argv[1])["_gateway_port"](channel)
print(port, flush=True)
if sys.argv[2] == "error":
    sys.exit(7)
try:
    signal.pause()
except KeyboardInterrupt:
    time.sleep(0.5)  # Cleanup must finish before the wrapper exits.
    print("interrupted", flush=True)
"""
    run = gateway._gateway(upstream, gateway._Journal()).start(
        gateway.REQUEST, tmp_path
    )
    with pytest.raises(LabCoreError, match=failure), run.phase("evaluate") as route:
        core_process.run_lab_process(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                script,
                network_bootstrap.__file__,
                fault,
            ],
            environment={},
            private_root=tmp_path,
            timeout=3,
            phase="evaluate",
            route=route,
        )
    port, *messages = (tmp_path / "evaluate.stdout").read_text().splitlines()
    assert messages == (["interrupted"] if fault == "interrupt" else [])
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(("127.0.0.1", int(port))) != 0
    assert not upstream.requests and not run.evidence

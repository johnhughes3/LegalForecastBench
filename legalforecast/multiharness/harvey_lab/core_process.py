"""Run an upstream LAB command, isolating both SDK phases when metered."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path
from time import monotonic

from legalforecast.multiharness.harvey_lab.core_request import LabCoreError, LabRoute
from legalforecast.multiharness.process_containment import (
    ProcessContainmentHandle,
    cleanup_process_containment,
    open_pidfd,
    send_pidfd_signal,
    supports_pidfd_signaling,
)
from legalforecast.multiharness.spec import POSIX_PROCESS_GROUP_CONTAINMENT


def _isolated_argv(argv: list[str], env: dict[str, str]) -> list[str]:
    runtime = env.get("XDG_RUNTIME_DIR")
    if (
        sys.platform != "linux"
        or os.getuid() == 0
        or not supports_pidfd_signaling()
        or not runtime
        or not Path(runtime).is_absolute()
        or Path(runtime).resolve().is_relative_to("/run")
        or any(
            (Path(runtime) / name).exists()
            for name in ("docker.sock", "podman/podman.sock", "bus")
        )
        or not all(
            shutil.which(tool, path=env.get("PATH", os.defpath))
            for tool in ("podman", "unshare", "ip", "mount")
        )
    ):
        raise LabCoreError(
            "LAB private network requires Linux pidfd support in libc (glibc 2.36+), "
            "rootless Podman, ip, mount, unshare and a dedicated XDG_RUNTIME_DIR "
            "outside /run"
        )
    env.pop("DOCKER_HOST", None)
    env.pop("CONTAINER_HOST", None)
    return [
        "podman",
        "unshare",
        "unshare",
        "--net",
        "--mount",
        "--propagation",
        "private",
        "--pid",
        "--fork",
        "--kill-child",
        "--mount-proc",
        "--",
        argv[0],
        "-B",
        "-I",
        str(Path(__file__).with_name("network_bootstrap.py")),
        str(os.getuid()),
        os.readlink("/proc/self/ns/net"),
        os.readlink("/proc/self/ns/mnt"),
        *argv,
    ]


@contextmanager
def _ingress(route: LabRoute, channel: socket.socket, timeout: float) -> Generator[int]:
    """Use the child namespace's listener directly, with no proxy or host port."""
    with ExitStack() as handles:
        try:
            channel.settimeout(min(timeout, 30))
            # The kernel reports the sender in the host PID namespace.
            # Keep its handle across exec, so a timeout reaches only the SDK.
            space = socket.CMSG_SPACE(struct.calcsize("iII")) + socket.CMSG_SPACE(
                struct.calcsize("i")
            )
            message, control, flags, _ = channel.recvmsg(1, space)
            fds: list[int] = []
            pid = 0
            for level, kind, data in control:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    fds.extend(fd for (fd,) in struct.iter_unpack("i", data))
                elif level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS:
                    pid, uid, _ = struct.unpack("iII", data)
                    if uid != os.getuid():
                        pid = 0
            if message != b"L" or flags or len(fds) != 1 or pid <= 0:
                for fd in fds:
                    os.close(fd)
                raise LabCoreError("LAB private network startup failed")
            fd = fds[0]
            try:
                listener = socket.socket(fileno=fd)
            except OSError:
                os.close(fd)
                raise
            handles.enter_context(listener)
            listener.set_inheritable(False)
            if (
                listener.family != socket.AF_INET
                or listener.getsockname()[0] != "127.0.0.1"
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            ):
                raise LabCoreError("LAB requires a private loopback listener")
            try:
                sdk = open_pidfd(pid)
                handles.callback(os.close, sdk)
                send_pidfd_signal(sdk, 0)
            except OSError as exc:
                raise LabCoreError(
                    "LAB private network requires pidfd signaling"
                ) from exc
            handles.enter_context(route.serve(listener))
            channel.sendall(b"R")
            channel.close()
        except OSError as exc:
            raise LabCoreError("LAB private network listener unavailable") from exc
        yield sdk


def run_lab_process(
    argv: list[str],
    *,
    environment: dict[str, str],
    private_root: Path,
    phase: str,
    timeout: float,
    route: LabRoute | None,
) -> None:
    """Fail before importing the SDK if the private gateway cannot be served."""
    with (
        (private_root / f"{phase}.stdout").open("wb") as stdout,
        (private_root / f"{phase}.stderr").open("wb") as stderr,
        ExitStack() as channels,
    ):
        child: socket.socket | None = None
        ingress = nullcontext()
        if route is not None:
            argv = _isolated_argv(argv, environment)
            parent, child = socket.socketpair()
            channels.enter_context(parent)
            channels.enter_context(child)
            parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            ingress = _ingress(route, parent, timeout)
        deadline = monotonic() + timeout
        process = subprocess.Popen(
            argv,
            cwd=private_root,
            env=environment,
            stdin=child.fileno() if child is not None else subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        handle = ProcessContainmentHandle(
            requested=POSIX_PROCESS_GROUP_CONTAINMENT, process_group_id=process.pid
        )
        try:
            if child is not None:
                child.close()
            with ingress as sdk:
                try:
                    returncode = process.wait(timeout=max(0, deadline - monotonic()))
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    # The sandbox needs its wrappers alive while it removes the
                    # tool container. Only interrupt the SDK itself first.
                    if sdk is not None:
                        with suppress(ProcessLookupError):
                            send_pidfd_signal(sdk, signal.SIGINT)
                    else:
                        process.send_signal(signal.SIGINT)
                    # The outer finally terminates any remaining processes.
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=65)
                    if isinstance(exc, KeyboardInterrupt):
                        raise
                    raise LabCoreError(
                        f"LAB {phase} exceeded its timeout; inspect private logs"
                    ) from exc
        finally:
            cleanup_process_containment(handle, process, grace_seconds=3)
    if returncode:
        raise LabCoreError(f"LAB {phase} exited {returncode}; inspect private logs")

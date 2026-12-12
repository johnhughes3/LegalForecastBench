"""Start the pinned LAB process after creating its private gateway listener.

Runs as a standalone script in the upstream interpreter, before lab_core is
imported. The only inherited channel is a socketpair on stdin. Never expose
that channel, a host socket or an external network to the model's tools.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path


def _prepare_network(owner: str, network: str, mounts: str) -> None:
    uid_map = Path("/proc/self/uid_map").read_text().splitlines()[0].split()
    if (
        os.getpid() != 1
        or os.getuid() != 0
        or int(owner) <= 0
        or uid_map != ["0", owner, "1"]
        or os.readlink("/proc/self/ns/net") == network
        or os.readlink("/proc/self/ns/mnt") == mounts
        or {name for _, name in socket.if_nameindex()} != {"lo"}
    ):
        raise RuntimeError(
            "LAB requires fresh rootless process, mount and network namespaces"
        )
    # unshare --propagation private prevents mount propagation. Check this
    # independently before covering the host runtime and its control sockets.
    for entry in Path("/proc/self/mountinfo").read_text().splitlines():
        if any(v.startswith("shared:") for v in entry.split(" - ", 1)[0].split()[6:]):
            raise RuntimeError("LAB requires private mounts")
    subprocess.run(
        [
            "mount",
            "-t",
            "tmpfs",
            "-o",
            "nosuid,noexec,nodev,mode=755,size=1m",
            "tmpfs",
            "/run",
        ],
        stdin=subprocess.DEVNULL,
        check=True,
    )
    subprocess.run(
        ["ip", "link", "set", "dev", "lo", "up"], stdin=subprocess.DEVNULL, check=True
    )


def _gateway_port(channel: socket.socket) -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        socket.send_fds(channel, [b"L"], [listener.fileno()])
        if channel.recv(1) != b"R":
            raise RuntimeError("LAB gateway did not accept the private listener")
        return port


def main() -> None:
    """Start the upstream SDK after handing the gateway its private listener."""
    owner, network, mounts, *command = sys.argv[1:]
    _prepare_network(owner, network, mounts)
    with socket.socket(fileno=0) as channel:
        port = _gateway_port(channel)
    # The SDK never receives an endpoint outside this network or a channel
    # back to the host. Its helper processes can still use local Podman.
    with open(os.devnull, "rb") as null:
        if null.fileno() == 0:
            os.set_inheritable(0, True)
        else:
            os.dup2(null.fileno(), 0, inheritable=True)
        os.environ["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
        os.execv(command[0], command)


if __name__ == "__main__":
    main()

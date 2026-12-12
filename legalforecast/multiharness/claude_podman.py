#!/usr/bin/python3 -I
"""Install and run the nested Claude Code Bash boundary in a private OCI root.

The trusted, authenticated client needs a network connection. Its Bash children
do not. The pinned client's own seccomp launcher requires capabilities that the
outer container deliberately drops. Have bubblewrap apply the child filter
directly and cover the existing container procfs after the client's last bind.
This file also runs inside the container with only the system Python library.
"""

from __future__ import annotations

import ctypes as ct
import errno
import json
import os
import sys
from pathlib import Path
from typing import Final

MANAGED_ROOT: Final = Path("/etc/claude-code")
_BWRAP: Final = "/usr/bin/bwrap"
_LAUNCHER: Final = MANAGED_ROOT / "lfb-bwrap"
_POLICY: Final = MANAGED_ROOT / "bash.bpf"
# Linux libseccomp ABI. The argument order for clone is x86-64 specific.
_SCMP_ACT_ALLOW: Final = 0x7FFF0000
_SCMP_ACT_ERRNO: Final = 0x00050000
_SCMP_CMP_MASKED_EQ: Final = 7
_CLONE_NEWUSER: Final = 0x10000000


class _ArgComparison(ct.Structure):
    _fields_ = [
        ("arg", ct.c_uint),
        ("op", ct.c_int),
        ("mask", ct.c_uint64),
        ("value", ct.c_uint64),
    ]


def _export_filter(fd: int) -> None:
    """Compile once before launch. libseccomp rejects foreign ABIs by default."""

    if os.uname().machine != "x86_64":
        raise RuntimeError("Claude community Bash requires Linux x86-64")
    lib = ct.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = (ct.c_uint32,)
    lib.seccomp_init.restype = ct.c_void_p
    lib.seccomp_release.argtypes = (ct.c_void_p,)
    lib.seccomp_release.restype = None
    lib.seccomp_syscall_resolve_name.argtypes = (ct.c_char_p,)
    lib.seccomp_rule_add_array.argtypes = (
        ct.c_void_p,
        ct.c_uint32,
        ct.c_int,
        ct.c_uint,
        ct.POINTER(_ArgComparison),
    )
    lib.seccomp_export_bpf.argtypes = (ct.c_void_p, ct.c_int)
    context = lib.seccomp_init(_SCMP_ACT_ALLOW)
    if not context:
        raise RuntimeError("could not initialize the Claude Bash filter")

    def deny(
        name: str, comparison: _ArgComparison | None = None, error: int = errno.EPERM
    ) -> None:
        number = lib.seccomp_syscall_resolve_name(name.encode())
        if (
            number < 0
            or lib.seccomp_rule_add_array(
                context,
                _SCMP_ACT_ERRNO | error,
                number,
                int(comparison is not None),
                ct.byref(comparison) if comparison is not None else None,
            )
            != 0
        ):
            raise RuntimeError(f"could not filter {name} for Claude Bash")

    try:
        for syscall in (
            "socket",
            "io_uring_setup",
            "unshare",
            "mount",
            "umount2",
            "setns",
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "pidfd_getfd",
        ):
            deny(syscall)
        # libc falls back to clone for ordinary process and thread creation.
        deny("clone3", error=errno.ENOSYS)
        deny(
            "clone",
            _ArgComparison(0, _SCMP_CMP_MASKED_EQ, _CLONE_NEWUSER, _CLONE_NEWUSER),
        )
        if lib.seccomp_export_bpf(context, fd) or not os.fstat(fd).st_size:
            raise RuntimeError("could not export the Claude Bash filter")
    finally:
        lib.seccomp_release(context)


def install(rootfs: Path) -> None:
    """Supply an immutable, container-only managed policy to the reviewed CLI."""

    directory = rootfs / MANAGED_ROOT.relative_to("/")
    directory.mkdir(mode=0o755, parents=True)
    launcher = directory / _LAUNCHER.name
    launcher.write_bytes(Path(__file__).read_bytes())
    launcher.chmod(0o555)
    with (directory / _POLICY.name).open("xb") as policy:
        _export_filter(policy.fileno())
        os.fchmod(policy.fileno(), 0o444)
    # Managed bwrapPath binds the two nested-mode options to the guard below.
    # The replacement blocks creation of *all* sockets, including AF_UNIX.
    settings: dict[str, object] = {
        "sandbox": {
            "bwrapPath": str(_LAUNCHER),
            "enableWeakerNestedSandbox": True,
            "network": {"allowAllUnixSockets": True, "allowedDomains": []},
            "filesystem": {"denyRead": ["/proc"], "denyWrite": ["/proc"]},
        },
        "permissions": {
            "deny": [
                "Read(//proc)",
                "Read(//proc/**)",
                "Edit(//proc)",
                "Edit(//proc/**)",
            ]
        },
    }
    managed = directory / "managed-settings.json"
    managed.write_text(json.dumps(settings), encoding="utf-8")
    managed.chmod(0o444)


def _launch(args: list[str]) -> None:
    """Preserve the two fixed startup probes and filter every actual command."""

    if args in (
        ["--version"],
        ["--unshare-user", "--unshare-net", "--dev-bind", "/", "/", "/bin/true"],
    ):
        os.execv(_BWRAP, [_BWRAP, *args])
    index = args.index("--")
    required = {
        "--new-session",
        "--die-with-parent",
        "--unshare-net",
        "--unshare-user",
        "--unshare-pid",
    }
    if not required.issubset(args[:index]):
        raise SystemExit("missing Claude Bash namespace isolation")
    auth = os.environ["CLAUDE_CONFIG_DIR"]
    if not Path(auth).is_absolute() or auth == "/":
        raise SystemExit("missing Claude authentication directory")
    for path in ("/proc", auth):
        args[index:index] = ["--tmpfs", path, "--remount-ro", path]
    with _POLICY.open("rb") as policy:
        descriptor = policy.fileno()
        os.set_inheritable(descriptor, True)
        os.execv(_BWRAP, [_BWRAP, "--add-seccomp-fd", str(descriptor), *args])


if __name__ == "__main__":
    _launch(sys.argv[1:])

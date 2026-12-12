"""Claude Code identity, native login and observed usage for OpenClaw."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from legalforecast.multiharness.local_cli_identity import (
    ExecutableIdentityPin,
    verify_executable_digest,
)
from legalforecast.multiharness.native_cli_subscription import (
    NativeCliSubscriptionPresence,
)

BACKEND = "lfb-claude-cli"
MODEL = "claude-opus-5-5"
MODEL_KEY = f"anthropic:{MODEL}"
CLAUDE = ExecutableIdentityPin(
    basename="claude",
    version="2.1.322 (Claude Code)",
    sha256="bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478",
    distribution_kind="standalone-cli",
)


def resolve_login(root: Path, search_path: str) -> str:
    """Bind native status and execution to the same exact Claude executable."""

    cli = verify_executable_digest(CLAUDE, ("claude",), search_path=search_path)
    command = cli.resolved_argv[0]
    NativeCliSubscriptionPresence("claude", config_root=root, role="solver").prove(
        {"PATH": search_path}
    )
    verify_executable_digest(CLAUDE, (command,), search_path=search_path)
    return command


def usage(raw: object) -> dict[str, int]:
    """Claude's input count excludes cache tokens. OpenClaw can omit fields."""

    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid OpenClaw usage")
    observed = cast(Mapping[str, object], raw)
    counts: dict[str, int] = {}
    for field, key in (
        ("input", "uncached_input_tokens"),
        ("output", "output_tokens"),
        ("cacheRead", "cache_read_tokens"),
        ("cacheWrite", "cache_write_tokens"),
    ):
        value = observed.get(field)
        if value is None:
            continue
        if type(value) is not int or value < 0:
            raise ValueError("Invalid OpenClaw usage count")
        counts[key] = value
    inputs = ("uncached_input_tokens", "cache_read_tokens", "cache_write_tokens")
    if all(key in counts for key in inputs):
        counts["input_tokens"] = sum(counts[key] for key in inputs)
        if "output_tokens" in counts:
            counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts

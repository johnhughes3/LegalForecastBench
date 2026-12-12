"""Admit the one Codex device grant created by the pinned Hermes CLI."""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from legalforecast._json_io import read_json_object_safe
from legalforecast.immutable_io import ensure_private_directory

HERMES_CODEX_PROVIDER = "openai-codex"
CODEX_ENDPOINT = "https://chatgpt.com/backend-api/codex"

# `hermes auth add openai-codex` initializes these even in a brand-new home.
# Task execution uses a fresh profile. The only inherited grant is auth.json.
_LOGIN_DIRS = frozenset(
    {
        "profiles",
        "audio_cache",
        "image_cache",
        "pairing",
        "skills",
        "hooks",
        "cache",
        "cache/scratch",
        "cron",
        "logs",
        "logs/curator",
        "sessions",
        "memories",
    }
)
_LOGIN_FILES = frozenset(
    {
        "auth.json",
        "auth.lock",
        "SOUL.md",
        "logs/agent.log",
        "logs/errors.log",
        "cache/scratch/.last_prune",
    }
)
_GRANT_FIELDS = frozenset(
    {
        "id",
        "label",
        "auth_type",
        "priority",
        "source",
        "access_token",
        "refresh_token",
        "last_status",
        "last_status_at",
        "last_error_code",
        "last_error_reason",
        "last_error_message",
        "last_error_reset_at",
        "base_url",
        "last_refresh",
        "request_count",
    }
)


class HermesAdapterError(RuntimeError):
    """A runtime or output violated the pinned bridge contract."""


def _check_login_files(root: Path, directory: Path) -> None:
    for path in directory.iterdir():
        name = path.relative_to(root).as_posix()
        st = path.lstat()
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise HermesAdapterError("Hermes role state must be owner-private")
        if name in _LOGIN_DIRS and stat.S_ISDIR(st.st_mode):
            if name == "profiles" and any(path.iterdir()):
                raise HermesAdapterError("Hermes role contains an existing profile")
            _check_login_files(root, path)
        elif (
            name not in _LOGIN_FILES or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
        ):
            raise HermesAdapterError(
                "Hermes subscription config contains unsupported state"
            )


def validate_subscription_config_dir(config_dir: Path) -> Path:
    """Accept only one native grant, no API or secondary profile fallback."""
    try:
        metadata = config_dir.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077
        ):
            raise HermesAdapterError(
                "Hermes role must be a real owner-private directory"
            )
        root = config_dir.resolve(strict=True)
        _check_login_files(root, root)
    except OSError as exc:
        raise HermesAdapterError("Hermes subscription config is unavailable") from exc
    store = read_json_object_safe(
        root / "auth.json",
        error_factory=HermesAdapterError,
        missing_message=lambda _: "Hermes subscription auth.json is unavailable",
        non_object_message=lambda _: "Hermes subscription auth.json is invalid",
    )
    pool = store.get("credential_pool")
    if (
        store.keys()
        - {"version", "providers", "active_provider", "updated_at", "credential_pool"}
        or store.get("version") != 1
        or store.get("providers") != {}
        or store.get("active_provider") != HERMES_CODEX_PROVIDER
        or not isinstance(pool, dict)
        or set(cast(dict[str, object], pool)) != {HERMES_CODEX_PROVIDER}
    ):
        raise HermesAdapterError("Hermes requires only the native Codex device login")
    rows = cast(dict[str, object], pool)[HERMES_CODEX_PROVIDER]
    if not isinstance(rows, list) or len(cast(list[object], rows)) != 1:
        raise HermesAdapterError("Hermes requires exactly one Codex grant")
    row = cast(list[object], rows)[0]
    if not isinstance(row, dict):
        raise HermesAdapterError("Hermes Codex grant is malformed")
    grant = cast(dict[str, object], row)
    if (
        grant.keys() - _GRANT_FIELDS
        or grant.get("auth_type") != "oauth"
        or grant.get("source") != "manual:device_code"
        or grant.get("base_url") != CODEX_ENDPOINT
        or not all(
            isinstance(v, str) and v.strip()
            for v in (grant.get("access_token"), grant.get("refresh_token"))
        )
    ):
        raise HermesAdapterError("Hermes requires a complete native Codex device grant")
    return root


@contextmanager
def subscription_profile(root: Path) -> Generator[Path]:
    """Inherit auth through Hermes' root lookup without copying credentials."""
    profiles = ensure_private_directory(root / "profiles")
    with tempfile.TemporaryDirectory(prefix="lfb-", dir=profiles) as profile:
        yield Path(profile)

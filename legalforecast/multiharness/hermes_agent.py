"""Pinned Hermes community command adapter with host-owned task tools."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from legalforecast._json_io import read_json_object_safe, write_json_object_safe
from legalforecast.contracts import (
    MULTIHARNESS_SYSTEM_BUNDLE_LABEL_V1,
    RAW_BYTES_PREFIXED_SHA256_V1,
)
from legalforecast.immutable_io import ensure_private_directory
from legalforecast.multiharness.adapters import AdapterPreparation, ToolExecutor
from legalforecast.multiharness.auth_profiles import (
    CONTRIBUTOR_SUBSCRIPTION,
    LOCAL_CLI_SUBSCRIPTION_CATEGORY,
    PUBLISHED_API_KEY,
)
from legalforecast.multiharness.command_adapter import CommandAdapter
from legalforecast.multiharness.hermes_artifacts import build_result
from legalforecast.multiharness.host_environment import (
    build_host_subprocess_environment,
)
from legalforecast.multiharness.release_runtime import write_release_create_only
from legalforecast.multiharness.solver_inputs import SOLVER_INPUT_ENTRY_PATH
from legalforecast.multiharness.spec import (
    TOOL_REQUEST_SCHEMA_VERSION,
    TOOL_RESPONSE_SCHEMA_VERSION,
    AdapterCapabilities,
    AdapterManifest,
    RunRequest,
    RunResult,
)

ADAPTER_ID = "hermes-agent"
ADAPTER_VERSION = "1.0.0"
HERMES_TAG = "v2026.9.24"
HERMES_COMMIT = "f97608f178d1ffeca59860195ab7da295f7c8e5f"
HERMES_VERSION = "0.21.5"
HERMES_CODEX_PROVIDER = "openai-codex"
SUBSCRIPTION_AUTH_MODE = "contributor-subscription"
SUBSCRIPTION_COST_BASIS = "subscription_unallocable"
SUBSCRIPTION_COST_REASON = "flat_subscription_has_no_per_call_allocation"


class HermesAdapterError(RuntimeError):
    """A runtime or output violated the pinned bridge contract."""


def adapter_bundle_sha256() -> str:
    """Bind resume and public provenance to all three bridge modules."""

    payload = b"".join(
        name.encode() + b"\0" + Path(__file__).with_name(name).read_bytes()
        for name in ("hermes_agent.py", "hermes_runtime.py", "hermes_artifacts.py")
    )
    return str(
        RAW_BYTES_PREFIXED_SHA256_V1.commit(
            payload, domain=MULTIHARNESS_SYSTEM_BUNDLE_LABEL_V1
        ).digest
    )


def capabilities() -> AdapterCapabilities:
    """Advertise the LFB-only, host-tool bridge."""

    return AdapterCapabilities(
        adapter_id=ADAPTER_ID,
        adapter_version=ADAPTER_VERSION,
        supported_families=("legalforecast_mtd",),
        supported_scoring_modes=("lfb_brier",),
        supports_sandbox_policy=True,
        tool_protocol_version=TOOL_REQUEST_SCHEMA_VERSION,
        capabilities_sha256=adapter_bundle_sha256(),
    )


def validate_checkout(checkout: Path) -> Path:
    """Require the frozen release, clean source, and no project credentials."""

    checkout = checkout.resolve(strict=True)

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        return result.stdout.strip()

    if (
        git("rev-parse", "HEAD") != HERMES_COMMIT
        or git("rev-parse", f"{HERMES_TAG}^{{commit}}") != HERMES_COMMIT
    ):
        raise HermesAdapterError("Hermes release tag/commit does not match the pin")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise HermesAdapterError("Hermes checkout must be clean")
    if (checkout / ".env").exists() or (checkout / ".env").is_symlink():
        raise HermesAdapterError("Hermes checkout must not contain project credentials")
    interpreter = checkout / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        raise HermesAdapterError(
            "install the pinned Hermes lock with Python 3.13 first"
        )
    return interpreter


def validate_subscription_config_dir(config_dir: Path) -> Path:
    """Require one owner-private Hermes role root with one native Codex grant."""

    if config_dir.is_symlink():
        raise HermesAdapterError("Hermes config directory must not be a symlink")
    try:
        resolved = config_dir.resolve(strict=True)
        metadata = resolved.stat()
    except OSError as exc:
        raise HermesAdapterError("Hermes subscription config is unavailable") from exc
    if not stat.S_ISDIR(metadata.st_mode):
        raise HermesAdapterError("Hermes config directory must be a directory")
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise HermesAdapterError("Hermes config directory must be owner-private")

    allowed_entries = {"auth.json", "profiles"}
    try:
        entries = {entry.name: entry for entry in resolved.iterdir()}
    except OSError as exc:
        raise HermesAdapterError("Hermes subscription config is unreadable") from exc
    if set(entries).difference(allowed_entries):
        raise HermesAdapterError(
            "Hermes subscription config contains unsupported state"
        )
    profiles = entries.get("profiles")
    if profiles is not None:
        if (
            profiles.is_symlink()
            or not profiles.is_dir()
            or profiles.stat().st_uid != os.geteuid()
            or stat.S_IMODE(profiles.stat().st_mode) & 0o077
        ):
            raise HermesAdapterError("Hermes profile root must be a real directory")
        try:
            if any(profiles.iterdir()):
                raise HermesAdapterError(
                    "Hermes subscription config contains an existing profile"
                )
        except OSError as exc:
            raise HermesAdapterError("Hermes profile root is unreadable") from exc

    auth_path = entries.get("auth.json")
    if (
        auth_path is None
        or auth_path.is_symlink()
        or not auth_path.is_file()
        or stat.S_IMODE(auth_path.stat().st_mode) & 0o077
    ):
        raise HermesAdapterError("Hermes subscription auth.json is unavailable")
    try:
        store_value: object = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HermesAdapterError("Hermes subscription auth.json is invalid") from exc
    if not isinstance(store_value, dict):
        raise HermesAdapterError("Hermes subscription auth.json is invalid")
    store = cast(dict[str, object], store_value)
    if set(store).difference({"version", "providers", "active_provider"}):
        raise HermesAdapterError("Hermes subscription auth.json has unsupported state")
    if store.get("version") != 1:
        raise HermesAdapterError("Hermes subscription auth.json version is unsupported")
    if store.get("active_provider") not in {None, HERMES_CODEX_PROVIDER}:
        raise HermesAdapterError("Hermes subscription auth selects another provider")
    providers_value = store.get("providers")
    if not isinstance(providers_value, dict):
        raise HermesAdapterError(
            "Hermes subscription auth must contain exactly one Codex provider"
        )
    provider_record = cast(dict[object, object], providers_value)
    if set(provider_record) != {HERMES_CODEX_PROVIDER}:
        raise HermesAdapterError(
            "Hermes subscription auth must contain exactly one Codex provider"
        )
    providers = cast(dict[str, object], provider_record)
    state_value = providers[HERMES_CODEX_PROVIDER]
    if not isinstance(state_value, dict):
        raise HermesAdapterError("Hermes Codex auth state is unsupported")
    state = cast(dict[object, object], state_value)
    if set(state).difference({"tokens", "last_refresh", "auth_mode"}):
        raise HermesAdapterError("Hermes Codex auth state is unsupported")
    if state.get("auth_mode") not in {None, "chatgpt"}:
        raise HermesAdapterError("Hermes Codex auth is not ChatGPT-native")
    tokens_value = state.get("tokens")
    if not isinstance(tokens_value, dict):
        raise HermesAdapterError("Hermes Codex auth must contain one native token pair")
    token_record = cast(dict[object, object], tokens_value)
    if set(token_record) != {"access_token", "refresh_token"}:
        raise HermesAdapterError("Hermes Codex auth must contain one native token pair")
    tokens = cast(dict[str, object], token_record)
    if any(type(value) is not str or not value for value in tokens.values()):
        raise HermesAdapterError("Hermes Codex auth token pair is incomplete")
    return resolved


def _fresh_subscription_profile(config_dir: Path) -> Path:
    """Create an ephemeral profile below a validated subscription role root."""

    profiles = config_dir / "profiles"
    ensure_private_directory(profiles)
    profile = profiles / f"lfb-{uuid.uuid4().hex}"
    ensure_private_directory(profile)
    return profile


def _remove_fresh_subscription_profile(profile: Path, config_dir: Path) -> None:
    """Remove only the profile this invocation created, never the role root."""

    profiles = config_dir / "profiles"
    if profile.parent != profiles or profile.is_symlink() or not profile.is_dir():
        return
    shutil.rmtree(profile)


def run(
    request: RunRequest,
    workspace: Path,
    checkout: Path,
    *,
    gateway: dict[str, object] | None = None,
    auth_profile: str | None = None,
    hermes_config_dir: Path | None = None,
) -> RunResult:
    """Run a fresh managed Hermes conversation using the parent's tool channel."""

    if (request.adapter.adapter_id, request.adapter.adapter_version) != (
        ADAPTER_ID,
        ADAPTER_VERSION,
    ) or (request.task.family, request.task.scoring_mode) != (
        "legalforecast_mtd",
        "lfb_brier",
    ):
        raise HermesAdapterError("unsupported adapter or task contract")
    provider, separator, model = request.model_key.partition(":")
    if gateway is None:
        if auth_profile != CONTRIBUTOR_SUBSCRIPTION:
            raise HermesAdapterError(
                "Hermes community execution requires contributor-subscription"
            )
        if request.sandbox_policy.allowed_provider_env_vars:
            raise HermesAdapterError(
                "Hermes subscription execution cannot receive provider "
                "environment variables"
            )
        if provider != HERMES_CODEX_PROVIDER or not separator or not model:
            raise HermesAdapterError("model must use openai-codex:<model>")
        if hermes_config_dir is None:
            raise HermesAdapterError("Hermes subscription config is required")
    else:
        endpoint = urlsplit(str(gateway.get("base_url", "")))
        if (
            provider != "anthropic"
            or not model
            or request.sandbox_policy.allowed_provider_env_vars
            or gateway.get("request_sha256") != request.request_sha256
            or gateway.get("model_key") != request.model_key
            or endpoint.scheme != "http"
            or endpoint.hostname != "127.0.0.1"
            or endpoint.port is None
            or endpoint.path not in {"", "/"}
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
            or not isinstance(gateway.get("capability_token"), str)
            or not gateway["capability_token"]
            or type(gateway.get("max_output_tokens")) is not int
            or cast(int, gateway["max_output_tokens"]) <= 0
            or gateway.get("reasoning_config")
            not in (
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
                {"effort": "max"},
            )
        ):
            raise HermesAdapterError("invalid host-owned Anthropic gateway route")
        if (
            auth_profile not in {None, PUBLISHED_API_KEY}
            or hermes_config_dir is not None
        ):
            raise HermesAdapterError("paid Hermes cannot use subscription config")
    units = request.task.metadata.get("required_unit_ids")
    if (
        not isinstance(units, list | tuple)
        or not units
        or any(
            not isinstance(unit, str) or not unit.strip()
            for unit in cast(Sequence[object], units)
        )
    ):
        raise HermesAdapterError("required_unit_ids must contain non-empty strings")
    required_units = list(cast(Sequence[str], units))
    if len(set(required_units)) != len(required_units):
        raise HermesAdapterError("required_unit_ids must be unique")
    config_dir = (
        validate_subscription_config_dir(hermes_config_dir)
        if gateway is None and hermes_config_dir is not None
        else None
    )
    interpreter = validate_checkout(checkout)
    if gateway is not None:
        version = subprocess.run(
            [str(interpreter), "--version"],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if version.stdout.strip() != "Python 3.13.15":
            raise HermesAdapterError("protected Hermes requires Python 3.13.15")
    private_logs = ensure_private_directory(workspace.absolute() / "private-logs")
    attempt = Path(tempfile.mkdtemp(prefix="hermes-", dir=private_logs))
    environment = build_host_subprocess_environment(attempt)
    hermes_home = (
        _fresh_subscription_profile(config_dir)
        if config_dir is not None
        else attempt / "profile"
    )
    if config_dir is None:
        ensure_private_directory(hermes_home)
    environment["HERMES_HOME"] = str(hermes_home)
    environment["HERMES_GUEST_ONBOARDING"] = "0"
    environment["HERMES_IGNORE_RULES"] = "1"
    environment["HERMES_SAFE_MODE"] = "1"
    try:
        # JSON is valid YAML. A fresh profile has no plugins, MCP, or saved auth.
        write_json_object_safe(
            hermes_home / "config.yaml",
            {
                "memory": {"memory_enabled": False, "user_profile_enabled": False},
                "plugins": {"enabled": []},
                "mcp_servers": {},
                "platform_toolsets": {"cli": ["legalforecast"]},
                "tools": {"tool_search": {"enabled": "off"}},
            },
        )
        session_id = str(uuid.uuid4())
        config_path = attempt / "request.json"
        write_json_object_safe(
            config_path,
            {
                "checkout": str(checkout.resolve()),
                "request_id": request.request_id,
                "model": model,
                "gateway": gateway,
                "auth_profile": auth_profile,
                "required_unit_ids": required_units,
                "session_id": session_id,
                "working_directory": str(attempt),
                "solver_input_path": SOLVER_INPUT_ENTRY_PATH,
                "tool_request_schema": TOOL_REQUEST_SCHEMA_VERSION,
                "tool_response_schema": TOOL_RESPONSE_SCHEMA_VERSION,
            },
        )
    except BaseException:
        if config_dir is not None:
            _remove_fresh_subscription_profile(hermes_home, config_dir)
        raise
    trajectory = attempt / "trajectory.json"
    # Inherit the command adapter's JSONL channel. Hermes' tool handler is the
    # sole writer; runtime diagnostics go to the parent's private stderr log.
    try:
        with tempfile.TemporaryFile(dir=attempt) as output_file:
            process = subprocess.run(
                [
                    str(interpreter),
                    str(Path(__file__).with_name("hermes_runtime.py")),
                    str(config_path),
                    str(output_file.fileno()),
                ],
                cwd=attempt,
                env=environment,
                pass_fds=(output_file.fileno(),),
                check=False,
                timeout=min(240, request.sandbox_policy.timeout_seconds),
            )
            if process.returncode:
                raise HermesAdapterError("Hermes managed runtime failed")
            output_file.seek(0)
            raw = output_file.read(16_777_217)
    finally:
        if config_dir is not None:
            _remove_fresh_subscription_profile(hermes_home, config_dir)
    if not raw or len(raw) > 16_777_216:
        raise HermesAdapterError("missing or oversized Hermes trajectory")
    write_release_create_only(trajectory, raw, mode=0o600)
    decoded: object = json.loads(raw)
    if not isinstance(decoded, dict):
        raise HermesAdapterError("Hermes trajectory is malformed")
    execution = cast(dict[str, object], decoded)
    result = execution.get("result")
    if not isinstance(result, dict):
        raise HermesAdapterError("Hermes result is malformed")
    result = cast(dict[str, object], result)
    document_calls = execution.get("document_tool_call_count", 0)
    if type(document_calls) is not int or document_calls < 0:
        raise HermesAdapterError("Hermes document tool count is malformed")
    if (
        result.get("completed") is not True
        or result.get("failed")
        or result.get("partial")
        or result.get("error")
        or execution.get("session_id") != session_id
        or execution.get("model") != model
        or (gateway is None and execution.get("auth_profile") != auth_profile)
        or execution.get("tool_call_count") != 1 + document_calls
        or (
            gateway is None
            and auth_profile != CONTRIBUTOR_SUBSCRIPTION
            and document_calls != 0
        )
        or execution.get("hermes_version") != HERMES_VERSION
        or not str(execution.get("python_version", "")).startswith("3.13.")
        or (gateway is not None and execution.get("python_version") != "3.13.15")
    ):
        raise HermesAdapterError("Hermes completion or provenance does not match")
    output = result.get("final_response")
    if not isinstance(output, str):
        raise HermesAdapterError("Hermes did not return forecast text")
    provenance: dict[str, object] = {
        "adapter_id": ADAPTER_ID,
        "adapter_version": ADAPTER_VERSION,
        "adapter_bundle_sha256": adapter_bundle_sha256(),
        "hermes_version": HERMES_VERSION,
        "hermes_tag": HERMES_TAG,
        "hermes_commit": HERMES_COMMIT,
        "runtime_entrypoint": "AIAgent.run_conversation",
        "python_version": execution["python_version"],
        "provider": provider,
        "requested_model": model,
        "served_model": result.get("served_model"),
        "served_model_source": "Hermes response header when available",
        "memory_session_policy": "fresh-profile-per-attempt-memory-disabled",
        "enabled_toolsets": ["legalforecast"],
        "tool_call_count": execution["tool_call_count"],
        "document_tool_call_count": document_calls,
        "task_id": request.task.task_id,
    }
    if gateway is None:
        provenance.update(
            {
                "auth_mode": SUBSCRIPTION_AUTH_MODE,
                "auth_profile": auth_profile,
                "auth_category": LOCAL_CLI_SUBSCRIPTION_CATEGORY,
                "cost_basis": SUBSCRIPTION_COST_BASIS,
                "cost_unknown_reason": SUBSCRIPTION_COST_REASON,
                "estimated_cost": None,
            }
        )
    else:
        provenance["auth_mode"] = "host-gateway"
    usage = execution.get("usage")
    if isinstance(usage, dict):
        provenance.update(cast(dict[str, object], usage))
    served_model = execution.get("served_model")
    if isinstance(served_model, str) and served_model:
        provenance["served_model"] = served_model
    try:
        return build_result(
            request,
            workspace,
            trajectory,
            raw,
            execution,
            output,
            required_units,
            session_id,
            provenance,
        )
    except ValueError as exc:
        raise HermesAdapterError("Hermes forecast evidence is invalid") from exc


@dataclass(frozen=True, slots=True)
class HermesSubscriptionAdapter:
    """Community Hermes adapter using native Codex OAuth and host-owned tools."""

    checkout: Path
    hermes_config_dir: Path
    model_key: str
    timeout_seconds: int

    @property
    def manifest(self) -> AdapterManifest:
        return AdapterManifest(
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            display_name="Pinned Hermes Agent Contributor Subscription",
            command=(
                sys.executable,
                "-m",
                "legalforecast.multiharness.hermes_agent",
                "--hermes-checkout",
                str(self.checkout),
                "--auth-profile",
                CONTRIBUTOR_SUBSCRIPTION,
                "--hermes-config-dir",
                str(self.hermes_config_dir),
            ),
        )

    def capabilities(self, workspace: Path) -> AdapterCapabilities:
        del workspace
        validate_subscription_config_dir(self.hermes_config_dir)
        return capabilities()

    def prepare(self, request: RunRequest, workspace: Path) -> AdapterPreparation:
        if (
            request.adapter != self.manifest
            or request.model_key != self.model_key
            or request.sandbox_policy.allowed_provider_env_vars
            or request.task.family != "legalforecast_mtd"
            or request.task.scoring_mode != "lfb_brier"
        ):
            raise HermesAdapterError("Hermes subscription request does not match")
        provider, separator, model = request.model_key.partition(":")
        if provider != HERMES_CODEX_PROVIDER or not separator or not model:
            raise HermesAdapterError("Hermes subscription requires openai-codex")
        validate_checkout(self.checkout)
        validate_subscription_config_dir(self.hermes_config_dir)
        return AdapterPreparation(
            self.manifest, self.capabilities(workspace), workspace
        )

    def run(self, request: RunRequest, workspace: Path) -> RunResult:
        raise HermesAdapterError("Hermes requires the host-owned live tool channel")

    def run_with_tools(
        self, request: RunRequest, workspace: Path, tool_executor: ToolExecutor
    ) -> RunResult:
        command = CommandAdapter(
            manifest=self.manifest,
            timeout_seconds=self.timeout_seconds,
        )
        return command.run_with_tools(request, workspace, tool_executor)


def build_hermes_subscription_adapter(
    *, checkout: Path, hermes_config_dir: Path, model_key: str, timeout_seconds: int
) -> HermesSubscriptionAdapter:
    """Validate native subscription inputs before constructing the live adapter."""

    provider, separator, model = model_key.partition(":")
    if provider != HERMES_CODEX_PROVIDER or not separator or not model:
        raise HermesAdapterError("Hermes subscription requires openai-codex:<model>")
    validate_checkout(checkout)
    validate_subscription_config_dir(hermes_config_dir)
    return HermesSubscriptionAdapter(
        checkout=checkout.resolve(),
        hermes_config_dir=hermes_config_dir.resolve(),
        model_key=model_key,
        timeout_seconds=timeout_seconds,
    )


def _read_record(path: Path) -> dict[str, object]:
    return read_json_object_safe(
        path,
        error_factory=HermesAdapterError,
        missing_message=lambda _: "required adapter record is missing",
        non_object_message=lambda _: "adapter record must be an object",
    )


def main(argv: list[str] | None = None) -> int:
    """Serve the public command adapter protocol; live execution requires tools."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hermes-checkout",
        type=Path,
        required=True,
        help="Clean pinned Hermes checkout with its locked .venv",
    )
    parser.add_argument(
        "--auth-profile",
        choices=(CONTRIBUTOR_SUBSCRIPTION, PUBLISHED_API_KEY),
        help="Explicit Hermes authentication route.",
    )
    parser.add_argument(
        "--hermes-config-dir",
        type=Path,
        help="Owner-private Hermes role root containing native Codex auth.json.",
    )
    phases = parser.add_subparsers(dest="phase", required=True)
    parser.add_argument("--gateway-route", type=Path, help=argparse.SUPPRESS)
    caps = phases.add_parser(
        "capabilities", help="Describe supported tasks and tool RPC"
    )
    caps.add_argument("--output", type=Path, required=True)
    for name in ("run", "run-with-tools"):
        phase = phases.add_parser(name)
        phase.add_argument("--request", type=Path, required=True)
        phase.add_argument("--workspace", type=Path, required=True)
        phase.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.gateway_route is None:
            if args.auth_profile != CONTRIBUTOR_SUBSCRIPTION:
                raise HermesAdapterError(
                    "Hermes community execution requires contributor-subscription"
                )
            if args.hermes_config_dir is None:
                raise HermesAdapterError("Hermes subscription config is required")
            validate_subscription_config_dir(args.hermes_config_dir)
        elif args.auth_profile not in {None, PUBLISHED_API_KEY}:
            raise HermesAdapterError("paid Hermes cannot use contributor auth")
        if args.phase == "capabilities":
            write_json_object_safe(args.output, capabilities().to_record())
        elif args.phase == "run":
            raise HermesAdapterError("Hermes requires the host-owned live tool channel")
        else:
            request = RunRequest.from_record(_read_record(args.request))
            result = run(
                request,
                args.workspace,
                args.hermes_checkout,
                gateway=_read_record(args.gateway_route)
                if args.gateway_route
                else None,
                auth_profile=args.auth_profile,
                hermes_config_dir=args.hermes_config_dir,
            )
            write_json_object_safe(args.output, result.to_record())
        return 0
    except (HermesAdapterError, OSError, ValueError, subprocess.SubprocessError):
        print(
            "Hermes adapter failed closed; inspect private runtime diagnostics",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

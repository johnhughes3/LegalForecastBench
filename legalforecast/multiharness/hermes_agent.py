"""Pinned Hermes community command adapter with host-owned task tools."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from legalforecast._json_io import read_json_object_safe, write_json_object_safe
from legalforecast.contracts import (
    MULTIHARNESS_SYSTEM_BUNDLE_LABEL_V1,
    RAW_BYTES_PREFIXED_SHA256_V1,
)
from legalforecast.immutable_io import ensure_private_directory
from legalforecast.multiharness.artifacts import subscription_cost_fields
from legalforecast.multiharness.auth_profiles import (
    CONTRIBUTOR_SUBSCRIPTION,
    PUBLISHED_API_KEY,
)
from legalforecast.multiharness.hermes_artifacts import build_result
from legalforecast.multiharness.hermes_auth import (
    HERMES_CODEX_PROVIDER,
    subscription_profile,
)
from legalforecast.multiharness.hermes_auth import (
    HermesAdapterError as HermesAdapterError,
)
from legalforecast.multiharness.hermes_auth import (
    validate_subscription_config_dir as validate_subscription_config_dir,
)
from legalforecast.multiharness.host_environment import (
    build_host_subprocess_environment,
)
from legalforecast.multiharness.release_harness import is_release_task
from legalforecast.multiharness.release_runtime import write_release_create_only
from legalforecast.multiharness.solver_inputs import SOLVER_INPUT_ENTRY_PATH
from legalforecast.multiharness.spec import (
    TOOL_REQUEST_SCHEMA_VERSION,
    TOOL_RESPONSE_SCHEMA_VERSION,
    AdapterCapabilities,
    RunRequest,
    RunResult,
)

ADAPTER_ID = "hermes-agent"
ADAPTER_VERSION = "1.0.0"
HERMES_TAG = "v2026.9.24"
HERMES_COMMIT = "f97608f178d1ffeca59860195ab7da295f7c8e5f"
HERMES_VERSION = "0.21.5"


def adapter_bundle_sha256() -> str:
    """Bind resume and public provenance to the bridge and its auth policy."""

    payload = b"".join(
        name.encode() + b"\0" + Path(__file__).with_name(name).read_bytes()
        for name in (
            "hermes_agent.py",
            "hermes_runtime.py",
            "hermes_artifacts.py",
            "hermes_auth.py",
            "hermes_subscription.py",
            "release_document_delivery.py",
        )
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
    version = subprocess.run(
        [str(interpreter), "--version"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=15,
    )
    if version.stdout.strip() != "Python 3.13.15":
        raise HermesAdapterError("pinned Hermes requires Python 3.13.15")
    return interpreter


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
    timeout = request.sandbox_policy.timeout_seconds
    # Leave time for the adapter to reap Hermes and remove its private
    # profile before the outer process group reaches its deadline.
    child_timeout = min(240, timeout) if gateway is not None else max(1, timeout - 10)
    require_documents = gateway is None and is_release_task(request)
    private_logs = ensure_private_directory(workspace.absolute() / "private-logs")
    attempt = Path(tempfile.mkdtemp(prefix="hermes-", dir=private_logs))
    environment = build_host_subprocess_environment(attempt)
    environment["HERMES_GUEST_ONBOARDING"] = "0"
    environment["HERMES_IGNORE_RULES"] = "1"
    environment["HERMES_SAFE_MODE"] = "1"
    profile = (
        subscription_profile(config_dir)
        if config_dir is not None
        else nullcontext(ensure_private_directory(attempt / "profile"))
    )
    with profile as hermes_home:
        environment["HERMES_HOME"] = str(hermes_home)
        # JSON is valid YAML. A fresh profile has no plugins, MCP, or saved auth.
        write_json_object_safe(
            hermes_home / "config.yaml",
            {
                "memory": {"memory_enabled": False, "user_profile_enabled": False},
                **({"agent": {"api_max_retries": 1}} if config_dir is not None else {}),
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
                "require_release_documents": require_documents,
                "run_budget_seconds": 180
                if gateway is not None
                else max(1, child_timeout - 5),
                "session_id": session_id,
                "working_directory": str(attempt),
                "solver_input_path": SOLVER_INPUT_ENTRY_PATH,
                "tool_request_schema": TOOL_REQUEST_SCHEMA_VERSION,
                "tool_response_schema": TOOL_RESPONSE_SCHEMA_VERSION,
            },
        )
        trajectory = attempt / "trajectory.json"
        # The tool handler is the sole writer on the command adapter's channel.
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
                timeout=child_timeout,
            )
            if process.returncode:
                raise HermesAdapterError("Hermes managed runtime failed")
            output_file.seek(0)
            raw = output_file.read(16_777_217)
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
        or (
            gateway is None
            and (
                execution.get("auth_profile") != auth_profile
                or execution.get("provider") != HERMES_CODEX_PROVIDER
                or execution.get("reasoning_effort") != "high"
                or (
                    require_documents
                    and (
                        execution.get("documents_delivery_complete") is not True
                        or document_calls < 2
                    )
                )
            )
        )
        or execution.get("tool_call_count") != 1 + document_calls
        or execution.get("hermes_version") != HERMES_VERSION
        or execution.get("python_version") != "3.13.15"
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
                "auth_mode": CONTRIBUTOR_SUBSCRIPTION,
                "reasoning_effort": execution["reasoning_effort"],
                **subscription_cost_fields(),
                "served_model_source": "Hermes x-litellm header only",
                "documents_delivery_complete": execution.get(
                    "documents_delivery_complete"
                ),
                "run_budget_seconds": max(1, child_timeout - 5),
            }
        )
        usage = execution.get("usage")
        if isinstance(usage, dict):
            provenance.update(cast(dict[str, object], usage))
    else:
        provenance["auth_mode"] = "host-gateway"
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

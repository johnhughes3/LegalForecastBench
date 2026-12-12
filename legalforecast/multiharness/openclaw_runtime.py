"""Invoke OpenClaw's managed embedded runner with an isolated host tool socket."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import legalforecast.multiharness.openclaw_claude as openclaw_claude
from legalforecast._json_io import write_json_object
from legalforecast.multiharness.host_environment import (
    build_host_subprocess_environment,
)
from legalforecast.multiharness.openclaw import (
    DOCUMENT_TOOL_NAME,
    OPENCLAW_COMMIT,
    OPENCLAW_VERSION,
    TOOL_NAME,
    OpenClawError,
    ToolTransport,
    normalize_result,
    unit_ids,
    validate_request,
)
from legalforecast.multiharness.openclaw_tool import (
    DocumentDelivery,
    PromptDelivery,
    bridge_documents,
    bridge_read,
)
from legalforecast.multiharness.sandbox import PROVIDER_EGRESS_HOST_ONLY
from legalforecast.multiharness.spec import RunRequest, RunResult

GATEWAY_BASE_URL = "http://lfb-model-gateway:8080"


@dataclass(frozen=True, slots=True)
class GatewayRuntimeConfig:
    """Non-provider capability and frozen model limits for the contained worker."""

    capability: str = field(repr=False)
    context_limit: int
    max_output_tokens: int
    reasoning_effort: str = "high"

    def __post_init__(self) -> None:
        if not self.capability or any(c in self.capability for c in "\r\n"):
            raise OpenClawError("gateway capability must be a nonempty header value")
        if self.context_limit <= 0 or self.max_output_tokens <= 0:
            raise OpenClawError("gateway model limits must be positive")
        if self.reasoning_effort != "high":
            raise OpenClawError("OpenClaw gateway supports only pinned high reasoning")


def runtime_root() -> Path:
    """Locate the separately installed, source-checkout community runtime."""
    return (
        Path(__file__).resolve().parents[2]
        / "examples/adapters/openclaw-pinned/node_modules/openclaw"
    )


def verify_runtime(root: Path) -> Path:
    """Check both the distribution version and its recorded upstream revision."""
    try:
        package = json.loads((root / "package.json").read_text())
        build = json.loads((root / "dist/build-info.json").read_text())
    except (OSError, ValueError):
        raise OpenClawError(
            "Pinned OpenClaw runtime is unavailable; install its locked package"
        ) from None
    if (
        package.get("version") != OPENCLAW_VERSION
        or build.get("version") != OPENCLAW_VERSION
    ):
        raise OpenClawError("OpenClaw runtime version mismatch")
    if build.get("commit") != OPENCLAW_COMMIT:
        raise OpenClawError("OpenClaw runtime commit mismatch")
    entry = root / "openclaw.mjs"
    if not entry.is_file():
        raise OpenClawError("OpenClaw runtime entrypoint unavailable")
    return entry.resolve()


def build_config(
    model: str,
    descriptor: int,
    *,
    gateway: GatewayRuntimeConfig | None = None,
    document_descriptor: int | None = None,
    subscription: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Select the built-in managed runtime and host-owned release tools."""
    provider = "openai" if gateway is None else "anthropic"
    if subscription is not None:
        if (
            gateway is not None
            or model != openclaw_claude.MODEL
            or document_descriptor is None
        ):
            raise OpenClawError(
                "OpenClaw subscription requires the pinned model and both tools"
            )
        provider = openclaw_claude.BACKEND
    elif gateway is None and document_descriptor is not None:
        raise OpenClawError("release document access requires the protected gateway")
    plugin_config: dict[str, object] = {"descriptor": descriptor}
    if document_descriptor is not None:
        plugin_config["documentDescriptor"] = document_descriptor
    allowed_tools = [TOOL_NAME]
    if document_descriptor is not None:
        allowed_tools.append(DOCUMENT_TOOL_NAME)
    config: dict[str, Any] = {
        "agents": {
            "defaults": {
                "models": {f"{provider}/{model}": {"agentRuntime": {"id": "openclaw"}}},
                "model": {"primary": f"{provider}/{model}", "fallbacks": []},
            }
        },
        "tools": {
            "profile": "minimal",
            "alsoAllow": allowed_tools,
            "deny": ["session_status", "gateway", "presence"],
            "codeMode": {"enabled": False},
            "toolSearch": False,
        },
        "plugins": {
            "allow": [provider, "lfb-container-tool"],
            "load": {"paths": [str(Path(__file__).with_name("openclaw_plugin"))]},
            "entries": {
                "lfb-container-tool": {
                    "enabled": True,
                    "config": plugin_config,
                }
            },
        },
        "env": {"shellEnv": {"enabled": False}},
    }
    if subscription is not None:
        # No OpenClaw provider plugin or credential store is needed. Only
        # the registered Claude Code backend receives a login directory.
        plugin_config["subscription"] = subscription
        config["plugins"]["allow"] = ["lfb-container-tool"]
        defaults = config["agents"]["defaults"]
        defaults["models"][f"{provider}/{model}"]["agentRuntime"]["id"] = provider
        # The CLI backend should receive no OpenClaw skill prompts or local skill paths.
        defaults.update(thinkingDefault="high", skipBootstrap=True, skills=[])
        # The global allowlist also applies to the CLI. A per-agent copy
        # would require Template consent state in every fresh profile.
        del config["tools"]["profile"]
        del config["tools"]["alsoAllow"]
        config["tools"]["allow"] = allowed_tools
    if gateway is not None:
        config["agents"]["defaults"]["thinkingDefault"] = gateway.reasoning_effort
        config["models"] = {
            "providers": {
                "anthropic": {
                    "baseUrl": GATEWAY_BASE_URL,
                    "api": "anthropic-messages",
                    "apiKey": gateway.capability,
                    "models": [
                        {
                            "id": model,
                            "name": model,
                            "input": ["text"],
                            "reasoning": True,
                            "contextWindow": gateway.context_limit,
                            "maxTokens": gateway.max_output_tokens,
                        }
                    ],
                }
            }
        }
    return config


def run_openclaw(
    request: RunRequest,
    workspace: Path,
    transport: ToolTransport,
    *,
    gateway: GatewayRuntimeConfig | None = None,
    documents_enabled: bool = False,
    claude_config_dir: Path | None = None,
) -> RunResult:
    """Run one managed OpenClaw turn; model tools never receive provider keys."""
    validate_request(request)
    subscription_auth = claude_config_dir is not None
    if subscription_auth and (
        not documents_enabled
        or gateway is not None
        or request.model_key != openclaw_claude.MODEL_KEY
        or request.sandbox_policy.allowed_provider_env_vars
    ):
        raise OpenClawError("Invalid OpenClaw subscription model, tools or credentials")
    host_api = gateway is None and not subscription_auth
    expected_grant = ("OPENAI_API_KEY",) if host_api else ()
    if request.sandbox_policy.allowed_provider_env_vars != expected_grant:
        raise OpenClawError(
            "OpenClaw provider grant must be exactly OPENAI_API_KEY"
            if gateway is None
            else "contained OpenClaw must not receive a provider credential grant"
        )
    if request.sandbox_policy.network_policy != PROVIDER_EGRESS_HOST_ONLY:
        raise OpenClawError(f"OpenClaw requires {PROVIDER_EGRESS_HOST_ONLY} policy")
    provider, separator, model = request.model_key.partition(":")
    if documents_enabled and host_api:
        raise OpenClawError("release document access requires the protected gateway")
    expected_provider = "openai" if host_api else "anthropic"
    if provider != expected_provider or not separator or not model.strip():
        raise OpenClawError(f"OpenClaw model must use {expected_provider}:<model>")
    required = unit_ids(request)
    entry = verify_runtime(runtime_root())
    node = shutil.which("node")
    if node is None:
        raise OpenClawError("OpenClaw requires Node 24.16+ or 26.1+")
    # The shared environment helper drops ambient auth, endpoint overrides,
    # NODE_OPTIONS, proxies, and home/config state before the child starts.
    private = workspace / "private-logs"
    build_host_subprocess_environment(private)
    private = private.resolve()
    # Claude Code includes its working directory in the model context. Keep
    # contributor-chosen run names out of that path, even when Git is absent.
    runtime_parent = None if subscription_auth else private
    with tempfile.TemporaryDirectory(
        prefix="openclaw-", dir=runtime_parent
    ) as temporary:
        root = Path(temporary)
        environment = build_host_subprocess_environment(root, expected_grant)
        work = root / "work"
        work.mkdir(mode=0o700)
        if subscription_auth:
            # OpenClaw prints its absolute package path in the model prompt
            # unless it finds a workspace-local documentation index first.
            docs = work / "docs"
            docs.mkdir(mode=0o700)
            (docs / "docs.json").write_text("{}", encoding="utf-8")
        state = root / "state"
        state.mkdir(mode=0o700)
        environment.update(
            {
                "OPENCLAW_HOME": str(root),
                "OPENCLAW_STATE_DIR": str(state),
                "OPENCLAW_CONFIG_PATH": str(root / "config.json"),
                "OPENCLAW_LOAD_SHELL_ENV": "0",
                "OPENCLAW_NO_RESPAWN": "1",
                "NODE_DISABLE_COMPILE_CACHE": "1",
            }
        )
        # Give the managed runtime its declared case budget, reserving five
        # seconds each for child cleanup and outer-container result collection.
        child_timeout = max(1, request.sandbox_policy.timeout_seconds - 5)
        native_timeout = max(1, request.sandbox_policy.timeout_seconds - 10)
        subscription = None
        if claude_config_dir is not None:
            command = openclaw_claude.resolve_login(
                claude_config_dir, environment.get("PATH", "/usr/bin")
            )
            subscription = {
                "command": command,
                "configDir": str(claude_config_dir),
                "model": model,
                "timeoutMs": native_timeout * 1000,
            }
        host, child = socket.socketpair()
        host.settimeout(child_timeout)
        document_host: socket.socket | None = None
        document_child: socket.socket | None = None
        if documents_enabled:
            document_host, document_child = socket.socketpair()
            document_host.settimeout(child_timeout)
        delivery = PromptDelivery()
        document_delivery = DocumentDelivery()
        failures: list[BaseException] = []
        document_failures: list[BaseException] = []
        worker = threading.Thread(
            target=bridge_read,
            args=(host, transport, request.request_id, delivery, failures),
            kwargs={"release_worker": subscription_auth},
            daemon=True,
        )
        document_worker: threading.Thread | None = None
        if document_host is not None and document_child is not None:
            document_worker = threading.Thread(
                target=bridge_documents,
                args=(
                    document_host,
                    transport,
                    request.request_id,
                    document_delivery,
                    document_failures,
                ),
                daemon=True,
            )
        try:
            config_path = root / "config.json"
            config = build_config(
                model,
                child.fileno(),
                gateway=gateway,
                subscription=subscription,
                document_descriptor=(
                    document_child.fileno() if document_child is not None else None
                ),
            )
            if subscription_auth:
                agent_dir = state / "agent"
                agent_dir.mkdir(mode=0o700)
            write_json_object(config_path, config)
            config_path.chmod(0o600)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(
                f"Read the complete solver prompt with {TOOL_NAME}, starting with "
                'page 0 and receipt "". Each result supplies next_page and a receipt: '
                "pass both back to the same tool until it confirms complete=true. "
                "Do not forecast before acknowledging the final page. "
                + (
                    f"Then use {DOCUMENT_TOOL_NAME} without a path to read the "
                    "catalog, followed by every catalogued document from offset 0 "
                    "until complete. Use only that authenticated pre-decision "
                    "record. "
                    if documents_enabled
                    else "Use only that prompt. "
                )
                + "Return only a JSON object with a nonempty "
                "case_assessment and predictions array. Each prediction has unit_id "
                "and probability_fully_dismissed between 0 and 1. Include exactly "
                "these unit IDs: " + json.dumps(required),
                encoding="utf-8",
            )
            prompt_path.chmod(0o600)
            worker.start()
            if document_worker is not None:
                document_worker.start()
            # Inherit the public CommandAdapter's containment/process group so
            # its timeout and signal cleanup also owns this runtime's descendants.
            with (
                (private / "openclaw-stdout.json").open("wb") as stdout,
                (private / "openclaw-stderr.log").open("wb") as stderr,
            ):
                os.chmod(stdout.name, 0o600)
                os.chmod(stderr.name, 0o600)
                completed = subprocess.run(
                    [
                        node,
                        str(entry.with_name("dist") / "entry.js"),
                        "lfb-subscription",
                    ]
                    if subscription_auth
                    else [
                        node,
                        str(entry),
                        "agent",
                        "exec",
                        "--config",
                        str(config_path),
                        "--message-file",
                        str(prompt_path),
                        "--cwd",
                        str(work),
                        "--model",
                        f"{provider}/{model}",
                        "--json",
                        "--timeout",
                        str(native_timeout),
                    ],
                    env=environment,
                    cwd=work,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    pass_fds=tuple(
                        fd
                        for fd in (
                            child.fileno(),
                            document_child.fileno()
                            if document_child is not None
                            else None,
                        )
                        if fd is not None
                    ),
                    timeout=child_timeout,
                    check=False,
                )
            child.close()
            worker.join(timeout=1)
            if document_child is not None:
                document_child.close()
            if document_worker is not None:
                document_worker.join(timeout=1)
            if (
                completed.returncode != 0
                or failures
                or document_failures
                or worker.is_alive()
                or (document_worker is not None and document_worker.is_alive())
            ):
                raise OpenClawError("OpenClaw managed run or host tool channel failed")
            result_path = (
                root / "subscription-result.json"
                if subscription_auth
                else private / "openclaw-stdout.json"
            )
            with result_path.open("rb") as stream:
                payload = stream.read(1_048_577)
            if len(payload) > 1_048_576:
                raise OpenClawError("OpenClaw result exceeds size limit")
            envelope: object = json.loads(payload)
            if not isinstance(envelope, Mapping):
                raise OpenClawError("OpenClaw result must be an object")
            return normalize_result(
                request,
                workspace,
                cast(Mapping[str, Any], envelope),
                tool_reads=delivery.tool_calls,
                prompt_complete=delivery.complete,
                document_reads=document_delivery.tool_calls,
                documents_complete=document_delivery.complete,
                gateway_auth=gateway is not None,
                subscription_auth=subscription_auth,
            )
        except subprocess.TimeoutExpired:
            raise OpenClawError("OpenClaw managed run timed out") from None
        finally:
            child.close()
            # makefile() keeps an io-ref after socket.close(). Wake its reader
            # and allow it to release that ref even on subprocess exceptions.
            try:
                host.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # The reader may already have closed its socket.
            host.close()
            if worker.ident is not None:
                worker.join(timeout=1)
            if document_host is not None:
                try:
                    document_host.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                document_host.close()
            if document_child is not None:
                document_child.close()
            if document_worker is not None and document_worker.ident is not None:
                document_worker.join(timeout=1)

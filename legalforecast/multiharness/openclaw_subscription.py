"""Run the pinned OpenClaw CLI backend with host-owned release tools."""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from pathlib import Path

from legalforecast.multiharness.adapters import AdapterPreparation, ToolExecutor
from legalforecast.multiharness.auth_profiles import CONTRIBUTOR_SUBSCRIPTION
from legalforecast.multiharness.command_adapter import CommandAdapter
from legalforecast.multiharness.native_cli_subscription import (
    validate_auth_only_config_root,
)
from legalforecast.multiharness.openclaw import (
    ADAPTER_ID,
    ADAPTER_VERSION,
    OpenClawError,
    capabilities,
    validate_request,
)
from legalforecast.multiharness.openclaw_claude import MODEL_KEY
from legalforecast.multiharness.openclaw_runtime import runtime_root, verify_runtime
from legalforecast.multiharness.spec import (
    AdapterCapabilities,
    AdapterManifest,
    RunRequest,
    RunResult,
)


@dataclass(frozen=True, slots=True)
class OpenClawSubscriptionAdapter:
    """Expose only the path-free invocation in the release manifest."""

    config_dir: Path
    timeout_seconds: int

    @property
    def manifest(self) -> AdapterManifest:
        return AdapterManifest(
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            display_name="Pinned OpenClaw with Claude Code subscription",
            command=(
                "legalforecast",
                "multiharness",
                "release-execute",
                "--harness",
                "openclaw",
                "--auth-profile",
                CONTRIBUTOR_SUBSCRIPTION,
            ),
        )

    def capabilities(self, workspace: Path) -> AdapterCapabilities:
        del workspace
        verify_runtime(runtime_root())
        validate_auth_only_config_root("claude", self.config_dir, role="solver")
        return capabilities()

    def prepare(self, request: RunRequest, workspace: Path) -> AdapterPreparation:
        validate_request(request)
        if (
            request.adapter != self.manifest
            or request.model_key != MODEL_KEY
            or request.sandbox_policy.allowed_provider_env_vars
        ):
            raise OpenClawError("OpenClaw subscription request does not match")
        return AdapterPreparation(
            self.manifest, self.capabilities(workspace), workspace
        )

    def run(self, request: RunRequest, workspace: Path) -> RunResult:
        raise OpenClawError("OpenClaw subscription requires host release tools")

    def run_with_tools(
        self, request: RunRequest, workspace: Path, tool_executor: ToolExecutor
    ) -> RunResult:
        command = CommandAdapter(
            manifest=replace(
                self.manifest,
                command=(
                    sys.executable,
                    "-m",
                    "legalforecast.multiharness.openclaw_cli",
                    "--claude-config-dir",
                    str(self.config_dir),
                ),
            ),
            timeout_seconds=self.timeout_seconds,
        )
        return command.run_with_tools(request, workspace, tool_executor)


def build_openclaw_subscription_adapter(
    *, config_dir: Path, model_key: str, timeout_seconds: int
) -> OpenClawSubscriptionAdapter:
    """Reject an incorrect model, role or package before staging a release."""
    if model_key != MODEL_KEY:
        raise ValueError(f"OpenClaw subscription requires {MODEL_KEY}")
    root = validate_auth_only_config_root("claude", config_dir, role="solver")
    try:
        verify_runtime(runtime_root())
    except OpenClawError as exc:
        raise ValueError(str(exc)) from exc
    return OpenClawSubscriptionAdapter(config_dir=root, timeout_seconds=timeout_seconds)

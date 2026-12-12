"""Host-owned tool channel for one subscription-backed Hermes forecast."""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from pathlib import Path

from legalforecast.multiharness.adapters import AdapterPreparation, ToolExecutor
from legalforecast.multiharness.auth_profiles import CONTRIBUTOR_SUBSCRIPTION
from legalforecast.multiharness.command_adapter import CommandAdapter
from legalforecast.multiharness.hermes_agent import (
    ADAPTER_ID,
    ADAPTER_VERSION,
    capabilities,
    validate_checkout,
)
from legalforecast.multiharness.hermes_auth import (
    HERMES_CODEX_PROVIDER,
    HermesAdapterError,
    validate_subscription_config_dir,
)
from legalforecast.multiharness.spec import (
    AdapterCapabilities,
    AdapterManifest,
    RunRequest,
    RunResult,
)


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
                "legalforecast",
                "multiharness",
                "release-execute",
                "--harness",
                ADAPTER_ID,
                "--auth-profile",
                CONTRIBUTOR_SUBSCRIPTION,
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
        return AdapterPreparation(
            self.manifest, self.capabilities(workspace), workspace
        )

    def run(self, request: RunRequest, workspace: Path) -> RunResult:
        raise HermesAdapterError("Hermes requires the host-owned live tool channel")

    def run_with_tools(
        self, request: RunRequest, workspace: Path, tool_executor: ToolExecutor
    ) -> RunResult:
        command = CommandAdapter(
            manifest=replace(
                self.manifest,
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
            ),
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

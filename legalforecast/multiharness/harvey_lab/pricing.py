"""Price the pinned native LAB pair under one protected spend ceiling."""

from __future__ import annotations

import secrets
from typing import Final

from legalforecast.multiharness.container_harness.model_gateway_plan import (
    MODEL_GATEWAY_PROTECTED_UPSTREAM_BASE_URL,
)
from legalforecast.multiharness.container_harness.model_gateway_protocol import (
    ModelGatewayPolicy,
)
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError
from legalforecast.multiharness.harvey_lab.gateway import LabCoreGateway
from legalforecast.multiharness.protected_terminal_paid import (
    UPSTREAM_API_KEY_ENV,
    GitHubEnvironmentGatewayCredentialSource,
    ProtectedTerminalPaidError,
    ProtectedTerminalSpendConfig,
    anthropic_registry_charge_extractor,
    build_protected_gateway_spend_controller,
)
from legalforecast.multiharness.token_pricing import TokenRates, registry_cost_microusd

# The gateway preserves workspace routing and admits only five-minute cache writes.
# LAB 1.1.0 requests at most 64k output, even on models that support more.
_SONNET: Final = TokenRates(
    provider="anthropic",
    model_id="claude-sonnet-4-6",
    context_limit=1_000_000,
    max_output_tokens=64_000,
    pricing_source="https://platform.claude.com/docs/en/about-claude/pricing",
    pricing_as_of="2026-12-12",
    us_inference_multiplier=1.1,
    input_token_price=3.0,
    output_token_price=15.0,
    cache_read_token_price=0.30,
    cache_write_token_price=3.75,
)


def build_protected_lab_gateway(
    config: ProtectedTerminalSpendConfig, *, max_requests: int
) -> LabCoreGateway:
    """Construct the host gateway without launching either phase or granting spend."""
    if config.model_key != f"{_SONNET.provider}:{_SONNET.model_id}":
        raise LabCoreError("native LAB requires an Anthropic Sonnet 4.6 spend account")
    if type(max_requests) is not int or max_requests < 1:
        raise LabCoreError("max_requests must be a positive integer")
    # Even a request without inference_geo can be routed US-only by the
    # workspace. Five-minute cache writes are the most expensive input here.
    hold = registry_cost_microusd(
        _SONNET,
        input_tokens=_SONNET.context_limit,
        cache_write_tokens=_SONNET.context_limit,
        output_tokens=_SONNET.max_output_tokens,
        inference_geo="us",
    )
    if hold > config.ceiling_microusd:
        raise ProtectedTerminalPaidError("the LAB ceiling cannot fit a single request")
    upstream = GitHubEnvironmentGatewayCredentialSource().upstream_environment()
    controller = build_protected_gateway_spend_controller(
        config,
        reservation_microusd=hold,
        charge_extractor=anthropic_registry_charge_extractor(_SONNET),
        max_billable_attempts=1,
    )
    policy = ModelGatewayPolicy(
        upstream_base_url=MODEL_GATEWAY_PROTECTED_UPSTREAM_BASE_URL,
        upstream_api_key=upstream[UPSTREAM_API_KEY_ENV],
        capability_token=secrets.token_urlsafe(32),
        allowed_models=frozenset({_SONNET.model_id}),
        allowed_ingress_hosts=frozenset({"127.0.0.1"}),
        max_requests=max_requests,
        max_input_tokens=_SONNET.context_limit,
        max_output_tokens=_SONNET.max_output_tokens,
        max_total_input_tokens=_SONNET.context_limit * max_requests,
        max_total_output_tokens=_SONNET.max_output_tokens * max_requests,
        # Allow a nonstreaming judgment to finish before the SDK retries at 600s.
        upstream_timeout_seconds=540,
    )
    return LabCoreGateway(policy, controller, pricing=_SONNET)

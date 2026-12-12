"""Meter both native LAB processes with one host-owned gateway and journal."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from socket import socket
from threading import Thread
from typing import TYPE_CHECKING, Protocol

from legalforecast.multiharness.container_harness.model_gateway_protocol import (
    AnthropicModelGateway,
    GatewaySpendController,
    ModelGatewayPolicy,
)
from legalforecast.multiharness.container_harness.model_gateway_server import (
    ModelGatewayHTTPServer,
)
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError, LabRoute

if TYPE_CHECKING:
    from legalforecast.multiharness.harvey_lab.core_request import LabCoreRequest
    from legalforecast.multiharness.token_pricing import TokenRates


class LabJournal(GatewaySpendController, Protocol):
    """One reservation authority for all solver and evaluator requests."""

    def claim_fresh_journal(self) -> bool:
        """Claim this instance once. The spend authority limits run attempts."""
        raise NotImplementedError

    # Number of settled requests and their total in microdollars.
    def settlement_totals(self) -> tuple[int, int]: ...


@dataclass(frozen=True, slots=True)
class LabCoreGateway:
    """A private policy and fresh journal supplied by the execution host."""

    policy: ModelGatewayPolicy = field(repr=False)
    journal: LabJournal = field(repr=False)
    pricing: TokenRates | None = None

    def check_capacity(self, criteria: int) -> None:
        """Refuse limits that cannot fit even a single-turn LAB 1.1.0 solve."""
        # Its Sonnet 4.6 adapter asks for 64k per solver request. The journal
        # replaces that reservation with actual usage after each response.
        if (
            self.policy.max_requests < 1 + criteria
            or self.policy.max_output_tokens < 64_000
            or self.policy.max_total_output_tokens < 64_000
        ):
            raise LabCoreError("LAB budget cannot fit the solver and all criteria")

    def start(self, request: LabCoreRequest, private: Path) -> LabGatewayRun:
        if request.reasoning_effort is not None:
            raise LabCoreError("metered LAB does not support adaptive reasoning")
        if request.provider_env:
            raise LabCoreError("metered LAB cannot pass direct provider credentials")
        if (
            request.model != "claude-sonnet-4-6"
            or request.judge_model != request.model
            or self.policy.allowed_models != frozenset({request.model})
            or self.policy.allowed_ingress_hosts != frozenset({"127.0.0.1"})
            or self.policy.capability_token == self.policy.upstream_api_key
        ):
            raise LabCoreError("LAB requires a dedicated Sonnet 4.6 loopback route")
        if (
            self.journal.settlement_totals() != (0, 0)
            or not self.journal.claim_fresh_journal()
        ):
            raise LabCoreError("LAB requires a fresh settlement journal")
        gateway = AnthropicModelGateway(
            self.policy,
            native_lab=True,
            usage_evidence_path=private / "gateway-usage.json",
            spend_controller=self.journal,
            request_id=request.upstream_run_id,
        )
        return LabGatewayRun(gateway, self.journal)


class _PhaseServer(ModelGatewayHTTPServer):
    # Leave the phase only after all accepted requests finish accounting.
    daemon_threads = False

    def get_request(self) -> tuple[socket, tuple[str, int]]:
        client, address = super().get_request()
        client.settimeout(30)
        return client, address


@dataclass(slots=True)
class LabGatewayRun:
    """Close each ingress before measuring it. The budgets span both phases."""

    gateway: AnthropicModelGateway = field(repr=False)
    journal: LabJournal = field(repr=False)
    evidence: dict[str, dict[str, int]] = field(
        default_factory=dict[str, dict[str, int]], init=False
    )

    @contextmanager
    def _serve(self, listener: socket) -> Generator[None]:
        with _PhaseServer(
            listener.getsockname(), self.gateway, listener=listener
        ) as server:
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()

    @contextmanager
    def phase(self, name: str) -> Generator[LabRoute]:
        yield LabRoute(self.gateway.policy.capability_token, self._serve)
        usage = self.gateway.usage.snapshot()
        count, cost = self.journal.settlement_totals()
        prior = self.evidence.get("total", {})
        if usage.request_count <= prior.get("requests", 0):
            raise LabCoreError(f"LAB {name} made no settled request")
        if (
            self.gateway.lab_stopped
            or usage.rejected_count
            or usage.reserved_input_tokens
            or usage.reserved_output_tokens
            or usage.observed_input_tokens is None
            or usage.observed_output_tokens is None
            or usage.observed_cache_read_tokens is None
            or usage.observed_cache_write_tokens is None
            or type(count) is not int
            or count != usage.request_count
            or type(cost) is not int
            or cost < prior.get("settled_microusd", 0)
        ):
            raise LabCoreError(f"LAB {name} has unsettled gateway usage or charges")
        total = {
            "requests": count,
            "input_tokens": usage.observed_input_tokens,
            "output_tokens": usage.observed_output_tokens,
            "cache_read_tokens": usage.observed_cache_read_tokens,
            "cache_write_tokens": usage.observed_cache_write_tokens,
            "settled_microusd": cost,
        }
        if usage.observed_us_inference_requests is not None:
            total["us_inference_requests"] = usage.observed_us_inference_requests
        self.evidence[name] = {k: v - prior.get(k, 0) for k, v in total.items()}
        self.evidence["total"] = total

"""LAB request accounting through the production controller and DynamoDB authority."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from legalforecast.multiharness import protected_terminal_paid as paid
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError
from legalforecast.multiharness.harvey_lab.gateway import LabCoreGateway
from legalforecast.multiharness.harvey_lab.pricing import build_protected_lab_gateway

from test_container_model_gateway_spend import _FakeUpstream
from test_harvey_lab_gateway import MODEL, REQUEST, USAGE, _message
from test_protected_terminal_paid import _config
from test_provider_spend_dynamodb import InMemoryDynamoRunner


def offline_spend(
    monkeypatch: pytest.MonkeyPatch,
    database: InMemoryDynamoRunner,
    *,
    ceiling: int = 10_000_000,
) -> paid.ProtectedTerminalSpendConfig:
    # Exercise the real environment and ledger checks with local DynamoDB commands.
    config = replace(
        _config(),
        model_key=f"anthropic:{MODEL}",
        ceiling_microusd=ceiling,
        provider_authority_table="authority-table",
        provider_authority_resource_identity_sha256=hashlib.sha256(
            database.table_arn.encode()
        ).hexdigest(),
    )
    monkeypatch.setattr(
        paid,
        "DynamoDbProviderSpendAuthority",
        partial(paid.DynamoDbProviderSpendAuthority, runner=database),
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(
        paid.PROTECTED_WORKFLOW_MARKER, paid.PROTECTED_WORKFLOW_MARKER_VALUE
    )
    monkeypatch.setenv(
        paid.PROTECTED_AUTHORITY_TABLE_ENV, config.provider_authority_table
    )
    monkeypatch.setenv(
        paid.PROTECTED_AUTHORITY_REGION_ENV, config.provider_authority_region
    )
    monkeypatch.setenv(
        paid.PROTECTED_AUTHORITY_RESOURCE_ENV,
        config.provider_authority_resource_identity_sha256,
    )
    monkeypatch.setenv(
        paid.PROTECTED_ANTHROPIC_ENV, "provider-sentinel-never-in-harness"
    )
    return config


def fixture_gateway(
    config: paid.ProtectedTerminalSpendConfig,
    server: _FakeUpstream,
) -> LabCoreGateway:
    gateway = build_protected_lab_gateway(config, max_requests=32)
    assert gateway.policy.upstream_base_url == "https://api.anthropic.com:443"
    assert gateway.policy.upstream_api_key == "provider-sentinel-never-in-harness"
    assert gateway.policy.upstream_api_key not in repr(gateway.policy)
    assert gateway.policy.capability_token not in repr(gateway.policy)
    assert gateway.policy.max_output_tokens == 64_000
    assert gateway.policy.max_input_tokens == 1_000_000
    assert gateway.policy.max_total_output_tokens == 32 * 64_000
    assert gateway.policy.max_total_input_tokens == 32 * 1_000_000
    assert gateway.policy.max_requests == 32
    assert 120 < gateway.policy.upstream_timeout_seconds < 600
    return replace(
        gateway, policy=replace(gateway.policy, upstream_base_url=server.base_url)
    )


def test_protected_lab_gateway_checks_before_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = offline_spend(monkeypatch, InMemoryDynamoRunner())
    for wrong in ("anthropic:claude-sonnet-4-5", "openai:claude-sonnet-4-6"):
        with pytest.raises(LabCoreError, match=r"Sonnet 4\.6"):
            build_protected_lab_gateway(
                replace(config, model_key=wrong), max_requests=32
            )
    for invalid in (True, 0, -1):
        with pytest.raises(LabCoreError, match="requests"):
            build_protected_lab_gateway(config, max_requests=invalid)
    with pytest.raises(paid.ProtectedTerminalPaidError, match="ceiling"):
        build_protected_lab_gateway(
            replace(config, ceiling_microusd=5_180_999), max_requests=32
        )
    monkeypatch.delenv(paid.PROTECTED_ANTHROPIC_ENV)
    with pytest.raises(paid.ProtectedTerminalPaidError, match="credentials"):
        build_protected_lab_gateway(config, max_requests=32)
    monkeypatch.delenv(paid.PROTECTED_WORKFLOW_MARKER)
    with pytest.raises(paid.ProtectedTerminalPaidError, match="workflow marker"):
        build_protected_lab_gateway(config, max_requests=32)


@pytest.mark.parametrize("incomplete", [True, False])
def test_existing_attempt_blocks_a_fresh_controller(
    tmp_path: Path, incomplete: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = InMemoryDynamoRunner()
    config = offline_spend(monkeypatch, database)
    usage = {**USAGE, "inference_geo": "global"}
    if incomplete:
        del usage["cache_creation_input_tokens"]
    server = _FakeUpstream(json.dumps({"usage": usage}).encode())
    try:
        gateway = fixture_gateway(config, server)
        journal = gateway.journal
        assert isinstance(journal, paid.ProviderGatewaySpendController)
        run = gateway.start(REQUEST, tmp_path)
        if incomplete:
            with (
                pytest.raises(LabCoreError, match="unsettled"),
                run.phase("solve") as route,
            ):
                assert _message(route) == 502
        else:
            with run.phase("solve") as route:
                assert _message(route) == 200
            assert run.evidence["solve"]["settled_microusd"] == 138
        snapshot = journal.authority.snapshot()
        assert snapshot.attempt_count == 1
        assert snapshot.reserved_attempt_count == 0
        assert snapshot.ambiguous_attempt_count == int(incomplete)
        assert snapshot.settled_attempt_count == int(not incomplete)
        assert snapshot.committed_microusd == (
            journal.reservation_microusd if incomplete else 138
        )

        second = fixture_gateway(config, server)
        new = second.journal
        assert isinstance(new, paid.ProviderGatewaySpendController)
        other = tmp_path / "restarted"
        other.mkdir()
        repeat = second.start(REQUEST, other)
        with (
            pytest.raises(LabCoreError, match="unsettled"),
            repeat.phase("solve") as route,
        ):
            assert _message(route) == 503
            assert _message(route) == 400
        assert len(server.requests) == 1
        assert new.authority.snapshot() == snapshot
    finally:
        server.close()


def test_judge_cannot_spend_past_the_shared_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = offline_spend(monkeypatch, InMemoryDynamoRunner(), ceiling=5_181_000)
    server = _FakeUpstream(
        json.dumps({"usage": {**USAGE, "inference_geo": "us"}}).encode()
    )
    try:
        gateway = fixture_gateway(config, server)
        journal = gateway.journal
        assert isinstance(journal, paid.ProviderGatewaySpendController)
        assert journal.reservation_microusd == journal.config.ceiling_microusd
        run = gateway.start(REQUEST, tmp_path)
        with run.phase("solve") as route:
            assert _message(route) == 200
        with (
            pytest.raises(LabCoreError, match="unsettled"),
            run.phase("evaluate") as route,
        ):
            assert _message(route) == 503
        assert len(server.requests) == 1
        # (8 * 3 + 3 * 0.30 + 2 * 3.75 + 7 * 15) * 1.1 = 151.14
        assert journal.authority.snapshot().committed_microusd == 152
        assert run.evidence["solve"]["us_inference_requests"] == 1
        assert "inference_geo" not in json.loads(server.requests[0])
        assert "evaluate" not in run.evidence
    finally:
        server.close()


def test_whole_microdollars_round_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    config = offline_spend(monkeypatch, InMemoryDynamoRunner())
    controller = build_protected_lab_gateway(config, max_requests=32).journal
    assert isinstance(controller, paid.ProviderGatewaySpendController)
    for inputs, outputs, reads, writes, geo, price in (
        (36, 1, 0, 0, "global", 123),
        (0, 0, 1, 0, "global", 1),
        (0, 0, 0, 1, "global", 4),
        (0, 0, 5, 2, "global", 9),
        (0, 64_000, 0, 1_000_000, "global", 4_710_000),
        (0, 64_000, 0, 1_000_000, "us", 5_181_000),
        (0, 0, 3, 0, "us", 1),  # 0.90 * 1.1, with no intermediate ceiling
        (0, 0, 0, 1, "us", 5),
    ):
        body = json.dumps(
            {
                "usage": {
                    "input_tokens": inputs,
                    "output_tokens": outputs,
                    "cache_read_input_tokens": reads,
                    "cache_creation_input_tokens": writes,
                    "inference_geo": geo,
                }
            }
        ).encode()
        assert controller.charge_extractor(body, 200, "application/json") == price


@pytest.mark.parametrize(
    "geo", [{}, {"inference_geo": None}, {"inference_geo": "unknown"}]
)
def test_missing_or_unpriced_geography_retains_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, geo: dict[str, str | None]
) -> None:
    config = offline_spend(monkeypatch, InMemoryDynamoRunner())
    server = _FakeUpstream(json.dumps({"usage": {**USAGE, **geo}}).encode())
    try:
        gateway = fixture_gateway(config, server)
        journal = gateway.journal
        assert isinstance(journal, paid.ProviderGatewaySpendController)
        run = gateway.start(REQUEST, tmp_path)
        with (
            pytest.raises(LabCoreError, match="unsettled"),
            run.phase("solve") as route,
        ):
            assert _message(route) == 502
            assert _message(route) == 400
        assert len(server.requests) == 1
        snapshot = journal.authority.snapshot()
        assert snapshot.ambiguous_attempt_count == 1
        assert snapshot.committed_microusd == 5_181_000
        assert run.evidence == {}
    finally:
        server.close()


def test_lab_prices_stream_by_reported_geography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = offline_spend(monkeypatch, InMemoryDynamoRunner())
    controller = build_protected_lab_gateway(config, max_requests=32).journal
    assert isinstance(controller, paid.ProviderGatewaySpendController)
    for last, price in (
        ({}, 152),
        ({"inference_geo": "us"}, 152),
        ({"inference_geo": "global"}, None),
    ):
        start = {
            "type": "message_start",
            "message": {"usage": {**USAGE, "inference_geo": "us", "output_tokens": 0}},
        }
        delta = {"type": "message_delta", "usage": {"output_tokens": 7, **last}}
        events = [start, delta, {"type": "message_stop"}]
        body = b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)
        assert controller.charge_extractor(body, 200, "text/event-stream") == price

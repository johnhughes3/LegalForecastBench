"""LAB request accounting through the production controller and DynamoDB authority."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from legalforecast.multiharness.container_harness.model_gateway_paid import (
    worst_case_request_microusd,
)
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError
from legalforecast.multiharness.protected_terminal_paid import (
    ProviderGatewaySpendController,
    anthropic_registry_charge_extractor,
)

from test_container_model_gateway_spend import _FakeUpstream
from test_harvey_lab_gateway import MODEL, REQUEST, USAGE, _gateway, _message
from test_protected_terminal_paid import _config, _registry_entry
from test_provider_spend_dynamodb import InMemoryDynamoRunner, _authority


def lab_controller(
    database: InMemoryDynamoRunner, *, ceiling: int = 10_000_000
) -> ProviderGatewaySpendController:
    # Only the DynamoDB command transport is a double. Use the host's normal
    # single-attempt policy, hold, cache-aware pricing and transport fence.
    entry = _registry_entry(MODEL)
    authority = _authority(
        database, provider="anthropic", max_billable_attempts=1, cap_microusd=ceiling
    )
    config = replace(
        _config(),
        account=authority.account,
        model_key=entry.registry_key,
        ceiling_microusd=ceiling,
        authority_identity_sha256=authority.authority_identity_sha256,
        reservation_ledger_sha256=authority.policy.reservation_ledger_sha256,
        provider_authority_table=authority.table_name,
        provider_authority_resource_identity_sha256=authority.resource_identity_sha256,
    )
    return ProviderGatewaySpendController(
        authority=authority,
        config=config,
        reservation_microusd=worst_case_request_microusd(entry),
        charge_extractor=anthropic_registry_charge_extractor(entry),
    )


@pytest.mark.parametrize("incomplete", [True, False])
def test_existing_attempt_blocks_a_fresh_controller(
    tmp_path: Path, incomplete: bool
) -> None:
    database = InMemoryDynamoRunner()
    journal = lab_controller(database)
    usage = dict(USAGE)
    if incomplete:
        del usage["cache_creation_input_tokens"]
    server = _FakeUpstream(json.dumps({"usage": usage}).encode())
    try:
        run = _gateway(server, journal).start(REQUEST, tmp_path)
        if incomplete:
            with (
                pytest.raises(LabCoreError, match="unsettled"),
                run.phase("solve") as route,
            ):
                assert _message(route) == 502
        else:
            with run.phase("solve") as route:
                assert _message(route) == 200
            assert run.evidence["solve"]["settled_microusd"] == 229
        snapshot = journal.authority.snapshot()
        assert snapshot.attempt_count == 1
        assert snapshot.reserved_attempt_count == 0
        assert snapshot.ambiguous_attempt_count == int(incomplete)
        assert snapshot.settled_attempt_count == int(not incomplete)
        assert snapshot.committed_microusd == (
            journal.reservation_microusd if incomplete else 229
        )

        new = lab_controller(database)
        other = tmp_path / "restarted"
        other.mkdir()
        repeat = _gateway(server, new).start(REQUEST, other)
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


def test_judge_cannot_spend_past_the_shared_ceiling(tmp_path: Path) -> None:
    journal = lab_controller(InMemoryDynamoRunner(), ceiling=9_450_000)
    assert journal.reservation_microusd == journal.config.ceiling_microusd
    server = _FakeUpstream(json.dumps({"usage": USAGE}).encode())
    try:
        run = _gateway(server, journal).start(REQUEST, tmp_path)
        with run.phase("solve") as route:
            assert _message(route) == 200
        with (
            pytest.raises(LabCoreError, match="unsettled"),
            run.phase("evaluate") as route,
        ):
            assert _message(route) == 503
        assert len(server.requests) == 1
        assert journal.authority.snapshot().committed_microusd == 229
        assert "evaluate" not in run.evidence
    finally:
        server.close()

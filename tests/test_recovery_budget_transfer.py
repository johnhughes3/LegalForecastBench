"""Exercise two distinct authority partitions using the transactional DynamoDB fake."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from legalforecast.evals.provider_spend_control import AuthorityIdentityMismatchError
from legalforecast.runner.protected_recovery import (
    BudgetTransfer,
    ProtectedRecoveryError,
    apply_protected_recovery,
    build_protected_recovery_plan,
)
from legalforecast.runner.recovery import GhRecoveryClient, RecoveryPlan
from tests.test_provider_spend_dynamodb import (
    AttributeMap,
    InMemoryDynamoRunner,
    _n,
    _recovery_authority,
    _recovery_cell,
    _recovery_run,
    _s,
)

TARGET = _recovery_run(cap_microusd=100)
DONOR = replace(
    TARGET,
    provider="other",
    model_key="other:model",
    source_run_id=321,
    ceiling_microusd=200,
)
TRANSFER = BudgetTransfer(DONOR, 35)


class TwoLedgers(InMemoryDynamoRunner):
    """Keep the shared fake's single-partition helpers for the recovery target."""

    race = False

    def _call_locked(
        self, operation: str, payload: Mapping[str, object]
    ) -> Mapping[str, object]:
        if operation == "transact-write-items" and self.race:
            self.items["DONOR"]["reserved_attempt_count"] = _n(1)
        if operation == "get-item" and cast(AttributeMap, payload["Key"])[
            "authority_key"
        ] == _s(DONOR.authority_key):
            return {"Item": self.items["DONOR"]}
        return super()._call_locked(operation, payload)

    def _apply_update(
        self, items: dict[str, AttributeMap], update: Mapping[str, object]
    ) -> None:
        key = cast(AttributeMap, update["Key"])
        if key["authority_key"] == _s(DONOR.authority_key):
            update = {**update, "Key": {**key, "record_key": _s("DONOR")}}
        super()._apply_update(items, update)


def _ledgers() -> TwoLedgers:
    runner = TwoLedgers()
    prior = InMemoryDynamoRunner()
    donor = _recovery_authority(prior, DONOR)
    lease = donor.authorize_attempt(
        DONOR.spend_key(_recovery_cell("paid")), reservation_microusd=80
    )
    donor.record_response(
        lease,
        input_tokens=1,
        output_tokens=1,
        actual_microusd=54,
        response_sha256="a" * 64,
    )
    runner.items = {"DONOR": prior.items["LEDGER"]}
    _recovery_authority(runner, TARGET)
    return runner


def test_transfer_keeps_holds_and_saves_both_caps_once() -> None:
    runner = _ledgers()
    authority = _recovery_authority(runner, TARGET)
    lease = authority.authorize_attempt(
        TARGET.spend_key(_recovery_cell("failed")), reservation_microusd=60
    )
    authority.record_failure(lease, failure_type="TimeoutError", ambiguous=True)
    cells = (
        _recovery_cell("failed", attempt_id=lease.attempt_id),
        _recovery_cell("new"),
        _recovery_cell("done", completed=True),
    )
    before = deepcopy(runner.items)
    assert not build_protected_recovery_plan(
        TARGET, cells, reservation_microusd=35, runner=runner
    ).dispatch_safe
    plan = build_protected_recovery_plan(
        TARGET, cells, reservation_microusd=35, runner=runner, transfer=TRANSFER
    )
    assert plan.dispatch_safe and plan.cap_microusd == 100
    assert runner.items == before
    result = apply_protected_recovery(
        TARGET, cells, reservation_microusd=35, runner=runner, transfer=TRANSFER
    )
    assert result.dispatch_safe
    assert result.cap_microusd == 135
    assert result.committed_microusd == 95
    assert [op.disposition for op in result.operations] == [
        "completed",
        "adopt_pretransport",
        "authorize_on_dispatch",
    ]
    assert runner.items["LEDGER"]["ambiguous_attempt_count"] == _n(1)
    assert runner.items["DONOR"]["committed_microusd"] == _n(54)
    assert runner.items["DONOR"]["cap_microusd"] == _n(165)
    assert (
        runner.items["DONOR"]["cap_amendment_reference"]
        == runner.items["LEDGER"]["cap_amendment_reference"]
    )
    assert _recovery_authority(runner, DONOR).snapshot().cap_microusd == 165
    after = deepcopy(runner.items)
    with pytest.raises(ProtectedRecoveryError):
        apply_protected_recovery(
            TARGET, cells, reservation_microusd=35, runner=runner, transfer=TRANSFER
        )
    assert (
        apply_protected_recovery(TARGET, cells, reservation_microusd=35, runner=runner)
        == result
    )
    assert runner.items == after


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reserved_attempt_count", 1),
        ("ambiguous_attempt_count", 1),
        ("committed_microusd", 166),
        ("authority_poisoned", 1),
    ],
)
def test_unavailable_funds_do_not_change_either_ledger(field: str, value: int) -> None:
    runner = _ledgers()
    runner.items["DONOR"][field] = _n(value)
    before = deepcopy(runner.items)
    with pytest.raises(ProtectedRecoveryError):
        apply_protected_recovery(
            TARGET,
            (_recovery_cell("new"),),
            reservation_microusd=110,
            runner=runner,
            transfer=TRANSFER,
        )
    assert runner.items == before


def test_concurrent_reservation_aborts_both_cap_updates() -> None:
    runner = _ledgers()
    runner.race = True
    with pytest.raises(AuthorityIdentityMismatchError):
        apply_protected_recovery(
            TARGET,
            (_recovery_cell("new"),),
            reservation_microusd=110,
            runner=runner,
            transfer=TRANSFER,
        )
    assert runner.items["DONOR"]["cap_microusd"] == _n(200)
    assert runner.items["LEDGER"]["cap_microusd"] == _n(100)


def test_smaller_transfer_still_blocked_before_either_cap_changes() -> None:
    runner = _ledgers()
    before = deepcopy(runner.items)
    with pytest.raises(ProtectedRecoveryError, match="no room"):
        apply_protected_recovery(
            TARGET,
            (_recovery_cell("new"),),
            reservation_microusd=140,
            runner=runner,
            transfer=TRANSFER,
        )
    assert runner.items == before


def test_donor_must_match_protected_plan_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_native_completion import plan
    from tests.test_recovery_artifact_loader import _recovery

    original = plan(TARGET.source_run_id, 1).to_record()
    donor = plan(DONOR.source_run_id)
    donor = replace(
        donor,
        frozen_identity=replace(
            donor.frozen_identity,
            account=TARGET.account,
            model_key=DONOR.model_key,
            ceiling_microusd=200,
        ),
    )

    def load(
        client: GhRecoveryClient, *, run_id: int, **kwargs: object
    ) -> RecoveryPlan:
        assert client.archive_dir is None
        assert run_id == DONOR.source_run_id
        return donor

    monkeypatch.setattr(_recovery, "build_recovery_plan", load)

    def transfer(amount: str = "35", *, execute: bool = False) -> BudgetTransfer:
        result = _recovery._budget_transfer(
            original,
            TARGET,
            str(DONOR.source_run_id),
            amount,
            tmp_path,
            execute=execute,
        )
        assert isinstance(result, BudgetTransfer)
        return result

    assert transfer() == transfer(execute=True)
    assert (
        transfer().donor.run_identity_sha256
        == donor.frozen_identity.run_identity_sha256
    )
    with pytest.raises(SystemExit, match="differs"):
        transfer("36", execute=True)
    donor = replace(donor, incomplete_cells=1)
    with pytest.raises(SystemExit, match="complete benchmark"):
        transfer()
    donor = replace(
        donor,
        incomplete_cells=0,
        frozen_identity=replace(
            donor.frozen_identity, manifest_uri="s3://other/manifest"
        ),
    )
    with pytest.raises(SystemExit, match="same release"):
        transfer()
    with pytest.raises(SystemExit, match="positive"):
        transfer("")

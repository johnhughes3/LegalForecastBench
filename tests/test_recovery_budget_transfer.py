# pyright: reportPrivateUsage=false
"""Exercise two distinct authority partitions using the transactional DynamoDB fake."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import pytest
from legalforecast.evals.provider_spend_control import AuthorityIdentityMismatchError
from legalforecast.evals.provider_spend_dynamodb import DynamoDbIndeterminateError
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
from tests.test_recovery_artifact_loader import _recovery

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

    race: str = ""
    lose_reply = False
    lose_request = False

    def _call_locked(
        self, operation: str, payload: Mapping[str, object]
    ) -> Mapping[str, object]:
        if operation == "transact-write-items" and self.race:
            self.items["DONOR"][self.race] = _n(166)
        if operation == "transact-write-items" and self.lose_request:
            raise DynamoDbIndeterminateError("transaction not confirmed")
        if operation == "get-item" and cast(AttributeMap, payload["Key"])[
            "authority_key"
        ] == _s(DONOR.authority_key):
            return {"Item": self.items["DONOR"]}
        result = super()._call_locked(operation, payload)
        if operation == "transact-write-items" and self.lose_reply:
            raise DynamoDbIndeterminateError("lost transaction response")
        return result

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


@pytest.mark.parametrize(
    "field", ["reserved_attempt_count", "committed_microusd", "ambiguous_attempt_count"]
)
def test_concurrent_reservation_aborts_both_cap_updates(field: str) -> None:
    runner = _ledgers()
    runner.race = field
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

    original_plan = plan(TARGET.source_run_id, 1)
    original = replace(
        original_plan, census=replace(original_plan.census, declared_state_count=4)
    ).to_record()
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
    donor = replace(donor, completed_cells=1)
    with pytest.raises(SystemExit, match="complete benchmark"):
        transfer()
    donor = replace(donor, completed_cells=2, incomplete_cells=1)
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


def test_donor_uses_its_own_archive_when_github_artifacts_have_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from legalforecast import artifact_restore
    from tests.test_resume_cli import RUN_ID, FakeRecoveryClient, _receipt

    repo = "owner/bench"
    source = FakeRecoveryClient()
    final = io.BytesIO(source.payloads[10])
    with ZipFile(final, "a") as bundle:
        bundle.writestr("receipts/cell-c.json", _receipt())
    source.payloads[10] = final.getvalue()
    pointers: list[dict[str, object]] = [
        {
            "name": item["name"],
            "artifact_id": artifact_id,
            "key": str(artifact_id),
            "digest": "sha256:"
            + hashlib.sha256(source.payloads[artifact_id]).hexdigest(),
        }
        for item in source.list_artifacts(repo, RUN_ID)
        for artifact_id in [cast(int, item["id"])]
    ]

    def archived(*args: object) -> list[dict[str, object]]:
        return pointers

    def download(bucket: str, key: str) -> bytes:
        return source.payloads[int(key)]

    def expired(*args: object) -> tuple[dict[str, object], ...]:
        return ({"artifacts": []},)

    def completed(
        client: GhRecoveryClient, repo: str, run_id: int
    ) -> Mapping[str, object]:
        return {**source.get_run(repo, run_id), "conclusion": "success"}

    def no_active_runs(*args: object) -> tuple[()]:
        return ()

    root = tmp_path / "archive"
    monkeypatch.setattr(artifact_restore, "archived_artifacts", archived)
    monkeypatch.setattr(artifact_restore, "_get_s3", download)
    artifact_restore.materialize_recovery_cache(repo, RUN_ID, "bucket", root / "donor")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("LFB_RECOVERY_ARCHIVE_DIR", str(root))
    monkeypatch.setattr(GhRecoveryClient, "_json_pages", expired)
    monkeypatch.setattr(GhRecoveryClient, "get_run", completed)
    monkeypatch.setattr(GhRecoveryClient, "list_active_recovery_runs", no_active_runs)
    metadata = {
        "repo": repo,
        "frozen_identity": {
            "manifest_uri": "s3://bucket/run-manifest.json",
            "forecast_release_uri": "s3://bucket/forecast-release.json",
        },
    }
    transfer = _recovery._budget_transfer(
        metadata,
        replace(TARGET, account="official-account"),
        str(RUN_ID),
        "35",
        tmp_path,
        execute=False,
    )
    assert transfer.donor.source_run_id == RUN_ID
    assert transfer.donor.ceiling_microusd == 250_000_000


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"cap_amendment_reference": None},
        {"run_identity_sha256": "e" * 64},
        {"projected_committed_microusd": 136},
        {"cap_microusd": None},
        {"cap_amendment_owner_reference": "unrelated"},
        {"cap_microusd": 136},
    ],
)
def test_completion_rechecks_transferred_cap_on_subsequent_recovery(
    change: Mapping[str, object],
    tmp_path: Path,
) -> None:
    from legalforecast.runner.completion import _protected_child
    from legalforecast.runner.recovery_client import RecoveryError
    from tests.test_native_completion import REPO, Client, zipped

    runner = _ledgers()
    cells = (_recovery_cell("fresh"),)
    apply_protected_recovery(
        TARGET, cells, reservation_microusd=110, runner=runner, transfer=TRANSFER
    )
    later = replace(TARGET, source_run_id=10)
    authority = _recovery_authority(runner, later)
    lease = authority.authorize_attempt(
        later.spend_key(cells[0]), reservation_microusd=60
    )
    authority.record_failure(lease, failure_type="TimeoutError", ambiguous=True)
    ordinary = apply_protected_recovery(
        later,
        (_recovery_cell("fresh", attempt_id=lease.attempt_id),),
        reservation_microusd=50,
        runner=runner,
    )
    path = tmp_path / "lfb-protected-recovery-result.json"
    _recovery.write_recovery_record(
        path, ordinary.to_record() | {"execute_requested": True}
    )
    record = json.loads(path.read_bytes())
    assert "operations" not in record and "authority_key" not in record
    assert record["projected_committed_microusd"] == 110
    client = Client(recovery=True)
    plan = client.plans[10]
    frozen = replace(
        plan.frozen_identity,
        ceiling_microusd=100,
        run_identity_sha256=TARGET.run_identity_sha256,
    )
    client.payloads[1] = zipped(
        {"lfb-protected-recovery-result.json": {**record, **change}}
    )

    def follow() -> int | None:
        return _protected_child(
            client, REPO, 20, {"run_attempt": 1}, replace(plan, frozen_identity=frozen)
        )

    if change:
        with pytest.raises(RecoveryError, match="protected recovery"):
            follow()
    else:
        assert follow() == 30


def test_lost_transfer_response_rechecks_both_ledgers() -> None:
    runner = _ledgers()
    runner.lose_reply = True
    result = apply_protected_recovery(
        TARGET,
        (_recovery_cell("fresh"),),
        reservation_microusd=110,
        runner=runner,
        transfer=TRANSFER,
    )
    assert result.cap_microusd == 135
    assert runner.items["DONOR"]["cap_microusd"] == _n(165)
    assert sum(op == "transact-write-items" for op, _ in runner.calls) == 1


def test_self_transfer_and_missing_reference_refused_before_writing() -> None:
    runner = _ledgers()
    before = deepcopy(runner.items)
    authority = _recovery_authority(runner, TARGET)
    with pytest.raises(ProtectedRecoveryError, match="scope"):
        build_protected_recovery_plan(
            TARGET,
            (_recovery_cell("fresh"),),
            reservation_microusd=110,
            runner=runner,
            transfer=BudgetTransfer(TARGET, 35),
        )
    for reference, reason in (
        ("other", "transfer reference"),
        ("transfer:321:1:123:1:35", "distinct ledgers"),
    ):
        with pytest.raises(ValueError, match=reason):
            authority.amend_cap(
                new_cap_microusd=135,
                owner_reference=TARGET.owner_reference,
                amendment_reference=reference,
                funded_by=authority,
            )
    assert runner.items == before


def test_unconfirmed_transfer_is_not_reported_as_committed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = _ledgers()
    runner.lose_request = True
    with pytest.raises(DynamoDbIndeterminateError):
        apply_protected_recovery(
            TARGET,
            (_recovery_cell("fresh"),),
            reservation_microusd=110,
            runner=runner,
            transfer=TRANSFER,
        )
    assert "budget_transfer_committed" not in capsys.readouterr().err


def test_stale_donor_worker_refused_and_cap_change_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = _ledgers()
    worker = _recovery_authority(runner, DONOR)
    apply_protected_recovery(
        TARGET,
        (_recovery_cell("fresh"),),
        reservation_microusd=110,
        runner=runner,
        transfer=TRANSFER,
    )
    assert (
        "budget_transfer_committed from_run=321 to_run=123 amount_microusd=35"
        in capsys.readouterr().err
    )
    with pytest.raises(AuthorityIdentityMismatchError, match="cap_microusd"):
        worker.authorize_attempt(
            DONOR.spend_key(_recovery_cell("new")), reservation_microusd=120
        )
    assert runner.items["DONOR"]["committed_microusd"] == _n(54)


def test_unexplained_cap_changes_are_rejected() -> None:
    runner = _ledgers()
    runner.items["LEDGER"]["cap_microusd"] = _n(135)
    with pytest.raises(ProtectedRecoveryError, match="without an amendment"):
        build_protected_recovery_plan(
            TARGET, (_recovery_cell("fresh"),), reservation_microusd=110, runner=runner
        )
    runner.items["DONOR"].update(
        cap_microusd=_n(165),
        cap_amendment_reference=_s("other"),
        cap_amendment_owner_reference=_s("owner"),
    )
    with pytest.raises(AuthorityIdentityMismatchError, match="decrease"):
        _recovery_authority(runner, DONOR)

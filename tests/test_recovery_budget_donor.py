# pyright: reportPrivateUsage=false
"""Verify the completed donor's eligibility and archived evidence before transfer."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import pytest
from legalforecast.runner.protected_recovery import BudgetTransfer
from legalforecast.runner.recovery import GhRecoveryClient, RecoveryPlan
from tests.test_recovery_artifact_loader import _recovery
from tests.test_recovery_budget_transfer import DONOR, TARGET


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

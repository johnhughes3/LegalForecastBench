"""Local planning, authenticated restore and refusal tests for the same ZIPs."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from legalforecast import artifact_restore
from legalforecast.artifact_archive import extract_artifact
from legalforecast.private_artifacts import envelope, keys
from legalforecast.runner.recovery import (
    GhRecoveryClient,
    RecoveryError,
    RecoveryPlan,
    build_recovery_plan,
)
from legalforecast.runner.recovery_projection import project_results

from test_resume_cli import (
    RUN_ID,
    FakeRecoveryClient,
    recovery_zip,
    scoped_source,
    zero_receipt_client,
)

_REPO = "owner/bench"
_SCOPE = keys.RunScope(_REPO, RUN_ID, 1)
_PRIVATE = b"FAKE_PRIVATE_PROVIDER_RESPONSE"
_WRAPPED = keys.public_bundle(base64.b64encode(b"wrapped-test-key").decode(), b"K" * 32)


@pytest.fixture(autouse=True)
def _workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", _REPO)
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("LFB_WRAPPED_KEY", _WRAPPED)
    monkeypatch.setenv("LFB_KEY_ATTEMPT", "1")
    monkeypatch.delenv("LFB_RECOVERY_ARCHIVE_DIR", raising=False)
    monkeypatch.setattr(keys, "unwrap", Mock(return_value=b"K" * 32))


def _plan(
    client: FakeRecoveryClient | GhRecoveryClient, selector: str | None = None
) -> RecoveryPlan:
    return build_recovery_plan(
        client, repo=_REPO, run_id=RUN_ID, ref="main", max_parallel=4, case_id=selector
    )


def _project(
    client: FakeRecoveryClient,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    unsafe: bool = False,
) -> bytes:
    inputs = root / "inputs"
    states = root / "states"
    extract_artifact(client.payloads[11], inputs)
    for artifact in client.list_artifacts(_REPO, RUN_ID)[2:]:
        extract_artifact(
            client.payloads[int(str(artifact["id"]))], states / str(artifact["name"])
        )
    dispatch = json.loads((inputs / "resume-dispatch.json").read_bytes())
    if unsafe:
        dispatch["model_key"] = "other:model"
    event = root / "event.json"
    event.write_text(json.dumps({"inputs": dispatch, "unrelated": _PRIVATE.decode()}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    preview = project_results(
        client.payloads[10],
        _SCOPE,
        inputs=inputs,
        states=states,
        bundle=root / "bundle",
    )
    sealed = envelope.seal(
        client.payloads[10], f"official-forecast-results-{RUN_ID}-1", projection=preview
    )
    assert _PRIVATE not in sealed
    assert b"not inspected" not in sealed
    assert b"ledger.sqlite3" not in sealed
    assert b"parser_output" not in sealed
    for selector in (b"another", b"66996622"):
        assert selector not in sealed
        assert hashlib.sha256(selector).hexdigest().encode() not in sealed
    assert b"case_digests" not in sealed and b"terminal_case_id" not in sealed
    return recovery_zip({envelope.MEMBER: sealed})


@pytest.mark.parametrize("outcome", ["partial", "no-receipt", "scoped"])
def test_local_census_matches_protected_planning_without_aws_or_case_files(
    outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = (
        zero_receipt_client()
        if outcome == "no-receipt"
        else scoped_source(saved_case="66996622" if outcome == "scoped" else None)
    )
    if outcome != "no-receipt":
        with ZipFile(io.BytesIO(client.payloads[10])) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        members["transcripts/cell-a.json"] = _PRIVATE
        members["run-summary.json"] = json.dumps(
            {
                **json.loads(members["run-summary.json"]),
                "new_provider_diagnostic": _PRIVATE.decode(),
            }
        ).encode()
        client.payloads[10] = recovery_zip(members)
    expected = _plan(client)
    original = client.payloads[10]
    outer = _project(client, tmp_path, monkeypatch)
    assert envelope.open_archive(outer, _REPO, run_id=RUN_ID) == original
    client.payloads = {10: outer}
    monkeypatch.delenv("GITHUB_ACTIONS")
    monkeypatch.setattr(
        keys, "unwrap", Mock(side_effect=AssertionError("unexpected AWS call"))
    )
    actual = _plan(client)
    if outcome == "scoped":
        assert actual.census == expected.census
        assert actual.frozen_identity.case_selector_withheld
        assert not actual.frozen_identity.terminal_case_id
        assert "case_id" not in actual.dispatch_inputs
        assert _plan(client, "66996622").dispatch_inputs["case_id"] == "66996622"
    else:
        assert actual == expected
    if outcome == "partial":
        assert _plan(client, "another").dispatch_inputs["case_id"] == "another"
    # A local preview cannot decide membership. Only the protected job can.
    assert _plan(client, "outside").dispatch_inputs["case_id"] == "outside"
    with pytest.raises(RecoveryError):
        _plan(client, "")
    monkeypatch.setenv("LFB_RECOVERY_ARCHIVE_DIR", str(tmp_path))
    with pytest.raises(RecoveryError, match="full evidence"):
        _plan(client)


def test_changed_dispatch_cannot_publish_free_text_as_recovery_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="differs from dispatch"):
        _project(scoped_source(), tmp_path, monkeypatch, unsafe=True)


@pytest.mark.parametrize("case", [None, "66996622"])
def test_recovery_cache_keeps_outer_digest_but_validates_inner_evidence(
    case: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = scoped_source(saved_case=case)
    expected = _plan(fake)
    records: list[dict[str, object]] = []
    for item in fake.list_artifacts(_REPO, RUN_ID):
        identifier = int(str(item["id"]))
        # No preview at all. The protected job must inspect actual evidence.
        outer = recovery_zip(
            {
                envelope.MEMBER: envelope.seal(
                    fake.payloads[identifier], str(item["name"])
                )
            }
        )
        (tmp_path / f"{identifier}.zip").write_bytes(outer)
        records.append(
            {
                **item,
                "archive_available": True,
                "digest": "sha256:" + hashlib.sha256(outer).hexdigest(),
            }
        )
    (tmp_path / "index.json").write_text(
        json.dumps(
            {
                "repository": _REPO,
                "run_id": RUN_ID,
                "artifacts": records,
            }
        )
    )
    monkeypatch.setenv("LFB_RECOVERY_ARCHIVE_DIR", str(tmp_path))
    client = GhRecoveryClient()
    monkeypatch.setattr(client, "_json_pages", Mock(return_value=()))
    monkeypatch.setattr(client, "get_run", fake.get_run)
    monkeypatch.setattr(
        client, "list_active_recovery_runs", fake.list_active_recovery_runs
    )
    result = _plan(client)
    assert (
        result.frozen_identity.run_identity_sha256
        == expected.frozen_identity.run_identity_sha256
    )
    assert result.census == expected.census
    assert result.dispatch_inputs == expected.dispatch_inputs
    assert result.frozen_identity.artifact_retention_days == 90
    assert result.frozen_identity.terminal_case_id == (case or "")
    with pytest.raises(RecoveryError):
        _plan(client, "outside")
    if case:
        with pytest.raises(RecoveryError, match="cannot change"):
            _plan(client, "another")
    (tmp_path / "10.zip").write_bytes(b"altered")
    with pytest.raises(RecoveryError, match="digest mismatch"):
        client.download_artifact(_REPO, 10)


@pytest.mark.parametrize("where", ["github", "archive"])
def test_scoring_opens_the_same_authenticated_artifact_from_either_source(
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    inner = recovery_zip({"transcripts/provider.json": _PRIVATE})
    name = f"official-terminal-forecast-results-{RUN_ID}-attempt-1"
    outer = recovery_zip({envelope.MEMBER: envelope.seal(inner, name)})
    digest = "sha256:" + hashlib.sha256(outer).hexdigest()
    listing = [{"id": 77, "name": name, "digest": digest}] if where == "github" else []
    monkeypatch.setattr(
        artifact_restore, "_json_command", Mock(return_value=[{"artifacts": listing}])
    )
    monkeypatch.setattr(
        artifact_restore.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess(["gh"], 0, outer)),
    )
    monkeypatch.setattr(
        artifact_restore,
        "archived_artifacts",
        Mock(
            return_value=[
                {
                    "artifact_id": 77,
                    "name": name,
                    "digest": digest,
                    "key": "storage-key",
                }
            ]
        ),
    )
    monkeypatch.setattr(artifact_restore, "_get_s3", Mock(return_value=outer))
    assert (
        artifact_restore.restore_artifact(_REPO, RUN_ID, name, bucket="bucket") == inner
    )

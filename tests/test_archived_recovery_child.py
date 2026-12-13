"""Protected recovery must carry paid cases after public ZIP withdrawal."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pytest
from legalforecast.contracts.schemas import PROTECTED_RECOVERY_PLAN_V1
from legalforecast.private_artifacts import envelope, keys
from legalforecast.private_artifacts.selection import pack
from legalforecast.runner.protected_recovery import (
    ProtectedRecoveryPlan,
    RecoveryOperation,
)
from legalforecast.runner.recovery import RECOVERY_WORKFLOW, SOURCE_WORKFLOW
from legalforecast.runner.recovery_checkpoints import (
    _required_checkpoints,  # pyright: ignore[reportPrivateUsage]
)
from legalforecast.runner.recovery_client import GhRecoveryClient
from tests.test_cross_workflow_state_import import (
    _terminal_transcript,  # pyright: ignore[reportPrivateUsage]
    _write_state_archive,  # pyright: ignore[reportPrivateUsage]
)
from tests.test_prepare_forecast_recovery import (
    _load_restore_script,  # pyright: ignore[reportPrivateUsage]
)
from tests.test_recovery_artifact_loader import _recovery  # pyright: ignore[reportPrivateUsage]
from tests.test_resume_cli import recovery_zip

REPO = "owner/benchmark"
HANDOFF = "archived-recovery-inputs-456-1"


def test_apply_binds_archive_and_ordered_sources_only_in_private_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sources = [{"run_id": 123, "run_attempt": i} for i in (3, 1)]
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps({"recovery": {"resume_sources": sources}}))
    output = tmp_path / "lfb-protected-recovery-result.json"
    monkeypatch.setenv("RECOVERY_ARCHIVE", HANDOFF)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "recovery",
            "--execute",
            "--metadata",
            str(metadata),
            "--workspace",
            str(tmp_path),
            "--output",
            str(output),
            "--table-name",
            "fixture",
            "--region",
            "fixture",
            "--resource-identity-sha256",
            "0" * 64,
        ],
    )
    monkeypatch.setattr(_recovery, "_load_evidence", Mock(return_value=(Mock(), [], 1)))
    monkeypatch.setattr(_recovery, "AwsCliDynamoCommandRunner", Mock())
    plan = ProtectedRecoveryPlan(
        source_run_id=123,
        source_run_attempt=3,
        authority_identity_sha256="e" * 64,
        authority_key="test",
        run_identity_sha256="f" * 64,
        cap_amendment_reference=None,
        cap_amendment_owner_reference=None,
        cap_microusd=21,
        committed_microusd=7,
        projected_committed_microusd=9,
        failure_threshold=3,
        failure_window_seconds=60,
        operations=(
            RecoveryOperation("a" * 64, "first", "completed"),
            RecoveryOperation("b" * 64, "second", "replay_terminal"),
            RecoveryOperation("c" * 64, "third", "authorize_on_dispatch"),
            RecoveryOperation("d" * 64, "fourth", "adopt_pretransport"),
        ),
        blocked_reasons=(),
    )
    monkeypatch.setattr(_recovery, "apply_protected_recovery", Mock(return_value=plan))
    assert _recovery.main() == 0
    receipt = json.loads(output.read_bytes())
    assert json.loads(capsys.readouterr().out) == receipt
    assert "resume_sources" not in receipt and "recovery_archive" not in receipt
    payload = pack(str(output.with_suffix(".private.json")))
    assert payload is not None
    attempts = [("123", 3), ("123", 1)]
    assert _required_checkpoints(
        payload, HANDOFF, attempts, plan.run_identity_sha256
    ) == ({"a" * 64}, {"b" * 64})
    with pytest.raises(ValueError, match="does not match protected recovery"):
        _required_checkpoints(
            payload, HANDOFF, attempts[::-1], plan.run_identity_sha256
        )


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("withdrawn", ""),
        ("mixed", ""),
        ("replay", ""),
        ("lost-replay", "missing a protected terminal response"),
        ("lost", "missing a protected completion"),
        ("substituted", "missing a protected completion"),
        ("no-result", "missing, expired or ambiguous"),
        ("result-plaintext", "unexpected unsealed transfer"),
        ("result-digest", "digest mismatch"),
        ("wrong-source", "does not match protected recovery"),
        ("wrong-archive", "does not match protected recovery"),
        ("wrong-attempt", "does not match protected recovery"),
        ("wrong-identity", "does not match protected recovery"),
        ("plan-only", "does not match protected recovery"),
        ("blocked", "does not match protected recovery"),
        ("duplicate", "invalid recovery operation"),
        ("unknown", "invalid recovery operation"),
        ("pre-apply", "invalid recovery operation"),
        ("missing-operation-id", "invalid recovery operation"),
        ("empty-operations", "does not match protected recovery"),
        ("partial-rerun", ""),
        ("corrupt", "digest mismatch"),
        ("foreign", "does not match requested source"),
        ("wrong-workflow", "not from protected recovery"),
        ("plaintext", "unexpected unsealed transfer"),
    ],
)
def test_prepare_restores_individual_and_carried_state_before_scheduling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, error: str
) -> None:
    module = _load_restore_script()
    key = b"F" * 32
    wrapped = keys.public_bundle(base64.b64encode(b"frozen").decode(), key)
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_TEMP": str(tmp_path),
        "LFB_KEY_ATTEMPT": "1",
        "LFB_WRAPPED_KEY": wrapped,
        "RESUME_SOURCES": '[{"run_id":123,"run_attempt":1}]',
        "RECOVERY_ARCHIVE": HANDOFF,
        # Even a zero supplied by an older caller cannot relax the check.
        "RECOVERY_COMPLETED_CELLS": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LFB_RECOVERY_ARCHIVE_DIR", raising=False)
    monkeypatch.setattr(keys, "unwrap", Mock(return_value=key))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    first, second, pending = (char * 64 for char in "abc")

    def checkpoint(cell: str) -> bytes:
        return _write_state_archive(
            tmp_path / cell, run_id="123", cell_id=cell, transcript=b"saved"
        ).read_bytes()

    def metadata(identifier: int, name: str, data: bytes) -> dict[str, object]:
        return {
            "id": identifier,
            "name": name,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        }

    single = checkpoint(first)
    single_meta = metadata(11, f"locked-run-state-openai-{first}-attempt-1", single)
    bundle_name = "restored-forecast-state-123-attempt-1"
    bundle = recovery_zip({f"{second}.zip": checkpoint(second)})
    sealed = recovery_zip({envelope.MEMBER: envelope.seal(bundle, bundle_name)})
    records = [metadata(12, bundle_name, sealed) | {"archive_available": True}]
    files = {"12.zip": b"damaged" if scenario == "corrupt" else sealed}
    live: list[dict[str, object]] = []
    if scenario == "mixed":
        live.append(single_meta | {"created_at": "2026-01-01T00:00:00Z"})
    elif scenario != "lost":
        records.append(single_meta | {"archive_available": True})
        files["11.zip"] = single
    if scenario == "replay":
        replay = _write_state_archive(
            tmp_path / pending,
            run_id="123",
            cell_id=pending,
            status="failed",
            include_receipt=False,
            transcript=_terminal_transcript(),
        ).read_bytes()
        records.append(
            metadata(13, f"locked-run-state-openai-{pending}-attempt-1", replay)
            | {"archive_available": True}
        )
        files["13.zip"] = replay
    files["index.json"] = json.dumps(
        {
            "repository": REPO,
            "run_id": 999 if scenario == "foreign" else 123,
            "artifacts": records,
        }
    ).encode()
    monkeypatch.setenv("GITHUB_RUN_ID", "456")
    payload = recovery_zip(files)
    if scenario != "plaintext":
        payload = recovery_zip({envelope.MEMBER: envelope.seal(payload, HANDOFF)})
    attempt = 2 if scenario == "partial-rerun" else 1
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
    result_name = f"private-recovery-result-456-{attempt}"
    completed, fresh = (
        (pending, second) if scenario == "substituted" else (second, pending)
    )
    if scenario == "duplicate":
        fresh = first
    elif scenario == "missing-operation-id":
        fresh = ""
    disposition = {
        "unknown": "unknown",
        "pre-apply": "settle_terminal",
        "replay": "replay_terminal",
        "lost-replay": "replay_terminal",
    }.get(scenario, "authorize_on_dispatch")
    result = {
        "schema_version": str(PROTECTED_RECOVERY_PLAN_V1),
        "source_run_id": 321 if scenario == "wrong-source" else 123,
        "source_run_attempt": 1,
        "run_identity_sha256": "other" if scenario == "wrong-identity" else "identity",
        "execute_requested": scenario != "plan-only",
        "dispatch_safe": scenario != "blocked",
        "blocked_reasons": [],
        "recovery_archive": "other" if scenario == "wrong-archive" else HANDOFF,
        "resume_sources": [
            {"run_id": 123, "run_attempt": 2 if scenario == "wrong-attempt" else 1}
        ],
        "operations": []
        if scenario == "empty-operations"
        else [
            {"cell_id": first, "disposition": "completed"},
            {"cell_id": completed, "disposition": "completed"},
            {"cell_id": fresh, "disposition": disposition},
        ],
    }
    private = recovery_zip(
        {"lfb-protected-recovery-result.private.json": json.dumps(result).encode()}
    )
    if scenario != "result-plaintext":
        private = recovery_zip({envelope.MEMBER: envelope.seal(private, result_name)})
    handoffs = [metadata(21, HANDOFF, payload)]
    if scenario != "no-result":
        handoffs.append(metadata(22, result_name, private))
    if scenario == "result-digest":
        private += b"damaged"
    monkeypatch.setenv("GITHUB_RUN_ID", "789")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")

    def pages(endpoint: str) -> list[dict[str, object]]:
        if "/runs/456/" in endpoint:
            return [{"artifacts": handoffs}]
        assert "/runs/123/" in endpoint
        return [{"artifacts": live}]

    source = {
        "id": 123,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "path": SOURCE_WORKFLOW,
        "status": "completed",
        "conclusion": "cancelled",
        "run_attempt": 1,
    }
    parent = source | {
        "id": 456,
        "run_attempt": attempt,
        "path": SOURCE_WORKFLOW if scenario == "wrong-workflow" else RECOVERY_WORKFLOW,
    }
    monkeypatch.setattr(GhRecoveryClient, "get_run", Mock(return_value=parent))
    monkeypatch.setattr(GhRecoveryClient, "_json_pages", Mock(side_effect=pages))

    def github_zip(repo: str, identifier: int) -> bytes:
        assert repo == REPO
        return {21: payload, 22: private, 11: single}[identifier]

    download = Mock(side_effect=github_zip)
    monkeypatch.setattr(GhRecoveryClient, "_download_github", download)
    monkeypatch.setattr(
        module, "_api_json", Mock(side_effect=[[], source, source, source])
    )
    # The cross-workflow fixture uses a placeholder ledger. The existing
    # preparation suite exercises the SQLite and receipt checks separately.
    validate = Mock(side_effect=[True, True, False])
    classify = Mock()
    monkeypatch.setattr(module, "validate_completed", validate)
    monkeypatch.setattr(module, "_validate_source_transcript_recovery_state", classify)
    matrices = {
        "openai": [
            {"cell_id": cell, "cell_id_slug": cell, "provider": "openai"}
            for cell in (first, second, pending)
        ]
    }
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    output = tmp_path / "carried"
    with patch.dict("os.environ"):
        if error:
            with pytest.raises(ValueError, match=error):
                module.prepare(matrices, "identity", inputs, output)
            return
        module.prepare(matrices, "identity", inputs, output)
        if scenario == "replay":
            worker = tmp_path / "worker"
            worker.mkdir()
            monkeypatch.setenv("LFB_RUN_ROOT", str(worker))
            module.restore()
            assert classify.call_count == 2
            assert (
                worker / "transcripts" / f"{pending}.json"
            ).read_bytes() == _terminal_transcript()
            monkeypatch.setenv("RESUME_SOURCES", '[{"run_id":999,"run_attempt":1}]')
            with pytest.raises(ValueError, match="prepared replay"):
                module.restore()
    assert [cell["cell_id"] for cell in matrices["openai"]] == [pending]
    assert validate.call_count == (3 if scenario == "replay" else 2)
    assert download.call_count == (3 if scenario == "mixed" else 2)
    for cell in (first, second):
        with ZipFile(output / f"{cell}.zip") as state:
            assert state.read(f"transcripts/{cell}.json") == b"saved"
            assert json.loads(state.read("state.json"))["run_id"] == "789"

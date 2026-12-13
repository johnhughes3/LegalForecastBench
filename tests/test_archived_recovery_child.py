"""Protected recovery must carry paid cases after public ZIP withdrawal."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pytest
from legalforecast.private_artifacts import envelope, keys
from legalforecast.runner.recovery import RECOVERY_WORKFLOW, SOURCE_WORKFLOW
from legalforecast.runner.recovery_client import GhRecoveryClient
from tests.test_cross_workflow_state_import import (
    _terminal_transcript,  # pyright: ignore[reportPrivateUsage]
    _write_state_archive,  # pyright: ignore[reportPrivateUsage]
)
from tests.test_prepare_forecast_recovery import (
    _load_restore_script,  # pyright: ignore[reportPrivateUsage]
)
from tests.test_resume_cli import recovery_zip

REPO = "owner/benchmark"
HANDOFF = "archived-recovery-inputs-456-1"


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("withdrawn", ""),
        ("mixed", ""),
        ("replay", ""),
        ("lost", "fewer completed cells"),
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
        "RECOVERY_COMPLETED_CELLS": "2",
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
    monkeypatch.setenv("GITHUB_RUN_ID", "789")

    def pages(endpoint: str) -> list[dict[str, object]]:
        if "/runs/456/" in endpoint:
            return [{"artifacts": [metadata(21, HANDOFF, payload)]}]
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
        "path": SOURCE_WORKFLOW if scenario == "wrong-workflow" else RECOVERY_WORKFLOW,
    }
    monkeypatch.setattr(GhRecoveryClient, "get_run", Mock(return_value=parent))
    monkeypatch.setattr(GhRecoveryClient, "_json_pages", Mock(side_effect=pages))

    def github_zip(repo: str, identifier: int) -> bytes:
        assert repo == REPO
        return {21: payload, 11: single}[identifier]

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
    assert download.call_count == (2 if scenario == "mixed" else 1)
    for cell in (first, second):
        with ZipFile(output / f"{cell}.zip") as state:
            assert state.read(f"transcripts/{cell}.json") == b"saved"
            assert json.loads(state.read("state.json"))["run_id"] == "789"

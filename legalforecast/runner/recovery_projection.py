"""Create the public recovery summary from verified native run evidence."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import cast
from zipfile import BadZipFile

from legalforecast.artifact_archive import metadata_object
from legalforecast.immutable_io import read_single_link_file
from legalforecast.private_artifacts.keys import RunScope
from legalforecast.private_artifacts.preview import RecoveryProjection, case_digest
from legalforecast.private_artifacts.selection import pack
from legalforecast.runner.ledger import RunBinding
from legalforecast.runner.recovery import (
    RecoveryError,
    inspect_frozen_artifacts,
    read_cell_ledger,
)


def _binding(
    states: Path, restored: list[Path], attempt: int
) -> tuple[RunBinding, str, int]:
    # As in protected recovery, one authentic ledger supplies the binding.
    for ledger in states.glob(f"locked-run-state-*-attempt-{attempt}/ledger.sqlite3"):
        payload = pack(str(ledger))
        if payload:
            try:
                return read_cell_ledger(payload)
            except RecoveryError:
                continue
    for path in restored:
        try:
            return read_cell_ledger(read_single_link_file(path, label="restored state"))
        except (BadZipFile, RecoveryError):
            continue
    raise RecoveryError("no valid frozen run ledger for local planning")


def project_results(
    payload: bytes,
    scope: RunScope,
    *,
    inputs: Path = Path("/tmp/lfb-forecast-inputs"),
    states: Path = Path("/tmp/lfb-state-artifacts"),
    bundle: Path = Path("/tmp/lfb-restored-bundle"),
) -> RecoveryProjection:
    """Public locators must also be the original dispatch's explicit inputs."""
    event = metadata_object(
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    )
    dispatch = metadata_object(event["inputs"])
    selected = pack(
        "\n".join(
            str(inputs / name)
            for name in (
                "run-manifest.json",
                "forecast-release.json",
                "model-registry.json",
                "resume-dispatch.json",
                "expected-cells.json",
            )
        )
    )
    if not selected:
        raise RecoveryError("no frozen inputs for local planning")
    restored = sorted(bundle.glob("*.zip"))
    if any(not re.fullmatch(r"[0-9a-f]{64}\.zip", p.name) for p in restored):
        raise RecoveryError("restored forecast state has unexpected names")
    identity, census, missing_allowed = inspect_frozen_artifacts(
        payload,
        selected,
        _binding(states, restored, scope.run_attempt),
        run_id=scope.run_id,
        identity_attempt=scope.run_attempt,
        retention_days=int(str(dispatch.get("artifact_retention_days", "90"))),
        case_id=None,
    )
    release = metadata_object(
        json.loads(
            read_single_link_file(inputs / "forecast-release.json", label="release")
        )
    )
    cases = release.get("cases", [])
    if not isinstance(cases, list):
        raise RecoveryError("invalid frozen cases")
    selectors = [
        case_digest(str(metadata_object(case)["case_id"]))
        for case in cast(list[object], cases)
    ]
    summary = RecoveryProjection(
        release_sha=identity.release_sha,
        manifest_uri=identity.manifest_uri,
        forecast_release_uri=identity.forecast_release_uri,
        artifact_root_uri=identity.artifact_root_uri,
        model_registry_uri=identity.model_registry_uri,
        model_key=identity.model_key,
        model_registry_sha256=identity.model_registry_sha256,
        run_identity_sha256=identity.run_identity_sha256,
        repeat_count=identity.repeat_count,
        account=identity.account,
        ceiling_microusd=identity.ceiling_microusd,
        jev_summaries_uri=identity.jev_summaries_uri,
        terminal_case_id=identity.terminal_case_id,
        case_digests=selectors,
        member_count=census.member_count,
        document_member_count=census.document_member_count,
        receipt_member_count=census.receipt_member_count,
        transcript_member_count=census.transcript_member_count,
        declared_state_count=census.declared_state_count,
        restored_count=len(restored),
        missing_allowed=missing_allowed,
    )
    summary.verify_dispatch(dispatch)
    return summary

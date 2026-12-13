"""Open the planner's private archive in a resumed benchmark's preparation job."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

from legalforecast.artifact_archive import extract_artifact
from legalforecast.contracts.schemas import PROTECTED_RECOVERY_PLAN_V1
from legalforecast.private_artifacts.envelope import open_archive
from legalforecast.runner.completion_artifacts import artifact_record, exact_artifact
from legalforecast.runner.recovery import RECOVERY_WORKFLOW
from legalforecast.runner.recovery_client import (
    GhRecoveryClient,
    RecoveryError,
    recovery_object,
)


def _required_checkpoints(
    payload: bytes, archive: str, sources: list[tuple[str, int]], identity: str
) -> tuple[frozenset[str], frozenset[str]]:
    """Use the protected apply result, never a caller's estimate of paid work."""
    record = artifact_record(payload, "lfb-protected-recovery-result.private.json")
    source_attempt = record.get("source_run_attempt")
    operations = record.get("operations")
    if (
        record.get("schema_version") != str(PROTECTED_RECOVERY_PLAN_V1)
        or record.get("execute_requested") is not True
        or record.get("dispatch_safe") is not True
        or record.get("blocked_reasons") != []
        or record.get("run_identity_sha256") != identity
        or record.get("recovery_archive") != archive
        or record.get("source_run_id") != int(sources[0][0])
        or type(source_attempt) is not int
        or any(attempt > source_attempt for _, attempt in sources)
        or record.get("resume_sources")
        != [
            {"run_id": int(run_id), "run_attempt": attempt}
            for run_id, attempt in sources
        ]
        or not isinstance(operations, list)
        or not operations
    ):
        raise RecoveryError("child does not match protected recovery execution")
    seen: set[str] = set()
    completed: set[str] = set()
    replays: set[str] = set()
    for item in cast(list[object], operations):
        operation = recovery_object(item, "recovery operation")
        cell = operation.get("cell_id")
        disposition = operation.get("disposition")
        if (
            not isinstance(cell, str)
            or not re.fullmatch(r"[0-9a-f]{64}", cell)
            or cell in seen
            # Settlement and replacement decisions belong to the pre-apply
            # plan. Only the four post-apply outcomes can schedule a child.
            or disposition
            not in (
                "completed",
                "replay_terminal",
                "adopt_pretransport",
                "authorize_on_dispatch",
            )
        ):
            raise RecoveryError("invalid recovery operation")
        seen.add(cell)
        if disposition == "completed":
            completed.add(cell)
        elif disposition == "replay_terminal":
            replays.add(cell)
    return frozenset(completed), frozenset(replays)


class RecoveryCheckpoints:
    """Combine verified archived and still-live source ZIPs once per child."""

    def __init__(
        self,
        repo: str,
        sources: list[tuple[str, int]],
        name: str,
        identity: str,
        destination: Path,
    ) -> None:
        match = re.fullmatch(
            r"archived-recovery-inputs-([1-9][0-9]*)-([1-9][0-9]*)", name
        )
        if not match:
            raise RecoveryError("invalid protected recovery archive")
        runs = {int(run_id) for run_id, _ in sources}
        if len(runs) != 1:
            raise RecoveryError("protected recovery requires one source benchmark")
        recovery_id = int(match[1])
        client = GhRecoveryClient()
        run = client.get_run(repo, recovery_id)
        attempt = run.get("run_attempt")
        # The recovery job may still be recording its child when preparation starts.
        if (
            run.get("id") != recovery_id
            or type(attempt) is not int
            or attempt < int(match[2])
            or run.get("path") != RECOVERY_WORKFLOW
            or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "main"
        ):
            raise RecoveryError("checkpoint archive is not from protected recovery")

        def private_zip(artifact: str) -> bytes:
            return open_archive(
                exact_artifact(client, repo, recovery_id, artifact),
                repo,
                run_id=recovery_id,
                name=artifact,
                allow_legacy=False,
            )

        self._completed, self._replays = _required_checkpoints(
            private_zip(f"private-recovery-result-{recovery_id}-{attempt}"),
            name,
            sources,
            identity,
        )
        extract_artifact(private_zip(name), destination)
        # The cache reader binds index.json to this repository and benchmark,
        # checks ZIP digests, and opens sealed checkpoints under their own run.
        client.archive_dir = destination
        self.artifacts = [
            dict(item) for item in client.list_artifacts(repo, runs.pop())
        ]
        self._client = client
        self._repo = repo
        self._downloaded: set[tuple[int, Path]] = set()

    def verify_restored(self, completed: set[str], replays: set[str]) -> None:
        """Paid responses need a validated receipt or the planned worker replay."""
        if not self._completed.issubset(completed):
            raise RecoveryError("missing a protected completion before scheduling")
        # A rerun may already have completed a previously scheduled replay.
        if not self._replays.issubset(completed | replays):
            raise RecoveryError(
                "missing a protected terminal response before scheduling"
            )

    def download(self, artifact_id: int, destination: Path) -> None:
        """A carried bundle serves multiple cells from the same verified bytes."""
        if (artifact_id, destination) in self._downloaded:
            return
        destination.write_bytes(self._client.download_artifact(self._repo, artifact_id))
        self._downloaded.add((artifact_id, destination))

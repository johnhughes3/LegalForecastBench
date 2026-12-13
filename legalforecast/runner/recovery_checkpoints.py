"""Open the planner's private archive in a resumed benchmark's preparation job."""

from __future__ import annotations

import re
from pathlib import Path

from legalforecast.artifact_archive import extract_artifact
from legalforecast.private_artifacts.envelope import open_archive
from legalforecast.runner.completion_artifacts import exact_artifact
from legalforecast.runner.recovery import RECOVERY_WORKFLOW
from legalforecast.runner.recovery_client import GhRecoveryClient, RecoveryError


class RecoveryCheckpoints:
    """Combine verified archived and still-live source ZIPs once per child."""

    def __init__(
        self,
        repo: str,
        sources: list[tuple[str, int]],
        name: str,
        completed: str,
        destination: Path,
    ) -> None:
        match = re.fullmatch(
            r"archived-recovery-inputs-([1-9][0-9]*)-[1-9][0-9]*", name
        )
        if not match or not re.fullmatch(r"0|[1-9][0-9]*", completed):
            raise RecoveryError(
                "invalid protected recovery archive or completion count"
            )
        runs = {int(run_id) for run_id, _ in sources}
        if len(runs) != 1:
            raise RecoveryError("protected recovery requires one source benchmark")
        recovery_id = int(match[1])
        client = GhRecoveryClient()
        run = client.get_run(repo, recovery_id)
        # The recovery job may still be recording its child when preparation starts.
        if (
            run.get("id") != recovery_id
            or run.get("path") != RECOVERY_WORKFLOW
            or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "main"
        ):
            raise RecoveryError("checkpoint archive is not from protected recovery")
        payload = exact_artifact(client, repo, recovery_id, name)
        extract_artifact(
            open_archive(
                payload, repo, run_id=recovery_id, name=name, allow_legacy=False
            ),
            destination,
        )
        # The cache reader binds index.json to this repository and benchmark,
        # checks ZIP digests, and opens sealed checkpoints under their own run.
        client.archive_dir = destination
        self.artifacts = [
            dict(item) for item in client.list_artifacts(repo, runs.pop())
        ]
        self.minimum = int(completed)
        self._client = client
        self._repo = repo
        self._downloaded: set[tuple[int, Path]] = set()

    def download(self, artifact_id: int, destination: Path) -> None:
        """A carried bundle serves multiple cells from the same verified bytes."""
        if (artifact_id, destination) in self._downloaded:
            return
        destination.write_bytes(self._client.download_artifact(self._repo, artifact_id))
        self._downloaded.add((artifact_id, destination))

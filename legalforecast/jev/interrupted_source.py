"""Identify interrupted summary attempts and require a stopped producer for retry."""

import os
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

from legalforecast.artifact_archive import json_command, metadata_object


def require_terminal_summary_source(
    metadata: Mapping[str, object], run_id: int
) -> None:
    """Reject a live, successful, unrelated or mismatched predecessor run."""
    if (
        type(run_id) is not int
        or run_id <= 0
        or type(metadata.get("id")) is not int
        or metadata.get("id") != run_id
        or metadata.get("path") != ".github/workflows/prepare-jev-summaries.yaml"
        or metadata.get("status") != "completed"
        or metadata.get("conclusion") not in {"cancelled", "timed_out", "failure"}
    ):
        raise ValueError(
            "interrupted retry requires the exact terminal unsuccessful "
            "summary workflow"
        )


def require_terminal_summary_run(run_id: int | None) -> None:
    """Read current brokered GitHub state before any interrupted retry spends."""
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("interrupted retry requires its exact prior summary run ID")
    repository = os.environ.get("GITHUB_REPOSITORY")
    if repository is None:
        repository = metadata_object(
            json_command(["gh", "repo", "view", "--json", "nameWithOwner"])
        ).get("nameWithOwner")
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ValueError("interrupted retry requires the source repository")
    metadata = metadata_object(
        json_command(["gh", "api", f"repos/{repository}/actions/runs/{run_id}"])
    )
    require_terminal_summary_source(metadata, run_id)


def retry_notice(checkpoint: Path) -> str | None:
    """Identify a single outstanding first attempt without printing ledger content.

    This read-only hint grants no retry. The active authority still verifies the
    complete history, prior run, owner acknowledgment and remaining spend.
    """
    if not checkpoint.is_file() or checkpoint.is_symlink():
        return None
    try:
        with closing(
            sqlite3.connect(
                checkpoint.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
            )
        ) as db:
            rows = db.execute("""
                SELECT a.attempt_id, a.status
                FROM provider_attempts AS a
                WHERE a.account = 'jev-summaries' AND a.stage = 'document_summary'
                  AND a.attempt_ordinal = 1
                  AND (a.status = 'reserved' OR (a.status = 'ambiguous' AND EXISTS (
                      SELECT 1 FROM provider_failure_events
                      WHERE attempt_id = a.attempt_id
                  )))
                  AND NOT EXISTS (
                      SELECT 1 FROM provider_attempts AS b
                      WHERE b.logical_call_key = a.logical_call_key
                        AND b.attempt_ordinal > 1
                  )
                LIMIT 2
            """).fetchall()
    except (OSError, sqlite3.Error):
        return None
    if len(rows) != 1:
        return None
    ident, status = rows[0]
    if (
        status not in ("reserved", "ambiguous")
        or not isinstance(ident, str)
        or not re.fullmatch(r"[0-9a-f]{64}", ident)
    ):
        return None
    return f"Unresolved summary attempt ({status}) {ident}"

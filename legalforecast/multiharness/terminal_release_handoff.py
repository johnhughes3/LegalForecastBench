"""Stage the portable scoring files separately from the private execution tree."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from legalforecast.immutable_io import publish_tree_create_only, read_single_link_file
from legalforecast.multiharness import release_harness
from legalforecast.multiharness.release_runtime import release_canonical_bytes
from legalforecast.multiharness.terminal_release_package import (
    load_terminal_release_run,
    load_terminal_release_with_index,
)

_SCORING_PATHS = {
    release_harness.RELEASE_FORECAST_OUTPUT_ARTIFACT_ID: (
        "private-logs/release-forecast-output.json",
        "private-logs/openclaw-forecast.json",
        "private-logs/hermes-*/forecast.json",
    ),
    release_harness.RELEASE_HARNESS_TRANSCRIPT_ARTIFACT_ID: (
        "private-logs/release-harness-transcript.json",
        "private-logs/neutral-api-transcript.json",
        "private-logs/hermes-*/transcript.json",
    ),
    "claude-code-forecast": ("deliverable-sealed/forecast.json",),
    "hermes-gateway-settlement-private": ("private-logs/gateway/settlement.json",),
}


def stage_terminal_release_run(run_dir: Path, destination: Path) -> None:
    """Publish only the scoreable records, never the solver's working tree.

    Retain the original index entries and check the copy against them. A new
    result artifact must be explicitly reviewed before the workflow ships it.
    The workflow adds the locked inputs from its independent download.
    """

    run, index = load_terminal_release_with_index(run_dir)
    paths = {
        "run-manifest.json",
        "run-compatibility.json",
        "selection-manifest.json",
        "task-index.json",
        "row-results.jsonl",
        "release-harness-receipts.jsonl",
        "lfb/runs.jsonl",
    }
    for row in run.rows:
        prefix = f"rows/{row.row_id}/"
        paths.update(
            prefix + name
            for name in (
                "request.json",
                "result.json",
                release_harness.RELEASE_HARNESS_RECEIPT_NAME,
                release_harness.RELEASE_HARNESS_LFB_RECORD_NAME,
                release_harness.RELEASE_HARNESS_PRIVATE_LFB_RECORD_NAME,
            )
        )
        # The host writes accounting even on a failed Hermes invocation.
        if row.adapter_manifest.adapter_id == "hermes-agent":
            paths.add(prefix + "private-logs/gateway/settlement.json")
        for artifact in row.result.artifacts:
            allowed = _SCORING_PATHS.get(artifact.artifact_id, ())
            path = PurePosixPath(artifact.path)
            if not any(path.full_match(pattern) for pattern in allowed):
                raise ValueError("unexpected artifact in terminal scoring handoff")
            paths.add(prefix + artifact.path)

    selected = [record for name, record in index.items() if name in paths]
    payloads = {
        record.path: read_single_link_file(
            run_dir / record.path, label="terminal scoring evidence"
        )
        for record in selected
    }
    payloads["artifact-index.json"] = release_canonical_bytes(
        {"artifacts": [record.to_record() for record in selected]}
    )
    publish_tree_create_only(destination, payloads)
    load_terminal_release_run(destination)

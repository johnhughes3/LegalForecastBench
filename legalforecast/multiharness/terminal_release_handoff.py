"""Stage the portable scoring files separately from the private execution tree."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

from legalforecast.immutable_io import publish_tree_create_only, read_single_link_file
from legalforecast.multiharness import release_harness
from legalforecast.multiharness.container_harness.model_gateway_runtime import (
    validate_gateway_usage,
)
from legalforecast.multiharness.container_harness.plan import ContainerHarnessError
from legalforecast.multiharness.release_runtime import release_canonical_bytes
from legalforecast.multiharness.terminal_release_package import (
    load_terminal_release_run,
    load_terminal_release_with_index,
)

_GATEWAY = r"rows/row-[0-9a-f]{16}/private-logs/gateway/"
_USAGE_PATH = re.compile(
    _GATEWAY + r"usage\.json"
    r"|rows/row-[0-9a-f]{16}/private-logs/container/lfb-openclaw-[0-9a-f]{16}-"
    r"[0-9a-f]{16}-gateway\.gateway-usage\.json"
    r"|container-runs/([0-9a-f]{16})/logs/lfb-claude-\1-"
    r"[0-9a-f]{16}-gateway\.gateway-usage\.json"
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


def _usage_bytes(data: bytes) -> bytes:
    try:
        return release_canonical_bytes(validate_gateway_usage(json.loads(data)))
    except (ContainerHarnessError, ValueError) as exc:
        raise ValueError("invalid gateway usage evidence") from exc


def stage_terminal_accounting(run_dir: Path, destination: Path) -> bool:
    """Recover only numeric host records if an interruption prevented indexing."""

    recovered: dict[str, bytes] = {}
    for path in run_dir.rglob("*.json"):
        name = path.relative_to(run_dir).as_posix()
        try:
            if _USAGE_PATH.fullmatch(name):
                recovered[name] = _usage_bytes(
                    read_single_link_file(path, label="gateway usage")
                )
            elif re.fullmatch(_GATEWAY + r"settlement\.json", name):
                record = release_harness.read_release_object(path, "gateway settlement")
                totals = {
                    key: record[key]
                    for key in (
                        "gateway_request_count",
                        "settled_requests",
                        "settled_microusd",
                    )
                }
                if all(type(n) is int and n >= 0 for n in totals.values()):
                    recovered[name] = release_canonical_bytes(totals)
        except (KeyError, OSError, ValueError):
            # One interrupted write must not discard other attempts' evidence.
            continue
    if not recovered:
        return False
    publish_tree_create_only(destination, recovered)
    return True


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

    # The host records usage even if the container exits before producing a
    # forecast. Keep the original digest and accept only the writer's exact
    # canonical numeric encoding (including any outstanding reservations).
    usage = {name for name in index if _USAGE_PATH.fullmatch(name)}
    paths.update(usage)
    selected = [record for name, record in index.items() if name in paths]
    payloads = {
        record.path: read_single_link_file(
            run_dir / record.path, label="terminal scoring evidence"
        )
        for record in selected
    }
    for name in usage:
        if _usage_bytes(payloads[name]) != payloads[name]:
            raise ValueError("noncanonical gateway usage evidence")
    payloads["artifact-index.json"] = release_canonical_bytes(
        {"artifacts": [record.to_record() for record in selected]}
    )
    publish_tree_create_only(destination, payloads)
    load_terminal_release_run(destination)

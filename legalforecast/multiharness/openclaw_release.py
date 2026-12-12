"""Scoreable release artifacts shared by OpenClaw host and container execution."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from legalforecast.multiharness.container_harness import ContainerHarnessResult
from legalforecast.multiharness.openclaw import (
    DOCUMENT_TOOL_NAME,
    TOOL_NAME,
    OpenClawError,
    record_digest,
)
from legalforecast.multiharness.release_harness import (
    RELEASE_FORECAST_OUTPUT_ARTIFACT_ID,
    RELEASE_HARNESS_TRANSCRIPT_ARTIFACT_ID,
    read_release_regular_file,
    release_bytes_sha256,
    release_canonical_bytes,
    require_release_metadata_str,
    write_release_create_only,
)
from legalforecast.multiharness.spec import ArtifactRecord, RunRequest, RunResult


def bind_release_artifacts(
    request: RunRequest,
    workspace: Path,
    result: RunResult,
    *,
    container: ContainerHarnessResult | None = None,
) -> RunResult:
    """Bind parsed predictions to the exact blinded input and native execution."""

    prompt_digest = require_release_metadata_str(request.task.metadata, "prompt_sha256")
    details: dict[str, object] = {}
    public = dict(result.public_summary)
    if container is not None:
        if container.gateway_usage is None:
            raise OpenClawError("OpenClaw container requires gateway accounting")
        public["gateway_usage"] = dict(container.gateway_usage)
        details["container"] = container.to_record()
    else:
        details["execution"] = dict(result.public_summary)
    forecast = read_release_regular_file(
        workspace / "private-logs/openclaw-forecast.json"
    )
    forecast_digest = release_bytes_sha256(forecast)
    if forecast_digest != result.public_summary.get("forecast_sha256"):
        raise OpenClawError("OpenClaw release forecast does not match its result")
    transcript = release_canonical_bytes(
        {
            "request_sha256": request.request_sha256,
            "packet_sha256": require_release_metadata_str(
                request.task.metadata, "packet_sha256"
            ),
            "prompt_sha256": prompt_digest,
            "response_sha256": forecast_digest,
            **details,
        }
    )
    transcript_path = "private-logs/release-harness-transcript.json"
    write_release_create_only(workspace / transcript_path, transcript, mode=0o600)
    output_artifact = ArtifactRecord(
        artifact_id=RELEASE_FORECAST_OUTPUT_ARTIFACT_ID,
        path="private-logs/openclaw-forecast.json",
        sha256=forecast_digest,
        media_type="application/json",
        public=False,
        size_bytes=len(forecast),
    )
    transcript_artifact = ArtifactRecord(
        artifact_id=RELEASE_HARNESS_TRANSCRIPT_ARTIFACT_ID,
        path=transcript_path,
        sha256=release_bytes_sha256(transcript),
        media_type="application/json",
        public=False,
        size_bytes=len(transcript),
    )
    public.update(
        harness_track="native",
        allowed_tools=[TOOL_NAME, DOCUMENT_TOOL_NAME],
        tool_policy="host-container-solver-prompt-and-release-document-pages",
        transcript_sha256=transcript_artifact.sha256,
    )
    return replace(
        result,
        artifacts=(output_artifact, transcript_artifact),
        public_summary=public,
        result_sha256=record_digest(
            {
                "request": request.request_sha256,
                "summary": public,
                "forecast": output_artifact.sha256,
            }
        ),
    )

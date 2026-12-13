"""Read-only planning and protected dispatch for official run recovery.

Recovery starts from artifacts produced by the source run. The source run's
frozen inputs and a cell ledger supply the original run identity; ``--ref``
only selects repaired orchestration code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Protocol, cast
from zipfile import BadZipFile, ZipFile

from legalforecast.contracts.schemas import (
    BENCHMARK_RECOVERY_PLAN_V1,
    FORECAST_RUN_SUMMARY_V1,
    FORECAST_RUN_V1,
    RESUME_DISPATCH_V1,
)
from legalforecast.evals.output_parser import parsed_output_from_public_record
from legalforecast.private_artifacts.envelope import planning_record
from legalforecast.runner.ledger import RunBinding, RunnerLedger, RunValidationError
from legalforecast.runner.recovery_client import (
    GhRecoveryClient as GhRecoveryClient,
)
from legalforecast.runner.recovery_client import (
    RecoveryError as RecoveryError,
)
from legalforecast.runner.recovery_client import (
    recovery_object as _object,
)
from legalforecast.runner.recovery_identity import (
    ArtifactCensus as ArtifactCensus,
)
from legalforecast.runner.recovery_identity import (
    FrozenRunIdentity as FrozenRunIdentity,
)
from legalforecast.runner.recovery_identity import (
    preview_identity,
)

SOURCE_WORKFLOW = ".github/workflows/run-benchmark.yaml"
RECOVERY_WORKFLOW = ".github/workflows/recover-benchmark.yaml"
RECOVERY_RUN_TITLE = "Recover benchmark {run_id} attempt {run_attempt}"
RECOVERY_CHILD_RUN_TITLE = "Run benchmark recovery {run_id} attempt {run_attempt}"
FORECAST_RUN_SCHEMA = str(FORECAST_RUN_V1)
FORECAST_SUMMARY_SCHEMA = str(FORECAST_RUN_SUMMARY_V1)
MAX_PARALLEL = 32
NO_INCOMPLETE_CELLS = "source run has no incomplete cells"


class _MissingFinalMetadata(RecoveryError):
    """An empty failed fan-in omitted both export metadata files."""


class RecoveryClient(Protocol):
    """The GitHub API surface required by the read-only planner."""

    def get_run(self, repo: str, run_id: int) -> Mapping[str, object]: ...

    def list_artifacts(
        self, repo: str, run_id: int
    ) -> Sequence[Mapping[str, object]]: ...

    def download_artifact(self, repo: str, artifact_id: int) -> bytes: ...

    def list_active_recovery_runs(
        self, repo: str
    ) -> Sequence[Mapping[str, object]]: ...

    def dispatch(
        self,
        repo: str,
        workflow: str,
        ref: str,
        inputs: Mapping[str, str],
    ) -> Mapping[str, object] | None: ...


@dataclass(frozen=True, slots=True)
class ArtifactLocator:
    """One immutable Actions artifact selected from the source run."""

    artifact_id: int
    name: str
    size_in_bytes: int
    expired: bool
    created_at: str | None
    expires_at: str | None
    archive_available: bool = False

    def to_record(self) -> dict[str, object]:
        return {
            "id": self.artifact_id,
            "name": self.name,
            "size_in_bytes": self.size_in_bytes,
            "expired": self.expired,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "archive_available": self.archive_available,
        }


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """A read-only recovery plan and protected workflow request."""

    repo: str
    ref: str
    source_run_id: int
    source_run_attempt: int
    identity_source_attempt: int
    source_head_sha: str
    source_conclusion: str
    final_artifact: ArtifactLocator
    locked_inputs_artifact: ArtifactLocator
    state_artifacts: tuple[ArtifactLocator, ...]
    resume_sources: tuple[tuple[int, int], ...]
    frozen_identity: FrozenRunIdentity
    census: ArtifactCensus
    completed_cells: int
    incomplete_cells: int
    blocked_reasons: tuple[str, ...]
    dispatch_inputs: Mapping[str, str]

    @property
    def executable(self) -> bool:
        """Whether dispatching the protected workflow is safe."""

        return not self.blocked_reasons

    def to_record(self, *, execute_requested: bool = False) -> dict[str, object]:
        """Return the stable JSON record printed by the CLI."""

        if self.blocked_reasons:
            disposition = "blocked"
        elif execute_requested:
            disposition = "dispatch_requested"
        else:
            disposition = "ready"
        return {
            "schema_version": str(BENCHMARK_RECOVERY_PLAN_V1),
            "command": "run resume",
            "disposition": disposition,
            "execute_requested": execute_requested,
            "repo": self.repo,
            "ref": self.ref,
            "source": {
                "run_id": self.source_run_id,
                "run_attempt": self.source_run_attempt,
                "identity_source_attempt": self.identity_source_attempt,
                "head_sha": self.source_head_sha,
                "conclusion": self.source_conclusion,
                "final_artifact": self.final_artifact.to_record(),
                "locked_inputs_artifact": self.locked_inputs_artifact.to_record(),
                "state_artifacts": [
                    artifact.to_record() for artifact in self.state_artifacts
                ],
                "census": self.census.to_record(),
            },
            "frozen_identity": self.frozen_identity.to_record(),
            "recovery": {
                "completed_cells": self.completed_cells,
                "incomplete_cells": self.incomplete_cells,
                "resume_sources": [
                    {"run_id": run_id, "run_attempt": attempt}
                    for run_id, attempt in self.resume_sources
                ],
                "billing_authority_checked": False,
                "blocked_reasons": list(self.blocked_reasons),
                "dispatch_inputs": dict(self.dispatch_inputs),
            },
        }


def build_recovery_plan(
    client: RecoveryClient,
    *,
    repo: str,
    run_id: int,
    ref: str,
    max_parallel: int,
    case_id: str | None = None,
) -> RecoveryPlan:
    """Inspect one terminal run and construct its protected recovery request."""

    _validate_request(repo=repo, run_id=run_id, ref=ref, max_parallel=max_parallel)
    run = client.get_run(repo, run_id)
    _validate_source_run(run, run_id=run_id)
    latest_attempt = _positive_int(run.get("run_attempt"), "workflow run attempt")
    source_head_sha = _digest(
        run.get("head_sha"), "workflow run head SHA", lengths=(40,)
    )
    source_conclusion = _text(run.get("conclusion"), "workflow run conclusion")

    artifacts = tuple(
        _artifact_locator(item) for item in client.list_artifacts(repo, run_id)
    )
    final_by_attempt = _attempt_artifacts(
        artifacts, rf"official-forecast-results-{run_id}-(?P<attempt>[1-9][0-9]*)"
    )
    inputs_by_attempt = _attempt_artifacts(
        artifacts,
        rf"locked-forecast-inputs-{run_id}-attempt-(?P<attempt>[1-9][0-9]*)",
    )
    state_by_attempt = _state_artifacts_by_attempt(artifacts)
    identity_attempts = sorted(
        set(final_by_attempt) & set(inputs_by_attempt) & set(state_by_attempt),
        reverse=True,
    )
    identity_attempts = [
        attempt for attempt in identity_attempts if attempt <= latest_attempt
    ]
    if not identity_attempts:
        raise RecoveryError("source run has no complete frozen identity artifact set")
    identity_attempt = identity_attempts[0]
    final_artifact = final_by_attempt[identity_attempt]
    locked_inputs = inputs_by_attempt[identity_attempt]

    final_payload = client.download_artifact(repo, final_artifact.artifact_id)
    try:
        preview = planning_record(
            final_payload, repo, run_id, identity_attempt, final_artifact.name
        )
        if preview is not None:
            if os.environ.get("LFB_RECOVERY_ARCHIVE_DIR"):
                raise RecoveryError("protected recovery must open the full evidence")
            frozen_identity, census, missing_allowed = preview_identity(
                preview, _artifact_retention_days(locked_inputs), case_id
            )
        else:
            input_payload = client.download_artifact(repo, locked_inputs.artifact_id)
            ledger = _find_cell_binding(
                client, repo=repo, artifacts=state_by_attempt[identity_attempt]
            )
            frozen_identity, census, missing_allowed = inspect_frozen_artifacts(
                final_payload,
                input_payload,
                ledger,
                run_id=run_id,
                identity_attempt=identity_attempt,
                retention_days=_artifact_retention_days(locked_inputs),
                case_id=case_id,
            )
    except RecoveryError:
        raise
    except (ValueError, BadZipFile) as exc:
        raise RecoveryError(
            "recovery summary is invalid or unavailable. Check the case selector "
            "or use protected read-only recovery to inspect the original evidence. "
            "Repair invalid predictions in a new run before resuming."
        ) from exc
    completed_cells = census.receipt_member_count
    incomplete_cells = max(0, census.declared_state_count - completed_cells)

    resume_attempts = tuple(
        attempt
        for attempt in sorted(state_by_attempt, reverse=True)
        if attempt <= latest_attempt
    )
    resume_sources = tuple((run_id, attempt) for attempt in resume_attempts)
    state_artifacts = tuple(
        artifact
        for attempt in resume_attempts
        for artifact in state_by_attempt[attempt]
    )
    blocked: list[str] = []
    if final_artifact.expired or locked_inputs.expired:
        blocked.append("source run identity artifacts are expired")
    identity_states = state_by_attempt[identity_attempt]
    if any(artifact.expired for artifact in identity_states):
        blocked.append("one or more identity-attempt cell artifacts are expired")
    state_count = 0
    for artifact in identity_states:
        if (
            artifact.name.startswith("restored-forecast-state-")
            and not artifact.expired
        ):
            if preview is not None:
                state_count += preview.restored_count
                continue
            with _open_zip(
                client.download_artifact(repo, artifact.artifact_id), "restored states"
            ) as bundle:
                names = tuple(bundle.namelist())
                _validate_member_names(names)
                if not names or any(
                    not re.fullmatch(r"[0-9a-f]{64}\.zip", name) for name in names
                ):
                    raise RecoveryError(
                        "restored bundle contains invalid cell archives"
                    )
                state_count += len(names)
        else:
            state_count += 1
    if state_count > census.declared_state_count or (
        not missing_allowed and state_count != census.declared_state_count
    ):
        blocked.append(
            "identity-attempt cell artifact count differs from the source census"
        )
    if census.declared_state_count <= 0:
        blocked.append("source run does not declare a recoverable cell census")
    elif incomplete_cells == 0 and identity_attempt == latest_attempt:
        blocked.append(NO_INCOMPLETE_CELLS)
    expected_title = RECOVERY_RUN_TITLE.format(
        run_id=run_id, run_attempt=latest_attempt
    )
    current_workflow_run_id = _environment_run_id()
    if any(
        (current_workflow_run_id is None or active.get("id") != current_workflow_run_id)
        and (
            (
                active.get("path") == RECOVERY_WORKFLOW
                and active.get("display_title") == expected_title
            )
            or (
                active.get("path") == SOURCE_WORKFLOW
                and active.get("display_title")
                == RECOVERY_CHILD_RUN_TITLE.format(
                    run_id=run_id, run_attempt=latest_attempt
                )
            )
        )
        for active in client.list_active_recovery_runs(repo)
    ):
        blocked.append("an exact recovery workflow is already queued or running")

    dispatch_inputs = {
        "source_run_id": str(run_id),
        "source_run_attempt": str(latest_attempt),
        "ref": ref,
        "max_parallel": str(max_parallel),
        "execute": "true",
    }
    if frozen_identity.terminal_case_id:
        dispatch_inputs["case_id"] = frozen_identity.terminal_case_id
    return RecoveryPlan(
        repo=repo,
        ref=ref,
        source_run_id=run_id,
        source_run_attempt=latest_attempt,
        identity_source_attempt=identity_attempt,
        source_head_sha=source_head_sha,
        source_conclusion=source_conclusion,
        final_artifact=final_artifact,
        locked_inputs_artifact=locked_inputs,
        state_artifacts=state_artifacts,
        resume_sources=resume_sources,
        frozen_identity=frozen_identity,
        census=census,
        completed_cells=completed_cells,
        incomplete_cells=incomplete_cells,
        blocked_reasons=tuple(blocked),
        dispatch_inputs=dispatch_inputs,
    )


def inspect_frozen_artifacts(
    final_payload: bytes,
    input_payload: bytes,
    ledger: tuple[RunBinding, str, int],
    *,
    run_id: int,
    identity_attempt: int,
    retention_days: int,
    case_id: str | None,
) -> tuple[FrozenRunIdentity, ArtifactCensus, bool]:
    """Validate actual frozen bytes at upload and again in protected recovery."""
    locked_registry_bytes, jev_summaries_uri = read_locked_inputs(input_payload)
    binding, account, identity_repeat_count = ledger
    try:
        census, export, summary, final_registry_bytes = _read_final_artifact(
            final_payload, run_id=run_id, run_attempt=identity_attempt
        )
    except _MissingFinalMetadata:
        census, export, summary, final_registry_bytes = _read_empty_final_artifact(
            final_payload,
            input_payload,
            binding=binding,
            account=account,
            repeat_count=identity_repeat_count,
            run_id=run_id,
            run_attempt=identity_attempt,
        )
    if locked_registry_bytes != final_registry_bytes:
        raise RecoveryError("final artifact changed the frozen model-registry bytes")
    expected_registry_sha = _digest(
        export.get("model_registry_sha256"),
        "model registry SHA-256",
        lengths=(64,),
    )
    if hashlib.sha256(locked_registry_bytes).hexdigest() != expected_registry_sha:
        raise RecoveryError("frozen model-registry bytes differ from source identity")

    model_key = _text(export.get("model_key"), "model_key")
    run_identity = _digest(
        export.get("run_identity_sha256"), "run identity SHA-256", lengths=(64,)
    )
    repeat_count = _positive_int(export.get("repeat_count"), "repeat_count")
    if binding.identity_sha256 != run_identity:
        raise RecoveryError("cell ledger run identity differs from fan-in export")
    if binding.model_key != model_key:
        raise RecoveryError("cell ledger model key differs from fan-in export")
    if binding.model_registry_sha256 != expected_registry_sha:
        raise RecoveryError("cell ledger model registry differs from frozen inputs")
    if identity_repeat_count != repeat_count:
        raise RecoveryError("cell ledger repeat count differs from fan-in export")

    frozen_identity = FrozenRunIdentity(
        release_sha=_digest(export.get("release_sha"), "release SHA", lengths=(40,)),
        manifest_uri=_text(export.get("manifest_uri"), "manifest_uri"),
        forecast_release_uri=_text(
            export.get("forecast_release_uri"), "forecast_release_uri"
        ),
        artifact_root_uri=_text(export.get("artifact_root_uri"), "artifact_root_uri"),
        model_registry_uri=_text(
            export.get("model_registry_uri"), "model_registry_uri"
        ),
        model_key=model_key,
        model_registry_sha256=expected_registry_sha,
        run_identity_sha256=run_identity,
        repeat_count=repeat_count,
        account=account,
        ceiling_microusd=binding.ceiling_microusd,
        artifact_retention_days=retention_days,
        jev_summaries_uri=jev_summaries_uri,
        terminal_case_id=_recovery_case_selector(input_payload, export, case_id),
    )
    summary_completed = _nonnegative_int(
        summary.get("completed_cells"), "completed_cells"
    )
    if summary_completed not in {0, census.receipt_member_count}:
        raise RecoveryError("source summary completed count differs from receipts")
    return frozen_identity, census, "expected_cell_count" in summary


def _recovery_case_selector(
    input_payload: bytes, export: Mapping[str, object], override: str | None
) -> str:
    """Preserve smoke scope, allowing only an explicit narrowing for old runs."""

    with _open_zip(input_payload, "locked forecast inputs artifact") as archive:
        sources = [export]
        if "resume-dispatch.json" in archive.namelist():
            sources.append(_read_json_member(archive, "resume-dispatch.json"))
        recorded = [
            source["terminal_case_id"]
            for source in sources
            if "terminal_case_id" in source
        ]
        if any(not isinstance(value, str) for value in recorded):
            raise RecoveryError("source case selector must be a string")
        if len(set(recorded)) > 1:
            raise RecoveryError("source case selectors differ between frozen artifacts")
        original = str(recorded[0]) if recorded else ""
        if override is not None and original and override != original:
            raise RecoveryError("recovery cannot change the source smoke case selector")
        selected = original if override is None else override
        if override is not None and not selected:
            raise RecoveryError("--case-id must name one locked case")
        if selected:
            release = _read_json_member(archive, "forecast-release.json")
            cases = release.get("cases")
            if not isinstance(cases, list) or not any(
                isinstance(case, Mapping)
                and cast(Mapping[str, object], case).get("case_id") == selected
                for case in cast(list[object], cases)
            ):
                raise RecoveryError(
                    "recovery case selector is absent from the locked forecast release"
                )
        return selected


def resolve_repository() -> str:
    """Resolve the GitHub repository without reading credentials or AWS state."""

    configured = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if configured:
        return configured
    try:
        result = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RecoveryError(
            "set GITHUB_REPOSITORY or run inside a Git checkout"
        ) from exc
    remote = result.stdout.strip()
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
        if remote.startswith(prefix):
            remote = remote.removeprefix(prefix)
            break
    if remote.endswith(".git"):
        remote = remote[:-4]
    if not _valid_repo(remote):
        raise RecoveryError("could not resolve repository in OWNER/NAME form")
    return remote


def _validate_request(*, repo: str, run_id: int, ref: str, max_parallel: int) -> None:
    if run_id <= 0:
        raise RecoveryError("--github-run must be a positive integer")
    if ref != "main":
        raise RecoveryError("recovery code must run from the main ref")
    if not 1 <= max_parallel <= MAX_PARALLEL:
        raise RecoveryError(f"--max-parallel must be between 1 and {MAX_PARALLEL}")
    if not _valid_repo(repo):
        raise RecoveryError("repository must be in OWNER/NAME form")


def _valid_repo(repo: str) -> bool:
    owner, separator, name = repo.partition("/")
    return bool(
        separator
        and owner
        and name
        and "/" not in name
        and not any(character.isspace() for character in repo)
    )


def _environment_run_id() -> int | None:
    value = os.environ.get("GITHUB_RUN_ID", "")
    return int(value) if value.isdecimal() and int(value) > 0 else None


def _validate_source_run(run: Mapping[str, object], *, run_id: int) -> None:
    if run.get("id") not in {None, run_id}:
        raise RecoveryError("workflow run ID differs from requested --github-run")
    if run.get("path") != SOURCE_WORKFLOW:
        raise RecoveryError("source run is not the benchmark workflow")
    if run.get("event") != "workflow_dispatch":
        raise RecoveryError("source run was not a manual benchmark dispatch")
    if run.get("head_branch") != "main":
        raise RecoveryError("source benchmark run was not dispatched from main")
    if run.get("status") != "completed":
        raise RecoveryError("source run has not reached a terminal state")
    _text(run.get("conclusion"), "workflow run conclusion")


def _artifact_locator(value: Mapping[str, object]) -> ArtifactLocator:
    size = value.get("size_in_bytes", 0)
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise RecoveryError("workflow artifact size is invalid")
    expired = value.get("expired", False)
    if not isinstance(expired, bool):
        raise RecoveryError("workflow artifact expired flag is invalid")
    archived = value.get("archive_available", False)
    if not isinstance(archived, bool):
        raise RecoveryError("workflow artifact archive availability flag is invalid")
    return ArtifactLocator(
        artifact_id=_positive_int(value.get("id"), "workflow artifact id"),
        name=_text(value.get("name"), "workflow artifact name"),
        size_in_bytes=size,
        expired=expired,
        created_at=_optional_text(value.get("created_at")),
        expires_at=_optional_text(value.get("expires_at")),
        archive_available=archived,
    )


def _attempt_artifacts(
    artifacts: Sequence[ArtifactLocator], pattern: str
) -> dict[int, ArtifactLocator]:
    by_attempt: dict[int, ArtifactLocator] = {}
    compiled = re.compile(rf"^{pattern}$")
    for artifact in artifacts:
        match = compiled.fullmatch(artifact.name)
        if match is None:
            continue
        attempt = int(match.group("attempt"))
        if attempt in by_attempt:
            raise RecoveryError(f"duplicate source artifact for attempt {attempt}")
        by_attempt[attempt] = artifact
    return by_attempt


def _state_artifacts_by_attempt(
    artifacts: Sequence[ArtifactLocator],
) -> dict[int, tuple[ArtifactLocator, ...]]:
    grouped: dict[int, list[ArtifactLocator]] = {}
    pattern = re.compile(
        r"^(?:locked-run-state|restored-forecast-state)-.+-attempt-(?P<attempt>[1-9][0-9]*)$"
    )
    for artifact in artifacts:
        match = pattern.fullmatch(artifact.name)
        if match is not None:
            grouped.setdefault(int(match.group("attempt")), []).append(artifact)
    return {
        attempt: tuple(sorted(values, key=lambda artifact: artifact.name))
        for attempt, values in grouped.items()
    }


def _read_final_artifact(
    payload: bytes,
    *,
    run_id: int,
    run_attempt: int,
) -> tuple[ArtifactCensus, Mapping[str, object], Mapping[str, object], bytes]:
    with _open_zip(payload, "official results artifact") as archive:
        names = tuple(archive.namelist())
        _validate_member_names(names)
        if not {"forecast-run.json", "run-summary.json"}.intersection(names):
            raise _MissingFinalMetadata("empty fan-in omitted its final metadata")
        export = _read_json_member(archive, "forecast-run.json")
        summary = _read_json_member(archive, "run-summary.json")
        try:
            registry_bytes = archive.read("model-registry.json")
        except KeyError as exc:
            raise RecoveryError(
                "official results artifact lacks model-registry.json"
            ) from exc
        if export.get("schema_version") != FORECAST_RUN_SCHEMA:
            raise RecoveryError("forecast-run.json has an unsupported schema")
        if summary.get("schema_version") != FORECAST_SUMMARY_SCHEMA:
            raise RecoveryError("run-summary.json has an unsupported schema")
        if export.get("workflow_run_id") != run_id:
            raise RecoveryError("forecast-run.json run ID differs from source run")
        if export.get("workflow_run_attempt") != run_attempt:
            raise RecoveryError("forecast-run.json attempt differs from source run")
        if summary.get("workflow_run_id") not in {None, run_id}:
            raise RecoveryError("run-summary.json run ID differs from source run")
        if summary.get("workflow_run_attempt") not in {None, run_attempt}:
            raise RecoveryError("run-summary.json attempt differs from source run")
        state_count = _nonnegative_int(
            summary.get("expected_cell_count", summary.get("state_artifact_count")),
            "expected cell count",
        )
        receipt_names = tuple(
            name
            for name in names
            if name.startswith("receipts/") and name.endswith(".json")
        )
        for name in receipt_names:
            receipt = _read_json_member(archive, name)
            parser_record = receipt.get("parser_output")
            if not isinstance(parser_record, Mapping):
                raise RecoveryError(f"saved receipt {name} lacks prediction validation")
            try:
                parsed = parsed_output_from_public_record(
                    cast(Mapping[str, object], parser_record)
                )
            except ValueError as exc:
                raise RecoveryError(
                    f"saved receipt {name} has malformed prediction evidence"
                ) from exc
            if not parsed.is_valid or parsed.defaulted_unit_ids:
                raise RecoveryError(
                    f"saved receipt {name} contains invalid or defaulted predictions; "
                    "repair the execution configuration and start a new run, "
                    "preserving prior spend"
                )
        return (
            ArtifactCensus(
                member_count=len(names),
                document_member_count=sum(
                    name.startswith("artifacts/documents/") for name in names
                ),
                receipt_member_count=len(receipt_names),
                transcript_member_count=sum(
                    name.startswith("transcripts/") for name in names
                ),
                declared_state_count=state_count,
            ),
            export,
            summary,
            registry_bytes,
        )


def _read_empty_final_artifact(
    final_payload: bytes,
    input_payload: bytes,
    *,
    binding: RunBinding,
    account: str,
    repeat_count: int,
    run_id: int,
    run_attempt: int,
) -> tuple[ArtifactCensus, Mapping[str, object], Mapping[str, object], bytes]:
    """Recover identity when zero receipts prevented the final export.

    This is read-only planning, not acceptance of predictions or spending.
    Protected recovery still validates the complete release and all cell
    ledgers against the shared provider authority before authorizing retries.
    """

    with (
        _open_zip(final_payload, "empty final artifact") as final,
        _open_zip(input_payload, "locked forecast inputs artifact") as inputs,
    ):
        names = tuple(final.namelist())
        if any(
            name.startswith("receipts/") and name.endswith(".json") for name in names
        ):
            raise RecoveryError("final metadata is missing despite saved receipts")
        for name in (
            "run-manifest.json",
            "forecast-release.json",
            "model-registry.json",
        ):
            if name not in names or final.read(name) != inputs.read(name):
                raise RecoveryError(f"empty final artifact changed frozen {name}")
        release = _read_json_member(inputs, "forecast-release.json")
        if release.get("release_digest") != binding.release_digest:
            raise RecoveryError("locked release differs from the cell ledger")
        # read_locked_inputs has already checked this record's schema/fields.
        dispatch = _read_json_member(inputs, "resume-dispatch.json")
        for field, expected in (
            ("source_run_id", run_id),
            ("source_run_attempt", run_attempt),
            ("ceiling_microusd", binding.ceiling_microusd),
            ("repeat_count", repeat_count),
        ):
            if _positive_int(dispatch.get(field), field) != expected:
                raise RecoveryError(
                    f"resume-dispatch {field} differs from source identity"
                )
        if (
            dispatch.get("model_key") != binding.model_key
            or dispatch.get("account") != account
        ):
            raise RecoveryError(
                "resume-dispatch model or account differs from cell ledger"
            )
        try:
            cells: object = json.loads(inputs.read("expected-cells.json"))
        except (KeyError, ValueError, UnicodeDecodeError) as exc:
            raise RecoveryError(
                "zero-receipt source lacks a valid frozen cell census"
            ) from exc
        if not isinstance(cells, list) or not cells:
            raise RecoveryError("frozen cell census must be a nonempty array")
        ids = [
            _digest(
                _object(cell, "expected cell").get("cell_id"), "cell ID", lengths=(64,)
            )
            for cell in cast(list[object], cells)
        ]
        if len(set(ids)) != len(ids):
            raise RecoveryError("frozen cell census contains duplicate cells")
        export = {
            **dispatch,
            "model_registry_sha256": binding.model_registry_sha256,
            "run_identity_sha256": binding.identity_sha256,
        }
        summary = {"completed_cells": 0, "expected_cell_count": len(ids)}
        return (
            ArtifactCensus(
                member_count=len(names),
                document_member_count=sum(
                    name.startswith("artifacts/documents/") for name in names
                ),
                receipt_member_count=0,
                transcript_member_count=sum(
                    name.startswith("transcripts/") for name in names
                ),
                declared_state_count=len(ids),
            ),
            export,
            summary,
            inputs.read("model-registry.json"),
        )


def read_locked_inputs(payload: bytes) -> tuple[bytes, str | None]:
    with _open_zip(payload, "locked forecast inputs artifact") as archive:
        names = tuple(archive.namelist())
        _validate_member_names(names)
        for required in (
            "run-manifest.json",
            "forecast-release.json",
            "model-registry.json",
        ):
            if required not in names:
                raise RecoveryError(f"locked forecast inputs artifact lacks {required}")
        summaries_uri: str | None = None
        if "resume-dispatch.json" in names:
            try:
                resume_dispatch = _object(
                    json.loads(archive.read("resume-dispatch.json")),
                    "resume-dispatch.json",
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RecoveryError("resume-dispatch.json is not valid JSON") from exc
            required_fields = {
                "schema_version",
                "source_run_id",
                "source_run_attempt",
                "release_sha",
                "manifest_uri",
                "forecast_release_uri",
                "artifact_root_uri",
                "model_registry_uri",
                "model_key",
                "ceiling_microusd",
                "account",
                "repeat_count",
                "max_parallel",
                "artifact_retention_days",
                "resume_sources",
            }
            allowed_fields = required_fields | {"jev_summaries_uri", "terminal_case_id"}
            if not required_fields <= set(resume_dispatch) <= allowed_fields:
                raise RecoveryError("resume-dispatch.json has unsupported fields")
            if resume_dispatch.get("schema_version") != str(RESUME_DISPATCH_V1):
                raise RecoveryError("resume-dispatch.json has an unsupported schema")
            raw_uri = resume_dispatch.get("jev_summaries_uri", "")
            if not isinstance(raw_uri, str):
                raise RecoveryError("resume-dispatch.json Jev summaries URI is invalid")
            if raw_uri and ".." in raw_uri:
                raise RecoveryError("resume-dispatch.json Jev summaries URI is unsafe")
            if raw_uri.startswith("artifact:") and not re.fullmatch(
                r"artifact:[1-9][0-9]*", raw_uri
            ):
                raise RecoveryError("resume-dispatch.json Jev artifact URI is invalid")
            summaries_uri = raw_uri or None
        return archive.read("model-registry.json"), summaries_uri


def _find_cell_binding(
    client: RecoveryClient,
    *,
    repo: str,
    artifacts: Sequence[ArtifactLocator],
) -> tuple[RunBinding, str, int]:
    failures = 0
    for artifact in artifacts:
        try:
            return read_cell_ledger(
                client.download_artifact(repo, artifact.artifact_id)
            )
        except RecoveryError:
            failures += 1
    raise RecoveryError(
        f"none of {failures} identity-attempt cell artifacts has a valid run ledger"
    )


def read_cell_ledger(payload: bytes) -> tuple[RunBinding, str, int]:
    with _open_zip(payload, "cell-state artifact") as archive:
        names = tuple(archive.namelist())
        _validate_member_names(names)
        if names and all(re.fullmatch(r"[0-9a-f]{64}\.zip", name) for name in names):
            # Prepare bundles retain the original per-cell ledger archives.
            # Recurse only one level: inner members must be ordinary cell state.
            with _open_zip(archive.read(names[0]), "bundled cell state") as cell:
                if "ledger.sqlite3" not in cell.namelist():
                    raise RecoveryError("bundled state lacks a cell ledger")
            return read_cell_ledger(archive.read(names[0]))
        ledger_names = [
            name for name in names if PurePosixPath(name).name == "ledger.sqlite3"
        ]
        if len(ledger_names) != 1:
            raise RecoveryError(
                "cell-state artifact must contain one ledger.sqlite3, found "
                f"{len(ledger_names)}"
            )
        ledger_bytes = archive.read(ledger_names[0])
    try:
        with TemporaryDirectory(prefix="lfb-recovery-ledger-") as directory:
            ledger_path = Path(directory) / "ledger.sqlite3"
            ledger_path.write_bytes(ledger_bytes)
            with RunnerLedger(ledger_path) as ledger:
                binding = ledger.read_run_binding()
    except (OSError, sqlite3.Error, RunValidationError) as exc:
        raise RecoveryError("cell-state artifact has an invalid run ledger") from exc
    identity = _object(json.loads(binding.identity_json), "cell ledger identity")
    account = _text(identity.get("account"), "cell ledger account")
    repeat_count = _positive_int(
        identity.get("repeat_count"), "cell ledger repeat count"
    )
    return binding, account, repeat_count


def _artifact_retention_days(artifact: ArtifactLocator) -> int:
    if artifact.archive_available:
        # The source ZIP is durable; GitHub retention no longer determines its
        # availability. This value requests retention for NEW child artifacts,
        # matching the protected workflow policy, not a historical timestamp.
        return 90
    if artifact.created_at is None or artifact.expires_at is None:
        raise RecoveryError("locked inputs artifact lacks retention timestamps")
    try:
        created = datetime.fromisoformat(artifact.created_at.replace("Z", "+00:00"))
        expires = datetime.fromisoformat(artifact.expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RecoveryError(
            "locked inputs artifact has invalid retention timestamps"
        ) from exc
    seconds = (expires - created).total_seconds()
    days = int((seconds + 86_399) // 86_400)
    if not 1 <= days <= 90:
        raise RecoveryError("locked inputs artifact has an invalid retention interval")
    return days


def _open_zip(payload: bytes, label: str) -> ZipFile:
    try:
        return ZipFile(BytesIO(payload))
    except BadZipFile as exc:
        raise RecoveryError(f"{label} is not a valid ZIP") from exc


def _read_json_member(archive: ZipFile, name: str) -> Mapping[str, object]:
    try:
        payload = archive.read(name)
    except KeyError as exc:
        raise RecoveryError(f"official results artifact lacks {name}") from exc
    try:
        return _object(json.loads(payload), name)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecoveryError(f"{name} is not valid JSON") from exc


def _validate_member_names(names: Sequence[str]) -> None:
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name:
            raise RecoveryError("workflow artifact contains an unsafe path")


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise RecoveryError(f"{label} must be a non-empty string")
    return value


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        parsed = value
    elif isinstance(value, str) and value.isdecimal():
        parsed = int(value)
    else:
        parsed = 0
    if parsed <= 0:
        raise RecoveryError(f"{label} must be a positive integer")
    return parsed


def _nonnegative_int(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RecoveryError(f"{label} must be a nonnegative integer")
    return value


def _digest(value: object, label: str, *, lengths: tuple[int, ...]) -> str:
    text = _text(value, label)
    if len(text) not in lengths or any(
        character not in "0123456789abcdef" for character in text
    ):
        raise RecoveryError(f"{label} has an invalid lowercase hexadecimal digest")
    return text

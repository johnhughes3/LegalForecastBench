from __future__ import annotations

import argparse
import io
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest
from legalforecast.artifact_archive import metadata_object
from legalforecast.contracts import (
    ARTIFACT_CANONICAL_JSON_V1,
    ARTIFACT_RAW_SHA256_V1,
    PUBLIC_RUN_IDENTITY_V1,
)
from legalforecast.evals.output_parser import parse_model_output, public_parser_record
from legalforecast.runner.ledger import RunnerLedger
from legalforecast.runner.recovery import (
    RECOVERY_RUN_TITLE,
    RECOVERY_WORKFLOW,
    SOURCE_WORKFLOW,
    GhRecoveryClient,
    RecoveryError,
    build_recovery_plan,
    read_locked_inputs,
)

RUN_ID = 123456789
SOURCE_HEAD_SHA = "b" * 40
RELEASE_SHA = "a" * 40
REGISTRY_BYTES = b'{"models":[]}\n'
REGISTRY_SHA = __import__("hashlib").sha256(REGISTRY_BYTES).hexdigest()


def recovery_zip(members: Mapping[str, bytes | str]) -> bytes:
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return output.getvalue()


def _receipt(raw_output: str | None = None) -> str:
    parsed = parse_model_output(
        raw_output
        if raw_output is not None
        else json.dumps(
            {
                "case_assessment": "Fixture forecast",
                "predictions": [
                    {"unit_id": "unit-a", "probability_fully_dismissed": 0.5}
                ],
            }
        ),
        required_unit_ids=("unit-a",),
    )
    return json.dumps({"parser_output": public_parser_record(parsed)})


def _ledger_bytes() -> tuple[bytes, str]:
    identity = {
        "schema_version": "legalforecast.public-run-identity.v1",
        "forecast_release_digest": "d" * 64,
        "model_key": "openai:gpt-6-astra",
        "model_registry_sha256": REGISTRY_SHA,
        "model_registry_entry_sha256": "e" * 64,
        "served_model_version": "gpt-6-astra",
        "repeat_count": 1,
        "account": "official-account",
    }
    identity_json = ARTIFACT_CANONICAL_JSON_V1.encode(identity).decode()
    identity_sha = str(
        ARTIFACT_RAW_SHA256_V1.commit(identity, domain=PUBLIC_RUN_IDENTITY_V1).digest
    )
    with TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite3"
        with RunnerLedger(path) as ledger:
            ledger.ensure_run(
                identity_sha256=identity_sha,
                identity_json=identity_json,
                release_digest="d" * 64,
                harness="native",
                model_key="openai:gpt-6-astra",
                ceiling_microusd=250_000_000,
                approval_reference="",
            )
        return path.read_bytes(), identity_sha


class FakeRecoveryClient:
    def __init__(
        self, *, latest_attempt: int = 1, jev_summaries_uri: str | None = None
    ) -> None:
        self.latest_attempt = latest_attempt
        self.dispatched: list[tuple[str, str, str, Mapping[str, str]]] = []
        self.active_runs: tuple[Mapping[str, object], ...] = ()
        ledger, run_identity_sha = _ledger_bytes()
        export = {
            "schema_version": "legalforecast.forecast-run.v1",
            "workflow_run_id": RUN_ID,
            "workflow_run_attempt": 1,
            "release_sha": RELEASE_SHA,
            "manifest_uri": "s3://bucket/run-manifest.json",
            "forecast_release_uri": "s3://bucket/forecast-release.json",
            "artifact_root_uri": "s3://bucket/artifacts/",
            "model_registry_uri": "model_registries/frozen.json",
            "model_key": "openai:gpt-6-astra",
            "model_registry_sha256": REGISTRY_SHA,
            "run_identity_sha256": run_identity_sha,
            "repeat_count": 1,
        }
        summary = {
            "schema_version": "legalforecast.forecast-run-summary.v1",
            "workflow_run_id": RUN_ID,
            "workflow_run_attempt": 1,
            "state_artifact_count": 3,
            "completed_cells": 0,
            "status": "failed",
        }
        self.payloads = {
            10: recovery_zip(
                {
                    "forecast-run.json": json.dumps(export),
                    "run-summary.json": json.dumps(summary),
                    "model-registry.json": REGISTRY_BYTES,
                    "receipts/cell-a.json": _receipt(),
                    "receipts/cell-b.json": _receipt(),
                    "transcripts/cell-a.json": "{}",
                    "artifacts/documents/private.txt": "not inspected",
                }
            ),
            11: recovery_zip(
                {
                    "run-manifest.json": "{}",
                    "forecast-release.json": "{}",
                    "model-registry.json": REGISTRY_BYTES,
                    "artifacts/documents/private.txt": "not inspected",
                    **(
                        {
                            "resume-dispatch.json": json.dumps(
                                {
                                    "schema_version": (
                                        "legalforecast.resume-dispatch.v1"
                                    ),
                                    "source_run_id": RUN_ID,
                                    "source_run_attempt": 1,
                                    "release_sha": RELEASE_SHA,
                                    "manifest_uri": "s3://bucket/run-manifest.json",
                                    "forecast_release_uri": "s3://bucket/forecast-release.json",
                                    "artifact_root_uri": "s3://bucket/artifacts/",
                                    "model_registry_uri": (
                                        "model_registries/frozen.json"
                                    ),
                                    "jev_summaries_uri": jev_summaries_uri,
                                    "model_key": "openai:gpt-6-astra",
                                    "ceiling_microusd": 250_000_000,
                                    "account": "official-account",
                                    "repeat_count": 1,
                                    "max_parallel": 8,
                                    "artifact_retention_days": 14,
                                    "resume_sources": [],
                                }
                            )
                        }
                        if jev_summaries_uri is not None
                        else {}
                    ),
                }
            ),
            12: recovery_zip({"ledger.sqlite3": ledger, "state.json": "{}"}),
            13: recovery_zip({"ledger.sqlite3": ledger, "state.json": "{}"}),
            14: recovery_zip({"ledger.sqlite3": ledger, "state.json": "{}"}),
            20: recovery_zip({"state.json": "{}"}),
        }

    def get_run(self, repo: str, run_id: int) -> Mapping[str, object]:
        return {
            "id": run_id,
            "path": SOURCE_WORKFLOW,
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": SOURCE_HEAD_SHA,
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": self.latest_attempt,
            "inputs": None,
        }

    def list_artifacts(self, repo: str, run_id: int) -> Sequence[Mapping[str, object]]:
        values: list[Mapping[str, object]] = [
            self.artifact(10, f"official-forecast-results-{run_id}-1"),
            self.artifact(11, f"locked-forecast-inputs-{run_id}-attempt-1"),
            self.artifact(12, "locked-run-state-openai-cell-a-attempt-1"),
            self.artifact(13, "locked-run-state-openai-cell-b-attempt-1"),
            self.artifact(14, "locked-run-state-openai-cell-c-attempt-1"),
        ]
        if self.latest_attempt == 2:
            values.append(self.artifact(20, "locked-run-state-openai-cell-c-attempt-2"))
        return values

    @staticmethod
    def artifact(artifact_id: int, name: str) -> Mapping[str, object]:
        return {
            "id": artifact_id,
            "name": name,
            "size_in_bytes": 100,
            "expired": False,
            "created_at": "2026-09-08T00:00:00Z",
            "expires_at": "2026-09-22T00:00:00Z",
        }

    def download_artifact(self, repo: str, artifact_id: int) -> bytes:
        return self.payloads[artifact_id]

    def list_active_recovery_runs(self, repo: str) -> Sequence[Mapping[str, object]]:
        return self.active_runs

    def dispatch(
        self,
        repo: str,
        workflow: str,
        ref: str,
        inputs: Mapping[str, str],
    ) -> Mapping[str, object] | None:
        self.dispatched.append((repo, workflow, ref, inputs))


def zero_receipt_client() -> FakeRecoveryClient:
    """Build a failed fan-in artifact with only frozen identity inputs."""

    client = FakeRecoveryClient(jev_summaries_uri="artifact:987")
    with ZipFile(io.BytesIO(client.payloads[10])) as archive:
        final_members = {
            name: archive.read(name)
            for name in archive.namelist()
            if name not in {"forecast-run.json", "run-summary.json"}
            and not name.startswith("receipts/")
            and not name.startswith("transcripts/")
        }
    final_members["run-manifest.json"] = b"{}"
    final_members["forecast-release.json"] = json.dumps(
        {"release_digest": "d" * 64}
    ).encode()
    client.payloads[10] = recovery_zip(final_members)

    with ZipFile(io.BytesIO(client.payloads[11])) as archive:
        input_members = {name: archive.read(name) for name in archive.namelist()}
    dispatch = json.loads(input_members["resume-dispatch.json"])
    input_members["resume-dispatch.json"] = json.dumps(dispatch).encode()
    input_members["expected-cells.json"] = json.dumps(
        [{"cell_id": f"{index:064x}"} for index in range(91)]
    ).encode()
    input_members["run-manifest.json"] = b"{}"
    input_members["forecast-release.json"] = final_members["forecast-release.json"]
    client.payloads[11] = recovery_zip(input_members)
    return client


def test_zero_receipt_recovery_reconstructs_identity_and_full_census() -> None:
    client = zero_receipt_client()

    plan = build_recovery_plan(
        client,
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=1,
    )

    assert plan.executable
    assert plan.completed_cells == 0
    assert plan.incomplete_cells == 91
    assert plan.census.declared_state_count == 91
    assert plan.frozen_identity.release_sha == RELEASE_SHA
    assert plan.frozen_identity.model_key == "openai:gpt-6-astra"
    assert plan.frozen_identity.ceiling_microusd == 250_000_000
    assert plan.dispatch_inputs["max_parallel"] == "1"


def test_zero_receipt_recovery_refuses_budget_identity_mismatch() -> None:
    client = zero_receipt_client()
    with ZipFile(io.BytesIO(client.payloads[11])) as archive:
        input_members = {name: archive.read(name) for name in archive.namelist()}
    dispatch = json.loads(input_members["resume-dispatch.json"])
    dispatch["ceiling_microusd"] = 250_000_001
    input_members["resume-dispatch.json"] = json.dumps(dispatch).encode()
    client.payloads[11] = recovery_zip(input_members)

    with pytest.raises(
        RecoveryError, match="ceiling_microusd differs from source identity"
    ):
        build_recovery_plan(
            client,
            repo="owner/bench",
            run_id=RUN_ID,
            ref="main",
            max_parallel=1,
        )


@pytest.mark.parametrize(
    "name,value,reason",
    [
        ("receipts/cell.json", _receipt(), "despite saved receipts"),
        ("forecast-run.json", "{}", "lacks run-summary.json"),
    ],
)
def test_empty_export_recovery_does_not_ignore_receipts_or_partial_metadata(
    name: str, value: str, reason: str
) -> None:
    client = zero_receipt_client()
    with ZipFile(io.BytesIO(client.payloads[10])) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members[name] = value.encode()
    client.payloads[10] = recovery_zip(members)
    with pytest.raises(RecoveryError, match=reason):
        build_recovery_plan(
            client, repo="owner/bench", run_id=RUN_ID, ref="main", max_parallel=1
        )


def test_recovery_plan_reconstructs_frozen_identity_from_artifacts() -> None:
    plan = build_recovery_plan(
        FakeRecoveryClient(),
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )

    assert plan.executable
    assert plan.source_head_sha == SOURCE_HEAD_SHA
    assert plan.frozen_identity.release_sha == RELEASE_SHA
    assert plan.frozen_identity.release_sha != plan.source_head_sha
    assert plan.frozen_identity.account == "official-account"
    assert plan.frozen_identity.ceiling_microusd == 250_000_000
    assert plan.frozen_identity.model_registry_sha256 == REGISTRY_SHA
    assert plan.completed_cells == 2
    assert plan.incomplete_cells == 1
    assert len(plan.state_artifacts) == 3
    assert plan.dispatch_inputs == {
        "source_run_id": str(RUN_ID),
        "source_run_attempt": "1",
        "ref": "main",
        "max_parallel": "8",
        "execute": "true",
    }


def test_recovery_plan_carries_the_frozen_jev_summary_locator() -> None:
    plan = build_recovery_plan(
        FakeRecoveryClient(jev_summaries_uri="artifact:987"),
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )

    assert plan.frozen_identity.jev_summaries_uri == "artifact:987"
    assert (
        metadata_object(plan.to_record()["frozen_identity"])["jev_summaries_uri"]
        == "artifact:987"
    )


def test_locked_inputs_allow_the_jev_summary_resume_metadata() -> None:
    registry, summaries_uri = read_locked_inputs(
        recovery_zip(
            {
                "run-manifest.json": "{}",
                "forecast-release.json": "{}",
                "model-registry.json": REGISTRY_BYTES,
                "resume-dispatch.json": json.dumps(
                    {
                        "schema_version": "legalforecast.resume-dispatch.v1",
                        "source_run_id": RUN_ID,
                        "source_run_attempt": 1,
                        "release_sha": RELEASE_SHA,
                        "manifest_uri": "s3://bucket/run-manifest.json",
                        "forecast_release_uri": "s3://bucket/forecast-release.json",
                        "artifact_root_uri": "s3://bucket/artifacts/",
                        "model_registry_uri": "artifact:654",
                        "jev_summaries_uri": "artifact:987",
                        "model_key": "vercel_ai_gateway:typesafe-ai/jev",
                        "ceiling_microusd": 250_000_000,
                        "account": "official-account",
                        "repeat_count": 1,
                        "max_parallel": 8,
                        "artifact_retention_days": 14,
                        "resume_sources": [],
                    }
                ),
            }
        )
    )

    assert registry == REGISTRY_BYTES
    assert summaries_uri == "artifact:987"


def test_recovery_plan_falls_back_to_prior_identity_and_keeps_latest_state() -> None:
    plan = build_recovery_plan(
        FakeRecoveryClient(latest_attempt=2),
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )

    assert plan.source_run_attempt == 2
    assert plan.identity_source_attempt == 1
    assert plan.resume_sources == ((RUN_ID, 2), (RUN_ID, 1))
    assert plan.state_artifacts[0].name.endswith("attempt-2")
    assert plan.dispatch_inputs["source_run_attempt"] == "2"


def test_recovery_plan_blocks_an_active_exact_dispatch() -> None:
    client = FakeRecoveryClient()
    client.active_runs = (
        {
            "path": RECOVERY_WORKFLOW,
            "display_title": RECOVERY_RUN_TITLE.format(run_id=RUN_ID, run_attempt=1),
        },
    )
    plan = build_recovery_plan(
        client,
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )

    assert not plan.executable
    assert "already queued or running" in plan.blocked_reasons[0]


def test_recovery_plan_does_not_block_the_current_planning_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeRecoveryClient()
    client.active_runs = (
        {
            "id": 987,
            "path": RECOVERY_WORKFLOW,
            "display_title": RECOVERY_RUN_TITLE.format(run_id=RUN_ID, run_attempt=1),
        },
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "987")

    plan = build_recovery_plan(
        client,
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )

    assert plan.executable


def test_recovery_plan_rejects_changed_registry_bytes() -> None:
    client = FakeRecoveryClient()
    client.payloads[11] = recovery_zip(
        {
            "run-manifest.json": "{}",
            "forecast-release.json": "{}",
            "model-registry.json": "changed",
        }
    )
    with pytest.raises(RecoveryError, match="model-registry bytes"):
        build_recovery_plan(
            client,
            repo="owner/bench",
            run_id=RUN_ID,
            ref="main",
            max_parallel=8,
        )


def test_resume_command_is_read_only_by_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from legalforecast.cli_commands import run as run_commands

    client = FakeRecoveryClient()
    monkeypatch.setattr(run_commands, "GhRecoveryClient", lambda: client)
    assert (
        run_commands.run_resume(
            argparse.Namespace(
                repo="owner/bench",
                github_run=RUN_ID,
                ref="main",
                max_parallel=8,
                execute=False,
            )
        )
        == 0
    )

    record = json.loads(capsys.readouterr().out)
    assert record["disposition"] == "ready"
    assert record["execute_requested"] is False
    assert record["recovery"]["billing_authority_checked"] is False
    assert client.dispatched == []


def test_resume_execute_dispatches_only_the_protected_workflow(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from legalforecast.cli_commands import run as run_commands

    client = FakeRecoveryClient()
    monkeypatch.setattr(run_commands, "GhRecoveryClient", lambda: client)
    assert (
        run_commands.run_resume(
            argparse.Namespace(
                repo="owner/bench",
                github_run=RUN_ID,
                ref="main",
                max_parallel=8,
                execute=True,
            )
        )
        == 0
    )

    record = json.loads(capsys.readouterr().out)
    assert record["disposition"] == "dispatch_requested"
    assert record["dispatch"]["dispatched"] is True
    assert record["dispatch"]["status"] == "dispatched_unresolved"
    assert record["dispatch"]["run_id"] is None
    assert client.dispatched == [
        (
            "owner/bench",
            RECOVERY_WORKFLOW,
            "main",
            record["recovery"]["dispatch_inputs"],
        )
    ]


def test_resume_execute_reports_blocked_without_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from legalforecast.cli_commands import run as run_commands

    client = FakeRecoveryClient()
    client.active_runs = (
        {
            "path": RECOVERY_WORKFLOW,
            "display_title": RECOVERY_RUN_TITLE.format(run_id=RUN_ID, run_attempt=1),
        },
    )
    monkeypatch.setattr(run_commands, "GhRecoveryClient", lambda: client)
    status = run_commands.run_resume(
        argparse.Namespace(
            repo="owner/bench",
            github_run=RUN_ID,
            ref="main",
            max_parallel=8,
            execute=True,
        )
    )
    assert status == 2
    assert json.loads(capsys.readouterr().out)["disposition"] == "blocked"
    assert client.dispatched == []


def test_gh_client_paginates_artifact_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        payload = json.dumps(
            [
                {"artifacts": [{"id": 1, "name": "one"}]},
                {"artifacts": [{"id": 2, "name": "two"}]},
            ]
        )
        return subprocess.CompletedProcess(command, 0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    artifacts = GhRecoveryClient().list_artifacts("owner/repo", RUN_ID)

    assert [artifact["id"] for artifact in artifacts] == [1, 2]
    assert "--paginate" in calls[0]
    assert "--slurp" in calls[0]


def test_attempt_jobs_collects_small_pages_for_the_exact_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert "--paginate" in command and "--slurp" in command
        assert (
            f"repos/owner/bench/actions/runs/{RUN_ID}/attempts/2/jobs?per_page=30"
            in command
        )
        pages = [
            {"jobs": [{"id": i} for i in range(start, min(start + 30, 95))]}
            for start in range(0, 95, 30)
        ]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pages))

    monkeypatch.setattr(subprocess, "run", fake_run)
    jobs = GhRecoveryClient().list_attempt_jobs("owner/bench", RUN_ID, 2)
    assert [job["id"] for job in jobs] == list(range(95))


def test_active_scan_includes_runs_waiting_for_environment_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        runs = (
            [{"id": 17, "status": "waiting"}] if "status=waiting&" in command[2] else []
        )
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps({"workflow_runs": runs}), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert list(GhRecoveryClient().list_active_recovery_runs("owner/repo")) == [
        {"id": 17, "status": "waiting"}
    ]


def test_resume_command_help_exposes_the_operator_interface() -> None:
    result = subprocess.run(
        ["legalforecast", "run", "resume", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "--github-run" in result.stdout
    assert "--ref" in result.stdout
    assert "--max-parallel" in result.stdout
    assert "--case-id" in result.stdout
    assert "--execute" in result.stdout


def test_recovery_counts_bundled_cells_and_missing_worker() -> None:
    client = FakeRecoveryClient()
    original_list = client.list_artifacts
    first, second = "a" * 64, "b" * 64
    client.payloads[12] = recovery_zip(
        {f"{first}.zip": client.payloads[12], f"{second}.zip": client.payloads[13]}
    )

    def artifacts(repo: str, run_id: int) -> Sequence[Mapping[str, object]]:
        return [
            *original_list(repo, run_id)[:2],
            client.artifact(12, f"restored-forecast-state-{run_id}-attempt-1"),
        ]

    client.list_artifacts = artifacts  # type: ignore[method-assign]
    with ZipFile(io.BytesIO(client.payloads[10])) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    summary = json.loads(members["run-summary.json"])
    summary.update(expected_cell_count=3, state_artifact_count=2)
    members["run-summary.json"] = json.dumps(summary).encode()
    client.payloads[10] = recovery_zip(members)
    plan = build_recovery_plan(
        client,
        repo="johnhughes3/LegalForecastBench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=8,
    )
    assert plan.incomplete_cells == 1
    assert plan.blocked_reasons == ()


@pytest.mark.parametrize(
    "raw_output",
    [
        "Here is my analysis, without a structured forecast.",
        "I cannot provide a prediction.",
        '{"case_assessment":"Incomplete", "predictions":[]}',
    ],
)
def test_recovery_refuses_invalid_predictions_marked_completed(raw_output: str) -> None:
    client = FakeRecoveryClient()
    with ZipFile(io.BytesIO(client.payloads[10])) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["receipts/cell-a.json"] = _receipt(raw_output).encode()
    client.payloads[10] = recovery_zip(members)
    with pytest.raises(RecoveryError, match="invalid or defaulted predictions"):
        build_recovery_plan(
            client, repo="owner/bench", run_id=RUN_ID, ref="main", max_parallel=8
        )
    assert client.dispatched == []


@pytest.mark.parametrize("archived", [True, False])
def test_recovery_uses_durable_archive_without_inventing_retention_timestamps(
    archived: bool,
) -> None:
    class RetentionClient(FakeRecoveryClient):
        def list_artifacts(
            self, repo: str, run_id: int
        ) -> Sequence[Mapping[str, object]]:
            artifacts: list[dict[str, object]] = []
            for original in super().list_artifacts(repo, run_id):
                item = dict(original)
                if item["id"] == 11:
                    item.pop("created_at")
                    item.pop("expires_at")
                    if archived:
                        item["archive_available"] = True
                artifacts.append(item)
            return artifacts

    client = RetentionClient()
    if not archived:
        with pytest.raises(RecoveryError, match="lacks retention timestamps"):
            build_recovery_plan(
                client, repo="owner/bench", run_id=RUN_ID, ref="main", max_parallel=8
            )
        return
    plan = build_recovery_plan(
        client, repo="owner/bench", run_id=RUN_ID, ref="main", max_parallel=8
    )
    assert plan.executable
    assert plan.frozen_identity.artifact_retention_days == 90
    source = metadata_object(plan.to_record()["source"])
    locator = metadata_object(source["locked_inputs_artifact"])
    assert locator["created_at"] is None
    assert locator["expires_at"] is None
    assert locator["archive_available"] is True
    assert client.dispatched == []


@pytest.mark.parametrize(
    "stderr,expected",
    [
        (
            "gh: Resource not accessible by integration (HTTP 403) private-sentinel",
            "HTTP 403",
        ),
        (
            "gh: API rate limit exceeded (HTTP 403) private-sentinel",
            "HTTP 403; rate_limit",
        ),
        ("gh: Not Found (HTTP 404) private-sentinel", "HTTP 404"),
        ("unknown flag: --slurp private-sentinel", "unsupported_cli_option"),
        (b"gh: Bad Gateway (HTTP 502) private-sentinel", "HTTP 502"),
        ("dial tcp: private-sentinel", "exit 1"),
    ],
)
def test_gh_recovery_failure_reports_value_blind_status(
    monkeypatch: pytest.MonkeyPatch,
    stderr: str | bytes,
    expected: str,
) -> None:
    def fail(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(1, command, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RecoveryError) as error:
        GhRecoveryClient().list_attempt_jobs("owner/bench", RUN_ID, 2)
    assert expected in str(error.value)
    assert "private-sentinel" not in str(error.value)
    assert "attempts/2/jobs?per_page=30" in str(error.value)


@pytest.mark.parametrize(
    "stdout,run_id,reason",
    [
        ("https://github.com/owner/bench/actions/runs/987654321\n", 987654321, None),
        ("", None, "cli_identity_unavailable"),
        ("Created workflow_dispatch event for main", None, "invalid_cli_identity"),
        (
            "https://github.com/other/bench/actions/runs/987654321",
            None,
            "invalid_cli_identity",
        ),
        ("https://github.com/owner/bench/actions/runs/0", None, "invalid_cli_identity"),
        (
            "https://github.com/owner/bench/actions/runs/987654321?token=private",
            None,
            "invalid_cli_identity",
        ),
    ],
)
def test_dispatch_preserves_exact_cli_identity_without_search_or_redispatch(
    monkeypatch: pytest.MonkeyPatch, stdout: str, run_id: int | None, reason: str | None
) -> None:
    commands: list[list[str]] = []

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = GhRecoveryClient().dispatch(
        "owner/bench", RECOVERY_WORKFLOW, "main", {"execute": "true"}
    )
    assert len(commands) == 1
    assert commands[0][:4] == ["gh", "workflow", "run", RECOVERY_WORKFLOW]
    assert result["dispatched"] is True
    assert result["run_id"] == run_id
    assert result["identity_reason"] == reason
    assert result["status"] == ("dispatched" if run_id else "dispatched_unresolved")
    assert result["run_url"] == (stdout.strip() if run_id else None)
    assert "private" not in json.dumps(result)


def test_resume_json_exposes_exact_dispatched_recovery_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from legalforecast.cli_commands import run as run_commands
    from legalforecast.runner.recovery_client import dispatched_workflow_record

    class IdentifiedClient(FakeRecoveryClient):
        def dispatch(
            self, repo: str, workflow: str, ref: str, inputs: Mapping[str, str]
        ) -> Mapping[str, object]:
            super().dispatch(repo, workflow, ref, inputs)
            return dispatched_workflow_record(
                repo, workflow, ref, f"https://github.com/{repo}/actions/runs/987654321"
            )

    client = IdentifiedClient()
    monkeypatch.setattr(run_commands, "GhRecoveryClient", lambda: client)
    assert (
        run_commands.run_resume(
            argparse.Namespace(
                repo="owner/bench",
                github_run=RUN_ID,
                ref="main",
                max_parallel=8,
                execute=True,
            )
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["dispatch"]["run_id"] == 987654321
    assert (
        record["dispatch"]["run_url"]
        == "https://github.com/owner/bench/actions/runs/987654321"
    )
    assert len(client.dispatched) == 1


def scoped_source(
    *, saved_case: str | None = None, dispatch_only: bool = False
) -> FakeRecoveryClient:
    client = FakeRecoveryClient(jev_summaries_uri="artifact:987")
    for artifact_id in (10, 11):
        with ZipFile(io.BytesIO(client.payloads[artifact_id])) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        if artifact_id == 11:
            members["forecast-release.json"] = json.dumps(
                {"cases": [{"case_id": "66996622"}, {"case_id": "another"}]}
            ).encode()
        metadata = "forecast-run.json" if artifact_id == 10 else "resume-dispatch.json"
        if saved_case is not None and (artifact_id == 11 or not dispatch_only):
            record = json.loads(members[metadata])
            record["terminal_case_id"] = saved_case
            members[metadata] = json.dumps(record).encode()
        client.payloads[artifact_id] = recovery_zip(members)
    return client


@pytest.mark.parametrize("dispatch_only", [False, True])
def test_recovery_preserves_saved_smoke_without_expanding_scope(
    dispatch_only: bool,
) -> None:
    plan = build_recovery_plan(
        scoped_source(saved_case="66996622", dispatch_only=dispatch_only),
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=1,
    )
    assert plan.frozen_identity.terminal_case_id == "66996622"
    assert plan.dispatch_inputs["case_id"] == "66996622"
    assert (
        metadata_object(plan.to_record()["frozen_identity"])["terminal_case_id"]
        == "66996622"
    )


def test_historical_smoke_override_preserves_original_budget_and_identity() -> None:
    client = scoped_source()
    full = build_recovery_plan(
        client, repo="owner/bench", run_id=RUN_ID, ref="main", max_parallel=8
    )
    smoke = build_recovery_plan(
        client,
        repo="owner/bench",
        run_id=RUN_ID,
        ref="main",
        max_parallel=1,
        case_id="66996622",
    )
    assert smoke.dispatch_inputs["case_id"] == "66996622"
    assert (
        smoke.frozen_identity.run_identity_sha256
        == full.frozen_identity.run_identity_sha256
    )
    assert (
        smoke.frozen_identity.ceiling_microusd == full.frozen_identity.ceiling_microusd
    )
    assert smoke.resume_sources == full.resume_sources
    assert "case_id" not in full.dispatch_inputs


@pytest.mark.parametrize("case_id", ["another", ""])
def test_recovery_refuses_changing_or_clearing_saved_smoke(case_id: str) -> None:
    with pytest.raises(RecoveryError, match="cannot change"):
        build_recovery_plan(
            scoped_source(saved_case="66996622"),
            repo="owner/bench",
            run_id=RUN_ID,
            ref="main",
            max_parallel=1,
            case_id=case_id,
        )


def test_recovery_refuses_unknown_historical_smoke_case() -> None:
    with pytest.raises(RecoveryError, match="absent from the locked"):
        build_recovery_plan(
            scoped_source(),
            repo="owner/bench",
            run_id=RUN_ID,
            ref="main",
            max_parallel=1,
            case_id="absent",
        )


def test_resume_cli_forwards_historical_smoke_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from legalforecast.cli_commands import run as run_commands

    client = scoped_source()
    monkeypatch.setattr(run_commands, "GhRecoveryClient", lambda: client)
    assert (
        run_commands.run_resume(
            argparse.Namespace(
                repo="owner/bench",
                github_run=RUN_ID,
                ref="main",
                max_parallel=1,
                case_id="66996622",
                execute=True,
            )
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["frozen_identity"]["terminal_case_id"] == "66996622"
    assert client.dispatched[0][3]["case_id"] == "66996622"

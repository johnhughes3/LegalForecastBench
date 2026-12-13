"""Keep artifact archival inside the protected publication boundary."""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


WORKFLOW = (ROOT / ".github/workflows/archive-github-artifacts.yaml").read_text()


@pytest.mark.parametrize("dispatch_status", [0, 1])
def test_actions_dispatched_benchmarks_archive_their_own_completed_uploads(
    tmp_path: Path, dispatch_status: int
) -> None:
    """A GITHUB_TOKEN child cannot rely on another workflow_run event."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/run-benchmark.yaml").read_text())[
        "jobs"
    ]
    producers = {
        name
        for name, job in jobs.items()
        if any(
            step.get("uses") == "./.github/actions/upload-private-artifact"
            or step.get("uses", "").startswith("actions/upload-artifact@")
            for step in job.get("steps", [])
        )
    }
    assert {"prepare-inputs", "run-terminal", "persist-forecast-results"} <= producers
    archive = jobs["archive-child"]
    assert set(archive["needs"]) == producers
    # A failed worker can have saved a charged response. Waiting for all
    # uploaders must not require any one provider or the final assembly to pass.
    assert archive["if"] == (
        "${{ always() && github.ref == 'refs/heads/main' && "
        "github.actor == 'github-actions[bot]' }}"
    )
    # Fan-in accepts only a successful forecast attempt. The separate archive
    # and even a lost dispatch must never invalidate an otherwise usable result.
    assert archive["continue-on-error"] is True
    assert archive["permissions"] == {"actions": "write"}
    assert "environment" not in archive and "env" not in archive
    (dispatch,) = archive["steps"]
    assert set(dispatch) == {"name", "shell", "env", "run"}
    assert dispatch["shell"] == "bash"
    assert dispatch["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert "${{" not in dispatch["run"]
    # Execute the actual shell with only a recording CLI on PATH, including
    # the failure path. No external requests, credentials or workflow runner.
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> arguments\nexit {dispatch_status}\n"
    )
    gh.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "-c", dispatch["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "GITHUB_RUN_ID": "420",
            "GITHUB_REPOSITORY": "owner/project",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert (tmp_path / "arguments").read_text().splitlines() == [
        "workflow",
        "run",
        "archive-github-artifacts.yaml",
        "--repo",
        "owner/project",
        "--ref",
        "main",
        "-f",
        "source_run_id=420",
    ]
    assert result.returncode == dispatch_status
    if dispatch_status:
        assert "::warning::" in result.stdout and "source_run_id=420" in result.stdout
    else:
        assert "::warning::" not in result.stdout


def test_private_draft_access_is_scoped_to_protected_preservation_job() -> None:
    workflow = (ROOT / ".github/workflows/preserve-retained-package.yaml").read_text()
    defaults, job = workflow.split("jobs:\n", 1)
    assert "permissions:\n  contents: read" in defaults
    assert "github.ref == 'refs/heads/main'" in job
    assert "environment: legalforecastbench-official-eval-fan-in" in job
    assert "      contents: write\n      id-token: write" in job
    assert "persist-credentials: false" in job
    download, publication = job.split(
        "      - name: Assume protected storage role after validation", 1
    )
    assert "GH_TOKEN: ${{ github.token }}" in download
    assert "GH_TOKEN" not in publication
    assert "--sha256" in download and "--source-run-id" in download
    assert "LFB_GITHUB_FAN_IN_ROLE_ARN" in publication
    assert "--upload-only" in publication


def test_every_result_producing_workflow_triggers_an_archive() -> None:
    triggers = WORKFLOW.split("  workflow_run:\n", 1)[1].split("types:", 1)[0]
    for path in (
        "run-benchmark.yaml",
        "recover-benchmark.yaml",
        "fan-in-publish.yaml",
        "score-terminal-release.yaml",
        "prepare-jev-summaries.yaml",
    ):
        source = (ROOT / ".github/workflows" / path).read_text()
        name = source.split("\n", 1)[0].removeprefix("name: ")
        if path in {
            "run-benchmark.yaml",
            "prepare-jev-summaries.yaml",
            "recover-benchmark.yaml",
        }:
            assert "uses: ./.github/actions/upload-private-artifact" in source
        else:
            assert "actions/upload-artifact@" in source
        assert f"      - {name}\n" in triggers
    assert "types: [completed]" in WORKFLOW
    # Per-source-run groups: a shared group would replace pending archives.
    assert "group: archive-github-artifacts-${{ github.event.workflow_run.id" in (
        WORKFLOW
    )
    assert (
        "github.event.workflow_run.head_repository.full_name == github.repository"
        in WORKFLOW
    )
    assert (
        "SOURCE_RUN_ID: ${{ github.event.workflow_run.id || inputs.source_run_id }}"
        in WORKFLOW
    )
    assert WORKFLOW.count('${SOURCE_RUN_ID:+--source-run-id "$SOURCE_RUN_ID"}') == 2


def test_artifact_archive_is_protected_and_provider_free() -> None:
    workflow = WORKFLOW
    assert "  workflow_dispatch:\n" in workflow
    assert "  schedule:" not in workflow
    assert "  push:" not in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "environment: legalforecastbench-official-eval-fan-in" in workflow
    assert "persist-credentials: false" in workflow
    assert "LFB_GITHUB_FAN_IN_ROLE_ARN" in workflow
    assert "actions: read" in workflow
    assert "contents: read" in workflow
    assert "id-token: write" in workflow
    assert "secrets." not in workflow
    assert '--repository "$SOURCE_REPOSITORY"' in workflow
    assert "SOURCE_REPOSITORY: ${{ github.repository }}" in workflow
    assert '--bucket "$LFB_RESULTS_BUCKET"' in workflow
    assert (
        workflow.count("uv run --no-sync python -m legalforecast.artifact_archive") == 2
    )
    assert workflow.index("uv sync --locked") < workflow.index("--download-only")
    assert "role-duration-seconds: 3600" in workflow
    assert "timeout-minutes: 210" in workflow
    assert "timeout-minutes: 150" in workflow
    assert "timeout-minutes: 45" in workflow
    assert workflow.index("--download-only") < workflow.index(
        "configure-aws-credentials@"
    )
    assert workflow.index("configure-aws-credentials@") < workflow.index(
        "--upload-only"
    )
    assert "steps.download.outcome == 'failure'" in workflow
    assert "if: ${{ always() }}" in workflow

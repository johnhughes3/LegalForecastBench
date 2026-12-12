"""Static checks for the protected, scoreless Claude Code workflow lane."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/run-benchmark.yaml").read_text(encoding="utf-8")


def _job(name: str, next_name: str | None = None) -> str:
    start = WORKFLOW.index(f"  {name}:")
    end = (
        WORKFLOW.index(f"  {next_name}:", start)
        if next_name is not None
        else len(WORKFLOW)
    )
    return WORKFLOW[start:end]


def test_terminal_job_reuses_locked_inputs_and_gates_native_matrix() -> None:
    terminal = _job("run-terminal", "run-openai")
    assert "inputs.execution_mode == 'claude-code-terminal'" in terminal
    assert "needs.prepare-inputs.outputs.locked_inputs_artifact_id" in terminal
    assert "run-manifest.json" in terminal
    assert "forecast-release.json" in terminal
    assert "model-registry.json" in terminal
    assert "paid_gateway_descriptor" in terminal
    assert "legalforecast multiharness release-execute" in terminal
    assert "--auth-profile published-api-key" in terminal
    assert "--paid-config /tmp/lfb-terminal-paid/paid-gateway.json" in terminal
    assert '--gateway-image "${LFB_GATEWAY_IMAGE}"' in terminal
    assert "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}" in terminal
    assert "Preserve locked scoreless package inputs" in terminal
    assert "input_root=/tmp/lfb-terminal-paid/handoff/inputs" in terminal
    assert terminal.index("import stage_terminal_release_run") < terminal.index(
        "Issue protected paid gateway descriptor"
    )
    assert "stage_terminal_release_run(" in terminal
    assert "always() && steps.handoff.outcome != 'success'" in terminal
    assert "stage_terminal_accounting(" in terminal
    assert "always() && steps.accounting.outcome == 'success'" in terminal
    assert "steps.accounting.outputs.recovered == 'true'" in terminal
    assert "name: official-terminal-accounting-" in terminal
    assert "path: /tmp/lfb-terminal-paid/accounting" in terminal
    assert "path: /tmp/lfb-terminal-paid/release" not in terminal
    upload = terminal.split(
        "      - name: Upload outcome-blinded terminal forecast package", 1
    )[1]
    assert "always() && steps.handoff.outcome == 'success'" in upload
    assert "path: /tmp/lfb-terminal-paid/handoff" in upload
    assert "/tmp/lfb-terminal-paid/release" not in upload
    assert "if-no-files-found: error" in upload
    assert (
        "official-terminal-forecast-results-${{ github.run_id }}-attempt-" in terminal
    )
    assert "if: ${{ always() }}" in terminal
    assert "labels" not in terminal.lower()
    assert "--labels" not in terminal

    for name, next_name in (
        ("run-openai", "run-anthropic"),
        ("run-anthropic", "run-gemini"),
        ("run-gemini", "run-gateway"),
        ("run-gateway", None),
    ):
        job = _job(name, next_name)
        assert "inputs.execution_mode == 'native'" in job

    persist = _job("persist-forecast-results")
    assert "inputs.execution_mode == 'native'" in persist


def test_terminal_workflow_keeps_labels_out_of_forecast_inputs() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    terminal = _job("run-terminal", "run-openai")
    assert "labels" not in prepare.lower()
    assert "labels_release_uri" not in WORKFLOW
    assert "labels" not in terminal.lower()
    assert "actions/download-artifact@" in terminal
    assert terminal.count("uses: ./.github/actions/upload-private-artifact") == 3
    assert "name: terminal-failure-" in terminal
    assert "actions/upload-artifact@" not in terminal
    assert "legalforecast.private_artifacts.transfer restore" in terminal


def test_terminal_workflow_builds_and_verifies_local_pinned_images() -> None:
    terminal = _job("run-terminal", "run-openai")
    assert (
        "docker build --pull=false -f infra/claude-code-runtime/Containerfile"
        in terminal
    )
    assert (
        "docker build --pull=false -f infra/model-gateway-runtime/Containerfile"
        in terminal
    )
    assert terminal.count("=~ ^sha256:[0-9a-f]{64}$") == 3
    assert 'LFB_PROTECTED_TERMINAL_RELEASE: "1"' in terminal
    assert "id-token: write" in terminal


def test_case_selector_is_quoted_and_supported_in_each_execution_mode() -> None:
    import os
    import subprocess
    import textwrap

    terminal = _job("run-terminal", "run-openai")
    assert "TERMINAL_CASE_ID: ${{ inputs.terminal_case_id }}" not in terminal
    assert (
        ".terminal_case_id == $selected" in terminal
        and "/tmp/lfb-terminal-inputs/resume-dispatch.json" in terminal
    )
    assert 'case_args+=(--case-id "${TERMINAL_CASE_ID}")' in terminal
    assert 'release-execute "${case_args[@]}"' in terminal
    prepare = _job("prepare-inputs", "run-terminal")
    start = prepare.index('          case "${EXECUTION_MODE}" in')
    end = prepare.index("          esac", start) + len("          esac")
    guard = textwrap.dedent(prepare[start:end])
    for mode in ("native", "claude-code-terminal", "hermes-agent", "openclaw"):
        result = subprocess.run(
            ["bash", "-c", guard],
            env={
                **os.environ,
                "EXECUTION_MODE": mode,
                "MODEL_KEY": "anthropic:model",
                "TERMINAL_CASE_ID": "case-001",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_hermes_uses_existing_protected_lane_and_exact_runtime() -> None:
    terminal = _job("run-terminal", "run-openai")
    assert "inputs.execution_mode == 'hermes-agent'" in terminal
    assert "environment: legalforecastbench-official-eval" in terminal
    assert "f97608f178d1ffeca59860195ab7da295f7c8e5f" in terminal
    assert (
        "uv sync --project hermes-runtime --locked --python 3.13.15 --extra anthropic"
        in terminal
    )
    assert "infra/task-worker-runtime/Containerfile" in terminal
    assert (
        '--harness hermes-agent --hermes-checkout "${GITHUB_WORKSPACE}/hermes-runtime"'
        in terminal
    )
    assert terminal.index("Install locked Hermes Anthropic runtime") < terminal.index(
        "Configure shared provider spend authority access"
    )
    assert terminal.index("Issue protected paid gateway descriptor") < terminal.index(
        "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}"
    )

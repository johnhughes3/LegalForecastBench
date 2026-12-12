from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/prepare-jev-summaries.yaml").read_text(
    encoding="utf-8"
)


def test_jev_workflow_is_manual_bounded_and_uses_the_protected_environment() -> None:
    assert WORKFLOW.startswith("name: Prepare Jev Summaries\n")
    assert "workflow_dispatch:" in WORKFLOW
    assert "push:" not in WORKFLOW
    assert "pull_request:" not in WORKFLOW
    assert "timeout-minutes: 360" in WORKFLOW
    assert "environment: legalforecastbench-official-eval" in WORKFLOW
    assert "permissions:\n  actions: read\n  contents: read" in WORKFLOW
    preparation = WORKFLOW.split("  prepare:\n", 1)[1]
    assert "id-token: write" in preparation
    assert preparation.count("role-to-assume:") == 1
    assert "role-to-assume: ${{ vars.LFB_GITHUB_PACKET_READ_ROLE_ARN }}" in preparation
    assert "inline-session-policy:" in preparation
    assert '"Action":"kms:Decrypt"' in preparation
    assert "LFB_GITHUB_FAN_IN_ROLE_ARN" not in preparation
    assert "PROVIDER_AUTHORITY_TABLE" not in preparation
    assert (
        "unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN" in preparation
    )
    assert (
        "unset ACTIONS_ID_TOKEN_REQUEST_URL ACTIONS_ID_TOKEN_REQUEST_TOKEN"
        in preparation
    )
    assert "environment: legalforecastbench-official-eval-fan-in" in WORKFLOW
    assert "run: uv sync --locked" in WORKFLOW


def test_jev_workflow_requires_exact_cross_run_artifact_identity() -> None:
    for input_name in (
        "source_run_id:",
        "locked_inputs_artifact_id:",
        "prior_summary_run_id:",
        "prior_summary_artifact_id:",
    ):
        assert input_name in WORKFLOW
    assert (
        "uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
        in WORKFLOW
    )
    assert "SOURCE_RUN_ID: ${{ inputs.source_run_id }}" in WORKFLOW
    assert "INPUT_ARTIFACT_ID: ${{ inputs.locked_inputs_artifact_id }}" in WORKFLOW
    assert "PRIOR_RUN_ID: ${{ inputs.prior_summary_run_id }}" in WORKFLOW
    assert "PRIOR_ARTIFACT_ID: ${{ inputs.prior_summary_artifact_id }}" in WORKFLOW
    assert '--repository "${GITHUB_REPOSITORY}" --run-id "${SOURCE_RUN_ID}"' in WORKFLOW
    assert '--artifact-id "${INPUT_ARTIFACT_ID}"' in WORKFLOW
    assert '--repository "${GITHUB_REPOSITORY}" --run-id "${PRIOR_RUN_ID}"' in WORKFLOW
    assert '--artifact-id "${PRIOR_ARTIFACT_ID}"' in WORKFLOW


def test_jev_workflow_checks_origin_main_and_allowlisted_locked_inputs() -> None:
    assert "ref: main" in WORKFLOW
    assert "persist-credentials: false" in WORKFLOW
    assert "git rev-parse origin/main" in WORKFLOW
    assert 'test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)"' in WORKFLOW
    assert "mv -f /tmp/lfb-jev-restored/inputs /tmp/lfb-jev-inputs" in WORKFLOW
    assert "/tmp/lfb-jev-inputs/run-manifest.json" in WORKFLOW
    assert "/tmp/lfb-jev-inputs/forecast-release.json" in WORKFLOW
    assert "/tmp/lfb-jev-inputs/artifacts" in WORKFLOW
    assert '"expected-cells.json"' in WORKFLOW
    assert '"resume-dispatch.json"' in WORKFLOW
    assert "transcript" not in WORKFLOW.lower()
    assert "labels-release" not in WORKFLOW.lower()


def test_jev_workflow_runs_the_release_bound_prepare_and_registry_commands() -> None:
    assert "--manifest /tmp/lfb-jev-inputs/run-manifest.json" in WORKFLOW
    assert "--forecast /tmp/lfb-jev-inputs/forecast-release.json" in WORKFLOW
    assert "--artifact-root /tmp/lfb-jev-inputs/artifacts" in WORKFLOW
    assert '--summary-registry "$SUMMARY_REGISTRY"' in WORKFLOW
    assert WORKFLOW.count('--summary-model "$SUMMARY_MODEL"') == 2
    assert '--provider "$JEV_PROVIDER"' in WORKFLOW
    assert "--cache /tmp/lfb-jev-summary/jev-summaries.json" in WORKFLOW
    assert "--ledger /tmp/lfb-jev-summary/summary-spend.sqlite3" in WORKFLOW
    assert '--ceiling-microusd "$CEILING"' in WORKFLOW
    assert "retry_ambiguous_attempt_id:" in WORKFLOW
    assert (
        "RETRY_AMBIGUOUS_ATTEMPT_ID: ${{ inputs.retry_ambiguous_attempt_id }}"
        in WORKFLOW
    )
    assert (
        'recovery_args+=(--retry-ambiguous-attempt-id "$RETRY_AMBIGUOUS_ATTEMPT_ID")'
        in WORKFLOW
    )
    assert "uv run legalforecast jev registry" in WORKFLOW
    assert '--predictor "$PREDICTOR"' in WORKFLOW
    assert '--reasoning-effort "$PREDICTOR_REASONING"' in WORKFLOW
    assert "--output /tmp/lfb-jev-summary/model-registry.json" in WORKFLOW


def test_luna_forecast_cell_receives_the_bound_summary_cache() -> None:
    workflow = (ROOT / ".github/workflows/run-benchmark.yaml").read_text()
    start = workflow.index("      - name: Execute exact OpenAI forecast cell")
    end = workflow.index("      - name:", start + 10)
    step = workflow[start:end]
    assert "--jev-summaries /tmp/lfb-forecast-inputs/jev-summaries.json" in step
    assert '"${unit_args[@]}" "${jev_args[@]}" --repeat-index' in step


def test_jev_workflow_resumes_both_cache_and_sqlite_ledger() -> None:
    assert "/tmp/lfb-jev-prior/jev-summaries.json" in WORKFLOW
    assert "/tmp/lfb-jev-prior/summary-spend.sqlite3" in WORKFLOW
    assert "cp -f /tmp/lfb-jev-prior/jev-summaries.json" in WORKFLOW
    assert "cp -f /tmp/lfb-jev-prior/summary-spend.sqlite3" in WORKFLOW
    assert 'if [[ -n "${PRIOR_ARTIFACT_ID}" ]]; then' in WORKFLOW
    assert "mv -f /tmp/lfb-jev-restored/prior /tmp/lfb-jev-prior" in WORKFLOW


def test_jev_workflow_restores_the_latest_prior_attempt_without_repolling() -> None:
    assert "gh api --paginate --slurp" in WORKFLOW
    assert "actions/runs/${CURRENT_RUN_ID}/artifacts?per_page=100" in WORKFLOW
    assert "jev-summary-cache-{re.escape(run_id)}-attempt-" in WORKFLOW
    assert "attempt >= int(current_attempt)" in WORKFLOW
    assert (
        "gh api --allow-escape-sequences \\\n"
        '            "/repos/${GITHUB_REPOSITORY}/actions/artifacts/${ARTIFACT_ID}/zip"'
        in WORKFLOW
    )
    assert '> "${archive}"' in WORKFLOW
    assert "actions/artifacts/${ARTIFACT_ID}/zip" in WORKFLOW
    assert "steps.discover-automatic-resume.outputs.found == 'true'" in WORKFLOW
    assert "set(names) != allowed" in WORKFLOW
    assert "steps.discover-automatic-resume.outputs.attempt" in WORKFLOW
    assert 'name=os.environ["EXPECTED_CACHE"]' in WORKFLOW
    assert "allow_legacy=False" in WORKFLOW


def test_jev_workflow_uploads_resume_state_always_and_registry_only_on_success() -> (
    None
):
    assert "if: ${{ always() }}" in WORKFLOW
    assert "id: checkpoint-summary-ledger" in WORKFLOW
    assert "PRAGMA wal_checkpoint(TRUNCATE)" in WORKFLOW
    assert "int(result[0]) != 0" in WORKFLOW
    assert "steps.checkpoint-summary-ledger.outcome == 'success'" in WORKFLOW
    assert WORKFLOW.count("retention-days: 90") == 3
    cache_upload = WORKFLOW.index("name: jev-summary-cache-")
    registry_upload = WORKFLOW.index("name: jev-model-registry-")
    assert WORKFLOW.rfind("if: ${{ always() }}", 0, cache_upload) != -1
    assert WORKFLOW.rfind("if: ${{ success() }}", 0, registry_upload) != -1
    assert "/tmp/lfb-jev-summary/jev-summaries.json" in WORKFLOW[cache_upload:]
    assert "/tmp/lfb-jev-summary/summary-spend.sqlite3" in WORKFLOW[cache_upload:]
    assert "/tmp/lfb-jev-summary/model-registry.json" in WORKFLOW[registry_upload:]


def test_jev_workflow_scopes_credentials_to_selected_summarizer() -> None:
    step = WORKFLOW[
        WORKFLOW.index(
            "- name: Prepare release-bound document summaries"
        ) : WORKFLOW.index("- name: Verify complete prior cache")
    ]
    assert (
        "OPENAI_API_KEY: ${{ inputs.summary_model == 'luna' "
        "&& secrets.OPENAI_API_KEY || '' }}" in step
    )
    assert (
        "AI_GATEWAY_API_KEY: ${{ inputs.summary_model == 'grok' "
        "&& secrets.AI_GATEWAY_API_KEY || '' }}" in step
    )
    assert WORKFLOW.count("secrets.OPENAI_API_KEY") == 1
    assert WORKFLOW.count("secrets.AI_GATEWAY_API_KEY") == 1
    assert "ANTHROPIC_API_KEY" not in WORKFLOW
    assert "GEMINI_API_KEY" not in WORKFLOW
    assert "inputs.summary_registry_path || inputs.luna_registry_path" in WORKFLOW
    assert '"spacexai/grok-4.6" if os.environ["SUMMARY_MODEL"] == "grok"' in WORKFLOW


def test_checkpointed_wal_ledger_survives_main_file_only_upload(tmp_path: Path) -> None:
    database = tmp_path / "summary-spend.sqlite3"
    ready = tmp_path / "writer-ready"
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sqlite3
import sys
from pathlib import Path

connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('CREATE TABLE committed (value TEXT NOT NULL)')
connection.execute("INSERT INTO committed VALUES ('survives')")
Path(sys.argv[2]).write_text('ready', encoding='utf-8')
signal = __import__('signal')
signal.pause()
""",
            str(database),
            str(ready),
        ],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and writer.poll() is None:
            if time.monotonic() >= deadline:
                raise AssertionError("WAL writer did not commit its test row")
            time.sleep(0.01)
        if not ready.exists():
            raise AssertionError(f"WAL writer exited unexpectedly: {writer.returncode}")

        before_checkpoint = tmp_path / "before-checkpoint.sqlite3"
        shutil.copy2(database, before_checkpoint)
        with sqlite3.connect(before_checkpoint) as connection:
            assert (
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'committed'"
                ).fetchone()
                is None
            )

        writer.terminate()
        writer.wait(timeout=5.0)

        with sqlite3.connect(
            database, isolation_level=None, timeout=30.0
        ) as connection:
            result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert result is not None
        assert result[0] == 0

        uploaded = tmp_path / "uploaded.sqlite3"
        shutil.copy2(database, uploaded)
        with sqlite3.connect(uploaded) as connection:
            assert connection.execute("SELECT value FROM committed").fetchone() == (
                "survives",
            )
    finally:
        if writer.poll() is None:
            writer.kill()
            writer.wait(timeout=5.0)


def test_anthropic_forecast_cell_receives_the_bound_summary_cache() -> None:
    workflow = (ROOT / ".github/workflows/run-benchmark.yaml").read_text()
    start = workflow.index("  run-anthropic:")
    end = workflow.index("  run-gemini:", start)
    assert (
        "--jev-summaries /tmp/lfb-forecast-inputs/jev-summaries.json"
        in workflow[start:end]
    )
    assert '"${unit_args[@]}" "${jev_args[@]}" --repeat-index' in workflow[start:end]


def test_interrupted_retry_checks_terminal_source_before_provider_preparation() -> None:
    restore = WORKFLOW.split("  restore-inputs:\n", 1)[1].split("  prepare:\n", 1)[0]
    assert "retry_interrupted_attempt_id:" in WORKFLOW
    assert "require_terminal_summary_source(metadata, run_id)" in restore
    assert "PRIOR_ARTIFACT_ID" in restore and "PRIOR_RUN_ID" in restore
    assert "AI_GATEWAY_API_KEY" not in restore
    assert "OPENAI_API_KEY" not in restore
    assert '--retry-interrupted-attempt-id "$RETRY_INTERRUPTED_ATTEMPT_ID"' in WORKFLOW
    assert '--interrupted-source-run-id "$INTERRUPTED_SOURCE_RUN_ID"' in WORKFLOW


def test_interrupted_source_accepts_only_exact_unsuccessful_terminal_workflow() -> None:
    from legalforecast.jev.interrupted_source import require_terminal_summary_source

    metadata: dict[str, object] = {
        "id": 42,
        "path": ".github/workflows/prepare-jev-summaries.yaml",
        "status": "completed",
        "conclusion": "cancelled",
    }
    require_terminal_summary_source(metadata, 42)
    for changes in [
        {"id": 43},
        {"id": True},
        {"status": "in_progress"},
        {"status": "queued"},
        {"conclusion": "success"},
        {"path": ".github/workflows/run-benchmark.yaml"},
    ]:
        try:
            require_terminal_summary_source(metadata | changes, 42)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted mismatched or live source: {changes}")


def test_failed_summary_exposes_only_one_valid_unresolved_reference(
    tmp_path: Path,
) -> None:
    from legalforecast.jev.interrupted_source import retry_notice

    assert "retry_notice(" in WORKFLOW
    ledger = tmp_path / "checkpoint.sqlite3"
    private = "PRIVATE_API_KEY=CANARY33"
    assert retry_notice(ledger) is None
    assert not ledger.exists()
    with sqlite3.connect(ledger) as db:
        db.executescript("""
        CREATE TABLE provider_attempts(
            account, stage, logical_call_key, attempt_ordinal, attempt_id, status, raw
        );
        CREATE TABLE provider_failure_events(attempt_id);
        """)

        def add(logical: str, ordinal: int, ident: str, status: str) -> None:
            db.execute(
                "INSERT INTO provider_attempts VALUES "
                "('jev-summaries', 'document_summary', ?, ?, ?, ?, ?)",
                (logical, ordinal, ident, status, private),
            )
            db.commit()

        add("first", 1, "a" * 64, "ambiguous")
        assert retry_notice(ledger) is None
        db.execute("INSERT INTO provider_failure_events VALUES (?)", ("a" * 64,))
        db.commit()
        assert (
            retry_notice(ledger) == "Unresolved summary attempt (ambiguous) " + "a" * 64
        )
        add("first", 2, "b" * 64, "settled")
        assert retry_notice(ledger) is None
        add("second", 1, "c" * 64, "reserved")
        assert (
            retry_notice(ledger) == "Unresolved summary attempt (reserved) " + "c" * 64
        )
        add("third", 1, private, "reserved")
        assert retry_notice(ledger) is None
        add("second", 2, "d" * 64, "ambiguous")
        assert retry_notice(ledger) is None
        db.execute("DROP TABLE provider_attempts")
        db.commit()
        assert retry_notice(ledger) is None

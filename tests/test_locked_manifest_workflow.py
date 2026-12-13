from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from zipfile import ZipFile

from legalforecast.release import ForecastRelease, issue_synthetic_release

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/run-benchmark.yaml"
RESTORE_HELPER = ROOT / ".github/scripts/restore-forecast-state.py"
LEGACY_WORKFLOW_PATH = ROOT / ".github/workflows/run-benchmark-manifest.yaml"
WORKFLOW = WORKFLOW_PATH.read_text(encoding="utf-8")


def test_workflow_loads_serialized_release_through_json_validation(
    tmp_path: Path,
) -> None:
    issue_synthetic_release(tmp_path / "release")
    release_path = tmp_path / "release" / "forecast-release.json"
    expressions = re.findall(
        r"^          (?:release|forecast) = (ForecastRelease\..+)$",
        WORKFLOW,
        re.MULTILINE,
    )
    assert len(expressions) == 2
    for expression in expressions:
        # Run the actual workflow expressions over an issued JSON artifact.
        def path_loader(_: object) -> Path:
            return release_path

        loaded = eval(
            compile(ast.parse(expression, mode="eval"), "workflow-loader", "eval"),
            {
                "ForecastRelease": ForecastRelease,
                "release_path": release_path,
                "Path": path_loader,
                "json": json,
            },
        )
        assert isinstance(loaded, ForecastRelease)
        assert len(loaded.cases) == 3
        assert len(loaded.prediction_units) == 3


def test_concurrency_group_remains_bounded_for_long_release_locators() -> None:
    section = WORKFLOW.split("\nconcurrency:\n", 1)[1].split("\njobs:", 1)[0]
    group = re.search(r"^  group: (.+)$", section, re.MULTILINE)
    assert group is not None
    assert group.group(1) == "official-benchmark-${{ inputs.model_key }}"
    assert 0 < len(group.group(1)) < 400
    assert "cancel-in-progress: false" in section


def _job(name: str, next_name: str | None = None) -> str:
    start = WORKFLOW.index(f"  {name}:")
    end = WORKFLOW.index(f"  {next_name}:", start) if next_name else len(WORKFLOW)
    return WORKFLOW[start:end]


def test_one_canonical_workflow_uses_locked_outcome_blinded_inputs() -> None:
    assert WORKFLOW_PATH.is_file()
    assert not LEGACY_WORKFLOW_PATH.exists()
    for input_name in (
        "manifest_uri:",
        "forecast_release_uri:",
        "artifact_root_uri:",
        "model_registry_uri:",
        "jev_summaries_uri:",
        "model_key:",
        "ceiling_microusd:",
        "repeat_count:",
    ):
        assert f"      {input_name}" in WORKFLOW
    assert "labels_release_uri" not in WORKFLOW
    assert "run_input_manifest_uri:" not in WORKFLOW
    assert "labels_uri:" not in WORKFLOW
    assert "run-benchmark-manifest.yaml" not in WORKFLOW


def test_prepare_materializes_only_forecast_release_declared_artifacts() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    assert "environment: legalforecastbench-official-eval-prepare-inputs" in prepare
    assert "LFB_GITHUB_PREPARE_INPUTS_ROLE_ARN" in prepare
    assert "LFB_AWS_REGION" in prepare
    assert "LFB_RESULTS_BUCKET" in prepare
    assert "ForecastRelease.model_validate" in prepare
    assert "declared: dict[str, tuple[str, int]]" in prepare
    assert "load_forecast_execution" in prepare
    assert "actual != set(declared)" in prepare
    assert "uv run --with boto3 python" in prepare
    assert "from concurrent.futures import ThreadPoolExecutor" in prepare
    assert "s3_client.get_object(Bucket=bucket, Key=key)" in prepare
    assert "ThreadPoolExecutor(max_workers=min(16, len(items)))" in prepare
    assert "labels" not in prepare.lower()
    assert "Build dynamic logical-cell matrices" in prepare
    assert "model_registry" in prepare
    assert '"cell_id"' in prepare
    assert '"unit_id"' in prepare
    assert '"repeat_index"' in prepare
    assert '"ablation"' in prepare


def prepare_inline_script() -> str:
    prepare = _job("prepare-inputs", "run-openai")
    marker = "          uv run --with boto3 python - <<'PY'\n"
    body_start = prepare.index(marker) + len(marker)
    body_end = prepare.index("          PY\n", body_start)
    return textwrap.dedent(prepare[body_start:body_end])


def test_prepare_exports_real_provider_matrices_from_registry_and_release() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    for provider in ("openai", "anthropic", "gemini", "gateway"):
        assert (
            f"{provider}_matrix: ${{{{ steps.matrix.outputs.{provider}_matrix }}}}"
            in prepare
        )
        assert (
            f"{provider}_count: ${{{{ steps.matrix.outputs.{provider}_count }}}}"
            in prepare
        )
    assert 'print(f"{provider}_matrix=' in prepare
    assert (
        "matrix: ${{ fromJSON(needs.prepare-inputs.outputs.openai_matrix) }}"
        in WORKFLOW
    )
    assert (
        "matrix: ${{ fromJSON(needs.prepare-inputs.outputs.anthropic_matrix) }}"
        in WORKFLOW
    )
    assert (
        "matrix: ${{ fromJSON(needs.prepare-inputs.outputs.gemini_matrix) }}"
        in WORKFLOW
    )
    assert "cell: [run]" not in WORKFLOW
    assert "model_key" in prepare
    assert "prediction_units" in prepare
    assert "derive_cell_id" in prepare
    assert "derive_run_identity_sha256" in prepare
    assert "validate_executable_packets" in prepare
    assert "earliest_eligible_decision_date" not in prepare
    assert prepare.index("validate_executable_packets(") < prepare.index(
        "run_identity_sha256 = derive_run_identity_sha256("
    )


def test_provider_jobs_are_secret_isolated_and_outcome_blinded() -> None:
    jobs = {
        "openai": _job("run-openai", "run-anthropic"),
        "anthropic": _job("run-anthropic", "run-gemini"),
        "gemini": _job("run-gemini", "run-gateway"),
        "vercel_ai_gateway": _job("run-gateway"),
    }
    secrets = {
        "openai": "secrets.OPENAI_API_KEY",
        "anthropic": "secrets.ANTHROPIC_API_KEY",
        "gemini": "secrets.GEMINI_API_KEY",
        "vercel_ai_gateway": "secrets.AI_GATEWAY_API_KEY",
    }
    forbidden_secrets = {
        "openai": (
            "secrets.ANTHROPIC_API_KEY",
            "secrets.GEMINI_API_KEY",
            "secrets.AI_GATEWAY_API_KEY",
        ),
        "anthropic": (
            "secrets.OPENAI_API_KEY",
            "secrets.GEMINI_API_KEY",
            "secrets.AI_GATEWAY_API_KEY",
        ),
        "gemini": (
            "secrets.OPENAI_API_KEY",
            "secrets.ANTHROPIC_API_KEY",
            "secrets.AI_GATEWAY_API_KEY",
        ),
        "vercel_ai_gateway": (
            "secrets.OPENAI_API_KEY",
            "secrets.ANTHROPIC_API_KEY",
            "secrets.GEMINI_API_KEY",
        ),
    }
    for provider, job in jobs.items():
        assert job.count(secrets[provider]) == 1
        assert all(secret not in job for secret in forbidden_secrets[provider])
        assert "labels_release_uri" not in job
        assert "LABELS" not in job
        assert "--labels" not in job
        assert "--approval-reference" not in job
        assert "GITHUB_EVENT_PATH" not in job
        assert "cell_id" in job
        assert "unit_id" in job
        assert "repeat_index" in job
        assert "ablation" in job
        assert "if: ${{ always() }}" in job
        assert "ledger.sqlite3" in job
        assert "receipts" in job
        assert "if-no-files-found: error" in job
        assert "actions: read" in job
        assert "id-token: write" in job
        assert "PROVIDER_AUTHORITY_TABLE" in job
        assert (
            "max-parallel: ${{ fromJSON(needs.prepare-inputs.outputs.max_parallel) }}"
            in job
        )


def test_provider_role_session_names_fit_sts_limit_with_long_cell_slug() -> None:
    long_cell_id_slug = "c" * 64
    assert len(long_cell_id_slug) == 64
    rendered_run_id = "9" * 20
    rendered_job_index = "31"
    for name, next_name in (
        ("run-openai", "run-anthropic"),
        ("run-anthropic", "run-gemini"),
        ("run-gemini", "run-gateway"),
        ("run-gateway", None),
    ):
        job = _job(name, next_name)
        match = re.search(r"^          role-session-name: (.+)$", job, re.MULTILINE)
        assert match is not None
        session_name = (
            match.group(1)
            .replace("${{ github.run_id }}", rendered_run_id)
            .replace("${{ strategy.job-index }}", rendered_job_index)
            .replace("${{ matrix.cell_id_slug }}", long_cell_id_slug)
        )
        assert len(session_name) <= 64
        assert "matrix.cell_id_slug" not in match.group(1)


def test_provider_jobs_execute_one_exact_cell_and_do_not_score() -> None:
    for name, next_name in (
        ("run-openai", "run-anthropic"),
        ("run-anthropic", "run-gemini"),
        ("run-gemini", "run-gateway"),
        ("run-gateway", None),
    ):
        job = _job(name, next_name)
        assert '--cell-id "${CELL_ID}"' in job
        assert '--unit-id "${UNIT_ID}"' in job
        assert '--repeat-index "${REPEAT_INDEX}"' in job
        assert '--ablation "${ABLATION}"' in job
        assert "score" not in job.lower()
        assert "report" not in job.lower()
    assert "score-and-report:" not in WORKFLOW
    assert "legalforecast score" not in WORKFLOW
    assert "legalforecast report" not in WORKFLOW


def test_google_document_tools_build_before_the_forecast_cell() -> None:
    job = _job("run-gemini", "run-gateway")
    setup_at = job.index("Configure rootless Docker for document tools")
    build_at = job.index("Build isolated document tool image")
    execute_at = job.index("Execute exact Google forecast cell")
    assert setup_at < build_at < execute_at
    assert job.count(".github/scripts/setup-rootless-docker.sh") == 1
    assert job.count("docker build -f infra/tool-runtime/Containerfile") == 1
    assert "LFB_HARVEY_TOOL_IMAGE=${tool_image_id}" in job


def test_jev_gateway_uses_frozen_summaries_and_skips_document_docker() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    gateway = _job("run-gateway")
    assert "from legalforecast.jev.execution import validate_jev_inputs" in prepare
    assert "validate_jev_inputs(" in prepare
    assert (
        'jev_summaries_path = Path("/tmp/lfb-locked-inputs/jev-summaries.json")'
        in prepare
    )
    assert "artifact:*)" in prepare
    assert "actions/artifacts/${artifact_id}/zip" in prepare
    assert 'member_name="$(basename -- "${destination}")"' in prepare
    assert "jev-summaries.json|model-registry.json" in prepare
    assert "gh api --allow-escape-sequences" in prepare
    assert "summary-spend.sqlite3" in prepare
    assert "Install Node.js 24 for Gateway Jev" in gateway
    assert "node-version: 24" in gateway
    assert "corepack prepare pnpm@12.11.2 --activate" in gateway
    assert "pnpm --dir integrations/jev install --frozen-lockfile" in gateway
    assert (
        "if: ${{ matrix.model_key != 'vercel_ai_gateway:typesafe-ai/jev' && "
        "matrix.model_key != 'typesafe:jev-1.13.0' }}" in gateway
    )
    assert (
        "jev_args=(--jev-summaries /tmp/lfb-forecast-inputs/jev-summaries.json)"
        in gateway
    )
    combined = _job("persist-forecast-results")
    assert "/tmp/lfb-forecast-results/jev-summaries.json" in combined


def test_jev_artifact_fetch_selects_the_destination_member(tmp_path: Path) -> None:
    prepare = _job("prepare-inputs", "run-openai")
    start = prepare.index(
        'uv run python - "${archive}" "${destination}" "${member_name}"'
    )
    body_start = prepare.index("\n", start) + 1
    body_end = prepare.index("          JEV_SUMMARIES_PY", body_start)
    extractor = textwrap.dedent(prepare[body_start:body_end])

    summary_archive = tmp_path / "summary.zip"
    with ZipFile(summary_archive, "w") as archive:
        archive.writestr("jev-summaries.json", b"summary-cache")
        archive.writestr("summary-spend.sqlite3", b"ledger")
    summary_destination = tmp_path / "jev-summaries.json"
    subprocess.run(
        [
            sys.executable,
            "-c",
            extractor,
            str(summary_archive),
            str(summary_destination),
            "jev-summaries.json",
        ],
        env={**os.environ, "GITHUB_REPOSITORY": "owner/benchmark"},
        check=True,
    )
    assert summary_destination.read_bytes() == b"summary-cache"

    registry_archive = tmp_path / "registry.zip"
    with ZipFile(registry_archive, "w") as archive:
        archive.writestr("model-registry.json", b"registry")
    registry_destination = tmp_path / "model-registry.json"
    subprocess.run(
        [
            sys.executable,
            "-c",
            extractor,
            str(registry_archive),
            str(registry_destination),
            "model-registry.json",
        ],
        env={**os.environ, "GITHUB_REPOSITORY": "owner/benchmark"},
        check=True,
    )
    assert registry_destination.read_bytes() == b"registry"


def test_source_identity_concurrency_and_budget_gates_are_fail_closed() -> None:
    assert "concurrency:" in WORKFLOW
    assert "inputs.manifest_uri" in WORKFLOW
    assert "inputs.forecast_release_uri" in WORKFLOW
    assert "inputs.ceiling_microusd" in WORKFLOW
    assert "cancel-in-progress: false" in WORKFLOW
    next_jobs = {
        "prepare-inputs": "run-openai",
        "run-openai": "run-anthropic",
        "run-anthropic": "run-gemini",
        "run-gemini": "run-gateway",
        "run-gateway": None,
    }
    for job_name, next_name in next_jobs.items():
        job = _job(job_name, next_name)
        # origin/main must be resolvable here, but not via a separate `git
        # fetch`: persist-credentials: false on the checkout step leaves no
        # token for a later step, so a bare fetch dies with "could not read
        # Username for 'https://github.com'" (legalforecastbench-2x9o).
        # fetch-depth: 0 makes the checkout itself fetch full history and
        # refs, including origin/main, under its own credentials.
        assert "fetch-depth: 0" in job
        assert "persist-credentials: false" in job
        assert "git fetch --no-tags --depth=1 origin main" not in job
        assert "git merge-base --is-ancestor HEAD origin/main" in job
        assert "git rev-parse HEAD" in job
    assert "CEILING_MICROUSD" in _job("prepare-inputs", "run-openai")
    assert '[[ "${CEILING_MICROUSD}" =~ ^[1-9][0-9]*$ ]]' in WORKFLOW
    assert '"max_parallel must be between 1 and 32"' in WORKFLOW
    assert (
        "repeat_count must be exactly 1 until repeated-sampling fan-in is supported"
        in WORKFLOW
    )


def _source_check_script() -> str:
    marker = "      - name: Require an exact main-reachable source revision\n"
    start = WORKFLOW.index(marker)
    body_start = WORKFLOW.index("        run: |\n", start) + len("        run: |\n")
    body_end = WORKFLOW.index("      - name:", body_start)
    return textwrap.dedent(WORKFLOW[body_start:body_end])


def test_source_check_executes_main_ancestry_over_a_git_graph(tmp_path: Path) -> None:
    """Require main ancestry and private transfer support independently."""

    repository = tmp_path / "repository"
    subprocess.run(["git", "init", "--quiet", str(repository)], check=True)

    def git(*args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repository), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    git("config", "user.name", "workflow-test")
    git("config", "user.email", "workflow-test@example.invalid")
    (repository / "history.txt").write_text("root\n", encoding="utf-8")
    git("add", "history.txt")
    git("commit", "--quiet", "-m", "root")
    root = git("rev-parse", "HEAD")
    git("branch", "--move", "main")

    action = Path(".github/actions/upload-private-artifact/action.yml")
    (repository / action).parent.mkdir(parents=True)
    (repository / action).write_text("name: private transfer fixture\n")
    git("add", str(action))
    git("commit", "--quiet", "-m", "private uploader only")
    uploader_only = git("rev-parse", "HEAD")
    scripts = repository / ".github/scripts"
    scripts.mkdir()
    for selector in ("forecast-case.jq", "forecast-unit.jq"):
        (scripts / selector).write_text("# private selector fixture\n")
    git("add", ".github/scripts")
    (repository / "history.txt").write_text("past\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "past main commit")
    old = git("rev-parse", "HEAD")
    restore = scripts / "restore-forecast-state.py"
    current_restore = "# verify paid cells before scheduling\n"
    restore.write_text(current_restore)
    git("add", ".github/scripts")
    git("commit", "--quiet", "-m", "restore script alone")
    missing_reader = git("rev-parse", "HEAD")
    reader = repository / "legalforecast/runner/recovery_checkpoints.py"
    reader.parent.mkdir(parents=True)
    reader.write_text("# read protected result\n")
    restore.write_text("# legacy restore\n")
    git("add", "legalforecast")
    git("commit", "--quiet", "-am", "protected reader with legacy caller")
    old_caller = git("rev-parse", "HEAD")
    restore.write_text(current_restore)
    git("commit", "--quiet", "-am", "verify exact cells")
    past = git("rev-parse", "HEAD")
    (repository / "history.txt").write_text("current\n", encoding="utf-8")
    git("commit", "--quiet", "-am", "current main commit")
    main = git("rev-parse", "HEAD")

    git("checkout", "--quiet", "--detach", past)
    (repository / "unmerged.txt").write_text("unmerged\n", encoding="utf-8")
    git("add", "unmerged.txt")
    git("commit", "--quiet", "-m", "unmerged branch commit")
    unmerged = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", main)

    script = _source_check_script()

    def run_source_check(
        head: str, *, archived: bool = False
    ) -> subprocess.CompletedProcess[str]:
        git("checkout", "--quiet", "--detach", head)
        return subprocess.run(
            ["bash", "-c", script],
            cwd=repository,
            env={
                "RELEASE_SHA": head,
                "GITHUB_SHA": main,
                "ARCHIVED_RECOVERY": str(archived).lower(),
            },
            capture_output=True,
            text=True,
        )

    legacy = run_source_check(root)
    assert legacy.returncode != 0
    assert "private artifact transfer support" in legacy.stderr

    incomplete = run_source_check(uploader_only)
    assert incomplete.returncode != 0
    assert "private case selectors" in incomplete.stderr

    valid = run_source_check(old)
    assert valid.returncode == 0, valid.stderr

    for revision in (old, missing_reader, old_caller):
        stale = run_source_check(revision, archived=True)
        assert stale.returncode != 0
        assert "Archived recovery requires" in stale.stderr
    # A protected parent can keep its pinned SHA after an unrelated main commit.
    for revision in (past, main):
        current = run_source_check(revision, archived=True)
        assert current.returncode == 0, current.stderr

    invalid = run_source_check(unmerged)
    assert invalid.returncode != 0


def test_prepare_rejects_repeats_before_any_provider_matrix() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    validate_start = prepare.index("Validate dispatch identity and bounded values")
    matrix_start = prepare.index("Build dynamic logical-cell matrices")
    assert validate_start < matrix_start
    validate = prepare[validate_start:matrix_start]
    matrix = prepare[matrix_start:]
    reject_message = (
        "repeat_count must be exactly 1 until repeated-sampling fan-in is supported"
    )
    assert '[[ "${REPEAT_COUNT}" == "1" ]]' in validate
    assert reject_message in validate
    assert '[[ "${PROVIDER}" == "openai" ]]' not in validate
    assert "if repeat_count != 1:" in matrix
    assert reject_message in matrix
    assert (
        'if [[ "${PROVIDER}" == "openai" ]] && (( REPEAT_COUNT > 1 ))' not in WORKFLOW
    )
    assert "OpenAI repeat samples are not supported" not in WORKFLOW


def test_restore_is_attempt_qualified_and_fail_closed() -> None:
    assert "GITHUB_RUN_ATTEMPT" in WORKFLOW
    assert (
        "locked-run-state-${{ matrix.provider }}-${{ matrix.cell_id_slug }}-"
        "attempt-${{ github.run_attempt }}" in WORKFLOW
    )
    assert "Restore prior completed cell state" in WORKFLOW
    assert "Recover saved managed transcript for provider-free replay" in WORKFLOW
    assert "scripts/recover_managed_transcript.py" in WORKFLOW
    assert (
        "all prior state artifacts were corrupt; refusing a fresh duplicate call"
        in RESTORE_HELPER.read_text(encoding="utf-8")
    )
    assert "gh api --paginate --slurp" in WORKFLOW
    assert "resume_source_run_id" in WORKFLOW
    assert "resume_source_run_attempt" in WORKFLOW
    assert "resume_sources" in WORKFLOW
    assert ".github/scripts/restore-forecast-state.py" in WORKFLOW
    assert "RESUME_SOURCES" in WORKFLOW
    assert "SOURCE_RUN_METADATA_PATH" not in WORKFLOW
    assert (
        "prior state download/API failure; refusing a fresh duplicate call"
        in RESTORE_HELPER.read_text(encoding="utf-8")
    )
    assert "if status != 0:" in WORKFLOW
    assert "CREATE TABLE runs(status TEXT NOT NULL)" in WORKFLOW
    assert "if-no-files-found: error" in WORKFLOW
    # Only the separate archive request can fail without invalidating the run.
    # Never tolerate failures in preparation, execution or result persistence.
    assert WORKFLOW.count("continue-on-error") == 1
    assert "    continue-on-error: true\n" in _job("archive-child", "transfer-key")
    assert "path: /tmp/lfb-run\n" not in WORKFLOW
    assert "/tmp/lfb-run/failure-summary.json" in WORKFLOW


def test_combined_forecast_result_matches_protected_fan_in_contract() -> None:
    combined = _job("persist-forecast-results")
    assert (
        "needs: [prepare-inputs, run-openai, run-anthropic, run-gemini, run-gateway]"
        in combined
    )
    assert (
        "if: ${{ always() && inputs.execution_mode == 'native' && "
        "needs.prepare-inputs.result == 'success' }}"
    ) in combined
    assert (
        "name: official-forecast-results-${{ github.run_id }}-${{ github.run_attempt }}"
        in combined
    )
    assert (
        "name: locked-forecast-inputs-${{ github.run_id }}-attempt-"
        "${{ github.run_attempt }}" in WORKFLOW
    )
    for path in (
        "forecast-run.json",
        "run-manifest.json",
        "forecast-release.json",
        "model-registry.json",
        "run-summary.json",
        "ledger/ledger.sqlite3",
        "receipts",
        "artifacts",
    ):
        assert f"/tmp/lfb-forecast-results/{path}" in combined
    assert "if-no-files-found: error" in combined
    assert "receipts/*.json" in combined or 'glob("*.json")' in combined
    assert "labels" not in combined.lower()
    assert "score" not in combined.lower()
    assert "report" not in combined.lower()


def test_workflow_actions_are_immutable_sha_pins() -> None:
    references = re.findall(
        r"^\s*uses:\s+([^@\s]+)@([^\s#]+)", WORKFLOW, flags=re.MULTILINE
    )
    assert references
    assert all(re.fullmatch(r"[0-9a-f]{40}", revision) for _, revision in references)
    for line in WORKFLOW.splitlines():
        if "uses:" not in line:
            continue
        action = line.split("uses: ", 1)[1].split()[0]
        if action.startswith("./"):
            assert action in {
                "./.github/actions/upload-private-artifact",
                "./.github/workflows/private-transfer-key.yaml",
            }
            continue
        assert "#" in line and re.fullmatch(r"[^@]+@[a-f0-9]{40}", action)


def test_workflow_does_not_fabricate_approval_references() -> None:
    assert "approval-reference" not in WORKFLOW
    assert "workflow-run-" not in WORKFLOW

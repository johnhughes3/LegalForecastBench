from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import textwrap
import urllib.request
import zipfile
from pathlib import Path

import pytest

WORKFLOW_PATH = Path(".github/workflows/fan-in-publish.yaml")
WORKFLOW = WORKFLOW_PATH.read_text(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]


def test_forecast_attempt_accepts_newer_main_workflow_but_rejects_other_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "runtime")
    runtime_sha = git("rev-parse", "HEAD")
    git(
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "workflow repair"
    )
    workflow_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", workflow_sha)
    git("checkout", "-b", "unmerged")
    git("-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "untrusted")
    unmerged_sha = git("rev-parse", "HEAD")
    git("checkout", "--detach", runtime_sha)
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "GITHUB_API_URL": "https://api.example.invalid",
        "GITHUB_REPOSITORY_NAME": "example/benchmark",
        "GITHUB_TOKEN": "synthetic-token",
        "FORECAST_RUN_ID": "123",
        "FORECAST_RUN_ATTEMPT": "1",
        "RELEASE_SHA": runtime_sha,
    }.items():
        monkeypatch.setenv(key, value)
    section = WORKFLOW.split("- name: Validate exact forecast workflow attempt", 1)[1]
    script = textwrap.dedent(
        section.split("python - <<'PY'\n", 1)[1].split("          PY", 1)[0]
    )
    run = {
        "id": 123,
        "run_attempt": 1,
        "head_sha": workflow_sha,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "path": ".github/workflows/run-benchmark.yaml",
        "status": "completed",
        "conclusion": "success",
    }
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *args, **kwargs: io.BytesIO(json.dumps(run).encode()),
    )
    exec(compile(script, "workflow-attempt", "exec"), {})
    run["head_sha"] = unmerged_sha
    with pytest.raises(subprocess.CalledProcessError):
        exec(compile(script, "workflow-attempt", "exec"), {})
    run["head_sha"] = workflow_sha
    run["conclusion"] = "failure"
    with pytest.raises(SystemExit, match="success check failed"):
        exec(compile(script, "workflow-attempt", "exec"), {})


def test_fan_in_is_a_single_protected_provider_free_labels_boundary() -> None:
    assert "name: Protected Labels Fan In" in WORKFLOW
    assert "workflow_dispatch:" in WORKFLOW
    assert "workflow_run:" not in WORKFLOW
    assert "fan-in-results:" in WORKFLOW
    assert "environment: legalforecastbench-official-eval-fan-in" in WORKFLOW
    assert "LFB_GITHUB_FAN_IN_ROLE_ARN" in WORKFLOW
    assert "id-token: write" in WORKFLOW
    assert "run-case:" not in WORKFLOW
    assert "finalize-shard:" not in WORKFLOW
    for provider_secret in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "MISTRAL_API_KEY",
    ):
        assert provider_secret not in WORKFLOW


def test_dispatch_contract_has_exact_source_run_and_locked_release_inputs() -> None:
    for input_name in (
        "release_sha:",
        "cycle_id:",
        "forecast_run_id:",
        "forecast_run_attempt:",
        "manifest_uri:",
        "forecast_release_uri:",
        "artifact_root_uri:",
        "model_registry_uri:",
        "labels_release_uri:",
        "model_key:",
        "publish:",
    ):
        assert input_name in WORKFLOW
    for retired_input in (
        "source_dispatch_run_id:",
        "source_dispatch_runs_json:",
        "freeze_bundle_path:",
        "supplementary_artifacts_dir:",
        "accepted_attempt_map:",
        "official-dispatch-provenance",
        "lfb-run-inputs-frozen",
        "verify_only:",
    ):
        assert retired_input not in WORKFLOW
    assert "hugging_face_release_version:" in WORKFLOW


def test_source_attempt_is_bound_to_the_exact_main_workflow_path() -> None:
    validation = WORKFLOW[
        WORKFLOW.index(
            "- name: Validate exact forecast workflow attempt"
        ) : WORKFLOW.index("- name: Download exact durable forecast result artifact")
    ]
    assert "GITHUB_TOKEN: ${{ github.token }}" in validation
    assert "GITHUB_REPOSITORY_NAME: ${{ github.repository }}" in validation
    for required in (
        'run.get("id") == run_id',
        'run.get("run_attempt") == attempt',
        '"--is-ancestor", workflow_sha, "origin/main"',
        'run.get("head_branch") == "main"',
        'run.get("event") == "workflow_dispatch"',
        'run.get("path") == ".github/workflows/run-benchmark.yaml"',
        'run.get("status") == "completed"',
        'run.get("conclusion") == "success"',
    ):
        assert required in validation


def test_forecast_artifact_is_durable_complete_and_cannot_transport_labels() -> None:
    download = WORKFLOW[
        WORKFLOW.index(
            "- name: Download exact durable forecast result artifact"
        ) : WORKFLOW.index("- name: Fetch and bind locked releases")
    ]
    assert "official-forecast-results-{run_id}-{attempt}" in download
    assert (
        "from legalforecast.artifact_restore import extract_artifact, restore_artifact"
        in download
    )
    assert "GH_TOKEN: ${{ github.token }}" in download
    assert "archive_download_url" not in download
    assert 'bucket=os.environ["LFB_RESULTS_BUCKET"]' in download
    assert "ledger/ledger.sqlite3" in download
    for required in (
        "forecast-run.json",
        "run-manifest.json",
        "forecast-release.json",
        "model-registry.json",
        "run-summary.json",
        "receipts",
        "artifacts/",
        "missing artifacts/",
        "is_symlink",
        "must not contain labels",
    ):
        assert required in download
    assert "official-dispatch-provenance" not in download


def test_forecast_artifact_download_uses_exact_gh_artifact_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, "w") as archive:
        for name in (
            "forecast-run.json",
            "run-manifest.json",
            "forecast-release.json",
            "model-registry.json",
            "run-summary.json",
            "receipts/receipt.json",
        ):
            archive.writestr(name, b"{}")
        archive.writestr("ledger/ledger.sqlite3", b"ledger")
        archive.writestr("artifacts/forecast.json", b"forecast")
    tmp_path.joinpath("f.zip").write_bytes(archive_bytes.getvalue())
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        f"""#!/bin/sh -e
test "${{GH_TOKEN}}" = test-token
case "$2" in
  --paginate)
    test "$3" = --slurp
    test "$4" = "repos/example/benchmark/actions/runs/123/artifacts?per_page=100"
    printf '%s' '[{{"artifacts":[{{"id":456,
"name":"official-forecast-results-123-1","expired":false}}]}}]' ;;
  --allow-escape-sequences)
    test "$3" = "repos/example/benchmark/actions/artifacts/456/zip"
    cat {str(tmp_path / "f.zip")!r} ;;
  *) exit 7 ;;
esac
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.invalid")
    monkeypatch.setenv("GITHUB_REPOSITORY_NAME", "example/benchmark")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("FORECAST_RUN_ID", "123")
    monkeypatch.setenv("FORECAST_RUN_ATTEMPT", "1")
    monkeypatch.setenv("LFB_RESULTS_BUCKET", "test-bucket")
    download = WORKFLOW[
        WORKFLOW.index(
            "- name: Download exact durable forecast result artifact"
        ) : WORKFLOW.index("- name: Fetch and bind locked releases")
    ]
    script = textwrap.dedent(
        download.split("python - <<'PY'\n", 1)[1].split("          PY", 1)[0]
    )
    output_root = tmp_path / "restored"
    script = script.replace('Path("/tmp/lfb-forecast")', f"Path({str(output_root)!r})")
    exec(compile(script, "workflow-forecast-download", "exec"), {})
    assert (output_root / "ledger/ledger.sqlite3").read_bytes() == b"ledger"


@pytest.mark.parametrize("tampered", [False, True])
def test_expired_forecast_artifact_is_restored_from_the_s3_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tampered: bool
) -> None:
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, "w") as archive:
        for name in (
            "forecast-run.json",
            "run-manifest.json",
            "forecast-release.json",
            "model-registry.json",
            "run-summary.json",
            "receipts/receipt.json",
        ):
            archive.writestr(name, b"{}")
        archive.writestr("ledger/ledger.sqlite3", b"ledger")
        archive.writestr("artifacts/forecast.json", b"forecast")
    zip_path = tmp_path / "f.zip"
    zip_path.write_bytes(archive_bytes.getvalue())
    prefix = "reports/github-artifacts/multi-ablation/example/benchmark/"
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    pointer_path = tmp_path / "pointer.json"
    pointer_path.write_text(
        json.dumps(
            {
                "artifact_id": 456,
                "digest": "sha256:" + ("0" * 64 if tampered else digest),
                "key": f"{prefix}artifacts/456.zip",
                "name": "official-forecast-results-123-1",
                "repository": "example/benchmark",
                "source_run_id": 123,
            }
        ),
        encoding="utf-8",
    )
    pointer_key = f"{prefix}by-run/123/official-forecast-results-123-1/456.json"
    zip_key = f"{prefix}artifacts/456.zip"
    fake_aws = tmp_path / "aws"
    fake_aws.write_text(
        f"""#!/bin/sh -e
test "$1 $3 $4" = "s3api --bucket test-bucket"
case "$2" in
  list-objects-v2)
    test "$6" = {shlex.quote(f"{prefix}by-run/123/official-forecast-results-123-1/")}
    printf '%s' '{{"Contents": [{{"Key": "{pointer_key}"}}]}}' ;;
  get-object)
    case "$6" in
      {shlex.quote(pointer_key)}) cp {shlex.quote(str(pointer_path))} "$7" ;;
      {shlex.quote(zip_key)}) cp {shlex.quote(str(zip_path))} "$7" ;;
      *) exit 9 ;;
    esac ;;
  *) exit 8 ;;
esac
""",
        encoding="utf-8",
    )
    fake_aws.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("LFB_RESULTS_BUCKET", "test-bucket")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.invalid")
    monkeypatch.setenv("GITHUB_REPOSITORY_NAME", "example/benchmark")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("FORECAST_RUN_ID", "123")
    monkeypatch.setenv("FORECAST_RUN_ATTEMPT", "1")

    # GitHub drops expired artifacts from the run listing entirely.
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        '#!/bin/sh -e\ntest "$1 $2 $3" = "api --paginate --slurp"\n'
        "printf '%s' '[{\"artifacts\": []}]'\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    download = WORKFLOW[
        WORKFLOW.index(
            "- name: Download exact durable forecast result artifact"
        ) : WORKFLOW.index("- name: Fetch and bind locked releases")
    ]
    assert WORKFLOW.index(
        "- name: Configure protected fan-in storage access"
    ) < WORKFLOW.index("- name: Download exact durable forecast result artifact")
    script = textwrap.dedent(
        download.split("python - <<'PY'\n", 1)[1].split("          PY", 1)[0]
    )
    output_root = tmp_path / "restored"
    script = script.replace('Path("/tmp/lfb-forecast")', f"Path({str(output_root)!r})")
    code = compile(script, "workflow-forecast-download", "exec")
    if tampered:
        with pytest.raises(ValueError, match="digest mismatch"):
            exec(code, {})
        assert not output_root.exists()
    else:
        exec(code, {})
        assert (output_root / "ledger/ledger.sqlite3").read_bytes() == b"ledger"


def test_labels_are_fetched_only_after_public_and_source_checks() -> None:
    fetch_start = WORKFLOW.index("- name: Fetch and bind locked releases")
    validation_end = WORKFLOW.index("- name: Validate exact forecast workflow attempt")
    fetch = WORKFLOW[fetch_start:]
    assert "LABELS_RELEASE_URI" in fetch
    assert 'fetch_locked "${LABELS_RELEASE_URI}"' in fetch
    assert (
        "This is the only step in the repository that reads the label locator." in fetch
    )
    assert validation_end < fetch_start
    assert 'fetch_locked "${LABELS_RELEASE_URI}"' not in WORKFLOW[:fetch_start]


def test_run_identity_and_receipt_coverage_are_bound_before_scoring() -> None:
    validation = WORKFLOW[
        WORKFLOW.index(
            "- name: Validate run identity, model registry"
        ) : WORKFLOW.index(
            "- name: Validate releases and score complete forecast receipts"
        )
    ]
    for required in (
        "legalforecast.forecast-run.v1",
        "workflow_run_id",
        "workflow_run_attempt",
        "run_identity_sha256",
        "model_registry_sha256",
        "repeat_count",
        "PRAGMA integrity_check",
        "SELECT status FROM runs",
        "completed",
        "required_unit_ids",
        "seen_units",
        "no durable forecast receipts",
    ):
        assert required in validation
    scoring = WORKFLOW[
        WORKFLOW.index(
            "- name: Validate releases and score complete forecast receipts"
        ) :
    ]
    assert "--model-registry" in scoring
    assert "--expected-run-identity" in scoring
    assert "--expected-model-registry-sha256" in scoring
    assert "--labels-release" in scoring
    assert "--frozen-model-registry" in scoring


def test_publish_is_create_once_and_uploads_only_sanitized_outputs() -> None:
    publish = WORKFLOW[WORKFLOW.index("- name: Publish verified report once") :]
    assert "inputs.publish" in publish
    assert ".github/scripts/reconcile-s3-object.sh" in publish
    assert "--if-none-match '*'" in (
        Path(".github/scripts/reconcile-s3-object.sh").read_text(encoding="utf-8")
    )
    assert "head-object" in (
        Path(".github/scripts/reconcile-s3-object.sh").read_text(encoding="utf-8")
    )
    assert "refusing S3 object mismatch" in (
        Path(".github/scripts/reconcile-s3-object.sh").read_text(encoding="utf-8")
    )
    assert "scores.json" in publish
    assert "unit-scores.jsonl" in publish
    assert "/tmp/lfb-report" in publish
    assert "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9" in publish
    assert "private" not in publish


def test_s3_objects_reconcile_after_hf_failure_and_refuse_mismatch(
    tmp_path: Path,
) -> None:
    fake_aws = tmp_path / "aws"
    fake_aws.write_text(
        """#!/usr/bin/env python3
import hashlib
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] != ["s3api", "head-object"] and args[:2] != ["s3api", "put-object"]:
    raise SystemExit(f"unsupported fake aws call: {args}")
key = args[args.index("--key") + 1]
store = Path(os.environ["FAKE_AWS_STORE"])
store.mkdir(parents=True, exist_ok=True)
object_path = store / (hashlib.sha256(key.encode()).hexdigest() + ".json")
if args[1] == "head-object":
    if not object_path.is_file():
        print(
            "An error occurred (404) when calling HeadObject: Not Found",
            file=sys.stderr,
        )
        raise SystemExit(254)
    record = json.loads(object_path.read_text(encoding="utf-8"))
    print(json.dumps({"ContentLength": record["size"], "Metadata": record["metadata"]}))
else:
    if object_path.exists():
        print(
            "An error occurred (412) when calling PutObject: PreconditionFailed",
            file=sys.stderr,
        )
        raise SystemExit(412)
    body = Path(args[args.index("--body") + 1]).read_bytes()
    metadata = args[args.index("--metadata") + 1].split("=", 1)
    object_path.write_text(
        json.dumps({"size": len(body), "metadata": {metadata[0]: metadata[1]}}),
        encoding="utf-8",
    )
    print("created")
""",
        encoding="utf-8",
    )
    fake_aws.chmod(0o755)
    source = tmp_path / "scores.json"
    store = tmp_path / "objects"
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_AWS_STORE": str(store),
    }

    def reconcile(
        payload: bytes, *, run_id: str = "101", attempt: str = "1"
    ) -> subprocess.CompletedProcess[str]:
        source.write_bytes(payload)
        assignment = next(
            line.strip()
            for line in WORKFLOW.splitlines()
            if line.strip().startswith('destination="reports/')
        )
        destination = subprocess.check_output(
            ["bash", "-c", assignment + '\nprintf %s "$destination"'],
            env={
                **environment,
                "CYCLE_ID": "cycle-1",
                "GITHUB_RUN_ID": run_id,
                "GITHUB_RUN_ATTEMPT": attempt,
            },
            text=True,
        )
        return subprocess.run(
            [
                "bash",
                str(ROOT / ".github/scripts/reconcile-s3-object.sh"),
                "results-bucket",
                str(source),
                f"{destination}/scores.json",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )

    created = reconcile(b"verified score bytes\n")
    assert created.returncode == 0, created.stderr
    assert "created immutable S3 object" in created.stdout

    # The first run can fail after S3 succeeds while the HF/OIDC step is still
    # pending. A retry must reconcile the exact object and continue to HF.
    retried = reconcile(b"verified score bytes\n")
    assert retried.returncode == 0, retried.stderr
    assert "reused existing immutable S3 object" in retried.stdout

    mismatch = reconcile(b"changed score bytes!\n")
    assert mismatch.returncode != 0
    assert "refusing S3 object mismatch" in mismatch.stderr

    # A different scoring run or runtime retry gets a separate immutable report.
    another_run = reconcile(b"another model score\n", run_id="102")
    assert another_run.returncode == 0, another_run.stderr
    another_attempt = reconcile(b"repaired scoring output\n", attempt="2")
    assert another_attempt.returncode == 0, another_attempt.stderr
    assert len(list(store.glob("*.json"))) == 3


def test_hugging_face_publication_is_retained_publish_only_and_oidc_bound() -> None:
    build_start = WORKFLOW.index(
        "- name: Build retained Hugging Face benchmark package"
    )
    publish_start = WORKFLOW.index(
        "- name: Publish immutable benchmark to manually gated Hugging Face Dataset"
    )
    build = WORKFLOW[build_start:publish_start]
    publish = WORKFLOW[publish_start:]
    assert (
        "if: ${{ inputs.publish && inputs.hugging_face_release_version != '' }}"
        in build
    )
    assert "--score /tmp/lfb-score.json" in build
    assert "--unit-scores /tmp/lfb-unit-scores.jsonl" in build
    assert "--report-dir /tmp/lfb-report" in build
    assert "--cycle-id" in build
    assert "legalforecast.hugging_face_publication" in build
    assert (
        "HF_OIDC_RESOURCE: datasets/${{ vars.LFB_HF_OFFICIAL_DATASET_REPO }}" in publish
    )
    assert "huggingface_hub==1.28.0" in publish
    assert 'info.gated != "manual"' in publish
    assert "immutable release already exists" in publish
    assert "parent_commit=info.sha" in publish
    assert "HF_TOKEN" not in publish
    assert "verify_only" not in WORKFLOW
    assert "fan-in-publish-legacy.yaml" not in WORKFLOW


def test_workflow_uses_immutable_action_pins_and_rejects_unsafe_locators() -> None:
    assert "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in WORKFLOW
    assert (
        "aws-actions/configure-aws-credentials@dc15517bef6b1d2dbba9c6871a971c61ecfbc08e"
        in WORKFLOW
    )
    assert (
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9" in WORKFLOW
    )
    assert '[[ "${RELEASE_SHA}" =~ ^[0-9a-f]{40}$ ]]' in WORKFLOW
    assert 'git merge-base --is-ancestor "${RELEASE_SHA}" origin/main' in WORKFLOW
    assert "${locator}" in WORKFLOW
    assert "unsafe path" in WORKFLOW
    assert "artifact_root_uri must be a prefix ending in /" in WORKFLOW
    assert re.search(r"reports/\$\{CYCLE_ID\}/multi-ablation", WORKFLOW)


def test_the_locator_guard_admits_real_s3_uris_and_still_refuses_unsafe_keys() -> None:
    """Execute the guard rather than matching its text.

    The doubled-slash check was written against the whole locator, and `s3://`
    contains a doubled slash of its own, so it rejected every well-formed s3
    URI -- including the ones the corpus staging lane is the only producer of.
    The substring assertions above could not see that, because the shell was
    never run. This runs it.
    """

    guard = re.search(
        r'^\s*key_only="\$\{locator#s3://\}"\n\s*(\[\[ "\$\{locator\}".*?\]\])',
        WORKFLOW,
        re.MULTILINE | re.DOTALL,
    )
    assert guard is not None, "the locator guard is no longer where this test reads it"
    predicate = guard.group(1)

    def accepts(locator: str) -> bool:
        script = (
            "set -u\n"
            f"locator={shlex.quote(locator)}\n"
            'key_only="${locator#s3://}"\n'
            f"if {predicate}; then exit 0; else exit 1; fi\n"
        )
        return (
            subprocess.run(
                ["bash", "-c", script], capture_output=True, check=False
            ).returncode
            == 0
        )

    assert accepts(
        "s3://lfb-results/cycle-1/manifest-runs/releases/rel-1/"
        + "0" * 64
        + "/forecast-release.json"
    )
    assert accepts("s3://lfb-results/cycle-1/manifest-runs/releases/rel-1/artifacts/")
    assert accepts("manifests/cycle-1/run-manifest.json")
    for unsafe in (
        "s3://lfb-results/cycle-1//manifest-runs/x.json",
        "manifests/cycle-1//run-manifest.json",
        "s3://lfb-results/../other/x.json",
        "manifests/../other/x.json",
    ):
        assert not accepts(unsafe), unsafe


def test_checked_out_model_registry_is_the_only_local_fan_in_input(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "--quiet", "-b", "main", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "config", "user.name", "workflow-test"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "config",
            "user.email",
            "workflow-test@example.invalid",
        ],
        check=True,
    )
    registry = checkout / "model_registries/gemini.json"
    registry.parent.mkdir(parents=True)
    registry.write_bytes(b'{"model":"google:gemini-3.8-flash"}\n')
    subprocess.run(["git", "-C", str(checkout), "add", "model_registries"], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "commit", "--quiet", "-m", "registry"],
        check=True,
    )
    release_sha = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "scorer repair",
        ],
        check=True,
    )
    scorer_sha = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "update-ref",
            "refs/remotes/origin/main",
            scorer_sha,
        ],
        check=True,
    )

    validation_start = WORKFLOW.index(
        "      - name: Validate protected request and release identity"
    )
    validation_end = WORKFLOW.index(
        "      - name: Validate exact forecast workflow attempt", validation_start
    )
    validation = textwrap.dedent(
        WORKFLOW[validation_start:validation_end].split("        run: |\n", 1)[1]
    )
    environment = {
        **os.environ,
        "GITHUB_REF": "refs/heads/main",
        "RELEASE_SHA": release_sha,
        "SCORER_SHA": scorer_sha,
        "CYCLE_ID": "cycle-1",
        "FORECAST_RUN_ID": "123",
        "FORECAST_RUN_ATTEMPT": "1",
        "MODEL_KEY": "google:gemini-3.8-flash",
        "RETENTION_DAYS": "14",
        "MANIFEST_URI": "manifests/cycle-1/run-manifest.json",
        "FORECAST_RELEASE_URI": "manifests/cycle-1/forecast-release.json",
        "ARTIFACT_ROOT_URI": "s3://lfb-results/cycle-1/artifacts/",
        "MODEL_REGISTRY_URI": "model_registries/gemini.json",
        "LABELS_RELEASE_URI": "s3://lfb-results/cycle-1/labels-release.json",
        "LFB_RESULTS_BUCKET": "lfb-results",
    }
    accepted = subprocess.run(
        ["bash", "-c", validation],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert accepted.returncode == 0, accepted.stderr

    environment["MANIFEST_URI"] = "model_registries/gemini.json"
    rejected = subprocess.run(
        ["bash", "-c", validation],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode != 0
    environment["MANIFEST_URI"] = "manifests/cycle-1/run-manifest.json"
    environment["MODEL_REGISTRY_URI"] = "s3://other-results/model-registry.json"
    rejected_registry_bucket = subprocess.run(
        ["bash", "-c", validation],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected_registry_bucket.returncode != 0
    environment["MODEL_REGISTRY_URI"] = "model_registries/gemini.json"

    reference = tmp_path / "reference"
    forecast = tmp_path / "forecast"
    forecast.mkdir()
    sources = {
        "run-manifest.json": b"manifest\n",
        "forecast-release.json": b"release\n",
        "labels-release.json": b"labels\n",
    }
    for name, payload in sources.items():
        (forecast / name).write_bytes(payload)
    (forecast / "model-registry.json").write_bytes(registry.read_bytes())
    fake_aws = tmp_path / "aws"
    fake_aws.write_text(
        """#!/usr/bin/env python3
import os
import shutil
import sys
from pathlib import Path

root = Path(os.environ["FORECAST_ROOT"])
urls = {
    "manifest": "s3://lfb-results/manifests/cycle-1/run-manifest.json",
    "release": "s3://lfb-results/manifests/cycle-1/forecast-release.json",
    "registry": "s3://lfb-results/manifests/cycle-1/model-registry.json",
    "labels": "s3://lfb-results/cycle-1/labels-release.json",
}
sources = {
    urls["manifest"]: root / "run-manifest.json",
    urls["release"]: root / "forecast-release.json",
    urls["registry"]: root / "model-registry.json",
    urls["labels"]: root / "labels-release.json",
}
if sys.argv[1:3] != ["s3", "cp"] or sys.argv[3] not in sources:
    raise SystemExit(f"unexpected aws call: {sys.argv!r}")
shutil.copyfile(sources[sys.argv[3]], sys.argv[4])
""",
        encoding="utf-8",
    )
    fake_aws.chmod(0o755)
    environment["MANIFEST_URI"] = "manifests/cycle-1/run-manifest.json"
    environment["PATH"] = f"{tmp_path}:{os.environ['PATH']}"
    environment["MODEL_REGISTRY_URI"] = "model_registries/gemini.json"
    environment["FORECAST_ROOT"] = str(forecast)
    fetch_start = WORKFLOW.index(
        "      - name: Fetch and bind locked releases, including labels only here"
    )
    fetch_end = WORKFLOW.index(
        (
            "      - name: Validate run identity, model registry, "
            "and complete durable state"
        ),
        fetch_start,
    )
    fetch = textwrap.dedent(
        WORKFLOW[fetch_start:fetch_end].split("        run: |\n", 1)[1]
    )
    fetch = fetch.replace("/tmp/lfb-fan-in-reference", shlex.quote(str(reference)))
    fetch = fetch.replace("/tmp/lfb-forecast", shlex.quote(str(forecast)))
    fetched = subprocess.run(
        ["bash", "-c", fetch],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fetched.returncode == 0, fetched.stderr
    assert (reference / "model-registry.json").read_bytes() == registry.read_bytes()

    environment["MODEL_REGISTRY_URI"] = (
        "s3://lfb-results/manifests/cycle-1/model-registry.json"
    )
    accepted_s3_registry = subprocess.run(
        ["bash", "-c", validation],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert accepted_s3_registry.returncode == 0, accepted_s3_registry.stderr
    fetched_s3_registry = subprocess.run(
        ["bash", "-c", fetch],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fetched_s3_registry.returncode == 0, fetched_s3_registry.stderr
    assert (reference / "model-registry.json").read_bytes() == registry.read_bytes()


def test_origin_main_is_resolvable_without_a_separate_unauthenticated_fetch() -> None:
    """origin/main must be present for the merge-base check above, but not via
    a separate `git fetch`: the checkout step sets persist-credentials: false,
    so no later step holds a token, and a bare fetch against this repository
    dies with "could not read Username for 'https://github.com'"
    (legalforecastbench-2x9o). fetch-depth: 0 makes the checkout action itself
    fetch full history and refs, including origin/main, under its own
    short-lived credentials instead.
    """

    assert "fetch-depth: 0" in WORKFLOW
    assert "persist-credentials: false" in WORKFLOW
    assert "git fetch --no-tags origin main" not in WORKFLOW


@pytest.mark.parametrize(
    ("model_key", "accepted"),
    [
        ("typesafe:jev-1.13.0", True),
        ("vercel_ai_gateway:typesafe-ai/jev", True),
        ("openai:gpt-5.6-luna", True),
        ("paperinstruments:ultramarine-1-flash", True),
        ("unknown:jev", False),
        ("typesafe:jev extra", False),
    ],
)
def test_fan_in_accepts_supported_provider_keys(model_key: str, accepted: bool) -> None:
    start = WORKFLOW.index('          [[ "${MODEL_KEY}" =~')
    stop = WORKFLOW.index("          }", start) + len("          }")
    script = textwrap.dedent(WORKFLOW[start:stop])
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "MODEL_KEY": model_key},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted

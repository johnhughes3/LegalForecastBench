"""Every new provider or harness must go through the same private uploader."""

from __future__ import annotations

import json
import re
import runpy
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
import yaml

_PRIVATE = "./.github/actions/upload-private-artifact"
_UPLOAD = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"

# Limit exceptions to the known outputs of separate publication, CI and
# metadata jobs. No unreviewed upload is public by default, even in new YAML.
_PUBLIC = Counter(
    {
        (
            "archive-github-artifacts",
            "archive",
            "/tmp/lfb-artifact-archive-results/*.json",
        ): 1,
        (
            "community-multiharness-validation",
            "publish-community-static-site",
            "tmp/community-site",
        ): 1,
        ("fan-in-publish", "fan-in-results", "/tmp/lfb-site-source"): 1,
        (
            "fan-in-publish",
            "fan-in-results",
            "/tmp/lfb-score.json\n/tmp/lfb-unit-scores.jsonl\n/tmp/lfb-accounting.jsonl\n"
            "/tmp/lfb-site-export.json\n/tmp/lfb-report",
        ): 1,
        ("harness-lane-intake", "intake", "${{ runner.temp }}/validated-package"): 1,
        ("paper", "build", "${{ matrix.built }}"): 1,
        ("paper", "pangram", "${{ env.OUT }}/"): 1,
        ("publish-package", "release-check", "tmp/release-check"): 1,
        (
            "publish-site-data",
            "publish",
            "site/dist/data/**/*.json\nsite/dist/data/**/*.jsonl",
        ): 1,
        ("recover-benchmark", "recover", "/tmp/lfb-protected-recovery-plan.json"): 1,
        ("recover-benchmark", "recover", "/tmp/lfb-protected-recovery-result.json"): 1,
        ("recover-benchmark", "recover", "/tmp/lfb-child-dispatch.json"): 1,
        ("release-check", "release-check", "tmp/release-check"): 1,
        ("score-terminal-release", "score", "/tmp/lfb-terminal-score-result"): 1,
        ("site-export", "export", "/tmp/lfb-site/site-export.json"): 1,
    }
)
_OFFICIAL = {"run-benchmark", "prepare-jev-summaries", "recover-benchmark"}
_REUSABLE = {
    (workflow, "transfer-key", "./.github/workflows/private-transfer-key.yaml")
    for workflow in _OFFICIAL
} | {
    (
        "run-benchmark",
        "archive-child",
        "./.github/workflows/archive-github-artifacts.yaml",
    )
}
_DUMP = re.compile(
    r"(?im)(?:^|[;&|])\s*(?:(?:env|printenv)(?:\s+(?:-0|--null))?|export\s+-p|set)\s*(?:$|[|;>])"
    r"|(?:^|[;&|])\s*set\s+-(?:[a-z]*x[a-z]*|o\s+xtrace)\b"
    r"|tojson\s*\(\s*(?:env|secrets|github(?:\.event)?|inputs)\s*\)"
    r"|(?:print|dump|dumps|pprint|console\.log|JSON\.stringify)\(\s*(?:dict\()?"
    r"(?:os\.environ(?:\.(?:copy|items|values)\(\))?|process\.env)\s*[,)]"
    r"|(?:gh\s+release\s+upload|::debug::.*\benv\b)"
)


def _check_console(path: Path, workflow: object) -> None:
    # Include job/step env and composite inputs, not just inline commands.
    if isinstance(workflow, str):
        assert not _DUMP.search(workflow), f"environment dump in {path.name}"
    elif isinstance(workflow, dict):
        for value in cast(dict[object, object], workflow).values():
            _check_console(path, value)
    elif isinstance(workflow, list):
        for value in cast(list[object], workflow):
            _check_console(path, value)


def _check_uploads(root: Path) -> None:
    public: Counter[tuple[str, str, str]] = Counter()
    protected: Counter[str] = Counter()
    for path in sorted((root / ".github/workflows").glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        _check_console(path, workflow)
        for job_id, job in workflow["jobs"].items():
            # Reusable workflows run as jobs without any steps to inspect here.
            if "uses" in job:
                assert (
                    path.stem,
                    job_id,
                    job["uses"],
                ) in _REUSABLE and "secrets" not in job, (
                    f"unreviewed reusable workflow in {path.name}"
                )
            for step in job.get("steps", []):
                action = step.get("uses", "")
                if path.stem in _OFFICIAL:
                    assert action.split("@", 1)[0] in {
                        "",
                        _PRIVATE,
                        "actions/upload-artifact",
                        "actions/download-artifact",
                        "actions/checkout",
                        "actions/setup-node",
                        "astral-sh/setup-uv",
                        "aws-actions/configure-aws-credentials",
                    }, (path.name, job_id, action)
                    if "secrets." in str(step):
                        assert re.search(
                            r'>\s*"?[\w./$\{\}-]+"?\s+2>&1', step["run"]
                        ), (
                            path.name,
                            job_id,
                            "provider output must stay off the console",
                        )
                    if action.startswith("actions/download-artifact@"):
                        assert step["with"]["path"].startswith("/tmp/encoded-lfb-")
                        assert any(
                            "private_artifacts.transfer restore"
                            in consumer.get("run", "")
                            and step["with"]["path"] in consumer["run"]
                            for consumer in job["steps"]
                        )

                if action == _PRIVATE:
                    protected[job_id] += 1
                    inputs = step["with"]
                    assert job["environment"].startswith(
                        "legalforecastbench-official-eval"
                    )
                    assert job["permissions"]["id-token"] == "write"
                    assert "secrets." not in str(inputs)
                    assert ".outputs.wrapped" in inputs["wrapped"]
                    assert ".outputs.attempt" in inputs["issuer-attempt"]
                    assert "path" in inputs and "name" in inputs
                    assert not step.get("continue-on-error")
                elif "upload-artifact" in action.lower():
                    assert action == _UPLOAD
                    public[(path.stem, job_id, step["with"]["path"].strip())] += 1
            if path.stem == "run-benchmark" and job_id.startswith("run-"):
                assert protected[job_id] >= 1, job_id
    assert public == _PUBLIC
    assert protected >= Counter(
        {
            "prepare-inputs": 2,
            "run-terminal": 3,
            "run-openai": 1,
            "run-anthropic": 1,
            "run-gemini": 1,
            "run-gateway": 1,
            "persist-forecast-results": 1,
            "restore-archive": 1,
            "recover": 2,
            "restore-inputs": 1,
            "prepare": 3,
        }
    )


def test_private_upload_boundary_covers_the_repository(
    pytestconfig: pytest.Config,
) -> None:
    _check_uploads(pytestconfig.rootpath)


def test_composite_has_one_opaque_upload_and_no_failure_fallback(
    pytestconfig: pytest.Config,
) -> None:
    actions = pytestconfig.rootpath / ".github/actions"
    for path in actions.rglob("action.y*ml"):
        _check_console(path, yaml.safe_load(path.read_text()))
    uploaders = [
        (path.parent.name, step)
        for path in actions.rglob("action.y*ml")
        for step in yaml.safe_load(path.read_text())["runs"].get("steps", [])
        if "upload-artifact" in step.get("uses", "").lower()
    ]
    ((directory, upload),) = uploaders
    assert directory == "upload-private-artifact" and upload["uses"] == _UPLOAD
    assert upload["with"]["path"] == "${{ steps.seal.outputs.file }}"
    assert (
        upload["if"] == "${{ always() && steps.seal.outcome == 'success' && "
        "steps.seal.outputs.file != '' }}"
    )
    action = yaml.safe_load((actions / directory / "action.yml").read_text())
    steps = action["runs"]["steps"]
    assert steps[-1] == upload
    assert "configure-aws-credentials" not in str(steps)
    assert "role-to-assume" not in str(steps)
    assert "--no-sync" in steps[-2]["run"]
    assert len(steps) == 2
    assert steps[0]["if"] == "${{ always() }}"
    assert steps[-2]["id"] == "seal"
    assert (
        steps[-2]["run"]
        == "uv run --no-sync python -m legalforecast.private_artifacts.transfer stage"
    )
    assert all(not step.get("continue-on-error") for step in steps)
    assert not any("secrets." in str(step) for step in steps)
    assert (
        action["outputs"]["artifact-id"]["value"]
        == "${{ steps.upload.outputs.artifact-id }}"
    )


@pytest.mark.parametrize(
    "script",
    [
        "printenv",
        "env -0 > /tmp/environment",
        "set -o xtrace",
        "print(os.environ.items())",
        "console.log(JSON.stringify(process.env))",
        "echo '${{ toJSON(github.event) }}'",
        "echo '${{ toJSON(inputs) }}'",
        "env | sort",
        "echo '${{ toJSON(secrets) }}'",
        "print(json.dumps(dict(os.environ)))",
        "set -x",
        "set -euxo pipefail",
        "echo 'debug'; printenv | sort",
        "print(os.environ.copy())",
        "console.log(process.env)",
        "gh release upload v1 diagnostics.zip",
        "echo '${{ toJSON ( env ) }}'",
    ],
)
def test_detect_environment_dumps(script: str) -> None:
    assert _DUMP.search(script)


def test_new_provider_cannot_bypass_protection_on_failure(
    tmp_path: Path,
    pytestconfig: pytest.Config,
) -> None:
    root = tmp_path / ".github/workflows"
    root.mkdir(parents=True)
    for path in (pytestconfig.rootpath / ".github/workflows").glob("*.y*ml"):
        (root / path.name).write_bytes(path.read_bytes())
    (root / "future-harness.yml").write_text(
        "jobs:\n  late-failure:\n    steps:\n      - if: always()\n"
        f"        uses: {_UPLOAD}\n"
        "        with:\n          path: /tmp/diagnostics\n"
    )
    with pytest.raises(AssertionError, match="future-harness"):
        _check_uploads(tmp_path)


def test_new_provider_cannot_delegate_unchecked_secret_uploads(tmp_path: Path) -> None:
    root = tmp_path / ".github/workflows"
    root.mkdir(parents=True)
    (root / "future-harness.yml").write_text(
        "jobs:\n  diagnostics:\n"
        "    uses: vendor/harness/.github/workflows/debug.yml@v1\n"
        "    secrets: inherit\n"
    )
    with pytest.raises(AssertionError, match="unreviewed reusable workflow"):
        _check_uploads(tmp_path)


@pytest.mark.parametrize(
    "leak",
    [
        "run: printenv",
        "env: {ALL: '${{ toJSON(secrets) }}'}\n        run: echo \"$ALL\"",
    ],
)
def test_unfamiliar_workflow_cannot_dump_environment(tmp_path: Path, leak: str) -> None:
    root = tmp_path / ".github/workflows"
    root.mkdir(parents=True)
    (root / "another-provider.yaml").write_text(
        f"jobs:\n  debug:\n    steps:\n      - if: always()\n        {leak}\n"
    )
    with pytest.raises(AssertionError, match="environment dump"):
        _check_uploads(tmp_path)


@pytest.mark.parametrize(
    ("workflow", "job", "component"),
    [
        ("run-benchmark", "run-terminal", "terminal"),
        ("prepare-jev-summaries", "prepare", "jev"),
    ],
)
def test_failure_diagnostics_are_private_and_separate_from_replay(
    pytestconfig: pytest.Config, workflow: str, job: str, component: str
) -> None:
    path = pytestconfig.rootpath / f".github/workflows/{workflow}.yaml"
    steps = yaml.safe_load(path.read_text())["jobs"][job]["steps"]
    (execute,) = [s for s in steps if s.get("id") == "execute"]
    (diagnostic,) = [
        s
        for s in steps
        if s.get("with", {}).get("name", "").startswith(f"{component}-failure-")
    ]
    assert diagnostic["uses"] == _PRIVATE
    interrupted = (
        "(steps.execute.outcome == 'failure' || steps.execute.outcome == 'cancelled')"
    )
    assert diagnostic["if"] == "${{ always() && " + interrupted + " }}"
    if component == "jev":
        (notice,) = [s for s in steps if "retry_notice(" in s.get("run", "")]
        assert notice["if"] == (
            "${{ always() && "
            + interrupted
            + " && steps.checkpoint-summary-ledger.outcome == 'success' }}"
        )
    selected = diagnostic["with"]["path"]
    assert selected == "${{ runner.temp }}/" + component + "-execution.log"
    display = selected.replace("${{ runner.temp }}", "${RUNNER_TEMP}")
    assert f'>"{display}" 2>&1' in execute["run"]
    assert sum(selected in s.get("with", {}).get("path", "") for s in steps) == 1


@pytest.mark.parametrize("blocked", [False, True])
def test_protected_recovery_exports_only_a_typed_completion_record(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    capsys: pytest.CaptureFixture[str],
    blocked: bool,
) -> None:
    script = pytestconfig.rootpath / ".github/scripts/protected-benchmark-recovery.py"
    save = cast(
        Callable[[Path, dict[str, object]], None],
        runpy.run_path(str(script))["write_recovery_record"],
    )
    canary = "PROVIDER_ENVIRONMENT_OR_CASE_MUST_STAY_PRIVATE"
    path = tmp_path / "lfb-protected-recovery-result.json"
    expected: dict[str, object] = {
        "source_run_id": 123,
        "source_run_attempt": 1,
        "cap_microusd": 100,
        "committed_microusd": 10,
        "projected_committed_microusd": 50,
        "execute_requested": True,
        "dispatch_safe": not blocked,
        "blocked_reasons": ["protected recovery blocked"] if blocked else [],
    }
    full = expected | {
        "operations": [{"reason": canary, "error": canary}],
        "run_identity_sha256": "a" * 64,
        "cap_amendment_reference": "transfer:321:1:123:1:35",
        "cap_amendment_owner_reference": canary,
        "extra": canary,
        "blocked_reasons": [canary] if blocked else [],
    }
    save(path, full)
    out, err = capsys.readouterr()
    assert json.loads(out) == json.loads(path.read_bytes()) == expected
    assert err == ""
    assert json.loads(path.with_suffix(".private.json").read_bytes()) == full
    assert canary not in out
    with pytest.raises(ValueError):
        save(path, full | {"committed_microusd": canary})
    assert canary not in path.read_text()
    assert capsys.readouterr() == ("", "")


def test_dispatch_selectors_stay_out_of_step_environments_and_job_names(
    pytestconfig: pytest.Config,
) -> None:
    path = pytestconfig.rootpath / ".github/workflows"
    for filename in ("run-benchmark", "recover-benchmark"):
        source = (path / f"{filename}.yaml").read_text()
        # GitHub echoes step environments, expressions and matrix field values.
        # Renaming the destination variable must not evade this check.
        public = re.sub(r"\$\{\{ inputs\.(?:terminal_)?case_id != '' \}\}", "", source)
        assert not re.search(
            r"""(?i)\b(?:inputs|matrix)(?:\.|\[['"])(?:terminal_case|case|unit)_id\b""",
            public,
        )
        jobs = yaml.safe_load(source)["jobs"]
        for job_id, job in jobs.items():
            for item in (job, *job.get("steps", [])):
                assert (
                    not {"CASE_ID", "UNIT_ID", "TERMINAL_CASE_ID"}
                    & item.get("env", {}).keys()
                )
            if job_id.startswith("run-") and "strategy" in job:
                assert (
                    job["name"] == "Forecast ${{ matrix.provider }} "
                    "(${{ matrix.ablation }}, ${{ matrix.cell_id }})"
                )
                assert "matrix.unit_id" not in str(job)
                assert "matrix.case_id" not in str(job)

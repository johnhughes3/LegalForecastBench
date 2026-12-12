"""Exercise the two CLI phases with an offline child and no vendor login."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from legalforecast.multiharness import openclaw_subscription, runner
from legalforecast.multiharness.command_adapter import CommandAdapter
from legalforecast.multiharness.openclaw import normalize_result
from legalforecast.multiharness.openclaw_claude import MODEL_KEY
from legalforecast.multiharness.openclaw_release import bind_release_artifacts
from legalforecast.multiharness.spec import RunRequest, RunResult
from legalforecast.release.synthetic import issue_synthetic_release
from legalforecast.testing.cli_corpus.invoke import invoke_cli

from test_openclaw_subscription import _turn


def test_release_rejects_an_ordinary_command_claiming_openclaw(tmp_path: Path) -> None:
    manifest = openclaw_subscription.OpenClawSubscriptionAdapter(tmp_path, 60).manifest
    with pytest.raises(ValueError, match="unsupported adapter route"):
        runner._validate_live_release_adapter_routes(
            container_execution="live_tools",
            tasks=(
                SimpleNamespace(
                    metadata={
                        "release_schema_version": "legalforecast.forecast-release.v1"
                    }
                ),
            ),
            adapters=(CommandAdapter(manifest=manifest),),
            model_configs=(
                runner.ModelConfig(adapter_id=manifest.adapter_id, model_key=MODEL_KEY),
            ),
        )


@pytest.mark.parametrize(
    "usage", [None, {"input": 7, "output": 4, "cacheRead": 3, "cacheWrite": 2}]
)
def test_one_subscription_case_scores_with_no_local_paths_or_inferred_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usage: dict[str, int] | None
) -> None:
    role = tmp_path / "subscription"
    role.mkdir(mode=0o700)
    credential = role / ".credentials.json"
    credential.write_text("{}")
    credential.chmod(0o600)
    release = tmp_path / "release"
    issue_synthetic_release(release)
    output = tmp_path / "run"
    inputs = [
        "--forecast-release",
        str(release / "forecast-release.json"),
        "--artifact-root",
        str(release),
    ]
    command = [
        "multiharness",
        "release-execute",
        "--harness",
        "openclaw",
        "--auth-profile",
        "contributor-subscription",
        *inputs,
        "--output-dir",
        str(output),
        "--model-key",
        MODEL_KEY,
        "--image",
        "sha256:" + "b" * 64,
    ]
    login = ["--claude-config-dir", str(role)]
    case = ["--case-id", "case-001"]
    invocation = [*command, *login, *case]
    assert invoke_cli([*command, *login]).exit_status == 2
    assert invoke_cli([*command, *case]).exit_status == 2
    assert invoke_cli([*invocation, "--model-key", "anthropic:other"]).exit_status == 2
    assert invoke_cli([*invocation, "--max-budget-usd", "1"]).exit_status == 2
    assert (
        invoke_cli([*invocation, "--hermes-checkout", str(tmp_path)]).exit_status == 2
    )
    assert (
        invoke_cli(
            [*invocation, "--fixture-base-url", "https://example.invalid"]
        ).exit_status
        == 2
    )
    assert (
        invoke_cli([*invocation, "--auth-profile", "published-api-key"]).exit_status
        == 2
    )
    assert (
        invoke_cli(
            [
                "multiharness",
                "release-run",
                *invocation[2:],
                "--labels-release",
                str(release / "labels-release.json"),
            ]
        ).exit_status
        == 2
    )
    assert not output.exists()

    class Session:
        def __init__(self, **kwargs: Any):
            assert kwargs["solver_input_root"].is_dir()

        def finalize(self, result: RunResult) -> SimpleNamespace:
            assert result.status == "succeeded"
            return SimpleNamespace(receipt_sha256="sha256:" + "c" * 64)

        def abort(self) -> None:
            pass

    def launch(
        self: CommandAdapter, req: RunRequest, workspace: Path, tools: Any
    ) -> RunResult:
        assert isinstance(tools, Session)
        assert str(role) in self.manifest.command
        assert str(tmp_path) not in json.dumps(req.to_record())
        assert not req.sandbox_policy.allowed_provider_env_vars
        result = normalize_result(
            req,
            workspace,
            _turn(
                usage=usage,
                final=json.dumps(
                    {
                        "case_assessment": "Offline assessment.",
                        "predictions": [
                            {"unit_id": "unit-001", "probability_fully_dismissed": 0.25}
                        ],
                    }
                ),
            ),
            tool_reads=2,
            prompt_complete=True,
            document_reads=3,
            documents_complete=True,
            subscription_auth=True,
        )
        return bind_release_artifacts(req, workspace, result)

    monkeypatch.setattr(openclaw_subscription, "verify_runtime", lambda _: tmp_path)
    monkeypatch.setattr(CommandAdapter, "run_with_tools", launch)
    monkeypatch.setattr(runner, "_preflight_live_container", lambda _: None)
    monkeypatch.setattr(runner, "ContainerToolSession", Session)
    assert invoke_cli(invocation).exit_status == 0
    assert not (output / "scores.json").exists()
    assert (
        invoke_cli(
            [
                "multiharness",
                "release-score",
                *inputs,
                "--run-dir",
                str(output),
                "--labels-release",
                str(release / "labels-release.json"),
            ]
        ).exit_status
        == 0
    )
    score = json.loads((output / "scores.json").read_text())["models"][0]
    assert score["unit_count"] == score["completed_unit_count"] == 1
    assert score["micro_brier"] == pytest.approx(0.25**2)
    scored_usage = score["usage"][0]
    assert scored_usage["estimated_cost"] is None
    assert scored_usage["cost_basis"] == "subscription_unallocable"
    assert scored_usage["request_count_basis"] == "managed_cli_invocation"
    assert "provider_request_count" not in scored_usage
    saved = (output / "lfb/runs.jsonl").read_text()
    assert str(role) not in saved
    row = json.loads(saved)
    assert row["estimated_cost"] is None
    assert row["cost_basis"] == "subscription_unallocable"
    assert row["request_count"] == 1
    assert row["request_count_basis"] == "managed_cli_invocation"
    assert row["reasoning_effort"] == "high"
    if usage:
        assert scored_usage["cache_read_tokens"] == 3
        assert scored_usage["cache_write_tokens"] == 2
        assert scored_usage["uncached_input_tokens"] == 7
        assert row["uncached_input_tokens"] == 7
        assert row["cache_read_tokens"] == 3
        assert row["cache_write_tokens"] == 2
        assert row["input_tokens"] == 12
        assert row["total_tokens"] == 16
    else:
        assert (
            row["input_tokens"] is row["output_tokens"] is row["total_tokens"] is None
        )

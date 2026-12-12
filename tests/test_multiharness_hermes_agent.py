"""Offline bridge tests; these do not establish provider execution."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from legalforecast.multiharness import hermes_agent, hermes_subscription
from legalforecast.multiharness import runner as runner_module
from legalforecast.multiharness.command_adapter import CommandAdapter
from legalforecast.multiharness.release_harness import score_multiharness_release
from legalforecast.multiharness.run_progress import ResumeRefusedError
from legalforecast.multiharness.runner import (
    ModelConfig,
    MultiHarnessRunConfig,
    run_multi_harness,
)
from legalforecast.multiharness.sandbox import PROVIDER_EGRESS_HOST_ONLY
from legalforecast.multiharness.selection import TaskSelection
from legalforecast.multiharness.solver_inputs import SolverInputStore
from legalforecast.multiharness.spec import (
    AdapterManifest,
    CanonicalTask,
    RunRequest,
    SandboxPolicy,
)
from legalforecast.multiharness.task_loaders import ReleaseLfbTaskLoader
from legalforecast.release import validate_release
from legalforecast.release.synthetic import issue_synthetic_release


def request() -> RunRequest:
    return RunRequest(
        request_id="hermes-case-1",
        task=CanonicalTask(
            task_id="lfb:case-1",
            family="legalforecast_mtd",
            scoring_mode="lfb_brier",
            suite_version="v1",
            source_id="case-1",
            task_sha256="sha256:" + "1" * 64,
            metadata={"required_unit_ids": ["count_i"]},
        ),
        adapter=AdapterManifest(
            adapter_id=hermes_agent.ADAPTER_ID,
            adapter_version="1.0.0",
            display_name="Hermes",
            command=("hermes-adapter",),
        ),
        model_key="openai-codex:gpt-5.6-sol",
        sandbox_policy=SandboxPolicy(
            policy_id="test",
            backend="podman",
            image="test@sha256:" + "2" * 64,
            network_policy=PROVIDER_EGRESS_HOST_ONLY,
            timeout_seconds=60,
            memory_limit="512m",
            cpu_limit="1",
            allowed_provider_env_vars=(),
        ),
        request_sha256="sha256:" + "3" * 64,
    )


def forecast() -> dict[str, object]:
    return {
        "case_assessment": "PRIVATE analysis",
        "predictions": [
            {
                "unit_id": "count_i",
                "probability_fully_dismissed": 0.7,
                "rationale": "PRIVATE rationale",
            }
        ],
    }


def subscription_config(tmp_path: Path) -> Path:
    role = tmp_path / "hermes-role"
    role.mkdir(mode=0o700)
    auth = {
        "version": 1,
        "providers": {},
        "updated_at": "2026-12-12T00:00:00+00:00",
        "active_provider": "openai-codex",
        "credential_pool": {
            "openai-codex": [
                {
                    "access_token": "synthetic-access",
                    "refresh_token": "synthetic-refresh",
                    "last_refresh": "2026-12-12T00:00:00+00:00",
                    "source": "manual:device_code",
                    "auth_type": "oauth",
                    "base_url": "https://chatgpt.com/backend-api/codex",
                }
            ]
        },
    }
    auth_path = role / "auth.json"
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
    auth_path.chmod(0o600)
    return role


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, request):
    reported = getattr(request, "param", True)
    invocations = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-provider-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-inherit")
    monkeypatch.setenv("HERMES_HOME", "/must-not-inherit")
    monkeypatch.setattr(
        hermes_agent, "validate_checkout", lambda _: Path("/python3.13")
    )

    def invoke(argv, **kwargs):
        config = json.loads(Path(argv[-2]).read_text())
        invocations.append(
            (
                config,
                kwargs,
                json.loads(
                    (Path(kwargs["env"]["HERMES_HOME"]) / "config.yaml").read_text()
                ),
            )
        )
        normalized = forecast()
        normalized["predictions"] = [
            {"unit_id": unit, "probability_fully_dismissed": 0.7}
            for unit in config["required_unit_ids"]
        ]
        result = {
            "result": {
                "completed": True,
                "final_response": json.dumps(normalized),
                "served_model": "hermes-served",
            },
            "model": config["model"],
            "served_model": "hermes-served",
            "provider": "openai-codex",
            "reasoning_effort": "high",
            "auth_profile": config["auth_profile"],
            "session_id": config["session_id"],
            "tool_call_count": 3 if config["require_release_documents"] else 1,
            "document_tool_call_count": 2 if config["require_release_documents"] else 0,
            "documents_delivery_complete": config["require_release_documents"],
            "usage": {
                "provider_request_count": 1,
                "requests_with_usage": int(reported),
                **(
                    {
                        "input_tokens": 12,
                        "cache_read_tokens": 4,
                        "output_tokens": 7,
                        "total_tokens": 19,
                    }
                    if reported
                    else {}
                ),
            },
            "hermes_version": hermes_agent.HERMES_VERSION,
            "python_version": "3.13.15",
        }
        os.write(int(argv[-1]), json.dumps(result).encode())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(hermes_agent.subprocess, "run", invoke)
    return invocations


def test_real_adapter_normalizes_forecast_and_isolates_each_attempt(tmp_path, runtime):
    role = subscription_config(tmp_path)
    first = hermes_agent.run(
        request(),
        tmp_path,
        tmp_path,
        auth_profile="contributor-subscription",
        hermes_config_dir=role,
    )
    second = hermes_agent.run(
        request(),
        tmp_path,
        tmp_path,
        auth_profile="contributor-subscription",
        hermes_config_dir=role,
    )
    assert first.status == second.status == "succeeded"
    assert first.public_summary["hermes_commit"] == hermes_agent.HERMES_COMMIT
    assert first.public_summary["tool_call_count"] == 1
    assert first.public_summary["requested_model"] == "gpt-5.6-sol"
    assert first.public_summary["served_model"] == "hermes-served"
    assert first.public_summary["provider_request_count"] == 1
    assert first.public_summary["reasoning_effort"] == "high"
    assert first.public_summary["estimated_cost"] is None
    assert first.public_summary["cost_basis"] == "subscription_unallocable"
    assert (
        first.public_summary["session_sha256"]
        != second.public_summary["session_sha256"]
    )
    assert all(not artifact.public for artifact in first.artifacts)
    assert "PRIVATE" not in json.dumps(first.to_record())
    assert "test-provider-secret" not in json.dumps(first.to_record())
    assert runtime[0][0]["working_directory"] != runtime[1][0]["working_directory"]
    assert runtime[0][1]["timeout"] == 50
    assert runtime[0][0]["run_budget_seconds"] == 45
    environment = runtime[0][1]["env"]
    assert "OPENROUTER_API_KEY" not in environment
    assert "ANTHROPIC_API_KEY" not in environment
    assert environment["HERMES_HOME"].startswith(str(role / "profiles"))
    assert environment["HERMES_SAFE_MODE"] == "1"
    profile = runtime[0][2]
    assert profile["memory"] == {"memory_enabled": False, "user_profile_enabled": False}
    assert profile["mcp_servers"] == {}
    assert not any((role / "profiles").iterdir())


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "wrong"),
        ("session_id", "wrong"),
        ("tool_call_count", 0),
        ("hermes_version", "wrong"),
        ("python_version", "3.14.0"),
        ("result", {"completed": False}),
        ("result", {"completed": True, "final_response": "not JSON"}),
        (
            "result",
            {
                "completed": True,
                "final_response": json.dumps(
                    {
                        "case_assessment": "invalid",
                        "predictions": [
                            {
                                "unit_id": "count_i",
                                "probability_fully_dismissed": 2,
                            }
                        ],
                    }
                ),
            },
        ),
    ],
)
def test_wrong_provenance_and_malformed_outputs_fail(
    tmp_path, runtime, monkeypatch, field, value
):
    original = hermes_agent.subprocess.run

    def altered(argv, **kwargs):
        completed = original(argv, **kwargs)
        output = int(argv[-1])
        record = json.loads(os.pread(output, 16_777_216, 0))
        record[field] = value
        os.ftruncate(output, 0)
        os.pwrite(output, json.dumps(record).encode(), 0)
        return completed

    monkeypatch.setattr(hermes_agent.subprocess, "run", altered)
    with pytest.raises(hermes_agent.HermesAdapterError):
        hermes_agent.run(
            request(),
            tmp_path,
            tmp_path,
            auth_profile="contributor-subscription",
            hermes_config_dir=subscription_config(tmp_path),
        )


def test_provider_grants_fail_before_runtime(tmp_path, runtime):
    original = request()
    unsafe = replace(
        original,
        sandbox_policy=replace(
            original.sandbox_policy,
            allowed_provider_env_vars=("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"),
        ),
    )
    with pytest.raises(
        hermes_agent.HermesAdapterError, match="cannot receive provider"
    ):
        hermes_agent.run(
            unsafe,
            tmp_path,
            tmp_path,
            auth_profile="contributor-subscription",
            hermes_config_dir=subscription_config(tmp_path),
        )
    assert runtime == []


def test_public_command_adapter_entrypoint(tmp_path, runtime):
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(request().to_record()))
    output = tmp_path / "result.json"
    assert (
        hermes_agent.main(
            [
                "--hermes-checkout",
                str(tmp_path),
                "--auth-profile",
                "contributor-subscription",
                "--hermes-config-dir",
                str(subscription_config(tmp_path)),
                "run-with-tools",
                "--request",
                str(request_path),
                "--workspace",
                str(tmp_path),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(output.read_text())["status"] == "succeeded"


def test_checkout_rejects_wrong_pin_before_import(tmp_path):
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    with pytest.raises(subprocess.CalledProcessError):
        hermes_agent.validate_checkout(tmp_path)


def test_workspace_symlinks_fail_before_runtime(tmp_path, runtime):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "private-logs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        hermes_agent.run(
            request(),
            tmp_path,
            tmp_path,
            auth_profile="contributor-subscription",
            hermes_config_dir=subscription_config(tmp_path),
        )
    assert runtime == []
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("runtime", [True, False], indirect=True)
def test_release_runner_scores_and_resumes_hermes_evidence(
    tmp_path, runtime, monkeypatch
):
    # The real subscription adapter owns the public manifest. Only the
    # private child launch and container are substituted for this test.
    role = subscription_config(tmp_path)
    monkeypatch.setattr(
        hermes_subscription, "validate_checkout", hermes_agent.validate_checkout
    )
    adapter = hermes_subscription.build_hermes_subscription_adapter(
        checkout=tmp_path,
        hermes_config_dir=role,
        model_key=request().model_key,
        timeout_seconds=60,
    )

    def run_child(self, req, workspace, tools):
        assert str(role) in self.manifest.command
        assert str(tmp_path) not in json.dumps(req.to_record())
        return hermes_agent.run(
            req,
            workspace,
            tmp_path,
            auth_profile="contributor-subscription",
            hermes_config_dir=role,
        )

    monkeypatch.setattr(CommandAdapter, "run_with_tools", run_child)

    receipt_digest = "sha256:" + "c" * 64

    class Session:
        def __init__(self, **kwargs):
            assert kwargs["solver_input_root"].is_dir()

        def finalize(self, result):
            assert result.status == "succeeded"
            return SimpleNamespace(receipt_sha256=receipt_digest)

        def abort(self):
            pass

    monkeypatch.setattr(runner_module, "_preflight_live_container", lambda _: None)
    monkeypatch.setattr(runner_module, "ContainerToolSession", Session)
    monkeypatch.setattr(
        runner_module, "validate_container_resume", lambda *a, **kw: receipt_digest
    )
    release = tmp_path / "release"
    issue_synthetic_release(release)
    solver = tmp_path / "solver"
    index = ReleaseLfbTaskLoader().load_forecast_release(
        release / "forecast-release.json",
        artifact_root=release,
        solver_input_root=solver,
    )
    config = MultiHarnessRunConfig(
        task_index=index,
        adapters=(adapter,),
        model_configs=(
            ModelConfig(model_key=request().model_key, adapter_id="hermes-agent"),
        ),
        sandbox_policy=replace(request().sandbox_policy, uid_gid="65532:65532"),
        output_dir=tmp_path / "run",
        selection=TaskSelection(task_ids=(index.tasks[0].task_id,)),
        solver_inputs=SolverInputStore.load(solver),
        container_execution="live_tools",
    )
    first = run_multi_harness(config)
    row = first.rows[0]
    release_forecast, labels = validate_release(
        release / "forecast-release.json",
        release / "labels-release.json",
        artifact_root=release,
    )
    score = score_multiharness_release(first, release_forecast, labels)["models"][0]
    assert score["unit_count"] == score["completed_unit_count"] == 1
    assert score["failed_unit_count"] == 0
    assert score["micro_brier"] == pytest.approx(0.7**2)
    assert row.lfb_record["parser_output"]["is_valid"] is True
    assert row.result.public_summary["estimated_cost"] is None
    assert row.result.public_summary["cost_basis"] == "subscription_unallocable"
    assert row.lfb_record["estimated_cost"] is None
    assert row.lfb_record["reasoning_effort"] == "high"
    assert row.result.public_summary["documents_delivery_complete"] is True
    assert row.lfb_record["requests_with_usage"] == int(
        "input_tokens" in row.result.public_summary
    )
    if "input_tokens" in row.result.public_summary:
        assert row.lfb_record["input_tokens"] == 12
        assert row.lfb_record["cache_read_tokens"] == 4
        assert row.lfb_record["output_tokens"] == 7
        assert (
            row.lfb_record["total_tokens"]
            == row.result.public_summary["total_tokens"]
            == 19
        )
    else:
        assert row.lfb_record["input_tokens"] is None
        assert row.lfb_record["output_tokens"] is None
        assert row.lfb_record["total_tokens"] is None
    assert len(runtime) == 1
    artifacts = {artifact.artifact_id: artifact for artifact in row.result.artifacts}
    output = artifacts["release-forecast-output-private"]
    transcript = artifacts["release-harness-transcript-private"]
    bound = json.loads((row.workspace / transcript.path).read_bytes())
    assert bound["request_sha256"] == row.request.request_sha256
    assert bound["packet_sha256"] == row.task.metadata["packet_sha256"]
    assert bound["prompt_sha256"] == row.task.metadata["prompt_sha256"]
    assert bound["response_sha256"] == output.sha256
    assert "PRIVATE" not in json.dumps(row.to_record())
    second = run_multi_harness(replace(config, resume=True))
    assert second.rows[0].resumed is True
    assert second.rows[0].lfb_record == row.lfb_record
    assert (
        score_multiharness_release(second, release_forecast, labels)["models"][0]
        == score
    )
    assert len(runtime) == 1
    (row.workspace / transcript.path).write_text("{}")
    with pytest.raises(ResumeRefusedError):
        run_multi_harness(replace(config, resume=True))
    assert len(runtime) == 1

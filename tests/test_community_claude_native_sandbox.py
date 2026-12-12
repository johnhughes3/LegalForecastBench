"""Opt-in native Claude startup enforcement without login or model requests."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from legalforecast.multiharness.auth_profiles import (
    CONTRIBUTOR_SUBSCRIPTION,
    SubscriptionRuntimeAccess,
)
from legalforecast.multiharness.claude_code import (
    CLAUDE_CODE_CLEAN_NATIVE_TOOLS,
    build_claude_invocation_plan,
)
from legalforecast.multiharness.community_subscription_sandbox import (
    CLAUDE_COMMUNITY_SANDBOX_POLICY_VERSION,
    claude_plan,
)
from legalforecast.multiharness.contributor_boundary import LINUX_LANDLOCK_FS_SCOPE
from legalforecast.multiharness.local_cli_contracts import RunSpec
from legalforecast.multiharness.local_cli_identity import (
    CLAUDE_CODE_LINUX_X64,
    executable_pin_for,
)
from legalforecast.multiharness.local_cli_runtime import LocalCliExecutionService
from legalforecast.multiharness.rootless_podman_boundary import (
    prepare_rootless_podman_boundary,
)


@pytest.mark.skipif(
    os.environ.get("LFB_CLAUDE_SANDBOX_E2E") != "1",
    reason="set LFB_CLAUDE_SANDBOX_E2E=1 for credential-free native Claude startup",
)
def test_actual_claude_refuses_unavailable_sandbox_before_auth_or_model(
    tmp_path: Path,
) -> None:
    located = shutil.which("claude")
    assert located is not None
    executable = Path(located).resolve(strict=True)
    workspace = tmp_path / "workspace"
    auth = tmp_path / "synthetic-auth"
    empty_bin = tmp_path / "empty-bin"
    for directory in (workspace, auth, empty_bin):
        directory.mkdir(mode=0o700)
    alias = empty_bin / "claude"
    alias.symlink_to(executable)
    pin = executable_pin_for(
        alias,
        version=CLAUDE_COMMUNITY_SANDBOX_POLICY_VERSION,
        distribution_kind="standalone-cli",
    )
    assert pin.sha256 == (
        "bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478"
    )
    canary = auth / ".credentials.json"
    canary.write_text("synthetic-not-a-credential", encoding="utf-8")
    canary.chmod(0o600)

    class SyntheticPresence:
        def prove(self, parent_env: object) -> SubscriptionRuntimeAccess:
            del parent_env
            return SubscriptionRuntimeAccess(
                environment=(("CLAUDE_CONFIG_DIR", str(auth)),),
                read_paths=(auth,),
                write_paths=(auth,),
            )

    plan = claude_plan(
        build_claude_invocation_plan(
            prompt="Unused: sandbox startup must refuse before a model request.",
            model="unused",
            required_unit_ids=("synthetic-unit",),
            workspace=workspace,
            output_schema_path=workspace / "schema.json",
            allowed_tools=("Read", "Bash", "Write", "Edit"),
            auth_profile=CONTRIBUTOR_SUBSCRIPTION,
        ),
        auth_root=auth,
    )
    # Keep only the pinned Claude alias in PATH, hiding bwrap/socat discovery.
    # The remaining argv/settings and the execution service are production paths.
    service = LocalCliExecutionService(
        adapter_id="claude-native-startup-e2e",
        adapter_version=CLAUDE_COMMUNITY_SANDBOX_POLICY_VERSION,
        auth_profile=CONTRIBUTOR_SUBSCRIPTION,
        supported_auth_profiles=(CONTRIBUTOR_SUBSCRIPTION,),
        executable_pin=pin,
        parent_env={"PATH": str(empty_bin)},
        filesystem_scope=LINUX_LANDLOCK_FS_SCOPE,
        subscription_presence=SyntheticPresence(),
        filesystem_write_paths=(workspace,),
        run_in_working_directory=True,
    )
    receipt = service.execute(
        RunSpec(
            spec_id="claude-native-required-sandbox",
            argv=plan.argv,
            working_directory=workspace,
            timeout_seconds=30,
        )
    )
    assert receipt.status == "failed", receipt.stderr
    assert receipt.returncode == 1
    assert "sandbox required but unavailable" in receipt.stderr
    assert "sandbox.failIfUnavailable is set" in receipt.stderr
    assert "refusing to start without a working sandbox" in receipt.stderr
    assert not receipt.stdout
    assert canary.read_text(encoding="utf-8") == "synthetic-not-a-credential"


@pytest.mark.skipif(
    os.environ.get("LFB_CLAUDE_SANDBOX_E2E") != "1",
    reason="set LFB_CLAUDE_SANDBOX_E2E=1 for the rootless Claude sandbox",
)
def test_pinned_claude_can_write_workspace_without_auth_proc_or_sockets(
    tmp_path: Path,
) -> None:
    """Test the actual tool launches, even when the CLI itself returns success."""

    located = shutil.which("claude")
    assert located is not None
    executable = Path(located).resolve(strict=True)
    workspace, auth = tmp_path / "workspace", tmp_path / "synthetic-auth"
    for path in (workspace, auth):
        path.mkdir(mode=0o700)
    marker = auth / "dummy.txt"
    marker.write_text("synthetic marker")
    plan = claude_plan(
        build_claude_invocation_plan(
            prompt="Exercise the local dummy files.",
            model="sonnet",
            required_unit_ids=(),
            workspace=workspace,
            output_schema_path=workspace / "schema.json",
            allowed_tools=CLAUDE_CODE_CLEAN_NATIVE_TOOLS,
            auth_profile=CONTRIBUTOR_SUBSCRIPTION,
            json_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
                "additionalProperties": False,
            },
            output_format="stream-json",
            verbose=True,
        ),
        auth_root=auth,
    )
    probe = Path(__file__).with_name("claude_podman_probe.py")
    argv = (str(executable), *plan.argv[1:])
    launch = prepare_rootless_podman_boundary(
        argv,
        execution_cwd=workspace,
        executable=executable,
        executable_sha256=CLAUDE_CODE_LINUX_X64.sha256,
        read_paths=(probe, probe.with_name("claude_stream_fixture.py")),
        write_paths=(workspace, auth),
        container_environment={"CLAUDE_CONFIG_DIR": str(auth)},
    )
    try:
        # Run the server in the same private network namespace as the native CLI.
        start = launch.argv.index("run") + 1
        command = (
            *launch.argv[:start],
            "--network=none",
            *launch.argv[start : -len(argv)],
            "/usr/bin/python3",
            "-Es",
            str(probe),
            *argv,
        )
        launch.revalidate()
        launch.mark_spawn_attempted()
        subprocess.run(command, env=launch.environment, check=True, timeout=90)
    finally:
        launch.close()
    assert (workspace / "ordinary.txt").read_text() == "ready"
    assert marker.read_text() == "synthetic marker"

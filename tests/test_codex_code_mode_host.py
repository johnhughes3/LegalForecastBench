"""Podman admission of the companion executable used by native Codex tools."""

from pathlib import Path

import pytest
from legalforecast.multiharness import rootless_podman_boundary as podman_boundary
from legalforecast.multiharness.local_cli_identity import executable_pin_for


def _backend_double(_name: str) -> tuple[Path, dict[str, str]]:
    return Path("/usr/bin/podman"), {}


def test_code_mode_host_is_an_exact_read_only_pinned_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "bin" / "codex"
    workspace = tmp_path / "workspace"
    auth = tmp_path / "auth"
    for folder in executable.parent, workspace, auth:
        folder.mkdir()
    executable.write_bytes(b"fixture")
    executable.chmod(0o700)
    helper = executable.with_name("codex-code-mode-host")
    helper.write_bytes(b"reviewed")
    helper.chmod(0o700)
    pin = executable_pin_for(executable)
    monkeypatch.setattr(podman_boundary, "resolve_rootless_backend", _backend_double)

    def prepare(*extra_writes: Path) -> podman_boundary.RootlessPodmanLaunch:
        return podman_boundary.prepare_rootless_podman_boundary(
            (str(executable), "exec"),
            execution_cwd=workspace,
            executable=executable,
            executable_sha256=pin.sha256,
            read_paths=(),
            write_paths=(workspace, auth, *extra_writes),
            container_environment={"CODEX_HOME": str(auth)},
        )

    with pytest.raises(podman_boundary.RootlessPodmanBoundaryError, match="unreviewed"):
        prepare()
    monkeypatch.setattr(
        podman_boundary,
        "_CODE_MODE_HOST_BY_CODEX_SHA256",
        {pin.sha256: executable_pin_for(helper).sha256},
    )
    launch = prepare()
    try:
        assert f"type=bind,source={helper},destination={helper},ro=true" in launch.argv
        assert not any(f"source={helper.parent}," in arg for arg in launch.argv)
        launch.revalidate()
        with pytest.raises(
            podman_boundary.RootlessPodmanBoundaryError, match="read-only"
        ):
            prepare(helper)
        helper.chmod(0o600)
        with pytest.raises(
            podman_boundary.RootlessPodmanBoundaryError, match="executable"
        ):
            prepare()
        helper.chmod(0o700)
        helper.write_bytes(b"modified")
        with pytest.raises(podman_boundary.RootlessPodmanBoundaryError, match="digest"):
            launch.revalidate()
        with pytest.raises(podman_boundary.RootlessPodmanBoundaryError, match="digest"):
            prepare()
        helper.unlink()
        with pytest.raises(
            podman_boundary.RootlessPodmanBoundaryError, match="code-mode-host"
        ):
            prepare()
        real_helper = tmp_path / "unmounted"
        real_helper.write_bytes(b"reviewed")
        real_helper.chmod(0o700)
        helper.symlink_to(real_helper)
        with pytest.raises(
            podman_boundary.RootlessPodmanBoundaryError, match="code-mode-host"
        ):
            prepare()
    finally:
        launch.close()

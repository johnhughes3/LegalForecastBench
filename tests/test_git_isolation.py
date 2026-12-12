"""A Git hook can export the caller's repository into a pytest subprocess."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_temporary_repository_cannot_write_to_callers_checkout(tmp_path: Path) -> None:
    # Exercise an actual init/add/commit fixture with every destination pointing
    # into a disposable directory, even if the isolation regresses.
    caller = tmp_path / "caller"
    caller.mkdir()
    suite = Path(__file__).parent
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--basetemp",
            str(tmp_path / "nested"),
            "test_paper_build.py::test_publish_working_copy_commits_only_a_changed_pdf",
        ],
        cwd=suite,
        env={
            **os.environ,
            "PYTEST_ADDOPTS": "",
            "GIT_DIR": str(caller / ".git"),
            "GIT_WORK_TREE": str(caller),
            "GIT_INDEX_FILE": str(caller / "index"),
        },
        check=True,
    )
    assert not list(caller.iterdir())

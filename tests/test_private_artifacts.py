"""Adversarial publication tests shared by every benchmark harness."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
from legalforecast.private_artifacts import envelope, keys, transfer

_REPO = "owner/benchmark"
_ARTIFACT = "locked-run-state-future-cell-attempt-2"
_KEY = b"PRIVATE_KEY_NEVER_PUBLISH_000000"
_WRAPPED = keys.public_bundle(base64.b64encode(b"test-only ciphertext").decode(), _KEY)
_SECRET = "CANARY_UNKNOWN_PROVIDER_ENV_81A59BD1"
_CASE = "CANARY_UNPUBLISHED_FULL_CASE_83A72CD6"


@pytest.fixture(autouse=True)
def _runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def decrypt(scope: keys.RunScope, wrapped: str) -> bytes:
        assert scope == keys.RunScope(_REPO, 123, 1)
        assert wrapped == _WRAPPED
        return _KEY

    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": _REPO,
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "RUNNER_TEMP": str(tmp_path),
        "LFB_KEY_ATTEMPT": "1",
        "LFB_WRAPPED_KEY": _WRAPPED,
        "LFB_ARTIFACT_NAME": _ARTIFACT,
        "LFB_MISSING": "error",
        "FUTURE_PROVIDER_TOKEN": _SECRET,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(keys, "unwrap", decrypt)


def _zip(members: dict[str, bytes]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return data.getvalue()


def _stage(paths: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LFB_PATHS", paths)
    transfer.stage()
    output = Path(os.environ["GITHUB_OUTPUT"]).read_text()
    assert output.startswith("file=") and output.count("\n") == 1
    staged = Path(output.removeprefix("file=").strip())
    assert staged.name == "sealed.lfb"
    assert list(staged.parent.iterdir()) == [staged]
    return staged


@pytest.mark.parametrize(
    "harness",
    [
        "openai",
        "anthropic",
        "gemini",
        "gateway",
        "hermes",
        "claude",
        "openclaw",
        "jev",
        "recovery",
        "unregistered-next-harness",
    ],
)
def test_full_upload_and_nested_archives_are_opaque_and_replayable(
    harness: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / harness
    raw = json.dumps({"unknown_field": _CASE, "env": {"future": _SECRET}}).encode()
    members = {
        "state.json": raw,
        "receipts/success.json": raw,
        f"{harness}/private-logs/{_SECRET}.log": raw,
        "transcripts/provider.jsonl": raw,
        "ledger.sqlite3": b"SQLite format 3\0" + raw,
        "runner-failure.log": raw,
        "artifacts/documents/case.txt": _CASE.encode(),
        "future-extension/no-suffix": raw,
        "123.zip": _zip({"raw-output": raw}),
    }
    for name, value in members.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    staged = _stage(str(source), monkeypatch)
    ciphertext = staged.read_bytes()
    # Test the actual member under compression, not just compressed bytes.
    outer = _zip({staged.name: ciphertext})
    out, err = capsys.readouterr()
    exposed = ciphertext + outer + (out + err).encode()
    for marker in (
        _SECRET.encode(),
        _CASE.encode(),
        _KEY,
        b"private-logs",
        b"ledger.sqlite3",
        b"FUTURE_PROVIDER_TOKEN",
        b"raw-output",
    ):
        assert marker not in exposed and base64.b64encode(marker) not in exposed
    inner = envelope.open_archive(outer, _REPO, run_id=123, name=_ARTIFACT)
    with zipfile.ZipFile(io.BytesIO(inner)) as restored:
        assert {k: restored.read(k) for k in restored.namelist()} == members
    target = tmp_path / "received"
    transfer.restore(staged.parent, target, _ARTIFACT)
    assert {
        p.relative_to(target).as_posix(): p.read_bytes()
        for p in target.rglob("*")
        if p.is_file()
    } == members


def test_selection_preserves_paths_and_skips_missing_optional_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    (source / "receipts").mkdir(parents=True)
    (source / "receipts/one").write_bytes(b"one")
    (source / "state.json").write_bytes(b"two")
    (source / "unselected").write_bytes(b"skip")
    staged = _stage(
        "\n".join(
            str(source / name) for name in ("state.json", "receipts", "optional.log")
        ),
        monkeypatch,
    )
    transfer.restore(staged.parent, tmp_path / "out", _ARTIFACT)
    assert (tmp_path / "out/receipts/one").read_bytes() == b"one"
    assert (tmp_path / "out/state.json").read_bytes() == b"two"
    assert not (tmp_path / "out/unselected").exists()


def test_no_restored_cells_has_no_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LFB_MISSING", "ignore")
    monkeypatch.setenv("LFB_PATHS", str(tmp_path / "absent/*.zip"))
    transfer.stage()
    assert not (tmp_path / "output").exists()
    with pytest.raises(ValueError):
        monkeypatch.setenv("LFB_MISSING", "error")
        transfer.stage()
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("link", ["hard", "soft", "directory"])
def test_linked_input_cannot_capture_host_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    link: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    secret = tmp_path / "secret"
    secret.write_text(_SECRET)
    if link == "hard":
        (source / "alias").hardlink_to(secret)
    else:
        (source / "alias").symlink_to(tmp_path if link == "directory" else secret)
    with pytest.raises((OSError, ValueError)):
        _stage(str(source), monkeypatch)
    assert not (tmp_path / "output").exists()


def test_encrypt_after_loss_of_cloud_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "finished"
    source.write_text(_CASE)

    def offline_only(*_: object) -> bytes:
        pytest.fail("cloud login after spend")

    with monkeypatch.context() as offline:
        offline.setattr(keys, "unwrap", offline_only)
        staged = _stage(str(source), offline)
        sealed = staged.read_bytes()
        assert _CASE.encode() not in sealed
        assert envelope.seal(b"same", _ARTIFACT) != envelope.seal(b"same", _ARTIFACT)
    transfer.restore(staged.parent, tmp_path / "recovered", _ARTIFACT)
    assert (tmp_path / "recovered/finished").read_text() == _CASE


def test_no_plaintext_fallback_or_exception_detail_after_key_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(*args: object) -> bytes:
        raise ValueError(_SECRET)

    source = tmp_path / "input"
    source.write_text(_CASE)
    monkeypatch.setattr(keys, "recipient", refuse)
    monkeypatch.setenv("LFB_PATHS", str(source))
    monkeypatch.setattr("sys.argv", ["transfer", "stage"])
    with pytest.raises(SystemExit) as failure:
        transfer.main()
    assert _SECRET not in str(failure.value)
    assert capsys.readouterr() == ("", "")
    assert not (tmp_path / "output").exists()
    assert not list(tmp_path.rglob("sealed.lfb"))


def test_strict_source_binding_and_no_mixed_plaintext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "input"
    source.write_text(_CASE)
    blob = _stage(str(source), monkeypatch).read_bytes()
    (tmp_path / "output").unlink()
    assert _stage(str(source), monkeypatch).read_bytes() != blob
    outer = _zip({"sealed.lfb": blob})
    for repo, run, name in [
        ("other/repo", 123, _ARTIFACT),
        (_REPO, 124, _ARTIFACT),
        (_REPO, 123, "different"),
    ]:
        with pytest.raises(ValueError):
            envelope.open_archive(outer, repo, run_id=run, name=name)
    for corrupted in [
        blob[:-1],
        blob[1:],
        blob[:20],
        blob[:-1] + bytes([blob[-1] ^ 1]),
    ]:
        with pytest.raises(ValueError):
            envelope.open_archive(_zip({"sealed.lfb": corrupted}), _REPO)
    with pytest.raises(ValueError):
        envelope.open_archive(_zip({"sealed.lfb": blob, "extra": b"bad"}), _REPO)
    monkeypatch.delenv("GITHUB_ACTIONS")
    with pytest.raises(ValueError):
        envelope.open_archive(outer, _REPO)
    legacy = _zip({"ledger.sqlite3": b"historical"})
    assert envelope.open_archive(legacy, _REPO) == legacy


def test_every_private_workflow_selection_round_trips_with_hostile_contents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise the real YAML paths, including nested ZIPs and failure-only files."""
    import yaml

    workflows = pytestconfig.rootpath / ".github/workflows"
    # Intentionally omit the release evidence for this synthetic failed run.
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "unavailable"))
    total = 0
    for workflow in sorted(workflows.glob("*.y*ml")):
        for job in yaml.safe_load(workflow.read_bytes())["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses") != "./.github/actions/upload-private-artifact":
                    continue
                total += 1
                inputs = step["with"]
                name = (
                    inputs["name"]
                    .replace("${{ github.run_id }}", "123")
                    .replace("${{ github.run_attempt }}", "2")
                    .replace("${{ matrix.provider }}", "unknown")
                    .replace("${{ matrix.cell_id_slug }}", "f" * 64)
                )
                sandbox = tmp_path / str(total)
                selected: list[str] = []
                expected: dict[str, bytes] = {}
                paths = inputs["path"].strip().splitlines()
                for raw in paths:
                    raw = raw.replace("${{ runner.temp }}/", "/tmp/lfb-runner/")
                    assert raw.startswith("/tmp/lfb-") and ".." not in raw
                    path = sandbox / raw.removeprefix("/tmp/")
                    selected.append(str(path))
                    content = json.dumps({"env": _SECRET, "document": _CASE}).encode()
                    if path.name == "*.zip":
                        path = path.with_name("e" * 64 + ".zip")
                        content = _zip({"unrecognized.trace": content})
                    elif not path.suffix:
                        path = path / f"{_SECRET}-provider-private.bin"
                    path.parent.mkdir(exist_ok=True, parents=True)
                    path.write_bytes(content)
                    relative = path.relative_to(sandbox).parts[1:]
                    member = path.name if len(paths) == 1 else "/".join(relative)
                    expected[member] = content
                monkeypatch.setenv("GITHUB_OUTPUT", str(sandbox / "output"))
                monkeypatch.setenv("LFB_ARTIFACT_NAME", name)
                monkeypatch.setenv("LFB_MISSING", inputs["if-no-files-found"])
                sealed = _stage("\n".join(selected), monkeypatch)
                exposed = sealed.read_bytes()
                for marker in (_SECRET.encode(), _CASE.encode(), _KEY):
                    assert marker not in exposed
                transfer.restore(sealed.parent, sandbox / "restore", name)
                recovered = {
                    p.relative_to(sandbox / "restore").as_posix(): p.read_bytes()
                    for p in (sandbox / "restore").rglob("*")
                    if p.is_file()
                }
                assert recovered == expected
    assert total >= 17
    out, err = capsys.readouterr()
    assert _SECRET not in out + err and _CASE not in out + err


def _restore_module(pytestconfig: pytest.Config) -> ModuleType:
    script = pytestconfig.rootpath / ".github/scripts/restore-forecast-state.py"
    spec = importlib.util.spec_from_file_location("restore_private", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_block_replay_after_latest_checkpoint_authentication_fails(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _restore_module(pytestconfig)
    sealed = envelope.seal(_zip({"ledger.sqlite3": b"charged"}), _ARTIFACT)
    damaged = sealed[:-1] + bytes([sealed[-1] ^ 1])
    data = _zip({"sealed.lfb": damaged})
    downloads: list[int] = []

    def download(artifact_id: int, dest: Path) -> None:
        downloads.append(artifact_id)
        dest.write_bytes(data)

    metadata = tmp_path / "current.json"
    entries = [
        {
            "name": f"locked-run-state-future-cell-attempt-{i}",
            "id": i,
            "created_at": "2026-01-01T00:00:00Z",
        }
        for i in (1, 2)
    ]
    metadata.write_text(json.dumps([{"artifacts": entries}]))
    monkeypatch.setattr(module, "_download_artifact", download)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    monkeypatch.setenv("METADATA_PATH", str(metadata))
    monkeypatch.setenv("PROVIDER", "future")
    monkeypatch.setenv("CELL_ID_SLUG", "cell")
    monkeypatch.setenv("CELL_ID", "cell")
    with pytest.raises(RuntimeError, match="private checkpoint"):
        module.restore()
    assert downloads == [2]


def test_same_run_cache_never_accepts_a_legacy_zip() -> None:
    legacy = _zip({"jev-summaries.json": _CASE.encode()})
    with pytest.raises(ValueError, match="unsealed"):
        envelope.open_archive(legacy, _REPO, run_id=123, allow_legacy=False)


@pytest.mark.parametrize("count", [0, 1, 2])
def test_downloaded_cells_restore_into_named_directories(
    tmp_path: Path, count: int
) -> None:
    """The pinned download action flattens a single pattern match."""
    downloads = tmp_path / "downloads"
    destination = tmp_path / "opened"
    expected: dict[str, bytes] = {}
    for index in range(count):
        slug = f"cell-{index}"
        name = f"locked-run-state-future-{slug}-attempt-2"
        state = json.dumps(
            {
                "provider": "future",
                "cell_id_slug": slug,
                "run_id": "123",
                "run_attempt": 2,
            }
        ).encode()
        expected[name] = state
        payload = _zip({"state.json": state, "transcripts/one": _CASE.encode()})
        root = downloads / name if count > 1 else downloads
        root.mkdir(parents=True)
        (root / envelope.MEMBER).write_bytes(envelope.seal(payload, name))
    transfer.restore_cells(downloads, destination)
    assert {
        d.name: (d / "state.json").read_bytes() for d in destination.iterdir()
    } == expected
    for name in expected:
        assert (destination / name / "transcripts/one").read_text() == _CASE


@pytest.mark.parametrize("wrong", ["inputs", "locked-run-state-future-other-attempt-2"])
def test_flat_download_requires_the_actual_cell_identity(
    tmp_path: Path, wrong: str
) -> None:
    state = json.dumps(
        {
            "provider": "future",
            "cell_id_slug": "cell",
            "run_id": "123",
            "run_attempt": 2,
        }
    ).encode()
    source = tmp_path / "source"
    source.mkdir()
    (source / envelope.MEMBER).write_bytes(
        envelope.seal(_zip({"state.json": state}), wrong)
    )
    with pytest.raises(ValueError, match="identity"):
        transfer.restore_cells(source, tmp_path / "opened")
    assert not list((tmp_path / "opened").iterdir())


def test_writer_enforces_the_same_header_bound_as_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(envelope, "_MAX_HEADER_END", 10)
    source = tmp_path / "source"
    source.write_text(_CASE)
    with pytest.raises(ValueError, match="oversized"):
        _stage(str(source), monkeypatch)
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("bundled", [False, True])
def test_protected_recovery_reads_a_previous_runs_sealed_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    bundled: bool,
) -> None:
    """Exercise the real restore script and its source-state validation."""
    module = _restore_module(pytestconfig)
    name = "restored-forecast-state-123-attempt-2" if bundled else _ARTIFACT
    status = b'{"status":"completed"}'
    cell = _zip(
        {
            "state.json": (
                b'{"cell_id":"cell","provider":"future","run_id":"123",'
                b'"run_attempt":2,"status":"completed"}'
            ),
            "failure-summary.json": status,
            "run-summary.json": status,
            "receipts/cell.json": b"{}",
            "ledger.sqlite3": b"opaque-ledger-evidence",
            "transcripts/cell.json": _CASE.encode(),
        }
    )
    body = _zip({"cell.zip": cell}) if bundled else cell
    sealed = _zip({envelope.MEMBER: envelope.seal(body, name)})

    def download(identifier: int, archive: Path) -> None:
        assert identifier == 42
        archive.write_bytes(sealed)

    monkeypatch.setattr(module, "_download_artifact", download)
    monkeypatch.setenv("GITHUB_RUN_ID", "987")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("CELL_ID_SLUG", "cell")
    if bundled:
        root = module._restore_bundle(
            [{"name": name, "id": 42}], "future", "cell", "123", 2
        )
    else:
        root, attempt = module._restore_candidates(
            [(2, "", 42)],
            provider="future",
            cell_id="cell",
            source_run_id="123",
            source_attempt=2,
        )
        assert attempt == 2
    assert (root / "transcripts/cell.json").read_text() == _CASE
    assert (root / "ledger.sqlite3").read_bytes() == b"opaque-ledger-evidence"

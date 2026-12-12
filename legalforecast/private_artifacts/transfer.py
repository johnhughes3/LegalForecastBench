"""Stage only an encrypted file for upload, or open one in a protected job."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

from legalforecast.artifact_archive import extract_artifact
from legalforecast.immutable_io import read_single_link_file
from legalforecast.private_artifacts import envelope, keys
from legalforecast.private_artifacts.selection import pack


def stage() -> None:
    """Export a single literal path only after successful authenticated sealing."""
    payload = pack(os.environ["LFB_PATHS"])
    if payload is None:
        if os.environ["LFB_MISSING"] == "ignore":
            return
        if os.environ["LFB_MISSING"] == "warn":
            print("::warning::No private checkpoint was produced")
            return
        raise ValueError("no private transfer files")
    name = os.environ["LFB_ARTIFACT_NAME"]
    scope = keys.RunScope.current()
    projection = None
    if name == f"official-forecast-results-{scope.run_id}-{scope.run_attempt}":
        from legalforecast.runner.recovery_projection import project_results

        try:
            projection = project_results(payload, scope)
        except Exception:
            # Evidence from an interrupted job is valuable even if no validated
            # plan can be projected. Never publish unvalidated fields or errors.
            print("::warning::No local recovery summary. Use protected recovery.")
    sealed = envelope.seal(payload, name, projection=projection)
    folder = tempfile.mkdtemp(prefix="private-upload-", dir=os.environ["RUNNER_TEMP"])
    target = Path(folder) / envelope.MEMBER
    with target.open("xb") as stream:
        stream.write(sealed)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"file={target}", file=output)


def _single_member(source: Path) -> bytes:
    sealed = source / envelope.MEMBER
    if source.is_symlink() or list(source.iterdir()) != [sealed]:
        raise ValueError("expected one sealed artifact")
    return read_single_link_file(sealed, label="transfer")


def restore(source: Path, destination: Path, name: str) -> None:
    """Require sealed bytes for same-run transfers, including failed job reruns."""
    scope = keys.RunScope.current()
    blob = _single_member(source)
    payload = envelope.unseal(blob, scope.repository, run_id=scope.run_id, name=name)
    extract_artifact(payload, destination)


def restore_cells(source: Path, destination: Path) -> None:
    """Restore the per-artifact directories produced by a matrix download."""
    destination.mkdir(parents=True, exist_ok=False)
    if (source / envelope.MEMBER).exists():
        # actions/download-artifact flattens a single pattern match even
        # when merge-multiple is false. Keep the same layout for fan-in.
        name, payload = envelope.open_single_cell(_single_member(source))
        extract_artifact(payload, destination / name)
    elif source.exists():
        for entry in source.iterdir():
            if not entry.name.startswith("locked-run-state-"):
                raise ValueError("unexpected matrix artifact")
            restore(entry, destination / entry.name, entry.name)


def verify() -> None:
    """Exercise a synthetic single-cell handoff under a protected consumer role."""
    scope = keys.RunScope.current()
    name = f"locked-run-state-synthetic-sample-attempt-{scope.run_attempt}"
    state = json.dumps(
        {
            "provider": "synthetic",
            "cell_id_slug": "sample",
            "run_id": str(scope.run_id),
            "run_attempt": scope.run_attempt,
        }
    ).encode()
    marker = os.urandom(64)
    with tempfile.TemporaryDirectory() as directory:
        source, encoded, restored = (
            Path(directory) / d for d in ("source", "encoded", "restored")
        )
        source.mkdir()
        (source / "state.json").write_bytes(state)
        (source / "transcript").write_bytes(marker)
        payload = pack(str(source))
        if not payload:
            raise ValueError("empty test checkpoint")
        encoded.mkdir()
        sealed = envelope.seal(payload, name)
        if marker in sealed:
            raise ValueError("unexpected plaintext")
        (encoded / envelope.MEMBER).write_bytes(sealed)
        restore_cells(encoded, restored)
        for file in source.iterdir():
            if (restored / name / file.name).read_bytes() != file.read_bytes():
                raise ValueError("checkpoint round trip failed")


def main() -> None:
    """Keep provider diagnostics, environment and filenames out of public logs."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("stage", help="Export the single encrypted upload file")
    commands.add_parser(
        "verify", help="Round-trip a synthetic checkpoint without uploads"
    )
    for mode in ("restore", "restore-cells"):
        command = commands.add_parser(mode, help="Open protected inputs in a new tree")
        command.add_argument("source", type=Path, help="Downloaded encrypted files")
        command.add_argument("destination", type=Path, help="Fresh job-local directory")
        if mode == "restore":
            command.add_argument("name", help="Expected GitHub artifact name")
    args = parser.parse_args()
    try:
        if args.mode == "stage":
            stage()
        elif args.mode == "verify":
            verify()
        elif args.mode == "restore":
            restore(args.source, args.destination, args.name)
        else:
            restore_cells(args.source, args.destination)
    except Exception:
        raise SystemExit(
            "Private artifact transfer failed. No fallback is allowed."
        ) from None


if __name__ == "__main__":
    main()

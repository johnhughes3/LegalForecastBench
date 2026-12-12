"""Issue one wrapped key for a protected run, with no plaintext job outputs."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)

from legalforecast.artifact_archive import metadata_object


@dataclass(frozen=True)
class RunScope:
    """Bind a data key to its issuing workflow run and attempt."""

    repository: str
    run_id: int
    run_attempt: int

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", self.repository)
            or type(self.run_id) is not int
            or type(self.run_attempt) is not int
            or self.run_id <= 0
            or self.run_attempt <= 0
        ):
            raise ValueError("invalid private artifact issuer")

    def context(self) -> str:
        """KMS requires this exact context again on every decryption."""
        return json.dumps(
            {
                "purpose": "legalforecast-private-artifact",
                "repository": self.repository,
                "run_id": str(self.run_id),
                "run_attempt": str(self.run_attempt),
            }
        )

    @classmethod
    def current(cls) -> RunScope:
        """Use the runner identity, never a dispatch-supplied repository."""
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise ValueError("private benchmark files require the protected workflow")
        return cls(
            os.environ["GITHUB_REPOSITORY"],
            int(os.environ["GITHUB_RUN_ID"]),
            int(os.environ["GITHUB_RUN_ATTEMPT"]),
        )


def _aws(*args: str) -> dict[str, object]:
    # Neither the SDK output nor provider diagnostics belong in a job log.
    try:
        result = subprocess.run(
            ["aws", *args, "--output", "json", "--no-cli-pager"],
            capture_output=True,
            check=True,
            timeout=60,
        )
        return metadata_object(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError(f"protected artifact {args[1]} failed") from None


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("missing protected artifact key metadata")
    return value


def _archive_key(scope: RunScope, bucket: str) -> str:
    # Reuse the KMS key already protecting this repository's private ZIPs.
    # No new key ID, secret, policy grant or public configuration is needed.
    prefix = f"reports/github-artifacts/multi-ablation/{scope.repository}/artifacts/"
    listing = _aws(
        "s3api",
        "list-objects-v2",
        "--bucket",
        bucket,
        "--prefix",
        prefix,
        "--max-keys",
        "1",
        "--no-paginate",
    )
    entries = listing.get("Contents")
    if not isinstance(entries, list) or len(cast(list[object], entries)) != 1:
        raise ValueError("no protected archive object for KMS key discovery")
    entry = metadata_object(cast(list[object], entries)[0])
    key = _text(entry.get("Key"))
    if not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]*\.zip", key):
        raise ValueError("invalid protected archive reference")
    head = _aws("s3api", "head-object", "--bucket", bucket, "--key", key)
    if head.get("ServerSideEncryption") not in {"aws:kms", "aws:kms:dsse"}:
        raise ValueError("archive lacks KMS encryption")
    return _text(head.get("SSEKMSKeyId"))


def _plain(result: dict[str, object]) -> bytes:
    key = base64.b64decode(_text(result.get("Plaintext")), validate=True)
    if len(key) != 32:
        raise ValueError("invalid private artifact data key")
    return key


def public_bundle(ciphertext: str, seed: bytes) -> str:
    """Keep the KMS-wrapped private seed and its public recipient together."""
    recipient = X25519PrivateKey.from_private_bytes(seed).public_key()
    public = base64.b64encode(recipient.public_bytes_raw()).decode("ascii")
    return f"{ciphertext}.{public}"


def recipient(bundle: str) -> X25519PublicKey:
    """The issuer verifies this value once, before passing it to uploaders."""
    ciphertext, _, public = bundle.partition(".")
    if not 0 < len(ciphertext) <= 8192 or not base64.b64decode(
        ciphertext, validate=True
    ):
        raise ValueError("invalid wrapped key")
    return X25519PublicKey.from_public_bytes(base64.b64decode(public, validate=True))


def unwrap(scope: RunScope, wrapped: str) -> bytes:
    """Obtain the run key in memory under the current protected OIDC role."""
    recipient(wrapped)
    ciphertext = wrapped.partition(".")[0]
    seed = _plain(
        _aws(
            "kms",
            "decrypt",
            "--ciphertext-blob",
            ciphertext,
            "--cli-binary-format",
            "base64",
            "--encryption-context",
            scope.context(),
        )
    )
    if not hmac.compare_digest(public_bundle(ciphertext, seed), wrapped):
        raise ValueError("private transfer recipient mismatch")
    return seed


def issue(scope: RunScope, bucket: str, output: Path) -> None:
    """Verify the transfer recipient and KMS round trip before any paid work."""
    key_id = _archive_key(scope, bucket)
    generated = _aws(
        "kms",
        "generate-data-key",
        "--key-id",
        key_id,
        "--key-spec",
        "AES_256",
        "--encryption-context",
        scope.context(),
    )
    wrapped = public_bundle(_text(generated.get("CiphertextBlob")), _plain(generated))
    if not hmac.compare_digest(_plain(generated), unwrap(scope, wrapped)):
        raise ValueError("private artifact key readback mismatch")
    with output.open("a", encoding="utf-8") as stream:
        stream.write(f"wrapped={wrapped}\n")


def main() -> None:
    """Issue or verify a run-bound key on a protected runner."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=("issue", "verify"),
        help="Write KMS ciphertext to the job output or test consumer decryption",
    )
    args = parser.parse_args()
    scope = RunScope.current()
    if args.operation == "verify":
        issuer = RunScope(
            scope.repository, scope.run_id, int(os.environ["LFB_KEY_ATTEMPT"])
        )
        unwrap(issuer, os.environ["LFB_WRAPPED_KEY"])
    else:
        issue(
            scope, os.environ["LFB_RESULTS_BUCKET"], Path(os.environ["GITHUB_OUTPUT"])
        )


if __name__ == "__main__":
    main()

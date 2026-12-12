"""Read immutable GitHub backups through a shared S3 client on protected CI."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from urllib3.exceptions import HTTPError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


class ArchiveReadError(ValueError):
    """Content-free reason an archive object could not be verified."""


def read_client() -> S3Client:
    """Create one client before starting worker threads, after GitHub downloads."""
    # The installed stubs type S3 precisely, but omit unrelated AWS services.
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "s3",
        region_name=os.environ.get("AWS_REGION"),
        config=Config(
            connect_timeout=10,
            read_timeout=60,
            retries={"mode": "standard", "total_max_attempts": 4},
        ),
    )


def _read(
    client: S3Client,
    bucket: str,
    key: str,
    size: int,
    digest: str,
) -> str | None:
    try:
        deadline = monotonic() + 900
        item = client.get_object(Bucket=bucket, Key=key)
        with closing(item["Body"]) as body:
            if item.get("Expiration"):
                raise ArchiveReadError("scheduled expiration")
            # Preserve the create-only writer's exact metadata and size
            # requirements while avoiding a separate HEAD for every reuse.
            if item.get("ContentLength") != size or item.get("Metadata") != {
                "sha256": digest
            }:
                raise ArchiveReadError("size or digest metadata mismatch")
            received = 0
            computed = hashlib.sha256()
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                # Socket timeouts alone cannot bound a trickling response.
                if monotonic() > deadline:
                    raise ArchiveReadError("object read deadline exceeded")
                received += len(chunk)
                if received > size:
                    raise ArchiveReadError("object too large")
                computed.update(chunk)
            if received != size or computed.hexdigest() != digest:
                raise ArchiveReadError("stored bytes mismatch")
            return computed.hexdigest()
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if (
            code == "NoSuchKey"
            and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
        ):
            return None
        if code in {"AccessDenied", "SlowDown", "RequestTimeout", "NoSuchBucket"}:
            raise ArchiveReadError(f"object read refused ({code})") from None
        raise ArchiveReadError("object read refused") from None
    # StreamingBody can surface unwrapped transport errors after a successful GET.
    except (BotoCoreError, HTTPError, OSError, KeyError):
        raise ArchiveReadError("incomplete object read") from None


def verify_or_create(
    client: S3Client,
    bucket: str,
    key: str,
    source: Path,
    digest: str,
    upload: Callable[[str, Path, str], None],
) -> str:
    """Reuse a verified object or create a missing object and verify the result."""
    if source.is_symlink() or not source.is_file():
        raise ArchiveReadError("invalid local object")
    size = source.stat().st_size
    actual = _read(client, bucket, key, size, digest)
    if actual is not None:
        return actual
    # Only NoSuchKey can reach the existing conditional create and race
    # reconciliation path. Failed checks never trigger a replacement write.
    upload(bucket, source, key)
    actual = _read(client, bucket, key, size, digest)
    if actual is None:
        raise ArchiveReadError("object absent after write")
    return actual

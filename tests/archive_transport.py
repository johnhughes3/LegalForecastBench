"""In-memory GitHub and S3 services for the two archive phases."""

import hashlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from legalforecast import archive_store
from legalforecast import artifact_archive as archive
from urllib3.exceptions import SSLError


def artifact(identifier: int, expired: bool = False) -> dict[str, object]:
    return {
        "id": identifier,
        "name": "same-name",
        "digest": "sha256:" + hashlib.sha256(b"opaque-zip-bytes").hexdigest(),
        "size_in_bytes": len(b"opaque-zip-bytes"),
        "expired": expired,
        "workflow_run": {"id": 42},
    }


def install_transport(
    monkeypatch: pytest.MonkeyPatch,
    fail: int | None = None,
    *,
    objects: dict[str, bytes] | None = None,
    fault: str | None = None,
) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    stored = objects if objects is not None else {}

    class BrokenStream(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if self.tell():
                raise SSLError("DO_NOT_LOG_TLS_DIAGNOSTIC")
            return super().read(1)

    class Reader:
        def close(self) -> None:
            pass

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
            assert Bucket == "test-bucket"
            calls.append((["s3", Key], {}))
            if Key not in stored:
                raise ClientError(
                    {
                        "Error": {"Code": "NoSuchKey"},
                        "ResponseMetadata": {
                            "HTTPStatusCode": 404,
                            "HostId": "",
                            "RequestId": "test",
                            "HTTPHeaders": {},
                            "RetryAttempts": 0,
                        },
                    },
                    "GetObject",
                )
            payload = stored[Key]
            item: dict[str, object] = {
                "Metadata": {"sha256": hashlib.sha256(payload).hexdigest()},
                "ContentLength": len(payload),
            }
            if Key.endswith(("/1.zip", "/1.json")):
                pointer = Key.endswith(".json")
                if fault == ("pointer-unavailable" if pointer else "unavailable"):
                    raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
                if fault == ("pointer-expires" if pointer else "expires"):
                    item["Expiration"] = "expiry-date=scheduled"
                if fault == ("pointer" if pointer else "zip"):
                    payload = bytes([payload[0] ^ 1]) + payload[1:]
            reader = (
                BrokenStream
                if fault == "tls" and Key.endswith("/1.zip")
                else io.BytesIO
            )
            item["Body"] = StreamingBody(reader(payload), len(payload))
            return item

    monkeypatch.setattr(archive_store, "read_client", Reader)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        if "rate_limit" in argv:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"remaining": 1000, "reset": 9999999999})
            )
        if "--paginate" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    [
                        {
                            "total_count": 3,
                            "artifacts": [artifact(1), artifact(2, expired=True)],
                        },
                        {"total_count": 3, "artifacts": [artifact(3)]},
                    ]
                ),
            )
        if argv[0] == "bash":
            stored[argv[-1]] = Path(argv[-2]).read_bytes()
        if argv[0] == "gh":
            if argv[-1].endswith(f"/{fail}/zip"):
                raise subprocess.CalledProcessError(
                    410, argv, stderr=b"artifact unavailable"
                )
            kwargs["stdout"].write(b"opaque-zip-bytes")
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(archive.subprocess, "run", run)
    return calls

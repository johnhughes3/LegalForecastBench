"""Real S3 client serialization and streaming readback under an offline stub."""

from __future__ import annotations

import hashlib
import io
from contextlib import closing
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from legalforecast import archive_store
from legalforecast.archive_store import read_client, verify_or_create

_PAYLOAD = b"private archive bytes"
_SHA = hashlib.sha256(_PAYLOAD).hexdigest()
_EXPECTED = {"Bucket": "test-bucket", "Key": "opaque.zip"}


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    # Do not resolve live credentials, even on a development machine with a profile.
    session = boto3.Session(
        region_name="us-east-1",
        aws_access_key_id="offline",
        aws_secret_access_key="offline",
    )
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", session)


def _response(**overrides: object) -> dict[str, object]:
    return {
        "ContentLength": len(_PAYLOAD),
        "Metadata": {"sha256": _SHA},
        "Body": StreamingBody(io.BytesIO(_PAYLOAD), len(_PAYLOAD)),
        **overrides,
    }


@pytest.mark.parametrize("exists", [True, False])
def test_one_get_verifies_reuse_and_new_objects_are_read_back(
    tmp_path: Path,
    offline: None,
    exists: bool,
) -> None:
    path = tmp_path / "original"
    path.write_bytes(_PAYLOAD)
    uploads: list[str] = []

    def put(bucket: str, source: Path, key: str) -> None:
        assert bucket == "test-bucket" and source == path
        uploads.append(key)

    with closing(read_client()) as client, Stubber(client) as stub:
        if not exists:
            stub.add_client_error(
                "get_object",
                service_error_code="NoSuchKey",
                http_status_code=404,
                expected_params=_EXPECTED,
            )
        stub.add_response("get_object", _response(), _EXPECTED)
        assert (
            verify_or_create(client, "test-bucket", "opaque.zip", path, _SHA, put)
            == _SHA
        )
        stub.assert_no_pending_responses()
        assert uploads == ([] if exists else ["opaque.zip"])


@pytest.mark.parametrize(
    "fault",
    [
        "denied",
        "wrong-bucket",
        "expired",
        "content",
        "length",
        "metadata",
        "extra",
        "absent-after-write",
        "truncated",
        "timeout",
    ],
)
def test_refuse_unverified_object_without_replacing_it(
    tmp_path: Path,
    offline: None,
    fault: str,
) -> None:
    path = tmp_path / "original"
    path.write_bytes(_PAYLOAD)
    uploads: list[str] = []

    def put(bucket: str, source: Path, key: str) -> None:
        uploads.append(key)

    with closing(read_client()) as client, Stubber(client) as stub:
        if fault in {"denied", "wrong-bucket", "timeout"}:
            code, status = {
                "denied": ("AccessDenied", 403),
                "wrong-bucket": ("NoSuchBucket", 404),
                "timeout": ("RequestTimeout", 408),
            }[fault]
            stub.add_client_error(
                "get_object",
                service_error_code=code,
                http_status_code=status,
                service_message="DO_NOT_LOG_PROVIDER_MESSAGE",
                expected_params=_EXPECTED,
            )
        elif fault == "absent-after-write":
            for _ in range(2):
                stub.add_client_error(
                    "get_object",
                    service_error_code="NoSuchKey",
                    http_status_code=404,
                    expected_params=_EXPECTED,
                )
        else:
            bad: dict[str, dict[str, object]] = {
                "expired": {"Expiration": "expiry-date=scheduled"},
                "content": {
                    "Body": StreamingBody(
                        io.BytesIO(b"x" * len(_PAYLOAD)), len(_PAYLOAD)
                    )
                },
                "length": {"ContentLength": 2},
                "metadata": {"Metadata": {"sha256": "b" * 64}},
                "extra": {"Metadata": {"sha256": _SHA, "untrusted": "untrusted"}},
                "truncated": {
                    "Body": StreamingBody(io.BytesIO(_PAYLOAD[:-1]), len(_PAYLOAD))
                },
            }
            stub.add_response("get_object", _response(**bad[fault]), _EXPECTED)
        with pytest.raises(ValueError) as error:
            verify_or_create(client, "test-bucket", "opaque.zip", path, _SHA, put)
        assert "DO_NOT_LOG_PROVIDER_MESSAGE" not in str(error.value)
        assert uploads == (["opaque.zip"] if fault == "absent-after-write" else [])
        stub.assert_no_pending_responses()


def test_consumer_uses_configured_workflow_region(
    offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    with closing(read_client()) as client:
        assert client.meta.region_name == "us-west-2"


def test_progress_cannot_extend_read_forever(
    offline: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    times = iter((100.0, 1001.0))
    monkeypatch.setattr(archive_store, "monotonic", times.__next__)
    path = tmp_path / "input"
    path.write_bytes(_PAYLOAD)

    def refuse_upload(bucket: str, source: Path, key: str) -> None:
        pytest.fail("slow reads must not be treated as missing objects")

    with closing(read_client()) as client, Stubber(client) as stub:
        stub.add_response("get_object", _response(), _EXPECTED)
        with pytest.raises(ValueError, match="deadline exceeded"):
            verify_or_create(
                client, "test-bucket", "opaque.zip", path, _SHA, refuse_upload
            )
        stub.assert_no_pending_responses()

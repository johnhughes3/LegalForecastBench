"""Authenticated private ZIP transfers between protected benchmark jobs."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from functools import lru_cache
from typing import NamedTuple
from zipfile import ZipFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hpke
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from legalforecast.artifact_archive import metadata_object
from legalforecast.private_artifacts import keys
from legalforecast.private_artifacts.preview import RecoveryProjection

MEMBER = "sealed.lfb"
_MAGIC = b"LFB1"
_MAX_HEADER_END = 2**20
# RFC 9180 base mode. Only the public recipient is needed after paid work.
# The trusted workflow and the GitHub or archive digest identify the sender.
_SUITE = hpke.Suite(hpke.KEM.X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)


def _name_digest(name: str) -> str:
    if not name:
        raise ValueError("missing artifact identity")
    return hashlib.sha256(name.encode()).hexdigest()


def seal(
    payload: bytes, name: str, *, projection: RecoveryProjection | None = None
) -> bytes:
    """Encrypt offline for the run recipient, binding the entire public header."""
    current = keys.RunScope.current()
    issuer = keys.RunScope(
        current.repository, current.run_id, int(os.environ["LFB_KEY_ATTEMPT"])
    )
    if issuer.run_attempt > current.run_attempt:
        raise ValueError("transfer key from a future attempt")
    if projection is not None and (
        name != f"official-forecast-results-{current.run_id}-{current.run_attempt}"
    ):
        raise ValueError("only native results can publish recovery counts")
    wrapped = os.environ["LFB_WRAPPED_KEY"]
    recipient = keys.recipient(wrapped)
    header = json.dumps(
        {
            "repository": current.repository,
            "run": current.run_id,
            "attempt": current.run_attempt,
            "issuer": issuer.run_attempt,
            "name_sha256": _name_digest(name),
            "wrapped": wrapped,
            "plan": projection.model_dump() if projection is not None else None,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    prefix = _MAGIC + len(header).to_bytes(4) + header
    if len(prefix) > _MAX_HEADER_END:
        raise ValueError("oversized private transfer header")
    return prefix + _SUITE.encrypt(payload, recipient, info=prefix)


# A protected fan-in process may restore hundreds of checkpoints from the
# same run. Keep the few distinct keys in this process only.
@lru_cache(maxsize=8)
def _open_key(scope: keys.RunScope, wrapped: str) -> bytes:
    return keys.unwrap(scope, wrapped)


class _Header(NamedTuple):
    end: int
    issuer: keys.RunScope
    attempt: int
    wrapped: str
    plan: object
    name_sha256: str


def _header(
    blob: bytes, repository: str, run_id: int | None, name: str | None
) -> _Header:
    if not blob.startswith(_MAGIC):
        raise ValueError("unexpected private transfer source")
    start = len(_MAGIC) + 4
    end = start + int.from_bytes(blob[len(_MAGIC) : start])
    if end > _MAX_HEADER_END or len(blob) <= end:
        raise ValueError("truncated private transfer")
    record = metadata_object(json.loads(blob[start:end]))
    if set(record) != {
        "repository",
        "run",
        "attempt",
        "issuer",
        "name_sha256",
        "wrapped",
        "plan",
    }:
        raise ValueError("invalid private transfer header")
    run = record["run"]
    issuer = record["issuer"]
    attempt = record["attempt"]
    wrapped = record["wrapped"]
    digest = record["name_sha256"]
    if (
        record["repository"] != repository
        or type(run) is not int
        or type(issuer) is not int
        or type(attempt) is not int
        or not isinstance(wrapped, str)
        or not isinstance(digest, str)
        or issuer > attempt
        or (run_id is not None and run != run_id)
        or (name is not None and digest != _name_digest(name))
    ):
        raise ValueError("private transfer identity mismatch")
    return _Header(
        end,
        keys.RunScope(repository, run, issuer),
        attempt,
        wrapped,
        record["plan"],
        digest,
    )


def planning_record(
    payload: bytes, repository: str, run_id: int, attempt: int, name: str
) -> RecoveryProjection | None:
    """Read a GitHub-delivered preview without unwrapping any keys locally."""
    with ZipFile(io.BytesIO(payload)) as archive:
        if MEMBER not in archive.namelist():
            return None
        if archive.namelist() != [MEMBER]:
            raise ValueError("unexpected sibling in private archive")
        header = _header(archive.read(MEMBER), repository, run_id, name)
        if header.attempt != attempt or header.plan is None:
            raise ValueError("private artifact has no matching recovery summary")
        return RecoveryProjection.model_validate(header.plan)


def unseal(
    blob: bytes,
    repository: str,
    *,
    run_id: int | None = None,
    name: str | None = None,
) -> bytes:
    """Check source selectors and authenticate the header before using the bytes."""
    return _decrypt(blob, _header(blob, repository, run_id, name))


def _decrypt(blob: bytes, header: _Header) -> bytes:
    current = keys.RunScope.current()
    if current.repository != header.issuer.repository or (
        current.run_id == header.issuer.run_id and header.attempt > current.run_attempt
    ):
        raise ValueError("unexpected private transfer source")
    end = header.end
    key = X25519PrivateKey.from_private_bytes(_open_key(header.issuer, header.wrapped))
    try:
        return _SUITE.decrypt(blob[end:], key, info=blob[:end])
    except InvalidTag:
        raise ValueError("private transfer authentication failed") from None


def open_single_cell(blob: bytes) -> tuple[str, bytes]:
    """Recover the missing directory name from the authenticated cell state."""
    scope = keys.RunScope.current()
    header = _header(blob, scope.repository, scope.run_id, None)
    payload = _decrypt(blob, header)
    with ZipFile(io.BytesIO(payload)) as archive:
        state = metadata_object(json.loads(archive.read("state.json")))
    name = (
        f"locked-run-state-{state['provider']}-{state['cell_id_slug']}"
        f"-attempt-{header.attempt}"
    )
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", name)
        or header.name_sha256 != _name_digest(name)
        or state.get("run_id") != str(scope.run_id)
        or state.get("run_attempt") != header.attempt
    ):
        raise ValueError("private cell identity mismatch")
    return name, payload


def open_archive(
    payload: bytes,
    repository: str,
    *,
    run_id: int | None = None,
    name: str | None = None,
    allow_legacy: bool = True,
) -> bytes:
    """Open a verified GitHub ZIP or preserve a pre-encryption archive intact."""
    with ZipFile(io.BytesIO(payload)) as archive:
        if MEMBER not in archive.namelist():
            if not allow_legacy:
                raise ValueError("unexpected unsealed transfer")
            return payload
        if archive.namelist() != [MEMBER]:
            raise ValueError("unexpected sibling in private archive")
        return unseal(archive.read(MEMBER), repository, run_id=run_id, name=name)

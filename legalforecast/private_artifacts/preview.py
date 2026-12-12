"""Only the public fields needed by local run resume and run complete.

The protected workflow always reopens the authenticated ZIP and validates
its actual receipts, releases and ledgers before any authority change.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Locator = Annotated[
    str,
    Field(
        pattern=r"^(?:s3://[a-z0-9.-]+/|artifact:[1-9]|[A-Za-z0-9_.-])[A-Za-z0-9_./+-]*$",
        max_length=1024,
    ),
]


class RecoveryProjection(BaseModel):
    """Validated dispatch identifiers and counts, with no open-ended mappings."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    release_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    manifest_uri: _Locator
    forecast_release_uri: _Locator
    artifact_root_uri: _Locator
    model_registry_uri: _Locator
    model_key: Annotated[str, Field(pattern=r"^[a-z0-9_]+:[A-Za-z0-9_.:/+-]{1,180}$")]
    model_registry_sha256: _Digest
    run_identity_sha256: _Digest
    repeat_count: PositiveInt
    account: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]
    ceiling_microusd: PositiveInt
    jev_summaries_uri: _Locator | None
    case_scoped: bool
    member_count: PositiveInt
    document_member_count: NonNegativeInt
    receipt_member_count: NonNegativeInt
    transcript_member_count: NonNegativeInt
    declared_state_count: NonNegativeInt
    restored_count: NonNegativeInt
    missing_allowed: bool

    def verify_dispatch(self, inputs: Mapping[str, object]) -> None:
        """All readable identifiers must match the original workflow inputs."""
        for key in (
            "manifest_uri",
            "forecast_release_uri",
            "artifact_root_uri",
            "model_registry_uri",
            "model_key",
            "account",
            "jev_summaries_uri",
        ):
            value = str(getattr(self, key) or "")
            if value != inputs.get(key, "") or ".." in value:
                raise ValueError("recovery identifier differs from dispatch")
        if bool(inputs.get("terminal_case_id")) != self.case_scoped:
            raise ValueError("case scope differs from dispatch")
        for key in ("ceiling_microusd", "repeat_count"):
            if str(getattr(self, key)) != str(inputs.get(key)):
                raise ValueError("recovery count differs from dispatch")
        if inputs.get("release_sha") and self.release_sha != inputs["release_sha"]:
            raise ValueError("recovery revision differs from dispatch")
        if self.jev_summaries_uri and self.jev_summaries_uri.startswith("artifact:"):
            if not re.fullmatch(r"artifact:[1-9][0-9]*", self.jev_summaries_uri):
                raise ValueError("invalid summary artifact")

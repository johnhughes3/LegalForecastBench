"""Frozen source identity and artifact counts shared by both recovery readers."""

from __future__ import annotations

import re
from dataclasses import dataclass

from legalforecast.private_artifacts.preview import RecoveryProjection


@dataclass(frozen=True, slots=True)
class ArtifactCensus:
    """Counts from the source run's final artifact."""

    member_count: int
    document_member_count: int
    receipt_member_count: int
    transcript_member_count: int
    declared_state_count: int

    def to_record(self) -> dict[str, int]:
        return {
            "member_count": self.member_count,
            "document_member_count": self.document_member_count,
            "receipt_member_count": self.receipt_member_count,
            "transcript_member_count": self.transcript_member_count,
            "declared_state_count": self.declared_state_count,
        }


@dataclass(frozen=True, slots=True)
class FrozenRunIdentity:
    """Original inputs reconstructed from frozen artifacts and a cell ledger."""

    release_sha: str
    manifest_uri: str
    forecast_release_uri: str
    artifact_root_uri: str
    model_registry_uri: str
    model_key: str
    model_registry_sha256: str
    run_identity_sha256: str
    repeat_count: int
    account: str
    ceiling_microusd: int
    artifact_retention_days: int
    jev_summaries_uri: str | None = None
    terminal_case_id: str = ""
    case_selector_withheld: bool = False

    def to_record(self) -> dict[str, object]:
        return {
            "release_sha": self.release_sha,
            "manifest_uri": self.manifest_uri,
            "forecast_release_uri": self.forecast_release_uri,
            "artifact_root_uri": self.artifact_root_uri,
            "model_registry_uri": self.model_registry_uri,
            "model_key": self.model_key,
            "model_registry_sha256": self.model_registry_sha256,
            "run_identity_sha256": self.run_identity_sha256,
            "repeat_count": self.repeat_count,
            "account": self.account,
            "ceiling_microusd": self.ceiling_microusd,
            "artifact_retention_days": self.artifact_retention_days,
            "jev_summaries_uri": self.jev_summaries_uri or "",
            "terminal_case_id": self.terminal_case_id,
            **({"case_selector_withheld": True} if self.case_selector_withheld else {}),
        }


def preview_identity(
    preview: RecoveryProjection, retention_days: int, case_id: str | None
) -> tuple[FrozenRunIdentity, ArtifactCensus, bool]:
    """Recover just enough dispatch state locally to request protected replay."""
    # The protected job reads the original selector and verifies membership
    # before authority planning. Never publish guessable hashes of case IDs.
    if case_id is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", case_id):
        raise ValueError("invalid explicit recovery selector")
    identity = FrozenRunIdentity(
        release_sha=preview.release_sha,
        manifest_uri=preview.manifest_uri,
        forecast_release_uri=preview.forecast_release_uri,
        artifact_root_uri=preview.artifact_root_uri,
        model_registry_uri=preview.model_registry_uri,
        model_key=preview.model_key,
        model_registry_sha256=preview.model_registry_sha256,
        run_identity_sha256=preview.run_identity_sha256,
        repeat_count=preview.repeat_count,
        account=preview.account,
        ceiling_microusd=preview.ceiling_microusd,
        artifact_retention_days=retention_days,
        jev_summaries_uri=preview.jev_summaries_uri,
        terminal_case_id=case_id or "",
        case_selector_withheld=preview.case_scoped and case_id is None,
    )
    census = ArtifactCensus(
        member_count=preview.member_count,
        document_member_count=preview.document_member_count,
        receipt_member_count=preview.receipt_member_count,
        transcript_member_count=preview.transcript_member_count,
        declared_state_count=preview.declared_state_count,
    )
    return identity, census, preview.missing_allowed

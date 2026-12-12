"""Validated parameters for the native LAB solver and judge."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from socket import socket

from legalforecast._canonical import canonical_json
from legalforecast.multiharness.validation import validate_safe_relative_path


class LabCoreError(ValueError):
    """The pinned LAB package, request, or result cannot be used safely."""


@dataclass(frozen=True, slots=True)
class LabRoute:
    """The host serves the gateway on a listener created inside the SDK network."""

    token: str = field(repr=False)
    serve: Callable[[socket], AbstractContextManager[None]] = field(repr=False)


_PROVIDER_NAMES = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "MISTRAL_API_KEY",
        "FIREWORKS_API_KEY",
        "BASETEN_API_KEY",
    }
)


@dataclass(frozen=True)
class LabCoreRequest:
    """An explicit solver and single-judge measurement, never an implicit pair."""

    task_id: str
    model: str
    judge_model: str
    run_id: str
    max_turns: int
    sandbox_image: str
    provider_env: tuple[str, ...] = ()
    reasoning_effort: str | None = None
    timeout_seconds: float = 3600

    def __post_init__(self) -> None:
        validate_safe_relative_path(self.upstream_task_id, "LAB task ID")
        if len(Path(self.upstream_task_id).parts) < 2:
            raise LabCoreError("LAB task ID must include its category")
        for value in (self.model, self.judge_model, self.run_id, self.sandbox_image):
            if not value or value != value.strip() or any(ord(c) < 32 for c in value):
                raise LabCoreError("model, judge, run ID, and image must be explicit")
        if (
            type(self.max_turns) is not int
            or self.max_turns <= 0
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise LabCoreError("LAB turn and time limits must be positive")
        if not set(self.provider_env).issubset(_PROVIDER_NAMES):
            raise LabCoreError("only named model-provider variables may reach LAB")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.judge_model):
            raise LabCoreError("LAB judge must be one unqualified upstream model ID")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.sandbox_image):
            raise LabCoreError("LAB sandbox image must be an immutable local image ID")

    @property
    def upstream_task_id(self) -> str:
        """Return the upstream path behind the canonical family-prefixed ID."""
        return self.task_id.removeprefix("harvey_lab:")

    @property
    def upstream_run_id(self) -> str:
        """Map task/model/measurement identity to one safe, deterministic run ID."""
        payload = canonical_json([self.upstream_task_id, self.model, self.run_id])
        return "lfb-" + hashlib.sha256(payload.encode()).hexdigest()[:32]

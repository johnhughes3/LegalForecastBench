"""Provider-backed harness solver for live model evaluation runs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast

from legalforecast.evals.inspect_task import (
    HarnessRequest,
    RunExecutionBackend,
    SolverKind,
    SolverResponse,
)
from legalforecast.evals.model_registry import ModelRegistryEntry, ToolPolicy
from legalforecast.evals.openai_compatible_provider import (
    OpenAICompatibleProvider,
    ReasoningParameterStyle,
    openai_compatible_provider,
)
from legalforecast.evals.response_verification import verify_provider_response
from legalforecast.evals.structured_output import (
    StructuredOutputSchemaError,
    native_schema_fields,
)
from legalforecast.openai_transport import (
    OPENAI_RESPONSES_URL as OPENAI_RESPONSES_URL,
)
from legalforecast.openai_transport import (
    OPENAI_SERVICE_TIER,
    OpenAITransportRoute,
    resolve_openai_transport,
)

OPENAI_API_KEY_ENV = "OPENAI_API_KEY"
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
ANTHROPIC_RUNTIME_ENV = "LFB_ANTHROPIC_RUNTIME"
ANTHROPIC_BEDROCK_MODEL_ID_ENV = "LFB_ANTHROPIC_BEDROCK_MODEL_ID"
OPENAI_USE_VERCEL_GATEWAY_ENV = "LFB_OPENAI_USE_VERCEL_GATEWAY"

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
GEMINI_GENERATE_CONTENT_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

# Long reasoning requests need twenty minutes, including non-streaming turns.
DEFAULT_TIMEOUT_SECONDS = 1200.0
# Official OpenAI eval uses Flex processing: Batch-rate tokens, slower replies.
OPENAI_FLEX_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS
# Official Anthropic eval calls are non-streaming at 128K max_output_tokens.
ANTHROPIC_LARGE_OUTPUT_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS
# Managed Gateway agent turns stream, so this read timeout bounds the gap
# between chunks rather than a whole generation. The Gateway has dropped
# buffered non-streaming responses near 800 s regardless of this value,
# consistent with its documented 789 s maximum provider timeout, and the
# OpenAI SDK silently restarts a billed generation after a read timeout, so
# keep the allowance long rather than relying on retries.
# Flex-tier Gateway models keep the OpenAI Flex timeout.
GATEWAY_AGENT_TIMEOUT_SECONDS = 1800.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
_PRICE_UNITS_PER_TOKEN = 1_000_000
_TOKEN_ESTIMATE_BYTES_PER_TOKEN = 4
# Anthropic models whose reasoning is requested as adaptive thinking rather
# than through a registry ``reasoning_effort``. Each runs at the provider's
# default effort of ``high``. On Claude Fable 5 thinking is always on and any
# other explicit thinking configuration is rejected by the provider; on Claude
# Opus 5 adaptive thinking is the default rather than something this harness
# has to switch on. Claude Opus 4.8 stays listed because supplementary and
# replay runs still resolve against it even though the official lane no longer
# names it.
_ANTHROPIC_ADAPTIVE_THINKING_MODELS = frozenset(
    {
        "claude-opus-4-8",
        "claude-opus-5",
        "claude-fable-5",
    }
)

JsonRecord = Mapping[str, object]
BuildRequest = Callable[
    [ModelRegistryEntry, str, str, Mapping[str, object] | None],
    urllib.request.Request,
]
ExtractOutput = Callable[[JsonRecord], str]
ExtractUsage = Callable[[JsonRecord], tuple[int, int]]
ExtractServedVersion = Callable[[JsonRecord], str]


class LiveModelSolverError(RuntimeError):
    """Base class for live provider solver failures."""


class LiveModelConfigError(LiveModelSolverError):
    """Raised when a registry entry or environment cannot support a live run."""


class LiveModelProviderError(LiveModelSolverError):
    """Raised when a provider request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class LiveModelResponseError(LiveModelSolverError):
    """Raised when a provider response is malformed or incomplete."""


@dataclass(frozen=True, slots=True)
class ValidatedProviderResponseFields:
    """Provider response fields extracted under the live solver's exact rules."""

    raw_output: str
    input_tokens: int
    output_tokens: int
    served_model_version: str


@dataclass(frozen=True, slots=True)
class SettledProviderAccounting:
    """Accounting a prior process durably recorded for one provider attempt."""

    raw_output: str
    input_tokens: int
    output_tokens: int
    actual_cost_usd: float


class SettledAccountingSource(Protocol):
    """Attempt handler that can surface its own durable settlement record."""

    def settled_response_accounting(
        self,
        attempt_ordinal: int,
    ) -> Mapping[str, object] | None: ...


class LiveModelTransport(Protocol):
    """Callable transport used to make tests network-free."""

    def __call__(
        self,
        request: urllib.request.Request,
        timeout_seconds: float,
    ) -> JsonRecord: ...


RequestBodyObserver = Callable[[bytes], None]
RunAttemptWithPreflight = Callable[
    [int, Callable[[], None], Callable[[], JsonRecord]],
    JsonRecord,
]


class ProviderAttemptHandler(Protocol):
    """Durably wrap and settle individual provider HTTP attempts."""

    def run_attempt(
        self,
        attempt_ordinal: int,
        call: Callable[[], JsonRecord],
    ) -> JsonRecord: ...

    def settle_attempt(
        self,
        attempt_ordinal: int,
        *,
        input_tokens: int,
        output_tokens: int,
        actual_cost_usd: float,
        raw_output: str,
    ) -> None: ...

    def durable_attempt_ordinal(self, local_ordinal: int) -> int: ...

    def record_post_response_failure(
        self,
        durable_attempt_ordinal: int,
        *,
        failure_type: str,
    ) -> None: ...


ProviderAttemptHandlerFactory = Callable[[HarnessRequest], ProviderAttemptHandler]
OpenAIServiceTierObserver = Callable[[HarnessRequest, str], None]


@dataclass(frozen=True, slots=True)
class LiveModelSolver:
    """HarnessSolver-compatible solver that calls supported provider APIs."""

    registry_entry: ModelRegistryEntry
    model_registry_sha256: str | None = None
    transport: LiveModelTransport | None = None
    environ: Mapping[str, str] | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS
    attempt_handler_factory: ProviderAttemptHandlerFactory | None = None
    openai_service_tier_observer: OpenAIServiceTierObserver | None = None

    def __post_init__(self) -> None:
        if not self.registry_entry.network_disabled:
            raise LiveModelConfigError(
                "live provider harness requires network_disabled=True"
            )
        if not self.registry_entry.search_disabled:
            raise LiveModelConfigError(
                "live provider harness requires search_disabled=True"
            )
        if self.timeout_seconds <= 0:
            raise LiveModelConfigError("timeout_seconds must be positive")
        if self.max_attempts <= 0:
            raise LiveModelConfigError("max_attempts must be positive")
        if self.retry_backoff_seconds < 0:
            raise LiveModelConfigError("retry_backoff_seconds cannot be negative")
        _provider_config(self.registry_entry.provider)

    @property
    def solver_id(self) -> str:
        return self.registry_entry.registry_key

    @property
    def solver_kind(self) -> SolverKind:
        return SolverKind.INSPECT_AI

    def solve(self, request: HarnessRequest) -> SolverResponse:
        prompt = _prompt_with_controlled_docket_context(
            request,
            tool_policy=self.registry_entry.tool_policy,
        )
        expected_prompt_sha256 = request.sample.committed_prompt_sha256
        if expected_prompt_sha256 is not None:
            actual_prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            if actual_prompt_sha256 != expected_prompt_sha256:
                raise LiveModelConfigError(
                    "actual provider prompt does not match the manifest "
                    "prompt_sha256 commitment"
                )
        attempt_handler = (
            self.attempt_handler_factory(request)
            if self.attempt_handler_factory is not None
            else None
        )
        tier_observer = self.openai_service_tier_observer
        return complete_live_prompt(
            self.registry_entry,
            prompt,
            model_registry_sha256=self.model_registry_sha256,
            transport=self.transport,
            environ=self.environ,
            timeout_seconds=self.timeout_seconds,
            max_attempts=self.max_attempts,
            retry_backoff_seconds=self.retry_backoff_seconds,
            attempt_handler=attempt_handler,
            openai_service_tier_observer=(
                None
                if tier_observer is None
                else lambda tier: tier_observer(request, tier)
            ),
        )

    def _transport(
        self,
        request: urllib.request.Request,
        timeout_seconds: float,
    ) -> JsonRecord:
        transport = self.transport or _urlopen_json
        return transport(request, timeout_seconds)


def complete_live_prompt(
    registry_entry: ModelRegistryEntry,
    prompt: str,
    *,
    model_registry_sha256: str | None = None,
    transport: LiveModelTransport | None = None,
    environ: Mapping[str, str] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    attempt_handler: ProviderAttemptHandler | None = None,
    response_json_schema: Mapping[str, object] | None = None,
    max_output_tokens_override: int | None = None,
    openai_service_tier_observer: Callable[[str], None] | None = None,
    request_body_observer: RequestBodyObserver | None = None,
) -> SolverResponse:
    """Call a registry-backed provider with a raw prompt and return accounting."""

    if not prompt.strip():
        raise LiveModelConfigError("prompt is required")
    if timeout_seconds <= 0:
        raise LiveModelConfigError("timeout_seconds must be positive")
    if max_attempts <= 0:
        raise LiveModelConfigError("max_attempts must be positive")
    if retry_backoff_seconds < 0:
        raise LiveModelConfigError("retry_backoff_seconds cannot be negative")
    if not registry_entry.network_disabled:
        raise LiveModelConfigError(
            "live provider harness requires network_disabled=True"
        )
    if not registry_entry.search_disabled:
        raise LiveModelConfigError(
            "live provider harness requires search_disabled=True"
        )
    if max_output_tokens_override is not None:
        if (
            type(max_output_tokens_override) is not int
            or max_output_tokens_override <= 0
        ):
            raise LiveModelConfigError(
                "max_output_tokens_override must be a positive integer"
            )
        if max_output_tokens_override > registry_entry.max_output_tokens:
            raise LiveModelConfigError(
                "max_output_tokens_override cannot exceed registry max_output_tokens"
            )
        registry_entry = replace(
            registry_entry,
            max_output_tokens=max_output_tokens_override,
        )
    timeout_seconds = _effective_timeout_seconds(registry_entry, timeout_seconds)
    estimated_prompt_tokens, prompt_input_token_budget = _validate_prompt_token_budget(
        registry_entry,
        prompt,
    )

    provider = _provider_config(registry_entry.provider)
    if response_json_schema is not None and not provider.supports_response_json_schema:
        raise LiveModelConfigError(
            "response_json_schema is not supported for provider "
            f"{registry_entry.provider}"
        )
    try:  # a schema the provider cannot enforce natively fails before spend
        native_schema_fields(registry_entry.provider, response_json_schema)
    except StructuredOutputSchemaError as exc:
        raise LiveModelConfigError(str(exc)) from exc
    if _uses_bedrock_anthropic_runtime(registry_entry.provider, environ):
        return _complete_bedrock_anthropic_prompt(
            registry_entry,
            prompt,
            model_registry_sha256=model_registry_sha256,
            environ=environ,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            attempt_handler=attempt_handler,
            request_body_observer=request_body_observer,
            response_json_schema=response_json_schema,
        )

    started = time.perf_counter()
    openai_route = (
        _resolve_openai_transport(registry_entry.model_id, environ)
        if _is_openai_provider(registry_entry)
        else None
    )
    payload, request_count, durable_attempt_ordinal, used_tier = (
        _call_live_http_provider(
            registry_entry,
            prompt,
            api_key_supplier=lambda: _api_key(provider.api_key_env, environ),
            response_json_schema=response_json_schema,
            transport=transport or _urlopen_json,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            attempt_handler=attempt_handler,
            request_body_observer=request_body_observer,
            openai_route=openai_route,
        )
    )
    latency_ms = (time.perf_counter() - started) * 1000
    try:
        if openai_service_tier_observer is not None and _is_openai_provider(
            registry_entry
        ):
            openai_service_tier_observer(_observed_openai_service_tier(payload))
        response_fields = validate_provider_response_fields(registry_entry, payload)
        settled = _prior_settled_accounting(attempt_handler, durable_attempt_ordinal)
        if settled is not None:
            response_fields = resolve_settled_provider_response_fields(
                registry_entry,
                payload,
                response_fields,
                settled,
            )
        raw_output = response_fields.raw_output
        input_tokens = response_fields.input_tokens
        output_tokens = response_fields.output_tokens
        served_model_version = response_fields.served_model_version
        response_verification = verify_provider_response(
            payload,
            provider=registry_entry.provider,
        )
        estimated_cost = _estimated_cost(
            registry_entry,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except BaseException as exc:
        _record_post_response_failure(
            attempt_handler,
            durable_attempt_ordinal,
            exc,
        )
        raise
    if attempt_handler is not None:
        attempt_handler.settle_attempt(
            durable_attempt_ordinal,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            actual_cost_usd=estimated_cost,
            raw_output=raw_output,
        )
    return SolverResponse(
        raw_output=raw_output,
        request_count=request_count,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost=estimated_cost,
        metadata={
            "provider": registry_entry.provider,
            "model": registry_entry.model_id,
            "model_id": registry_entry.model_id,
            "model_version_or_snapshot": registry_entry.model_version_or_snapshot,
            "served_model_version": served_model_version,
            "estimated_prompt_input_tokens": str(estimated_prompt_tokens),
            "prompt_input_token_budget": str(prompt_input_token_budget),
            "context_limit": str(registry_entry.context_limit),
            "max_output_tokens": str(registry_entry.max_output_tokens),
            **_sampling_policy_metadata(registry_entry),
            **_reasoning_policy_metadata(registry_entry),
            **_reasoning_token_accounting_metadata(registry_entry),
            **_openai_service_tier_metadata(
                registry_entry,
                used_tier=used_tier,
            ),
            "execution_backend": RunExecutionBackend.INSPECT_AI.value,
            "latency_ms": f"{latency_ms:.3f}",
            "provider_attempt_count": str(request_count),
            "model_registry_sha256": model_registry_sha256 or "unrecorded",
            "tool_policy": registry_entry.tool_policy.value,
            **response_verification.to_metadata(),
        },
    )


def _complete_bedrock_anthropic_prompt(
    registry_entry: ModelRegistryEntry,
    prompt: str,
    *,
    model_registry_sha256: str | None,
    environ: Mapping[str, str] | None,
    timeout_seconds: float,
    max_attempts: int,
    retry_backoff_seconds: float,
    attempt_handler: ProviderAttemptHandler | None,
    request_body_observer: RequestBodyObserver | None,
    response_json_schema: Mapping[str, object] | None = None,
) -> SolverResponse:
    bedrock_model_id = _bedrock_anthropic_model_id(registry_entry, environ)
    _reject_unsupported_legacy_bedrock_model(
        registry_entry,
        bedrock_model_id,
        environ,
    )
    request_payload = _bedrock_anthropic_payload(registry_entry, prompt)
    request_payload.update(native_schema_fields("anthropic", response_json_schema))
    request_bytes = json.dumps(dict(request_payload)).encode("utf-8")

    def prepare_bedrock_runtime() -> None:
        _bedrock_aws_cli_executable(environ)

    def bedrock_call() -> JsonRecord:
        if request_body_observer is not None:
            request_body_observer(request_bytes)
        return _invoke_bedrock_runtime_json(
            bedrock_model_id,
            request_payload,
            environ=environ,
            timeout_seconds=timeout_seconds,
        )

    started = time.perf_counter()
    payload, request_count, durable_attempt_ordinal = _call_with_provider_retries(
        bedrock_call,
        max_attempts=max_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        attempt_handler=attempt_handler,
        attempt_preflight=prepare_bedrock_runtime,
    )
    latency_ms = (time.perf_counter() - started) * 1000
    try:
        raw_output = _anthropic_output(payload)
        input_tokens, output_tokens = _anthropic_usage(payload)
        served_model_version = _optional_str_field(payload, "model") or bedrock_model_id
        _validate_served_model_version(registry_entry, served_model_version)
        response_verification = verify_provider_response(
            payload,
            provider=registry_entry.provider,
        )
        estimated_cost = _estimated_cost(
            registry_entry,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except BaseException as exc:
        _record_post_response_failure(
            attempt_handler,
            durable_attempt_ordinal,
            exc,
        )
        raise
    if attempt_handler is not None:
        attempt_handler.settle_attempt(
            durable_attempt_ordinal,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            actual_cost_usd=estimated_cost,
            raw_output=raw_output,
        )
    return SolverResponse(
        raw_output=raw_output,
        request_count=request_count,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost=estimated_cost,
        metadata={
            "provider": registry_entry.provider,
            "provider_runtime": "bedrock",
            "bedrock_model_id": bedrock_model_id,
            "model": registry_entry.model_id,
            "model_id": registry_entry.model_id,
            "model_version_or_snapshot": registry_entry.model_version_or_snapshot,
            "served_model_version": served_model_version,
            "estimated_prompt_input_tokens": str(estimated_prompt_tokens(prompt)),
            "prompt_input_token_budget": str(
                _prompt_input_token_budget(registry_entry)
            ),
            "context_limit": str(registry_entry.context_limit),
            "max_output_tokens": str(registry_entry.max_output_tokens),
            **_sampling_policy_metadata(registry_entry),
            **_reasoning_policy_metadata(registry_entry),
            **_reasoning_token_accounting_metadata(registry_entry),
            "execution_backend": RunExecutionBackend.INSPECT_AI.value,
            "latency_ms": f"{latency_ms:.3f}",
            "provider_attempt_count": str(request_count),
            "model_registry_sha256": model_registry_sha256 or "unrecorded",
            "tool_policy": registry_entry.tool_policy.value,
            **response_verification.to_metadata(),
        },
    )


@dataclass(frozen=True, slots=True)
class _ProviderConfig:
    api_key_env: str
    build_request: BuildRequest
    extract_output: ExtractOutput
    extract_usage: ExtractUsage
    extract_served_version: ExtractServedVersion
    supports_response_json_schema: bool


def _provider_config(provider: str) -> _ProviderConfig:
    normalized = provider.strip().lower()
    if normalized == "openai":
        return _ProviderConfig(
            api_key_env=OPENAI_API_KEY_ENV,
            build_request=_openai_request,
            extract_output=_openai_output,
            extract_usage=_openai_usage,
            extract_served_version=_openai_served_model_version,
            supports_response_json_schema=True,
        )
    if normalized == "anthropic":
        return _ProviderConfig(
            api_key_env=ANTHROPIC_API_KEY_ENV,
            build_request=_anthropic_request,
            extract_output=_anthropic_output,
            extract_usage=_anthropic_usage,
            extract_served_version=_anthropic_served_model_version,
            supports_response_json_schema=True,
        )
    if normalized in {"google", "gemini"}:
        return _ProviderConfig(
            api_key_env=GEMINI_API_KEY_ENV,
            build_request=_gemini_request,
            extract_output=_gemini_output,
            extract_usage=_gemini_usage,
            extract_served_version=_gemini_served_model_version,
            supports_response_json_schema=True,
        )
    spec = openai_compatible_provider(normalized)
    if spec is not None:
        return _openai_compatible_config(spec)
    raise LiveModelConfigError(f"unsupported provider: {provider}")


def _openai_compatible_config(spec: OpenAICompatibleProvider) -> _ProviderConfig:
    """Bind one OpenAI-compatible provider's declared quirks into a config."""

    def build_request(
        entry: ModelRegistryEntry,
        prompt: str,
        api_key: str,
        response_json_schema: Mapping[str, object] | None,
    ) -> urllib.request.Request:
        return _openai_compatible_request(
            spec,
            entry,
            prompt,
            api_key,
            response_json_schema,
        )

    def extract_usage(payload: JsonRecord) -> tuple[int, int]:
        return _openai_compatible_usage(spec, payload)

    return _ProviderConfig(
        api_key_env=spec.api_key_env,
        build_request=build_request,
        extract_output=_openai_compatible_output,
        extract_usage=extract_usage,
        extract_served_version=_openai_compatible_served_model_version,
        supports_response_json_schema=spec.supports_response_json_schema,
    )


def validate_provider_response_fields(
    registry_entry: ModelRegistryEntry,
    payload: Mapping[str, object],
) -> ValidatedProviderResponseFields:
    """Extract and validate the fields used to settle one provider response."""

    if _is_openai_provider(registry_entry) and payload.get("status") != "completed":
        raise LiveModelResponseError(
            "OpenAI response status must be completed before spend settlement"
        )
    provider = _provider_config(registry_entry.provider)
    raw_output = provider.extract_output(payload)
    input_tokens, output_tokens = provider.extract_usage(payload)
    served_model_version = provider.extract_served_version(payload)
    _validate_served_model_version(registry_entry, served_model_version)
    return ValidatedProviderResponseFields(
        raw_output=raw_output,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        served_model_version=served_model_version,
    )


def _prompt_with_controlled_docket_context(
    request: HarnessRequest,
    *,
    tool_policy: ToolPolicy,
) -> str:
    if (
        tool_policy is not ToolPolicy.CONTROLLED_DOCKET_TOOL_ONLY
        or not request.sample.use_docket_tool
    ):
        return request.sample.prompt

    listed = request.docket_tool.list_available_docket_entries()
    transcript: JsonRecord
    if not listed.ok:
        transcript = {
            "tool": "controlled_docket_tool",
            "list_available_docket_entries": listed.to_record(),
            "read_docket_entry_results": [],
        }
    else:
        read_results: list[object] = []
        for entry in listed.available_entries:
            result = request.docket_tool.read_docket_entry(entry.entry_number)
            read_results.append(result.to_record())
            if request.docket_tool.remaining_calls <= 0:
                break
        transcript = {
            "tool": "controlled_docket_tool",
            "list_available_docket_entries": listed.to_record(),
            "read_docket_entry_results": read_results,
        }
    return "Controlled docket tool transcript:\n" + json.dumps(
        {
            "base_prompt": _base_prompt_payload(request.sample.prompt),
            "controlled_docket_tool_transcript": transcript,
        },
        sort_keys=True,
        indent=2,
    )


def _base_prompt_payload(prompt: str) -> object:
    try:
        return json.loads(prompt)
    except json.JSONDecodeError:
        return prompt


def _openai_request(
    entry: ModelRegistryEntry,
    prompt: str,
    api_key: str,
    response_json_schema: Mapping[str, object] | None,
    *,
    service_tier: str = OPENAI_SERVICE_TIER,
    route: OpenAITransportRoute | None = None,
) -> urllib.request.Request:
    resolved_route = route or resolve_openai_transport(entry.model_id)
    payload: dict[str, object] = {
        "model": resolved_route.request_model_id,
        "input": prompt,
        "max_output_tokens": entry.max_output_tokens,
        "service_tier": service_tier,
        "tools": [],
    }
    if entry.reasoning_effort is not None:
        payload["reasoning"] = {"effort": entry.reasoning_effort.value}
    payload.update(native_schema_fields("openai", response_json_schema))
    payload.update(resolved_route.gateway_extra_body())
    return _json_request(
        resolved_route.responses_url,
        payload,
        headers={"Authorization": f"Bearer {api_key}"},
    )


def _anthropic_request(
    entry: ModelRegistryEntry,
    prompt: str,
    api_key: str,
    response_json_schema: Mapping[str, object] | None,
) -> urllib.request.Request:
    payload: dict[str, object] = {
        "model": entry.model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": entry.max_output_tokens,
        "tools": [],
    }
    if _uses_anthropic_adaptive_thinking(entry):
        payload["thinking"] = {"type": "adaptive"}
    payload.update(native_schema_fields("anthropic", response_json_schema))
    return _json_request(
        ANTHROPIC_MESSAGES_URL,
        payload,
        headers={
            "anthropic-version": "2023-06-01",
            "x-api-key": api_key,
        },
    )


def _bedrock_anthropic_payload(
    entry: ModelRegistryEntry,
    prompt: str,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": prompt}],
            }
        ],
        "max_tokens": entry.max_output_tokens,
    }
    if _uses_anthropic_adaptive_thinking(entry):
        payload["thinking"] = {"type": "adaptive"}
    return payload


def _sampling_policy_metadata(entry: ModelRegistryEntry) -> dict[str, str]:
    """Record the sampling policy without exposing legacy controls as settings."""

    del entry
    return {"provider_sampling_policy": "provider_default"}


def _reasoning_token_accounting_metadata(entry: ModelRegistryEntry) -> dict[str, str]:
    """Record how this provider's reasoning tokens were billed, including doubt.

    Published so a run executed against an accounting shape nobody has verified
    against a live response cannot later be mistaken for a verified one.
    """

    spec = openai_compatible_provider(entry.provider)
    if spec is None:
        return {}
    return {"reasoning_token_accounting": spec.reasoning_token_accounting.value}


def _reasoning_policy_metadata(entry: ModelRegistryEntry) -> dict[str, str]:
    if entry.reasoning_effort is not None:
        return {"requested_reasoning_effort": entry.reasoning_effort.value}
    if entry.thinking_level is not None:
        return {"requested_thinking_level": entry.thinking_level.value}
    if _uses_anthropic_adaptive_thinking(entry):
        return {
            "requested_thinking_type": "adaptive",
            "provider_reasoning_effort": "provider_default_high",
        }
    return {}


def _uses_anthropic_adaptive_thinking(entry: ModelRegistryEntry) -> bool:
    if entry.provider.strip().lower() != "anthropic":
        return False
    versions = {
        _canonical_model_version(entry.model_id),
        _canonical_model_version(entry.model_version_or_snapshot),
    }
    return bool(versions & _ANTHROPIC_ADAPTIVE_THINKING_MODELS)


def _is_anthropic_provider(entry: ModelRegistryEntry) -> bool:
    return entry.provider.strip().lower() == "anthropic"


def _is_openai_provider(entry: ModelRegistryEntry) -> bool:
    return entry.provider.strip().lower() == "openai"


def _effective_timeout_seconds(
    entry: ModelRegistryEntry,
    timeout_seconds: float,
) -> float:
    """Keep long provider turns alive for the window the provider documents.

    OpenAI Flex requests are queued by the provider, so they need the Flex
    window. Anthropic official calls are non-streaming at the registry's
    128K ``max_output_tokens``, and Claude Fable 5 -- whose thinking is always
    on -- routinely runs single turns for many minutes at that size. A shorter
    caller-supplied timeout would abandon a request the provider is still
    answering and bill it as a transport failure, so both providers share the
    ``DEFAULT_TIMEOUT_SECONDS`` floor rather than inventing a second precedent.
    """

    if _is_openai_provider(entry):
        return max(timeout_seconds, OPENAI_FLEX_TIMEOUT_SECONDS)
    if _is_anthropic_provider(entry):
        return max(timeout_seconds, ANTHROPIC_LARGE_OUTPUT_TIMEOUT_SECONDS)
    return timeout_seconds


def _openai_service_tier_metadata(
    entry: ModelRegistryEntry,
    *,
    used_tier: str | None = None,
) -> dict[str, str]:
    if not _is_openai_provider(entry):
        return {}
    metadata = {
        "service_tier": used_tier or OPENAI_SERVICE_TIER,
        "requested_service_tier": OPENAI_SERVICE_TIER,
    }
    return metadata


def _resolve_openai_transport(
    model_id: str,
    environ: Mapping[str, str] | None,
) -> OpenAITransportRoute:
    """Resolve the route once, honoring the workflow's credential-bound choice."""

    values = os.environ if environ is None else environ
    raw_override = values.get(OPENAI_USE_VERCEL_GATEWAY_ENV)
    use_vercel_gateway: bool | None = None
    if raw_override is not None:
        normalized_override = raw_override.strip().lower()
        if normalized_override not in {"true", "false"}:
            raise LiveModelConfigError(
                f"{OPENAI_USE_VERCEL_GATEWAY_ENV} must be true or false"
            )
        use_vercel_gateway = normalized_override == "true"
    try:
        return resolve_openai_transport(
            model_id,
            use_vercel_gateway=use_vercel_gateway,
        )
    except ValueError as exc:
        raise LiveModelConfigError(str(exc)) from exc


def _observed_openai_service_tier(payload: JsonRecord | None) -> str:
    if payload is None:
        return "unreported"
    value = payload.get("service_tier")
    if isinstance(value, str) and value.strip():
        return value.strip()
    provider_metadata = payload.get("provider_metadata")
    if isinstance(provider_metadata, Mapping):
        provider_metadata_record = cast(Mapping[str, object], provider_metadata)
        gateway_metadata = provider_metadata_record.get("gateway")
        if isinstance(gateway_metadata, Mapping):
            gateway_metadata_record = cast(Mapping[str, object], gateway_metadata)
            gateway_value = gateway_metadata_record.get("serviceTier")
            if isinstance(gateway_value, str) and gateway_value.strip():
                return gateway_value.strip()
    return "unreported"


def _gemini_request(
    entry: ModelRegistryEntry,
    prompt: str,
    api_key: str,
    response_json_schema: Mapping[str, object] | None,
) -> urllib.request.Request:
    model = urllib.parse.quote(entry.model_id, safe="")
    generation: dict[str, object] = {
        "maxOutputTokens": entry.max_output_tokens,
        "responseMimeType": "application/json",
    }
    if entry.thinking_level is not None:
        # Gemini 3 replaced the numeric thinkingBudget with this string enum.
        # generateContent nests it at generationConfig.thinkingConfig.thinkingLevel;
        # the flat generationConfig.thinkingLevel spelling belongs to the separate
        # Interactions API and 400s here. An unknown field name is a loud 400 from
        # the API, so a wrong spelling fails loudly instead of silently reverting
        # to the provider default reasoning budget. Never pair this with the
        # legacy thinkingBudget: sending both in one request is also a 400.
        generation["thinkingConfig"] = {"thinkingLevel": entry.thinking_level.value}
    payload: dict[str, object] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": generation,
        "tools": [],
    }
    if response_json_schema is not None:
        generation_config = cast(dict[str, object], payload["generationConfig"])
        generation_config["responseJsonSchema"] = dict(response_json_schema)
    return _json_request(
        GEMINI_GENERATE_CONTENT_URL_TEMPLATE.format(model=model),
        payload,
        headers={"x-goog-api-key": api_key},
    )


def _openai_compatible_request(
    spec: OpenAICompatibleProvider,
    entry: ModelRegistryEntry,
    prompt: str,
    api_key: str,
    response_json_schema: Mapping[str, object] | None,
) -> urllib.request.Request:
    """Build one chat-completions request under a provider's declared shape."""

    payload: dict[str, object] = {
        "model": entry.model_id,
        "messages": [{"role": "user", "content": prompt}],
        # Chat Completions spells the output cap max_completion_tokens. On xAI
        # this bounds *visible* output only and excludes reasoning tokens, which
        # the registry entry records as an explicit caveat.
        "max_completion_tokens": entry.max_output_tokens,
        "stream": False,
    }
    if spec.reasoning_parameter_style is not None:
        payload.update(_openai_compatible_reasoning_fields(spec, entry))
    if response_json_schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "legalforecast_response",
                "schema": dict(response_json_schema),
                "strict": True,
            },
        }
    # Applied last so a provider-specific setting is never silently overwritten
    # by a generic field, and so the payload-shape test pins exactly what ships.
    payload.update(spec.extra_body)
    return _json_request(
        spec.chat_completions_url,
        payload,
        headers={"Authorization": f"Bearer {api_key}"},
    )


def _openai_compatible_reasoning_fields(
    spec: OpenAICompatibleProvider,
    entry: ModelRegistryEntry,
) -> dict[str, object]:
    """Return the provider's reasoning request fields, or refuse.

    The owner directive on bead ``legalforecastbench-1xko`` requires an explicit
    reasoning setting on every run, never a silent provider default. A provider
    that has a reasoning knob and a registry entry that does not set one is a
    configuration error, caught here rather than discovered afterwards in a
    run whose reasoning depth nobody can state.
    """

    if (
        spec.reasoning_parameter_style
        is ReasoningParameterStyle.TOP_LEVEL_REASONING_EFFORT
    ):
        if entry.reasoning_effort is None:
            raise LiveModelConfigError(
                f"{spec.provider} requires an explicit reasoning_effort in the "
                f"registry entry for {entry.registry_key}; the provider default "
                "must never be relied on"
            )
        return {"reasoning_effort": entry.reasoning_effort.value}
    raise LiveModelConfigError(
        f"unsupported reasoning parameter style: {spec.reasoning_parameter_style}"
    )


def _openai_compatible_output(payload: JsonRecord) -> str:
    """Extract the graded answer from ``choices[0].message.content``.

    Deliberately narrow. Reasoning models on several OpenAI-compatible stacks
    return their thinking in a sibling ``reasoning_content`` field; that text is
    never the answer and is never substituted for it. An empty ``content`` is a
    failed response, so it raises instead of settling an empty string that would
    score as an unparseable answer while still being billed.
    """

    choices = _object_list(payload.get("choices"))
    if not choices:
        raise LiveModelResponseError(
            "OpenAI-compatible response did not include any choices"
        )
    first = _mapping(choices[0])
    if first is None:
        raise LiveModelResponseError(
            "OpenAI-compatible response choice was not an object"
        )
    message = _mapping(first.get("message"))
    if message is None:
        raise LiveModelResponseError(
            "OpenAI-compatible response choice did not include a message"
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise LiveModelResponseError(
            "OpenAI-compatible response message.content was empty; reasoning "
            "text in reasoning_content is never substituted for the answer"
        )
    return content


def _openai_compatible_usage(
    spec: OpenAICompatibleProvider,
    payload: JsonRecord,
) -> tuple[int, int]:
    """Return billed (input, output) tokens including every billed field.

    ``reasoning_token_accounting`` is a per-provider fact read from that
    provider's documentation, not an inference from the OpenAI-style
    ``completion_tokens_details`` nesting -- which conventionally implies the
    reasoning count is already inside ``completion_tokens``, but on xAI is not.
    Getting this wrong under-reports spend against an owner cost cap. Where a
    provider does not document it, the unverified state counts conservatively
    rather than picking the convenient answer.
    """

    usage = _mapping_or_empty(payload.get("usage"))
    input_tokens = _int_field(usage, "prompt_tokens", "input_tokens")
    output_tokens = _int_field(usage, "completion_tokens", "output_tokens")
    if spec.adds_reasoning_tokens:
        details = _mapping_or_empty(usage.get("completion_tokens_details"))
        output_tokens += _optional_int_field(details, "reasoning_tokens") or 0
    return input_tokens, output_tokens


def _openai_compatible_served_model_version(payload: JsonRecord) -> str:
    return _required_str_field(
        payload,
        "model",
        provider_name="OpenAI-compatible provider",
    )


def _uses_bedrock_anthropic_runtime(
    provider: str,
    environ: Mapping[str, str] | None,
) -> bool:
    if provider.strip().lower() != "anthropic":
        return False
    values = os.environ if environ is None else environ
    runtime = values.get(ANTHROPIC_RUNTIME_ENV) or values.get("ANTHROPIC_RUNTIME")
    if runtime is None:
        return False
    return runtime.strip().lower() in {"bedrock", "aws-bedrock", "aws_bedrock"}


def _bedrock_anthropic_model_id(
    entry: ModelRegistryEntry,
    environ: Mapping[str, str] | None,
) -> str:
    values = os.environ if environ is None else environ
    explicit = values.get(ANTHROPIC_BEDROCK_MODEL_ID_ENV) or values.get(
        "ANTHROPIC_BEDROCK_MODEL_ID"
    )
    if explicit is not None and explicit.strip():
        explicit_model_id = explicit.strip()
        _validate_bedrock_model_id_override(entry, explicit_model_id)
        return explicit_model_id
    if entry.model_id.startswith(("anthropic.", "us.anthropic.", "arn:aws:bedrock:")):
        return entry.model_id
    return f"us.anthropic.{entry.model_id}"


def _reject_unsupported_legacy_bedrock_model(
    entry: ModelRegistryEntry,
    bedrock_model_id: str,
    environ: Mapping[str, str] | None,
) -> None:
    resolved_versions = {
        _canonical_model_version(entry.model_id),
        _canonical_model_version(entry.model_version_or_snapshot),
        _canonical_model_version(bedrock_model_id),
    }
    if "claude-sonnet-5" not in resolved_versions:
        return
    values = os.environ if environ is None else environ
    runtime_env = ANTHROPIC_RUNTIME_ENV
    runtime = values.get(runtime_env)
    if not runtime:
        runtime_env = "ANTHROPIC_RUNTIME"
        runtime = values.get(runtime_env)
    raise LiveModelConfigError(
        f"model {bedrock_model_id!r} is unsupported by the legacy Bedrock "
        f"InvokeModel runtime selected by {runtime_env}={runtime!r}; "
        f"unset {runtime_env} to use the direct Anthropic API"
    )


def _invoke_bedrock_runtime_json(
    model_id: str,
    payload: JsonRecord,
    *,
    environ: Mapping[str, str] | None,
    timeout_seconds: float,
) -> JsonRecord:
    if not model_id.strip():
        raise LiveModelConfigError("Bedrock model id is required")
    process_env = dict(os.environ if environ is None else environ)
    aws_executable = _bedrock_aws_cli_executable(environ)
    with TemporaryDirectory(prefix="lfb-bedrock-") as tmpdir:
        request_path = Path(tmpdir) / "request.json"
        response_path = Path(tmpdir) / "response.json"
        request_path.write_text(json.dumps(dict(payload)), encoding="utf-8")
        command = [
            aws_executable,
            "bedrock-runtime",
            "invoke-model",
            "--model-id",
            model_id,
            "--content-type",
            "application/json",
            "--accept",
            "application/json",
            "--body",
            f"fileb://{request_path}",
            "--cli-binary-format",
            "raw-in-base64-out",
            str(response_path),
        ]
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                env=process_env,
                text=True,
                timeout=timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise LiveModelConfigError(
                "aws CLI is required for Bedrock runtime"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise LiveModelProviderError(
                "Bedrock request timed out",
                retryable=True,
            ) from exc
        if completed.returncode != 0:
            stderr = completed.stderr.strip()
            stdout = completed.stdout.strip()
            detail = stderr or stdout or f"exit code {completed.returncode}"
            raise LiveModelProviderError(
                f"Bedrock request failed: {detail}",
                retryable=_retryable_provider_message(detail),
            )
        if not response_path.exists():
            raise LiveModelResponseError("Bedrock response file was not written")
        return _json_payload(response_path.read_bytes())


def _bedrock_aws_cli_executable(
    environ: Mapping[str, str] | None,
) -> str:
    """Resolve the AWS CLI before spend authorization or transport observation."""

    values = os.environ if environ is None else environ
    executable = shutil.which("aws", path=values.get("PATH"))
    if executable is None:
        raise LiveModelConfigError("aws CLI is required for Bedrock runtime")
    return executable


def _json_request(
    url: str,
    payload: JsonRecord,
    *,
    headers: Mapping[str, str],
) -> urllib.request.Request:
    request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **headers,
    }
    return urllib.request.Request(
        url,
        data=json.dumps(dict(payload)).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )


def urlopen_json(
    request: urllib.request.Request,
    timeout_seconds: float,
) -> JsonRecord:
    """Public alias for the real network transport.

    Exposed so the shape probe can wrap the genuine transport rather than
    reimplement it; a probe that used a different HTTP path would not be
    probing what production sends.
    """

    return _urlopen_json(request, timeout_seconds)


def _urlopen_json(
    request: urllib.request.Request,
    timeout_seconds: float,
) -> JsonRecord:
    try:
        with urllib.request.urlopen(  # nosec B310
            request,
            timeout=timeout_seconds,
        ) as response:
            return _json_payload(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise LiveModelProviderError(
            f"provider returned HTTP {exc.code}: {body}",
            status_code=exc.code,
            retryable=_retryable_http_error(exc.code, body),
        ) from exc
    except urllib.error.URLError as exc:
        raise LiveModelProviderError(
            f"provider request failed: {exc.reason}",
            retryable=_retryable_url_error(exc.reason),
        ) from exc
    except OSError as exc:
        raise LiveModelProviderError(
            f"provider request failed: {exc}",
            retryable=_retryable_url_error(exc),
        ) from exc


def default_live_model_transport(
    request: urllib.request.Request,
    timeout_seconds: float,
) -> JsonRecord:
    """Send one provider request through the supported default transport."""

    return _urlopen_json(request, timeout_seconds)


def _call_live_http_provider(
    registry_entry: ModelRegistryEntry,
    prompt: str,
    *,
    api_key_supplier: Callable[[], str],
    response_json_schema: Mapping[str, object] | None,
    transport: LiveModelTransport,
    timeout_seconds: float,
    max_attempts: int,
    retry_backoff_seconds: float,
    attempt_handler: ProviderAttemptHandler | None,
    request_body_observer: RequestBodyObserver | None,
    openai_route: OpenAITransportRoute | None,
) -> tuple[JsonRecord, int, int, str | None]:
    """POST one live HTTP provider call while retaining OpenAI Flex on retries."""

    if not _is_openai_provider(registry_entry):
        provider = _provider_config(registry_entry.provider)
        provider_request: urllib.request.Request | None = None

        def prepare_provider_request() -> None:
            nonlocal provider_request
            if provider_request is None:
                provider_request = provider.build_request(
                    registry_entry,
                    prompt,
                    api_key_supplier(),
                    response_json_schema,
                )

        def provider_call() -> JsonRecord:
            if provider_request is None:
                raise RuntimeError("provider request preflight did not run")
            _observe_request_body(provider_request, request_body_observer)
            return transport(provider_request, timeout_seconds)

        payload, request_count, durable_attempt_ordinal = _call_with_provider_retries(
            provider_call,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            attempt_handler=attempt_handler,
            attempt_preflight=prepare_provider_request,
        )
        return payload, request_count, durable_attempt_ordinal, None

    used_tier = OPENAI_SERVICE_TIER
    if openai_route is None:
        raise RuntimeError("OpenAI route preflight did not run")
    api_key: str | None = None
    request: urllib.request.Request | None = None

    def prepare_openai_request() -> None:
        nonlocal api_key, request
        if request is not None:
            return
        api_key = api_key_supplier()
        request = _openai_request(
            registry_entry,
            prompt,
            api_key,
            response_json_schema,
            service_tier=used_tier,
            route=openai_route,
        )

    def openai_call() -> JsonRecord:
        if request is None:
            raise RuntimeError("OpenAI request preflight did not run")
        _observe_request_body(request, request_body_observer)
        return transport(request, timeout_seconds)

    payload, request_count, durable_attempt_ordinal = _call_with_provider_retries(
        openai_call,
        max_attempts=max_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        attempt_handler=attempt_handler,
        attempt_preflight=prepare_openai_request,
    )
    return payload, request_count, durable_attempt_ordinal, used_tier


def _observe_request_body(
    request: urllib.request.Request,
    observer: RequestBodyObserver | None,
) -> None:
    if observer is None:
        return
    if request.data is None:
        raise LiveModelConfigError("provider request body is missing")
    observer(cast(bytes, request.data))


def _call_with_provider_retries(
    call: Callable[[], JsonRecord],
    *,
    max_attempts: int,
    retry_backoff_seconds: float,
    attempt_handler: ProviderAttemptHandler | None = None,
    on_retryable_error: Callable[[LiveModelProviderError], None] | None = None,
    attempt_preflight: Callable[[], None] | None = None,
) -> tuple[JsonRecord, int, int]:
    """Retry provider transport failures that are plausibly temporary."""

    request_count = 0

    def counted_call() -> JsonRecord:
        nonlocal request_count
        request_count += 1
        return call()

    for attempt in range(1, max_attempts + 1):
        try:
            if attempt_handler is None:
                if attempt_preflight is not None:
                    attempt_preflight()
                payload = counted_call()
            else:
                run_with_preflight = getattr(
                    attempt_handler,
                    "run_attempt_with_preflight",
                    None,
                )
                if attempt_preflight is not None and callable(run_with_preflight):
                    payload = cast(RunAttemptWithPreflight, run_with_preflight)(
                        attempt,
                        attempt_preflight,
                        counted_call,
                    )
                else:
                    if attempt_preflight is not None:
                        attempt_preflight()
                    payload = attempt_handler.run_attempt(attempt, counted_call)
            durable_attempt_ordinal = (
                attempt_handler.durable_attempt_ordinal(attempt)
                if attempt_handler is not None
                else attempt
            )
            return payload, request_count, durable_attempt_ordinal
        except LiveModelProviderError as exc:
            if attempt >= max_attempts or not _is_retryable_provider_error(exc):
                raise
            if on_retryable_error is not None:
                on_retryable_error(exc)
            if retry_backoff_seconds:
                time.sleep(retry_backoff_seconds * (2 ** (attempt - 1)))
    raise LiveModelProviderError("provider request retry loop exhausted")


def _record_post_response_failure(
    attempt_handler: ProviderAttemptHandler | None,
    durable_attempt_ordinal: int,
    exc: BaseException,
) -> None:
    if attempt_handler is None:
        return
    # Fail closed if the spend authority cannot durably record an ambiguous
    # post-response attempt. The original exception remains available through
    # exception chaining, but must not hide the stronger authority failure.
    attempt_handler.record_post_response_failure(
        durable_attempt_ordinal,
        failure_type=type(exc).__name__,
    )


def _is_retryable_provider_error(exc: LiveModelProviderError) -> bool:
    if exc.retryable is not None:
        return exc.retryable
    if exc.status_code is not None:
        return _retryable_http_error(exc.status_code, str(exc))
    return _retryable_provider_message(str(exc))


def _retryable_http_error(status_code: int, body: str) -> bool:
    if _nonretryable_provider_message(body):
        return False
    return status_code in {408, 409, 425, 429, 500, 502, 503, 504}


def _retryable_url_error(reason: object) -> bool:
    if isinstance(reason, TimeoutError | socket.timeout):
        return True
    return _retryable_provider_message(str(reason))


def _retryable_provider_message(message: str) -> bool:
    if _nonretryable_provider_message(message):
        return False
    normalized = message.lower()
    retry_markers = (
        "rate limit",
        "rate_limit",
        "too many requests",
        "timeout",
        "timed out",
        "temporarily unavailable",
        "try again",
        "connection reset",
        "connection aborted",
        "connection refused",
        "remote end closed connection",
        "dns",
        "name resolution",
        "name or service not known",
        "nodename nor servname provided",
        "temporary failure",
        "throttl",
        "service unavailable",
        "internal server error",
        "bad gateway",
        "gateway timeout",
        "429",
        "500",
        "502",
        "503",
        "504",
    )
    return any(marker in normalized for marker in retry_markers)


def _nonretryable_provider_message(message: str) -> bool:
    normalized = message.lower()
    nonretry_markers = (
        "insufficient_quota",
        "insufficient quota",
        "insufficient credits",
        "exceeded your current quota",
        "quota exceeded",
        "check your plan",
        "credit balance",
        "prepaid credits",
        "billing hard limit",
        "billing details",
        "payment required",
        "invalid api key",
        "incorrect api key",
        "unauthorized",
        "permission denied",
        "forbidden",
        "model_not_found",
        "model not found",
        "context_length_exceeded",
        "maximum context length",
        "invalid_request_error",
        "bad request",
    )
    return any(marker in normalized for marker in nonretry_markers)


def _json_payload(raw: bytes) -> JsonRecord:
    try:
        payload: object = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise LiveModelResponseError("provider response was not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise LiveModelResponseError("provider response must be a JSON object")
    return cast(JsonRecord, payload)


def _openai_output(payload: JsonRecord) -> str:
    output_text = payload.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text

    choices = _object_list(payload.get("choices"))
    if choices:
        first = _mapping(choices[0])
        if first is not None:
            message = _mapping(first.get("message"))
            if message is not None:
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content

    output = _object_list(payload.get("output"))
    if output:
        text_parts: list[str] = []
        for item in output:
            item_record = _mapping(item)
            if item_record is None:
                continue
            content = _object_list(item_record.get("content"))
            if not content:
                continue
            text_parts.extend(_text_parts(content))
        if text_parts:
            return "".join(text_parts)

    raise LiveModelResponseError("OpenAI response did not include output text")


def _anthropic_output(payload: JsonRecord) -> str:
    content = _object_list(payload.get("content"))
    if content:
        text_parts = _text_parts(content)
        if text_parts:
            return "".join(text_parts)
    _reject_anthropic_refusal(payload)
    raise LiveModelResponseError("Anthropic response did not include text content")


def _reject_anthropic_refusal(payload: JsonRecord) -> None:
    """Name a safety decline instead of reporting it as a malformed payload.

    Anthropic returns a refusal as HTTP 200 with ``stop_reason: "refusal"`` and
    no text content, so the generic "did not include text content" error hides
    the one fact an operator needs: the model declined, and why. Extraction
    runs before ``verify_provider_response``, so this is where the finish
    reason has to be surfaced.
    """

    stop_reason = _optional_str_field(payload, "stop_reason")
    if stop_reason is None or stop_reason.strip().lower() != "refusal":
        return
    details = _mapping(payload.get("stop_details"))
    category = _optional_str_field(details, "category") if details is not None else None
    explanation = (
        _optional_str_field(details, "explanation") if details is not None else None
    )
    message = "Anthropic declined the request with stop_reason 'refusal'"
    if category is not None:
        message = f"{message} (category {category!r})"
    if explanation is not None:
        message = f"{message}: {explanation}"
    raise LiveModelResponseError(message)


def _gemini_output(payload: JsonRecord) -> str:
    candidates = _object_list(payload.get("candidates"))
    if candidates:
        first = _mapping(candidates[0])
        if first is not None:
            content = _mapping(first.get("content"))
            if content is not None:
                parts = _object_list(content.get("parts"))
                if parts:
                    text_parts = _text_parts(parts)
                    if text_parts:
                        return "".join(text_parts)
    raise LiveModelResponseError("Gemini response did not include candidate text")


def _openai_served_model_version(payload: JsonRecord) -> str:
    return _required_str_field(payload, "model", provider_name="OpenAI")


def _anthropic_served_model_version(payload: JsonRecord) -> str:
    return _required_str_field(payload, "model", provider_name="Anthropic")


def _gemini_served_model_version(payload: JsonRecord) -> str:
    return _required_str_field(payload, "modelVersion", provider_name="Gemini")


def _validate_served_model_version(
    entry: ModelRegistryEntry,
    served_model_version: str,
    *,
    source: str = "provider served model version",
) -> None:
    if not _same_model_version(served_model_version, entry.model_version_or_snapshot):
        raise LiveModelResponseError(
            f"{source} {served_model_version!r} did not match frozen registry "
            f"version {entry.model_version_or_snapshot!r} for {entry.registry_key}"
        )


def _validate_bedrock_model_id_override(
    entry: ModelRegistryEntry,
    model_id: str,
) -> None:
    if not _same_model_version(model_id, entry.model_version_or_snapshot):
        raise LiveModelConfigError(
            f"Bedrock model-ID override {model_id!r} did not match frozen "
            f"registry version {entry.model_version_or_snapshot!r} for "
            f"{entry.registry_key}"
        )


def _same_model_version(left: str, right: str) -> bool:
    return _canonical_model_version(left) == _canonical_model_version(right)


def _canonical_model_version(value: str) -> str:
    normalized = value.strip()
    if normalized.startswith("arn:aws:bedrock:") and "/" in normalized:
        normalized = normalized.rsplit("/", maxsplit=1)[1]
    if normalized.startswith("foundation-model/"):
        normalized = normalized.removeprefix("foundation-model/")
    if normalized.startswith("models/"):
        normalized = normalized.removeprefix("models/")
    if normalized.startswith("openai/"):
        normalized = normalized.removeprefix("openai/")
    if normalized.startswith("us.anthropic."):
        normalized = normalized.removeprefix("us.anthropic.")
    if normalized.startswith("anthropic."):
        normalized = normalized.removeprefix("anthropic.")
    return normalized.lower()


def _validate_prompt_token_budget(
    entry: ModelRegistryEntry,
    prompt: str,
) -> tuple[int, int]:
    budget = _prompt_input_token_budget(entry)
    if budget <= 0:
        raise LiveModelConfigError(
            "registry context_limit must exceed max_output_tokens for "
            f"{entry.registry_key}"
        )
    estimated_tokens = estimated_prompt_tokens(prompt)
    if estimated_tokens > budget:
        raise LiveModelConfigError(
            "estimated prompt input tokens exceed registry prompt budget for "
            f"{entry.registry_key}: estimated={estimated_tokens}, budget={budget}, "
            f"context_limit={entry.context_limit}, "
            f"max_output_tokens={entry.max_output_tokens}"
        )
    return estimated_tokens, budget


def estimated_prompt_tokens(prompt: str) -> int:
    """Conservative tokenizer-free prompt-token estimate for budget gating."""

    return math.ceil(len(prompt.encode("utf-8")) / _TOKEN_ESTIMATE_BYTES_PER_TOKEN)


def _prompt_input_token_budget(entry: ModelRegistryEntry) -> int:
    return entry.context_limit - entry.max_output_tokens


def _required_str_field(
    record: JsonRecord,
    field_name: str,
    *,
    provider_name: str,
) -> str:
    value = _optional_str_field(record, field_name)
    if value is None:
        raise LiveModelResponseError(
            f"{provider_name} response did not include served model version "
            f"field {field_name}"
        )
    return value


def _optional_str_field(record: JsonRecord, field_name: str) -> str | None:
    value = record.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise LiveModelResponseError(f"{field_name} must be a non-empty string")
    return value.strip()


def _text_parts(parts: list[object]) -> list[str]:
    text_parts: list[str] = []
    for part in parts:
        part_record = _mapping(part)
        if part_record is None:
            continue
        text = part_record.get("text")
        if isinstance(text, str) and text:
            text_parts.append(text)
    return text_parts


def _openai_usage(payload: JsonRecord) -> tuple[int, int]:
    usage = _mapping_or_empty(payload.get("usage"))
    return (
        _int_field(usage, "input_tokens", "prompt_tokens"),
        _int_field(usage, "output_tokens", "completion_tokens"),
    )


def _anthropic_usage(payload: JsonRecord) -> tuple[int, int]:
    usage = _mapping_or_empty(payload.get("usage"))
    return (
        _int_field(usage, "input_tokens"),
        _int_field(usage, "output_tokens"),
    )


def _gemini_usage(payload: JsonRecord) -> tuple[int, int]:
    usage = _mapping_or_empty(payload.get("usageMetadata"))
    # Gemini reports thinking tokens separately from candidatesTokenCount but
    # bills them at the output rate, so omitting them under-reports spend
    # against the provider cap. Non-thinking responses omit the field entirely.
    thoughts_tokens = _optional_int_field(usage, "thoughtsTokenCount") or 0
    return (
        _int_field(usage, "promptTokenCount"),
        _int_field(usage, "candidatesTokenCount") + thoughts_tokens,
    )


def _gemini_usage_candidates_only(payload: JsonRecord) -> tuple[int, int]:
    """Bill only candidate tokens, as Gemini spend was accounted before #1003."""

    usage = _mapping_or_empty(payload.get("usageMetadata"))
    return (
        _int_field(usage, "promptTokenCount"),
        _int_field(usage, "candidatesTokenCount"),
    )


@dataclass(frozen=True, slots=True)
class UsageAccountingRule:
    """One named way to derive billable token counts from a usage block."""

    rule_id: str
    extract_usage: ExtractUsage


# Token counts are *derived* from the provider's usage block, so the rule that
# derives them is itself versioned evidence. `3a4fad75` (#1003) started billing
# Gemini `thoughtsTokenCount` at the output rate — correct for new spend, but it
# means today's extraction disagrees with settlements recorded under the older
# rule even though the provider bytes never changed. Superseded rules are kept
# here, keyed by normalized provider, so replaying an attempt reproduces the
# accounting that was actually settled instead of appearing to rewrite it. A
# rule may be dropped only once no settled attempt can still be replayed under
# it; it is never used to account for a fresh provider call.
_SUPERSEDED_USAGE_RULES: dict[str, tuple[UsageAccountingRule, ...]] = {
    "google": (
        UsageAccountingRule(
            "google.candidates_token_count.v1",
            _gemini_usage_candidates_only,
        ),
    ),
}


def _superseded_usage_rules(provider: str) -> tuple[UsageAccountingRule, ...]:
    normalized = provider.strip().lower()
    if normalized == "gemini":
        normalized = "google"
    return _SUPERSEDED_USAGE_RULES.get(normalized, ())


def resolve_settled_provider_response_fields(
    registry_entry: ModelRegistryEntry,
    payload: Mapping[str, object],
    fields: ValidatedProviderResponseFields,
    settled: SettledProviderAccounting,
) -> ValidatedProviderResponseFields:
    """Account a replayed response under the rule its settlement was made with.

    The current rule is preferred. A superseded rule is adopted only when it
    reproduces the recorded settlement *exactly* from the same response bytes,
    which proves the recorded accounting is that rule's output rather than an
    arbitrary number. When nothing reproduces the settlement the current-rule
    fields are returned unchanged, so the durable spend authority still sees a
    difference and fails closed on evidence that really did change.
    """

    if _reproduces_settlement(registry_entry, fields, settled):
        return fields
    for rule in _superseded_usage_rules(registry_entry.provider):
        try:
            input_tokens, output_tokens = rule.extract_usage(payload)
        except LiveModelResponseError:
            continue
        candidate = replace(
            fields,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        if _reproduces_settlement(registry_entry, candidate, settled):
            return candidate
    return fields


def _reproduces_settlement(
    registry_entry: ModelRegistryEntry,
    fields: ValidatedProviderResponseFields,
    settled: SettledProviderAccounting,
) -> bool:
    return (
        fields.raw_output == settled.raw_output
        and fields.input_tokens == settled.input_tokens
        and fields.output_tokens == settled.output_tokens
        and _estimated_cost(
            registry_entry,
            input_tokens=fields.input_tokens,
            output_tokens=fields.output_tokens,
        )
        == settled.actual_cost_usd
    )


def _prior_settled_accounting(
    attempt_handler: ProviderAttemptHandler | None,
    durable_attempt_ordinal: int,
) -> SettledProviderAccounting | None:
    """Read the durable settlement a replay store holds for this attempt."""

    if attempt_handler is None or not callable(
        getattr(attempt_handler, "settled_response_accounting", None)
    ):
        return None
    record = cast(SettledAccountingSource, attempt_handler).settled_response_accounting(
        durable_attempt_ordinal
    )
    if record is None:
        return None
    raw_output = record.get("raw_output")
    input_tokens = record.get("input_tokens")
    output_tokens = record.get("output_tokens")
    actual_cost_usd = record.get("actual_cost_usd")
    if (
        not isinstance(raw_output, str)
        or type(input_tokens) is not int
        or type(output_tokens) is not int
        or not isinstance(actual_cost_usd, float)
    ):
        return None
    return SettledProviderAccounting(
        raw_output=raw_output,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        actual_cost_usd=actual_cost_usd,
    )


def _mapping(value: object) -> JsonRecord | None:
    if isinstance(value, Mapping):
        return cast(JsonRecord, value)
    return None


def _mapping_or_empty(value: object) -> JsonRecord:
    record = _mapping(value)
    if record is not None:
        return record
    return {}


def _object_list(value: object) -> list[object]:
    if isinstance(value, list):
        return cast(list[object], value)
    return []


def _int_field(record: JsonRecord, *field_names: str) -> int:
    for field_name in field_names:
        value = record.get(field_name)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            return value
    raise LiveModelResponseError(
        f"provider usage field is missing or invalid: {' or '.join(field_names)}"
    )


def _optional_int_field(record: JsonRecord, field_name: str) -> int | None:
    value = record.get(field_name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LiveModelResponseError(f"provider usage field is invalid: {field_name}")
    return value


def _estimated_cost(
    entry: ModelRegistryEntry,
    *,
    input_tokens: int,
    output_tokens: int,
) -> float:
    input_price = entry.input_token_price
    output_price = entry.output_token_price
    surcharge = entry.long_context_surcharge
    if surcharge is not None and input_tokens > surcharge.threshold_input_tokens:
        input_price *= surcharge.input_price_multiplier
        output_price *= surcharge.output_price_multiplier
    return (
        (input_tokens * input_price) + (output_tokens * output_price)
    ) / _PRICE_UNITS_PER_TOKEN


def _api_key(env_name: str, environ: Mapping[str, str] | None) -> str:
    values = os.environ if environ is None else environ
    value = values.get(env_name)
    if value is None or not value.strip():
        raise LiveModelConfigError(f"{env_name} is required")
    return value.strip()

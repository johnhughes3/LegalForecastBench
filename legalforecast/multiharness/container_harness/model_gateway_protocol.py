"""A bounded Anthropic-compatible gateway for one tools-on container run.

The gateway is deliberately a small protocol proxy rather than a generic HTTP
or CONNECT proxy.  When configured, its fixed upstream connection is carried
through one trusted HTTP CONNECT relay; the untrusted harness receives only a
per-run capability;
the provider API key stays in this process.  Only ``POST /v1/messages`` is
accepted, the upstream origin is fixed when the gateway is constructed, and
request and response bodies are bounded before they are forwarded or returned.

This module does not make provider calls by itself.  ``AnthropicModelGateway``
can be hosted by :func:`build_model_gateway_server` next to a container, while
tests use a local fake upstream.  A production caller must put the gateway on
the internal network shared with the harness and relay, and give the gateway
process its upstream key through the existing secret boundary.

The capability is not a secret-provider credential.  A Bash tool in the same
container can reuse it, so every accepted request consumes the same request and
token budget.  Callers that require one primary CLI process must additionally
reject unexpected request counts; this gateway cannot identify sibling
processes sharing the container network.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Final, Protocol, cast
from urllib.parse import SplitResult, urlsplit

from legalforecast.multiharness.container_harness.anthropic_usage import (
    anthropic_gateway_usage,
    is_event_stream,
)

from .model_gateway_accounting import GatewayUsage
from .model_gateway_types import (
    GatewayAuthenticationError,
    GatewayBudgetExceeded,
    GatewayEvidenceError,
    GatewayResponse,
    GatewayUpstreamError,
    ModelGatewayError,
    ObservedUsage,
    Reservation,
)

MAX_HTTP_HEADER_BYTES: Final[int] = 16 * 1024
DEFAULT_REQUEST_BYTES: Final[int] = 4 * 1024 * 1024
DEFAULT_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
DEFAULT_UPSTREAM_TIMEOUT_SECONDS: Final[float] = 120.0
LAB_KEEPALIVE_SECONDS: Final[float] = 30.0
_WEB_TOOL_PREFIXES: Final[tuple[str, ...]] = (
    "web_search",
    "web_fetch",
    "websearch",
    "webfetch",
)
_REMOTE_TOOL_FIELD_PREFIXES: Final[tuple[str, ...]] = (
    "mcp",
    "connector",
    "remote_tool",
    "server_tool",
    "web_search",
    "web_fetch",
)
_CUSTOM_TOOL_KEYS: Final[frozenset[str]] = frozenset(
    {"name", "description", "input_schema", "cache_control"}
)
_ALLOWED_MESSAGE_QUERY: Final[frozenset[str]] = frozenset({"", "beta=true"})
_ALLOWED_CLAUDE_REQUEST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "model",
        "messages",
        "system",
        "tools",
        "metadata",
        "max_tokens",
        "thinking",
        "context_management",
        "output_config",
        "stream",
        "tool_choice",
        "temperature",
    }
)
_PRICED_ROUTING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "inference_geo",
        "priority",
        "route",
        "routing",
        "service_tier",
        "speed",
    }
)
_ALLOWED_CACHE_CONTROL: Final[tuple[dict[str, str], ...]] = (
    {"type": "ephemeral"},
    {"type": "ephemeral", "ttl": "5m"},
)
_ALLOWED_ANTHROPIC_BETA_VALUES: Final[frozenset[str]] = frozenset(
    {
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "fine-grained-tool-streaming-2025-05-14",
        "thinking-token-count-2026-05-13",
        "context-management-2025-06-27",
        "prompt-caching-scope-2026-01-05",
        "mid-conversation-system-2026-04-07",
        "per-turn-control-2026-07-01",
        "effort-2025-11-24",
    }
)


@dataclass(frozen=True, slots=True)
class ModelGatewayPolicy:
    """Immutable policy for one gateway and one harness run.

    ``upstream_base_url`` is parsed once and the request path is always
    ``/v1/messages`` (with Claude's observed ``?beta=true`` query accepted).
    A client cannot select another host, scheme, or path.
    ``capability_token`` is the value the harness may receive as its synthetic
    ``ANTHROPIC_API_KEY``; ``upstream_api_key`` is never forwarded to the
    harness and is injected only on the fixed upstream request.  When
    ``proxy_base_url`` is set, every upstream connection uses HTTP CONNECT
    through that plain-HTTP origin and has no direct fallback.
    """

    upstream_base_url: str
    upstream_api_key: str = field(repr=False)
    capability_token: str = field(repr=False)
    allowed_models: frozenset[str]
    allowed_ingress_hosts: frozenset[str]
    proxy_base_url: str | None = None
    max_request_bytes: int = DEFAULT_REQUEST_BYTES
    max_response_bytes: int = DEFAULT_RESPONSE_BYTES
    max_requests: int = 64
    max_input_tokens: int = 1_000_000
    max_output_tokens: int = 128_000
    max_total_input_tokens: int = 1_000_000
    max_total_output_tokens: int = 128_000
    upstream_timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        parsed = _parse_upstream_url(self.upstream_base_url)
        if self.proxy_base_url is not None:
            _parse_proxy_url(self.proxy_base_url)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ModelGatewayError(
                "upstream_base_url must not contain credentials, query, or fragment"
            )
        if (
            not self.upstream_api_key
            or "\r" in self.upstream_api_key
            or "\n" in self.upstream_api_key
        ):
            raise ModelGatewayError("upstream_api_key must be a nonempty header value")
        if (
            not self.capability_token
            or "\r" in self.capability_token
            or "\n" in self.capability_token
        ):
            raise ModelGatewayError("capability_token must be a nonempty header value")
        if not self.allowed_models or any(
            not model or any(character.isspace() for character in model)
            for model in self.allowed_models
        ):
            raise ModelGatewayError("allowed_models must contain nonempty model names")
        if not self.allowed_ingress_hosts or any(
            not host or any(character.isspace() for character in host)
            for host in self.allowed_ingress_hosts
        ):
            raise ModelGatewayError(
                "allowed_ingress_hosts must contain nonempty host names"
            )
        for name, value in (
            ("max_request_bytes", self.max_request_bytes),
            ("max_response_bytes", self.max_response_bytes),
            ("max_requests", self.max_requests),
            ("max_input_tokens", self.max_input_tokens),
            ("max_output_tokens", self.max_output_tokens),
            ("max_total_input_tokens", self.max_total_input_tokens),
            ("max_total_output_tokens", self.max_total_output_tokens),
        ):
            if isinstance(value, bool) or value <= 0:
                raise ModelGatewayError(f"{name} must be a positive integer")
        if self.upstream_timeout_seconds <= 0:
            raise ModelGatewayError("upstream_timeout_seconds must be positive")


class GatewaySpendController(Protocol):
    """Optional paid-run hook around each fixed upstream request.

    The gateway only depends on this structural contract.  Keeping the paid
    implementation out of the public sidecar module means fixture runs remain
    provider-free, while a protected caller can inject its own reservation and
    settlement authority without handing credentials to the harness.
    """

    def authorize_request(
        self,
        *,
        request_id: str,
        body: bytes,
        model: str,
        max_tokens: int,
    ) -> object:
        """Reserve authority before the request is sent upstream."""
        raise NotImplementedError

    def settle_response(
        self,
        lease: object,
        *,
        response_body: bytes,
        response_status: int,
        content_type: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> bool:
        """Return false when bounded charge evidence is unavailable."""
        raise NotImplementedError

    def mark_transport_started(self, lease: object) -> None:
        """Durably mark provider transport immediately before forwarding."""
        raise NotImplementedError

    def record_failure(
        self,
        lease: object,
        *,
        failure_type: str,
        ambiguous: bool,
    ) -> None:
        """Record a failure without releasing uncertain provider spend."""
        raise NotImplementedError


class AnthropicModelGateway:
    """Validate and forward the single supported Anthropic API operation."""

    def __init__(
        self,
        policy: ModelGatewayPolicy,
        *,
        usage_evidence_path: Path | None = None,
        spend_controller: GatewaySpendController | None = None,
        request_id: str | None = None,
        native_lab: bool = False,
    ) -> None:
        if native_lab and spend_controller is None:
            raise ModelGatewayError("native LAB requires a spend controller")
        self._native_lab = native_lab
        self._lab_lock = Lock() if native_lab else None
        self._lab_stopped = False
        if spend_controller is not None:
            _validate_run_request_id(request_id)
        self.policy = policy
        self.usage = GatewayUsage(evidence_path=usage_evidence_path)
        self._spend_controller = spend_controller
        self._request_id = request_id
        self._upstream = _parse_upstream_url(policy.upstream_base_url)
        self._proxy = (
            _parse_proxy_url(policy.proxy_base_url)
            if policy.proxy_base_url is not None
            else None
        )
        upstream_host = self._upstream.hostname
        if upstream_host is None:
            raise ModelGatewayError("upstream_base_url has no hostname")
        self._upstream_host: str = upstream_host
        self._upstream_port = self._upstream.port

    def handle(
        self,
        body: bytes,
        *,
        authorization: str | None = None,
        api_key: str | None = None,
        headers: Mapping[str, str] | None = None,
        route: str = "/v1/messages",
        keepalive: Callable[[], None] | None = None,
    ) -> GatewayResponse:
        """Handle one authenticated ``POST /v1/messages`` body.

        The HTTP server calls this after enforcing method, route, and
        ``Content-Length``.  The method is public so provider-free tests and a
        future container adapter can exercise the policy without a network.
        """

        if self._lab_lock is None:
            return self._handle(body, authorization, api_key, headers, route)
        # LAB runs one solver, then one judge at a time. An SDK retry must
        # never start another charge while the prior one is unresolved.
        with self._lab_lock:
            if self._lab_stopped:
                return error_response(HTTPStatus.BAD_REQUEST, "LAB gateway stopped")
            self._lab_stopped = True
            result = self._handle(
                body, authorization, api_key, headers, route, keepalive
            )
            self._lab_stopped = result.status_code >= HTTPStatus.TOO_MANY_REQUESTS
            return result

    @property
    def lab_stopped(self) -> bool:
        """True after a LAB budget, transport or accounting failure."""
        return self._lab_stopped

    def _handle(
        self,
        body: bytes,
        authorization: str | None,
        api_key: str | None,
        headers: Mapping[str, str] | None,
        route: str,
        keepalive: Callable[[], None] | None = None,
    ) -> GatewayResponse:
        try:
            if not message_route_allowed(route):
                raise ModelGatewayError("route not allowlisted")
            self._authorize(authorization=authorization, api_key=api_key)
            # The pinned Anthropic SDK marks transport retries, even when
            # our upstream completed just after the SDK timed out. A second
            # forward would bill the same logical request twice.
            if (
                self._native_lab
                and (headers or {}).get("x-stainless-retry-count", "0") != "0"
            ):
                return error_response(
                    HTTPStatus.SERVICE_UNAVAILABLE, "LAB SDK retry refused"
                )
            payload = _decode_json_object(body, self.policy.max_request_bytes)
            _validate_request_fields(
                payload,
                lab_temperature=(
                    self._native_lab
                    and payload.get("model") == "claude-sonnet-4-6"
                    and (headers or {}).get("anthropic-version") == "2023-06-01"
                ),
            )
            model = payload.get("model")
            if not isinstance(model, str) or model not in self.policy.allowed_models:
                raise ModelGatewayError("model is not allowlisted")
            max_tokens = payload.get("max_tokens")
            if (
                not isinstance(max_tokens, int)
                or isinstance(max_tokens, bool)
                or max_tokens <= 0
            ):
                raise ModelGatewayError("max_tokens must be a positive integer")
            if max_tokens > self.policy.max_output_tokens:
                raise GatewayBudgetExceeded("max_tokens exceeds per-request limit")
            _validate_tools(payload.get("tools"))
            estimated_input = len(body)
            if estimated_input > self.policy.max_input_tokens:
                raise GatewayBudgetExceeded("input-token limit exceeded")
            reservation = self.usage.reserve(
                input_tokens=estimated_input,
                output_tokens=max_tokens,
                policy=self.policy,
            )
        except GatewayEvidenceError:
            return error_response(
                HTTPStatus.SERVICE_UNAVAILABLE, "usage accounting failed"
            )
        except GatewayAuthenticationError as exc:
            return error_response(HTTPStatus.UNAUTHORIZED, str(exc))
        except GatewayBudgetExceeded as exc:
            return error_response(HTTPStatus.TOO_MANY_REQUESTS, str(exc))
        except ModelGatewayError as exc:
            return error_response(HTTPStatus.BAD_REQUEST, str(exc))

        spend_lease: object | None = None
        if self._spend_controller is not None:
            try:
                spend_lease = self._spend_controller.authorize_request(
                    request_id=self._request_id or "",
                    body=body,
                    model=model,
                    max_tokens=max_tokens,
                )
                if spend_lease is None:
                    raise RuntimeError("spend controller returned no lease")
                self._spend_controller.mark_transport_started(spend_lease)
            except Exception:
                if spend_lease is None:
                    self._reject_usage_after_authorization_failure(reservation)
                elif self._settle_usage_after_failure(reservation, None, spend_lease):
                    self._record_spend_failure(
                        spend_lease,
                        failure_type="gateway_transport_start_error",
                    )
                return error_response(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "spend authorization failed",
                )

        try:
            response_body, response_status, content_type = self._forward(
                body,
                headers or {},
                route,
                keepalive if payload.get("stream") is True else None,
            )
            if len(response_body) > self.policy.max_response_bytes:
                raise GatewayUpstreamError("upstream response exceeds response limit")
            # message_start contains provisional counts. An intact HTTP body
            # can still be missing the final usage and message_stop events.
            strict = self._native_lab or (
                self._spend_controller is not None and is_event_stream(content_type)
            )
            observed = _usage_from_body(response_body, content_type, strict=strict)
            if not self._settle_usage_after_failure(reservation, observed, spend_lease):
                return error_response(
                    HTTPStatus.SERVICE_UNAVAILABLE, "usage accounting failed"
                )
            if strict and not 200 <= response_status < 300:
                self._record_spend_failure(
                    spend_lease, failure_type="gateway_upstream_error"
                )
                return error_response(HTTPStatus.BAD_GATEWAY, "upstream request failed")
            if strict and observed is None:
                self._record_spend_failure(
                    spend_lease, failure_type="gateway_usage_missing"
                )
                return error_response(
                    HTTPStatus.BAD_GATEWAY, "incomplete Anthropic usage"
                )
            if self._spend_controller is not None:
                try:
                    settled = self._spend_controller.settle_response(
                        spend_lease,
                        response_body=response_body,
                        response_status=response_status,
                        content_type=content_type,
                        input_tokens=(
                            observed.input_tokens if observed is not None else None
                        ),
                        output_tokens=(
                            observed.output_tokens if observed is not None else None
                        ),
                    )
                except Exception:
                    self._record_spend_failure(
                        spend_lease,
                        failure_type="gateway_settlement_error",
                    )
                    return error_response(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "spend settlement failed",
                    )
                if not settled:
                    return error_response(
                        HTTPStatus.BAD_GATEWAY,
                        "upstream charge evidence unavailable",
                    )
            if response_status < 200 or response_status >= 300:
                return error_response(HTTPStatus.BAD_GATEWAY, "upstream request failed")
            response_headers = {
                "content-type": content_type or "application/json",
                "cache-control": "no-store",
            }
            return GatewayResponse(response_status, response_headers, response_body)
        except (GatewayUpstreamError, HTTPException, OSError, ValueError):
            if self._settle_usage_after_failure(reservation, None, spend_lease):
                self._record_spend_failure(
                    spend_lease,
                    failure_type="gateway_transport_error",
                )
            return error_response(HTTPStatus.BAD_GATEWAY, "upstream request failed")

    def _settle_usage_after_failure(
        self,
        reservation: Reservation,
        observed: ObservedUsage | None,
        spend_lease: object | None,
    ) -> bool:
        try:
            self.usage.settle(reservation, observed)
        except GatewayEvidenceError:
            self._record_spend_failure(
                spend_lease,
                failure_type="gateway_accounting_error",
            )
            return False
        return True

    def _reject_usage_after_authorization_failure(
        self, reservation: Reservation
    ) -> None:
        try:
            self.usage.reject(reservation)
        except GatewayEvidenceError:
            # The local accounting failure is itself fail-closed.  There is no
            # spend lease to record because authorization did not return one.
            pass

    def _record_spend_failure(self, lease: object | None, *, failure_type: str) -> None:
        if self._spend_controller is None or lease is None:
            return
        try:
            self._spend_controller.record_failure(
                lease,
                failure_type=failure_type,
                ambiguous=True,
            )
        except Exception:
            # A failed failure-record write is still fail-closed.  Do not
            # replace the bounded gateway response with controller internals.
            return

    def _authorize(self, *, authorization: str | None, api_key: str | None) -> None:
        candidates: list[str] = []
        if authorization is not None:
            scheme, separator, value = authorization.partition(" ")
            if scheme.lower() != "bearer" or not separator or not value:
                raise GatewayAuthenticationError("invalid gateway authorization")
            candidates.append(value)
        if api_key is not None:
            candidates.append(api_key)
        if not candidates or any(
            value != self.policy.capability_token for value in candidates
        ):
            raise GatewayAuthenticationError("invalid gateway authorization")

    def _forward(
        self,
        body: bytes,
        headers: Mapping[str, str],
        route: str,
        keepalive: Callable[[], None] | None,
    ) -> tuple[bytes, int, str | None]:
        connection: HTTPConnection | HTTPSConnection
        connection_host = self._upstream_host
        connection_port = self._upstream_port
        if self._proxy is not None:
            proxy_host = self._proxy.hostname
            proxy_port = self._proxy.port
            if proxy_host is None or proxy_port is None:
                raise ModelGatewayError("proxy_base_url has no usable origin")
            connection_host = proxy_host
            connection_port = proxy_port
        if self._upstream.scheme == "https":
            connection = HTTPSConnection(
                connection_host,
                connection_port,
                timeout=self.policy.upstream_timeout_seconds,
            )
        else:
            connection = HTTPConnection(
                connection_host,
                connection_port,
                timeout=self.policy.upstream_timeout_seconds,
            )
        if self._proxy is not None:
            # ``request`` performs this fixed-target CONNECT before sending
            # the POST.  There is intentionally no direct retry if the relay
            # cannot be reached or refuses the target.
            connection.set_tunnel(self._upstream_host, self._upstream_port)
        forwarded: dict[str, str] = {
            "content-type": "application/json",
            "content-length": str(len(body)),
            "accept": headers.get("accept", "application/json")[:MAX_HTTP_HEADER_BYTES],
            "x-api-key": self.policy.upstream_api_key,
            "connection": "close",
        }
        version = headers.get("anthropic-version")
        if version:
            forwarded["anthropic-version"] = version[:MAX_HTTP_HEADER_BYTES]
        beta = _allowed_anthropic_beta_header(headers.get("anthropic-beta"))
        if beta is not None:
            forwarded["anthropic-beta"] = beta
        try:
            connection.request("POST", route, body=body, headers=forwarded)
            response = connection.getresponse()
            content_type = _safe_content_type(response.getheader("content-type"))
            limit = self.policy.max_response_bytes + 1
            if (
                keepalive is not None
                and response.status == HTTPStatus.OK
                and is_event_stream(content_type)
            ):
                response_body = _read_lab_stream(response, limit, keepalive)
            else:
                response_body = response.read(limit)
            # Bounded HTTPResponse.read can return a short, valid JSON prefix
            # without raising IncompleteRead for a Content-Length response.
            if response.length and len(response_body) <= self.policy.max_response_bytes:
                raise GatewayUpstreamError("incomplete upstream response")
            return response_body, response.status, content_type
        finally:
            connection.close()


def _read_lab_stream(
    response: HTTPResponse, limit: int, keepalive: Callable[[], None]
) -> bytes:
    """Signal progress to the SDK while withholding the answer until settlement."""
    body = bytearray()
    next_ping = monotonic() + LAB_KEEPALIVE_SECONDS
    while len(body) < limit:
        chunk = response.read1(min(65_536, limit - len(body)))
        if not chunk:
            break
        body.extend(chunk)
        if monotonic() >= next_ping:
            keepalive()
            next_ping = monotonic() + LAB_KEEPALIVE_SECONDS
    return bytes(body)


def _safe_content_type(value: str | None) -> str | None:
    if (
        value is None
        or len(value) > MAX_HTTP_HEADER_BYTES
        or "\r" in value
        or "\n" in value
    ):
        return None
    return value


def _parse_upstream_url(value: str) -> SplitResult:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ModelGatewayError("upstream_base_url is malformed") from exc
    if parsed.scheme not in {"http", "https"} or hostname is None:
        raise ModelGatewayError("upstream_base_url must use http or https")
    if parsed.path not in {"", "/"} or port is None:
        raise ModelGatewayError(
            "upstream_base_url must specify an origin with an explicit port"
        )
    return parsed


def _parse_proxy_url(value: str) -> SplitResult:
    """Parse the immutable plain-HTTP origin of the outbound CONNECT relay."""

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ModelGatewayError("proxy_base_url is malformed") from exc
    if (
        parsed.scheme != "http"
        or hostname is None
        or port is None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ModelGatewayError(
            "proxy_base_url must be a plain HTTP origin with an explicit port"
        )
    return parsed


def _decode_json_object(body: bytes, max_bytes: int) -> dict[str, Any]:
    if len(body) > max_bytes:
        raise ModelGatewayError("request body exceeds limit")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelGatewayError("request body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ModelGatewayError("request body must be a JSON object")
    return cast(dict[str, Any], payload)


def _validate_request_fields(
    payload: Mapping[str, object], *, lab_temperature: bool = False
) -> None:
    """Reject fields that change paid routing or enable remote providers."""

    for raw_name in payload:
        normalized_name = raw_name.lower().replace("-", "_")
        compact_name = normalized_name.replace("_", "")
        if normalized_name.startswith(
            _REMOTE_TOOL_FIELD_PREFIXES
        ) or compact_name.startswith(
            ("mcp", "connector", "remotetool", "servertool", "websearch", "webfetch")
        ):
            raise ModelGatewayError("remote provider tools are disabled")
    unknown_fields = set(payload) - _ALLOWED_CLAUDE_REQUEST_FIELDS
    if unknown_fields:
        raise ModelGatewayError("request contains unsupported fields")
    if "tool_choice" in payload and payload["tool_choice"] != {"type": "auto"}:
        raise ModelGatewayError("only automatic local tool selection is supported")
    if "temperature" in payload:
        thinking = payload.get("thinking")
        # Pinned LAB 1.1.0 sends 0.0 without thinking on the legacy Messages API.
        lab_zero = (
            lab_temperature
            and "thinking" not in payload
            and type(payload["temperature"]) in (int, float)
            and payload["temperature"] == 0
        )
        if not lab_zero and (
            payload["temperature"] != 1
            or isinstance(payload["temperature"], bool)
            or not isinstance(thinking, dict)
            or cast(dict[str, object], thinking).get("type") != "enabled"
        ):
            raise ModelGatewayError("temperature is supported only for manual thinking")
    _validate_nested_request_values(payload)


def _validate_nested_request_values(value: object) -> None:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        for raw_name, nested_value in mapping.items():
            if not isinstance(raw_name, str):
                raise ModelGatewayError("request field names must be strings")
            normalized_name = raw_name.lower().replace("-", "_")
            compact_name = normalized_name.replace("_", "")
            if normalized_name in _PRICED_ROUTING_FIELDS:
                raise ModelGatewayError("priced routing fields are disabled")
            if normalized_name == "cache_control":
                if nested_value not in _ALLOWED_CACHE_CONTROL:
                    raise ModelGatewayError("cache_control must use the approved TTL")
            elif normalized_name.startswith(
                _REMOTE_TOOL_FIELD_PREFIXES
            ) or compact_name.startswith(
                (
                    "mcp",
                    "connector",
                    "remotetool",
                    "servertool",
                    "websearch",
                    "webfetch",
                )
            ):
                raise ModelGatewayError("remote provider tools are disabled")
            _validate_nested_request_values(nested_value)
    elif isinstance(value, list):
        items = cast(list[object], value)
        for item in items:
            _validate_nested_request_values(item)


def _allowed_anthropic_beta_header(value: str | None) -> str | None:
    if value is None:
        return None
    allowed: list[str] = []
    for candidate in value.split(","):
        beta = candidate.strip()
        if beta in _ALLOWED_ANTHROPIC_BETA_VALUES and beta not in allowed:
            allowed.append(beta)
    return ",".join(allowed) if allowed else None


def _validate_tools(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        raise ModelGatewayError("tools must be a JSON array")
    for raw_item in cast(list[object], value):
        if not isinstance(raw_item, dict):
            raise ModelGatewayError("tools entries must be JSON objects")
        item = cast(dict[str, object], raw_item)
        name = item.get("name")
        for key in ("name", "type", "tool_name", "tool_type"):
            candidate = item.get(key)
            if isinstance(candidate, str) and candidate.lower().startswith(
                _WEB_TOOL_PREFIXES
            ):
                raise ModelGatewayError("provider-side web tools are disabled")
        if any(key.lower().startswith(_WEB_TOOL_PREFIXES) for key in item):
            raise ModelGatewayError("provider-side web tools are disabled")
        if set(item) - _CUSTOM_TOOL_KEYS:
            raise ModelGatewayError("unknown tool fields are not allowed")
        if not isinstance(name, str) or not name:
            raise ModelGatewayError("tool name must be a nonempty string")
        description = item.get("description")
        if not isinstance(description, str) or not description:
            raise ModelGatewayError("tool description must be a nonempty string")
        schema = item.get("input_schema")
        if not isinstance(schema, dict):
            raise ModelGatewayError("tool input_schema must be an object schema")
        schema_object = cast(dict[str, object], schema)
        if schema_object.get("type") != "object":
            raise ModelGatewayError("tool input_schema must be an object schema")
        cache_control = item.get("cache_control")
        if cache_control is not None and not isinstance(cache_control, dict):
            raise ModelGatewayError("tool cache_control must be an object")


def message_route_allowed(value: str) -> bool:
    parsed = urlsplit(value)
    return (
        not parsed.scheme
        and not parsed.netloc
        and parsed.path == "/v1/messages"
        and parsed.query in _ALLOWED_MESSAGE_QUERY
        and not parsed.fragment
    )


def host_header_allowed(
    value: str | None,
    allowed_hosts: frozenset[str],
) -> bool:
    if value is None or "," in value:
        return False
    try:
        parsed = urlsplit("//" + value)
        hostname = parsed.hostname
        if (
            hostname is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return False
        port = parsed.port
        if port is not None and port < 1:
            return False
    except ValueError:
        return False
    return hostname.rstrip(".").lower() in {
        host.rstrip(".").lower() for host in allowed_hosts
    }


def _usage_from_body(
    body: bytes, content_type: str | None, *, strict: bool = False
) -> ObservedUsage | None:
    # Use the same cache-normalized input dimension as dollar settlement.
    # Partial responses still retain their known dimensions below; missing
    # cache buckets do not establish cache-adjusted paid settlement.
    usage = anthropic_gateway_usage(body, content_type, require_complete_stream=strict)
    if usage is not None:
        return ObservedUsage(
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            usage.inference_geo,
        )
    if strict:
        return None
    if is_event_stream(content_type):
        input_tokens: int | None = None
        output_tokens: int | None = None
        for line in body.splitlines():
            if not line.startswith(b"data:"):
                continue
            raw = line[5:].strip()
            if not raw or raw == b"[DONE]":
                continue
            try:
                event = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            observed = _usage_from_object(event)
            if observed is not None:
                if observed.input_tokens is not None:
                    input_tokens = observed.input_tokens
                if observed.output_tokens is not None:
                    output_tokens = observed.output_tokens
        if input_tokens is None and output_tokens is None:
            return None
        return ObservedUsage(input_tokens, output_tokens)
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _usage_from_object(payload)


def _usage_from_object(value: object) -> ObservedUsage | None:
    if not isinstance(value, dict):
        return None
    value_object = cast(dict[str, object], value)
    candidates: list[object] = [value_object.get("usage")]
    message = value_object.get("message")
    if isinstance(message, dict):
        candidates.append(cast(dict[str, object], message).get("usage"))
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_object = cast(dict[str, object], candidate)
        input_tokens = _nonnegative_int(candidate_object.get("input_tokens"))
        if (
            "cache_read_input_tokens" in candidate_object
            or "cache_creation_input_tokens" in candidate_object
        ):
            # Full valid cache usage was normalized above. An incomplete or
            # contradictory cache record cannot justify an uncached-only total.
            input_tokens = None
        output_tokens = _nonnegative_int(candidate_object.get("output_tokens"))
        if input_tokens is not None or output_tokens is not None:
            return ObservedUsage(input_tokens, output_tokens)
    return None


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _validate_run_request_id(value: str | None) -> None:
    if (
        value is None
        or not value.strip()
        or len(value) > 256
        or any(character in value for character in "\r\n")
    ):
        raise ModelGatewayError(
            "request_id must be a nonempty single-line value of at most 256 characters"
        )


def error_response(status: HTTPStatus, reason: str) -> GatewayResponse:
    # Keep error bodies code-only.  Validation details must not echo request
    # content, upstream responses, or credentials into a harness transcript.
    body = json.dumps(
        {"type": "error", "error": {"type": "gateway_error", "message": reason}},
        separators=(",", ":"),
    ).encode("utf-8")
    return GatewayResponse(
        int(status),
        {"content-type": "application/json", "cache-control": "no-store"},
        body,
    )

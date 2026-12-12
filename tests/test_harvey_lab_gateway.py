"""Native LAB must account for both SDK phases before publishing any score."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path

import pytest
from legalforecast.multiharness.container_harness.model_gateway_protocol import (
    AnthropicModelGateway,
)
from legalforecast.multiharness.harvey_lab.core_bridge import run_lab_core
from legalforecast.multiharness.harvey_lab.core_request import LabRoute
from legalforecast.multiharness.harvey_lab.core_runtime import LabCoreError
from legalforecast.multiharness.harvey_lab.gateway import LabCoreGateway, LabJournal

from test_container_model_gateway_spend import (
    _FakeSpendController,
    _FakeUpstream,
    _policy,
)
from test_harvey_lab_core import RecordingRuntime, _request, _runtime

MODEL = "claude-sonnet-4-6"
REQUEST = replace(_request(), model=MODEL, judge_model=MODEL)
USAGE = {
    "input_tokens": 8,
    "cache_read_input_tokens": 3,
    "cache_creation_input_tokens": 2,
    "output_tokens": 7,
}


class _Journal(_FakeSpendController):
    _claimed = False

    def claim_fresh_journal(self) -> bool:
        if self._claimed or self.authorize_calls:
            return False
        self._claimed = True
        return True

    def settlement_totals(self) -> tuple[int, int]:
        return len(self.settle_calls), 29 * len(self.settle_calls)


@pytest.fixture
def upstream() -> Iterator[_FakeUpstream]:
    provider = _FakeUpstream(json.dumps({"usage": USAGE}).encode())
    try:
        yield provider
    finally:
        provider.close()


def _gateway(upstream: _FakeUpstream, journal: LabJournal) -> LabCoreGateway:
    return LabCoreGateway(
        _policy(
            upstream,
            allowed_models=frozenset({MODEL}),
            max_output_tokens=64_000,
            max_total_output_tokens=128_000,
        ),
        journal,
    )


def _message(
    route: LabRoute,
    *,
    temperature: object = 0.0,
    version: str = "2023-06-01",
    retries: int = 0,
    **extra: object,
) -> int:
    # Stand in for a listener handed to the host by the isolated SDK process.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with route.serve(listener):
            return _post(
                route, listener.getsockname()[1], temperature, version, retries, extra
            )


def _post(
    route: LabRoute,
    port: int,
    temperature: object,
    version: str,
    retries: int,
    extra: dict[str, object],
) -> int:
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(
            "POST",
            "/v1/messages",
            json.dumps(
                {
                    "model": MODEL,
                    "temperature": temperature,
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "offline"}],
                    **extra,
                }
            ),
            headers={
                "x-api-key": route.token,
                "anthropic-version": version,
                "x-stainless-retry-count": str(retries),
            },
        )
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def _install_sdk(
    monkeypatch: pytest.MonkeyPatch, *, skip: str = "", status: int = 200
) -> None:
    monkeypatch.setattr(RecordingRuntime, "expected", REQUEST)
    invoke = RecordingRuntime.invoke

    def send(
        self: RecordingRuntime,
        module: str,
        arguments: tuple[str, ...],
        *,
        route: LabRoute,
        **kwargs: object,
    ) -> None:
        assert kwargs["provider_env"] == ()
        assert route.token == "run-capability-sentinel"
        if kwargs["phase"] != skip:
            assert _message(route) == status
            if kwargs["phase"] == "evaluate" and skip != "last":
                assert _message(route) == status
        invoke(self, module, arguments, **kwargs)

    monkeypatch.setattr(RecordingRuntime, "invoke", send)


def test_solver_and_judge_share_one_journal(
    tmp_path: Path, upstream: _FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sdk(monkeypatch)
    journal = _Journal()
    output = tmp_path / "run"
    result = run_lab_core(
        _runtime(tmp_path), REQUEST, output, gateway=_gateway(upstream, journal)
    )
    assert (
        len(upstream.requests)
        == len(journal.authorize_calls)
        == len(journal.transport_started_calls)
        == 3
    )
    assert {call[0] for call in journal.authorize_calls} == {REQUEST.upstream_run_id}
    phase = {
        "requests": 1,
        "input_tokens": 13,
        "cache_read_tokens": 3,
        "cache_write_tokens": 2,
        "output_tokens": 7,
        "settled_microusd": 29,
    }
    assert result["gateway"] == {
        "solve": phase,
        "evaluate": {k: 2 * v for k, v in phase.items()},
        "total": {k: 3 * v for k, v in phase.items()},
    }
    public = (output / "public/scores.json").read_text()
    assert "run-capability-sentinel" not in public
    assert "provider-sentinel" not in public
    assert json.loads(public)["gateway"] == result["gateway"]
    assert json.loads(public)["wall_elapsed_ms"] > 0


@pytest.mark.parametrize("skip", ["solve", "evaluate"])
def test_missing_phase_blocks_publication(
    tmp_path: Path, upstream: _FakeUpstream, monkeypatch: pytest.MonkeyPatch, skip: str
) -> None:
    _install_sdk(monkeypatch, skip=skip)
    with pytest.raises(LabCoreError, match="no settled request"):
        run_lab_core(
            _runtime(tmp_path),
            REQUEST,
            tmp_path / "run",
            gateway=_gateway(upstream, _Journal()),
        )
    assert len(upstream.requests) == (0 if skip == "solve" else 1)
    assert not (tmp_path / "run/public").exists()


def test_missing_cache_usage_is_ambiguous(
    tmp_path: Path, upstream: _FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream._body = b'{"usage":{"input_tokens":8,"output_tokens":7}}'
    journal = _Journal()
    _install_sdk(monkeypatch, status=502)
    with pytest.raises(LabCoreError, match="unsettled"):
        run_lab_core(
            _runtime(tmp_path),
            REQUEST,
            tmp_path / "run",
            gateway=_gateway(upstream, journal),
        )
    assert len(upstream.requests) == 1
    assert not journal.settle_calls
    assert journal.failure_calls[0][2] is True
    assert not (tmp_path / "run/public").exists()


def test_limited_temperature_contract(tmp_path: Path, upstream: _FakeUpstream) -> None:
    gateway = _gateway(upstream, _Journal())
    run = gateway.start(REQUEST, tmp_path)
    with run.phase("solve") as route:
        assert _message(route, temperature=False) == 400
        assert _message(route, temperature=0.2) == 400
        assert _message(route, version="2026-10-21") == 400
        assert _message(route, thinking={"type": "enabled"}) == 400
        assert _message(route) == 200
    assert len(upstream.requests) == 1


def test_gateway_refuses_direct_keys_and_mismatched_judge(
    tmp_path: Path, upstream: _FakeUpstream
) -> None:
    gateway = _gateway(upstream, _Journal())
    for bad in [
        replace(REQUEST, provider_env=("ANTHROPIC_API_KEY",)),
        replace(REQUEST, judge_model="other"),
        replace(REQUEST, reasoning_effort="high"),
    ]:
        with pytest.raises(LabCoreError):
            gateway.start(bad, tmp_path)
    assert not upstream.requests


def test_ordinary_gateway_still_refuses_legacy_temperature(
    upstream: _FakeUpstream,
) -> None:
    policy = _policy(upstream, allowed_models=frozenset({MODEL}))
    gateway = AnthropicModelGateway(policy)
    response = gateway.handle(
        json.dumps(
            {"model": MODEL, "temperature": 0.0, "max_tokens": 10, "messages": []}
        ).encode(),
        api_key=policy.capability_token,
        headers={"anthropic-version": "2023-06-01"},
    )
    assert response.status_code == 400
    assert b"temperature" in response.body
    assert not upstream.requests


def test_solver_uses_up_shared_request_budget(
    tmp_path: Path, upstream: _FakeUpstream
) -> None:
    journal = _Journal()
    gateway = _gateway(upstream, journal)
    limited = replace(gateway, policy=replace(gateway.policy, max_requests=1))
    run = limited.start(REQUEST, tmp_path)
    with run.phase("solve") as route:
        assert _message(route) == 200
    with pytest.raises(LabCoreError, match="no settled request"):
        with run.phase("evaluate") as route:
            assert _message(route) == 429
    assert len(upstream.requests) == len(journal.settle_calls) == 1


def test_journal_must_include_judge(
    tmp_path: Path, upstream: _FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sdk(monkeypatch)

    class MissingSettlement(_Journal):
        def settlement_totals(self) -> tuple[int, int]:
            return (1, 29) if self.settle_calls else (0, 0)

    with pytest.raises(LabCoreError, match="evaluate has unsettled"):
        run_lab_core(
            _runtime(tmp_path),
            REQUEST,
            tmp_path / "run",
            gateway=_gateway(upstream, MissingSettlement()),
        )
    assert len(upstream.requests) == 3
    assert not (tmp_path / "run/public").exists()


def test_criterion_without_gateway_usage_blocks_publication(
    tmp_path: Path, upstream: _FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sdk(monkeypatch, skip="last")
    with pytest.raises(LabCoreError, match="fewer judge requests"):
        run_lab_core(
            _runtime(tmp_path),
            REQUEST,
            tmp_path / "run",
            gateway=_gateway(upstream, _Journal()),
        )
    assert not (tmp_path / "run/public").exists()


@pytest.mark.parametrize("failure", ["authorization", "upstream", "settlement"])
def test_failed_request_prevents_later_charges(
    tmp_path: Path, upstream: _FakeUpstream, failure: str
) -> None:
    journal = _Journal()
    run = _gateway(upstream, journal).start(REQUEST, tmp_path)
    if failure == "authorization":
        journal.authorize_error = ValueError("reservation already used")
    elif failure == "settlement":
        journal.settle_result = False
    else:
        upstream.status = 529
        upstream._body = b'{"type":"error"}'
    with pytest.raises(LabCoreError, match="unsettled"):
        with run.phase("solve") as route:
            assert _message(route) in {502, 503}
            journal.authorize_error = None
            journal.settle_result = True
            upstream.status = 200
            upstream._body = json.dumps({"usage": USAGE}).encode()
            assert _message(route) == 400
    assert len(journal.authorize_calls) == 1
    assert len(upstream.requests) == (0 if failure == "authorization" else 1)
    with pytest.raises(LabCoreError, match="fresh"):
        _gateway(upstream, journal).start(REQUEST, tmp_path / "another-run")
    if failure == "upstream":
        assert journal.failure_calls[0][1:] == ("gateway_upstream_error", True)


@pytest.mark.parametrize("end", ["complete", "early", "error", "no-delta"])
def test_lab_stream_requires_final_usage_and_stop(
    tmp_path: Path, upstream: _FakeUpstream, end: str
) -> None:
    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {"usage": {**USAGE, "output_tokens": 1}}}
    ]
    if end != "no-delta":
        events.append({"type": "message_delta", "usage": {"output_tokens": 42}})
    if end == "error":
        events.append({"type": "error", "error": {"type": "overloaded_error"}})
    if end != "early":
        events.append({"type": "message_stop"})
    upstream.content_type = "text/event-stream"
    upstream._body = "".join(
        f"data: {json.dumps(event)}\n\n" for event in events
    ).encode()
    journal = _Journal()
    run = _gateway(upstream, journal).start(REQUEST, tmp_path)
    if end == "complete":
        with run.phase("solve") as route:
            assert _message(route, stream=True) == 200
        assert journal.settle_calls[0][-2:] == (13, 42)
        assert run.evidence["solve"]["output_tokens"] == 42
    else:
        with pytest.raises(LabCoreError, match="unsettled"):
            with run.phase("solve") as route:
                assert _message(route, stream=True) == 502
                assert _message(route, stream=True) == 400
        assert not journal.settle_calls
        assert journal.failure_calls[0][1:] == ("gateway_usage_missing", True)
        assert len(upstream.requests) == 1


@pytest.mark.parametrize(
    "limits",
    [
        {"max_requests": 2},
        {"max_output_tokens": 63_999},
        {"max_total_output_tokens": 63_999},
    ],
)
def test_impossible_policy_fails_before_first_solver_call(
    tmp_path: Path,
    upstream: _FakeUpstream,
    monkeypatch: pytest.MonkeyPatch,
    limits: dict[str, int],
) -> None:
    _install_sdk(monkeypatch)
    journal = _Journal()
    gateway = _gateway(upstream, journal)
    with pytest.raises(LabCoreError, match="budget"):
        run_lab_core(
            _runtime(tmp_path),
            REQUEST,
            tmp_path / "run",
            gateway=replace(gateway, policy=replace(gateway.policy, **limits)),
        )
    assert not journal.authorize_calls
    assert not upstream.requests


def test_lab_sdk_retry_after_slow_success_cannot_charge_twice(
    tmp_path: Path, upstream: _FakeUpstream
) -> None:
    journal = _Journal()
    run = _gateway(upstream, journal).start(REQUEST, tmp_path)
    with pytest.raises(LabCoreError, match="unsettled"):
        with run.phase("solve") as route:
            assert _message(route) == 200
            assert _message(route, retries=1) == 503
            assert _message(route, retries=2) == 400
    assert len(upstream.requests) == len(journal.authorize_calls) == 1
    assert journal.settlement_totals() == (1, 29)

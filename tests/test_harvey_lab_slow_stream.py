"""Keep the pinned client connected without disclosing unsettled LAB output."""

from __future__ import annotations

import json
import socket
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Event

import pytest
from legalforecast.multiharness.container_harness import model_gateway_protocol
from legalforecast.multiharness.harvey_lab.core_request import LabCoreError

from test_container_model_gateway_spend import _FakeUpstream
from test_harvey_lab_gateway import MODEL, REQUEST, USAGE, _gateway, _Journal


class _PausedStream(_FakeUpstream):
    def __init__(self) -> None:
        self.resume = Event()
        events = [
            {"type": "message_start", "message": {"usage": USAGE}},
            {"type": "message_delta", "usage": {"output_tokens": 23}},
            {"type": "message_stop"},
        ]
        super().__init__(
            b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
        )
        self.content_type = "text/event-stream"

    def write_body(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        # Even an incomplete first event must be enough to keep the SDK alive.
        handler.wfile.write(body[:18])
        if self.resume.wait(5):
            handler.wfile.write(body[18:])

    def close(self) -> None:
        self.resume.set()
        super().close()


@pytest.mark.parametrize(
    "failure", [None, "length", "chunked", "settlement", "disconnect"]
)
def test_lab_stream_sends_only_comments_before_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    monkeypatch.setattr(model_gateway_protocol, "LAB_KEEPALIVE_SECONDS", 0)
    provider = _PausedStream()
    if failure in {"length", "chunked"}:
        provider.incomplete = failure
    journal = _Journal(settle_result=failure != "settlement")
    run = _gateway(provider, journal).start(REQUEST, tmp_path)

    def solve() -> bytes:
        with run.phase("solve") as route, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with route.serve(listener):
                conn = HTTPConnection(*listener.getsockname(), timeout=2)
                try:
                    body = {
                        "model": MODEL,
                        "max_tokens": 32,
                        "stream": True,
                        "messages": [{"role": "user", "content": "offline"}],
                    }
                    conn.request(
                        "POST",
                        "/v1/messages",
                        json.dumps(body),
                        headers={
                            "x-api-key": route.token,
                            "anthropic-version": "2023-06-01",
                        },
                    )
                    with conn.getresponse() as reply:
                        assert reply.status == 200
                        assert reply.getheader("content-type") == "text/event-stream"
                        assert reply.readline().startswith(b":")
                        assert reply.readline() == b"\n"
                        assert not journal.settle_calls
                        if failure == "disconnect":
                            return b""
                        provider.resume.set()
                        data = reply.read()
                        if failure:
                            assert b"event: error\n" in data
                            assert b"message_start" not in data and b"usage" not in data
                        return data
                finally:
                    conn.close()
                    provider.resume.set()

    try:
        if failure in {"length", "chunked", "settlement"}:
            # Observe what the HTTP client received before the phase rejects it.
            with pytest.raises(LabCoreError, match="unsettled"):
                solve()
            assert run.gateway.lab_stopped and not run.evidence
        else:
            data = solve()
            if not failure:
                assert data.endswith(provider._body)
            assert run.evidence["solve"]["output_tokens"] == 23
        assert len(provider.requests) == 1
        if failure in {"length", "chunked"}:
            assert not journal.settle_calls
            assert journal.failure_calls[0][1:] == ("gateway_transport_error", True)
        else:
            assert journal.settle_calls[0][1] == provider._body
    finally:
        provider.close()

"""Run the actual pinned solver, Podman sandbox and judge with offline replies."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from legalforecast.multiharness.harvey_lab.core_bridge import run_lab_core
from legalforecast.multiharness.harvey_lab.gateway import LabCoreGateway

from test_container_model_gateway_spend import _FakeUpstream, _policy
from test_harvey_lab_core import _real_runtime
from test_harvey_lab_gateway import MODEL, REQUEST
from test_harvey_lab_settlement import lab_controller
from test_provider_spend_dynamodb import InMemoryDynamoRunner

# The sandbox writes a genuine DOCX and the native evaluator reads it.
_WRITE_MEMO = """node -e 'const {Document,Paragraph,Packer}=require("docx");
const doc=new Document({sections:[{children:[new Paragraph("Offline fixture")]}]});
Packer.toBuffer(doc).then(b=>require("fs").writeFileSync("/workspace/output/issue-identification-memo.docx",b))'"""


class _LabMessages(_FakeUpstream):
    def reply(self) -> tuple[str, bytes]:
        payload = json.loads(self.requests[-1])
        index = len(self.requests)
        usage = {
            "input_tokens": 11,
            "cache_read_input_tokens": 2,
            "cache_creation_input_tokens": 1,
            "output_tokens": 7,
        }
        message = {
            "id": f"msg_{index}",
            "type": "message",
            "role": "assistant",
            "model": payload["model"],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": usage,
            "content": [],
        }
        if not payload.get("tools"):
            answer = {
                "reasoning": "Private fixture",
                "verdict": "fail" if index == 3 else "pass",
            }
            message["content"] = [{"type": "text", "text": json.dumps(answer)}]
            return "application/json", json.dumps(message).encode()

        message["stop_reason"] = None
        message["usage"] = {**usage, "output_tokens": 0}
        if index == 1:
            block = {
                "type": "tool_use",
                "id": "toolu_write",
                "name": "bash",
                "input": {},
            }
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps({"command": _WRITE_MEMO}),
            }
            stop = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "Done"}
            stop = "end_turn"
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": usage["output_tokens"]},
            },
            {"type": "message_stop"},
        ]
        return "text/event-stream", b"".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            for event in events
        )


def test_real_metered_lab_with_offline_provider(tmp_path: Path) -> None:
    if os.environ.get("LFB_LAB_NETWORK_E2E") != "1":
        pytest.skip("requires isolated rootless Podman storage and the LAB image")
    runtime = _real_runtime()
    request = replace(
        REQUEST,
        task_id="employment-labor/identify-issues-in-counterparty-motion-brief",
        sandbox_image=os.environ["LAB_CORE_SANDBOX_IMAGE"],
        timeout_seconds=180,
    )
    journal = lab_controller(InMemoryDynamoRunner())
    upstream = _LabMessages(b"")
    try:
        policy = _policy(
            upstream,
            allowed_models=frozenset({MODEL}),
            max_requests=32,
            max_input_tokens=500_000,
            max_total_input_tokens=3_000_000,
            max_output_tokens=64_000,
            max_total_output_tokens=1_000_000,
        )
        output = tmp_path / "run"
        run_lab_core(runtime, request, output, gateway=LabCoreGateway(policy, journal))
    finally:
        upstream.close()
    public = (output / "public/scores.json").read_text()
    assert "Private fixture" not in public
    result = json.loads(public)
    assert (result["n_passed"], result["n_criteria"], result["score"]) == (22, 23, 0)
    journal_state = journal.authority.snapshot()
    assert len(upstream.requests) == journal_state.attempt_count == 25
    assert journal_state.settled_attempt_count == 25
    assert (
        journal_state.ambiguous_attempt_count
        == journal_state.reserved_attempt_count
        == 0
    )
    # Fixture rates per million: 11*5 + 2*0.5 + 1*6.25 + 7*25.
    # Each call rounds up to 238 microdollars at settlement.
    assert journal_state.committed_microusd == 25 * 238
    assert b"tool_result" in upstream.requests[1]
    for key, count in (("solve", 2), ("evaluate", 23), ("total", 25)):
        assert result["gateway"][key] == {
            "requests": count,
            "input_tokens": count * 14,
            "output_tokens": count * 7,
            "cache_read_tokens": count * 2,
            "cache_write_tokens": count,
            "settled_microusd": count * 238,
        }

from __future__ import annotations

from dataclasses import replace

import legalforecast.runner.managed_execution as managed_execution
import pytest
from legalforecast.evals.model_registry import LongContextSurcharge, ModelRegistryEntry
from legalforecast.runner.anthropic_cache import anthropic_cache_cost
from legalforecast.runner.managed_execution import (
    ManagedResponseUsage,
    ManagedToolAgentResult,
)
from legalforecast.runner.managed_receipt import add_managed_cost_evidence
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage


def _entry() -> ModelRegistryEntry:
    return ModelRegistryEntry.from_record(
        {
            "provider": "openai",
            "model_id": "gpt-5.6-luna",
            "display_name": "GPT-5.6 Luna",
            "model_version_or_snapshot": "gpt-5.6-luna",
            "release_timestamp": "2026-06-26T00:00:00Z",
            "release_timestamp_source": "fixture",
            "provider_training_cutoff_status": "known",
            "provider_training_cutoff": "2026-02-16",
            "temperature": 0,
            "top_p": 1,
            "reasoning_effort": "high",
            "max_output_tokens": 16000,
            "network_disabled": True,
            "search_disabled": True,
            "tool_policy": "controlled_docket_tool_only",
            "context_limit": 1050000,
            "pricing_source": "fixture",
            "input_token_price": 1.0,
            "output_token_price": 6.0,
            "known_cutoff_publicity_caveats": [],
        }
    )


def test_managed_cost_reconstructs_cached_input_at_authoritative_rates() -> None:
    entry = replace(
        _entry(),
        cache_read_token_price=0.2,
        cache_write_token_price=0.5,
    )
    usage = ManagedResponseUsage(
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=400,
        cache_write_tokens=100,
        reasoning_tokens=30,
    )
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model=entry.model_version_or_snapshot,
        finish_reason="stop",
        service_tier="flex",
        called_tools=("read",),
        response_usages=((1000, 200),),
        response_usage_details=(usage,),
    )

    evidence = managed_execution._managed_result_cost_evidence(entry, result=result)

    # Input is inclusive: 500 uncached + 400 read + 100 write. Reasoning is
    # already included in the normalized 200 output tokens and is not added.
    assert evidence.amount_usd == pytest.approx(0.00183)
    assert evidence.basis == "estimated_from_pricing_snapshot"
    assert evidence.method == "cache_aware_usage_reconstruction"
    assert evidence.rate_provenance == "fixture"


def test_managed_cost_keeps_missing_cache_usage_as_a_legacy_estimate() -> None:
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model="gpt-5.6-luna",
        finish_reason="stop",
        service_tier="flex",
        called_tools=("read",),
        response_usages=((1000, 200),),
    )

    evidence = managed_execution._managed_result_cost_evidence(_entry(), result=result)

    assert evidence.amount_usd == pytest.approx(0.0022)
    assert evidence.method == "legacy_uncached_usage_estimate"
    assert evidence.basis == "estimated_from_pricing_snapshot"


def test_managed_cost_reconstructs_read_cache_without_write_rate() -> None:
    entry = replace(_entry(), cache_read_token_price=0.2)
    usage = ManagedResponseUsage(
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=400,
        cache_write_tokens=0,
    )
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model=entry.model_version_or_snapshot,
        finish_reason="stop",
        service_tier="flex",
        called_tools=("read",),
        response_usages=((1000, 200),),
        response_usage_details=(usage,),
    )

    evidence = managed_execution._managed_result_cost_evidence(entry, result=result)

    assert evidence.amount_usd == pytest.approx(0.00188)
    assert evidence.method == "cache_aware_usage_reconstruction"


def test_managed_response_usage_serialization_does_not_invent_omitted_dimensions() -> (
    None
):
    assert ManagedResponseUsage(10, 5).to_record() == {
        "input_tokens": 10,
        "output_tokens": 5,
    }


def test_request_usage_defaults_do_not_prove_cache_was_reported() -> None:
    response = ModelResponse(
        parts=[],
        usage=RequestUsage(input_tokens=100, output_tokens=20),
        model_name="gpt-5.6-luna",
        provider_name="openai",
        finish_reason="stop",
    )

    usage = managed_execution._managed_response_usage(response)

    assert usage.cache_read_tokens is None
    assert usage.cache_write_tokens is None
    assert usage.to_record() == {"input_tokens": 100, "output_tokens": 20}


def test_explicit_zero_cache_dimensions_are_retained() -> None:
    response = ModelResponse(
        parts=[],
        usage=RequestUsage(
            input_tokens=100,
            output_tokens=20,
            cache_read_tokens=0,
            cache_write_tokens=0,
            details={"cache_read_tokens": 0, "cache_write_tokens": 0},
        ),
        model_name="gpt-5.6-luna",
        provider_name="openai",
        finish_reason="stop",
    )

    usage = managed_execution._managed_response_usage(response)

    assert usage.cache_read_tokens == 0
    assert usage.cache_write_tokens == 0


def test_payload_cost_validation_reuses_anthropic_cache_rates() -> None:
    record = _entry().to_record()
    record.update(
        {
            "provider": "anthropic",
            "model_id": "claude-opus-5",
            "model_version_or_snapshot": "claude-opus-5",
            "input_token_price": 5.0,
            "output_token_price": 25.0,
            "reasoning_effort": None,
        }
    )
    entry = ModelRegistryEntry.from_record(record)
    usage = ManagedResponseUsage(
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=400,
        cache_write_tokens=100,
    )
    expected_cost, metadata = anthropic_cache_cost(
        entry,
        response_usages=((1000, 200),),
        cache_usages=((400, 100),),
    )

    evidence = managed_execution._managed_payload_cost_evidence(
        entry,
        estimated_cost=expected_cost,
        usage_details=(usage,),
        gateway_metadata=(),
        cost_basis=str(metadata["cost_basis"]),
        cost_method=str(metadata["cost_method"]),
        rate_provenance=str(metadata["rate_provenance"]),
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model="claude-opus-5",
        finish_reason="stop",
        service_tier="unreported",
        thoughts_tokens=0,
    )

    assert evidence.amount_usd == pytest.approx(expected_cost)
    assert evidence.method == "anthropic_cache_aware_usage_reconstruction"


def test_managed_response_usage_preserves_provider_dimensions_once() -> None:
    response = ModelResponse(
        parts=[],
        usage=RequestUsage(
            input_tokens=100,
            cache_read_tokens=40,
            cache_write_tokens=10,
            output_tokens=20,
            details={"thoughts_tokens": 7},
        ),
        model_name="gpt-5.6-luna",
        provider_name="openai",
        finish_reason="stop",
    )

    usage = managed_execution._managed_response_usage(response)

    assert usage.to_record() == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 40,
        "cache_write_tokens": 10,
        "reasoning_tokens": 7,
    }


def test_receipt_projection_labels_charged_gateway_amount() -> None:
    receipt: dict[str, object] = {
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "estimated_cost_microusd": 1000,
        }
    }

    add_managed_cost_evidence(
        receipt,
        {
            "cost_basis": "provider_reported",
            "cost_method": "gateway_reported_charge",
            "rate_provenance": "gateway_response_metadata",
            "service_tier": "standard",
            "response_usage_details": "not_reported",
        },
    )

    assert receipt["cost_evidence"] == {
        "basis": "provider_reported",
        "method": "gateway_reported_charge",
        "rate_provenance": "gateway_response_metadata",
        "service_tier": "standard",
        "charged_cost_microusd": 1000,
    }


def test_registry_round_trips_optional_cache_rates() -> None:
    entry = ModelRegistryEntry.from_record(
        {
            "provider": "openai",
            "model_id": "gpt-6-astra",
            "display_name": "GPT-6 Astra",
            "model_version_or_snapshot": "gpt-6-astra",
            "provider_training_cutoff_status": "unknown",
            "max_output_tokens": 128000,
            "network_disabled": True,
            "search_disabled": True,
            "tool_policy": "controlled_docket_tool_only",
            "context_limit": 1050000,
            "pricing_source": "frozen provider pricing table",
            "input_token_price": 5.0,
            "output_token_price": 25.0,
            "cache_read_token_price": 0.5,
            "cache_write_token_price": 0.5,
            "known_cutoff_publicity_caveats": [],
        }
    )

    record = entry.to_record()
    assert record["cache_read_token_price"] == 0.5
    assert record["cache_write_token_price"] == 0.5
    restored = ModelRegistryEntry.from_record(record)
    assert restored.cache_read_token_price == 0.5
    assert restored.cache_write_token_price == 0.5


def test_openai_sdk_read_cache_prices_without_inventing_write_evidence() -> None:
    entry = replace(_entry(), cache_read_token_price=0.5)
    sdk_usage = RequestUsage.extract(
        {
            "model": "gpt-4o",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        },
        provider="openai",
        provider_url="https://api.openai.com/v1",
        provider_fallback="openai",
        api_flavor="chat",
    )
    usage = managed_execution._managed_response_usage(
        ModelResponse(parts=[], usage=sdk_usage)
    )
    assert usage.cache_read_tokens == 400
    assert usage.cache_write_tokens is None
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model=entry.model_version_or_snapshot,
        finish_reason="stop",
        service_tier="flex",
        called_tools=("read",),
        response_usages=((1000, 200),),
        response_usage_details=(usage,),
    )
    evidence = managed_execution._managed_result_cost_evidence(entry, result=result)
    assert evidence.amount_usd == pytest.approx(0.0020)
    assert evidence.method == "cache_aware_usage_reconstruction"
    assert "cache_write_tokens" not in usage.to_record()


def test_gpt41_standard_cost_preserves_cached_input_discount() -> None:
    entry = replace(
        _entry(),
        model_id="gpt-4.1-2025-04-14",
        model_version_or_snapshot="gpt-4.1-2025-04-14",
        reasoning_effort=None,
        input_token_price=2.0,
        output_token_price=8.0,
        cache_read_token_price=0.5,
        pricing_source="https://developers.openai.com/api/docs/models/gpt-4.1",
    )
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=1000,
        output_tokens=200,
        served_model=entry.model_version_or_snapshot,
        finish_reason="stop",
        service_tier="default",
        called_tools=("read",),
        response_usages=((1000, 200),),
        response_usage_details=(
            ManagedResponseUsage(
                input_tokens=1000, output_tokens=200, cache_read_tokens=400
            ),
        ),
    )
    evidence = managed_execution._managed_result_cost_evidence(entry, result=result)
    # 600 uncached at $2/M + 400 cached at $0.50/M + 200 output at $8/M.
    assert evidence.amount_usd == pytest.approx(0.003)
    assert evidence.method == "cache_aware_usage_reconstruction"
    assert evidence.rate_provenance == entry.pricing_source


@pytest.mark.parametrize(
    ("model", "checked", "expected"),
    [
        ("argon", "2026-10-15", 0.32),
        ("carbon", "2026-11-12", 0.32),
        ("carbon", "2026-12-11", 0.64),
        ("hydrogen", "2026-11-12", 0.24),
        ("neon", "2026-12-16", 0.48),
    ],
)
def test_gemini4_implicit_cache_preserves_omission_but_reconstructs_cost(
    model: str, checked: str, expected: float
) -> None:
    from pathlib import Path

    from legalforecast.evals.model_registry import load_model_registry

    entry = load_model_registry(
        Path(f"model_registries/cycle-1-agentic-gemini-4-{model}-high-{checked}.json")
    ).entries[0]
    usage = ManagedResponseUsage(300000, 10000, cache_read_tokens=200000)
    result = ManagedToolAgentResult(
        raw_output="{}",
        request_count=1,
        input_tokens=300000,
        output_tokens=10000,
        served_model=entry.model_id,
        finish_reason="stop",
        service_tier="default",
        called_tools=("read",),
        response_usages=((300000, 10000),),
        response_usage_details=(usage,),
    )
    evidence = managed_execution._managed_result_cost_evidence(entry, result=result)
    assert evidence.amount_usd == pytest.approx(expected)
    assert evidence.method == "cache_aware_usage_reconstruction"
    assert "cache_write_tokens" not in usage.to_record()


def test_managed_cost_applies_long_context_surcharge_per_provider_request() -> None:
    entry = replace(
        _entry(),
        long_context_surcharge=LongContextSurcharge(
            threshold_input_tokens=100,
            input_price_multiplier=2.0,
            output_price_multiplier=2.0,
        ),
    )

    below_threshold_turns = managed_execution._managed_estimated_cost(
        entry,
        response_usages=((60, 10), (60, 10)),
    )
    one_surcharged_turn = managed_execution._managed_estimated_cost(
        entry,
        response_usages=((101, 10), (19, 10)),
    )

    assert below_threshold_turns == pytest.approx(0.00024)
    assert one_surcharged_turn == pytest.approx(0.000401)

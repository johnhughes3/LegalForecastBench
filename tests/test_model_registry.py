from __future__ import annotations

import json
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import legalforecast.runner.managed_execution as managed_execution
import pytest
from legalforecast.evals import (
    ModelRegistry,
    ToolPolicy,
    dump_model_registry,
    load_model_registry,
)
from legalforecast.evals.live_model_solver import OPENAI_SERVICE_TIER, _openai_request
from legalforecast.evals.model_registry import (
    LongContextSurcharge,
    ModelRegistryEntry,
    OpenAIReasoningEffort,
    TrainingCutoffStatus,
    earliest_eligible_decision_date,
    latest_release_timestamp,
    model_registry_entry_sha256,
    require_official_registry_entries,
)

ROOT = Path(__file__).resolve().parents[1]
PILOT_REGISTRY = ROOT / "model_registries" / "pilot-2026-04-24_to_2026-05-18.json"
ASTRA_FLEX_REGISTRY = (
    ROOT / "model_registries" / ("cycle-1-official-gpt-6-astra-flex-2026-09-08.json")
)
ASTRA_FLEX_CACHE_REGISTRY = (
    ROOT
    / "model_registries"
    / ("cycle-1-official-gpt-6-astra-flex-cache-aware-2026-09-10.json")
)
HELD_REGISTRY = (
    ROOT / "model_registries" / ("cycle-1-official-held-models-2026-09-08.json")
)
HELD_CACHE_REGISTRY = (
    ROOT
    / "model_registries"
    / ("cycle-1-official-held-models-cache-aware-2026-09-10.json")
)
CURRENT_SONNET_REGISTRY = (
    ROOT
    / "model_registries"
    / "cycle-1-2026-06-30-claude-sonnet-5-successor-2026-09-10.json"
)


def _registry_record() -> dict[str, object]:
    return {
        "provider": "example-provider",
        "model_id": "example-model",
        "display_name": "Example Model",
        "model_version_or_snapshot": "2026-05-14",
        "release_timestamp": "2026-05-14T09:00:00Z",
        "release_timestamp_source": "fixture release note",
        "provider_training_cutoff_status": "known",
        "provider_training_cutoff": "2026-04-01",
        "temperature": 0,
        "top_p": 1,
        "max_output_tokens": 4096,
        "network_disabled": True,
        "search_disabled": True,
        "tool_policy": "controlled_docket_tool_only",
        "context_limit": 200000,
        "pricing_source": "provider-price-sheet-2026-05-14",
        "input_token_price": 0.25,
        "output_token_price": 1.0,
        "known_cutoff_publicity_caveats": ["no stable public cutoff"],
    }


def _entry(**overrides: object) -> ModelRegistryEntry:
    record = _registry_record()
    record.update(overrides)
    return ModelRegistryEntry.from_record(record)


def test_model_registry_entry_round_trips_plan_fields() -> None:
    entry = ModelRegistryEntry.from_record(_registry_record())

    assert entry.provider == "example-provider"
    assert entry.model_id == "example-model"
    assert entry.tool_policy is ToolPolicy.CONTROLLED_DOCKET_TOOL_ONLY
    assert entry.provider_training_cutoff_status is TrainingCutoffStatus.KNOWN
    assert entry.release_timestamp == datetime(2026, 5, 14, 9, 0, tzinfo=UTC)

    record = entry.to_record()
    assert record["release_timestamp"] == "2026-05-14T09:00:00Z"
    assert record["release_timestamp_source"] == "fixture release note"
    assert record["provider_training_cutoff"] == "2026-04-01"
    assert record["temperature"] == 0.0
    json.dumps(record)


def test_registry_allows_provider_default_sampling_without_legacy_fields() -> None:
    record = _registry_record()
    del record["temperature"]
    del record["top_p"]

    entry = ModelRegistryEntry.from_record(record)

    assert entry.temperature is None
    assert entry.top_p is None
    serialized = entry.to_record()
    assert "temperature" not in serialized
    assert "top_p" not in serialized


def test_openai_reasoning_effort_round_trips_and_is_hash_bound() -> None:
    record = _registry_record()
    record["provider"] = "openai"
    record["reasoning_effort"] = "high"

    entry = ModelRegistryEntry.from_record(record)

    assert entry.reasoning_effort is OpenAIReasoningEffort.HIGH
    assert entry.to_record()["reasoning_effort"] == "high"
    assert model_registry_entry_sha256(entry) != model_registry_entry_sha256(
        ModelRegistryEntry.from_record({**record, "reasoning_effort": "medium"})
    )


@pytest.mark.parametrize(
    "reasoning_effort",
    ("minimal", "", 1, True),
)
def test_registry_rejects_invalid_openai_reasoning_effort(
    reasoning_effort: object,
) -> None:
    record = _registry_record()
    record["provider"] = "openai"
    record["reasoning_effort"] = reasoning_effort

    with pytest.raises((TypeError, ValueError), match="reasoning_effort"):
        ModelRegistryEntry.from_record(record)


def test_registry_rejects_reasoning_effort_for_providers_without_the_knob() -> None:
    record = _registry_record()
    record["provider"] = "anthropic"
    record["reasoning_effort"] = "high"

    with pytest.raises(ValueError, match=r"reasoning_effort is supported only"):
        ModelRegistryEntry.from_record(record)


def test_registry_accepts_reasoning_effort_for_xai() -> None:
    """xAI Chat Completions spells this control exactly as OpenAI does.

    Source: https://docs.x.ai/developers/model-capabilities/text/reasoning,
    checked 2026-08-30 -- a top-level ``reasoning_effort`` string.
    """

    record = _registry_record()
    record["provider"] = "xai"
    record["reasoning_effort"] = "high"

    assert ModelRegistryEntry.from_record(record).reasoning_effort is not None


@pytest.mark.parametrize("unsupported", ("none", "max"))
def test_registry_rejects_reasoning_efforts_xai_does_not_accept(
    unsupported: str,
) -> None:
    """Refuse locally what the provider would reject or silently ignore.

    Grok 4.6 documents low/medium/high/xhigh and states "Reasoning cannot be
    disabled", so ``none`` is invalid; ``max`` is an OpenAI-only level. Catching
    these at registry load turns a paid provider 400 into a free local failure.
    """

    record = _registry_record()
    record["provider"] = "xai"
    record["reasoning_effort"] = unsupported

    with pytest.raises(ValueError, match=r"does not accept reasoning_effort"):
        ModelRegistryEntry.from_record(record)


def test_model_registry_entry_round_trips_long_context_surcharge() -> None:
    record = _registry_record()
    record["long_context_surcharge"] = {
        "threshold_input_tokens": 300_000,
        "input_price_multiplier": 2.0,
        "output_price_multiplier": 1.5,
    }

    entry = ModelRegistryEntry.from_record(record)

    assert entry.long_context_surcharge == LongContextSurcharge(
        threshold_input_tokens=300_000,
        input_price_multiplier=2.0,
        output_price_multiplier=1.5,
    )
    assert (
        entry.to_record()["long_context_surcharge"] == record["long_context_surcharge"]
    )


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("threshold_input_tokens", 0),
        ("input_price_multiplier", 0.5),
        ("input_price_multiplier", float("nan")),
        ("output_price_multiplier", 0.5),
        ("output_price_multiplier", float("inf")),
    ),
)
def test_model_registry_rejects_invalid_long_context_surcharge(
    field_name: str,
    value: int | float,
) -> None:
    record = _registry_record()
    surcharge = {
        "threshold_input_tokens": 300_000,
        "input_price_multiplier": 2.0,
        "output_price_multiplier": 1.5,
    }
    surcharge[field_name] = value
    record["long_context_surcharge"] = surcharge

    with pytest.raises(ValueError, match=field_name):
        ModelRegistryEntry.from_record(record)


def test_model_registry_entry_hash_is_canonical() -> None:
    entry = _entry()

    assert model_registry_entry_sha256(entry) == model_registry_entry_sha256(
        ModelRegistryEntry.from_record(dict(reversed(tuple(entry.to_record().items()))))
    )
    assert model_registry_entry_sha256(entry) != model_registry_entry_sha256(
        _entry(input_token_price=entry.input_token_price + 0.01)
    )


def test_registry_exports_model_run_metadata_for_eligibility_schema() -> None:
    entry = ModelRegistryEntry.from_record(_registry_record())

    run_metadata = entry.to_model_run_metadata(datetime(2026, 5, 14, 12, 0, tzinfo=UTC))

    assert run_metadata.provider == entry.provider
    assert run_metadata.model_name == entry.model_id
    assert run_metadata.network_disabled is True
    assert run_metadata.search_disabled is True
    assert run_metadata.provider_training_cutoff_status is TrainingCutoffStatus.KNOWN


def test_registry_rejects_missing_required_fields() -> None:
    record = _registry_record()
    del record["pricing_source"]

    with pytest.raises(ValueError, match="pricing_source is required"):
        ModelRegistryEntry.from_record(record)


def test_registry_rejects_unknown_cutoff_date() -> None:
    record = _registry_record()
    record["provider_training_cutoff_status"] = "unknown"

    with pytest.raises(ValueError, match="must be omitted"):
        ModelRegistryEntry.from_record(record)


def test_registry_rejects_release_timestamp_without_source() -> None:
    record = _registry_record()
    del record["release_timestamp_source"]

    with pytest.raises(ValueError, match="release_timestamp_source is required"):
        ModelRegistryEntry.from_record(record)


def test_registry_rejects_duplicate_provider_model_ids() -> None:
    record = _registry_record()

    with pytest.raises(ValueError, match="duplicate model registry entries"):
        ModelRegistry.from_records([record, record])


def test_registry_file_load_and_dump(tmp_path) -> None:
    path = tmp_path / "models.json"
    path.write_text(json.dumps([_registry_record()]), encoding="utf-8")

    registry = load_model_registry(path)
    assert registry.get("example-provider", "example-model").display_name == (
        "Example Model"
    )

    output_path = tmp_path / "models.out.json"
    dump_model_registry(registry, output_path)
    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        registry.entries[0].to_record()
    ]


def test_pilot_registry_contains_requested_model_matrix() -> None:
    registry = load_model_registry(PILOT_REGISTRY)

    assert {entry.registry_key for entry in registry.entries} == {
        "openai:gpt-5.4-mini",
        "anthropic:claude-sonnet-4-6",
    }
    for entry in registry.entries:
        assert entry.release_timestamp_source
        assert entry.network_disabled is True
        assert entry.search_disabled is True
        assert entry.tool_policy is ToolPolicy.CONTROLLED_DOCKET_TOOL_ONLY
        assert entry.input_token_price > 0
        assert entry.output_token_price > 0


def test_latest_release_timestamp_uses_latest_official_model_release() -> None:
    older = _entry(
        provider="older-provider",
        model_id="older-model",
        release_timestamp="2026-05-14T09:00:00Z",
    )
    newer = _entry(
        provider="newer-provider",
        model_id="newer-model",
        release_timestamp="2026-05-16T03:30:00Z",
    )

    assert latest_release_timestamp((older, newer)) == datetime(
        2026,
        5,
        16,
        3,
        30,
        tzinfo=UTC,
    )


def test_latest_release_timestamp_rejects_missing_release_anchor() -> None:
    missing = _entry(
        provider="missing-provider",
        model_id="missing-model",
        release_timestamp=None,
    )

    with pytest.raises(ValueError, match="missing-provider:missing-model"):
        latest_release_timestamp((missing,))


def test_earliest_eligible_decision_date_uses_strict_latest_training_cutoff() -> None:
    late_utc_release = _entry(
        release_timestamp="2026-05-14T23:59:59Z",
        provider_training_cutoff="2026-04-01",
    )

    assert earliest_eligible_decision_date((late_utc_release,)) == date(2026, 4, 2)


def test_earliest_eligible_decision_date_requires_exact_known_cutoffs() -> None:
    unknown = _entry(
        provider="unknown-provider",
        model_id="unknown-model",
        provider_training_cutoff_status="unknown",
        provider_training_cutoff=None,
    )

    with pytest.raises(ValueError, match="known date-granular"):
        earliest_eligible_decision_date((unknown,))


def test_official_registry_rejects_mutable_preview_or_latest_aliases() -> None:
    preview = _entry(
        provider="preview-provider",
        model_id="model-preview",
        model_version_or_snapshot="model-preview",
    )
    latest = _entry(
        provider="latest-provider",
        model_id="model-latest",
        model_version_or_snapshot="model-latest",
    )

    with pytest.raises(ValueError, match="preview-provider:model-preview"):
        require_official_registry_entries((preview,))
    with pytest.raises(ValueError, match="latest-provider:model-latest"):
        require_official_registry_entries((latest,))


def test_official_registry_accepts_dated_preview_snapshot() -> None:
    dated_preview = _entry(
        provider="preview-provider",
        model_id="model-preview",
        model_version_or_snapshot="model-preview-2026-05-14",
    )

    assert require_official_registry_entries((dated_preview,)) == (dated_preview,)


def _json_body(request: urllib.request.Request) -> dict[str, Any]:
    data = request.data
    assert isinstance(data, bytes)
    payload: object = json.loads(data.decode("utf-8"))
    assert isinstance(payload, dict)
    return cast(dict[str, Any], payload)


def test_astra_flex_registry_freezes_flex_rates_and_identity() -> None:
    registry = load_model_registry(ASTRA_FLEX_CACHE_REGISTRY)

    assert len(registry.entries) == 1
    entry = registry.entries[0]
    assert entry.registry_key == "openai:gpt-6-astra"
    assert entry.display_name == "GPT-6 Astra Flex"
    assert (entry.input_token_price, entry.output_token_price) == (5.0, 25.0)
    assert entry.cache_read_token_price == 0.5
    assert entry.reasoning_effort is not None
    assert entry.reasoning_effort.value == "high"
    assert entry.long_context_surcharge is not None
    assert entry.long_context_surcharge.threshold_input_tokens == 272000
    assert entry.long_context_surcharge.input_price_multiplier == 2.0
    assert entry.long_context_surcharge.output_price_multiplier == 1.5
    assert "Flex" in entry.pricing_source
    assert "USD 0.50/M cached input" in entry.pricing_source
    assert "2026-09-08" in entry.pricing_source


def test_astra_flex_registry_does_not_rewrite_held_standard_registry() -> None:
    standard = load_model_registry(HELD_REGISTRY).get("openai", "gpt-6-astra")
    flex = load_model_registry(ASTRA_FLEX_REGISTRY).get("openai", "gpt-6-astra")

    assert (standard.input_token_price, standard.output_token_price) == (10.0, 50.0)
    assert (flex.input_token_price, flex.output_token_price) == (5.0, 25.0)
    assert standard.model_id == flex.model_id
    assert standard.model_version_or_snapshot == flex.model_version_or_snapshot


def test_cache_aware_registry_is_a_new_snapshot() -> None:
    original_flex = load_model_registry(ASTRA_FLEX_REGISTRY).entries[0]
    cache_flex = load_model_registry(ASTRA_FLEX_CACHE_REGISTRY).entries[0]
    original_held = load_model_registry(HELD_REGISTRY)
    cache_held = load_model_registry(HELD_CACHE_REGISTRY)

    assert original_flex.cache_read_token_price is None
    assert cache_flex.cache_read_token_price == 0.5
    assert all(entry.cache_read_token_price is None for entry in original_held.entries)
    assert [entry.cache_read_token_price for entry in cache_held.entries[:2]] == [
        0.25,
        1.0,
    ]


def test_astra_flex_live_request_and_managed_estimate_use_flex_rates() -> None:
    entry = load_model_registry(ASTRA_FLEX_REGISTRY).entries[0]

    request = _openai_request(entry, "fixture prompt", "fixture-key", None)
    body = _json_body(request)
    assert body["model"] == "gpt-6-astra"
    assert body["service_tier"] == OPENAI_SERVICE_TIER
    assert body["reasoning"] == {"effort": "high"}

    # The existing managed runtime prices registry usage directly. This catches
    # accidentally passing the held Standard entry into an explicitly Flex run.
    assert (
        managed_execution._managed_estimated_cost(
            entry, response_usages=((1000, 1000),)
        )
        == 0.03
    )


def test_current_sonnet_successor_freezes_provider_limits_and_managed_thinking() -> (
    None
):
    registry = load_model_registry(CURRENT_SONNET_REGISTRY)

    assert len(registry.entries) == 1
    entry = registry.entries[0]
    assert entry.registry_key == "anthropic:claude-sonnet-5"
    assert entry.model_version_or_snapshot == "claude-sonnet-5"
    assert entry.context_limit == 1_000_000
    assert entry.max_output_tokens == 128_000
    assert (entry.input_token_price, entry.output_token_price) == (2.0, 10.0)
    assert entry.reasoning_effort is None
    assert entry.temperature is None
    assert entry.top_p is None
    assert entry.release_timestamp is not None
    assert entry.release_timestamp.date() == date(2026, 6, 30)
    assert require_official_registry_entries(registry.entries) == registry.entries

    settings = managed_execution._anthropic_model_settings(entry)
    assert settings["max_tokens"] == 128_000
    assert settings["anthropic_thinking"] == {"type": "adaptive"}
    assert settings["parallel_tool_calls"] is False


@pytest.mark.parametrize(
    ("model", "checked", "expected_cost"),
    [("argon", "2026-10-15", 0.32), ("neon", "2026-12-16", 0.48)],
)
def test_gemini4_snapshot_preserves_full_document_condition_and_rates(
    model: str, checked: str, expected_cost: float
) -> None:
    from legalforecast.reporting.model_cutoffs import cutoff_eligibility, evidence_for
    from legalforecast.runner.managed_cost import (
        ManagedResponseUsage,
        managed_usage_cost,
    )

    entry = load_model_registry(
        ROOT / f"model_registries/cycle-1-agentic-gemini-4-{model}-high-{checked}.json"
    ).entries[0]
    require_official_registry_entries((entry,))
    managed_execution.require_managed_document_tools(entry)
    assert entry.registry_key == f"google:gemini-4-{model}"
    evidence = evidence_for(entry.model_id)
    assert evidence is not None and evidence.cutoff == "2026-03"
    assert evidence.kind == "knowledge"
    assert (
        cutoff_eligibility(evidence, first_decision=date(2026, 6, 30))[0] == "eligible"
    )
    assert entry.thinking_level is not None and entry.thinking_level.value == "high"
    assert entry.jev_input_mode is None and entry.jev_summaries_sha256 is None
    assert entry.provider_training_cutoff is None
    assert entry.provider_training_cutoff_status is TrainingCutoffStatus.UNKNOWN
    assert entry.context_limit == 1048576 and entry.max_output_tokens == 65536
    # Neither snapshot has the legacy Pro surcharge above 200K input.
    assert managed_usage_cost(
        entry,
        (
            ManagedResponseUsage(
                300000, 10000, cache_read_tokens=200000, cache_write_tokens=None
            ),
        ),
    ) == pytest.approx(expected_cost)

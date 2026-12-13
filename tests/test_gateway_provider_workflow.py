from __future__ import annotations

from pathlib import Path

WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github/workflows/run-benchmark.yaml"
).read_text(encoding="utf-8")


def _job(name: str, next_name: str | None = None) -> str:
    start = WORKFLOW.index(f"  {name}:")
    end = WORKFLOW.index(f"  {next_name}:", start) if next_name else len(WORKFLOW)
    return WORKFLOW[start:end]


def test_gateway_lane_is_partitioned_from_direct_provider_jobs() -> None:
    prepare = _job("prepare-inputs", "run-openai")
    assert (
        "^(openai|anthropic|paperinstruments|gemini|google|vercel_ai_gateway|typesafe):[^:[:space:]]+$"
        in prepare
    )
    job = _job("run-gateway")
    assert (
        "name: Forecast ${{ matrix.provider }} "
        "(${{ matrix.ablation }}, ${{ matrix.cell_id }})" in job
    )
    assert "startsWith(inputs.model_key, 'vercel_ai_gateway:')" in job
    assert "needs.prepare-inputs.outputs.gateway_count != '0'" in job
    assert "fromJSON(needs.prepare-inputs.outputs.gateway_matrix)" in job
    assert "Download outcome-blinded inputs" in job
    assert "Recover saved managed transcript for provider-free replay" in job
    assert "scripts/recover_managed_transcript.py" in job
    assert "Configure rootless Docker for document tools" in job
    assert "Build isolated document tool image" in job
    assert job.index("Recover saved managed transcript") < job.index(
        "Configure rootless Docker"
    )


def test_gateway_credential_is_scoped_to_the_execute_step() -> None:
    job = _job("run-gateway")
    assert job.count("secrets.AI_GATEWAY_API_KEY") == 1
    assert "secrets.OPENAI_API_KEY" not in job
    assert "secrets.ANTHROPIC_API_KEY" not in job
    assert "secrets.GEMINI_API_KEY" not in job
    execute = job[job.index("Execute exact Gateway or TypeSafe Jev forecast cell") :]
    assert (
        "AI_GATEWAY_API_KEY: ${{ matrix.provider == 'vercel_ai_gateway' && "
        "secrets.AI_GATEWAY_API_KEY || '' }}" in execute
    )
    assert "if: ${{ always() }}" in job
    assert "ledger.sqlite3" in job
    assert "receipts" in job
    assert "transcripts" in job


def test_typesafe_route_uses_first_party_credential_and_skips_gateway_credential() -> (
    None
):
    job = _job("run-gateway")
    typesafe_credential = (
        "TYPESAFE_API_KEY: ${{ matrix.provider == 'typesafe' && "
        "secrets.TYPESAFE_API_KEY || '' }}"
    )
    gateway_credential = (
        "AI_GATEWAY_API_KEY: ${{ matrix.provider == 'vercel_ai_gateway' && "
        "secrets.AI_GATEWAY_API_KEY || '' }}"
    )
    assert typesafe_credential in job
    assert gateway_credential in job
    assert "typesafe:jev-1.13.0" in job


def test_jev_checks_three_failure_allowance_without_matrix_fail_fast() -> None:
    gateway = _job("run-gateway", "persist-forecast-results")
    assert "fail-fast: false" in gateway
    guard = gateway[
        gateway.index("- name: Check Jev failed-case allowance") : gateway.index(
            "- name: Execute exact Gateway"
        )
    ]
    assert "matrix.model_key == 'vercel_ai_gateway:typesafe-ai/jev'" in guard
    assert "matrix.model_key == 'typesafe:jev-1.13.0'" in guard
    assert "--paginate --slurp" in guard
    assert "/attempts/${GITHUB_RUN_ATTEMPT}/jobs?per_page=100" in guard
    assert "check-jev-failures.py" in guard
    for name, following in (
        ("run-openai", "run-anthropic"),
        ("run-anthropic", "run-gemini"),
        ("run-gemini", "run-gateway"),
    ):
        job = _job(name, following)
        assert "fail-fast: false" in job
        assert "Check Jev failed-case allowance" not in job


def test_gateway_lane_is_included_in_protected_fan_in() -> None:
    combined = _job("persist-forecast-results")
    assert (
        "needs: [prepare-inputs, run-openai, run-anthropic, run-gemini, run-gateway]"
        in combined
    )
    assert (
        "if: ${{ always() && inputs.execution_mode == 'native' && "
        "needs.prepare-inputs.result == 'success' }}"
    ) in combined


def test_paperinstruments_reuses_native_anthropic_lane_with_scoped_credential() -> None:
    job = _job("run-anthropic", "run-gemini")
    assert "inputs.execution_mode == 'native'" in job
    assert "startsWith(inputs.model_key, 'paperinstruments:')" in job
    assert "fromJSON(needs.prepare-inputs.outputs.anthropic_matrix)" in job
    assert (
        "ANTHROPIC_API_KEY: ${{ matrix.provider == 'anthropic' && "
        "secrets.ANTHROPIC_API_KEY || '' }}" in job
    )
    assert (
        "PAPERINSTRUMENTS_API_KEY: ${{ matrix.provider == 'paperinstruments' && "
        "secrets.PAPERINSTRUMENTS_API_KEY || '' }}" in job
    )
    assert WORKFLOW.count("secrets.PAPERINSTRUMENTS_API_KEY") == 1
    assert '--model-key "${MODEL_KEY}"' in job


def test_paperinstruments_matrix_routing_preserves_provider_identity() -> None:
    import ast
    import textwrap

    assignment = next(
        line for line in WORKFLOW.splitlines() if "matrix_provider =" in line
    )
    code = compile(ast.parse(textwrap.dedent(assignment)), "workflow-matrix", "exec")
    for provider, expected in (
        ("paperinstruments", "anthropic"),
        ("anthropic", "anthropic"),
        ("openai", "openai"),
        ("gemini", "gemini"),
        ("vercel_ai_gateway", "gateway"),
        ("typesafe", "gateway"),
    ):
        scope: dict[str, object] = {"provider": provider}
        exec(code, scope)
        assert scope["matrix_provider"] == expected
        assert scope["provider"] == provider

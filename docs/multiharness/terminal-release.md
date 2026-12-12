# Claude Code terminal release run

`legalforecast multiharness release-run` evaluates one outcome-blinded forecast release with the real headless Claude Code CLI. It gives Claude Code a read-only prompt and the permitted case documents, collects one forecast envelope per case, and scores every selected prediction unit. The result directory contains `scores.json`, per-case run records, container packages, and private transcripts. Failed or invalid attempts stay in the denominator under the stated failure policy; the report includes both micro-Brier and equal-case Brier.

The public command uses a provider-free fixture endpoint. Build the pinned CLI image from the repository root, then use its image ID with an issued synthetic release and an Anthropic-compatible local fixture:

```bash
docker build --pull=false -f infra/claude-code-runtime/Containerfile -t lfb-claude-code:local .
docker image inspect --format '{{.Id}}' lfb-claude-code:local
uv run legalforecast release issue-synthetic --output-dir run-inputs
docker network create lfb-local-fixture
docker run -d --name lfb-local-fixture-server --network lfb-local-fixture \
  --network-alias fixture-upstream --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --mount "type=bind,src=$PWD/tests/fixtures/claude_code/release_fixture_server.py,dst=/opt/fixture.py,readonly" \
  --entrypoint /usr/bin/python3 lfb-claude-code:local /opt/fixture.py
uv run legalforecast multiharness release-run \
  --forecast-release run-inputs/forecast-release.json \
  --labels-release run-inputs/labels-release.json \
  --artifact-root run-inputs \
  --output-dir run-results \
  --model-key anthropic:claude-opus-5-5 \
  --image sha256:REPLACE_WITH_BUILT_IMAGE_ID \
  --fixture-base-url http://fixture-upstream:8081/v1 \
  --fixture-egress-network lfb-local-fixture
```

The fixture server runs under the `fixture-upstream` alias. After inspecting the result, remove the fixture container and network with `docker rm -f lfb-local-fixture-server` and `docker network rm lfb-local-fixture`. The outer container runner places the harness and model gateway on a per-run internal network. Only the fixed CONNECT relay joins the fixture network; the harness has no direct external route. The gateway rejects provider-side web and remote tools, while the image's managed Claude policy disables `WebSearch`, `WebFetch`, and MCP tools even if the agent invokes the vendor binary directly. Local Bash tools remain available for case work.

For a split execution and scoring handoff, use `release-execute` with the same execution arguments above but omit `--labels-release`. It writes a portable, outcome-blinded run directory without reading labels. Move that directory to the scoring host, then run:

```bash
uv run legalforecast multiharness release-score \
  --run-dir run-results \
  --forecast-release run-inputs/forecast-release.json \
  --labels-release run-inputs/labels-release.json \
  --artifact-root run-inputs
```

For a one-case smoke, add `--case-id CASE_ID` to `release-run` or `release-execute`. The ID must exist in the unchanged forecast release; unknown IDs and cases with no scoreable units fail before an adapter is built. The selected case retains every prediction unit, and the saved selection is marked scoped. Scoring reports the selected unit denominator alongside the release case and scoreable-unit counts and `full_release_selected`; completing the smoke does not establish full-release coverage. Omitting `--case-id` preserves full-release execution.

The score command reads and validates the saved run package and writes `run-results/scores.json`; it does not launch Claude Code or contact a model provider. Keep the labels release outside the forecast worker and its container mounts. A failed forecast row remains in the scored unit denominator, while an incomplete package cannot claim a complete headline result.

Execution verifies that the complete authenticated record was staged unchanged, that a successful Bash call read the solver prompt, and that the native CLI returned a complete valid forecast within the existing network and web-tool boundary. The agent chooses which staged documents to read; observed document reads are diagnostics rather than a requirement to consume every available file. A missing prompt read or boundary observation is reported as an acceptance refusal rather than inferred from the process exit code alone. Cache creation and cache reads count toward total gateway input usage as well as paid settlement.

The repository's opt-in rootless smoke runs the complete scored path against a local fixture without a provider key:

```bash
LFB_TERMINAL_RELEASE_E2E_IMAGE=sha256:REPLACE_WITH_BUILT_IMAGE_ID \
  uv run pytest -q tests/test_terminal_release_container_e2e.py
```

These fixture results demonstrate execution and scoring behavior. They are not model forecasts or benchmark results. Paid runs require the protected workflow's credential and spend authority and remain subject to the existing spending and publication boundaries.

The protected `run-benchmark.yaml` workflow accepts `execution_mode: claude-code-terminal`. Set the optional `terminal_case_id` input for the same one-case smoke; native mode rejects that input. Selection does not create a new spending authority or increase the locked run ceiling. Its terminal job reuses the locked outcome-blinded inputs, builds digest-pinned CLI and gateway images, and writes an `official-terminal-forecast-results-<run-id>-attempt-<attempt>` artifact. That artifact contains the scoreless run package and the exact blinded inputs. The terminal job has no labels and does not publish scores. It uses the existing run ceiling and protected provider authority; a local fixture run does not authorize a paid dispatch.

For Claude 4.6 and later, the protected Anthropic gateway reserves enough for [US-only inference](https://platform.claude.com/docs/en/manage-claude/data-residency) because a workspace can select it by default. It applies the 10% premium to input, output, cache reads and cache writes when the response reports `us`. A `global` response uses the registry rates. Missing or unrecognized routing on those models leaves the charge unresolved. Earlier models have no routing premium and can omit the field or report [`not_available`](https://platform.claude.com/docs/en/manage-claude/usage-cost-api). This affects new gateway requests and leaves existing results and budget ceilings unchanged.

For [streaming Anthropic responses](https://platform.claude.com/docs/en/build-with-claude/streaming), the opening event can contain an early output count. The protected gateway waits for cumulative output usage in `message_delta` and a final `message_stop`. A stream that ends early or reports an error leaves the charge unresolved and the reservation in place, even if the HTTP transfer succeeded.

After that workflow attempt completes, `score-terminal-release.yaml` can score its exact artifact ID in the protected fan-in environment. The dispatch supplies the source run ID and attempt, artifact ID, locked manifest, forecast and artifact locations, labels location, and model key. The score workflow compares the package's preserved blinded inputs with the locked inputs, reads labels only inside fan-in, and uploads a score artifact. It can retain partial failure scores, but an incomplete run cannot report a complete benchmark result. This path does not publish a benchmark release; publication remains a separate decision and workflow.

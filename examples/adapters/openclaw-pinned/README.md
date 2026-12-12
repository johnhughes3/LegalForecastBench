# Pinned OpenClaw community bridge

This source-checkout adapter runs a LegalForecastBench forecast through OpenClaw. OpenClaw manages the agent session. The original host and protected API routes use `agent exec`. The contributor subscription route uses OpenClaw’s embedded agent with Claude Code as its CLI backend. All three routes expose `lfb_read_task` for acknowledged prompt pages. Both forecast-release routes also expose `lfb_read_release_document` for the catalog and document pages. Use `legalforecast_mtd` and `lfb_brier` for forecasting and scoring.

The runtime is pinned to [OpenClaw v2026.12.8](https://github.com/openclaw/openclaw/releases/tag/v2026.12.8), commit `d62c5728597f6dd708ac856b25befb3f62b1fca1`. Its separate pnpm lockfile pins the distribution and dependency graph. Before each run, the adapter checks the installed package version and distribution build revision and refuses a mismatch or missing installation. These checks identify an installed distribution; they do not attest a hostile machine.

## Install and check

Use Node 24.16 or later in the 24 series (the image uses 24.24.0), or Node 26.1+, with pnpm 12.11.2. OpenClaw needs at least 512 MiB free in the temporary directory when it loads the plugin. The protected container gives `/tmp` 640 MiB under the existing 4 GiB memory limit.

From the repository root, install the runtime and run the checks below.

```sh
pnpm --dir examples/adapters/openclaw-pinned install --frozen-lockfile
uv run python -m legalforecast.multiharness.openclaw_cli --help
uv run pytest tests/test_multiharness_openclaw*.py -q
LEGALFORECAST_OPENCLAW_E2E=1 uv run pytest tests/test_multiharness_openclaw*.py -q
```

Leave OpenClaw’s agent skills unapproved if pnpm prompts. Forecasts use the repository’s release plugin. This installation omits OpenClaw’s private npm installer and its bundled archive dependencies. Use a separate installation for other plugins or self-updates.

OpenClaw bundles browser tools with their own dependency copies outside the pnpm lockfile. The protected image omits Playwright Core and Chrome DevTools MCP. Both remain in a local host installation. None of the forecast routes enables browser tools.

The isolated pnpm package disables dependency lifecycle scripts. OpenClaw's launcher completes its own deferred distribution lifecycle on first invocation. The container build performs that step without networking and copies Node and the installed runtime into a separate image without the package managers. Installation does not register interactive logins or modify an existing OpenClaw profile. Runtime tests are opt-in because installing OpenClaw is a substantial optional dependency.

The ordinary `run` phase is a credential-free conformance fixture. It accepts only the conformance task marker and reports `offline_protocol_fixture: true` and zero provider requests. The historical `../openclaw/adapter-manifest.json` remains explicitly a fixture; use this directory's manifest for the pinned bridge.

## One forecast case with a Claude subscription

This route uses the pinned OpenClaw package above and a local Linux Claude Code executable. Put the standalone `claude` version `2.1.322 (Claude Code)` with SHA-256 `bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478` on `PATH`. The adapter checks the executable and requires a dedicated Claude subscription login. Check [plan coverage](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan), available quota and access to Opus 5.5 before running. Disable extra usage if the case must stay within included usage. The CLI status check cannot establish remaining quota or prevent overages on an account that allows them.

Use a fresh private login directory outside the checkout. Sign in with the subscription in the native CLI. Keep this directory separate from any evaluator login. Do not copy an existing Claude profile into it.

```bash
role=/path/to/new-private-solver-role
mkdir -m 700 "$role" && CLAUDE_CONFIG_DIR="$role" claude auth login
```

Build the task worker with a rootless container engine. Use a new run directory and one case ID from the blinded release. The solver receives the task through the two read tools. Supply the matching labels only to the separate scorer.

```bash
docker build --pull=false -f infra/task-worker-runtime/Containerfile -t lfb-task-worker:release .
image=$(docker image inspect lfb-task-worker:release --format '{{.Id}}')
uv run --locked legalforecast multiharness release-execute \
  --forecast-release /path/to/forecast-release.json \
  --artifact-root /path/to/release-artifacts \
  --output-dir /path/to/new-openclaw-run \
  --run-id openclaw-subscription-one-case \
  --image "sha256:${image#sha256:}" \
  --harness openclaw \
  --auth-profile contributor-subscription \
  --claude-config-dir "$role" \
  --model-key anthropic:claude-opus-5-5 \
  --case-id CASE_ID
uv run --locked legalforecast multiharness release-score \
  --run-dir /path/to/new-openclaw-run \
  --forecast-release /path/to/forecast-release.json \
  --labels-release /path/to/labels-release.json \
  --artifact-root /path/to/release-artifacts
```

OpenClaw and Claude Code run on the host. The task worker runs in a separate container without the login. OpenClaw starts with fresh state, no bundled skills and only the release plugin. The plugin pins high effort and exposes the two read tools through OpenClaw’s MCP server. Claude Code runs the agent loop with the OpenClaw system prompt appended. Report this combination separately from the paid OpenClaw runtime. The plugin disables Claude’s native tools, Git context, hooks, ordinary settings sources and session persistence. The pinned CLI’s safe mode would also suppress the required MCP tools. The subscription route accepts no API credentials, paid options, custom endpoint or fallback model. An unread prompt page, missing catalog or incomplete document stops the forecast. The default timeout is 900 seconds.

Check the completed and failed unit counts in `scores.json` before reporting a result. A score file can include failed units. The request count of one means a managed CLI invocation. The number of provider calls and the served model are unknown. OpenClaw can omit zero-valued usage fields. The adapter leaves missing counts unknown and adds both cache categories to uncached input only when all three are available. Subscription cost stays `null` with `cost_basis=subscription_unallocable`. Keep the run directory private. Share only reviewed public results.

The optional test `tests/test_openclaw_subscription_e2e.py` requires Git, the pinned package and the CLI in a container with only loopback networking and `LFB_OPENCLAW_CLAUDE_E2E=1`. It uses a synthetic grant and a local Messages fixture. It checks the CLI flags, the two tools on the wire, prompt acknowledgment and document delivery. It also checks that messages omit repository history, untracked names, the run directory name, the checkout path and unrelated skills. It cannot verify account access or a live forecast.

## Contained forecast-release execution

The paid forecast-release route is `legalforecast multiharness release-execute --harness openclaw`. It uses the same outcome-blinded `forecast-release.v1` inputs and separate `release-score` evaluator as the existing terminal route. `ReleaseLfbTaskLoader` produces the authenticated solver-input tree, and `SolverInputStore.materialize` is the producer consumed by the adapter; the supported entrypoint does not accept an independently issued prompt-only tree. It does not use LAB, Tier-0, or OpenRouter. The protected `run-benchmark.yaml` workflow selects it with `execution_mode=openclaw`; `terminal_case_id` limits a smoke to one exact case. This is source capability, not authorization to dispatch a paid run.

The route requires digest-pinned OpenClaw and gateway images, `published-api-key` authentication, an exact frozen Anthropic registry entry with explicit high reasoning (currently `anthropic:claude-opus-5-5`), and a descriptor issued with `python -m legalforecast.multiharness.paid_gateway_descriptor --harness openclaw`. The descriptor binds the pinned runtime identity, forecast release, registry/model, and approved ceiling into the existing spend-authority identity. `--max-budget-usd` must equal that ceiling; it is not an OpenClaw dollar flag. The existing gateway reserves a worst-case request charge before forwarding, settles complete provider usage, and retains ambiguous charges. Its 64-request per-case ceiling is an additional request bound, not spending authorization.

OpenClaw runs in the canonical rootless container envelope: read-only runtime and staged inputs, dropped capabilities, no-new-privileges, and an internal-only network. It calls its supported native Anthropic Messages endpoint on the host-owned gateway using a synthetic per-run capability. Only the gateway receives the real provider key and protected spend-authority credentials. The gateway's fixed Anthropic upstream goes through the existing allowlisted relay. The worker cannot select a different endpoint, provider grant, model, task release, runtime, or arbitrary command. OpenClaw still owns every model/tool turn. The protected worker exposes `lfb_read_task` and `lfb_read_release_document`; the latter can request only catalogued `documents/**` paths and bounded offsets, while `lfb_read_task` uses the acknowledged prompt paging contract described below.

Build and exercise provider-free containment locally:

```sh
docker build --pull=false -f infra/openclaw-runtime/Containerfile -t lfb-openclaw:issue46-gateway .
LFB_OPENCLAW_CONTAINER_E2E=1 uv run pytest tests/test_multiharness_openclaw_container.py -q
```

The image completes the pinned distribution's deferred lifecycle at build time with networking disabled, before switching to the read-only runtime. The opt-in container test uses a local provider double and sentinel credentials. It is not an authorized paid smoke or live DynamoDB evidence. A real contributor run still needs independently reviewed source, approved bounded provider access, protected authority/evaluator provisioning, settlement evidence, and separate scoring; issue #46 stays open until that run is established.

## Legacy command-adapter tool route

Use this `adapter-manifest.json` through the existing [command adapter and live tool runner](../../../docs/multiharness/adapter-spec.md). Select `run-with-tools`, an `openai:<model>` model key, and a sandbox policy with exactly `OPENAI_API_KEY` in `allowed_provider_env_vars` and `provider_egress_host_only` networking. The caller supplies the normal locked task, nonempty unique `required_unit_ids`, staged `prompt.txt`, and the digest-pinned host tool image. The tool container retains the runner's existing network, filesystem, and credential isolation. Invoke live tool execution through the host runner, not by feeding arbitrary stdin to the adapter CLI.

Each run uses fresh private OpenClaw home, state, config, and working directories. It pins the built-in `openclaw` runtime, disables configured model fallbacks and Code Mode, loads only the provider and this adapter's tool plugin, and removes the minimal profile's session and gateway tools. Native shell, filesystem, browser, network, and messaging tools are unavailable. The provider key stays in the host runtime; the protected document tool can request only catalogued release paths and bounded offsets, never arbitrary files or commands. The host reads `prompt.txt` once with the production worker's `read` operation, then serves ASCII-escaped pages below pinned OpenClaw's per-tool result cap. The protected document tool reuses the release worker's catalog, UTF-8/PDF extraction, and safe-path checks; document bytes stay on the private tool channel. Each prompt next-page request must echo the preceding page's trailing receipt, including a final acknowledgement before forecasting can succeed; document pages use their bounded offsets and mark completion only on a whole page. Worker read limits still apply; oversized inputs fail rather than being silently shortened. Ambient credentials, endpoint overrides, proxies, and `NODE_OPTIONS` are excluded by the shared host environment builder. No persistent gateway runs.

The adapter rejects failed or timed-out turns, served-model drift, missing, repeated, skipped, or unacknowledged prompt pages, and invalid/defaulted predictions. Canonical result metadata records runtime, commit, model, authentication category, tool policy, and completed prompt delivery. Forecast text and runtime stdout/stderr remain private under `private-logs`; temporary config and session state are removed when execution exits. Do not publish those private logs or an OpenClaw state directory.

The outer command adapter owns process containment and timeout cleanup. OpenClaw receives a bounded native timeout as well. This original OpenAI host route is not admitted for paid forecast-release execution: it lacks the protected gateway's spend accounting. Use the contained route above for that source capability. Neither route establishes live provider availability, benchmark quality, or full issue #46 completion by itself.

## What the tests prove

Default tests cover public adapter conformance, result normalization, mismatched version/commit rejection, and the actual Node plugin exchanging prompt pages and authenticated document pages with the Python host bridge and production worker executor, including traversal and symlink rejection. Opt-in installed-runtime tests run the real upstream loop against local OpenAI and Anthropic provider doubles and verify complete delivery of a 90KB prompt plus a release document. The separate container test exercises the real image, gateway and relay, denies a direct external socket and staged-input writes, and confirms no provider credential in the worker. Descriptor/refusal tests and real SQLite reservation/settlement tests establish component behavior; SQLite is not substituted for the protected DynamoDB transport-marker contract. No fixture test establishes live provider availability, protected DynamoDB readiness, forecast quality, or the contributor-funded smoke required by issue #46.

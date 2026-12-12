# Hermes Agent community bridge

The community bridge uses Hermes' managed Python library, `AIAgent.run_conversation`, with the upstream tool registry. It pins release `v2026.9.24`, commit `f97608f178d1ffeca59860195ab7da295f7c8e5f`, package version `0.21.5`, and Python 3.13.15. The older API-key and OpenRouter community route is not supported.

Install Hermes separately because its supported Python range excludes the benchmark's Python 3.14:

```bash
git clone --branch v2026.9.24 https://github.com/NousResearch/hermes-agent.git hermes-agent
uv sync --project hermes-agent --frozen --no-dev --python 3.13
```

The checkout must be clean, must have the exact tag and commit, must contain no `.env` or untracked credentials, and its locked environment must report Hermes `0.21.5`. The benchmark validates these conditions before launching the child runtime.

Hermes community access is subscription-native only. An operator provisions a dedicated owner-private role root with the pinned Hermes native login command, `hermes auth add openai-codex`; the benchmark never runs that login flow. The role root contains only `auth.json` and, optionally, an empty `profiles/` directory. `auth.json` must contain exactly one `openai-codex` provider in ChatGPT OAuth mode with one native access/refresh token pair. Do not put API keys, `base_url` values, credential-pool rows, extra providers, extra accounts, or durable profiles in this role root. ChatGPT-plan eligibility and quota semantics remain provider-account facts, not benchmark claims.

The worker receives the role-root path, not credential values. For every attempt it creates a fresh owner-private child under `profiles/`, sets `HERMES_HOME` to that child, writes a profile with memory, plugins, MCP, and tool search disabled, and removes the child after the process exits. The child gets no provider environment variables, no `CODEX_HOME`, and no fallback model. The native Hermes resolver therefore reads only the explicitly admitted role-root grant; missing, ambiguous, pooled, or unsupported auth fails closed.

The supported operator path is one explicit case from an issued outcome-blinded forecast release. Use the existing release workflow and host-owned `live_tools` channel:

```bash
uv run legalforecast multiharness release-execute \
  --forecast-release /path/to/forecast-release.json \
  --artifact-root /path/to/release-artifacts \
  --output-dir /path/to/new-hermes-run \
  --model-key openai-codex:gpt-5.6-sol \
  --image sha256:PINNED_TOOL_IMAGE_DIGEST \
  --harness hermes-agent \
  --auth-profile contributor-subscription \
  --hermes-checkout /path/to/hermes-agent \
  --hermes-config-dir /path/to/hermes-role \
  --case-id CASE_ID
uv run legalforecast multiharness release-score \
  --run-dir /path/to/new-hermes-run \
  --forecast-release /path/to/forecast-release.json \
  --labels-release /path/to/labels-release.json \
  --artifact-root /path/to/release-artifacts
```

The contributor path rejects omitted or multiple-case scope, paid budgets and descriptors, fixture endpoints, gateway URLs, provider environment grants, unsupported model providers, and the protected gateway image. It uses the same release execution, host tool protocol, scoreless package, resume records, and later `release-score` boundary as the other terminal routes. The model's requested identity and Hermes' served model are recorded separately; Hermes usage counters are retained when exposed, and per-call cost is `null` with `cost_basis=subscription_unallocable` and `cost_unknown_reason=flat_subscription_has_no_per_call_allocation`.

Hermes owns the conversation loop. The only exposed tools are `read_canonical_task` and `read_release_document`, both dispatched through the existing host channel. The host authenticates release paths and returns bounded pages; the agent cannot read the role root or obtain credentials through tools. Forecast output must pass the normal strict parser, and incomplete, ambiguous, malformed, failed, or mismatched responses are rejected.

The pinned native transport contract is explicit: the runtime passes `provider="openai-codex"`, no API key, no base URL, and `fallback_model=None`; Hermes resolves `api_mode=codex_responses` from its own OAuth state. The profile sets `tools.tool_search.enabled: off` so Hermes cannot add tool-search or bridge tools to the exact allowlist. These details are version-bound to the pin above and must be re-probed before changing the pin.

Credential-free local verification does not establish provider access. The focused tests validate admission, profile cleanup, host-tool framing, output provenance, and the pinned source's real `AIAgent` constructor and conversation loop with a synthetic OAuth token and a local streaming transport stub. The optional probe is:

```bash
LEGALFORECAST_HERMES_CHECKOUT=/path/to/hermes-agent uv run pytest tests/test_multiharness_hermes_agent.py -q
```

That probe blocks HTTP and never contacts ChatGPT. A real contributor smoke requires the operator's own native login and account entitlement; it is intentionally outside automated tests and this implementation task.

Upstream contracts: [Python library architecture](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/developer-guide/architecture.md), [provider login](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/integrations/providers.md#L93-L96), and [tool-search controls](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/user-guide/features/tool-search.md).

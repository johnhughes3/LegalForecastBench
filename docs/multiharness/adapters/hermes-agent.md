# Hermes Agent community bridge

The community bridge uses Hermes' managed Python library, `AIAgent.run_conversation`, with the upstream tool registry. It pins release `v2026.9.24`, commit `f97608f178d1ffeca59860195ab7da295f7c8e5f`, package version `0.21.5`, and Python 3.13.15. The older API-key and OpenRouter community route is not supported.

Install Hermes in its own environment with the exact interpreter used by the bridge.

```bash
git clone --branch v2026.9.24 https://github.com/NousResearch/hermes-agent.git hermes-agent
uv sync --project hermes-agent --frozen --no-dev --python 3.13.15
```

The checkout must be clean, must have the exact tag and commit, must contain no `.env` or untracked credentials, and its locked environment must report Hermes `0.21.5`. The adapter checks the checkout and interpreter before launch. The child checks its installed package version before using the grant.

Use a dedicated ChatGPT subscription account and a new private role directory. The [pinned CLI](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/hermes_cli/auth_commands.py#L447-L464) warns that a second login to the same account can invalidate an older grant. Do not copy another program’s credentials. The account owner completes the device flow and checks entitlement and available quota.

```bash
(
    umask 077
    role=/path/to/new-hermes-role
    mkdir -m 700 "$role" || exit 1
    clean_home=$(mktemp -d) || exit 1
    env -i PATH="$PATH" HOME="$clean_home" HERMES_HOME="$role" \
      HERMES_SAFE_MODE=1 HERMES_GUEST_ONBOARDING=0 HERMES_IGNORE_RULES=1 \
      hermes-agent/.venv/bin/hermes auth add openai-codex
)
```

The pinned CLI creates an `auth.json` store, a lock file and some local bookkeeping. It saves exactly one `manual:device_code` OAuth entry in `credential_pool.openai-codex` with the standard ChatGPT Codex endpoint. Leave this store in its native format. The bridge rejects extra grants, other endpoints, API credentials, additional providers and existing child profiles.

Every attempt uses a new private directory under `profiles/` with memory, plugins, MCP and tool search disabled. The runtime can refresh the admitted grant in the role root. A normal exit removes the temporary profile. If an interrupted run leaves a profile behind, check for a running process and preserve any needed private evidence before removing that profile. The adapter never logs in or copies the grant into the child profile. The task container receives neither credentials nor access to the role directory.

Use `release-execute` with one explicit case and the local digest of the task worker image. Run `release-score` separately with the matching labels, after execution ends. Use a new run ID and output directory for each attempt.

```bash
uv run legalforecast multiharness release-execute \
  --forecast-release /path/to/forecast-release.json \
  --artifact-root /path/to/release-artifacts \
  --output-dir /path/to/new-hermes-run \
  --run-id hermes-subscription-one-case \
  --model-key openai-codex:gpt-5.6-sol \
  --image sha256:PINNED_TOOL_IMAGE_DIGEST \
  --harness hermes-agent \
  --auth-profile contributor-subscription \
  --hermes-checkout /path/to/hermes-agent \
  --hermes-config-dir /path/to/new-hermes-role \
  --case-id CASE_ID
uv run legalforecast multiharness release-score \
  --run-dir /path/to/new-hermes-run \
  --forecast-release /path/to/forecast-release.json \
  --labels-release /path/to/labels-release.json \
  --artifact-root /path/to/release-artifacts
```

The contributor route rejects paid budgets, fixture routing, protected gateway options and provider environment grants. The saved request omits local checkout and login paths. Keep the entire run directory private because it includes raw task and model text. Publish only reviewed public outputs.

The adapter requests high reasoning and checks that Hermes selects `openai-codex`, the native `codex_responses` transport, the expected endpoint and an empty fallback chain. The native route normally leaves the served model unknown. This version of Hermes reads only LiteLLM headers for the served identity. It ignores the response body’s model field and the OpenAI model header. The managed library and its SDK can retry a request within the same subscription, including after empty replies and transport failures. The managed agent can request only `read_canonical_task` and `read_release_document` over the host channel. A release forecast requires the complete prompt, catalog and every document through its last page. The agent reads one chunk per turn. The default 900-second timeout leaves ten seconds for child cleanup and five more for Hermes to finish before the child limit. The upstream library can ask the model to wrap up early. An incomplete read still fails.

Input totals include the reported cache reads and writes. Compare `requests_with_usage` with `request_count` in the scoring record (`provider_request_count` in the adapter evidence). The first counts observed increases in the cumulative token total between managed turns, a lower bound on responses with token data. The second counts completed calls as observed by Hermes and can miss transport retries. A shortfall means the totals may be partial. If Hermes reports no usage, token counts in the scoring record remain unknown. A flat subscription provides no per-call charge. The cost stays `null` with `cost_basis=subscription_unallocable` and `cost_unknown_reason=flat_subscription_has_no_per_call_allocation`.

To check the pinned CLI and managed agent offline, run the following from the benchmark checkout.

```bash
LEGALFORECAST_HERMES_CHECKOUT=/path/to/hermes-agent uv run --locked pytest tests/test_hermes_runtime.py -q
```

The test substitutes a device grant, a token refresh and streaming responses. It checks the on-disk grant after rotation, two fresh profiles, the reasoning setting on actual SDK requests, both tools and rejection of batched reads. Network access is blocked during the test. This verifies the bridge’s interaction with the pinned package. A live session is needed to establish account eligibility. Even a live session may leave the served model unknown.

See the pinned upstream documentation for [Python library architecture](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/developer-guide/architecture.md), [provider login](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/integrations/providers.md#L93-L96), and [tool-search controls](https://github.com/NousResearch/hermes-agent/blob/f97608f178d1ffeca59860195ab7da295f7c8e5f/website/docs/user-guide/features/tool-search.md).

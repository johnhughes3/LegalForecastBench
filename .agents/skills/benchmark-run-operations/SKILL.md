---
name: benchmark-run-operations
description: "Operate an already-approved native or terminal benchmark run: follow a dispatched run through protected recovery and scoring (run complete), hand off an exact recovery dispatch (run resume --execute), run and expand single-case native or Claude Code terminal smokes, recover a smoke with a case selector, and use the Ultramarine provider route. Use when dispatching, watching, resuming, or smoke-testing a benchmark workflow run."
---

# Benchmark run operations

The spend rule and the resume summary live in [AGENTS.md](../../AGENTS.md) under Working Priorities and Resuming benchmark runs. Nothing here authorizes paid execution or changes an approved ceiling.

## Before advancing main

A protected run may request approval for its next worker long after the first worker started. Check for active runs at the current main commit before merging. If one is running, coordinate with the operator so it can finish at that revision. A run already stalled at an older commit needs recovery with its saved receipts.

```bash
head_sha=$(gh api repos/johnhughes3/LegalForecastBench/commits/main --jq .sha)
for state in waiting in_progress queued; do
  gh api --paginate "repos/johnhughes3/LegalForecastBench/actions/runs?head_sha=$head_sha&status=$state&per_page=100" --jq '.workflow_runs[] | select(.event != "pull_request") | [.id, .name, .status] | @tsv'
done
```

## Private benchmark transfers

Run from a main-reachable revision that includes the private uploader and both private selector scripts. Keep case IDs and unit lists out of matrix fields, job titles and step environments. GitHub retains workflow dispatch inputs, so treat a case selector as visible to GitHub and never use a secret there. An initial fan-in environment job verifies the public recipient against its KMS-wrapped private key before the benchmark begins. It needs approval even for a one-cell run. Inputs are decrypted before the provider call. The uploader uses the public key to encrypt locally even when AWS credentials expire. Result assembly uses the protected preparation environment after the paid cells, so leave time for a further approval. Preserve GitHub source run, digest and archive pointer checks, since anyone with the public key can encrypt for the run. All official case inputs, per-cell state, terminal packages, summary caches and restored checkpoints travel as one encrypted file per artifact. Never upload a run directory directly, even on failure. Keep provider stdout and stderr off the Actions console. A failed key or staging step must stop that upload.

The public recovery receipts contain run IDs, budget totals and approval status. After a budget transfer they also include the frozen run identity digest and the matching numeric transfer and owner references so completion can verify the amended cap. Detailed operations, free-form notes and failure reasons stay in the separate encrypted recovery records.

For a new harness, use the same composite uploader and open inputs with the transfer module before provider execution. Run the private artifact, workflow and recovery projection tests. GitHub keeps artifact names and sizes, run identifiers, and a bounded local planning summary of native results. Local planning uses the summary without AWS. For a scoped run the projection records only that a case was selected. Protected recovery restores that selection from the original inputs and checks any explicit case ID against the release before granting a retry. Protected recovery opens the original data and checks receipts and ledgers again. If the summary is unavailable, use the protected read-only recovery dispatch in the artifact archive skill. Historical plaintext ZIPs remain readable in protected workflows.

Failed or cancelled summary and terminal commands retain separate encrypted CLI diagnostics when the runner can still finish cleanup. For Jev, either outcome can show a single outstanding first attempt after checkpointing. A forced runner shutdown may leave no new checkpoint. A reserved attempt needs the interrupted-run procedure and terminal source proof. An ambiguous attempt needs the ambiguous-retry procedure. Neither notice authorizes another paid call. Choose a scoring revision that supports private transfers to open encrypted terminal results.

## Native run completion

Use `uv run legalforecast run complete --github-run RUN_ID --cycle-id CYCLE --labels-release-uri s3://BUCKET/LOCKED_LABELS --output-dir NEW_DIRECTORY` to follow an already-dispatched native forecast workflow without external summary inputs through protected recovery and scoring. This includes an already-frozen full-text one-shot condition; the command preserves its exact model registry and condition and never selects or changes the harness. Add `--publish` to request the existing protected report publisher. Default recovery bound is one dispatch; `--max-recoveries 0` disables it, and `--max-parallel 8` selects recovery concurrency without increasing the original spend cap. The output directory must not exist and its parent must exist.

GitHub's native watcher refreshes once a minute to limit shared API usage and keeps protected device admission visible; the command never approves stages. It refreshes broker access and resumes watching the same run after token expiry, stopping after three immediate watcher failures or a denied read. Only exact returned dispatch IDs and the source/attempt-bound protected child artifact are followed. An unresolved handoff, unsafe or uncertain protected budget, changed model/corpus/budget identity, exhausted recovery bound, or three consecutive recoveries without census progress stops with structured status, without guessing or redispatching. Labels are passed only to protected scoring. A `scored` result and downloaded score/report artifacts do not integrate the website or paper; perform those steps separately.

## Exact recovery dispatch handoff

For archived or withdrawn checkpoints use protected recovery. The child reads the encrypted execution result from the same recovery run. An unrelated update to main can leave the parent’s pinned revision in place as long as its checkpoint reader and restore script match the child workflow revision. It verifies the archive name, ordered source attempts and frozen benchmark identity, then checks every completed cell ID against the receipts restored from the archive and surviving GitHub artifacts. Preparation stops before scheduling if the result is unavailable, a completion is missing, or a response marked for replay has neither a transcript nor a validated completion. A terminal response that still needs worker validation travels with the encrypted child inputs. A manual dispatch with only `resume_sources` can see only the remaining GitHub artifacts.

`uv run legalforecast run resume --github-run RUN_ID --ref main --max-parallel 8 --execute` reports the dispatched protected recovery workflow in its JSON `dispatch` field. When the brokered CLI supplies a same-repository workflow URL, retain its `run_id` and `run_url` for monitoring. `dispatched_unresolved` still means dispatch succeeded: do not repeat it or select the newest workflow run to guess its identity. Protected recovery saves its subsequent benchmark child handoff in `recovery-child-dispatch-RUN_ID-ATTEMPT`, including the original source run and recovery attempt. This artifact records the exact CLI handoff for completion tooling; it does not approve a protected stage or prove the benchmark finished.

## Transfer unused budget during recovery

Only after the owner approves moving a specific amount from a completed benchmark to an unfinished one, dispatch `gh workflow run recover-benchmark.yaml --ref main -f source_run_id=UNFINISHED_ID -f source_run_attempt=ATTEMPT -f ref=main -f max_parallel=2 -f transfer_from_run_id=COMPLETED_ID -f transfer_microusd=AMOUNT -f execute=true`. Amounts are positive millionths of a US dollar. Both runs must use the same locked release and account. Use `execute=false` for a read-only projection. Leave both transfer inputs empty for ordinary recovery.

The protected workflow checks the completed run and requires enough unused capacity with no outstanding reservations or ambiguous attempts. It updates both limits in one transaction, retaining the original identities, costs and holds. Check the protected result and exact child handoff. If the transfer committed but recovery stopped, omit both transfer inputs on the next recovery because the journals already reflect the new limits. Follow the exact child with `run complete`. Later recoveries read the transferred cap from the protected journal and check its original run identity, transfer amount and owner reference. Use `--max-recoveries 0` to stop before any further recovery.

## Native release smoke

The protected `run-benchmark.yaml` also accepts `execution_mode=native` with `terminal_case_id=CASE_ID` for a single-case smoke. It validates and restores against the full locked release before selecting pending workers; an incomplete smoke is not a completed benchmark. Continue with the selector empty and the smoke run in `resume_sources`, retaining identical registry bytes, account and ceiling so completed predictions are carried and the same provider spend ledger covers both dispatches. Inspect the saved case transcript and usage before expanding.

Ultramarine 1 Flash uses provider `paperinstruments`, its dedicated `PAPERINSTRUMENTS_API_KEY`, and the existing managed Messages-protocol adapter with the same document tools. Its registry explicitly selects high reasoning. The adapter omits displayed thinking and sends ephemeral cache control without a TTL because those are the provider's supported request settings. Test this route offline with `uv run pytest tests/test_ultramarine_registry.py tests/test_native_smoke_workflow.py -q`; only a protected live smoke establishes provider readiness.

## Terminal release smoke

For a bounded Claude Code terminal validation, use `legalforecast multiharness release-execute --case-id CASE_ID` with the existing release inputs and execution options, then `release-score` on the saved package. The protected `run-benchmark.yaml` equivalent is `execution_mode=claude-code-terminal` plus `terminal_case_id=CASE_ID`. The selector keeps all units of that case and the existing spend ceiling; it does not issue a smaller corpus release or authorize paid execution. Check `selection.full_release_selected` and selected versus release counts when reporting coverage. Omit the selector for a full-release run.

## Hermes contributor-subscription smoke

Use [the one-case instructions](../../../docs/multiharness/adapters/hermes-agent.md) for Hermes `v2026.9.24` at `f97608f178d1ffeca59860195ab7da295f7c8e5f` with Python 3.13.15. The account owner uses a dedicated `HERMES_HOME`, a clean home and a private umask for `hermes auth add openai-codex`. A second login on the same account can invalidate an older one. The CLI writes one native device grant in its own credential pool. Reject additional grants, endpoint overrides, API keys and fallback routes.

For one local OpenClaw community case use `release-execute --harness openclaw --auth-profile contributor-subscription --claude-config-dir ROLE_ROOT --model-key anthropic:claude-opus-5-5 --case-id CASE_ID` and then `release-score` with the matching labels. See the [pinned bridge](../../../examples/adapters/openclaw-pinned/README.md#one-forecast-case-with-a-claude-subscription) for the worker image, dedicated native login and restrictions. Check included usage and prevent overages. Preserve unknown cost and distinguish one managed invocation from the unknown provider request count.

Pass `--harness hermes-agent --auth-profile contributor-subscription --hermes-checkout PATH --hermes-config-dir ROLE_ROOT --model-key openai-codex:MODEL --case-id CASE_ID --run-id RUN_ID` to `release-execute` with the issued blinded inputs and the pinned task image. The bridge requests high reasoning, uses a fresh child profile and exposes two host-owned read tools. After execution, use `release-score` with matching labels in a separate scoring context. Keep the raw package private. Report any missing usage or served identity and leave the flat subscription’s per-call cost unknown. An offline probe cannot establish account entitlement.

## Recovering a smoke with a case selector

Recovery preserves a saved native smoke case selector automatically. For a historical smoke whose artifacts omitted the selector, use `uv run legalforecast run resume --github-run RUN_ID --ref main --max-parallel 1 --case-id CASE_ID` (add `--execute` only to dispatch the ready plan). The case must exist in the original locked release; a saved nonempty selector cannot be changed or cleared by recovery. The selector narrows workers without changing the full release census, run identity, or approved ceiling. The protected recovery workflow exposes the same optional `case_id` input. Expanding a completed smoke to the full benchmark remains an explicit ordinary benchmark dispatch with an empty selector and the original recovery sources, after inspecting the smoke result.

## Ultramarine output tool

Ultramarine uses the managed SDK output tool for its forecast envelope, with automatic tool choice and high effort retained. Its native JSON-output route returned two terminal forecasts without document reads; the output-tool route removes native schema decoding while retaining the same workspace tools, prediction units, and strict document-read acceptance. Validate a live one-case smoke before full expansion; offline tool-loop fixtures establish request shape, not provider behavior.

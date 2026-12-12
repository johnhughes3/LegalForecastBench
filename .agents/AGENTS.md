# Agent Instructions

## What This Project Is

LegalForecastBench is an academic, open-source benchmark, released under the Apache License 2.0. It measures how well AI models handle one legal reasoning task: forecasting the outcome of a federal motion to dismiss from the written record the judge received. Each cycle scores models against a small, fixed corpus of public federal court records — 100 cases for Cycle 1. That corpus exists solely to evaluate models; it is not used to train, fine-tune, or build them.

## Standard of Rigor

This is academic research, not a financial institution or a crypto ledger. We want records that are rigorous, transparent, and reproducible — a reader can see what we did and redo it. They do not need to be cryptographically provable; readers may reasonably trust that we have not falsified our own data. Prefer a count, a census, or a test over a digest, a seal, or an attestation.

Before building any artifact that only humans and status reports read — a certificate, ledger, receipt, matrix, meta-report, readiness check, or approval chain — name its consumer, the capability it gates, the defect that actually happened to justify it, and when it gets deleted. If you cannot name all four, do not build it. Writing code just so that something "branches on it" does not change the answer.

After you finish planning and filing beads, check what you added against this section — and against the `just-say-no-to-process-porn-and-ceremony` skill if your harness provides it. Delete what fails. Nothing in this file authorizes machinery the plan did not need.

Where an older document in this tree still calls for attestations, sealed deliverables, receipt cards, hashed approval scopes, or evidence tiers, this section supersedes it.

## Working Priorities

Cycle 1 was completed and published on October 13, 2026 (91 cases, 387 scored claim–defendant units) as a working draft released for feedback: the working paper, results site, and data may still be corrected or revised in response to readers. The legacy corpus runtime, acquisition, and labeling surfaces now live in the companion private LegalForecastCorpus repository (#1034). Prefer the smallest change that gets a correct result over new process, ceremony, or speculative hardening. Concretely:

- **Anything that spends money runs under an approved ceiling with its spend journal** (see Resuming benchmark runs). That is the entire spend process; do not add authority chains or approval grammars on top of it.
- Everything else (code, validation, parsing, execution under an existing approval, evidence assembly): **do what needs to be done, promptly**. Halt-and-escalate is for genuine blockers (missing owner approval, failed validation), not for perfectible process.
- Before building anything, run the executability audit: name the command that produces every input your work requires and the path where it exists today. If one doesn't exist, building or escalating THAT is your first task.
- Integrity controls are not negotiable and are not the slowdown. They are exactly these: model eligibility and contamination rules; outcome-leakage blinding; approved spend ceilings; public-repo hygiene; and the one locked benchmark-run manifest. Anything not on this list is process, and the Standard of Rigor applies to it.

## Corpus Spending Boundary

Provider purchases and budget consent for corpus construction belong to the private LegalForecastCorpus repository. LegalForecastBench does not ship purchase or budget commands; it consumes an issued immutable, outcome-blinded release and retains the public evaluation, scoring, reporting, publication, and withdrawal boundaries.

## Documentation placement

Keep public-facing documentation under `docs/`: explain the benchmark, reproduction, public contracts, and how outsiders can contribute. Save private/internal operating instructions, deployment procedures, credential setup, and corpus administration in the private LegalForecastCorpus repository. The owner-requested public-site verification and promotion policy below is an exception and belongs in this root agent guidance; operational deployment runbooks remain private. Delete obsolete plans rather than archiving them in this repository. Keep the root README concise. These contributor instructions live in `.agents/AGENTS.md`; the root `AGENTS.md` is a symlink to it, and there is no `CLAUDE.md`.

## Public Site Deployment and Promotion

After landing a PR that changes the public site, inspect the new Vercel deployment at its separate deployment URL. Confirm that it contains the merged commit, verify that the changes produce the intended result, and check the affected pages and flows for regressions before promoting it to production. A successful build or a Ready deployment alone does not establish that the changes work or that the public domain serves them.

Promote the verified deployment to production manually only when John requests promotion. If John explicitly authorized deployment immediately after landing at the start of the task, that authorization is sufficient: inspect and verify the new deployment first, then promote it without asking again. A request to land or merge a PR alone does not authorize production promotion. If verification fails or is blocked, report the problem and leave production unchanged.

After promotion, verify the changes again on the public domain before reporting them as live. When promotion has not been requested, report that the PR is merged, give the deployment's separate URL and verification status, and state that production awaits John's request.

## Public Repository Hygiene

This repository is public and open source. Do not commit machine- or user-specific operational details, including hostnames, private network names or addresses, Tailscale node identifiers, email addresses, local filesystem paths, account identifiers, or credentials. Use generic placeholders, environment variables, or generated local metadata instead.

## Infisical Paths

All LegalForecastBench Infisical paths are stage-specific subdirectories of `/agents/sandbox/legalforecastbench/`; do not add or use sibling aliases outside that namespace.

## AWS Accounts And Credentials

Two AWS accounts matter here, and confusing them wastes hours. Resolve the numeric ids locally from `~/.aws/config`; never commit them to this public repo.

- **Artifacts account** — owns everything this benchmark touches: the results and packet buckets, the artifacts KMS key, the `official-eval` OIDC roles, and the provider-authority operator role. The only configured human profile is `cos.benchmark.artifacts` (SSO role `CosBenchmarkArtifactOps`), and since the 2026-08-30 bootstrap lockdown it is **read-only, for verification**: the buckets and their KMS key carry resource policies naming only the OIDC roles, so every write — staging included — goes through an Actions workflow under OIDC, and **local staging is closed**. An identity policy cannot override a resource policy, so a `PutObject` denial here is not a missing grant to go find; it is the boundary working. There is no admin profile for this account.
- **Org management account** — `cos.admin.breakglass` is AdministratorAccess *there*, not here. It cannot read or write this project's buckets. **An `AccessDenied` under break-glass means wrong account, not a resource policy.** Admin in the artifacts account is reachable only by assuming its `OrganizationAccountAccessRole` cross-account from break-glass, and that is reserved for one-time bootstrap operations.

Use GitHub Actions for anything that writes official release storage; there is no local alternative. Paid provider cells run under OIDC through `run-benchmark.yaml`, and publication fan-in runs under `fan-in-publish.yaml`; the companion LegalForecastCorpus repository supplies immutable outcome-blinded release inputs. Creating or repolicying an IAM role is **not** something the routine OIDC operator can do — it holds read-only refresh verbs on exact role ARNs, so new roles are a one-time human-admin bootstrap apply per `infra/official-eval-bootstrap/README.md`.

GitHub auth goes through the secure-gate broker: ordinary `git push` and `gh workflow run` work with routine short-lived tokens. Secret and variable writes are human-approved server-side applies (`secure-gate-elevate set-variable --environment ...`); the machine never receives a write token.

## Scope Decisions

This benchmark is intentionally **not** adopting:

- Preregistration protocols
- Result-tier classification (official / verified-community / community-unverified / alpha-non-canonical)

Legacy references to those concepts have been removed from the supported tree; do not add new dependencies on them.

The owner selected training-cutoff eligibility before benchmark runs and clarified it on September 28, 2026: a model is eligible when its provider-reported training-data or knowledge cutoff falls before the earliest scored decision (a month-only cutoff is compared as the first day of that month); public release date is provenance, not the eligibility test. Missing cutoffs, or cutoffs on or after the earliest decision, remain qualified. Record evidence in `legalforecast/data/model_cutoffs.json`, not by editing frozen registries. Preserve historical pre-/post-anchor fields and immutable artifacts; the existing release-arm reporting code needs alignment before automated publication claims this policy. Follow `docs/METHODS.md` and `docs/publication-governance.md`. Do not infer contamination from raw score differences across different cohorts or treat nonsignificance as proof of no contamination.

Report both micro-Brier and equal-case Brier, retaining the methods' micro headline and case-weighted sensitivity. Report actual/reconstructed costs and standard-rate repricing with coverage and missing usage disclosed. Standard-rate repricing means the provider's published, undiscounted standard API list prices applied to the usage we actually recorded, with cache reads and cache writes priced at the published cache rates. Provider-reported charges usually equal standard pricing; they diverge when a run received a discounted rate (a gateway or reseller discount, a temporary promotion, flex or batch tier pricing) or when caching behaved unexpectedly, and the two columns are reported side by side so readers can see that gap.

Private corpus acquisition and unitization belong to the companion LegalForecastCorpus repository and are not shipped in this public package. This repository consumes locked outcome-blinded manifests and releases, retains public evaluation and publication paths, and keeps withdrawal handling for sealed or redacted cases.

## Default benchmark versus Jev-style experiments

**A request to benchmark a foundation model means the regular full-document agentic benchmark by default.** Use the managed document-tool harness over the locked dataset, with the same original prediction units and an appropriate reasoning level matching the prior comparison. GPT-6 Sol, GPT-6 Luna, and Opus 5.5 use high reasoning to match the prior GPT-5.6 Sol and Opus 5 tests; pin the effort explicitly when a newer model changes its provider default. Do not infer a summary condition merely because Jev was discussed earlier in the conversation.

**Jev-style runs are a separate, explicitly requested experiment.** In a summary comparison, Jev itself or a small-model control such as GPT-6 Luna with reasoning disabled receives a saved summary packet in one request per case with no document tools. A requested reasoning-enabled one-shot variant remains a summary experiment, not an agentic benchmark. Preserve the exact summary cache, original units, and separate condition labels; report summary preparation costs and inference failures separately.

Keep the configurations distinct: regular agentic registries use `controlled_docket_tool_only`, omit `jev_input_mode` and `jev_summaries_sha256`, and dispatch without `jev_summaries_uri`. Summary controls use `no_tools`, an explicit `jev_input_mode`, a frozen summary-cache binding, and the matching summary artifact. Use the clearly named `cycle-1-agentic-*` snapshots for new full-document comparisons and the `*-summaries-one-shot-*` snapshots only for explicit summary experiments. Reasoning effort alone does not select the harness. Verify the chosen registry and run type before dispatch; the same foundation model may legitimately have separate runs in both experiments.

## Resuming benchmark runs

Before merging to main, check for active protected benchmark runs at the current head and coordinate with the operator. Advancing main can strand the next worker when its deployment approval checks the run SHA against the branch. See the benchmark-run-operations skill.

Use `uv run legalforecast run resume --github-run RUN_ID --ref main --max-parallel 8` to inspect a failed benchmark run. Add `--execute` to request protected recovery and dispatch. The command reconstructs the original inputs and budget identity from saved artifacts, preserves completed predictions, and uses current main for repaired execution code. Local planning needs only brokered GitHub access; AWS settlement and retry reservations run in the protected workflow. A ready local plan does not establish available provider credit or sufficient remaining AWS spend authority. Inspect the protected recovery result before claiming a resumed run has started; never release uncertain charges or increase the approved ceiling to force a retry.

Recovery preparation restores and validates completed cells before building the worker matrix, so only unfinished cases launch workers. The combined result includes carried and new receipts and available transcripts; the full original case census still determines completeness. Restored cell ledgers are retained for further recovery.

The native benchmark runner uses the managed document-tool agent by default; it has no implicit direct-prompt fallback. The explicit Jev condition uses the supported evaluation SDK for one-shot native probabilities over full text or frozen Luna summaries, with the original release units and a separate condition label. Unsupported provider/tool configurations fail before spend. Invalid or defaulted predictions fail the case and cannot be restored as completed results. When the execution setup itself was wrong, preserve the historical charges and use a corrected registry snapshot for a new experiment instead of resuming the old outputs.

Native Anthropic document-tool runs use native JSON output and five-minute automatic prompt caching. Before expanding a repaired run, verify a small live case finishes and inspect transcript cache creation/read token counts; configuration tests alone do not prove provider cache hits. Receipts preserve cache usage and pricing evidence for new executions.

Step-by-step dispatch, recovery, and smoke procedures are in the `benchmark-run-operations` skill; other harnesses and benchmarks (OpenClaw, Harvey LAB, LegalReasonBench) are in `external-benchmark-bridges`.

## Testing

The type checker in this repository is pyright (`uv run pyright`, the same command CI runs), not ty.

The supported full-suite command, locally and in CI, runs four pytest-xdist workers grouped by module:

```bash
uv run pytest -q -n 4 --dist=loadscope
```

For focused runs while iterating, plain serial `uv run pytest tests/<file> -q` is fine. Keep new tests parallel-safe: per-test `tmp_path` for all files and SQLite databases, `monkeypatch` for environment and cwd, ephemeral ports (`bind` to port 0), and no cross-test shared state. Do not call `os.fork()` in tests — xdist workers are multi-threaded; use a subprocess.

## Cycle 1 Change Control

Keep one active gate-changing integration lane, run focused tests before the full suite, and use the correctness/security emergency path when a gate is genuinely wrong. The old Cycle 1 change-control record and its frozen-byte-contract regime are retired; the new path has one locked run manifest and no per-document digests. Do not mint new schema versions, sidecars, or card variants to preserve byte-identical fields.

## Non-Interactive Shell Commands

**ALWAYS use non-interactive flags** with file operations to avoid hanging on confirmation prompts.

Shell commands like `cp`, `mv`, and `rm` may be aliased to include `-i` (interactive) mode on some systems, causing the agent to hang indefinitely waiting for y/n input.

**Use these forms instead:**
```bash
# Force overwrite without prompting
cp -f source dest           # NOT: cp source dest
mv -f source dest           # NOT: mv source dest
rm -f file                  # NOT: rm file

# For recursive operations
rm -rf directory            # NOT: rm -r directory
cp -rf source dest          # NOT: cp -r source dest
```

**Other commands that may prompt:**
- `scp` - use `-o BatchMode=yes` for non-interactive
- `ssh` - use `-o BatchMode=yes` to fail instead of prompting
- `apt-get` - use `-y` flag
- `brew` - use `HOMEBREW_NO_AUTO_UPDATE=1` env var

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:7510c1e2 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a centrally configured beads-db Dolt SQL server (server mode; no Dolt push remote); connection details come from generated local metadata, and `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   git push
   git status  # MUST show "up to date with origin"
   ```
5. **Clean up** - Clear stashes, prune remote branches
6. **Verify** - All changes committed AND pushed
7. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
<!-- END BEADS INTEGRATION -->

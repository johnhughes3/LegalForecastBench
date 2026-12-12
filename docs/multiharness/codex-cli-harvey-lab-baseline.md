# Codex CLI community baseline on Harvey LAB

The community route runs the native Codex CLI solver through the contributor's ChatGPT subscription and a separate native Claude Code judge through a Claude subscription. It reuses the same pinned task projection, deliverable capture, per-criterion evaluation, and judge implementation as the [Claude Code community baseline](claude-code-harvey-lab-baseline.md). This is a local community measurement; the official API benchmark and the upstream `harvey-lab run` API experiment are separate commands.

## Preliminary result on one task

On December 12, 2026 (UTC), the operator ran its single, preselected [Harvey LAB v1.1.0 employment task](https://github.com/harveyai/harvey-labs/tree/1dd81403b2fbb60596f7aea3fcecafad7bf73143/tasks/employment-labor/identify-issues-in-counterparty-motion-brief). Codex produced the requested memo. A separate Claude Code judge passed 18 of its 23 criteria. LAB requires all 23 to pass, so the task score was **0**. The five failed criteria were C-002, C-005, C-011, C-013 and C-020.

| System | Selected | Delivered | Evaluated | Criteria passed | All-pass score | Cost (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Codex CLI 0.167.0, requested `gpt-6.1-sol` at high reasoning effort | 1 | 1 | 1 | 18/23 | 0/1 | `null` (`subscription_unallocable`) |

The solver did not report its resolved model. The judge was Claude Code 2.1.322, requested as `sonnet` and observed as `claude-sonnet-5-5` for all 23 judgments. Both used contributor subscriptions. This is a preliminary, operator-run community observation. The private transcripts are unavailable for independent verification. One memo gives no estimate of repeatability, relative harness performance or performance across LAB.

### Attempts, usage and elapsed time

| Invocation | Elapsed seconds | Input tokens | Of which cache reads | Of which cache writes | Output tokens | Of which reasoning |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Solver attempt 1, no deliverable | 16.904 | 47,088 | 43,392 | 0 | 368 | 190 |
| Solver attempt 2, memo captured | 606.574 | 1,473,718 | 1,393,408 | 0 | 25,275 | 6,426 |
| Separate judge, 23 completed invocations | 73.084 | 462,325 | 45,782 | 416,497 | 4,912 | 3,660 |

Times are wall-clock durations of the CLI processes. The judge row sums the 23 durations. About 5 hours and 40 minutes elapsed from the first solver launch through the last judgment, including repair and sign-in delays. The counts include both solver attempts. Judge input includes 46 uncached tokens plus cache reads and writes. The native transcripts supplied the cache and reasoning breakdowns. Both Codex completion events explicitly reported zero cache writes. Neither subscription provides an allocable per-call charge. No standard-rate repricing was computed.

The first solver attempt lacked the matching Code Mode helper inside the container. After the helper was mounted, one retry produced the expected DOCX. The solver used its native tools under the workspace permission profile inside rootless Podman. It received only the task projection. The operator captured the memo before evaluation and verified the captured bytes against the solver output. The judge ran tool-free under Linux Landlock with a separate login. The timeout was 900 seconds per solver attempt and per criterion.

Judge startup failed twice without inference. A missing login blocked the first criterion. Once signed in, the judge completed it, then stopped before criterion 2 because the login directory contained a vendor bookkeeping file. After the [validator fix](https://github.com/johnhughes3/LegalForecastBench/pull/1469), a one-off recovery outside the command below rechecked the task, solver request, captured memo and first judge request against their original records. It supplied the retained raw response to the same evaluator, checked the parsed grade and usage against the original and invoked the judge for the remaining 22 criteria. No completed judgment or solver output was regenerated. The published command starts a fresh run.

The first solver launch used LegalForecastBench `721f3728`. The retry used the working copy with the helper mount later committed in `cddf221d` ([#1463](https://github.com/johnhughes3/LegalForecastBench/pull/1463)). The judge started with the evaluator at `4fd61f16`. Recovery used that evaluator with the validator change subsequently committed in `af2fe5b5` (#1469). These identify the source changes, including fixes tried before their commits. The receipts identify the executables and requests but do not record exact working trees. The Codex deliverable was already captured before the planned Claude solver checkpoint. A comparison awaits that separate run.

### Executable identities

| Executable | SHA-256 |
| --- | --- |
| Codex CLI | `cdcb45aaa01d0f14e298985e09465aebccd47f64ecd298aea44814af7b62bbda` |
| Codex Code Mode helper | `83f3e174c2da2f1ca8655cce686e302509640d34c0f4407c1155056f64536e0f` |
| Claude Code | `bfb3703ad5380242328459bc62ada4bde8ae7ba57c6e1eeadb9c00e08874c478` |

Harvey AI supplied the task and rubric under the [MIT license](https://github.com/harveyai/harvey-labs/blob/1dd81403b2fbb60596f7aea3fcecafad7bf73143/LICENSE). LegalForecastBench supplied the community harness and evaluator. This measurement is independent of Harvey AI and the official LegalForecast-MTD benchmark.

## Reproduction

Prepare the pinned Harvey LAB v1.1.0 source, solver projection, evaluator-private material, and evaluator wrapper using the commands in the Claude baseline guide. Use the identical prepared task and requested Claude judge family for a comparison. When the solvers use different foundation models, their scores compare complete model-and-harness systems and cannot isolate the effect of the harness. A native model family alias may resolve to a newer deployment; record both the requested identity and the actual model when the runtime reports it, and leave an unreported actual identity unknown.

Create separate, owner-only role configuration roots outside every source, projection, evaluator-private, run, and executable directory. Authenticate each role with the vendor's supported login command; do not copy existing credentials, settings, histories, or plugin state:

```sh
install -d -m 700 "$PWD/community-auth/codex-solver" "$PWD/community-auth/claude-judge"
CODEX_HOME="$PWD/community-auth/codex-solver" codex login
CLAUDE_CONFIG_DIR="$PWD/community-auth/claude-judge" claude auth login
```

The Codex solver root contains its owner-only `auth.json` and may retain the native login state `log/codex-login.log` and `tmp/arg0-linux` helper state. Native `codex-arg0XXXXXX` directories may contain a regular `.lock` and the three vendor helper aliases (`applypatch`, `apply_patch`, and `codex-linux-sandbox`) only when each links directly to the explicitly pinned, digest-verified Codex executable. Other settings, history, plugins, temporary contents, and symlinks are rejected. The Claude judge root contains its owner-only `.credentials.json` and may retain the vendor-generated state described in the [Claude baseline guide](claude-code-harvey-lab-baseline.md); do not delete supported vendor state created by login or status. Both vendor status commands must confirm subscription authentication. The runtime launches each role with an isolated home and only its own authentication root. API keys are not projected. Codex uses an inline named native filesystem-permission profile: the role workspace is writable, the minimal runtime paths are readable, and the absolute `CODEX_HOME` is denied to model-generated tools. The parent Codex process retains `CODEX_HOME` for authentication. User configuration and execution rules remain suppressed, approval is noninteractive, and session persistence is disabled; the route never selects `danger-full-access`. The Claude judge has no tools and cannot read the solver login.

The Codex community solver additionally requires a working rootless Podman installation. Verify the prerequisite before preparing a run:

```sh
podman info --format '{{.Host.Security.Rootless}}'
```

The result must be `true`. The operator fails closed when Podman is absent or rootful. It creates an image-free transient root filesystem for each launch, makes that root read-only, uses `--userns=keep-id --cap-drop=ALL`, and checks inside the container that the invoking non-root UID is preserved and the effective, permitted, and bounding capability sets are zero. It binds only `/usr`, `/bin`, `/lib`, and `/lib64` read-only; the exact digest-pinned Codex executable, its matching Code Mode helper for the supported Linux build, and the system CA bundle read-only; the exact prepared solver projection read-only; and the exact solver workspace and Codex authentication root read-write for the trusted parent process. It does not mount the source root, evaluator-private root, run root, judge root, host `/proc`, host `/tmp`, a home directory or authentication-root ancestor, a container socket, or `/dev/fuse`. Mount sources and targets must be absolute, existing, non-symlink paths and are revalidated immediately before process spawn. Podman supplies a distinct procfs, private scratch tmpfs, generated resolver files, and its ordinary rootless network so the trusted parent can reach the subscription service. The nested native Codex permission profile still denies network to model-generated tools unless that profile explicitly grants it; this route does not grant it.

For the supported Linux x64 musl build of Codex 0.167.0, keep `codex` and `codex-code-mode-host` together in the same directory from the `@openai/codex@0.167.0-linux-x64` distribution. The CLI can report its version and start a sandbox without this companion, but a model using Code Mode needs it to work with the task documents. The operator verifies the matching helper digest before launch and binds only that file read-only. A missing, substituted, linked or non-executable companion fails preflight for that build. If another Codex build ships an adjacent helper, the launcher refuses the unreviewed pair. This check cannot detect an omitted helper for an unknown build.

The parent launches the helper inside the same outer container. The helper runs JavaScript in V8 and exposes the enabled tools through callbacks. In the reviewed build, [globals](https://github.com/openai/codex/blob/rust-v0.167.0/codex-rs/code-mode-runtime/src/runtime/globals.rs#L15-L74) omit direct filesystem and network APIs, the [module loader](https://github.com/openai/codex/blob/rust-v0.167.0/codex-rs/code-mode-runtime/src/runtime/module_loader.rs#L201-L212) rejects imports, and [tool requests go through the Codex dispatcher](https://github.com/openai/codex/blob/rust-v0.167.0/codex-rs/core/src/tools/code_mode/mod.rs#L395-L421). The nested native sandbox constrains shell commands. The helper binary itself is part of the trusted runtime.

Choose and record the exact installed binary versions and SHA-256 values. Both are required explicitly; the command does not silently update the checked-in example pins. Inspect compatibility without login or model calls:

```sh
codex --version
sha256sum "$(command -v codex)"
claude --version
sha256sum "$(command -v claude)"
uv run python -m legalforecast.multiharness.native_cli_preflight \
  --cli codex --version 'EXACT CODEX VERSION' --sha256 CODEX_SHA256
uv run python -m legalforecast.multiharness.native_cli_preflight \
  --cli claude --version 'EXACT CLAUDE VERSION' --sha256 CLAUDE_SHA256
```

Run the prepared task with an explicit Codex model, reasoning effort, and Claude judge family:

```sh
uv run legalforecast harvey-lab run-community-subscription \
  --harness codex \
  --source-root harvey-labs \
  --projection-dir run-input/projected \
  --evaluator-private-dir run-input/evaluator-private \
  --run-dir run-output/codex-harvey-lab \
  --evaluator-bin-dir run-input/bin \
  --solver-config-dir "$PWD/community-auth/codex-solver" \
  --judge-config-dir "$PWD/community-auth/claude-judge" \
  --codex-version 'EXACT CODEX VERSION' --codex-sha256 CODEX_SHA256 \
  --claude-version 'EXACT CLAUDE VERSION' --claude-sha256 CLAUDE_SHA256 \
  --solver-model gpt-6.1-sol --reasoning-effort high --judge-model sonnet
```

The run directory must be fresh. Capability preflight for both binaries runs before any model execution. For Codex, preflight also launches `/bin/true` through the actual shared executor, rootless Podman boundary, and native Codex `sandbox` command using the named workspace-write/auth-deny profile. A missing rootless backend, failed keep-id or zero-capability check, executable identity change, or failed native sandbox launch stops before model use; there is no host-execution fallback. This canary proves that the production launch seam can start, while the synthetic boundary E2E proves the authentication and evaluator-private denials without reading real credentials. Solver deliverables are captured before the judge evaluates them, and a failed or cancelled native turn cannot produce a score. The command prints the harness, task, requested and observed model identities, criterion counts, score, and reported judge token usage. Subscription costs remain null with basis `subscription_unallocable`; a subscription result does not establish zero economic cost or a per-call API price.

Keep raw runtime transcripts, authentication files, and evaluator-private material private. A one-task comparison remains preliminary, and offline tests or successful capability preflight do not establish a live subscription baseline. Publication requires actual solver and judge completion on the pinned task and an inspection of the resulting outputs.

The current compatibility target is [Codex 0.167.0](https://github.com/openai/codex/releases/tag/rust-v0.167.0). The named policy follows OpenAI's [permission profile configuration](https://developers.openai.com/codex/permissions): select `default_permissions`, grant `:minimal` reads and workspace writes, and deny the auth root. Do not combine it with a legacy `--sandbox` override, which takes precedence over permission profiles. Run `LFB_CODEX_PODMAN_E2E=1 uv run pytest tests/test_rootless_podman_boundary.py tests/test_rootless_podman_lifecycle.py -q` to exercise the exact Linux musl binary digest, production permission helper, shared executor, native auth and evaluator-private synthetic canaries, prompt stdin, and OCI timeout cleanup. These opt-in tests use no real login or model request.

`--timeout-seconds` sets the time limit for the solver and for each judge invocation (default: 900 seconds). The community operator applies this value to its runtime manifest; the example adapter’s 120-second default does not shorten it.

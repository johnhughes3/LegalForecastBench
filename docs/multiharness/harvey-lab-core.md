# Native Harvey LAB bridge

`legalforecast harvey-lab` runs the public Harvey LAB `lab-core` 1.1.0 workflow: native solving first, then a separately selected single judge. It is a non-official community comparison, not an official LegalForecast-MTD forecast or a reproduction of Harvey's published dual-judge baseline. Harvey LAB is a separate [Harvey AI project](https://github.com/harveyai/harvey-labs), distributed under the MIT license. No sponsorship, partnership, or endorsement is implied.

The supported source is commit `1dd81403b2fbb60596f7aea3fcecafad7bf73143`, tree `bc7e16d2b5b794b86624288506a5d0be17c1052b` (upstream tag `v1.1.0`). Both the clean checkout and installed `lab_core` package bytes must match. Historical comparison commands retain their older pin; the fixture-only `harvey-lab` adapter is not this native bridge.

## Prepare and probe without providers

Install the pinned package in its own Python 3.12 or 3.13 environment, outside the source checkout. For example, from a contributor workspace:

```bash
git clone https://github.com/harveyai/harvey-labs.git harvey-labs
git -C harvey-labs checkout --detach 1dd81403b2fbb60596f7aea3fcecafad7bf73143
UV_PROJECT_ENVIRONMENT="$PWD/lab-core-env" uv sync --frozen --project harvey-labs
```

From an installed LegalForecastBench environment, use the resulting absolute paths:

```bash
legalforecast harvey-lab probe \
  --source-root "$LAB_CORE_ROOT" \
  --python "$LAB_CORE_PYTHON" \
  --output-dir lab-probe
```

The probe verifies source/package/interpreter identity and executes both real CLI `--help` entrypoints. It passes no provider credentials. Diagnostics remain in the scratch directory, including stderr. It does not execute a model, a judge, or a benchmark task.

The native solver requires Linux rootless Podman and a prepared LAB sandbox image. Build the upstream Dockerfile, then select its immutable image ID:

```bash
podman build --file "$LAB_CORE_ROOT/lab_core/sandbox/Dockerfile" \
  --tag lab-core-v1.1.0 "$LAB_CORE_ROOT/lab_core/sandbox"
LAB_IMAGE_ID="$(podman image inspect lab-core-v1.1.0 --format '{{.Id}}')"
LAB_IMAGE_ID="sha256:${LAB_IMAGE_ID#sha256:}"
```

Podman must find that image through the contributor's normal `XDG_DATA_HOME` storage (or its default). The bridge preserves that data path and the validated local runtime directory, but isolates home/config directories. Custom Podman configuration or remote Podman services are not supported by this bridge. A missing image fails before provider execution; the bridge does not authorize an implicit pull/build during a run. Install upstream evaluator system dependencies such as Pandoc before a DOCX evaluation.

## Accounting for both phases

The Python entry point `run_lab_core(..., gateway=...)` accepts a `LabCoreGateway` with a host-owned policy and a fresh spend controller. This integration currently covers `claude-sonnet-4-6` for both phases, with reasoning effort unset. Each native SDK process gets its own loopback endpoint and the run capability. The provider key stays with the gateway. The two processes share the same request limits and reservation authority.

Upstream LAB’s metrics cover the solver. The additional `gateway` field in the public scores reports requests, input and output tokens, cache reads and writes, and settled microdollars for each phase and the whole run. The input total already includes both cache counts. Subtract both to recover uncached input. The gateway needs both cache dimensions even when they are zero. The top-level `wall_elapsed_ms` measures elapsed time from the start of the bridge through score validation, including setup and both phases.

The protected host constructor `build_protected_lab_gateway` fixes the same Sonnet 4.6 route for both phases. The `pricing` field records [Anthropic’s standard rates](https://platform.claude.com/docs/en/about-claude/pricing) as of December 12, 2026. Per million tokens these are $3 for uncached input, $0.30 for cache reads, $3.75 for five-minute cache writes and $15 for output. These figures reconstruct cost at list prices. Discounts or credits can change an invoice.

The workspace can default to [US-only inference](https://platform.claude.com/docs/en/manage-claude/data-residency). LAB leaves the routing decision to the workspace. It prices each response using the reported `usage.inference_geo`, applying a 10% premium to all four token categories for `us` and the base rates for `global`. The phase totals include `us_inference_requests`. Missing, conflicting or unknown geography leaves the charge unresolved.

The full million-token context at the most expensive input rate plus the solver’s 64,000-token output limit costs at most $4.71 at global rates. The journal reserves $5.181 per request to cover US-only routing, then replaces the hold with the charge for observed usage. The gateway separately limits incoming requests by counting each byte of the JSON body against the input budget. A message over 1,000,000 bytes can therefore be refused even if its token count would fit the model.

The journal prices the four token counts in decimal arithmetic and rounds each request up to the next whole microdollar where needed. The sum can differ slightly from a single calculation on the combined tokens. A request needs enough room for its full reservation before it can start. A ceiling that fits exactly one reservation can therefore block the first judgment after a successful solve. Incomplete usage leaves the charge ambiguous. Publication requires at least one settled request per solver turn and per graded criterion, with matching gateway and journal counts. Every forwarded request counts.

During a long solver stream, the gateway sends empty SSE comments to keep the SDK connected while upstream data continues to arrive. It releases the model response only after validating usage and settling the charge. If the stream breaks or settlement fails after the first comment, the SDK receives a generic error event. If the SDK disconnects, the gateway still attempts to account for the request.

The pinned judge uses a nonstreaming request. Allow enough time for an entire judgment in the gateway’s upstream socket timeout (120 seconds by default). The protected constructor sets 540 seconds, below the SDK’s 600-second read timeout. A silent solver connection or a slow judgment can still time out and leave a charge unresolved.

Each controller instance can be claimed once, even when its first attempt never settles. Use a fresh run ID and enforce the attempt limit in the spend authority across restarts. The gateway rejects transport retries marked by the pinned SDK because the first request may already have incurred a charge. A failed reservation, interrupted stream, upstream error or unresolved settlement stops further forwarding. The host must provide room for at least one solver request, its 64,000-token output reservation and one request per criterion. Additional turns and actual charges can still exhaust the approved limits. Size the cumulative allowance for the next reservation after earlier usage, including up to 64,000 tokens per solver turn and 16,384 per judgment.

With a gateway, both SDK processes run in separate rootless Linux network, PID and mount namespaces. Each has loopback only and creates a listener there. The host gateway accepts requests on that socket, so it never opens a host port for the SDK. The launcher masks the host runtime sockets under `/run` and closes its startup channel before starting LAB. If setup fails, neither phase falls back to host networking. The trusted LAB code uses local Podman to start its unchanged, networkless tool container. The SDK still needs access to the local image store and task files. This is network isolation for the pinned package, not a filesystem sandbox for arbitrary SDK code.

Use a dedicated rootless Podman runtime directory outside `/run` and a matching image store. Install `unshare`, `mount` and `ip` on a Linux host whose kernel and C library provide `pidfd_open` and `pidfd_send_signal` ([glibc 2.36 or newer](https://sourceware.org/pipermail/libc-alpha/2022-August/141193.html)). The launcher opens a process file descriptor for the sender identified by the kernel during the socket handoff. On timeout or Ctrl-C, the launcher interrupts that process first so LAB can remove the tool container while the Podman wrappers are still running. Allow the 65-second cleanup window to finish. A forced stop can leave a stale container in the dedicated store.

To reproduce the offline test after preparing the image above, run the following in a subshell from the benchmark checkout. Set `LAB_CORE_ROOT` and `LAB_CORE_PYTHON` to the absolute paths used for the probe.

```bash
(
  set -euo pipefail
  lab_store="$(mktemp -d)"
  export LAB_CORE_ROOT LAB_CORE_PYTHON
  export LAB_CORE_SANDBOX_IMAGE="$LAB_IMAGE_ID"
  unset DOCKER_HOST CONTAINER_HOST
  podman save --format oci-archive "$LAB_IMAGE_ID" >"$lab_store/image.tar"
  export XDG_RUNTIME_DIR="$lab_store/run" XDG_DATA_HOME="$lab_store/data"
  mkdir -m 700 "$XDG_RUNTIME_DIR" "$XDG_DATA_HOME"
  podman load -i "$lab_store/image.tar"
  LFB_LAB_NETWORK_E2E=1 uv run --locked pytest -q \
    tests/test_harvey_lab_private_network.py tests/test_harvey_lab_native_gateway.py
)
```

The tests check that a host listener is unreachable and run the real pinned solver, DOCX sandbox and judge against simulated local Messages replies. The production spend controller applies the Sonnet 4.6 rates above to the simulated usage. A local, in-memory transport stands in for DynamoDB. They exercise two solver turns and 23 judgments, including a single failing verdict. This tests settlement and score calculation offline. It gives no live model result, AWS transaction or provider charge. The protected experiment remains disabled. The standalone command below uses direct provider access and does not supply this metering or isolation.

## Contributor-funded run

Obtain an explicit fresh approval covering both solver and judge costs before running. Use provider-side spending limits for the approved exposure: LAB's `--max-turns` and the command timeout are not dollar caps. This bridge does not implement its own model loop, retry purchases, or obtain credentials. Model IDs are passed unchanged to upstream; the judge must be one supported upstream judge ID, not a comma-separated pair.

```bash
legalforecast harvey-lab run \
  --source-root "$LAB_CORE_ROOT" \
  --python "$LAB_CORE_PYTHON" \
  --task-id harvey_lab:employment-labor/identify-issues-in-counterparty-motion-brief \
  --model "$SOLVER_MODEL" --judge-model "$JUDGE_MODEL" \
  --run-id contributor-smoke-1 --max-turns 10 \
  --sandbox-image "$LAB_IMAGE_ID" \
  --provider-env OPENAI_API_KEY --provider-env ANTHROPIC_API_KEY \
  --output-dir lab-one-task
```

Pass only the credential names the chosen solver and judge need; remove unused grants. Environment inheritance is allowlisted, dotenv discovery is disabled, and the private `LAB_ROOT` contains no `.env`. The model operates inside upstream's network-disabled sandbox over the task documents, output, and workspace, not the host-side grading rubric. The upstream package owns all agent execution.

Task IDs accept either `harvey_lab:category/task` or `category/task`. The upstream run directory is deterministically derived from task, exact model, and contributor run ID. Each invocation requires a fresh output directory. It copies the selected pinned task/documents, supports upstream shared document directories, and calls:

```text
python -B -I -m lab_core.harness.run --task ... --model ... --run-id ... --max-turns ... --sandbox-image ...
python -B -I -m lab_core.evaluation.run_eval --task ... --run-id ... --judges ... --parallel 1
```

The judge runs only after complete solver metadata and bounded regular output files pass validation. Declared deliverables must be present; tasks without a deliverables map use discovered output files. Symlinks, changed source/package/input/output bytes, changed output membership, wrong task/model/run identities, incomplete solver runs, and malformed or inconsistent score rows are rejected. The optional reasoning effort is passed directly to the native solver.

## Results and evidence limits

Only `public/` is intended for sharing. `public/scores.json` contains the exact source and interpreter identity, solver/judge/settings, safe task/run IDs, per-criterion boolean verdicts, artifact digests, the native binary all-pass score, and a separately labeled criterion pass rate. `public/NOTICE.txt` includes upstream license credit. Raw task rubrics, model transcripts, generated documents, evaluator reasoning, and stdout/stderr remain under `private/`; do not submit that directory as a public package.

The bridge checks the public record before writing it. This does not automatically submit or promote it through the existing community publication workflow. A credential-free probe, synthetic process-contract tests, an offline judge stub against a real checkout, and a real sandbox startup are useful integration checks, but none proves a paid solver/judge baseline. Issue #48 remains open until a contributor-funded one-task solver/judge run succeeds and its actual public package is validated.

For local integration tests, set `LAB_CORE_ROOT` and `LAB_CORE_PYTHON` and run `uv run pytest -q tests/test_harvey_lab_core.py`. Set `LAB_CORE_SANDBOX_IMAGE` to a prepared immutable image ID to include the real rootless sandbox test. These tests never grant provider credentials; without the explicit local resources, the corresponding integration tests skip.

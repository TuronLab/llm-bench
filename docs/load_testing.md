
# Load testing

**Load testing** measures how an OpenAI-compatible streaming chat endpoint behaves
when several requests are active at the same time. It is a burst test: it
compares configured concurrency levels, rather than simulating a sustained
production traffic pattern.

The servers under test are started locally by the API from launcher templates
(`infrastructure/launchers/*.yaml`), one process (or container) per model for most
launchers and one shared server for Ollama, oMLX and Magnitude; `openai_compatible` points
at an endpoint that is already running, and `huggingface` runs inside the harness and cannot
be load-tested. Before the first measurement of a model the runner sends one 1-token request
so loading is never part of a result. To fetch the models before a long run, without the API,
use `llm-bench experiment download FILE...` (see [providers](providers.md#models-and-downloads)).

## Configuration

The `load_testing` section creates one job for every provider, model, named mode, and
value in `concurrent_users`:

```yaml
load_testing:
  concurrent_users: [1, 2, 4, 8]
  modes:
    - name: load
      input: "file://./experiments/inputs/load-testing-load-prompt.md"
    - name: long-context
      input: "file://./experiments/inputs/load-testing-long-context-prompt.md"
      max_output_tokens: 4096
    - name: vision
      input: "file://./experiments/inputs/load-testing-vision-prompt.md"
      image: "file://./experiments/assets/lena.png"
  max_output_tokens: 128
  requests_per_user: 2
  timeout_seconds: 120

generation:
  temperature: 0.7
  top_p: 0.9
  max_tokens: 128
  frequency_penalty: 0
  presence_penalty: 0
  seed: 42
```

Defaults and rules: `concurrent_users` is required (integers of 1 or more) and at least one
mode is required (names unique, lowercase `[a-z0-9][a-z0-9_-]*`); `max_output_tokens` 128 (a mode's
own value wins), `requests_per_user` 1, `temperature` 0, `timeout_seconds` 120, `input_repetitions` 1.
`timeout_seconds` is the longest the client waits to connect or for the next streamed bytes, not
the total request time: it bounds TTFT and any stall mid-stream, so a long-context run needs it
above its expected TTFT. A mode's `image` is a `file://` PNG, JPEG, WebP or GIF.

Each mode's `input` can be literal text or a UTF-8 `.txt`/`.md` `file://` URI.
`input_repetitions` can repeat a prompt to extend the context. The bundled
long-context prompt is already large and does not need repetition. A mode can
override `max_output_tokens`.

The bundled prompts in `experiments/inputs/` provide three starting points:

| Mode | Prompt file | Approximate tokens per request |
| --- | --- | --- |
| `load` | `load-testing-load-prompt.md` | About 300–400 input tokens; up to 128 output tokens in this example. |
| `long-context` | `load-testing-long-context-prompt.md` | About 25,000–40,000 input tokens from a roughly 21,000-word synthetic casebook. It asks for roughly 2,500–3,000 words (about 3,000–4,000 output tokens); the example caps output at 4,096 tokens. |
| `vision` | `load-testing-vision-prompt.md` | About 40–70 text input tokens, plus image tokens; up to 128 output tokens in this example. |

These are estimates, not measured usage: tokenization, chat formatting and image
processing vary by model and provider. The output limit is a maximum, not a
guarantee; responses may finish early or be truncated. For the long-context
mode, configure a context window large enough for both input and output (65,536
tokens is a reasonable starting point), and increase the timeout if needed.
Servers may reject or truncate inputs that exceed their configured context.

An `image` turns a mode into an OpenAI-style multimodal request. Before sending
it, the runner checks provider capability metadata (and Ollama's model
inspection endpoint). If image support is absent or unknown, no image request
is made; the result and job log say `Incompatible`. Use `vision_models` or
`vision_capable: true` in provider options only when the server cannot expose
capabilities through its API.

> **Warning:** Values explicitly configured in `load_testing` override the
> corresponding values in the experiment-level `generation` block. Therefore,
> `load_testing.temperature` overrides `generation.temperature`, and
> `load_testing.max_output_tokens` overrides `generation.max_tokens`. If they
> are omitted, the experiment-level generation values are used.

For a given concurrency level:

```text
total requests = concurrent_users * requests_per_user
```

Thus, increasing `concurrent_users` also increases the total amount of work
when `requests_per_user` remains fixed. The test does not represent a fixed
number of total requests across all levels unless that is configured separately
in the experiment design.

## Server concurrency and prefix cache

Four environment variables, read by the API process (for example from `.env`
with `uvicorn --env-file .env`), configure every launched server the same way.
Set them before starting the API (`llm-bench experiment validate` and `download` run in your
shell and read `MAX_MEMORY` from it, not from the API; the refusal of `ENABLE_PREFIX_CACHE=true`
comes from the API when an experiment is created and again when it runs):

| Variable | Default | Effect |
| --- | --- | --- |
| `MAX_CONCURRENT_USERS` | unset | Requests the server decodes at once. Set it to at least the highest `concurrent_users` value; otherwise the runtime's own default applies and the extra users queue. When set it overrides the `max_concurrent_users` option. |
| `MAX_CONTEXT_LENGTH` | unset | Tokens (prompt plus output) each user can use. Unset leaves each runtime's own default, except llama.cpp (`llamacpp`, `llamacpp-docker`), whose launchers default to 4096 tokens per user: set it (for example 65536) for the `long-context` mode. Servers that size the KV cache from free memory (FreeToken) then serve users in batches if they do not all fit, which is what the test measures. Pin it to make that limit explicit. It overrides the `context_length` option. |
| `ENABLE_PREFIX_CACHE` | `false` | Every user sends the same prompt, so a prefix cache would let nearly all requests skip prefill and the test would measure the cache instead of the server. **Every launcher starts with its cache off**, and `true` is refused (HTTP 422) for any experiment with a `load_testing` section; it only applies to benchmarks without load testing. |
| `MAX_MEMORY` | unset | Memory each launched server may use, in GB (`16`, `16GB`) or as a share of the device (`50%`). See [memory limit](#memory-limit). Unset leaves every server uncapped. It overrides the `memory_limit` option. |

| Provider | `MAX_CONCURRENT_USERS` | `MAX_CONTEXT_LENGTH` | Prefix cache disabled with |
| --- | --- | --- | --- |
| `llamacpp`, `llamacpp-docker` | `-np N -kvu` | `--ctx-size` = context × `N`, so each user keeps its context | `--no-cache-prompt -cram 0` |
| `vllm`, `vllm-docker` | `--max-num-seqs N` | `--max-model-len` | `--no-enable-prefix-caching` |
| `freetoken`, `freetoken-docker` | `--max-running-requests N` | `--max-seq-len-override` | `--cache-type naive` |
| `freetoken-metal` | `--max-running-requests N` | `--num-token` = context × `N` | No flag is documented, so it cannot be controlled |
| `vllm_mlx` | `--continuous-batching` and `N` for `--max-num-seqs`, `--prefill-batch-size`, `--completion-batch-size` | None: `--max-kv-size` silently evicts the start of long prompts, so it is not used | `--disable-prefix-cache` |
| `mlx_lm` | `--decode-concurrency N` | None | `--prompt-cache-size 1`; it cannot be fully disabled, so prefill may be optimistic |
| `omlx` | `--max-concurrent-requests N` | No flag; its default `max_context_window` is 32,768 (see [oMLX](providers.md#omlx)) | `--no-cache` (its paged SSD cache, on by default) |
| `magnitude` | No flag is documented | No flag is documented | No flag is documented; recorded as `not configurable` |
| `ollama`, `ollama-docker` | Not set by the launcher; recorded as `not configurable` | Not set by the launcher; recorded as `not configurable` | Ollama has no setting for it; recorded as `not configurable` |
| `openai_compatible` | A remote endpoint is not ours to configure | Not ours to configure | Not ours to configure; recorded as `not configurable` |

### The prefix cache is off by default

A load test sends the same prompt from every virtual user. A server that keeps
the key/value cache of a prompt it has already seen answers the later requests
without recomputing it, which makes time to first token and throughput look far
better than a real workload would. So `ENABLE_PREFIX_CACHE` defaults to `false`
and every launcher turns its cache off with the flag in the table. Two things
are worth knowing:

- **It is recorded, not assumed.** Each result stores `prefix_cache` as
  `disabled`, `enabled`, `minimized (1 entry; cannot be fully disabled)` (mlx-lm)
  or `not configurable (no flag documented)` (`freetoken-metal`, `magnitude`,
  `ollama`, `ollama-docker`, `openai_compatible`).
  Results with different values are separate rows, and a `not configurable` row
  must not be compared against a `disabled` one as if they were the same test.
- **Some servers cannot be switched.** `magnitude` and `freetoken-metal` document no
  flag, mlx-lm keeps one entry at minimum, Ollama (which reuses the cached
  prefix of a conversation slot) has no setting either, and a remote endpoint is
  not started by this tool at all. Treat their numbers as an upper bound on how
  well a repeated prompt performs.

The tests of this repository assert the default: every launcher that has a cache
switch carries its off flag, every one that has none is recorded as
`not configurable`, and no managed runtime is ever recorded with its cache
`enabled` in a load test.

`huggingface` runs inside the harness and is not affected by these variables.

### What an experiment may not change in a load test

`extra_args` are appended to the server command last, so a flag there would win
over everything the launcher set. When the experiment has a `load_testing`
section, an `extra_args` entry that would compromise the measurement is
**refused** when the experiment is created (also when it comes from a `${VAR}`):

- re-enabling a prompt or prefix cache (`--enable-prefix-caching`,
  `--prompt-cache-size`, `--cache-reuse`, `--ssd-cache-dir`, `-cram`, ...),
- speculative decoding and prompt lookup (`--speculative-config`,
  `--draft-model`, `--ngram-prompt-lookup-max`, `--lookup-cache-static`, ...),
- pinning concurrency or context against `MAX_CONCURRENT_USERS` /
  `MAX_CONTEXT_LENGTH` (`--max-num-seqs`, `--parallel`, `--ctx-size`,
  `--max-model-len`, ...), and
- setting the memory cap behind the back of `MAX_MEMORY`
  (`--gpu-memory-utilization`, `--memory-guard-gb`, ...).

The list is the one in `LOAD_TEST_FORBIDDEN_FLAGS`
([`serving.py`](../infrastructure/serving.py)); `--max_model_len` is treated as
`--max-model-len`, since argparse-based servers accept both. The checks are made
when the experiment is created **and again when it runs**, because the
environment they read (`ENABLE_PREFIX_CACHE`, a `${VAR}` inside `extra_args`)
can change in between; a run that would break them fails its jobs with the
reason. The list can only name the flags that are known: abbreviations such as
`--enable-prefix-cach`, config files and `VLLM_*` / `LLAMA_ARG_*` environment
variables are not caught, so the recorded `prefix_cache` and `memory_limit`
values remain the thing to check. KV-cache
*quantization* flags are allowed: they change how much memory the cache takes,
not whether a repeated prompt is answered from it.

The effective values are stored with every result and appear in the
**Metadata** column of the load-testing table as `max_concurrent_users`,
`max_context_length`, `prefix_cache` and `memory_limit`, so a queued, cache-assisted or capped run
is never mistaken for a clean one. Results with different values are shown as separate rows. A setting a
server cannot be given is stored as "not configurable", never as a
value that was not applied.

## Memory limit

`MAX_MEMORY` (or the `memory_limit` option of a provider) caps the memory a
launched server may use, with one argument for every launcher: a number of GB
(`16`, `16GB`) or a percentage of the device (`50%`). It makes providers
comparable on the same budget and lets a big machine simulate a smaller one.
Unset, every server uses whatever it needs.

What "the device" is depends on what the runtime allocates: GPU runtimes are
capped against GPU memory, CPU and unified-memory runtimes against RAM. For the Docker
launchers a percentage is a share of the memory the Docker engine has (on a Mac, its VM's), not of
the host's, and a GB value above it is refused.

| Launcher | How the cap is applied | Capped |
| --- | --- | --- |
| `vllm`, `vllm-docker` | `--gpu-memory-utilization` = the share of the GPU's memory (`nvidia-smi`) | GPU memory |
| `vllm_mlx` | `--gpu-memory-utilization` = the share of the unified memory | Metal allocation |
| `omlx` | `--memory-guard-gb`, oMLX's own process ceiling | Process memory |
| `llamacpp-docker`, `ollama-docker` | `docker --memory` and `--memory-swap` set to the same value, a hard cap without swap | Container RAM |
| `llamacpp` | `llama-server` has no memory limit flag (`llamacpp-docker` enforces one) | Not capped |
| `ollama` | `ollama serve` has no memory limit setting (`ollama-docker` enforces one) | Not capped |
| `mlx_lm` | `mlx_lm.server` does not expose MLX's memory limit | Not capped |
| `freetoken`, `freetoken-metal` | `ft` / `ftm` document no memory limit flag | Not capped |
| `freetoken-docker` | Same, and Docker's `--memory` would only cap host RAM, not the GPU's | Not capped |
| `magnitude` | It manages its own memory and has no limit flag | Not capped |
| `openai_compatible` | A remote endpoint's memory cannot be capped from here | Not capped |
| `huggingface` | Runs inside the harness process, which is not a server to cap | Not capped |

A launcher that **cannot** be capped is not silently run as if it had been: the
limit is ignored with a warning that says why (in the CLI `validate` output, in
the API response and dashboard, and in the log), and its results record
`memory_limit: not configurable: <reason> (ignored)`. Such a row ran without a
cap, so it is not comparable with the capped ones. A value that cannot be
satisfied (more GB than the device has, a share too small to round to anything,
or a percentage of a device whose size is unknown) fails the provider with that
explanation instead of starting. `MAX_MEMORY=50` means 50 GB, not 50%: on a 36 GB
machine it is refused instead of being recorded as a cap that caps nothing. Every
result of a launched server records the applied cap, or `none`, in its metadata;
`openai_compatible` results carry no `memory_limit` entry (the warning is the only trace).

For `vllm` and `vllm-docker` the cap replaces the `gpu_memory_utilization` option: setting
`memory_limit` next to it is rejected, and `MAX_MEMORY` from the environment
overrides it with a warning; the `llamacpp-docker` and `ollama-docker` caps are Docker flags
placed before the image name, so `extra_args` (which come after it) cannot override them, and the
runtimes' own memory flags are refused in load tests (see above).

Two ideas this does not implement: a software watchdog that kills a server which
exceeds a cap it cannot enforce, and a unique nonce in every request prompt to
defeat caches that have no switch (Ollama, Magnitude, FreeToken-metal).

## RAM and VRAM columns

The memory columns of the dashboard table show **gigabytes**, not percentages
(1 GB = 2^30 bytes, the same unit as `MAX_MEMORY`), each with a `+` expander for
peak, p95 and delta (final minus initial usage):

- **RAM** is the memory of the server's own processes (or its container).
- **VRAM** is the memory the server holds on a dedicated GPU (NVIDIA). It is a
  separate column only when at least one result has a value; with no dedicated
  GPU (a Mac, a CPU-only run) the column is not shown.
- On unified-memory systems (macOS natively; any other host whose provider sets
  `memory_type: unified`, for example a DGX Spark) RAM and GPU memory are the same
  pool, so there is one column whose header reads **RAM GPU** (the two words
  stacked). If a table mixes unified and non-unified results, the header stays *RAM*
  and each unified value is marked *(RAM+GPU)*.

The result JSON stores these in **bytes**: `memory_{mean,peak,p95,delta}_bytes` and
`gpu_memory_{mean,peak,p95,delta}_bytes`, plus `memory_type` (`Unified`, `Separate` or
`Unknown`), `memory_source`, `memory_samples` and `memory_interval_seconds` (0.25). On macOS
RAM is the process-tree physical footprint, on Linux the summed RSS (a container: `docker top`).

## CPU and GPU consumption

Besides memory, every concurrency level records how much CPU and GPU the server
used, so the groups of users can be compared, not just the totals.

- `cpu_mean_percent`, `cpu_peak_percent`, `cpu_p95_percent` (and `cpu_source`):
  CPU of the model server's own processes (the launched process tree, or the
  container's processes), as a percentage of one core: 100% is one core fully
  busy and 400% is four. The mean is the CPU time used divided by the time that
  passed during that level, computed from the growth of the processes' CPU-time
  counters (macOS `proc_pid_rusage`, Linux `/proc/<pid>/stat`, Docker
  `docker top`). Peak and p95 are taken over windows of at least one second
  rather than single 0.25 s samples, which mostly show sampling jitter; for
  Docker, whose process list only counts whole seconds, the window is three
  seconds. A process that starts during the level counts all the CPU it used, and
  one that exits before the next sample is not counted. A level shorter than one
  window (a tiny model answering in a second) has a single window, so its peak
  and p95 equal its mean; raise `requests_per_user` to see them differ.
- `gpu_utilization_mean_percent`, `gpu_utilization_peak_percent`,
  `gpu_utilization_p95_percent` (and `gpu_utilization_source`): how busy the GPU
  was, 0-100%. It is a **device** reading (Apple `ioreg` *Device Utilization*,
  NVIDIA `nvidia-smi`): neither attributes load to a process, so anything else
  using the GPU counts too. It is reported only when the server can be what
  loads it: always for native servers on a Mac; elsewhere only when the server
  holds NVIDIA memory; never for Docker on a Mac, because the Linux VM that
  runs Docker there cannot reach the Metal GPU. Otherwise it is empty (`N/A`).

The dashboard does not display CPU and GPU load; they are only recorded in the results.

## The dashboard table

The table has one row per concurrency level, grouped by model, then by provider run (same model, provider,
mode and metadata); a thicker line separates provider runs and a double line separates models. Columns:
*Concurrent users*, *TTFT (reasoning)* p50, *TTFT (perceived)* p50, *Perceived tok/s*,
*E2E tok/s*, *Latency avg*, memory and *Errors* (failed/total). Columns with a `+` show their main
figure and reveal more when clicked: *Perceived tok/s* adds *Aggregated perceived tok/s*, *Latency avg* adds p95, and
each memory group (average) adds peak and p95. A unified-memory machine (any Mac, an NVIDIA Spark) gets one *RAM GPU* group; a
machine with a dedicated GPU gets *RAM* and *VRAM*, and each row fills only the groups of its own machine.
*TTFT (reasoning)* is left empty when it equals the perceived TTFT (no reasoning). A column whose values
are all empty is not shown, and neither is its entry in the metric help. A trailing `*` on a throughput
means the token count was estimated. The Metadata column also lists the host's `ram_gb`, `cpu`,
`cpu_count` and `gpu` (the machine's totals, not the server's); rows that differ in any metadata value
are separate groups.

*Export to Excel* downloads `load_testing_results.xlsx` with the same grouping (merged model, provider and
metadata cells; a double line between models, a thick one between providers), one row per concurrency
level, numeric values with the unit in the header (ms, tok/s, GB), and every `+` column always expanded
(aggregated perceived tok/s, latency p95, memory peak and p95).

## How requests are made

The runner uses a `ThreadPoolExecutor` with `max_workers=concurrent_users`.
It submits `total requests` streaming tasks and releases them through a shared
start gate so that the initial requests begin as close together as practical.
The executor limits the number of active requests to the configured concurrency
level; additional requests wait for a worker to become available.

Each text task sends an HTTP `POST` request to the provider's
`/chat/completions` endpoint with a payload equivalent to:

```json
{
  "model": "model-name",
  "messages": [{"role": "user", "content": "prompt"}],
  "max_tokens": 128,
  "temperature": 0,
  "top_p": 1,
  "stream": true,
  "stream_options": {"include_usage": true}
}
```

`max_tokens` and `temperature` follow the override rule above (defaults 128 and 0); `top_p` defaults
to 1, and `top_p`, `seed`, `frequency_penalty` and `presence_penalty` from `generation` are sent when set.

The response is consumed as Server-Sent Events. Content from each streamed
delta is accumulated until `[DONE]`. If the provider reports
`completion_tokens`, that usage value is used. Otherwise, output tokens are
estimated as the number of whitespace-separated words of the streamed reasoning plus answer text,
and the result is marked with `tokens_estimated: true`. Vision modes use the same metrics, with an
OpenAI-compatible text and `image_url` content array.

## Per-request measurements

For each successful request, the runner records:

- **TTFT (time to first token):** time from sending the request until the first
  token arrives, including provider queueing and prompt-processing time. Two
  values are kept: the *reasoning* TTFT, for the first non-empty reasoning or
  content delta, and the *perceived* TTFT, for the first non-empty content
  delta, which is when the user starts seeing the answer. A request that only
  produced reasoning (for example because `max_tokens` ran out while thinking)
  has a reasoning TTFT but no perceived one.
- **Latency:** time from sending the request until the stream finishes. It
  includes TTFT, queueing, and generation.
- **Output tokens:** reported completion tokens, or the fallback estimate.
- **Output speed:** output tokens divided by the time from the first generated
  token until the stream finishes. It does not include TTFT. Reasoning tokens
  count as output, so the clock starts at the first reasoning token when the
  server streams it separately.

Requests that raise an HTTP, JSON, or value error are recorded as failed. They
contribute to the request and error counts, but not to successful-request
latency, TTFT, or speed aggregates.

## Aggregated metrics

The runner produces the following summary for each model/provider/mode/concurrency
level:

- `requests`: total requests submitted for the level.
- `successful_requests` and `failed_requests`: request outcome counts.
- `error_rate`: `failed_requests / requests`.
- `tokens_estimated`: `true` when any successful request lacked `completion_tokens` usage.
- `errors`: the first five error messages of the level (not deduplicated); for an incompatible
  vision run, `["Incompatible: <reason>"]` and null numeric metrics.
- `wall_time_seconds`: time from starting the burst measurement until all
  submitted tasks have completed.
- `ttft_mean_seconds`, `ttft_p50_seconds` and `ttft_p95_seconds`: mean, median
  and 95th percentile of the **perceived** TTFT, the time to the first visible
  answer token (`delta.content`). Shown as *TTFT (perceived)*.
- `ttft_reasoning_mean_seconds`, `ttft_reasoning_p50_seconds` and
  `ttft_reasoning_p95_seconds`: the same statistics for the time to the first
  generated token of any kind, including reasoning streamed in
  `delta.reasoning_content` or `delta.reasoning`. Shown as *TTFT (reasoning)*.
  Results stored before this metric existed do not have it.
- `reasoning_separated`: whether any request streamed reasoning separately from
  the answer. When it is `false` both TTFTs are equal, either because the model
  does not reason or because the reasoning arrives inside `content` (for example
  with llama.cpp `--reasoning-format none`).
- `latency_mean_seconds`, `latency_p50_seconds`, and `latency_p95_seconds`:
  mean, median, and 95th percentile of successful-request total latencies.
- `output_tokens`: sum of output tokens from successful requests.
- `output_tokens_per_second`: `output_tokens / wall_time_seconds`. This is the
  aggregate output throughput of the entire burst. Wall time includes waiting,
  TTFT, and generation, but individual TTFT values are not summed because
  requests may overlap or wait while another request is generating.
- `perceived_tokens_per_second_mean`: arithmetic mean of each successful
  request's output speed, measured from its first generated token (reasoning
  included) to the end of the stream.
- `perceived_tokens_per_second_p50`: median of those per-request speeds.
- `perceived_tokens_per_second_aggregate`: the output tokens of all successful
  requests divided by the window from the earliest first generated token to the
  latest end of stream. The wait before generation starts (queueing and prompt
  processing up to the first token) is left out. With users generating in
  parallel it approaches users × the per-request speed; with a server that
  queues them it stays near one request's speed. `null` when no request
  generated tokens; results stored before this metric existed do not have it.

The aggregate throughput and perceived speed answer different questions:

```text
aggregate output tok/s = all successful output tokens / total burst time
perceived tok/s        = mean(tokens per request / that request's generation time)
```

Increasing concurrency can therefore raise TTFT and total latency while leaving
aggregate throughput nearly unchanged if the provider remains continuously busy
and its total serving capacity is saturated. A stable throughput does not mean
that the user experience is unchanged; the additional waiting is visible in
TTFT and latency.

## Interpretation and limitations

Results should be compared across concurrency levels using TTFT (the table shows the p50; the p95
is in the stored result and on the model page), latency p95, error rate, aggregate output
throughput, and perceived speed together.
The test is not a sustained load generator and does not model ramp-up, request
arrival rates, long-running sessions, or a fixed total request count. Very high
values of `concurrent_users` can also be limited by client threads, operating
system file descriptors, HTTP connections, provider queues, memory, or request
timeouts.

With the default persistence, results are stored as JSON under `results/load_testing/`, with one file per
model. Benchmark results use the separate `results/benchmarks/` directory. With
`BENCHLAB_PERSISTENCE=sqlite`, both result types and experiment state are stored
in `results/benchlab.db` (or `BENCHLAB_SQLITE_PATH`).

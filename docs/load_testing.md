
# Load testing

**Load testing** measures how an OpenAI-compatible streaming chat endpoint behaves
when several requests are active at the same time. It is a burst test: it
compares configured concurrency levels, rather than simulating a sustained
production traffic pattern.

## Configuration

The `load_testing` section creates one job for every model, named mode, and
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

Three environment variables, read by the backend (and passed to `docker compose`
from `.env`), configure every managed provider the same way. Set them before
starting the backend:

| Variable | Default | Effect |
| --- | --- | --- |
| `MAX_CONCURRENT_USERS` | unset | Requests the server decodes at once. Set it to at least the highest `concurrent_users` value; otherwise the runtime's own default applies and the extra users queue. When set it overrides `max_running_requests`. |
| `MAX_CONTEXT_LENGTH` | unset | Tokens (prompt plus output) each user can use. Unset leaves each runtime's own default; servers that size the KV cache from free memory (llama.cpp with `--fit`, FreeToken) then serve users in batches if they do not all fit, which is what the test measures. Pin it to make that limit explicit. It overrides `context_length` and `max_seq_len_override`. |
| `ENABLE_PREFIX_CACHE` | `false` | Every user sends the same prompt, so a prefix cache would let nearly all requests skip prefill. It is off unless set to `true`. |

| Provider | `MAX_CONCURRENT_USERS` | `MAX_CONTEXT_LENGTH` | Prefix cache disabled with |
| --- | --- | --- | --- |
| `llamacpp`, `metal-llamacpp` | `-np N -kvu` | `--ctx-size` = context × `N`, so each user keeps its context | `--no-cache-prompt -cram 0` |
| `vllm` | `--max-num-seqs N` | `--max-model-len` | `--no-enable-prefix-caching` |
| `freetoken` | `--max-running-requests N` | `--max-seq-len-override` | `--cache-type naive` |
| `freetoken-metal` | `--max-running-requests N` | `--num-token` = context × `N` | No flag is documented, so it cannot be controlled |
| `vllm_mlx` | `--continuous-batching` and `N` for `--max-num-seqs`, `--prefill-batch-size`, `--completion-batch-size` | None: `--max-kv-size` silently evicts the start of long prompts, so it is not used | `--disable-prefix-cache` |
| `mlx_lm` | `--decode-concurrency N` | None | `--prompt-cache-size 1`; it cannot be fully disabled, so prefill may be optimistic |

`ollama`, `openai_compatible` and `huggingface` are not affected. Flags in
`extra_args` are appended last and still win. `ENABLE_PREFIX_CACHE=true` passes
the enabling flag where one exists, and leaves the runtime default otherwise
(hybrid models may need the cache, for example vLLM with `--mamba-cache-mode
align`; pass such flags through `extra_args`).

The effective values are stored with every result and appear in the
**Metadata** column of the load-testing table as `max_concurrent_users`,
`max_context_length` and `prefix_cache`, so a queued or cache-assisted run is never mistaken for a
clean one. Results with different values are shown as separate rows.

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
  "stream": true,
  "stream_options": {"include_usage": true}
}
```

The response is consumed as Server-Sent Events. Content from each streamed
delta is accumulated until `[DONE]`. If the provider reports
`completion_tokens`, that usage value is used. Otherwise, output tokens are
estimated with `len(text.split())`, and the result is marked with
`tokens_estimated: true`. Vision modes use the same metrics, with an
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

The runner produces the following summary for each model/provider/concurrency
level:

- `requests`: total requests submitted for the level.
- `successful_requests` and `failed_requests`: request outcome counts.
- `error_rate`: `failed_requests / requests`.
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

Results should be compared across concurrency levels using TTFT p95, latency
p95, error rate, aggregate output throughput, and perceived speed together.
The test is not a sustained load generator and does not model ramp-up, request
arrival rates, long-running sessions, or a fixed total request count. Very high
values of `concurrent_users` can also be limited by client threads, operating
system file descriptors, HTTP connections, provider queues, memory, or request
timeouts.

With the default backend, results are stored as JSON under `results/load_testing/`, with one file per
model. Benchmark results use the separate `results/benchmarks/` directory. With
`BENCHLAB_PERSISTENCE=sqlite`, both result types and experiment state are stored
in `results/benchlab.db` (or `BENCHLAB_SQLITE_PATH`).

# Providers and experiment definitions

An experiment selects one or more providers, model identifiers, benchmark tasks, and execution settings. Each provider/model/task combination becomes a job.

Start from [`infrastructure/templates/experiment_template.yaml`](https://github.com/TuronLab/llm-bench/blob/main/infrastructure/templates/experiment_template.yaml).

## Shared model storage and preparation

The default shared directory is `models/` in the project. Hugging Face files
are cached under `models/huggingface/hub`, while managed Ollama uses
`models/ollama`. The API prepares Hugging Face model IDs and pulls managed
Ollama models before scheduling experiment jobs. A failed download fails the
affected model's jobs while other models can continue. Managed Ollama models
are also warmed up before each job so their initial load is outside the test.

Hugging Face, vLLM, managed FreeToken and the local macOS agent (mlx-lm, vllm-mlx
and FreeToken-metal) can reuse the same Hugging Face cache. A cache entry is reusable only when the repository, revision
and files are compatible. MLX weights, GGUF files, and Ollama's model store are
different formats; they cannot be substituted for one another automatically.
llama.cpp providers require a local GGUF path. External APIs, external Ollama,
remote MLX agents and custom provider caches manage their own model preparation.

Preparation selects safetensors when available, otherwise PyTorch weights;
other file formats and unusual layouts may require `options.prepare_model: false`
and provider-specific configuration. Hugging Face repository metadata
is checked online before preparing a model. Use `HF_TOKEN` for gated models.
For a custom directory, set `BENCHLAB_HOST_MODELS_DIR` to the same absolute
host path for Docker Compose and the macOS agent. Existing caches are not
migrated automatically; move or configure them explicitly if needed. Existing
`host_models_dir` and `models_volume` provider options, and the agent's
`BENCHLAB_MLX_MODELS_DIR`, `HF_HOME` or `HF_HUB_CACHE` settings, continue to
select their own caches. When a custom cache or remote agent is not shared with
the backend, the provider handles its own downloads and readiness timeout.

## Comparing quantized and unquantized candidates

Use identifiers that make the variant unambiguous and run the same tasks with the same harness arguments. For example, an Ollama comparison might use tags such as `model:7b-q4_K_M` and `model:3b-fp16` if those are the exact locally available variants. The labels are illustrative: use the tags your registry actually exposes.

The `providers` field is always a list, even when the experiment uses only one provider. The framework repeats the experiment matrix for every provider in that list. For vLLM and llama.cpp, a provider instance serves one model, so the framework starts it separately for each entry in `models`. Use a precise Hugging Face model/revision for vLLM; for llama.cpp, each item in `models` should be the precise GGUF file path (it becomes that instance's `model_path`).

```yaml
name: model-size-vs-quantization
description: "Same tasks and few-shot settings for a local Ollama comparison."

providers:
  - type: ollama
    options:
      manage: true
      gpus: false  # opt in only on a host with NVIDIA Container Toolkit
      pull_models:
        - example-large:Q4_K_M
        - example-small:fp16

models:
  - example-large:Q4_K_M
  - example-small:fp16

# Ollama uses a chat-completion endpoint. Choose generation tasks: multiple-choice
# tasks such as arc_easy require token log-likelihoods, which chat endpoints lack.
benchmarks: [gsm8k, truthfulqa_gen]
execution:
  mode: sequential
  workers: 1
extra_harness_args:
  num_fewshot: 5
```

Remove `limit` for a final score. Use a small `limit` only for a smoke test, and do not compare a limited run with a full run.

## Provider options

### vLLM

`model` is required and selects the model that the vLLM process serves. Other useful options are `tensor_parallel_size`, `gpu_memory_utilization`, `dtype`, `gpus`, `hf_token`, and `host_models_dir`. See [`vllm.yaml`](https://github.com/TuronLab/llm-bench/blob/main/infrastructure/configs/providers/vllm.yaml).

### FreeToken

For Apple Silicon, see [FreeToken-metal](#freetoken-metal). On Linux x86_64 with an NVIDIA GPU, driver r580+ and NVIDIA Container Toolkit,
the backend builds the FreeToken image on first use and starts one container per
model. Downloaded Hugging Face models are kept in a Docker volume. Set
`host_models_dir` to use a host cache, or provide an absolute host path in
`models` for local checkpoints. Set `manage: false` and `host` to use an
existing server, or `runtime: native` to run an installed `ft` process where
the backend runs. See [`freetoken.yaml`](../infrastructure/configs/providers/freetoken.yaml).

```yaml
providers:
  - type: freetoken
    options:
      gpu: "0"
models:
  - Qwen/Qwen3.5-35B-A3B
  - Qwen/Qwen3-VL-8B-Instruct
benchmarks: [gsm8k]
```

After editing the YAML, rebuild the backend with `docker compose up -d --build
backend frontend` and run the experiment with `docker compose run --rm cli
experiment run <experiment.yaml>`.

### MLX on Apple Silicon

The native agent launches and stops `mlx-lm`, `vllm-mlx`, a Metal-enabled
`llama-server`, or [FreeToken-metal](https://github.com/FlashML-org/FreeToken-metal)
(`ftm`) for each model. On an Apple Silicon Mac, create a separate
environment and install the MLX runtimes you need (vllm-mlx also installs a
compatible mlx-lm):

```bash
uv venv .mlx-venv --python 3.12
uv pip install --python .mlx-venv/bin/python vllm-mlx  # or mlx-lm alone
export BENCHLAB_MLX_AGENT_TOKEN="$(openssl rand -hex 32)"
# Optional: choose the host directory for downloaded Hugging Face models.
# The default cache is "$PWD/models/huggingface/hub".
# export BENCHLAB_HOST_MODELS_DIR="/absolute/path/to/models"
PATH="$PWD/.mlx-venv/bin:$PATH" .mlx-venv/bin/python -m infrastructure.mlx_agent
```

Keep the agent running. In another terminal, export the same token, then start
or recreate the backend and run an experiment:

```bash
export BENCHLAB_MLX_AGENT_TOKEN='<same token>'
docker compose up -d --build backend frontend
docker compose run --rm cli experiment run experiments/examples/mlx.yaml
```

Use `type: mlx_lm` or `type: vllm_mlx` with MLX-format Hugging Face IDs or
absolute paths on the Mac. The default agent address is
`http://host.docker.internal:8877` from Docker Desktop and `http://127.0.0.1:8877`
from a native backend; override it with `options.agent_url` if needed. Optional
`options.extra_args` are passed to the chosen server. Set `vision_models` for
known vision-capable vllm-mlx models when the server does not advertise image
support; mlx-lm should be used for text models. See
[`mlx.yaml`](../experiments/examples/mlx.yaml).
`BENCHLAB_MLX_MODELS_DIR` overrides the agent's Hugging Face hub cache. When
set, it must point to the shared `huggingface/hub` directory for pre-downloads
to be reused. Local model paths are unchanged.

For `metal-llamacpp`, install a Metal-enabled llama.cpp on the Mac (for example,
`brew install llama.cpp`) and ensure `llama-server` is in the agent's `PATH`.

#### How the macOS infrastructure works

Docker Desktop containers cannot reach the Mac GPU, so the backend never runs
these models itself. The native agent (`infrastructure/mlx_agent.py`) is the
only process that does:

1. The backend's `MLXProvider` sends `POST /servers` (bearer token
   `BENCHLAB_MLX_AGENT_TOKEN`) with the runtime, model and options.
2. The agent finds a free local port, starts the runtime bound to `127.0.0.1`
   in its own process group, and returns a server id plus host resources and
   the runtime version.
3. The provider polls `/servers/<id>` until the process is alive and the server
   answers `/v1/models`, then sends a one-token chat request so lazy model
   loading happens outside any timed test.
4. Benchmarks and load tests talk to `/servers/<id>/v1/...` on the agent, which
   streams requests to the model server. The agent strips the bearer token
   before forwarding.
5. `/servers/<id>/memory` reports the macOS physical footprint of the server's
   process group (unified memory), and `DELETE /servers/<id>` terminates the
   group. One server runs per model, so each model is loaded and stopped in turn.

#### FreeToken-metal

`type: freetoken-metal` runs `ftm serve`, the Apple Silicon port of FreeToken
built on MLX and Metal. It needs macOS 15 or later, and Python 3.11 to 3.13.
Install it so that `ftm` is in the agent's `PATH`, for example in the
agent's environment or as a tool:

```bash
uv pip install --python .mlx-venv/bin/python freetoken-metal
# or: uv tool install --python 3.13 freetoken-metal   (links ftm into ~/.local/bin)
```

If it conflicts with the MLX packages installed in the agent's environment, put
FreeToken-metal in its own environment and add that environment's `bin`
directory to the agent's `PATH`.

`model` selects an MLX-format checkpoint (see its
[supported models](https://github.com/FlashML-org/FreeToken-metal/blob/main/docs/models.md)):

- an absolute path to a checkpoint directory on the Mac. `ftm` only serves local
  directories; GGUF is not supported.
- or a Hugging Face ID such as `mlx-community/Qwen3.6-35B-A3B-4bit`. The API
  downloads it into the shared cache before the experiment starts, and the agent
  resolves it to the cached snapshot (`refs/main`, else the newest). If the
  agent uses a different cache or runs remotely, download the model there first
  or use a directory; a missing model fails with a clear error and `ftm` never
  downloads it itself.

Options (all optional):

| Option | Effect |
| --- | --- |
| `max_running_requests` | Requests decoded together (`--max-running-requests`). `ftm` defaults to **1**, so extra concurrent users only queue. Set it to at least the highest `load_testing.concurrent_users` value, or set `MAX_CONCURRENT_USERS` (which overrides it; see [load testing](load_testing.md#server-concurrency-and-prefix-cache)). |
| `context_length` | KV cache capacity in tokens (`--num-token`). Defaults to what memory holds. |
| `extra_args` | Other `ftm serve` flags, such as `--moe-strategy offload`, `--memory-ratio` or `--text-model-only`. |
| `vision_models` | Model IDs to treat as vision-capable for image load tests, if `/v1/models` does not advertise it. |
| `agent_url`, `ready_timeout_seconds` | As for the other agent runtimes. |

`--host`, `--port`, `--model`, `--model-path`, `--served-model-name` and
`--api-key` are managed by the agent and rejected in `extra_args`. Authentication
is handled by the agent's token, and `FTMETAL_API_KEY` is removed from the
server's environment. For MoE models larger than memory, `ftm` reads experts
from the SSD, so keep the checkpoint on the internal disk. If you run `ftm pack`
to speed this up, do it on a checkpoint directory, not inside the Hugging Face cache.

```yaml
providers:
  - type: freetoken-metal
    options:
      max_running_requests: 2
models:
  - mlx-community/Qwen3.6-35B-A3B-4bit
```

See [`freetoken-metal.yaml`](../experiments/examples/freetoken-metal.yaml).
This runtime is separate from `type: freetoken`, which requires Linux, NVIDIA and
Docker. Result metadata records the runtime version reported by `ftm --version`.
The agent itself uses only the Python standard library, so MLX packages are not
required for this provider. Export the token as shown above and run
`python3 -m infrastructure.mlx_agent` from the project root. Then use an
absolute path to a local GGUF file for each model:

```yaml
providers:
  - type: metal-llamacpp
    options:
      context_length: 4096
      gpu_layers: 999  # offload all available layers to Metal
      # threads: 4
      # extra_args: ["--flash-attn", "on"]
models:
  - /absolute/path/on/mac/model.gguf
benchmarks: [gsm8k]
extra_harness_args:
  apply_chat_template: true
```

See [`metal-llamacpp.yaml`](../experiments/examples/metal-llamacpp.yaml) for a
load-test example. The path is resolved on the Mac, not inside Docker. Use
`options.agent_url` to override the agent address and `options.extra_args` to
pass additional `llama-server` flags. To check GPU offloading in server logs,
temporarily add `--verbose` to `extra_args`; a CPU-only build cannot use Metal.
The existing `llamacpp` provider continues to run in Docker and normally uses
only the CPU on macOS.

The agent listens on the host network and requires the shared token; use it only
on a trusted network. Traffic is HTTP, and passes through the agent, adding some
overhead to latency measurements. Models are warmed up before measurement. The
agent must remain running throughout an experiment. Press Ctrl+C to stop it and
its managed servers. If the backend stops unexpectedly, stop the agent to clean
up any remaining servers. GPU and KV-cache details are not necessarily exposed by
these servers; unavailable metrics must not be interpreted as zero.

### Ollama

With `manage: true` (the default), the framework creates an Ollama container. `pull_models` lists the tags to pull after it is ready, and `models_volume` can preserve downloads between runs. With `manage: false`, it connects to `host` and `port` instead and never starts or stops Ollama. See [`ollama.yaml`](https://github.com/TuronLab/llm-bench/blob/main/infrastructure/configs/providers/ollama.yaml).

#### macOS / Apple Silicon

Apple GPUs are exposed through Metal rather than CUDA. To use Metal, install
and run Ollama directly on macOS; an Ollama container launched by Docker
Desktop is normally CPU-only. Keep the benchmark backend in Docker if desired,
but set Ollama to external mode and use Docker Desktop's host name:

```yaml
providers:
  - type: ollama
    options:
      manage: false
      host: host.docker.internal
      port: 11434
```

When the backend runs natively on macOS, use `host: localhost` instead. Do not
set `gpus: true` for this setup: that option requests NVIDIA devices and is not
the mechanism used by Apple Metal.

### llama.cpp

`model_path` is required and points to a GGUF file. `context_length`, `gpu_layers`, and `threads` control the server. It runs one model per process. See [`llamacpp.yaml`](https://github.com/TuronLab/llm-bench/blob/main/infrastructure/configs/providers/llamacpp.yaml).

### OpenAI-compatible API

Set `endpoint`, `api_key` when required, and a fallback `model` name. This provider is unmanaged: it only connects to an already-running service. See [`openai_compatible.yaml`](https://github.com/TuronLab/llm-bench/blob/main/infrastructure/configs/providers/openai_compatible.yaml).

<details>
<summary>Using LiteLLM as a compatibility proxy</summary>

If the model-serving system does not expose an OpenAI-compatible API, you can
place [LiteLLM](https://docs.litellm.ai/) in front of it. LiteLLM's Proxy Server
translates OpenAI-format requests to the configured upstream provider and
exposes a common chat-completions endpoint. This lets `llm-bench` use the same
`openai_compatible` provider for benchmarks and load tests, including streaming
load tests when the proxy and upstream support streaming.

Start LiteLLM separately and configure its upstream model in a LiteLLM config.
Then point the experiment at the proxy rather than directly at the model server:

```yaml
providers:
  - type: openai_compatible
    name: litellm
    options:
      endpoint: http://host.docker.internal:4000/v1
      api_key: anything
      model: my-model
    supports_concurrency: true
    keep_alive: true
```

The `model` value must match the model name exposed by LiteLLM's proxy. Keep
provider-specific credentials in environment variables or a secret store, and
do not commit them to the experiment YAML. When `llm-bench` runs in Docker and
LiteLLM runs on the host, use `host.docker.internal`; use `localhost` when both
processes run in the same network namespace. LiteLLM is external to
`llm-bench`, so the framework does not start or stop it.

</details>

### Hugging Face (local Transformers)

The `huggingface` provider loads a model from Hugging Face through
`lm-evaluation-harness`'s native `hf` backend. It does not start a server or
container, and downloads model weights to the local Hugging Face cache.

```yaml
providers:
  - type: huggingface
    options:
      model: google/gemma-3-1b-it
      device: mps       # cpu, mps (Apple Silicon), or cuda
      dtype: auto
```

Use `device: mps` when the backend runs natively on an Apple Silicon Mac. A
backend running in Docker cannot access Apple's Metal GPU, so use `cpu` there.

## Execution settings

`execution` controls how the jobs created from the model/benchmark matrix are scheduled:

```yaml
execution:
  mode: sequential   # sequential (default) or parallel
  workers: 1         # maximum number of jobs in parallel mode
```

If there are two providers, two models, and two benchmarks, the experiment creates eight jobs. With
`sequential`, they run one after another. With `parallel`, at most `workers` jobs
can be submitted at once. The provider still acts as a concurrency gate:
providers are serialized unless `providers[].supports_concurrency: true` is set.
Only enable that flag for a server that can safely handle simultaneous requests;
it is normally false for local Ollama, vLLM, and llama.cpp instances. `workers`
must be at least 1 and has no effect in sequential mode.

`keep_alive` and `supports_concurrency` belong under each item in `providers`, not under
`execution`. `keep_alive: true` leaves a managed provider running after the
experiment; it does not change the number of jobs running concurrently.

## `extra_harness_args`

`extra_harness_args` is an escape hatch for options belonging to
[`lm-evaluation-harness`](https://github.com/EleutherAI/lm-evaluation-harness),
not to this framework. The project currently pins `lm-eval==0.4.5`; the
authoritative options for that installed version are shown by `lm_eval --help`
and in the harness' [`simple_evaluate`/CLI argument definitions](https://github.com/EleutherAI/lm-evaluation-harness/tree/v0.4.5/lm_eval). The
available benchmark names are separate: use `benchmarks list` as described in
the [benchmark documentation](../benchmarks/).

Keys in this mapping become `lm_eval` flags by prefixing them with `--`.
Values are passed as strings. Boolean `true` adds the flag and boolean `false`
omits it; this means negated flags are not represented automatically. The
framework always supplies its own `--model`, `--model_args`, `--tasks`,
`--output_path`, and `--log_samples` values, so do not repeat those keys here.

`apply_chat_template: true` tells `lm-evaluation-harness` to format prompts
using the model's chat template. It is useful for chat or instruction-tuned
models when the task should be evaluated as a conversation. It is not required
merely because the provider exposes an OpenAI-compatible chat endpoint. Use it
only when the model has a suitable chat template and the serving stack supports
the resulting format; otherwise, leave it unset or set it to `false`.

Typical examples:

```yaml
extra_harness_args:
  limit: 50             # smoke test: evaluate only 50 examples
  num_fewshot: 5       # number of demonstrations (when the task supports it)
  batch_size: 1        # requests per inference batch; lower it if memory is tight
  apply_chat_template: true  # use the model's chat template for chat/instruction models
```

For a normal final comparison, remove `limit` (or use the same value for every
candidate). Other harness options such as `seed`, `gen_kw`, `include_path`,
and `trust_remote_code` may be useful depending on the task and provider, but
must be checked against the installed harness version and task requirements.

## LoadTesting tests

An experiment can also measure streamed chat-completion performance while the
number of simultaneous virtual users increases. Add a `load_testing` section;
each mode and value in `concurrent_users` creates one load-test job for each
provider and model. `input` is sent by every virtual user and
`max_output_tokens` limits each response. The input can be literal text or a
`file://` URI. Files are read as UTF-8 before the test starts, so every request
uses exactly the same contents. Use
`file:///absolute/path/input.md` for an absolute path or
`file://./relative/path/input.txt` for a relative path resolved by the process
running the experiment (normally the backend container).

```yaml
models:
  - llama3.2:1b
load_testing:
  concurrent_users: [1, 2, 4, 8]
  modes:
    - name: load
      input: "file://./experiments/inputs/transformers.md"
  max_output_tokens: 128
  requests_per_user: 2
  temperature: 0
  timeout_seconds: 120
```

Results appear in the web UI's **LoadTesting** tab. It reports TTFT (time to
first token), p95 total latency, aggregate output throughput, perceived
per-request output speed, and failed requests for each model/provider/user
level. Providers that do not include
completion-token usage in streaming responses use a word-count estimate for
output throughput, marked with an asterisk in the UI. This feature requires an
OpenAI-compatible `/v1/chat/completions` streaming endpoint; the local
Hugging Face provider is not supported.

Memory is sampled at 250 ms intervals for managed model processes only. On
macOS native servers, `Memory` is the process group's physical footprint (including
compressed memory); for Docker, it is summed process RSS and may count shared
pages more than once. Native FreeToken uses summed process-tree RSS. `GPU` is
per-process NVIDIA memory when available. On
shared memory, GPU and process memory may overlap; do not add them. Externally
managed servers and unavailable counters display `N/A`. Peaks between samples
may be missed, and measurement can add overhead. Docker memory topology is
shown as `Unknown` when it cannot be established.
Set `options.memory_type: unified` or `separate` on a managed Docker provider
to record its host topology explicitly. A container may include server helpers
or multiple loaded models, so its process totals are not always model-exclusive.

`Aggregate tok/s` is the total serving capacity across the concurrent request
batch. `Decode tok/s` is the mean generation speed of an
individual response, measured from its first token until its final token. It is
not calculated by simply dividing aggregate throughput by the number of users.

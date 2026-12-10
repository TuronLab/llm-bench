

<p align="center">
  <img src="docs/assets/logo.png" alt="LLM Benchmarking Framework" width="350">
</p>

# LLM Benchmarking Framework

Self-hosted framework for evaluating LLM deployments across inference backends.

It provides a complete way to evaluate an LLM deployment from two complementary
angles: **benchmark-based quality evaluation** with
[lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness), and
**performance testing under concurrent load**. You can compare accuracy and
generation quality while also measuring *time to first token*, latency,
throughput, output speed, and error rates across models and providers. The
framework orchestrates the providers, persists experiment definitions, logs,
raw output, and metrics, and exposes the same workflow through a REST API, CLI,
and web dashboard. Everything runs on your machine, managed with
[uv](https://docs.astral.sh/uv/).

The project is intended for controlled comparisons that public leaderboards do not always cover: model revisions, quantized variants, and configurations deployed on your own hardware. It supports **FreeToken**, **vLLM**, **mlx-lm**, **vllm-mlx**, **FreeToken-metal**, **oMLX**, **Magnitude**, **Ollama**, **llama.cpp/GGUF** (including native Metal), each natively or, where it makes sense, in Docker, and existing **OpenAI-compatible APIs**. Adding another server means writing the command that serves a model.

All experiment results and execution state can be persisted either as **JSON
files** or in a **SQLite database**, depending on the selected storage backend.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). The orchestrator (API, CLI, lm-evaluation-harness) and the servers under test all run directly on your machine. The framework launches each server with a command, runs the tests against its OpenAI-compatible API, and stops it. Docker is only used by the `*-docker` launchers and, optionally, to serve the dashboard.

```bash
uv sync --group api
uv run --group api uvicorn apps.api.app.main:app          # the API, on :8000 (keep it running)
uv run llm-bench experiment run experiments/examples/quickstart.yaml   # in another terminal
```

This runs `ollama serve` (install Ollama first, `brew install ollama`), pulls the two small models in the example, and runs a short comparison. The web dashboard is a React app: run `npm install && npm run dev` in `apps/web` and open `http://localhost:5173`, or serve it with `docker compose up -d --build` at `http://localhost:3000`.

The quickstart evaluates two small models on a limited sample. For a *real
comparison*, copy the template and give both candidates the same benchmark list
and harness options:

```bash
cp infrastructure/templates/experiment_template.yaml experiments/my-comparison.yaml
uv run llm-bench experiment validate experiments/my-comparison.yaml
uv run llm-bench experiment run experiments/my-comparison.yaml
```

A minimal experiment definition looks like this:

```yaml
name: simple-ollama-test

providers:
  - launcher_template: ollama        # runs `ollama serve` locally; ollama-docker runs it in a container

# Optional
generation:
  temperature: 0
  top_p: 1
  max_tokens: 128
  frequency_penalty: 0
  presence_penalty: 0
  seed: 42

models:
  - llama3.2:1b

benchmarks:
  - gsm8k

load_testing:
  concurrent_users: [1, 2, 4]
  modes:
    - name: load
      input: "Tell me a short story about a robot."
  max_output_tokens: 64
  requests_per_user: 5
```

Alternatively, you can use the dashboard's **New Experiment** screen if you prefer not to edit YAML.

### Launchers: how a server is started

`launcher_template` names a YAML file in [`infrastructure/launchers/`](infrastructure/launchers/) with the command that serves one model (`vllm serve {model} --port {port}`, `docker run ... {image}`, ...). It is also the name shown in the results' provider column. Built in: `vllm`, `llamacpp`, `ollama`, `freetoken`, `freetoken-metal`, `mlx_lm`, `vllm_mlx`, `omlx`, `magnitude` (all local), `vllm-docker`, `llamacpp-docker`, `ollama-docker`, `freetoken-docker`, plus `openai_compatible` and `huggingface`. To benchmark another server, add a file to that folder with the command that serves one model (`command: my-server --model {model} --port {port}`); the experiment itself can only pick a launcher and set its options, never supply a command. A key or token goes in the options, preferably as `${ENV_VAR}` so it is not stored:

```yaml
providers:
  - launcher_template: openai_compatible
    options:
      endpoint: https://api.openai.com/v1
      api_key: ${OPENAI_API_KEY}
```

Models form a catalogue, so one YAML knows how every launcher serves every model, and downloads are automatic:

```yaml
providers: [{launcher_template: vllm}, {launcher_template: llamacpp}, {launcher_template: ollama}]
models:
  - name: qwen3-8b
    serve:
      vllm: Qwen/Qwen3-8B
      llamacpp: Qwen/Qwen3-8B-GGUF:Q4_K_M
      ollama: qwen3:8b
```

Load tests only measure the server if its KV/prefix cache does not answer for it, so **every launcher starts with its cache off** (`ENABLE_PREFIX_CACHE=false`), and each result records what was possible: `disabled`; `minimized (1 entry; cannot be fully disabled)` for mlx-lm; or `not configurable` for servers with no switch (Ollama, Magnitude, FreeToken-metal, remote endpoints). `ENABLE_PREFIX_CACHE=true`, and `extra_args` that would let a cache or speculative decoding back in, are refused in experiments with load testing. See [load testing](docs/load_testing.md#the-prefix-cache-is-off-by-default).

`MAX_MEMORY` (GB or a percentage) caps the memory of every launched server so providers can be compared on the same budget or a smaller machine can be simulated; launchers that cannot be capped run uncapped and warn why. Load tests also record the **CPU** and **GPU load** of the server at every concurrency level. See [memory limit](docs/load_testing.md#memory-limit) and [CPU and GPU consumption](docs/load_testing.md#cpu-and-gpu-consumption).

`MAX_CONCURRENT_USERS` sets how many requests each launched server decodes at once (set it to at least the highest `concurrent_users`, or the extra users queue) and `MAX_CONTEXT_LENGTH` the tokens (prompt plus output) each user can use; unset, each runtime keeps its own default (llama.cpp: 4096 tokens per user). Servers with no flag for a setting record `not configurable`. All four variables (`MAX_CONCURRENT_USERS`, `ENABLE_PREFIX_CACHE`, `MAX_CONTEXT_LENGTH`, `MAX_MEMORY`) are read by the API from its environment: see [`.env.example`](.env.example) and [server concurrency](docs/load_testing.md#server-concurrency-and-prefix-cache).

See [providers and experiment definitions](docs/providers.md) for every launcher, the command placeholders, how downloads work, and the oMLX and Magnitude notes. The executables a launcher needs (`vllm`, `llama-server`, `ollama`, `docker`, ...) must be on your `PATH`; if one is missing, the job fails with how to install it.

> **Note:** Docker (running) is needed only for the `*-docker` launchers; the NVIDIA Container Toolkit only for GPU containers.

> **Security:** the API runs the commands of launchers and experiments as you, so keep it on `127.0.0.1`. It only accepts the dashboard's origins and local host names by default (`BENCHLAB_CORS_ORIGINS`, `BENCHLAB_ALLOWED_HOSTS`), and the Docker launchers and the dashboard publish their ports on loopback only. See [Security](docs/providers.md#security).

## CLI installation and use

The CLI is a client of the API service: it creates experiments and displays status, results, and logs.

### Native terminal

Install the native command from the repository root:

```bash
uv tool install .
export BENCHLAB_API_URL=http://localhost:8000/api/v1
llm-bench experiment run experiments/examples/quickstart.yaml
```

Items that already **completed** with the same configuration (or are running right now in
another experiment) are skipped; use `--overwrite` to run them again. When nothing is left to
run, the command says why and exits with code 1 if it is because of mistakes in the file. Anything that failed, was cancelled or never ran counts as missing, so after
fixing a failure you relaunch the same file and only those items run. When a run ends, the CLI
lists everything that did not complete (provider / model / item and the error), and repeats the
warnings shown when the experiment was created.

To fetch the models before running (a slow connection, or a machine you will leave alone), use
`llm-bench experiment download FILE [FILE ...]`. It needs no API: it downloads, into
`BENCHLAB_MODELS_DIR`, what a run would download before starting a server (Hugging Face, GGUF and
oMLX layouts). A model needed by several files under one launcher with the same options is
fetched once, and launchers that share a cache directory find it already complete. Models that
Ollama or Magnitude pull through their running server, and ids a server resolves by itself, are
left for the run and listed as such. `${VAR}` references in options are read from the shell that
runs the command. It prints how many models are ready, failed and left for the run, exits with
code 1 if one failed or a file is invalid, and is safe to repeat: complete models are not
downloaded again. It needs `huggingface-hub`, which comes with `uv sync --group api` (run it as
`uv run llm-bench experiment download ...` from the repository; a bare `uv tool install .` does not
include it), and the API must read the same folder: set the same `BENCHLAB_MODELS_DIR` for both.

A catalogue never makes an experiment fail: a model that a launcher has no entry for, or a
launcher name under `serve` that does not exist (a typo), is skipped with a warning in
`experiment validate`, `create` and `run`, in the API log, and in the dashboard's monitoring page.

The dashboard summary averages results with the highest `limit`; enable `Show all experiments with metadata` to see every configuration.

```bash
llm-bench experiment run experiments/examples/quickstart.yaml --overwrite
```

Use `uv tool install --editable .` while developing. The API must already be running: `uv sync --group api` followed by `uv run --group api uvicorn apps.api.app.main:app --reload`. To use executables from a virtual environment (for example MLX packages in `.mlx-venv`), put its `bin` first in the API's `PATH`.

### macOS and Apple Silicon

Macs use Apple's Metal GPU, not NVIDIA CUDA, so run the servers natively: `ollama`, `llamacpp` (Metal), `mlx_lm`, `vllm_mlx`, `freetoken-metal`, `omlx` and `magnitude` all do. Docker Desktop containers cannot use the GPU, so the `-docker` variants are CPU-only there. The API launches the runtime itself. See [MLX on Apple Silicon](docs/providers.md#mlx-on-apple-silicon).

Compatible local providers share the model cache under `models/`. See
[models and downloads](docs/providers.md#models-and-downloads)
for download behavior and format limitations.

## Comparing model variants fairly

An experiment can evaluate benchmark quality, measure serving performance under load, or do both. To make a meaningful comparison between model variants, keep the relevant inputs identical:

- for benchmarks: the task list and `extra_harness_args` (especially `limit`, `num_fewshot`, and batch size);
- for load tests: the prompt, output-token limit, request rate/concurrency levels, and timeout settings;
- for both: the provider and prompting/API mode where possible, as well as the model revision, quantization, and serving settings recorded in the experiment definition.

The framework records benchmark scores, execution duration, and load-test metrics such as latency and throughput. A model identifier alone is not always enough to describe a variant, so put the exact Hugging Face revision, Ollama tag, or GGUF filename in the experiment and retain the YAML with the result.

See [providers and experiment definitions](docs/providers.md) for concrete vLLM, Ollama, llama.cpp, oMLX, Magnitude, and remote-API examples.


### Benchmarks

Benchmark availability comes directly from the installed `lm-evaluation-harness` version, so it can include its full task registry and custom tasks. Get the exact list available in your deployment with:

```bash
uv run llm-bench benchmarks list
```

The bundled common-task catalogue, with a short description of each task, is in [supported benchmarks](docs/benchmarks.md). It is intentionally separate from the version-specific list returned by the command above.

### Load testing

Load tests measure serving performance under concurrent requests. An experiment can
run the same test at several concurrency levels and record latency, time to first
token (both the *reasoning* TTFT, for the first generated token, and the *perceived* TTFT, for
the first visible answer token), output speed, throughput, errors, the server's RAM and VRAM
(in GB; one "RAM GPU" column on unified-memory machines, the VRAM column only when some result
has a value), CPU % and GPU load for every model and provider.

Configure them with the `load_testing` section in an experiment definition. Each
named mode can contain prompt text directly or point to a UTF-8 Markdown/text file:

```yaml
load_testing:
  concurrent_users: [1, 2, 4, 8]
  modes:
    - name: load
      input: "file://./experiments/inputs/load-testing-load-prompt.md"
  max_output_tokens: 128
  requests_per_user: 2
```

See [load testing](docs/load_testing.md) for the full configuration, metrics, and
interpretation guidelines, including the [RAM and VRAM columns](docs/load_testing.md#ram-and-vram-columns).

Generation parameters such as temperature, nucleus sampling, token limits, and
penalties are documented in [generation settings](docs/generation.md).

## How it works

### Benchmarks

For benchmark experiments, the API starts or connects to each configured
provider, schedules one job for every provider/model/benchmark combination, and
runs `lm-evaluation-harness`. Results contain the benchmark metrics, execution
metadata, logs, and the exact provider and generation configuration used.

```text
Web dashboard or `llm-bench` CLI
              |
              v
        FastAPI application
              |
              +-- downloads the models, then launches/reuses a server (a command)
              +-- schedules one job per provider × model × benchmark
              +-- runs lm-evaluation-harness
              `-- stores results and logs
```

### Load testing

For load-testing experiments, the API starts or connects to each configured
provider, then schedules one job for every provider/model/mode/concurrency-level
combination. Each job sends concurrent streaming requests and records TTFT,
latency, throughput, output speed, and errors.

```text
Web dashboard or `llm-bench` CLI
              |
              v
        FastAPI application
              |
              +-- launches/reuses a server and measures its process tree
              +-- schedules one job per provider × model × concurrency level
              +-- sends concurrent streaming chat-completion requests
              `-- stores load-test results and logs
```

Servers are launched on demand by the API and always stopped when their experiment ends (or when it is cancelled, or the API shuts down). A failed model, benchmark, or load-test job does not stop the remaining jobs.

For the lifecycle, concurrency rules, and the distinction between the application backend and a model-serving backend, read [architecture](docs/architecture.md).

## Repository layout

```text
apps/                 Things a person uses
  api/                FastAPI API and experiment workflow
  cli/                `llm-bench` command-line client
  web/                React dashboard
core/                 Provider-independent execution
  runner/             lm-evaluation-harness invocation, load-test runner, memory/CPU sampling
  scheduler/          Job ordering, parallelism, and failure isolation
infrastructure/       Adapters and operational assets
  launchers/          One YAML per server: the command that serves a model
  providers/          Launcher provider, downloads, process/Docker runtime, adapters
  storage/            Pluggable JSON/SQLite persistence and shared data models
  docker/             Web dashboard image, nginx config, bundled FreeToken Dockerfile
  templates/          Experiment template
experiments/          Example definitions and persisted experiment records
docs/                 Markdown documentation
  architecture.md     System architecture
  benchmarks.md       Supported benchmark tasks
  generation.md       Generation parameters
  load_testing.md     Load-test configuration and metrics
  providers.md        Provider configuration
results/              Persisted results
  benchmarks/         Persisted benchmark results
  load_testing/       Persisted load-test results
logs/                 Per-job logs
tests/                Launcher, download, scheduler and experiment regression tests
```

## Everyday commands

```bash
# Inspect launcher templates, harness tasks and (for an endpoint that is already running) its models.
llm-bench providers list
llm-bench benchmarks list
llm-bench models list -p openai_compatible --endpoint http://localhost:8080/v1

# Check an experiment file, and fetch its models before running (no API needed).
llm-bench experiment validate experiments/my-comparison.yaml
llm-bench experiment download experiments/my-comparison.yaml

# Create, run, inspect, or cancel an experiment.
llm-bench experiment create experiments/my-comparison.yaml
llm-bench experiment run <experiment-id-or-file> [--overwrite] [--no-watch]
llm-bench experiment list
llm-bench experiment status <experiment-id>
llm-bench experiment logs <experiment-id> <job-id> [--tail 200]
llm-bench experiment cancel <experiment-id>

# Inspect persisted benchmark results; open the dashboard (BENCHLAB_WEB_URL, default http://localhost:3000).
llm-bench results list
llm-bench results show <model>
llm-bench dashboard
```

The CLI is a REST client: it expects an API service at `BENCHLAB_API_URL` (default: `http://localhost:8000/api/v1`). The web interface offers the same core workflow. Interactive API documentation is at `http://localhost:8000/docs`.

## Data and configuration

The framework supports two persistence backends, selectable with
`BENCHLAB_PERSISTENCE`:

- `json` (default): readable files on disk.
- `sqlite`: one local database file containing experiments and all results.

For JSON explicitly:

```bash
export BENCHLAB_PERSISTENCE=json
```

The JSON layout is:

```text
experiments/<id>.json                 experiment definition, jobs, and status
results/benchmarks/<model>.json       benchmark result history per model
results/load_testing/<model>.json     load-testing result history per model
logs/<experiment>/<job>.log           per-job log (harness output; a summary for load tests)
```

To store experiment state plus benchmark and load-testing results in one local
SQLite file, start the API with:

```bash
export BENCHLAB_PERSISTENCE=sqlite
# Optional; defaults to results/benchlab.db
export BENCHLAB_SQLITE_PATH=/data/benchlab.db
```

The REST API, CLI, and web interface use the same persistence contract. Each backend
reads only its own data: selecting SQLite does not import or delete existing JSON files. Path
overrides also include `BENCHLAB_EXPERIMENTS_DIR`, `BENCHLAB_RESULTS_DIR` (with
`BENCHLAB_BENCHMARK_RESULTS_DIR` and `BENCHLAB_LOAD_TESTING_RESULTS_DIR` for its subfolders) and
`BENCHLAB_LOGS_DIR`. Downloaded models go to `BENCHLAB_MODELS_DIR` (default `models/`).
Launcher templates live in [`infrastructure/launchers/`](infrastructure/launchers/).

## Further reading

- [Architecture and execution model](docs/architecture.md)
- [Providers and experiment definitions](docs/providers.md)
- [Generation settings](docs/generation.md)
- [Load testing metrics and request execution](docs/load_testing.md)
- [Using LiteLLM as an OpenAI-compatible proxy](docs/providers.md#openai-compatible-api)
- [Supported benchmarks](docs/benchmarks.md)
- [Experiment template](infrastructure/templates/experiment_template.yaml)
- [Quickstart experiment](experiments/examples/quickstart.yaml)

## License

This project is released under the [MIT License](LICENSE).

## Author

Created and maintained by [Pablo Turón](https://github.com/TuronLab).

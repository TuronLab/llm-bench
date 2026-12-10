# Providers and experiment definitions

An experiment selects one or more providers, a catalogue of models, benchmark tasks, and execution settings. Each provider/model/task combination becomes a job.

Start from [`infrastructure/templates/experiment_template.yaml`](../infrastructure/templates/experiment_template.yaml); the files in [`experiments/examples/`](../experiments/examples/) are ready to run.

## How providers work

The orchestrator (API, CLI and lm-evaluation-harness) always runs directly on
your machine, and so does every server under test. A **launcher template** is a
YAML file in [`infrastructure/launchers/`](../infrastructure/launchers/) holding
the command that serves one model, with `{model}` and `{port}` placeholders. The
framework runs that command, waits until the server answers the
OpenAI-compatible API, runs the tests against it, and stops it. Whether the
command is `llama-server ...` or `docker run ... llama.cpp` makes no difference
to the tests, which only ever see an OpenAI-compatible endpoint.

You pick a template in the experiment with `launcher_template`. Its name is also
what the results' `provider` column shows:

```yaml
providers:
  - launcher_template: vllm
    options:
      gpu_memory_utilization: 0.85
```

| Template | Runs | Serves | Notes |
| --- | --- | --- | --- |
| `vllm` | on this machine | one model per process | Linux + NVIDIA |
| `vllm-docker` | Docker | one model per process | needs Docker, NVIDIA Container Toolkit for GPUs |
| `llamacpp` | on this machine | one GGUF per process | Metal on Apple Silicon (`brew install llama.cpp`) |
| `llamacpp-docker` | Docker | one GGUF per process | CPU only on a Mac |
| `ollama` | on this machine | all models, one server | own free port, never collides with your Ollama |
| `ollama-docker` | Docker | all models, one server | |
| `freetoken` | on this machine | one model per process | Linux x86_64 + NVIDIA r580+ |
| `freetoken-docker` | Docker | one model per process | builds the bundled image on first use |
| `freetoken-metal` | on this machine | one MLX checkpoint per process | Apple Silicon, macOS 15+ |
| `mlx_lm`, `vllm_mlx` | on this machine | one MLX model per process | Apple Silicon |
| `omlx` | on this machine | all models, one server | Apple Silicon, see [oMLX](#omlx) |
| `magnitude` | on this machine | all models, one server | fixed port 10100, see [Magnitude](#magnitude) |
| `magnitude` | on this machine | all models, one server | fixed port 10100, see [Magnitude](#magnitude) |
| `openai_compatible` | not started | whatever it serves | an endpoint that is already running |
| `huggingface` | in-process | one model | lm-evaluation-harness' `hf` backend, no load tests |

Local launchers carry the provider's own name and the Docker ones the suffix
`-docker`.

The executables a template needs (`vllm`, `llama-server`, `ollama`, `ftm`,
`docker`, ...) must be on the `PATH` of the process that runs the API. Before
starting anything the framework checks this and fails the affected jobs with the
template's install hint. To use a virtual environment, start the API with its
`bin` directory first in the `PATH`, e.g. `PATH="$PWD/.mlx-venv/bin:$PATH" uv run --group api uvicorn apps.api.app.main:app`.

### Adding a server of your own

A launcher is a file. Create `infrastructure/launchers/<name>.yaml` (copy the one
closest to your server) with the command that serves **one** model; its `name`
becomes a `launcher_template` you can use in experiments once the API has been
restarted. `{model}` becomes the model identifier and `{port}` a free port:

```yaml
# infrastructure/launchers/my-server.yaml
name: my-server
description: My OpenAI-compatible server.
command: my-server --model {model} --port {port}
requires: [my-server]          # checked on the PATH before launching
download: huggingface          # none | huggingface | gguf | omlx | ollama | command
env:
  MY_SERVER_LOG: "1"
  MY_SERVER_KEY: "{api_key}"   # a password the server asks for: pass it by environment
options:
  api_key: null                # every option an experiment may set is declared here
```

```yaml
# in an experiment
providers:
  - launcher_template: my-server
    options:
      api_key: ${MY_SERVER_KEY}   # read from the environment, see "Keys and tokens"
```

The command comes from that file and never from an experiment: an experiment
only chooses a launcher and sets the options it declares (see [Security](#security)).
Every `{placeholder}` you use besides the built-in ones below must be declared
under `options:` (`null` for "unset"), which is also what makes a typo in an
experiment fail early. The fields are documented in
[`launcher_templates.py`](../infrastructure/providers/launcher_templates.py), and the
commands use these rules:

- The command is split into arguments first and the `{placeholders}` are
  substituted afterwards, so values with spaces are safe and no shell is involved.
- Besides `{model}` and `{port}`, `{host}` (always `127.0.0.1`), `{model_path}`,
  `{snapshot_dir}`, `{hf_cache}`, `{models_dir}` and `{container_name}` are
  available, plus `{model_mount}` and `{container_model}` for Docker (a local
  model's parent directory mounted read-only at `/models`; a hub id passes
  through), `{users}`, `{context_length}` and every key of the template's
  `options`. `{model}` is empty for a `multi_model` server, so its command cannot
  name it. Leaving a model, location or port placeholder without a value is an
  error, not a dropped flag.
- A list option expands to several arguments, and an option left `null` drops
  its flag too (`--threads {threads}`), so defaults stay the server's own.
- `{serving_flags}` expands to the flags that carry `MAX_CONCURRENT_USERS`,
  `ENABLE_PREFIX_CACHE` and `MAX_CONTEXT_LENGTH` for that server family.
- `memory_limit: <mechanism>` declares how `MAX_MEMORY` is applied (`vllm`,
  `vllm_mlx`, `omlx` or `docker`) and the command carries `{memory_flags}` (or
  `{gpu_memory_utilization}` for `vllm`). A template that cannot be capped says
  why with `memory_limit_unsupported: "<reason>"`, and a limit asked for it is
  ignored with that warning. A server template should declare one or the other
  (the repository's tests require it of the shipped ones); one that declares
  neither runs uncapped with a warning (see [load testing](load_testing.md#memory-limit)).
- `extra_args` (a list) is appended to any command.
- A command containing `{container_name}` is a Docker template: it is measured
  through its container and the container is removed when the test ends.

Other fields a template can set (all in `launcher_templates.py`):

- `port`: a fixed port; the framework refuses to start while it is busy (otherwise it
  picks a free one). `base_path` (default `/v1`) and `health_path` (default
  `<base_path>/models`) are what the readiness poll calls; `ready_timeout_seconds`
  defaults to 1800.
- `multi_model: true`: one server serves every model of the experiment (its command
  cannot use `{model}`).
- `serving`: the flag family that fills `{serving_flags}` (`llamacpp`, `vllm`, `freetoken`,
  `freetoken-metal`, `vllm_mlx`, `mlx_lm`, `omlx`, `magnitude`, `ollama`, `remote`). Without
  one, `MAX_CONCURRENT_USERS`, `MAX_CONTEXT_LENGTH` and `ENABLE_PREFIX_CACHE` are neither
  applied nor recorded.
- `download_command`: required with `download: command`; runs once the server is up, with `{model}`.
- `install_hint`, and `version_command` or `version_package` (the version is recorded with the results).
- `docker_build: {image, dockerfile}`: builds a bundled image on first use, only when the
  `image` option is that same tag.

## Models and downloads

`models` is a catalogue. A plain string is a model served under that same name
by every launcher. A catalogue entry lists what each launcher serves, because
vLLM wants a Hugging Face id, llama.cpp a GGUF, Ollama a tag:

```yaml
providers:
  - launcher_template: vllm
  - launcher_template: llamacpp
  - launcher_template: ollama

models:
  - name: qwen3-8b                          # what the results show
    serve:
      vllm: Qwen/Qwen3-8B
      llamacpp: Qwen/Qwen3-8B-GGUF:Q4_K_M   # org/repo:QUANT, org/repo/file.gguf or a local .gguf path
      ollama: qwen3:8b
  - tinyllama:1b                            # same name everywhere
```

A launcher with no entry for a model skips it: it gets no jobs for it, and the
experiment says so with a warning (`experiment validate`, `create` and `run`, the API
log and the dashboard) instead of staying silent. A key under `serve` that is not
a launcher template (a typo) and a model that none of the experiment's providers
can serve are also warnings, never errors: the rest of the experiment still runs,
and a typo comes with a "did you mean" suggestion. Results always record the
catalogue `name`.

Downloads are automatic and go to one shared directory, `models/` in the
project (`BENCHLAB_MODELS_DIR` to change it; use an absolute path, the Docker templates mount it):

| Template family | What is downloaded, and where |
| --- | --- |
| `vllm`, `vllm-docker`, `freetoken`, `freetoken-docker`, `freetoken-metal`, `mlx_lm`, `vllm_mlx`, `huggingface` | The Hugging Face repository, into `models/huggingface/hub` (safetensors, else `.bin`/`.pt`/`.pth`). An id that is not `org/repo`, or a repository with neither format, is left to the server. |
| `llamacpp`, `llamacpp-docker` | The GGUF file(s) of `org/repo:QUANT` (or `org/repo/file.gguf`) into `models/gguf/<org>/<repo>`; split GGUFs are fetched whole. `QUANT` matches a whole token (`Q4_NL` is not `IQ4_NL`), `mmproj` files are never chosen, and several matching models fail the download listing the candidates. A local path is used as it is. |
| `ollama`, `ollama-docker` | A pull through the running server's `/api/pull`, into `models/ollama`. |
| `omlx` | The MLX repository from Hugging Face, placed in `models/omlx/<org>--<repo>` (hard links to the cache, so no second copy; the organisation stays in the name so two repositories called alike never share a directory). A local path must be a model directory with a `config.json`. |
| `magnitude` | `magnitude models pull <name>` once the server is up, into Magnitude's own `~/.magnitude/models`. |

Downloads that do not need the server finish for every model before the first
benchmark request. The API runs in your own shell, so settings from your profile
reach it: if `HF_HUB_ENABLE_HF_TRANSFER=1` is set but `hf_transfer` is not
installed in the API's environment, the download proceeds without it (with a
warning) instead of failing. A failed download fails only that provider's jobs for that
model; the rest of the experiment continues. Hugging Face metadata is checked
online, so use `HF_TOKEN` for gated models. Set `options.prepare_model: false`
to skip the download of a provider (for example when its model is already there).
Cache entries are reusable only when repository, revision and files are
compatible: MLX weights, GGUF files and Ollama's store are different formats and
are never substituted for one another.

When a server is told a model by its identifier but answers to another name
(oMLX and Magnitude choose their own), the framework resolves the served name
through `/v1/models` and uses it for the requests, so the results keep the
catalogue name.

To fetch the models ahead of a run, without the API, use
`llm-bench experiment download FILE [FILE ...]`. It downloads into `BENCHLAB_MODELS_DIR`
what a run would fetch before starting a server (Hugging Face, GGUF and oMLX layouts), once
per model even when files share it. Models of the `ollama` and `command` strategies (Ollama,
Magnitude), and ids the server resolves itself, are left for the run and listed as such. It
reads `${VAR}` references from the shell that runs it, not from the API, and exits with
code 1 if a download failed or a file is invalid.

## Comparing quantized and unquantized candidates

Use identifiers that make the variant unambiguous and run the same tasks with the same harness arguments. For example, an Ollama comparison might use tags such as `model:7b-q4_K_M` and `model:3b-fp16` if those are the exact locally available variants. The labels are illustrative: use the tags your registry actually exposes.

The `providers` field is always a list, even when the experiment uses only one provider. The framework repeats the experiment matrix for every provider in that list. Servers that serve one model per process (vLLM, llama.cpp, FreeToken, mlx-lm, ...) are started separately for each model; Ollama, oMLX and Magnitude start once.

```yaml
name: model-size-vs-quantization
description: "Same tasks and few-shot settings for a local Ollama comparison."

providers:
  - launcher_template: ollama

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

Every template lists its options, with their defaults, in its YAML file; unknown
options are rejected, so a typo fails the experiment before anything starts. These apply to all launchers:

| Option | Effect |
| --- | --- |
| `extra_args` | List of extra arguments appended to the server command. In a load test, flags that would re-enable a cache or speculative decoding, or pin concurrency, context or memory, are refused (see [load testing](load_testing.md#what-an-experiment-may-not-change-in-a-load-test)). |
| `max_concurrent_users`, `context_length` | Server settings, overridden by `MAX_CONCURRENT_USERS` and `MAX_CONTEXT_LENGTH` (see [load testing](load_testing.md#server-concurrency-and-prefix-cache)). |
| `memory_limit` | Memory cap in GB (`16`, `16GB`) or as a share of the device (`50%`), overridden by `MAX_MEMORY`; launchers that cannot be capped ignore it with a warning (see [memory limit](load_testing.md#memory-limit)). |
| `ready_timeout_seconds` | How long to wait for the server to answer, and the time limit of its first warm-up request (default 1800; a template may set its own). |
| `download_timeout_seconds` | Longest a download may take (a download command) or stay silent (an Ollama pull); default 7200. |
| `prepare_model` | `false` skips the download for this provider. |
| `hf_token`, `revision` | Hugging Face access and revision, where the server supports them. `hf_token` may be `${HF_TOKEN}` (see [Keys and tokens](#keys-and-tokens)). |
| `vision_capable`, `vision_models` | Treat these models as vision-capable for image load tests when the server does not advertise it. |
| `memory_type` | `unified` or `separate`: record this memory topology with the results instead of the detected one (Docker and Linux otherwise report `Unknown`). |

Options are checked when the experiment is defined, before anything starts. A value is
converted to the type the template declares for it (the dashboard sends everything as
text, so `"2"` becomes `2` and `"false"` becomes `false`); a blank value means "use the
template's default"; `null` drops the flag that precedes the placeholder. `extra_args`
takes a list, or one string that is split the way a shell would. A value
of the wrong kind (`tensor_parallel_size: two`, `max_concurrent_users: 0`) fails the
experiment with the option's name. Model names, and what a catalogue serves a model as,
cannot be blank or start with `-` (a launcher would read them as a flag), and a GGUF
reference cannot contain `..`.

### Keys and tokens

Two options hold credentials: `api_key`, the bearer token the tests send (declared by
`openai_compatible`, and by any launcher of yours that needs one), and `hf_token`, for
gated Hugging Face models. Each can be given three ways:

```yaml
providers:
  - launcher_template: openai_compatible
    name: openai
    options:
      endpoint: ${OPENAI_BASE_URL:-https://api.openai.com/v1}
      api_key: ${OPENAI_API_KEY}     # read from the environment (recommended)
  - launcher_template: vllm
    options:
      hf_token: hf_xxxxxxxx          # or written out; stored as written, see below
```

- **`${NAME}`** takes the value of that environment variable; `${NAME:-default}` uses
  the default when it is unset or empty. A variable that is unset **or empty** (a
  `OPENAI_API_KEY=` left blank in `.env`) is an error, never a silent "no key". It works
  in any option (an endpoint, a list item of `extra_args`, ...). A bare `$NAME` is left
  alone, so a literal password may contain `$`.
- The variable is read **by the API process** when the server is launched, not by the
  CLI or the dashboard. Put it in the `.env` you start the API with
  (`uvicorn ... --env-file .env`) or export it before starting the API.
- An experiment that refers to a variable which is not set, or whose option cannot be
  converted once the value is read, is refused when it is created (HTTP 422, naming the
  option), and, if it was stored earlier, the jobs of that provider fail before anything is
  downloaded or started. Error messages never quote a value read from the environment.
- With `${NAME}` the experiment keeps only the reference, so the key never reaches
  `experiments/`. A key written out is stored as written, in plain text, and the API
  returns it to whoever asks.
- Results never contain `api_key`, `hf_token`, `endpoint` or `download_timeout_seconds`, and their
  `provider_options` record the remaining options as written, so `${NAME}` stays a reference there (a key in `extra_args: ["--api-key", "${K}"]`
  is not copied into the results). The launch log shows `***` for those two options and
  for any value of 6 or more characters read from the environment. For benchmarks the key reaches `lm_eval` through
  `OPENAI_API_KEY` only, never in `--model_args`, which lm_eval copies into its own output. Prefer `env:` in the launcher file over the
  command line for a password: every process of the machine can read a command line.
- To probe an endpoint that needs a key without writing it anywhere:
  `llm-bench models list -p openai_compatible --endpoint https://api.example.com/v1 --api-key '${OPENAI_API_KEY}'`
  (single quotes, so that your shell does not expand it: the API reads the variable).
- Exporting `HF_TOKEN` in the API's environment, without any option, also works: the
  downloads and the native servers inherit it (Docker templates forward only what their command names).
- `llm-bench experiment download` is the exception to "read by the API": it reads `${VAR}` from the
  shell that runs the CLI.

### vLLM

`vllm` runs `vllm serve` on this machine (Linux with an NVIDIA GPU); `vllm-docker`
runs the `vllm/vllm-openai` image with the same options plus `image` (another tag or
digest of that same repository), `gpus` (default `all`; `"device=0,1"`, with the quotes,
for specific GPUs; `null` runs without GPUs) and `shm_size`. Useful options are `tensor_parallel_size`,
`gpu_memory_utilization`, `dtype`, `revision` and `target_device` (`cpu` for a CPU-only run).
`memory_limit` (or `MAX_MEMORY`) replaces `gpu_memory_utilization`: setting both options is rejected,
and `MAX_MEMORY` overrides the option with a warning.
See [`vllm.yaml`](../infrastructure/launchers/vllm.yaml).

### FreeToken

`freetoken` runs `ft serve` on Linux x86_64 with an NVIDIA GPU (driver r580+);
`freetoken-docker` builds the bundled image on first use and needs the NVIDIA
Container Toolkit. Options: `gpu`, `max_output_tokens`, and for Docker `image`,
`gpus`, `shm_size`. A Hugging Face id is downloaded into the shared cache;
an absolute path serves a local checkpoint. To use a FreeToken that is already
running, use `openai_compatible`. See [`freetoken.yaml`](../infrastructure/launchers/freetoken.yaml).

### MLX on Apple Silicon

Install the runtimes you need on the Mac, in an environment of your choice, and
put its `bin` directory on the `PATH` of the API (see above):

```bash
uv venv .mlx-venv --python 3.12
uv pip install --python .mlx-venv/bin/python vllm-mlx  # or mlx-lm alone
PATH="$PWD/.mlx-venv/bin:$PATH" uv run --group api uvicorn apps.api.app.main:app
```

Use `launcher_template: mlx_lm` or `vllm_mlx` with MLX-format Hugging Face ids or
absolute paths on the Mac. Optional `options.extra_args` are passed to the chosen
server. Set `vision_models` for known vision-capable vllm-mlx models when the
server does not advertise image support; mlx-lm should be used for text models.
See [`mlx.yaml`](../experiments/examples/mlx.yaml).

#### FreeToken-metal

`freetoken-metal` runs `ftm serve`, the Apple Silicon port of FreeToken
built on MLX and Metal. It needs macOS 15 or later, and Python 3.11 to 3.13.
Install it so that `ftm` is on the `PATH`, for example as a tool:

```bash
uv tool install --python 3.13 freetoken-metal   # links ftm into ~/.local/bin
# or: uv pip install --python .mlx-venv/bin/python freetoken-metal
```

If it conflicts with the MLX packages in your environment, give FreeToken-metal
its own environment and add that environment's `bin` directory to the `PATH`.

The model is an MLX-format checkpoint (see its
[supported models](https://github.com/FlashML-org/FreeToken-metal/blob/main/docs/models.md)):

- an absolute path to a checkpoint directory on the Mac. `ftm` only serves local
  directories; GGUF is not supported.
- or a Hugging Face ID such as `mlx-community/Qwen3.6-35B-A3B-4bit`. It is
  downloaded into the shared cache before the experiment starts and the
  launcher serves that snapshot (the `revision` option, default the main branch);
  `ftm` never downloads anything itself, so `prepare_model: false` cannot be used.

Request concurrency and the KV cache size come from `MAX_CONCURRENT_USERS`
(`--max-running-requests`; `ftm` defaults to **1**, so set it to at least the
highest `load_testing.concurrent_users` value) and `MAX_CONTEXT_LENGTH`
(`--num-token`, times the users). Other `ftm serve` flags, such as
`--moe-strategy offload`, `--memory-ratio` or `--text-model-only`, go in
`extra_args`. `--host`, `--port`, `--model`, `--served-model-name` and `--api-key`
are managed by the launcher, and `FTMETAL_API_KEY` is removed from the server's
environment. For MoE models larger than memory, `ftm` reads experts from the SSD,
so keep the checkpoint on the internal disk. If you run `ftm pack` to speed this
up, do it on a checkpoint directory, not inside the Hugging Face cache.

```yaml
providers:
  - launcher_template: freetoken-metal
models:
  - mlx-community/Qwen3.6-35B-A3B-4bit
```

See [`freetoken-metal.yaml`](../experiments/examples/freetoken-metal.yaml). The
result metadata records the runtime version reported by `ftm --version`. This
runtime is separate from `freetoken`, which requires Linux and NVIDIA.

### oMLX

[oMLX](https://github.com/jundot/omlx) is an MLX inference server for Apple
Silicon. `launcher_template: omlx` runs `omlx serve` once for the whole
experiment, and the models are MLX repositories from Hugging Face. Install it with
`brew tap jundot/omlx https://github.com/jundot/omlx && brew install jundot/omlx/omlx`.

```text
omlx serve --model-dir models/omlx --base-path models/omlx-data \
           --host 127.0.0.1 --port <free> --headless --no-hf-cache  [--max-concurrent-requests N] [--no-cache] [--memory-guard-gb G]
```

Each MLX repository is downloaded once into the shared Hugging Face cache and
hard-linked into `models/omlx/<org>--<repository>` (no second copy); oMLX lists
that directory name as the model id, and the framework resolves it for you.

What the flags are for, all found by running oMLX 0.8.5:

- **`--base-path models/omlx-data` is essential.** oMLX *saves every command-line
  flag into `settings.json` under its base path* (default `~/.omlx`), including
  the port and model directory. Without an isolated base path a benchmark run
  would rewrite the settings of the oMLX you use every day, and its on-disk cache
  would carry prompts over between runs. The benchmark's own settings live in
  `models/omlx-data/settings.json`.
- **`--no-cache`** turns off the paged SSD cache, which is oMLX's prefix cache and
  is on by default. It is added unless `ENABLE_PREFIX_CACHE=true`, and the result
  records `prefix_cache: disabled`. oMLX notes that its batch generator still
  manages KV states inside a request.
- `--max-concurrent-requests` carries `MAX_CONCURRENT_USERS` (oMLX's own default
  is 8, so raise it above that for more concurrent users).
- `--memory-guard-gb` carries `MAX_MEMORY` / `memory_limit`: oMLX's own memory ceiling, above
  which it unloads models and refuses requests.
- `--no-hf-cache` keeps it from also serving whatever is in your Hugging Face
  cache, so only the models of the experiment are listed; `--headless` skips the
  web UI.
- There is no flag for the **context window**: oMLX caps it at 32,768 tokens by
  default (`sampling.max_context_window` in `models/omlx-data/settings.json`).
  The bundled `long-context` mode sends 25,000 to 40,000 tokens, so raise that
  value in the file (after a first run created it) before running it. The result
  records the context as "not configurable".

Checked for real against oMLX 0.8.5 on Apple Silicon: the server starts in about
3 seconds, `/v1/models` answers, a Hugging Face model is downloaded and placed,
and a two-user load test completes with its memory measured and its version,
`prefix_cache: disabled` and concurrency recorded. Only a 135M-parameter 4-bit
model was served, so larger models are untested.

### Magnitude

[Magnitude](https://magnitude.dev/models) serves GGUF models.
`launcher_template: magnitude` runs `magnitude serve` once, then
`magnitude models pull <owner/repo[:QUANT]>` for each model of the catalogue (a
Hugging Face GGUF reference such as `unsloth/Qwen3-8B-GGUF:Q4_K_M`: a bare catalogue name from
[magnitude.dev/models](https://magnitude.dev/models) cannot be matched to the id Magnitude lists).
Its API lives under `/inference/v1` and its health check at `/health`. Models are
listed as `hf:<owner>/<repo>/<quant>/<file>.gguf` (a model in pieces) or
`hf:<owner>/<repo>/<file>.gguf` (a single file, with the quantization only in the file
name); the framework matches `owner/repo:QUANT` to that id, taking the quantization as a
whole token, and sends the listed one. A reference without a
quantization that matches several files is refused rather than guessed.

Things to know before using it:

- **One Magnitude per computer, fixed port.** `magnitude serve` has no options: it
  always listens on `127.0.0.1:10100`, and the desktop app or a background service
  that is already serving wins (a second `serve` just waits). The launcher
  therefore refuses to start while port 10100 is busy and says so. Quit the app or
  stop the service first; `magnitude status` shows what owns the port. Magnitude
  keeps running in the background after a reboot if you installed it that way, so
  check this first.
- **Not configurable.** Magnitude documents no flag or setting for concurrency, the
  context window (only `magnitude models pull --context` / `models context` per
  model) or the prefix cache, so all three are recorded as "not configurable".
  Like `ollama`, `freetoken-metal` and remote endpoints, it has no switch that turns
  its cache off: its load-test numbers may be better than those of launchers whose
  cache is off, and must be read with that in mind.
- Models live in Magnitude's own store (`~/.magnitude/models`), not in `models/`.

Checked against Magnitude 0.3.25: its CLI help and bundled documentation, the id
formats above, and a real load test through the launcher (the framework started
`magnitude serve`, matched the model, warmed it up, measured one user and stopped it).
A model larger than the machine's free RAM is refused by Magnitude at load time. If a
step differs in your version, edit `infrastructure/launchers/magnitude.yaml`.

### Ollama

`ollama` runs `ollama serve` on this machine on a free port of its own, with its
model store in `models/ollama` (to reuse `~/.ollama`, copy `ollama.yaml` to a launcher
of your own and set its `OLLAMA_MODELS` to `/Users/you/.ollama/models`). One server serves
every model of the experiment: it is started once, each missing model is pulled
through it, and every model is warmed up before its first job so the initial load
is outside the test. `ollama-docker` does the same in a container with the store
mounted from `models/ollama`.

On Apple Silicon use the local `ollama`: a container cannot use the Metal GPU.
To benchmark an Ollama that is already running, use `openai_compatible` with
`endpoint: http://localhost:11434/v1`.

### llama.cpp

`llamacpp` runs `llama-server` on this machine (`brew install llama.cpp` gives
you a Metal build on Apple Silicon); `llamacpp-docker` runs the
`ghcr.io/ggml-org/llama.cpp:server` image, which is CPU-only on a Mac. The model
is a GGUF: a local path, or `org/repo:QUANT` to be downloaded. Options:
`gpu_layers` (default 999 locally, 0 in Docker), `threads`, `context_length`
(default 4096 tokens per user: the server gets `--ctx-size` = context x users). Docker
also takes `image` (any tag or digest of `ghcr.io/ggml-org/llama.cpp:server`) and `gpus`
(default none; `all` with `gpu_layers` for NVIDIA). `ollama-docker` takes `image`
(default `ollama/ollama:latest`) and `gpus` the same way.
It serves one model per process. To check GPU offloading in the server logs,
add `--verbose` to `extra_args`. See [`llamacpp.yaml`](../infrastructure/launchers/llamacpp.yaml).

### OpenAI-compatible API

Set `endpoint` and `api_key` when required. This provider is unmanaged: it only
connects to an already-running service, and the models of the catalogue are sent
as the request's model name. See [`openai_compatible.yaml`](../infrastructure/launchers/openai_compatible.yaml).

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
  - launcher_template: openai_compatible
    name: litellm
    options:
      endpoint: http://localhost:4000/v1
      api_key: ${LITELLM_MASTER_KEY}
    supports_concurrency: true

models:
  - my-model
```

The model name must match the one exposed by LiteLLM's proxy. Keep
credentials in environment variables (`${NAME}`, see [Keys and tokens](#keys-and-tokens))
and do not commit them to the experiment YAML. LiteLLM is external to `llm-bench`,
so the framework does not start or stop it.

</details>

### Hugging Face (local Transformers)

The `huggingface` provider loads a model from Hugging Face through
`lm-evaluation-harness`'s native `hf` backend. It does not start a server,
and downloads model weights to the shared Hugging Face cache.

```yaml
providers:
  - launcher_template: huggingface
    options:
      device: mps       # cpu, mps (Apple Silicon), or cuda
      dtype: auto

models:
  - google/gemma-3-1b-it
```

Options: `device` (default `cpu`), `dtype` (`auto`), `batch_size` (`auto`),
`trust_remote_code` (`false`) and `revision`. On Apple Silicon `device: mps` works
without any extra setup.

## Security

The API starts programs on your machine: the launcher files in `infrastructure/launchers/`
are run as you, and `docker run ...` has the power of Docker. What a program *is* is decided
by those files alone. An experiment, whether it comes from a YAML, the dashboard or a request
to the API, can only choose a launcher and set the options the file declares: it cannot give
a command, change a launcher's fields or add raw Docker flags. Every option holds one plain
value (a list is accepted only where the launcher declares one, such as `extra_args`), and the
ones that become an argument of `docker run` have to look like what they are: `image` a tag
or digest of the image the launcher ships (never another repository), `gpus` `all`, a number
or `device=...`, `shm_size` a size. The flags an experiment may hand to `lm_eval` are a short
list too (see [`extra_harness_args`](#extra_harness_args)), and a benchmark is a task name,
never a path.
Adding a server therefore means adding a file to the repository, which only someone with
access to your checkout can do.

What a request can still do is ask for models to be downloaded and served (a local model
path makes a Docker launcher mount that path's parent folder, read-only, into the container),
pick another version of a launcher's Docker image, and pass `extra_args` to the server: flags
of the server program itself, some of which load code (`--trust-remote-code`, plugins). So the
API is still meant to be reached from this computer only, by the dashboard and the CLI:

- The API answers only to the dashboard's origins (`BENCHLAB_CORS_ORIGINS`, default
  `http://localhost:3000`, `:5173` and their `127.0.0.1` twins), never with credentials,
  and only under local host names (`BENCHLAB_ALLOWED_HOSTS`, default `localhost,127.0.0.1`),
  so a web page you visit cannot read it, not even through DNS rebinding. A request that
  changes something (POST, DELETE, ...) and carries an `Origin` other than those is
  answered 403: CORS alone does not stop a page from *sending* a "simple" POST, so the
  API refuses it as well. So is a request that the browser labels `Sec-Fetch-Site:
  cross-site` (an image or a link on another site) unless it comes from an allowed
  origin: that covers plain GETs, which carry no `Origin`. The CLI sends none of these and
  is not affected. Setting either variable to `*` removes that protection. Probing an
  endpoint with a key is a POST for the same reason.
- Start it on loopback (`uvicorn ... --host 127.0.0.1`, the default). Do not expose it with
  `--host 0.0.0.0` or a port forward unless something else in front of it authenticates;
  there is no login of its own, and any other user of the same machine can reach it.
- The servers under test listen on `127.0.0.1`, and the Docker templates publish their
  port on `127.0.0.1` only (`-p 127.0.0.1:<port>:...`), as does the dashboard's container.
  Neither model servers nor the dashboard are reachable from the network.
- Servers started by the API are stopped when it exits normally (process groups
  terminated, containers removed). A `kill -9` of the API cannot be cleaned up after.
- Keys: see [Keys and tokens](#keys-and-tokens). Use `${NAME}` so that nothing secret is
  stored. Note that `${NAME}` can name any variable of the API's environment, so whoever
  can call the API could make it send one (for example as the `api_key` of an endpoint
  they choose); one more reason to keep the API reachable from this computer only.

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

`supports_concurrency` belongs under each item in `providers`, not under `execution`; it
does not change the number of jobs running concurrently by itself. Every server a launcher
starts is stopped when its experiment ends, is cancelled, or the API shuts down; a launcher
that serves one model per process stops each server before starting the next model's.

## `extra_harness_args`

`extra_harness_args` is an escape hatch for options belonging to
[`lm-evaluation-harness`](https://github.com/EleutherAI/lm-evaluation-harness),
not to this framework. The project currently pins `lm-eval==0.4.5`; the
authoritative options for that installed version are shown by `lm_eval --help`
and in the harness' [`simple_evaluate`/CLI argument definitions](https://github.com/EleutherAI/lm-evaluation-harness/tree/v0.4.5/lm_eval). The
available benchmark names are separate: use `benchmarks list` as described in
the [benchmark documentation](benchmarks.md).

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
candidate). Only these keys are accepted: `limit`, `num_fewshot`, `batch_size`,
`max_batch_size`, `apply_chat_template`, `fewshot_as_multiturn`, `system_instruction`,
`seed` and `gen_kw` (a mapping). Values are plain text or numbers, never lists, and text
cannot start with `-`. Flags that would make `lm_eval` run code that is not ours
(`include_path`, `trust_remote_code`) or write somewhere else (`output_path`, `use_cache`,
`wandb_args`, `hf_hub_log_args`) are refused, as are the ones the framework sets itself;
a Transformers model that needs custom code is enabled with the `huggingface`
provider's own `trust_remote_code` option.

## Load testing

An experiment can also measure streamed chat-completion performance while the
number of simultaneous virtual users increases. Add a `load_testing` section;
each mode and value in `concurrent_users` creates one load-test job for each
provider and model. `input` is sent by every virtual user and
`max_output_tokens` limits each response. The input can be literal text or a
`file://` URI. Files are read as UTF-8 before the test starts, so every request
uses exactly the same contents. Use
`file:///absolute/path/input.md` for an absolute path or
`file://./relative/path/input.txt` for a relative path resolved by the process
running the experiment (the API).

```yaml
models:
  - llama3.2:1b
load_testing:
  concurrent_users: [1, 2, 4, 8]
  modes:
    - name: load
      input: "file://./experiments/inputs/load-testing-load-prompt.md"
  max_output_tokens: 128
  requests_per_user: 2
  temperature: 0
  timeout_seconds: 120
```

Results appear in the web UI's **Load testing** tab. It reports TTFT (time to
first token), p95 total latency, aggregate output throughput, perceived
per-request output speed, and failed requests for each model/provider/user
level. Providers that do not include
completion-token usage in streaming responses use a word-count estimate for
output throughput, marked with an asterisk in the UI. This feature requires an
OpenAI-compatible `/v1/chat/completions` streaming endpoint; the local
Hugging Face provider is not supported.

While a load test runs, the framework samples everything the launcher started (and nothing
else) every 0.25 s: memory (RAM, and VRAM on a dedicated NVIDIA GPU), CPU time and, when the
server can be what loads the GPU, the GPU load. How each number is obtained, how unified
memory is shown and what the dashboard columns mean is in
[load testing](load_testing.md#ram-and-vram-columns) and
[CPU and GPU consumption](load_testing.md#cpu-and-gpu-consumption). A file input (`file://`)
must be a `.txt` or `.md` file, and a mode's `image` takes a `file://` PNG, JPEG, WebP or GIF.

*Total output tok/s* is the total serving capacity across the concurrent request
batch. *Perceived tok/s* is the mean generation speed of an
individual response, measured from its first token until its final token. It is
not calculated by simply dividing aggregate throughput by the number of users.

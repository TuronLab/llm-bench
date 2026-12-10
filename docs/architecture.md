# Architecture and execution model

The **application backend** is `apps/api/`: a FastAPI service that exposes the REST API and coordinates experiments. The API, the CLI and everything they start run directly on the host: there is no orchestrator container. Providers are adapters in `infrastructure/providers/`; they connect the application to model-serving systems. Every server the framework starts is one `LauncherProvider` driven by a YAML **launcher template** (`infrastructure/launchers/`): the command that serves a model, which the framework runs as a subprocess (`llama-server ...`, `vllm serve ...`, or `docker run ...`). Everything else (`openai_compatible`, `huggingface`) is a separate small adapter.

```text
CLI or web UI → API application → launcher → `command` → OpenAI-compatible server
                         |                                        ↑
                         `→ scheduler → benchmark/load-test runners  (HTTP, same for every launcher)
```

The `llm-bench` command is a thin client of the API application: it neither starts servers nor runs experiments directly. The web UI is a static site; `docker-compose.yml` only serves it.

## What happens when an experiment runs

1. The API validates and persists an **experiment definition**.
2. It creates one job for each provider/model/benchmark combination and, when configured, each provider/model/load-test-mode/concurrency-level combination.
3. Models are downloaded into the shared `models/` directory where the launcher's strategy allows it (Hugging Face, GGUF, oMLX); a failed download fails only that provider's jobs for that model.
4. For each configured provider, it constructs an instance from the registry. The launcher renders the template's command, starts it in its own process group, and waits until the server answers `/v1/models`. Servers that need to be up to download (Ollama, Magnitude) pull their models now.
5. Once ready, the appropriate runner executes either `lm_eval` benchmarks or **concurrent streaming load tests**, sending each request the name the server answers to for that model.
6. While a load test runs, memory is sampled for everything the launcher started: the process tree for a native command, `docker top` of the named container for Docker templates.
7. Results, experiment state, and logs are persisted; the server is stopped (process group terminated, container removed). Nothing is left running.

Models are a catalogue: results always carry the logical model name, while each launcher is given its own identifier for it, and a launcher without an identifier skips the model with a warning. Launchers that serve one model per process (vLLM, llama.cpp, FreeToken, mlx-lm, ...) are started afresh for each model. Ollama, oMLX, Magnitude and OpenAI-compatible APIs are started once and reused across the models in an experiment. When multiple providers are configured, the complete experiment matrix is executed for each provider.

## Scheduling and failures

`core/scheduler/` supports sequential and bounded parallel execution. It locks a provider instance unless that provider declares `supports_concurrency: true`, preventing a single server from being assigned conflicting jobs. Load tests intentionally use that provider instance to issue concurrent requests when measuring concurrency.

Failure isolation is intentional: a failed job does not prevent later jobs from running; a download or startup failure marks only that model's jobs as failed. An experiment is considered completed when at least one job succeeds.

Cancelling is checked again once a server has started, because a start can take minutes: no job runs on it, the server is stopped, and every job that never started becomes `cancelled`. Every process a launcher starts is also registered, so the API stopping normally (including Ctrl+C or SIGTERM) terminates the servers and removes the containers it had launched; only a `kill -9` leaves them behind.

## Persistence

`infrastructure/storage/` is the persistence boundary. The default backend writes experiment definitions and results as **JSON files** under `experiments/` and `results/`, with job logs under `logs/`. The optional **SQLite backend** stores experiment state, benchmark results, and load-test results in a single database file. Both backends implement the same storage contracts, so the scheduler, runners, and providers do not depend on the selected format.

## Extending a provider

To add a server that speaks the OpenAI API, add a YAML file to `infrastructure/launchers/` (or give a `command` in the experiment): no code is needed, and the web UI's options come from the template's `options`. The format is described in [Providers](providers.md#adding-a-server-of-your-own). Only a provider that is not a launched server needs a new class: implement the `Provider` interface in `infrastructure/providers/` and branch on its template `kind` in `registry.py`. The scheduler and runner only depend on the shared provider interface.

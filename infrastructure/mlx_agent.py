"""Native macOS process manager and streaming proxy for model servers."""

from __future__ import annotations

import argparse
import ctypes
import hmac
import http.client
import importlib.metadata
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from infrastructure.serving import llamacpp_context_size, positive_int, serving_flags


RUNTIMES = ("mlx_lm", "vllm_mlx", "metal-llamacpp", "freetoken-metal")
# Runtimes whose executable reports its version with ``--version``.
VERSION_FLAG_RUNTIMES = ("metal-llamacpp", "freetoken-metal")


class _RUsageV0(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in (
            "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
            "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime",
        )
    ]


def process_group_footprint(pid):
    """Return macOS physical footprint charged to the server's process group."""
    try:
        output = subprocess.check_output(["/bin/ps", "-axo", "pid=,pgid="], text=True, timeout=2)
        pids = [int(fields[0]) for line in output.splitlines()
                if len(fields := line.split()) == 2 and int(fields[1]) == pid]
        if pid not in pids:
            return None
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        total = 0
        for member in pids:
            usage = _RUsageV0()
            if libproc.proc_pid_rusage(member, 0, ctypes.byref(usage)) != 0:
                return None
            total += usage.phys_footprint
        return total
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def host_resources():
    def sysctl(name):
        try:
            return subprocess.check_output(["/usr/sbin/sysctl", "-n", name], text=True, timeout=5).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    memory = sysctl("hw.memsize")
    cpu = sysctl("machdep.cpu.brand_string") or platform.processor()
    return {"cpu": cpu, "cpu_count": os.cpu_count(),
            "ram_gb": round(int(memory) / 1024**3, 2) if memory and memory.isdigit() else None,
            "gpu": None}


def agent_hf_cache_dir():
    cache = os.environ.get("BENCHLAB_MLX_MODELS_DIR") or os.environ.get("HF_HUB_CACHE")
    if not cache and os.environ.get("HF_HOME"):
        cache = os.path.join(os.environ["HF_HOME"], "hub")
    if not cache:
        root = os.environ.get("BENCHLAB_HOST_MODELS_DIR") or os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "models"
        )
        cache = os.path.join(root, "huggingface", "hub")
    return os.path.abspath(os.path.expanduser(cache))


def resolve_checkpoint_dir(model):
    """Return a local checkpoint directory for an absolute path or cached Hugging Face ID."""
    if os.path.isabs(model):
        if not os.path.isdir(model):
            raise ValueError("freetoken-metal requires a checkpoint directory; the path is not a directory")
        return model
    if model.count("/") != 1 or model.startswith((".", "~")):
        raise ValueError("freetoken-metal requires an absolute checkpoint directory or a Hugging Face ID")
    repo = os.path.join(agent_hf_cache_dir(), "models--" + model.replace("/", "--"))
    snapshots = os.path.join(repo, "snapshots")
    revision = None
    try:
        with open(os.path.join(repo, "refs", "main"), encoding="utf-8") as ref:
            revision = ref.read().strip()
    except OSError:
        pass
    if revision and os.path.isdir(os.path.join(snapshots, revision)):
        return os.path.join(snapshots, revision)
    candidates = [os.path.join(snapshots, name) for name in os.listdir(snapshots)] \
        if os.path.isdir(snapshots) else []
    candidates = [path for path in candidates if os.path.isfile(os.path.join(path, "config.json"))]
    if not candidates:
        raise ValueError(f"{model} is not in the agent's Hugging Face cache ({agent_hf_cache_dir()}); "
                         "download it first or use an absolute checkpoint directory")
    return max(candidates, key=os.path.getmtime)


class ServerManager:
    def __init__(self):
        self.servers = {}
        self.lock = threading.Lock()

    def start(self, data):
        runtime, model, extra = data.get("runtime"), data.get("model"), data.get("extra_args", [])
        if runtime not in RUNTIMES or not isinstance(model, str) or not model.strip():
            raise ValueError("A supported runtime and a non-empty model are required")
        if not isinstance(extra, list) or not all(isinstance(arg, str) for arg in extra):
            raise ValueError("extra_args must be a list of strings")
        reserved = {"--host", "--port", "--model", "--served-model-name"}
        if runtime == "metal-llamacpp":
            reserved |= {"-m", "--alias", "-a", "-hf", "-hfr", "--hf-repo", "-hff", "--hf-file",
                         "-mu", "--model-url", "--models-dir", "--models-preset"}
        if runtime == "freetoken-metal":
            # The proxy does not forward credentials, and ftm would pick this up from the environment.
            reserved |= {"--model-path", "--api-key"}
        if any(arg.split("=", 1)[0] in reserved for arg in extra):
            raise ValueError("extra_args cannot override the model, host, port, or served name")
        executable = {"mlx_lm": "mlx_lm.server", "vllm_mlx": "vllm-mlx",
                      "metal-llamacpp": "llama-server", "freetoken-metal": "ftm"}[runtime]
        command = shutil.which(executable)
        if not command:
            raise ValueError(f"{executable} not found; install the runtime in the agent environment")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        users = data.get("max_concurrent_users")
        if users is not None:
            positive_int(users, "max_concurrent_users")
        prefix_cache = data.get("prefix_cache", False)
        if not isinstance(prefix_cache, bool):
            raise ValueError("prefix_cache must be a boolean")
        # Without explicit settings the prefix cache is off, as in the backend.
        serving = serving_flags(runtime, users, prefix_cache)
        if runtime == "metal-llamacpp":
            if not os.path.isabs(model) or not os.path.isfile(model):
                raise ValueError("metal-llamacpp requires an absolute path to a GGUF file on the Mac")
            args = [command, "--model", model, "--alias", model,
                    "--ctx-size", str(llamacpp_context_size(data.get("context_length", 4096), users)),
                    "--n-gpu-layers", str(data.get("gpu_layers", 999))]
            if data.get("threads") is not None:
                args += ["--threads", str(data["threads"])]
        elif runtime == "freetoken-metal":
            args = [command, "serve", "--model", resolve_checkpoint_dir(model),
                    "--served-model-name", model]
            if data.get("max_running_requests") is not None:
                args += ["--max-running-requests", str(positive_int(data["max_running_requests"],
                                                                    "max_running_requests"))]
            if data.get("context_length") is not None:
                args += ["--num-token", str(positive_int(data["context_length"], "context_length"))]
        else:
            args = ([command, "--model", model] if runtime == "mlx_lm" else
                    [command, "serve", model, "--served-model-name", model])
        args += [*serving, "--host", "127.0.0.1", "--port", str(port), *extra]
        log = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        try:
            env = os.environ.copy()
            env["HF_HUB_CACHE"] = agent_hf_cache_dir()
            env.pop("FTMETAL_API_KEY", None)
            process = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True, env=env)
        except OSError:
            log.close()
            raise
        server_id = uuid.uuid4().hex
        with self.lock:
            self.servers[server_id] = {"process": process, "port": port, "log": log}
        try:
            version = (subprocess.check_output([command, "--version"], text=True, timeout=5,
                                               stderr=subprocess.STDOUT).splitlines()[0]
                       if runtime in VERSION_FLAG_RUNTIMES else
                       importlib.metadata.version("mlx-lm" if runtime == "mlx_lm" else "vllm-mlx"))
        except (importlib.metadata.PackageNotFoundError, OSError, subprocess.SubprocessError, IndexError):
            version = None
        return {"id": server_id, "resources": host_resources(), "runtime_version": version}

    def get(self, server_id):
        with self.lock:
            return self.servers.get(server_id)

    def stop(self, server_id):
        with self.lock:
            entry = self.servers.pop(server_id, None)
        if entry is None:
            return
        process = entry["process"]
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        entry["log"].close()

    def close(self):
        for server_id in list(self.servers):
            self.stop(server_id)


def handler_for(manager, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied, f"Bearer {token}"):
                self.reply(401, {"error": "Unauthorized"})
                return False
            return True

        def do_POST(self):
            if not self.authorized():
                return
            if self.path == "/servers":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError("Invalid request length")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("Expected a JSON object")
                    self.reply(201, manager.start(data))
                except (ValueError, OSError) as exc:
                    self.reply(400, {"error": str(exc)})
                return
            self.proxy()

        def do_GET(self):
            if not self.authorized():
                return
            if self.path == "/info":
                self.reply(200, {"hf_hub_cache": agent_hf_cache_dir()})
                return
            path = urlsplit(self.path).path.split("/")
            if len(path) == 4 and path[1] == "servers" and path[3] == "memory":
                entry = manager.get(path[2])
                if entry is None or entry["process"].poll() is not None:
                    self.reply(404, {"error": "Unknown server"})
                    return
                footprint = process_group_footprint(entry["process"].pid)
                self.reply(200, {"memory_bytes": footprint, "gpu_bytes": None,
                                 "type": "Unified", "source": "macos_process_footprint"})
                return
            if len(path) == 3 and path[1] == "servers":
                entry = manager.get(path[2])
                if entry is None:
                    self.reply(404, {"error": "Unknown server"})
                    return
                process, log = entry["process"], entry["log"]
                size = os.fstat(log.fileno()).st_size
                output = os.pread(log.fileno(), 16384, max(0, size - 16384)).decode("utf-8", "replace")
                self.reply(200, {
                    "running": process.poll() is None, "returncode": process.poll(), "logs": output,
                })
                return
            self.proxy()

        def do_DELETE(self):
            if not self.authorized():
                return
            path = urlsplit(self.path).path.split("/")
            if len(path) != 3 or path[1] != "servers":
                self.reply(404, {"error": "Unknown route"})
                return
            manager.stop(path[2])
            self.reply(200, {"stopped": True})

        def proxy(self):
            parts = self.path.split("/", 4)
            if len(parts) < 4 or parts[1] != "servers" or parts[3] != "v1":
                self.reply(404, {"error": "Unknown route"})
                return
            entry = manager.get(parts[2])
            if entry is None or entry["process"].poll() is not None:
                self.reply(502, {"error": "Server is not running"})
                return
            target = "/v1" + ("/" + parts[4] if len(parts) == 5 else "")
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else None
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() not in {"authorization", "host", "connection", "transfer-encoding"}}
            conn = http.client.HTTPConnection("127.0.0.1", entry["port"], timeout=3600)
            response_started = False
            try:
                conn.request(self.command, target, body, headers)
                response = conn.getresponse()
                self.send_response(response.status)
                response_started = True
                for key, value in response.getheaders():
                    if key.lower() not in {"connection", "transfer-encoding", "keep-alive"}:
                        self.send_header(key, value)
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException):
                if response_started:
                    self.close_connection = True
                else:
                    self.reply(502, {"error": "Model server is not ready"})
            finally:
                conn.close()

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Run the native MLX agent")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    token = os.environ.get("BENCHLAB_MLX_AGENT_TOKEN", "")
    if not token:
        parser.error("Set BENCHLAB_MLX_AGENT_TOKEN to a shared secret")
    if platform.system() != "Darwin" or platform.machine() not in {"arm64", "aarch64"}:
        parser.error("The MLX agent requires macOS on Apple Silicon")
    manager = ServerManager()
    server = ThreadingHTTPServer((args.host, args.port), handler_for(manager, token))
    def terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    print(f"MLX agent listening on {args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.close()


if __name__ == "__main__":
    main()

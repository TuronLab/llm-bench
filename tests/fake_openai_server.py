"""A tiny OpenAI-compatible server that the launcher tests start as a real process.

It prints the arguments it was started with, so a test can read them from the
provider's logs and see exactly which flags a template produced.
"""

import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model-id", default="fake-model")
    parser.add_argument("--base-path", default="/v1")
    parser.add_argument("--exit-code", type=int, default=None)
    parser.add_argument("--never-ready", action="store_true")
    args, _unknown = parser.parse_known_args()

    print("ARGV " + " ".join(sys.argv[1:]), flush=True)
    if args.exit_code is not None:
        print("crashing on purpose", flush=True)
        sys.exit(args.exit_code)
    if args.never_ready:
        time.sleep(600)
        return

    stats = {"chat": 0}

    class Handler(BaseHTTPRequestHandler):
        def _json(self, body, status=200):
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):  # noqa: N802 - HTTP handler interface
            if self.path == "/health":
                self._json({"status": "ok"})
            elif self.path == f"{args.base_path}/models":
                self._json({"data": [{"id": args.model_id}]})
            elif self.path == "/_stats":
                self._json(stats)
            else:
                self.send_error(404)

        def do_POST(self):  # noqa: N802 - HTTP handler interface
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if self.path == f"{args.base_path}/chat/completions":
                stats["chat"] += 1
                self._json({"choices": [{"message": {"role": "assistant", "content": "hi"}}]})
            else:
                self.send_error(404)

        def log_message(self, *_args):
            pass

    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

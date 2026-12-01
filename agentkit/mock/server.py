"""Serve the mock Acme CRM over real HTTP, for docker-compose and local demos.

``AcmeCRM`` normally runs in-process behind ``httpx.MockTransport``. This wraps the
same handler in a stdlib ``ThreadingHTTPServer`` so the kit can talk to it across a
real network, exactly like it would at a customer:

    python -m agentkit.mock.server --port 8080 --seed acme

* ``GET /healthz`` is unauthenticated (for container health checks); every other
  path goes through the CRM's own auth, rate limit and idempotency rules.
* The bearer token comes from ``ACME_CRM_TOKEN`` (a demo value by default; this is a
  mock, never point it at real data).
* Requests are serialized with a lock: the in-memory CRM is not thread-safe.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from agentkit.mock.acme_crm import AcmeCRM

MAX_BODY = 1_000_000  # bytes; reject anything bigger before reading it
DEFAULT_TOKEN = "acme-demo-token"


def make_server(crm: AcmeCRM, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """Build (but don't start) an HTTP server for ``crm``. ``port=0`` picks a free port."""
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "AcmeCRMMock/1.0"

        def _send(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.send_response(status)
            for k, v in headers.items():
                if k.lower() not in {"content-length", "transfer-encoding", "connection"}:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _dispatch(self) -> None:
            if self.path.split("?", 1)[0] == "/healthz" and self.command == "GET":
                body = json.dumps({"ok": True}).encode()
                self._send(200, {"Content-Type": "application/json"}, body)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                body = json.dumps({"error": "bad_content_length"}).encode()
                self._send(413, {"Content-Type": "application/json"}, body)
                return
            raw = self.rfile.read(length) if length else b""
            request = httpx.Request(self.command, f"http://mock{self.path}",
                                    headers=dict(self.headers.items()), content=raw)
            with lock:
                response = crm.handle(request)
            self._send(response.status_code, dict(response.headers), response.content)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _dispatch

        def log_message(self, fmt: str, *args: object) -> None:  # one line per request
            sys.stderr.write(f"mock-crm {self.command} {self.path} {fmt % args}\n")

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agentkit.mock.server",
                                 description="Serve the mock Acme CRM over HTTP.")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 inside a container")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--seed", choices=["none", "acme"], default="acme",
                    help="'acme' loads the sample-scenario contacts and deals")
    ap.add_argument("--rate-limit-every", type=int, default=0,
                    help="answer every Nth request with 429 (exercise retries)")
    args = ap.parse_args(argv)

    crm = AcmeCRM(token=os.environ.get("ACME_CRM_TOKEN", DEFAULT_TOKEN),
                  rate_limit_every=args.rate_limit_every)
    if args.seed == "acme":
        from agentkit.scenarios.acme_support.data import CRM_SEED

        for resource, rows in CRM_SEED.items():
            crm.seed(resource, rows)
    server = make_server(crm, args.host, args.port)
    print(f"mock Acme CRM on http://{args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

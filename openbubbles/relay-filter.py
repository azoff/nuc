#!/usr/bin/env python3
"""Sits between ob-profile-proxy and registration-relay.

The relay forwards every /api/v1/bridge/<command> to the relay iPhone and, if
the phone doesn't answer within 60 s, drops the phone's websocket. Validation
Relay only answers get-version-info and get-validation-data; it ignores
sign-data and activate. OpenBubbles expects those to fail fast with 401 (what
Beeper's hosted relay returns from its auth check) and then falls back.

So: allowed commands pass through untouched; any other command gets an
immediate 401 and never reaches the phone. Standard library only.

Env: UPSTREAM (default http://registration-relay:8000), PORT (default 8000),
     ALLOWED_COMMANDS (default get-version-info,get-validation-data)
"""
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("UPSTREAM", "http://registration-relay:8000").rstrip("/")
ALLOWED = {c.strip() for c in os.environ.get(
    "ALLOWED_COMMANDS", "get-version-info,get-validation-data").split(",") if c.strip()}
PREFIX = "/api/v1/bridge/"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _reply(self, status, body=b"", ctype=None):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection")}
        req = urllib.request.Request(UPSTREAM + self.path, data=body,
                                     headers=headers, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                self._reply(r.status, r.read(), r.headers.get("Content-Type"))
        except urllib.error.HTTPError as e:
            self._reply(e.code, e.read(), e.headers.get("Content-Type"))
        except Exception as e:  # relay down or unreachable
            print(f"[filter] upstream error: {e}", flush=True)
            self._reply(502)

    def do_POST(self):
        if self.path.startswith(PREFIX):
            command = self.path[len(PREFIX):].split("?")[0].strip("/")
            if command not in ALLOWED:
                print(f"[filter] {command}: 401 (not sent to the relay iPhone)", flush=True)
                return self._reply(401)
        self._forward()

    def do_GET(self):
        self._forward()

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"[filter] listening :{port} -> {UPSTREAM}, allowed: {sorted(ALLOWED)}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

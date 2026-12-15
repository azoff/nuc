"""Server notices: services post status messages here, and every container is watched.

POST /notice {"text": ...} with X-Notice-Token: the text is delivered to DELIVER_URL
(imessage-server's /notice, which shows it as a text from "Server notices").
Same text within DEDUPE_SECONDS is sent once; at most MAX_PER_HOUR go out an hour.

The watcher reads Docker's own files (CONTAINERS_DIR, mounted read-only):
  - config.v2.json: a container that goes unhealthy, crashes or restarts
  - <id>-json.log: new kinds of error lines, one message per container per burst;
    a kind already reported is quiet for QUIET_HOURS. IGNORE_FILE lists lines to skip.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.request
from collections import deque
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("notices")

ERROR = re.compile(
    r"\b(ERROR|CRITICAL|FATAL|PANIC)\b|Traceback \(most recent call last\)|panicked at|Uncaught|Unhandled"
    r"|level=(error|fatal)|\"level\":\s*\"(error|fatal)\"|\[(error|crit|alert|emerg)\]"
    r"|(?i:authentication failed|unauthorized|login failed|invalid credentials)")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CLEAN_EXIT = {0, 137, 143}  # stopped on purpose (SIGTERM, or SIGKILL after the stop timeout)
CONFIRM_SECONDS = 15  # a stopped container still there this much later wasn't just being replaced


def env_int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def signature(line: str) -> str:
    """What makes two error lines the same kind: the text with ids, numbers and timestamps blanked."""
    s = ANSI.sub("", line)
    s = re.sub(r"\{.*\}", "{}", s)  # JSON payloads vary per occurrence
    s = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}|\b[0-9a-fA-F]{12,}\b", "#", s)
    s = re.sub(r"\d+", "#", s)
    return " ".join(s.split())[:160]


def load_ignore(path: str) -> list[tuple[re.Pattern, re.Pattern]]:
    """Lines of `container-regex <TAB> line-regex`; # comments."""
    rules = []
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                if raw.strip() and not raw.lstrip().startswith("#"):
                    who, _, what = raw.rstrip("\n").partition("\t")
                    rules.append((re.compile(who.strip()), re.compile(what.strip())))
    except OSError:
        pass
    return rules


class Outbox:
    """Delivers notices: deduped, rate limited, retried while the deliverer is down."""

    def __init__(self, url: str, token: str, dedupe_seconds: int, max_per_hour: int, send=None):
        self.url, self.token = url, token
        self.dedupe_seconds, self.max_per_hour = dedupe_seconds, max_per_hour
        self.recent: dict[str, float] = {}
        self.sent: deque[float] = deque()
        self.queue: deque[str] = deque(maxlen=200)
        self.muted = 0
        self.lock = threading.Lock()
        self.send_fn = send or self._post

    def add(self, text: str) -> bool:
        text = text.strip()[:1500]
        now = time.time()
        with self.lock:
            if now - self.recent.get(text, -1e12) < self.dedupe_seconds:
                return False
            self.recent = {t: at for t, at in self.recent.items() if now - at < self.dedupe_seconds}
            self.recent[text] = now
            self.queue.append(text)
        return True

    def flush(self) -> None:
        now = time.time()
        with self.lock:
            while self.sent and now - self.sent[0] > 3600:
                self.sent.popleft()
            while self.queue:
                if len(self.sent) >= self.max_per_hour:
                    self.muted += len(self.queue)
                    self.queue.clear()
                    break
                text = self.queue[0]
                if self.muted:
                    text = f"({self.muted} more notices were muted: over {self.max_per_hour} an hour)\n{text}"
                try:
                    self.send_fn(text)
                except Exception as e:  # noqa: BLE001 - keep it queued; the deliverer may be restarting
                    log.warning("delivery failed, will retry: %s", e)
                    return
                self.queue.popleft()
                self.muted = 0
                self.sent.append(now)

    def _post(self, text: str) -> None:
        log.info("notice: %s", text.replace("\n", " | ")[:300])
        if not self.url:
            return
        req = urllib.request.Request(self.url, data=json.dumps({"text": text}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Notice-Token": self.token})
        urllib.request.urlopen(req, timeout=15).close()


class Watcher:
    """Container state changes and new kinds of error lines, from Docker's files."""

    def __init__(self, root: str, outbox: Outbox, state_path: str, ignore: list, quiet_hours: int, burst_seconds: int):
        self.root, self.outbox, self.state_path = root, outbox, state_path
        self.ignore, self.quiet, self.burst = ignore, quiet_hours * 3600, burst_seconds
        self.states: dict[str, dict] = {}  # container id -> last seen state
        self.offsets: dict[str, int] = {}  # container id -> log bytes read
        self.pending: dict[str, list] = {}  # container name -> [first seen, [new lines], more count]
        self.stopped: dict[str, tuple] = {}  # container id -> (when, message), confirmed on a later scan
        self.seen: dict[str, float] = self._load()
        self.first = True

    def _load(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.seen, f)
        os.replace(tmp, self.state_path)

    def scan(self) -> None:
        try:
            ids = [d for d in os.listdir(self.root) if os.path.isfile(os.path.join(self.root, d, "config.v2.json"))]
        except OSError as e:
            log.error("can't read %s: %s", self.root, e)
            return
        for cid in ids:
            try:
                with open(os.path.join(self.root, cid, "config.v2.json"), encoding="utf-8") as f:
                    cfg = json.load(f)
            except (OSError, ValueError):
                continue  # mid-write
            name = cfg.get("Name", cid[:12]).lstrip("/")
            self._state(cid, name, cfg.get("State", {}))
            self._logs(cid, name)
        for cid in set(self.states) - set(ids):
            self.states.pop(cid)
            self.offsets.pop(cid, None)
        for cid, (at, text) in list(self.stopped.items()):
            if cid not in self.states or self.states[cid]["running"]:
                del self.stopped[cid]  # removed (recreated) or back up
            elif time.time() - at >= CONFIRM_SECONDS:
                del self.stopped[cid]
                self.outbox.add(text)
        self.first = False
        self._report()

    def _state(self, cid: str, name: str, st: dict) -> None:
        now = {"running": bool(st.get("Running")), "health": (st.get("Health") or {}).get("Status"),
               "exit": st.get("ExitCode", 0), "oom": bool(st.get("OOMKilled")), "restarts": st.get("RestartCount", 0),
               "started": st.get("StartedAt")}
        was = self.states.get(cid)
        self.states[cid] = now
        if was is None:
            return
        if now["health"] == "unhealthy" and was["health"] != "unhealthy":
            out = ((st.get("Health") or {}).get("Log") or [{}])[-1].get("Output", "").strip()[:300]
            self.outbox.add(f"{name} is unhealthy" + (f": {out}" if out else "."))
        elif was["health"] == "unhealthy" and now["health"] == "healthy":
            self.outbox.add(f"{name} is healthy again.")
        if was["running"] and not now["running"] and (now["oom"] or now["exit"] not in CLEAN_EXIT):
            why = "ran out of memory" if now["oom"] else f"exit code {now['exit']}"
            self.stopped[cid] = (time.time(), f"{name} stopped ({why}).")
        elif now["restarts"] > was["restarts"]:
            self.outbox.add(f"{name} crashed and restarted (exit code {now['exit']}, {now['restarts']} restarts).")

    def _logs(self, cid: str, name: str) -> None:
        path = os.path.join(self.root, cid, f"{cid}-json.log")
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        if cid not in self.offsets:
            # on our own start, only what comes next; a container created since: from its beginning
            self.offsets[cid] = size if self.first else 0
        if size < self.offsets[cid]:
            self.offsets[cid] = 0  # rotated
        if size == self.offsets[cid]:
            return
        with open(path, "rb") as f:
            f.seek(self.offsets[cid])
            chunk = f.read(4 << 20)
        end = chunk.rfind(b"\n") + 1
        self.offsets[cid] += end
        for raw in chunk[:end].splitlines():
            try:
                line = json.loads(raw).get("log", "").rstrip()
            except ValueError:
                continue
            if line and ERROR.search(line):
                self._error(name, ANSI.sub("", line).strip())

    def _error(self, name: str, line: str) -> None:
        if any(w.search(name) and l.search(line) for w, l in self.ignore):
            return
        key = f"{name}|{signature(line)}"
        now = time.time()
        if now - self.seen.get(key, 0) < self.quiet:
            return
        self.seen[key] = now
        p = self.pending.setdefault(name, [now, [], 0])
        if len(p[1]) < 3:
            p[1].append(line[:300])
        else:
            p[2] += 1

    def _report(self) -> None:
        now = time.time()
        for name, (since, lines, more) in list(self.pending.items()):
            if now - since < self.burst:
                continue
            del self.pending[name]
            head = f"{name} logged {'a new error' if len(lines) == 1 and not more else 'new errors'}:"
            body = "\n".join(f"• {l}" for l in lines)
            tail = f"\n(and {more} more new kinds)" if more else ""
            self.outbox.add(f"{head}\n{body}{tail}")
        if self.seen:
            self.seen = {k: t for k, t in self.seen.items() if now - t < self.quiet}
            self._save()


def serve(outbox: Outbox, token: str, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._reply(200 if self.path == "/healthz" else 404, {"ok": self.path == "/healthz"})

        def do_POST(self):
            if self.path != "/notice":
                return self._reply(404, {"error": "not found"})
            if not token or not compare_digest(self.headers.get("X-Notice-Token", ""), token):
                return self._reply(401, {"error": "unauthorized"})
            try:
                text = str(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0)).get("text", ""))
            except (ValueError, AttributeError):
                return self._reply(400, {"error": "a JSON body with text is required"})
            if not text.strip():
                return self._reply(400, {"error": "text is required"})
            outbox.add(text)
            self._reply(202, {"ok": True})

        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(("", port), Handler).serve_forever()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("NOTICE_TOKEN", "").strip()
    outbox = Outbox(os.environ.get("DELIVER_URL", "").strip(), token,
                    env_int("DEDUPE_SECONDS", 600), env_int("MAX_PER_HOUR", 20))
    state_dir = os.environ.get("STATE_DIR", "/state")
    watcher = Watcher(os.environ.get("CONTAINERS_DIR", "/containers"), outbox, os.path.join(state_dir, "seen.json"),
                      load_ignore(os.environ.get("IGNORE_FILE", "/etc/notices/ignore.tsv")),
                      env_int("QUIET_HOURS", 24), env_int("BURST_SECONDS", 30))
    threading.Thread(target=serve, args=(outbox, token, env_int("PORT", 8080)), daemon=True).start()
    log.info("watching %s", watcher.root)
    while True:
        try:
            watcher.scan()
        except Exception as e:  # noqa: BLE001 - the watcher must outlive anything it reads
            log.exception("scan failed: %s", e)
        outbox.flush()
        with open(os.path.join(state_dir, "heartbeat"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
        time.sleep(env_int("SCAN_SECONDS", 10))


if __name__ == "__main__":
    main()

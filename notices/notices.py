"""Server notices: services post status messages here, and every container is watched.

POST /notice {"text": ...} with X-Notice-Token: the text is delivered to DELIVER_URL
(imessage-server's /notice, which shows it as a text from "Server notices").
Same text within DEDUPE_SECONDS is sent once; at most MAX_PER_HOUR go out an hour.

The watcher reads Docker's own files (CONTAINERS_DIR, mounted read-only):
  - config.v2.json: a container that goes unhealthy, crashes or restarts
  - <id>-json.log: new kinds of error lines, one message per container per burst;
    a kind already reported is quiet for QUIET_HOURS. IGNORE_FILE lists lines to skip.

Traffic reads the web server's access log (NGINX_LOG) and sshd's (AUTH_LOG) for spikes worth a look:
server errors, floods of failed requests, request surges, waves of failed SSH sign-ins, and an
SSH sign-in from a network not seen before. Server errors and SSH waves are reported at most once per
COOLDOWN_MINUTES; failed requests and surges (bots, mostly) once a day.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.request
from collections import Counter, deque
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("notices")

ERROR = re.compile(
    r"\b(ERROR|CRITICAL|FATAL|PANIC)\b|Traceback \(most recent call last\)|panicked at|Uncaught|Unhandled"
    r"|level=(error|fatal)|\"level\":\s*\"(error|fatal)\"|\[(error|crit|alert|emerg)\]"
    r"|(?i:authentication failed|unauthorized|login failed|invalid credentials)")
NGINX_ERROR = re.compile(r"^\d{4}/\d\d/\d\d [\d:]+ \[\w+\] \d+#\d+: ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CLEAN_EXIT = {0, 137, 143}  # stopped on purpose (SIGTERM, or SIGKILL after the stop timeout)
CONFIRM_SECONDS = 15  # a stopped container still there this much later wasn't just being replaced


def env_int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def signature(line: str) -> str:
    """What makes two error lines the same kind: the text with ids, numbers and timestamps blanked."""
    s = ANSI.sub("", line)
    if NGINX_ERROR.search(s):  # bots: the same failure for every user, file, host and client they try
        s = re.sub(r'"[^"]*"', '""', s.split(", client:")[0])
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


# URL secrets some apps send (BlueBubbles' ?password= / ?guid=), as nginx error lines quote them
SECRET_PARAM = re.compile(r"([?&;](?:password|guid|token|access_token|api_key|apikey|key|secret|auth)=)[^&\s\"']+", re.I)


def redact(text: str) -> str:
    return SECRET_PARAM.sub(r"\1<redacted>", text)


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
        text = redact(text).strip()[:1500]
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
        self.me = os.environ.get("HOSTNAME", "") or "\0"  # Docker sets it to our container id's start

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
            if not cid.startswith(self.me):  # our own log repeats every notice: reading it would loop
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
        # docker marks a stopped container unhealthy (every redeploy does that): only a running one counts
        if now["running"] and now["health"] == "unhealthy" and not (was["running"] and was["health"] == "unhealthy"):
            out = ((st.get("Health") or {}).get("Log") or [{}])[-1].get("Output", "").strip()[:300]
            self.outbox.add(f"{name} is unhealthy" + (f": {out}" if out else "."))
        elif was["running"] and was["health"] == "unhealthy" and now["health"] == "healthy":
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


class Tail:
    """New complete lines of a log file that gets rotated (renamed and recreated, or truncated)."""

    def __init__(self, path: str, from_start: bool = False):
        self.path, self.inode, self.offset = path, None, 0
        self.from_start = from_start

    def lines(self) -> list[str]:
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if self.inode is None:
            self.inode, self.offset = st.st_ino, (0 if self.from_start else st.st_size)
        if st.st_ino != self.inode or st.st_size < self.offset:
            self.inode, self.offset = st.st_ino, 0
        if st.st_size == self.offset:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            chunk = f.read(8 << 20)
        end = chunk.rfind(b"\n") + 1
        self.offset += end
        return chunk[:end].decode("utf-8", "replace").splitlines()


NGINX = re.compile(r'^(\S+) \S+ \S+ \[[^\]]+\] "(\S+) (\S*)[^"]*" (\d{3}) ')
SSH_FAIL = re.compile(r"sshd\[\d+\]: (Failed password|Invalid user|Connection closed by authenticating user"
                      r"|Disconnected from invalid user|.*maximum authentication attempts)")
SSH_IP = re.compile(r"([0-9.]{7,15}|[0-9a-fA-F:]*:[0-9a-fA-F:]+) port \d+")
SSH_OK = re.compile(r"sshd\[\d+\]: Accepted (\S+) for (\S+) from (\S+) port")

# per 5 minutes; normal on this server is ~10 errors and ~100 requests, with scans up to ~300 errors
LIMITS = {"http_5xx": 10, "http_4xx": 250, "http_all": 1500, "ssh_fail": 150}
DAILY = {"http_4xx", "http_all"}  # bots scanning: the first text says so, then quiet for a day


def network(ip: str) -> str | None:
    """The network a sign-in came from (/16 or /48: phones hop addresses), or None for a private one."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if a.is_private or a.is_loopback:
        return None
    return str(ipaddress.ip_network(f"{ip}/{16 if a.version == 4 else 48}", strict=False))


class Traffic:
    """Spikes in web and SSH failures, from the logs, as one text per incident."""

    def __init__(self, nginx_log: str, auth_log: str, outbox: Outbox, state_path: str,
                 window: int = 300, cooldown: int = 3600, limits: dict | None = None, hint: str = "",
                 alerts_path: str | None = None):
        self.web, self.auth = Tail(nginx_log), Tail(auth_log)
        self.outbox, self.state_path, self.hint = outbox, state_path, hint
        self.window, self.cooldown, self.limits = window, cooldown, {**LIMITS, **(limits or {})}
        self.events: deque[tuple] = deque()  # (when, kind, source, detail)
        self.alerts_path = alerts_path  # when each kind last texted, so a restart doesn't text it again
        self.alerted: dict[str, float] = self._read(alerts_path, {})
        self.known: set[str] = self._load(auth_log)

    @staticmethod
    def _read(path: str | None, default):
        try:
            with open(path, encoding="utf-8") as f:  # type: ignore[arg-type]
                return json.load(f)
        except (OSError, ValueError, TypeError):
            return default

    def _load(self, auth_log: str) -> set[str]:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return set(json.load(f))
        except (OSError, ValueError):
            pass
        # first run: the networks already in the log are known, so this doesn't start with a pile of texts
        known = set()
        for path in (auth_log + ".1", auth_log):
            for line in Tail(path, from_start=True).lines():
                m = SSH_OK.search(line)
                if m and network(m.group(3)):
                    known.add(network(m.group(3)))
        self._save(known)
        return known

    def _save(self, known: set[str]) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(known), f)
        os.replace(tmp, self.state_path)

    def scan(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for line in self.web.lines():
            m = NGINX.match(line)
            if not m:
                continue
            ip, method, path, status = m.groups()
            detail = f"{status} {method} {path[:60]}"
            self.events.append((now, "http_all", ip, detail))
            if status[0] == "5":
                self.events.append((now, "http_5xx", ip, detail))
            elif status[0] == "4" and status != "499":  # 499: the client hung up
                self.events.append((now, "http_4xx", ip, detail))
        for line in self.auth.lines():
            if SSH_FAIL.search(line):
                m = SSH_IP.search(line)
                self.events.append((now, "ssh_fail", m.group(1) if m else "?", ""))
            elif m := SSH_OK.search(line):
                how, user, ip = m.groups()
                net = network(ip)
                if net and net not in self.known:
                    self.known.add(net)
                    self._save(self.known)
                    self.outbox.add(f"SSH: {user} signed in ({how}) from {ip}, a network not seen before.")
        while self.events and now - self.events[0][0] > self.window:
            self.events.popleft()
        self._check(now)

    def _check(self, now: float) -> None:
        mins = self.window // 60
        for kind, limit in self.limits.items():
            evs = [e for e in self.events if e[1] == kind]
            quiet = 86400 if kind in DAILY else self.cooldown
            if len(evs) < limit or now - self.alerted.get(kind, -1e12) < quiet:
                continue
            self.alerted[kind] = now
            if self.alerts_path:
                with open(self.alerts_path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(self.alerted, f)
                os.replace(self.alerts_path + ".tmp", self.alerts_path)
            ip, n = Counter(e[2] for e in evs).most_common(1)[0]
            details = Counter(e[3] for e in evs if e[2] == ip).most_common(1)
            what = f", mostly {details[0][0]}" if details and details[0][0] else ""
            top = f"Top source {ip} ({n}{what})."
            if kind == "http_5xx":
                common = Counter(e[3] for e in evs).most_common(1)[0][0]
                text = f"Web: {len(evs)} server errors in {mins} min, mostly {common}. A service may be down."
            elif kind == "http_4xx":
                text = f"Web: {len(evs)} failed requests in {mins} min. {top} Quiet about these for a day."
            elif kind == "http_all":
                text = f"Web: traffic surge, {len(evs)} requests in {mins} min. {top} Quiet about these for a day."
            else:
                srcs = len({e[2] for e in evs})
                text = f"SSH: {len(evs)} failed sign-in lines in {mins} min from {srcs} addresses. {top}"
            self.outbox.add(text + (f"\n{self.hint}" if self.hint else ""))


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
    traffic = Traffic(os.environ.get("NGINX_LOG", "/logs/nginx/access.log"),
                      os.environ.get("AUTH_LOG", "/logs/host/auth.log"), outbox,
                      os.path.join(state_dir, "ssh-networks.json"),
                      cooldown=env_int("COOLDOWN_MINUTES", 60) * 60,
                      limits={k: env_int(f"LIMIT_{k.upper()}", v) for k, v in LIMITS.items()},
                      hint=os.environ.get("DASHBOARD_HINT", "").strip(),
                      alerts_path=os.path.join(state_dir, "traffic-alerts.json"))
    threading.Thread(target=serve, args=(outbox, token, env_int("PORT", 8080)), daemon=True).start()
    log.info("watching %s, %s and %s", watcher.root, traffic.web.path, traffic.auth.path)
    while True:
        for scanner in (watcher, traffic):
            try:
                scanner.scan()
            except Exception as e:  # noqa: BLE001 - the watcher must outlive anything it reads
                log.exception("scan failed: %s", e)
        outbox.flush()
        with open(os.path.join(state_dir, "heartbeat"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
        time.sleep(env_int("SCAN_SECONDS", 10))


if __name__ == "__main__":
    main()

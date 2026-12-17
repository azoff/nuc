import json
import os
import tempfile
import time
import unittest

import notices
from notices import Outbox, Traffic, Watcher, signature


class OutboxTest(unittest.TestCase):
    def test_dedupes_and_rate_limits(self):
        sent = []
        o = Outbox("", "", dedupe_seconds=600, max_per_hour=2, send=sent.append)
        self.assertTrue(o.add("a"))
        self.assertFalse(o.add("a"))
        o.add("b")
        o.add("c")
        o.flush()
        self.assertEqual((sent, o.muted), (["a", "b"], 1))

    def test_a_failed_delivery_is_retried(self):
        sent, down = [], [True]

        def send(text):
            if down[0]:
                raise OSError("deliverer restarting")
            sent.append(text)
        o = Outbox("", "", 600, 20, send=send)
        o.add("a")
        o.flush()
        down[0] = False
        o.flush()
        self.assertEqual(sent, ["a"])


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name
        self.sent = []
        self.outbox = Outbox("", "", 0, 100, send=self.sent.append)
        self.w = Watcher(self.root, self.outbox, os.path.join(self.root, "seen.json"),
                         notices.load_ignore(os.devnull), quiet_hours=24, burst_seconds=0)

    def tearDown(self):
        self.dir.cleanup()

    def container(self, cid, name="app", **state):
        d = os.path.join(self.root, cid)
        os.makedirs(d, exist_ok=True)
        st = {"Running": True, "ExitCode": 0, "RestartCount": 0, **state}
        with open(os.path.join(d, "config.v2.json"), "w") as f:
            json.dump({"Name": f"/{name}", "State": st}, f)
        open(os.path.join(d, f"{cid}-json.log"), "a").close()

    def log(self, cid, *lines):
        with open(os.path.join(self.root, cid, f"{cid}-json.log"), "a") as f:
            for line in lines:
                f.write(json.dumps({"log": line + "\n", "stream": "stdout"}) + "\n")

    def scan(self):
        self.w.scan()
        self.outbox.flush()

    def test_new_kinds_of_errors_once_old_lines_never(self):
        self.container("c1")
        self.log("c1", "ERROR old, before we started")
        self.scan()
        self.log("c1", "INFO fine", "ERROR job 41 failed", "ERROR job 42 failed", "Traceback (most recent call last):")
        self.scan()
        self.log("c1", "ERROR job 43 failed")
        self.scan()
        self.assertEqual(self.sent, ["app logged new errors:\n• ERROR job 41 failed\n• Traceback (most recent call last):"])

    def test_unhealthy_crash_and_stop_but_not_a_recreate(self):
        self.container("c1", "db")
        self.container("c2", "web")
        self.scan()
        self.container("c1", "db", Health={"Status": "unhealthy", "Log": [{"Output": "no answer"}]})
        self.container("c2", "web", RestartCount=1, ExitCode=1)
        self.scan()
        self.assertEqual(sorted(self.sent), ["db is unhealthy: no answer",
                                             "web crashed and restarted (exit code 1, 1 restarts)."])
        self.container("c2", "web", Running=False, ExitCode=2, RestartCount=1)
        self.container("c1", "db", Running=False, ExitCode=1, Health={"Status": "unhealthy"})
        self.scan()
        os.remove(os.path.join(self.root, "c1", "config.v2.json"))  # c1 was being replaced
        notices.CONFIRM_SECONDS = 0
        self.scan()
        self.assertEqual(self.sent[2:], ["web stopped (exit code 2)."])

    def test_a_stopped_or_redeployed_container_is_not_unhealthy(self):
        self.container("c1", "app", Health={"Status": "healthy"})
        self.scan()
        self.container("c1", "app", Running=False, ExitCode=0, Health={"Status": "unhealthy"})  # docker stop
        self.scan()
        self.container("c1", "app", Health={"Status": "starting"})
        self.scan()
        self.container("c1", "app", Health={"Status": "healthy"})
        self.scan()
        self.assertEqual(self.sent, [])

    def test_url_secrets_never_go_out(self):
        self.container("c1", "nginx")
        self.scan()
        self.log("c1", '[error] 1#1: *9 connect() failed (113: No route to host) while connecting to upstream, '
                       'request: "GET /socket.io/?password=hunter2&EIO=4&guid=abc123 HTTP/1.1"')
        self.scan()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("hunter2", self.sent[0])
        self.assertNotIn("abc123", self.sent[0])
        self.assertIn("password=<redacted>&EIO=4&guid=<redacted>", self.sent[0])

    def test_failed_sign_ins_count_as_errors(self):
        self.container("c1", "ui")
        self.scan()
        self.log("c1", "[2026-12-15T18:03:26Z] Authentication failed (general): HTTP 401: Unauthorized")
        self.scan()
        self.assertEqual(len(self.sent), 1)

    def test_our_own_log_is_not_read(self):
        self.w.me = "c1"
        self.container("c1abc", "notices")
        self.scan()
        self.log("c1abc", "INFO notice: app logged a new error: | • ERROR boom")
        self.scan()
        self.assertEqual(self.sent, [])

    def test_nginx_basic_auth_probes_are_one_kind(self):
        a = ('2026/12/17 09:20:23 [error] 150#150: *4302 user "brd-customer-a-session-71" was not found in '
             '"/var/lib/https-portal/crowdsec.example/production/htaccess", client: 45.84.231.166, server: crowdsec.example')
        b = ('2026/12/17 12:11:55 [error] 150#150: *4911 user "brd-customer-a-session-14" was not found in '
             '"/var/lib/https-portal/traffic.example/production/htaccess", client: 45.84.230.145, server: traffic.example')
        self.assertEqual(signature(a), signature(b))

    def test_signature_ignores_ids_numbers_and_payloads(self):
        self.assertEqual(signature("\x1b[31mERROR\x1b[0m upload 3f2a9c1e-11aa-4b2c-9d0e-123456789abc {\"id\": 7} took 12ms"),
                         signature("ERROR upload 0a0a0a0a-22bb-4c3d-8e9f-abcdefabcdef {\"id\": 9} took 3ms"))



class TrafficTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.web, self.auth = os.path.join(d, "access.log"), os.path.join(d, "auth.log")
        with open(self.auth + ".1", "w") as f:
            f.write("Dec 14 05:10:19 host sshd[1]: Accepted publickey for me from 52.10.0.7 port 5 ssh2\n")
        open(self.web, "w").close()
        open(self.auth, "w").close()
        self.sent = []
        self.t = Traffic(self.web, self.auth, Outbox("", "", 0, 100, send=self.sent.append),
                         os.path.join(d, "known.json"), limits={"http_4xx": 5}, hint="see the dashboard")
        self.t.scan(now=0)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, path, *lines):
        with open(path, "a") as f:
            f.write("".join(l + "\n" for l in lines))

    def req(self, ip, status, path="/.env"):
        return f'{ip} - - [15/Dec/2026:18:00:00 +0000] "GET {path} HTTP/1.1" {status} 0 "" "x" "-"'

    def flush(self):
        self.t.outbox.flush()
        return self.sent

    def test_a_flood_of_failed_requests_is_one_text_naming_the_source(self):
        self.write(self.web, *[self.req("198.51.100.9", 401)] * 4, self.req("192.0.2.1", 404), self.req("192.0.2.1", 200))
        self.t.scan(now=10)
        self.assertEqual(len(self.flush()), 1)
        self.assertIn("5 failed requests", self.sent[0])
        self.assertIn("198.51.100.9 (4, mostly 401 GET /.env)", self.sent[0])
        self.assertIn("see the dashboard", self.sent[0])
        self.write(self.web, *[self.req("198.51.100.9", 401)] * 10)
        self.t.scan(now=20)
        self.assertEqual(len(self.flush()), 1)  # cooling down
        self.write(self.web, *[self.req("198.51.100.9", 401)] * 10)
        self.t.scan(now=20 * 3600)
        self.assertEqual(len(self.flush()), 1)  # still the same day

    def test_the_daily_quiet_outlives_a_restart(self):
        path = os.path.join(self.dir.name, "alerts.json")
        for n in (1, 1):  # a second Traffic, as after a restart, stays quiet
            t = Traffic(self.web, self.auth, self.t.outbox, os.path.join(self.dir.name, "known.json"),
                        limits={"http_4xx": 5}, alerts_path=path)
            t.scan(now=1000)
            self.write(self.web, *[self.req("198.51.100.9", 401)] * 5)
            t.scan(now=1010)
            self.assertEqual(len(self.flush()), n)
        self.write(self.web, *[self.req("198.51.100.9", 401)] * 5)
        t.scan(now=1010 + 86400)
        self.assertEqual(len(self.flush()), 2)

    def test_errors_spread_over_more_than_the_window_are_not_a_spike(self):
        for i in range(5):
            self.write(self.web, self.req("198.51.100.9", 404))
            self.t.scan(now=i * 100)
        self.assertEqual(self.flush(), [])

    def test_ssh_sign_in_from_a_new_network_only(self):
        self.write(self.auth,
                   "Dec 15 10:00:00 host sshd[2]: Accepted publickey for me from 52.10.200.1 port 5 ssh2",  # known /16
                   "Dec 15 10:00:01 host sshd[3]: Accepted publickey for me from 192.168.1.5 port 5 ssh2",  # LAN
                   "Dec 15 10:00:02 host sshd[4]: Accepted publickey for me from 34.90.1.20 port 5 ssh2")
        self.t.scan(now=10)
        self.assertEqual(len(self.flush()), 1)
        self.assertIn("34.90.1.20, a network not seen before", self.sent[0])

    def test_rotated_log_is_read_from_its_start(self):
        os.rename(self.web, self.web + ".1")
        self.write(self.web, *[self.req("198.51.100.9", 444, "/")] * 5)
        self.t.scan(now=10)
        self.assertEqual(len(self.flush()), 1)

if __name__ == "__main__":
    unittest.main()

import json
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import qb_port_sync as sync

NATPMPC_OK = """initnatpmp() returned 0 (SUCCESS)
readnatpmpresponseorretry returned 0 (OK)
Public IP address : 146.70.226.253
epoch = 2726050
sendnewportmappingrequest returned 12 (SUCCESS)
readnatpmpresponseorretry returned 0 (OK)
Mapped public port 55774 protocol UDP to local port 0 lifetime 60
epoch = 2726050
closenatpmp() returned 0 (SUCCESS)
"""


def runner(returncode=0, stdout="", error=None):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        if error:
            raise error
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    run.calls = calls
    return run


class NatPmpTests(unittest.TestCase):
    def test_parse_port(self):
        self.assertEqual(sync.parse_port(NATPMPC_OK), 55774)
        self.assertEqual(sync.parse_port("readnatpmpresponseorretry returned -7 (FAILED)"), 0)
        self.assertEqual(sync.parse_port(""), 0)

    def test_forwarded_port_runs_natpmpc_with_gateway_and_lease(self):
        run = runner(stdout=NATPMPC_OK)
        self.assertEqual(sync.get_forwarded_port("10.2.0.1", 60, run=run), 55774)
        self.assertEqual(run.calls[0][0], ["natpmpc", "-a", "1", "0", "udp", "60", "-g", "10.2.0.1"])

    def test_forwarded_port_is_zero_on_any_failure(self):
        self.assertEqual(sync.get_forwarded_port("gw", 60, run=runner(returncode=1, stdout=NATPMPC_OK)), 0)
        self.assertEqual(sync.get_forwarded_port("gw", 60, run=runner(stdout="no mapping")), 0)
        self.assertEqual(sync.get_forwarded_port("gw", 60, run=runner(error=FileNotFoundError("natpmpc"))), 0)
        self.assertEqual(
            sync.get_forwarded_port("gw", 60, run=runner(error=subprocess.TimeoutExpired("natpmpc", 30))), 0)


class FakeQb:
    def __init__(self, login_body="Ok.", prefs_status=200):
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                fake.requests.append({"path": self.path, "form": parse_qs(body),
                                      "cookie": self.headers.get("Cookie"),
                                      "type": self.headers.get("Content-Type")})
                if self.path.endswith("/auth/login"):
                    payload = login_body.encode()
                    self.send_response(200)
                    self.send_header("Set-Cookie", "SID=abc123; HttpOnly; SameSite=Strict; path=/")
                else:
                    payload = b""
                    self.send_response(prefs_status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v2"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class QbTests(unittest.TestCase):
    def qb(self, **kwargs):
        fake = FakeQb(**kwargs)
        self.addCleanup(fake.close)
        return fake

    def test_login_posts_credentials_and_returns_the_session_cookie(self):
        qb = self.qb()
        self.assertEqual(sync.qb_login(qb.base, "admin", "pw"), "SID=abc123")
        request = qb.requests[0]
        self.assertEqual(request["path"], "/api/v2/auth/login")
        self.assertEqual(request["form"], {"username": ["admin"], "password": ["pw"]})
        self.assertEqual(request["type"], "application/x-www-form-urlencoded")

    def test_login_fails_when_qb_does_not_answer_ok(self):
        qb = self.qb(login_body="Fails.")
        with self.assertRaisesRegex(RuntimeError, "qB auth failed"):
            sync.qb_login(qb.base, "admin", "bad")

    def test_set_listen_port_posts_the_preferences_json_with_the_cookie(self):
        qb = self.qb()
        sync.qb_set_listen_port(qb.base, 55774, "SID=abc123")
        request = qb.requests[0]
        self.assertEqual(request["path"], "/api/v2/app/setPreferences")
        self.assertEqual(json.loads(request["form"]["json"][0]), {"listen_port": 55774})
        self.assertEqual(request["cookie"], "SID=abc123")

    def test_set_listen_port_without_a_cookie_sends_none(self):
        qb = self.qb()
        sync.qb_set_listen_port(qb.base, 1234, "")
        self.assertIsNone(qb.requests[0]["cookie"])

    def test_set_listen_port_raises_on_an_error_status(self):
        qb = self.qb(prefs_status=403)
        with self.assertRaises(OSError) as raised:
            sync.qb_set_listen_port(qb.base, 1234, "")
        raised.exception.close()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = Path(self.dir.name) / "nested" / "port"
        self.lines = []

    def step(self, port, last_port, set_port):
        return sync.sync_once(port, last_port, set_port, str(self.state), out=self.lines.append)

    def test_a_new_port_is_applied_and_recorded(self):
        applied = []
        self.assertEqual(self.step(55774, 0, applied.append), 55774)
        self.assertEqual(applied, [55774])
        self.assertEqual(self.state.read_text(), "55774")
        self.assertIn("[qb-sync] new forwarded port: 55774", self.lines)

    def test_an_unchanged_port_does_nothing(self):
        applied = []
        self.assertEqual(self.step(55774, 55774, applied.append), 55774)
        self.assertEqual(applied, [])
        self.assertFalse(self.state.exists())

    def test_no_port_keeps_the_last_one(self):
        applied = []
        self.assertEqual(self.step(0, 55774, applied.append), 55774)
        self.assertEqual(applied, [])
        self.assertIn("[qb-sync] no NAT-PMP reply; will retry", self.lines)

    def test_a_failed_update_is_retried_next_time(self):
        def fail(port):
            raise OSError("connection refused")

        self.assertEqual(self.step(55774, 1000, fail), 1000)
        self.assertFalse(self.state.exists())
        self.assertTrue(any("ERROR updating qB" in line for line in self.lines))

    def test_a_garbled_reply_from_qb_is_retried_next_time(self):
        import http.client

        def fail(port):
            raise http.client.BadStatusLine("garbage")

        self.assertEqual(self.step(55774, 1000, fail), 1000)
        self.assertTrue(any("ERROR updating qB" in line for line in self.lines))

    def test_an_unwritable_state_file_is_only_a_warning(self):
        blocker = Path(self.dir.name) / "nested"
        blocker.write_text("a file where the directory should be")
        applied = []
        self.assertEqual(self.step(55774, 0, applied.append), 55774)
        self.assertEqual(applied, [55774])

    def test_settings_from_env(self):
        settings = sync.settings_from_env({})
        self.assertEqual((settings["gateway"], settings["lease"], settings["refresh"]), ("10.2.0.1", 60, 45))
        self.assertEqual(settings["base"], "http://127.0.0.1:8080/api/v2")
        self.assertEqual(settings["state_file"], "/run/protonvpn-forwarded-port")
        self.assertEqual(sync.settings_from_env({"LEASE": "20"})["refresh"], 10)
        custom = sync.settings_from_env({"QB_HOST": "qb", "QB_PORT": "9", "QB_USER": "u", "QB_PASS": "p"})
        self.assertEqual((custom["base"], custom["user"], custom["password"]), ("http://qb:9/api/v2", "u", "p"))


if __name__ == "__main__":
    unittest.main()

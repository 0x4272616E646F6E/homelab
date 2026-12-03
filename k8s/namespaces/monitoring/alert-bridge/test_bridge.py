import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bridge
from bridge import Bridge, Config, build_prompt, discord_poster, holmes_investigator, make_handler, truncate


def alert(n, **extra):
    return {"state": "ALERT", "eventId": f"e{n}", "alertId": f"a{n}", "title": f"T{n}", "link": f"L{n}"} | extra


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeTimer:
    instances = []

    def __init__(self, interval, function):
        self.interval, self.function, self.cancelled = interval, function, False
        FakeTimer.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class Harness:
    def __init__(self, investigate=lambda prompt, timeout: "the cause", post=None, config=Config()):
        self.posts, self.prompts, self.timeouts = [], [], []
        self.clock = Clock()
        FakeTimer.instances = []

        def wrapped(prompt, timeout):
            self.prompts.append(prompt)
            self.timeouts.append(timeout)
            return investigate(prompt, timeout)

        self.bridge = Bridge(config, wrapped, post or self.posts.append, now=self.clock, timer=FakeTimer)

    def drain(self):
        while self.bridge.run_next(block=False):
            pass

    def embed(self, i=0):
        return self.posts[i]["embeds"][0]


class DecisionTests(unittest.TestCase):
    def test_firing_alert_is_investigated_once_and_posted(self):
        h = Harness()
        self.assertEqual(h.bridge.handle(alert(1, title="T", link="L")), (202, "queued"))
        h.drain()
        self.assertEqual(len(h.prompts), 1)
        self.assertEqual(len(h.posts), 1)
        self.assertEqual(h.embed()["title"], "Investigation: T")
        self.assertEqual(h.embed()["url"], "L")
        self.assertEqual(h.embed()["color"], 5793266)
        self.assertEqual(h.embed()["description"], "the cause")

    def test_investigate_is_given_the_hard_ceiling_as_its_timeout(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        self.assertEqual(h.timeouts, [900])

    def test_resolved_is_ignored(self):
        h = Harness()
        self.assertEqual(h.bridge.handle(alert(1, state="OK")), (200, "ignored-resolved"))
        h.drain()
        self.assertEqual(h.prompts, [])

    def test_resolve_before_the_investigation_starts_cancels_it(self):
        h = Harness()
        h.bridge.handle(alert(1))
        self.assertEqual(h.bridge.handle(alert(1, state="OK")), (200, "cancelled-resolved"))
        h.drain()
        self.assertEqual(h.prompts, [])
        self.assertEqual(h.bridge.handle(alert(1)), (202, "queued"))

    def test_resolving_one_coalesced_group_keeps_the_investigation_for_the_rest(self):
        h = Harness()
        h.bridge.handle(alert(1, groupKey="pod:a"))
        h.bridge.handle(alert(2, alertId="a1", groupKey="pod:b"))
        h.bridge.handle(alert(3, alertId="a1", groupKey="pod:c"))
        self.assertEqual(h.bridge.handle(alert(1, state="OK")), (200, "resolved-coalesced"))
        h.drain()
        self.assertEqual(len(h.prompts), 1)
        self.assertNotIn("pod:a", h.prompts[0])
        self.assertIn("Fired for: pod:b", h.prompts[0])
        self.assertIn("pod:c", h.prompts[0])

    def test_invalid_payloads_are_rejected(self):
        h = Harness()
        for payload in (None, [], "x", {"state": "ALERT"}, {"eventId": "", "state": "ALERT"}, {"eventId": "e"}):
            self.assertEqual(h.bridge.handle(payload), (400, "invalid"), payload)

    def test_duplicate_event_is_ignored(self):
        h = Harness()
        h.bridge.handle(alert(1))
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-duplicate"))
        h.drain()
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-duplicate"))
        self.assertEqual(len(h.prompts), 1)

    def test_refire_after_resolve_is_investigated_again_once_cooldown_passes(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        h.bridge.handle(alert(1, state="OK"))
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-cooldown"))
        h.bridge.handle(alert(1, state="OK"))
        h.clock.t += 1801
        self.assertEqual(h.bridge.handle(alert(1)), (202, "queued"))
        h.drain()
        self.assertEqual(len(h.prompts), 2)

    def test_refire_that_stays_firing_is_investigated_when_the_cooldown_ends(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        h.bridge.handle(alert(1, state="OK"))
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-cooldown"))
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-cooldown"))
        h.clock.t += 1801
        self.assertEqual(h.bridge.handle(alert(1)), (202, "queued"))
        self.assertEqual(h.bridge.handle(alert(1)), (200, "ignored-duplicate"))

    def test_event_dropped_for_a_full_queue_is_taken_once_there_is_room(self):
        h = Harness()
        for n in (1, 2, 3):
            h.bridge.handle(alert(n))
        self.assertEqual(h.bridge.handle(alert(4)), (200, "dropped-queue-full"))
        h.drain()
        self.assertEqual(h.bridge.handle(alert(4)), (202, "queued"))

    def test_cooldown_per_alert(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        self.assertEqual(h.bridge.handle(alert(2, alertId="a1")), (200, "ignored-cooldown"))
        h.clock.t += 1801
        self.assertEqual(h.bridge.handle(alert(3, alertId="a1")), (202, "queued"))

    def test_cooldown_restarts_when_the_investigation_starts(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.clock.t += 1700
        h.drain()
        h.clock.t += 200
        self.assertEqual(h.bridge.handle(alert(2, alertId="a1")), (200, "ignored-cooldown"))

    def test_coalesced_groups_reach_the_prompt(self):
        h = Harness()
        h.bridge.handle(alert(1, groupKey="pod:a"))
        self.assertEqual(h.bridge.handle(alert(2, alertId="a1", groupKey="pod:b")), (200, "ignored-cooldown"))
        h.drain()
        self.assertEqual(len(h.prompts), 1)
        self.assertIn("pod:a", h.prompts[0])
        self.assertIn("pod:b", h.prompts[0])

    def test_queue_bound_and_one_skip_note_per_cooldown(self):
        h = Harness()
        for n in (1, 2, 3):
            self.assertEqual(h.bridge.handle(alert(n)), (202, "queued"))
        for n in range(4, 44):
            self.assertEqual(h.bridge.handle(alert(n)), (200, "dropped-queue-full"))
        self.assertEqual(len(h.posts), 1)
        self.assertIn("skipped", h.embed()["description"])
        h.clock.t += 1801
        h.bridge.handle(alert(50))
        self.assertEqual(len(h.posts), 2)
        h.drain()
        self.assertEqual(len(h.prompts), 3)

    def test_empty_analysis_is_a_failure(self):
        for value in ("", "   ", None, 7):
            h = Harness(lambda prompt, timeout, value=value: value)
            h.bridge.handle(alert(1))
            h.drain()
            self.assertTrue(h.embed()["title"].startswith("Investigation failed: T1"), value)

    def test_investigate_error_posts_a_short_failure(self):
        def boom(prompt, timeout):
            raise RuntimeError("boom " * 100)

        h = Harness(boom)
        h.bridge.handle(alert(1))
        h.drain()
        self.assertTrue(h.embed()["title"].startswith("Investigation failed"))
        self.assertIn("boom", h.embed()["description"])
        self.assertLess(len(h.embed()["description"]), 300)

    def test_a_failing_post_does_not_stall_the_queue(self):
        def post(message):
            raise OSError("discord down")

        h = Harness(post=post)
        h.bridge.handle(alert(1))
        h.bridge.handle(alert(2))
        h.drain()
        self.assertEqual(len(h.prompts), 2)

    def test_long_analysis_is_truncated_and_title_capped(self):
        h = Harness(lambda prompt, timeout: "word " * 2000)
        h.bridge.handle(alert(1, title="x" * 400))
        h.drain()
        self.assertLessEqual(len(h.embed()["description"]), 3920)
        self.assertLessEqual(len(h.embed()["title"]), 256)

    def test_missing_link_omits_url(self):
        h = Harness()
        h.bridge.handle({"state": "ALERT", "eventId": "e1", "title": "T"})
        h.drain()
        self.assertNotIn("url", h.embed())

    def test_seen_events_expire_and_bookkeeping_is_pruned(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        h.clock.t += 86401
        h.bridge.handle(alert(2))
        self.assertNotIn("e1", h.bridge.seen)
        self.assertNotIn("a1", h.bridge.last_started)


class TimeoutTests(unittest.TestCase):
    def test_timeout_posts_a_note_keeps_the_worker_busy_and_posts_the_late_answer(self):
        release = threading.Event()
        entered = threading.Event()

        def slow(prompt, timeout):
            entered.set()
            release.wait(5)
            return "late answer"

        h = Harness(slow)
        h.bridge.handle(alert(1))
        h.bridge.handle(alert(2))
        worker = threading.Thread(target=h.bridge.run_next, kwargs={"block": False})
        worker.start()
        self.assertTrue(entered.wait(5))
        timer = FakeTimer.instances[-1]
        self.assertEqual(timer.interval, 600)
        timer.function()
        self.assertEqual(len(h.posts), 1)
        self.assertTrue(h.embed()["title"].startswith("Investigation failed: T1"))
        self.assertIn("timed out", h.embed()["description"])
        self.assertTrue(worker.is_alive())
        self.assertEqual(len(h.prompts), 1)
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(h.posts), 2)
        self.assertEqual(h.embed(1)["title"], "Late investigation: T1")
        self.assertEqual(h.embed(1)["description"], "late answer")

    def test_a_late_failure_after_the_timeout_posts_nothing_more(self):
        release = threading.Event()
        entered = threading.Event()

        def slow(prompt, timeout):
            entered.set()
            release.wait(5)
            raise RuntimeError("boom")

        h = Harness(slow)
        h.bridge.handle(alert(1))
        worker = threading.Thread(target=h.bridge.run_next, kwargs={"block": False})
        worker.start()
        self.assertTrue(entered.wait(5))
        FakeTimer.instances[-1].function()
        release.set()
        worker.join(5)
        self.assertEqual(len(h.posts), 1)

    def test_the_hard_ceiling_frees_the_worker_even_if_the_call_never_returns(self):
        release = threading.Event()
        self.addCleanup(release.set)
        h = Harness(lambda prompt, timeout: release.wait(5), config=Config(hard_ceiling_s=0.2))
        h.bridge.handle(alert(1))
        h.bridge.handle(alert(2))
        worker = threading.Thread(target=h.bridge.run_next, kwargs={"block": False})
        worker.start()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(h.embed()["title"].startswith("Investigation failed: T1"))
        self.assertEqual(len(h.bridge.queue), 1)

    def test_timer_is_cancelled_when_the_answer_arrives_in_time(self):
        h = Harness()
        h.bridge.handle(alert(1))
        h.drain()
        self.assertTrue(FakeTimer.instances[-1].cancelled)
        self.assertEqual(len(h.posts), 1)


class TextTests(unittest.TestCase):
    def test_truncate_cuts_at_a_paragraph_boundary(self):
        text = "a" * 60 + "\n\n" + "b" * 60
        self.assertEqual(truncate(text, 100), "a" * 60 + "\n\n_(truncated)_")
        self.assertEqual(truncate("short", 100), "short")
        self.assertLessEqual(len(truncate("x" * 500, 100)), 120)

    def test_build_prompt_carries_the_alert_facts(self):
        prompt = build_prompt(
            {"title": "Container restarted", "groupKey": "pod:a", "value": "3", "threshold": "1",
             "startTime": "2026-12-01T02:00:00Z", "endTime": "2026-12-01T02:05:00Z", "note": "check the limits"},
            ["pod:b", "pod:c"],
        )
        for part in ("Container restarted", "pod:a", "Value 3 against threshold 1",
                     "2026-12-01T02:00:00Z to 2026-12-01T02:05:00Z", "check the limits", "pod:b; pod:c",
                     "under 3000 characters"):
            self.assertIn(part, prompt)
        self.assertIn("the whole cluster", build_prompt({"title": "X"}, []))


class Upstream:
    """A local HTTP server whose behaviour each test scripts."""

    def __init__(self, respond):
        self.requests = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                upstream.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                status, headers, payload = respond(len(upstream.requests))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ClientTests(unittest.TestCase):
    def upstream(self, respond):
        up = Upstream(respond)
        self.addCleanup(up.close)
        return up

    def test_holmes_client_sends_the_question_and_key_and_returns_the_analysis(self):
        up = self.upstream(lambda n: (200, {"Content-Type": "application/json"},
                                      json.dumps({"analysis": "found it", "tool_calls": []}).encode()))
        self.assertEqual(holmes_investigator(up.url + "/api/chat", "k")("why?", 5), "found it")
        request = up.requests[0]
        self.assertEqual(request["path"], "/api/chat")
        self.assertEqual(request["headers"]["x-api-key"], "k")
        self.assertEqual(json.loads(request["body"]), {"ask": "why?"})

    def test_holmes_client_raises_on_a_non_200_with_the_status(self):
        up = self.upstream(lambda n: (401, {}, b'{"detail":"Invalid or missing API key"}'))
        with self.assertRaisesRegex(RuntimeError, "401"):
            holmes_investigator(up.url + "/api/chat", "k")("q", 5)

    def test_holmes_client_raises_on_a_body_that_is_not_json(self):
        up = self.upstream(lambda n: (200, {}, b"<html>"))
        with self.assertRaisesRegex(RuntimeError, "not JSON"):
            holmes_investigator(up.url + "/api/chat", "k")("q", 5)

    def test_holmes_client_raises_when_unreachable(self):
        with self.assertRaisesRegex(RuntimeError, "unreachable"):
            holmes_investigator("http://127.0.0.1:1/api/chat", "k")("q", 2)

    def test_discord_429_is_retried_once_after_retry_after(self):
        sleeps = []
        up = self.upstream(lambda n: (429, {"Retry-After": "1"}, b"") if n == 1 else (204, {}, b""))
        discord_poster(up.url + "/hook", sleep=sleeps.append)({"content": "x"})
        self.assertEqual(len(up.requests), 2)
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(json.loads(up.requests[0]["body"]), {"content": "x"})

    def test_discord_retry_wait_is_capped_and_gives_up_quietly(self):
        sleeps = []
        up = self.upstream(lambda n: (429, {"Retry-After": "600"}, b""))
        discord_poster(up.url + "/hook", sleep=sleeps.append)({"content": "x"})
        self.assertEqual(len(up.requests), 2)
        self.assertEqual(sleeps, [10.0])

    def test_discord_4xx_is_not_retried(self):
        up = self.upstream(lambda n: (400, {}, b"bad embed"))
        discord_poster(up.url + "/hook", sleep=lambda s: None)({"content": "x"})
        self.assertEqual(len(up.requests), 1)

    def test_discord_network_error_is_retried_once_and_does_not_raise(self):
        sleeps = []
        discord_poster("http://127.0.0.1:1/hook", sleep=sleeps.append)({"content": "x"})
        self.assertEqual(len(sleeps), 1)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.logs = []
        handler = make_handler(self.h.bridge, "tok", self.logs.append)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method, data=body)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_healthz(self):
        self.assertEqual(self.call("GET", "/healthz")[0], 200)

    def test_valid_post_is_queued(self):
        self.assertEqual(self.call("POST", "/hyperdx/tok", json.dumps(alert(1)).encode()), (202, {"action": "queued"}))
        self.h.drain()
        self.assertEqual(len(self.h.prompts), 1)

    def test_wrong_token_or_method_is_404(self):
        self.assertEqual(self.call("POST", "/hyperdx/nope", json.dumps(alert(1)).encode())[0], 404)
        self.assertEqual(self.call("POST", "/hyperdx/tok/extra", json.dumps(alert(1)).encode())[0], 404)
        self.assertEqual(self.call("GET", "/hyperdx/tok")[0], 404)
        self.h.drain()
        self.assertEqual(self.h.prompts, [])

    def test_malformed_json_is_400(self):
        self.assertEqual(self.call("POST", "/hyperdx/tok", b'{"title": "a"b"}')[0], 400)

    def test_oversized_body_is_413(self):
        body = json.dumps(alert(1, body="x" * 300_000)).encode()
        self.assertEqual(self.call("POST", "/hyperdx/tok", body)[0], 413)

    def test_the_token_never_reaches_the_log(self):
        self.call("POST", "/hyperdx/tok", json.dumps(alert(1)).encode())
        self.call("POST", "/hyperdx/tok", b"{")
        self.assertNotIn("tok", json.dumps(self.logs))
        self.assertTrue(self.logs)


class ConfigTests(unittest.TestCase):
    def test_config_from_env_overrides_and_keeps_the_ceiling_above_the_timeout(self):
        config = bridge.config_from_env({"TIMEOUT_S": "1200", "QUEUE_MAX": "5", "COOLDOWN_S": "junk"})
        self.assertEqual(config.timeout_s, 1200)
        self.assertEqual(config.queue_max, 5)
        self.assertEqual(config.cooldown_s, 1800)
        self.assertEqual(config.hard_ceiling_s, 1800)
        self.assertEqual(bridge.config_from_env({}), Config())


if __name__ == "__main__":
    unittest.main()

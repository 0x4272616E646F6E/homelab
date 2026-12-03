import io
import json
import os
import re
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

import apply
from apply import ApiError, list_all, make_api, reconcile

BODIES = {"discord": "discord-template", "investigator": "investigator-template"}
DISCORD_URL = "https://discord.test/api/webhooks/1/secret-discord"
BRIDGE_URL = "http://alert-bridge.monitoring.svc.cluster.local:8080/hyperdx/secret-token"


def definition(name, source="Logs", **extra):
    return {"name": name, "interval": "5m", "thresholdType": "above", "threshold": 1,
            "chartConfig": {"displayType": "line", "source": source, "select": [{"aggFn": "count"}]}} | extra


class FakeApi:
    def __init__(self, webhooks=(), alerts=(), fail=None):
        self.sources = [{"id": "src-logs", "name": "Logs"}, {"id": "src-metrics", "name": "Metrics"}]
        self.webhooks = [dict(w) for w in webhooks]
        self.alerts = [dict(a) for a in alerts]
        self.fail = fail or (lambda method, path, body: None)
        self.writes = []
        self.next_id = 1

    def __call__(self, method, path, body=None):
        url = urlparse(path)
        parts = url.path.strip("/").split("/")
        store = {"sources": self.sources, "webhooks": self.webhooks, "alerts": self.alerts}[parts[0]]
        if method == "GET":
            query = parse_qs(url.query)
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            return {"data": store[offset:offset + limit]}
        self.writes.append((method, url.path, body))
        error = self.fail(method, url.path, body)
        if error:
            raise ApiError(error)
        if method == "POST":
            item = dict(body) | {"id": f"new-{self.next_id}"}
            self.next_id += 1
            store.append(item)
            return {"data": item}
        index = next(i for i, item in enumerate(store) if item["id"] == parts[1])
        if method == "DELETE":
            del store[index]
            return {}
        store[index] = dict(body) | {"id": parts[1]}
        return {"data": store[index]}

    def alert(self, name):
        return next(a for a in self.alerts if a["name"] == name)


def run(api, definitions, bridge_url=BRIDGE_URL, dry_run=False):
    lines = []
    failures = reconcile(api, definitions, BODIES, DISCORD_URL, bridge_url, dry_run=dry_run, out=lines.append)
    return failures, lines


class ReconcileTests(unittest.TestCase):
    def test_first_run_creates_both_webhooks_and_alerts_with_two_channels(self):
        api = FakeApi()
        failures, lines = run(api, [definition("A"), definition("B", source="Metrics")])
        self.assertEqual(failures, 0)
        discord = next(w for w in api.webhooks if w["name"] == "Discord")
        investigator = next(w for w in api.webhooks if w["name"] == "Investigator")
        self.assertEqual((discord["service"], discord["url"], discord["body"]),
                         ("generic", DISCORD_URL, "discord-template"))
        self.assertEqual((investigator["url"], investigator["body"]), (BRIDGE_URL, "investigator-template"))
        a = api.alert("A")
        self.assertEqual(a["channel"], {"type": "webhook", "webhookId": discord["id"]})
        self.assertEqual(a["channels"], [{"type": "webhook", "webhookId": discord["id"]},
                                         {"type": "webhook", "webhookId": investigator["id"]}])
        self.assertEqual(a["source"], "inline")
        self.assertEqual(a["tags"], ["git-managed"])
        self.assertEqual(a["chartConfig"], {"displayType": "line", "select": [{"aggFn": "count"}],
                                            "name": "A", "sourceId": "src-logs"})
        self.assertEqual(api.alert("B")["chartConfig"]["sourceId"], "src-metrics")
        self.assertIn("webhook created: Investigator", lines)
        self.assertIn("alert created: A", lines)

    def test_existing_webhooks_and_managed_alerts_are_updated_in_place(self):
        api = FakeApi(
            webhooks=[{"id": "w1", "name": "Discord", "service": "generic", "url": "old"},
                      {"id": "w2", "name": "Discord", "service": "slack", "url": "other"}],
            alerts=[{"id": "a1", "name": "A", "tags": ["git-managed"], "threshold": 99}],
        )
        failures, lines = run(api, [definition("A")], bridge_url=None)
        self.assertEqual(failures, 0)
        self.assertEqual(next(w for w in api.webhooks if w["id"] == "w1")["url"], DISCORD_URL)
        self.assertEqual(next(w for w in api.webhooks if w["id"] == "w2")["url"], "other")
        self.assertEqual(len(api.alerts), 1)
        self.assertEqual(api.alert("A")["id"], "a1")
        self.assertEqual(api.alert("A")["threshold"], 1)
        self.assertIn("alert updated: A", lines)

    def test_without_a_bridge_url_only_discord_is_used_and_investigator_is_left_alone(self):
        api = FakeApi(webhooks=[{"id": "w9", "name": "Investigator", "service": "generic", "url": "keep"}])
        failures, _ = run(api, [definition("A")], bridge_url=None)
        self.assertEqual(failures, 0)
        self.assertEqual(next(w for w in api.webhooks if w["id"] == "w9")["url"], "keep")
        self.assertEqual(len(api.alert("A")["channels"]), 1)
        self.assertEqual(api.alert("A")["channels"][0], api.alert("A")["channel"])

    def test_removed_managed_alerts_are_deleted_and_unmanaged_ones_are_untouched(self):
        api = FakeApi(alerts=[
            {"id": "a1", "name": "Gone", "tags": ["git-managed"]},
            {"id": "a2", "name": "Manual", "tags": []},
            {"id": "a3", "name": "A"},
        ])
        failures, lines = run(api, [definition("A")])
        self.assertEqual(failures, 0)
        self.assertEqual(sorted(a["id"] for a in api.alerts if a["name"] != "A" or a["id"] == "a3"), ["a2", "a3"])
        self.assertEqual(len([a for a in api.alerts if a["name"] == "A"]), 2)
        self.assertIn("alert deleted: Gone", lines)

    def test_unknown_source_fails_that_alert_only(self):
        api = FakeApi()
        failures, lines = run(api, [definition("Bad", source="Nope"), definition("Good")])
        self.assertEqual(failures, 1)
        self.assertEqual([a["name"] for a in api.alerts], ["Good"])
        self.assertTrue(any("Bad" in line and "Nope" in line and "Logs" in line for line in lines))

    def test_definition_without_a_chart_config_fails_that_alert_only(self):
        api = FakeApi()
        failures, lines = run(api, [{"name": "Broken"}, definition("Good")])
        self.assertEqual(failures, 1)
        self.assertEqual([a["name"] for a in api.alerts], ["Good"])
        self.assertTrue(any(line.startswith("alert failed: Broken") for line in lines))

    def test_duplicate_names_abort_before_any_write(self):
        api = FakeApi()
        with self.assertRaisesRegex(ValueError, "duplicate alert name: A"):
            run(api, [definition("A"), definition("A")])
        self.assertEqual(api.writes, [])

    def test_investigator_webhook_failure_leaves_the_alerts_untouched(self):
        existing = {"id": "a1", "name": "A", "tags": ["git-managed"], "channels": ["discord", "investigator"]}
        api = FakeApi(alerts=[existing, {"id": "a2", "name": "Gone", "tags": ["git-managed"]}],
                      fail=lambda method, path, body:
                      "400 Body validation failed" if body and body.get("name") == "Investigator" else None)
        failures, lines = run(api, [definition("A")])
        self.assertEqual(failures, 1)
        self.assertEqual(api.alerts[0], existing)
        self.assertEqual(len(api.alerts), 2)
        self.assertFalse(any(path.startswith("/alerts") for _, path, _ in api.writes))
        self.assertTrue(any("Investigator" in line and "failed" in line for line in lines))

    def test_one_alert_write_failing_does_not_stop_the_others_or_the_deletes(self):
        api = FakeApi(alerts=[{"id": "a1", "name": "Gone", "tags": ["git-managed"]}],
                      fail=lambda method, path, body: "500 boom" if body and body.get("name") == "A" else None)
        failures, lines = run(api, [definition("A"), definition("B")])
        self.assertEqual(failures, 1)
        self.assertEqual([a["name"] for a in api.alerts], ["B"])
        self.assertTrue(any(line.startswith("alert failed: A") for line in lines))

    def test_dry_run_writes_nothing(self):
        api = FakeApi(alerts=[{"id": "a1", "name": "Gone", "tags": ["git-managed"]}])
        failures, lines = run(api, [definition("A")], dry_run=True)
        self.assertEqual(failures, 0)
        self.assertEqual(api.writes, [])
        self.assertIn("webhook created: Investigator", lines)
        self.assertIn("alert deleted: Gone", lines)

    def test_secrets_never_reach_the_output(self):
        api = FakeApi(fail=lambda method, path, body: f"400 invalid url {BRIDGE_URL} and {DISCORD_URL}")
        _, lines = run(api, [definition("A")])
        text = "\n".join(lines)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("secret-discord", text)

    def test_list_all_pages_through_results(self):
        api = FakeApi(alerts=[{"id": f"a{i}", "name": f"n{i}"} for i in range(250)])
        self.assertEqual(len(list_all(api, "/alerts")), 250)


class Upstream:
    def __init__(self, status, payload):
        self.requests = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                length = int(self.headers.get("Content-Length", "0"))
                upstream.requests.append({"method": self.command, "path": self.path,
                                          "auth": self.headers.get("Authorization"),
                                          "body": self.rfile.read(length)})
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v2/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ApiTests(unittest.TestCase):
    def upstream(self, status, payload):
        up = Upstream(status, payload)
        self.addCleanup(up.close)
        return up

    def test_api_sends_bearer_and_json_and_parses_the_reply(self):
        up = self.upstream(200, b'{"data": {"id": "x"}}')
        self.assertEqual(make_api(up.url, "key")("PUT", "/alerts/x", {"a": 1}), {"data": {"id": "x"}})
        request = up.requests[0]
        self.assertEqual((request["method"], request["path"], request["auth"]), ("PUT", "/api/v2/alerts/x", "Bearer key"))
        self.assertEqual(json.loads(request["body"]), {"a": 1})

    def test_api_returns_empty_dict_for_an_empty_body(self):
        up = self.upstream(200, b"")
        self.assertEqual(make_api(up.url, "key")("DELETE", "/alerts/x"), {})

    def test_api_raises_with_method_path_and_status(self):
        up = self.upstream(400, b'{"message":"Body validation failed"}')
        with self.assertRaisesRegex(ApiError, re.escape("PUT /alerts/x -> 400") + ".*Body validation failed"):
            make_api(up.url, "key")("PUT", "/alerts/x", {})

    def test_api_raises_when_unreachable(self):
        with self.assertRaisesRegex(ApiError, "GET /sources"):
            make_api("http://127.0.0.1:1/api/v2", "key", timeout=2)("GET", "/sources")


class EnvTests(unittest.TestCase):
    def test_bridge_url_is_built_only_when_a_token_is_set(self):
        self.assertIsNone(apply.bridge_url_from_env({}))
        self.assertIsNone(apply.bridge_url_from_env({"BRIDGE_URL": "http://b/hyperdx"}))
        self.assertEqual(apply.bridge_url_from_env({"BRIDGE_URL": "http://b/hyperdx//", "BRIDGE_TOKEN": "t"}),
                         "http://b/hyperdx/t")
        with self.assertRaisesRegex(KeyError, "BRIDGE_URL"):
            apply.bridge_url_from_env({"BRIDGE_TOKEN": "t"})
        with self.assertRaisesRegex(KeyError, "BRIDGE_URL"):
            apply.bridge_url_from_env({"BRIDGE_TOKEN": "t", "BRIDGE_URL": ""})

    def test_required_values_must_be_set_and_non_empty(self):
        self.assertEqual(apply.require({"A": "x"}, "A"), "x")
        for env in ({}, {"A": ""}):
            with self.assertRaisesRegex(KeyError, "A"):
                apply.require(env, "A")

    def test_main_fails_fast_on_an_empty_secret(self):
        env = {"HYPERDX_API_URL": "http://h", "HYPERDX_ACCESS_KEY": "", "DISCORD_WEBHOOK_URL": "https://d"}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(stderr):
            self.assertEqual(apply.main(), 1)
        self.assertIn("HYPERDX_ACCESS_KEY is not set", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

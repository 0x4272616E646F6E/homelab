"""Bridge from HyperDX alert webhooks to HolmesGPT investigations posted on Discord.

Stdlib only, so it runs on a stock python image with no build step.

  POST /hyperdx/<token>   one HyperDX alert notification (investigator-body.hbs)
  GET  /healthz

Each firing event is investigated once: one question to HolmesGPT's /api/chat,
the answer posted to the Discord webhook as a follow-up to the alert. A single
worker runs investigations one at a time so they never hold more than one model
slot, and grouped alerts collapse to one investigation per alert per cooldown.
"""

import hmac
import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COLOR_INVESTIGATION = 5793266
COLOR_FAILED = 9807270
MAX_BODY = 256 * 1024
MAX_DRAIN = 1 << 20
DISCORD_RETRY_CAP_S = 10.0
TRUNCATED = "\n\n_(truncated)_"
USER_AGENT = "alert-bridge/1.0"

log = logging.getLogger("alert-bridge")


@dataclass(frozen=True)
class Config:
    cooldown_s: float = 1800
    event_ttl_s: float = 86400
    queue_max: int = 3
    timeout_s: float = 600
    hard_ceiling_s: float = 900
    max_chars: int = 3900


def config_from_env(env):
    def number(name, fallback, kind=float):
        try:
            value = kind(env[name])
        except (KeyError, ValueError):
            return fallback
        return value if value > 0 else fallback

    default = Config()
    timeout_s = number("TIMEOUT_S", default.timeout_s)
    return Config(
        cooldown_s=number("COOLDOWN_S", default.cooldown_s),
        queue_max=number("QUEUE_MAX", default.queue_max, int),
        timeout_s=timeout_s,
        hard_ceiling_s=max(default.hard_ceiling_s, timeout_s * 1.5),
    )


def truncate(text, max_chars):
    if len(text) <= max_chars:
        return text
    paragraph = text.rfind("\n\n", 0, max_chars)
    cut = paragraph if paragraph >= max_chars / 2 else max_chars
    return text[:cut].rstrip() + TRUNCATED


def build_prompt(alert, coalesced):
    lines = [
        "A HyperDX alert fired on a single-node Kubernetes cluster. Investigate it read-only and find the most likely cause.",
        "",
        f"Alert: {alert.get('title')}",
        f"Fired for: {alert.get('groupKey') or 'the whole cluster'}",
        f"Value {alert.get('value')} against threshold {alert.get('threshold')}",
        f"Window (UTC): {alert.get('startTime')} to {alert.get('endTime')}",
    ]
    if alert.get("note"):
        lines.append(str(alert["note"]))
    if coalesced:
        lines.append("The same alert also fired for: " + "; ".join(coalesced))
    lines += [
        "",
        "Check the affected workload's state, events and logs, and use the ClickHouse tools for metrics and logs "
        "around the window. Answer in under 3000 characters: the most likely cause first, then the evidence for it, "
        "then what you could not determine.",
    ]
    return "\n".join(lines)


def embed(title, link, description, color):
    body = {"title": title[:256], "description": description, "color": color}
    if link:
        body["url"] = link
    return {"username": "HolmesGPT", "embeds": [body]}


def log_json(entry):
    log.info(json.dumps(entry))


class Bridge:
    def __init__(self, config, investigate, post_discord, now=time.monotonic, timer=threading.Timer, log=log_json):
        self.config = config
        self.investigate = investigate
        self.post_discord = post_discord
        self.now = now
        self.timer = timer
        self.log = log
        self.seen = {}
        self.last_started = {}
        self.last_skip_note = None
        self.queue = deque()
        self.ready = threading.Condition()

    def post(self, message):
        try:
            self.post_discord(message)
        except Exception as e:
            self.log({"event": "discord-error", "error": str(e)[:200]})

    def post_failed(self, alert, reason):
        self.post(embed(f"Investigation failed: {alert['title']}", alert.get("link"),
                        f"The investigation failed: {reason[:200]}", COLOR_FAILED))

    def handle(self, payload):
        if (not isinstance(payload, dict) or not isinstance(payload.get("eventId"), str) or not payload["eventId"]
                or not isinstance(payload.get("state"), str)):
            self.log({"event": "received", "action": "invalid"})
            return 400, "invalid"
        alert = payload | {"alertId": payload.get("alertId") or payload["eventId"],
                           "title": str(payload.get("title") or "alert")}
        skip_note = False
        with self.ready:
            if alert["state"] != "ALERT":
                self.seen.pop(alert["eventId"], None)
                action = self.resolve(alert)
            else:
                action = self.decide(alert)
                if action == "dropped-queue-full":
                    t = self.now()
                    if self.last_skip_note is None or t - self.last_skip_note > self.config.cooldown_s:
                        self.last_skip_note = t
                        skip_note = True
        if skip_note:
            self.post(embed("Investigations skipped", alert.get("link"),
                            "New alerts are being skipped because the investigation queue is full.", COLOR_FAILED))
        self.log({"event": "received", "eventId": alert["eventId"], "alertId": alert["alertId"], "action": action})
        return (202 if action == "queued" else 200), action

    def decide(self, alert):
        t = self.now()
        for event_id in [k for k, at in self.seen.items() if t - at > self.config.event_ttl_s]:
            del self.seen[event_id]
        for alert_id in [k for k, at in self.last_started.items() if t - at > self.config.cooldown_s]:
            del self.last_started[alert_id]
        if alert["eventId"] in self.seen:
            return "ignored-duplicate"

        for item in self.queue:
            if item["alertId"] == alert["alertId"]:
                self.seen[alert["eventId"]] = t
                item["events"][alert["eventId"]] = alert
                return "ignored-cooldown"
        if alert["alertId"] in self.last_started:
            return "ignored-cooldown"
        if len(self.queue) >= self.config.queue_max:
            return "dropped-queue-full"
        self.seen[alert["eventId"]] = t
        self.last_started[alert["alertId"]] = t
        self.queue.append({"alertId": alert["alertId"], "events": {alert["eventId"]: alert}})
        self.ready.notify()
        return "queued"

    def resolve(self, alert):
        for item in self.queue:
            if alert["eventId"] in item["events"]:
                del item["events"][alert["eventId"]]
                if item["events"]:
                    return "resolved-coalesced"
                self.queue.remove(item)
                self.last_started.pop(item["alertId"], None)
                return "cancelled-resolved"
        return "ignored-resolved"

    def run_next(self, block=True):
        with self.ready:
            while not self.queue:
                if not block:
                    return False
                self.ready.wait()
            item = self.queue.popleft()
            self.last_started[item["alertId"]] = self.now()
            alert, *rest = item["events"].values()
            coalesced = []
            for other in rest:
                group = other.get("groupKey")
                if group and group != alert.get("groupKey") and str(group) not in coalesced:
                    coalesced.append(str(group))
        self.run(alert, coalesced)
        return True

    def run(self, alert, coalesced):
        started = self.now()
        self.log({"event": "started", "eventId": alert["eventId"], "alertId": alert["alertId"]})
        state = {"finished": False, "timed_out": False}
        lock = threading.Lock()

        def on_timeout():
            with lock:
                if state["finished"]:
                    return
                state["timed_out"] = True
            self.post_failed(alert, f"timed out after {round(self.config.timeout_s / 60)} minutes")

        timer = self.timer(self.config.timeout_s, on_timeout)
        timer.daemon = True
        timer.start()
        result = {}
        done = threading.Event()
        prompt = build_prompt(alert, coalesced)

        def call():
            try:
                result["analysis"] = self.investigate(prompt, self.config.hard_ceiling_s)
            except Exception as e:
                result["error"] = e
            finally:
                done.set()

        threading.Thread(target=call, daemon=True, name="investigation").start()
        completed = done.wait(self.config.hard_ceiling_s)
        with lock:
            state["finished"] = True
            timed_out = state["timed_out"]
        timer.cancel()

        analysis, error = result.get("analysis"), result.get("error")
        usable = isinstance(analysis, str) and analysis.strip()
        if not completed:
            outcome = "abandoned"
            if not timed_out:
                self.post_failed(alert, f"no answer after {round(self.config.hard_ceiling_s / 60)} minutes")
        elif timed_out and not usable:
            outcome = "timeout"
        elif error is not None:
            outcome = "error"
            self.post_failed(alert, str(error))
        elif not usable:
            outcome = "empty"
            self.post_failed(alert, "HolmesGPT returned no analysis")
        else:
            outcome = "posted-late" if timed_out else "posted"
            prefix = "Late investigation" if timed_out else "Investigation"
            self.post(embed(f"{prefix}: {alert['title']}", alert.get("link"),
                            truncate(analysis.strip(), self.config.max_chars), COLOR_INVESTIGATION))
        self.log({"event": "finished", "eventId": alert["eventId"], "alertId": alert["alertId"],
                  "outcome": outcome, "seconds": round(self.now() - started)})


def holmes_investigator(url, api_key):
    def investigate(prompt, timeout):
        req = urllib.request.Request(
            url,
            method="POST",
            data=json.dumps({"ask": prompt}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": api_key, "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:150]
            e.close()
            raise RuntimeError(f"HolmesGPT answered {e.code}: {detail}") from e
        except ValueError as e:
            raise RuntimeError("HolmesGPT returned a response that is not JSON") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise RuntimeError(f"HolmesGPT unreachable: {e}") from e
        return data.get("analysis") if isinstance(data, dict) else None

    return investigate


def discord_poster(url, sleep=time.sleep, log=log_json):
    def retry_wait(headers):
        try:
            wait = float(headers.get("Retry-After"))
        except (TypeError, ValueError):
            wait = 1.0
        return min(wait if wait > 0 else 1.0, DISCORD_RETRY_CAP_S)

    def post(message):
        req = urllib.request.Request(
            url,
            method="POST",
            data=json.dumps(message).encode(),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        for attempt in (0, 1):
            try:
                with urllib.request.urlopen(req, timeout=30):
                    return
            except urllib.error.HTTPError as e:
                log({"event": "discord-error", "status": e.code, "attempt": attempt})
                wait = retry_wait(e.headers)
                e.close()
                if e.code != 429 and e.code < 500:
                    return
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log({"event": "discord-error", "error": str(e)[:200], "attempt": attempt})
                wait = 1.0
            if attempt == 0:
                sleep(wait)

    return post


def make_handler(bridge, token, log=log_json):
    path = f"/hyperdx/{token}"

    class Handler(BaseHTTPRequestHandler):
        server_version = "alert-bridge"
        timeout = 30

        def log_message(self, fmt, *args):
            pass

        def send_json(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                return self.send_json(200, {"ok": True})
            self.send_json(404, {"error": "not found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.close_connection = True
                return self.send_json(400, {"error": "Content-Length required"})
            if length < 0 or length > MAX_DRAIN:
                self.close_connection = True
                return self.send_json(413, {"error": "body too large"})
            raw = self.rfile.read(length)
            if not hmac.compare_digest(self.path.encode(), path.encode()):
                return self.send_json(404, {"error": "not found"})
            if length > MAX_BODY:
                return self.send_json(413, {"error": "body too large"})
            try:
                payload = json.loads(raw)
            except ValueError:
                log({"event": "received", "action": "malformed-json"})
                return self.send_json(400, {"error": "malformed JSON"})
            status, action = bridge.handle(payload)
            self.send_json(status, {"action": action})

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    port = int(os.environ.get("PORT", "8080"))
    bridge = Bridge(
        config_from_env(os.environ),
        holmes_investigator(
            os.environ.get("HOLMES_URL", "http://holmes-holmes.monitoring.svc.cluster.local/api/chat"),
            os.environ["HOLMES_API_KEY"],
        ),
        discord_poster(os.environ["DISCORD_WEBHOOK_URL"]),
    )

    def work():
        while True:
            try:
                bridge.run_next()
            except Exception as e:
                log_json({"event": "worker-error", "error": str(e)[:200]})

    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    threading.Thread(target=work, daemon=True, name="worker").start()
    ThreadingHTTPServer.daemon_threads = True
    log_json({"event": "listening", "port": port})
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(bridge, os.environ["BRIDGE_TOKEN"])).serve_forever()


if __name__ == "__main__":
    main()

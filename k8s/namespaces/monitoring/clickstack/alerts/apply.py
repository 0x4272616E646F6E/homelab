"""Reconcile HyperDX alerts and their webhooks from alerts.json through the external API.

Stdlib only, so it runs on a stock python image with no build step. Owns only
alerts tagged git-managed: matched by name, updated in place, deleted when they
are removed from alerts.json.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

MANAGED_TAG = "git-managed"
DISCORD_WEBHOOK = "Discord"
INVESTIGATOR_WEBHOOK = "Investigator"
PAGE_SIZE = 100
REDACTED = "<redacted>"


class ApiError(Exception):
    pass


def make_api(base_url, access_key, timeout=30):
    base_url = base_url.rstrip("/")

    def api(method, path, body=None):
        req = urllib.request.Request(
            base_url + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {access_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:2000]
            e.close()
            raise ApiError(f"{method} {path} -> {e.code} {detail}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ApiError(f"{method} {path} -> {e}") from e
        return json.loads(text) if text else {}

    return api


def list_all(api, path):
    items, offset = [], 0
    while True:
        page = api("GET", f"{path}?limit={PAGE_SIZE}&offset={offset}")["data"]
        items += page
        if len(page) < PAGE_SIZE:
            return items
        offset += PAGE_SIZE


def to_payload(definition, source_ids, webhook_ids):
    chart_config = dict(definition["chartConfig"])
    source = chart_config.pop("source")
    if source not in source_ids:
        raise ValueError(f'unknown source "{source}" (have: {", ".join(source_ids)})')
    channels = [{"type": "webhook", "webhookId": webhook_id} for webhook_id in webhook_ids]
    return definition | {
        "source": "inline",
        "tags": [MANAGED_TAG],
        "channel": channels[0],
        "channels": channels,
        "chartConfig": chart_config | {"name": definition["name"], "sourceId": source_ids[source]},
    }


def reconcile(api, definitions, bodies, discord_url, bridge_url=None, dry_run=False, out=print):
    """Apply webhooks and alerts; returns the number of things that failed."""
    secrets = [s for s in (discord_url, bridge_url, bridge_url and bridge_url.rsplit("/", 1)[-1]) if s]

    def say(line):
        for secret in secrets:
            line = line.replace(secret, REDACTED)
        out(line)

    def write(method, path, body=None):
        if dry_run:
            return {"data": {"id": "dry-run"}}
        return api(method, path, body)

    def apply_webhook(webhooks, name, url, body):
        desired = {"name": name, "service": "generic", "url": url, "description": "Managed from git", "body": body}
        existing = next((w for w in webhooks if w["name"] == name and w.get("service") == "generic"), None)
        if existing:
            write("PUT", f"/webhooks/{existing['id']}", desired)
            say(f"webhook updated: {name}")
            return existing["id"]
        created = write("POST", "/webhooks", desired)
        say(f"webhook created: {name}")
        return created["data"]["id"]

    names = [d["name"] for d in definitions]
    duplicate = next((n for i, n in enumerate(names) if n in names[:i]), None)
    if duplicate:
        raise ValueError(f"duplicate alert name: {duplicate}")

    failed = 0
    source_ids = {s["name"]: s["id"] for s in list_all(api, "/sources")}
    webhooks = list_all(api, "/webhooks")
    try:
        webhook_ids = [apply_webhook(webhooks, DISCORD_WEBHOOK, discord_url, bodies["discord"])]
    except ApiError as e:
        say(f"webhook failed: {DISCORD_WEBHOOK}: {e}")
        return 1
    if bridge_url:
        try:
            webhook_ids.append(apply_webhook(webhooks, INVESTIGATOR_WEBHOOK, bridge_url, bodies["investigator"]))
        except ApiError as e:
            say(f"webhook failed: {INVESTIGATOR_WEBHOOK}: {e}")
            return 1

    managed = [a for a in list_all(api, "/alerts") if MANAGED_TAG in (a.get("tags") or [])]
    for definition in definitions:
        name = definition["name"]
        try:
            payload = to_payload(definition, source_ids, webhook_ids)
            existing = next((a for a in managed if a["name"] == name), None)
            if existing:
                write("PUT", f"/alerts/{existing['id']}", payload)
                say(f"alert updated: {name}")
            else:
                write("POST", "/alerts", payload)
                say(f"alert created: {name}")
        except KeyError as e:
            failed += 1
            say(f"alert failed: {name}: missing {e.args[0]}")
        except (ApiError, ValueError) as e:
            failed += 1
            say(f"alert failed: {name}: {e}")

    for alert in managed:
        if alert["name"] in names:
            continue
        try:
            write("DELETE", f"/alerts/{alert['id']}")
            say(f"alert deleted: {alert['name']}")
        except ApiError as e:
            failed += 1
            say(f"alert failed: {alert['name']}: {e}")
    return failed


def require(env, name):
    value = env.get(name)
    if not value:
        raise KeyError(name)
    return value


def bridge_url_from_env(env):
    token = env.get("BRIDGE_TOKEN")
    if not token:
        return None
    return f"{require(env, 'BRIDGE_URL').rstrip('/')}/{token}"


def main():
    directory = Path(os.environ.get("ALERTS_DIR") or Path(__file__).parent)
    try:
        failed = reconcile(
            make_api(require(os.environ, "HYPERDX_API_URL"), require(os.environ, "HYPERDX_ACCESS_KEY")),
            json.loads((directory / "alerts.json").read_text()),
            {"discord": (directory / "discord-body.hbs").read_text(),
             "investigator": (directory / "investigator-body.hbs").read_text()},
            require(os.environ, "DISCORD_WEBHOOK_URL"),
            bridge_url_from_env(os.environ),
            dry_run=os.environ.get("DRY_RUN") == "true",
        )
    except KeyError as e:
        print(f"{e.args[0]} is not set", file=sys.stderr)
        return 1
    except (ApiError, ValueError, OSError) as e:
        message = str(e)
        for name in ("DISCORD_WEBHOOK_URL", "BRIDGE_TOKEN", "HYPERDX_ACCESS_KEY"):
            if os.environ.get(name):
                message = message.replace(os.environ[name], REDACTED)
        print(message, file=sys.stderr)
        return 1
    if failed:
        print(f"{failed} item(s) failed to apply", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

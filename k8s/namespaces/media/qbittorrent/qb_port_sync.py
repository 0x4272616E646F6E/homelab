"""qBittorrent NAT-PMP port forward sync.

Refreshes the ProtonVPN NAT-PMP port mapping with natpmpc and keeps
qBittorrent's listen port on the mapped port. Stdlib only.
"""

import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

MAPPED_PORT = re.compile(r"Mapped public port (\d+)")
TIMEOUT = 30


def say(line):
    print(line, flush=True)


def warn(line):
    print(line, file=sys.stderr, flush=True)


def parse_port(output):
    match = MAPPED_PORT.search(output)
    return int(match.group(1)) if match else 0


def get_forwarded_port(gateway, lease, run=subprocess.run):
    try:
        result = run(["natpmpc", "-a", "1", "0", "udp", str(lease), "-g", gateway],
                     capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        warn(f"[qb-sync] ERROR: natpmpc failed: {e}")
        return 0
    if result.returncode != 0:
        warn(f"[qb-sync] ERROR: natpmpc exited with {result.returncode}")
        return 0
    port = parse_port(result.stdout)
    if not port:
        warn("[qb-sync] ERROR: no port in natpmpc output")
    return port


def post_form(url, fields, cookie=""):
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, method="POST", data=urllib.parse.urlencode(fields).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode(), resp.headers


def qb_login(base, user, password):
    body, headers = post_form(f"{base}/auth/login", {"username": user, "password": password})
    if body.strip() != "Ok.":
        raise RuntimeError("qB auth failed")
    return (headers.get("Set-Cookie") or "").split(";", 1)[0]


def qb_set_listen_port(base, port, cookie):
    post_form(f"{base}/app/setPreferences", {"json": json.dumps({"listen_port": port})}, cookie)


def write_state(path, port):
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(str(port))
    except OSError as e:
        warn(f"[qb-sync] warn: cannot write state file: {e}")


def sync_once(port, last_port, set_port, state_file, out=say):
    """Apply one NAT-PMP reading; returns the port qBittorrent is now known to use."""
    if port <= 0:
        out("[qb-sync] no NAT-PMP reply; will retry")
        return last_port
    if port == last_port:
        out(f"[qb-sync] port unchanged: {port}")
        return last_port
    out(f"[qb-sync] new forwarded port: {port}")
    try:
        set_port(port)
    except (OSError, RuntimeError, http.client.HTTPException) as e:
        out(f"[qb-sync] ERROR updating qB: {e}")
        return last_port
    write_state(state_file, port)
    out("[qb-sync] qBittorrent updated OK")
    return port


def settings_from_env(env):
    lease = int(env.get("LEASE") or "60")
    return {
        "gateway": env.get("GATEWAY") or "10.2.0.1",
        "lease": lease,
        "refresh": max(10, lease - 15),
        "base": f"http://{env.get('QB_HOST') or '127.0.0.1'}:{env.get('QB_PORT') or '8080'}/api/v2",
        "user": env.get("QB_USER") or "",
        "password": env.get("QB_PASS") or "",
        "state_file": env.get("STATE_FILE") or "/run/protonvpn-forwarded-port",
    }


def main():
    settings = settings_from_env(os.environ)
    cookie = ""
    if settings["user"] and settings["password"]:
        try:
            cookie = qb_login(settings["base"], settings["user"], settings["password"])
        except (OSError, RuntimeError, http.client.HTTPException) as e:
            warn(f"[qb-sync] ERROR qB login failed: {e}")
            warn("[qb-sync] continuing without auth")
    else:
        warn("[qb-sync] no QB credentials provided; skipping login")

    say("[qb-sync] started")
    say("[qb-sync] using Cilium egress gateway for routing")

    last_port = 0
    while True:
        port = get_forwarded_port(settings["gateway"], settings["lease"])
        last_port = sync_once(port, last_port,
                              lambda p: qb_set_listen_port(settings["base"], p, cookie),
                              settings["state_file"])
        time.sleep(settings["refresh"])


if __name__ == "__main__":
    main()

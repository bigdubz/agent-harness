"""send_to tool: push a message to the user through an external service.

The discord path is a stateless REST send using the remote-control bot's
identity (TOKEN + HER_ID from its .env, or the process environment) — no
bot process needs to be running, so nothing is left behind afterwards.
"""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v10"
MSG_LIMIT = 2000          # discord's per-message character limit
MAX_429_RETRIES = 3


def _load_env():
    """TOKEN/HER_ID from the process env, falling back to remote-control/.env."""
    env = {}
    env_file = Path(__file__).resolve().parent.parent / "remote-control" / ".env"
    try:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return env


def _discord_send(message: str) -> str:
    env = _load_env()
    token = os.getenv("TOKEN") or env.get("TOKEN")
    her_id = os.getenv("HER_ID") or env.get("HER_ID")
    if not token or not her_id:
        return "[ERROR] No discord config: TOKEN/HER_ID missing from env and remote-control/.env."

    def request(method: str, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            API + path,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                # discord rejects urllib's default UA with a 403 "error code: 1010"
                "User-Agent": "LocalAgent/1.0 (ai-toolchain, https://example.com)",
            },
            method=method,
        )
        for attempt in range(MAX_429_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                payload = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt < MAX_429_RETRIES:
                    try:
                        retry_after = float(json.loads(payload).get("retry_after", 1)) / 1000
                    except (ValueError, json.JSONDecodeError):
                        retry_after = 1.0
                    time.sleep(retry_after)
                    continue
                raise RuntimeError(f"discord api {path} -> {exc.code}: {payload[:200]}") from exc
        return {}

    try:
        channel = request("POST", "/users/@me/channels", {"recipient_id": her_id})
        channel_id = channel.get("id")
        if not channel_id:
            return f"[ERROR] Could not open a discord DM channel: {channel}"

        sent = 0
        for i in range(0, len(message), MSG_LIMIT):
            request("POST", f"/channels/{channel_id}/messages",
                    {"content": message[i:i + MSG_LIMIT]})
            sent += 1
        return f"[SENT to discord] {sent} message(s)"
    except Exception as exc:
        return f"[ERROR] discord send failed: {exc}"


def send_to(service, message) -> str:
    """Send `message` to the user through `service` (currently: discord only)."""
    service = (service or "").strip().lower()
    message = "" if message is None else str(message)
    if not message.strip():
        return "[ERROR] No message provided."

    if service == "discord":
        result = _discord_send(message)
        if result.startswith("[SENT"):
            print("  [sent to discord]")
        return result

    return f"[ERROR] Unknown service: {service or '(none)'}. Available: discord."
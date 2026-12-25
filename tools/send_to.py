"""send_to tool: push a message to the user through an external service.

The discord path is a stateless REST send using the discord bot's identity
(TOKEN + USER_ID from this repo's .env, or the process environment) — no
bot process needs to be running, so nothing is left behind afterwards.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v10"
MSG_LIMIT = 2000          # discord's per-message character limit
MAX_429_RETRIES = 3
PING_LIMIT = 400          # prompts can be huge; pings are just a nudge


def _load_env():
    """TOKEN/USER_ID from the process env, falling back to this repo's .env."""
    env = {}
    env_file = Path(__file__).resolve().parent.parent / ".env"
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


def _env():
    """(token, user_id) from the process env, falling back to the repo .env."""
    env = _load_env()
    return (os.getenv("TOKEN") or env.get("TOKEN"),
            os.getenv("USER_ID") or env.get("USER_ID"))


def _api(method: str, path: str, body: dict = None) -> dict:
    token, _ = _env()
    req = urllib.request.Request(
        API + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            # discord rejects urllib's default UA with a 403 "error code: 1010"
            "User-Agent": "LocalAgent/1.0 (agent-harness, https://example.com)",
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


def _open_dm(user_id: str) -> str:
    channel = _api("POST", "/users/@me/channels", {"recipient_id": user_id})
    channel_id = channel.get("id")
    if not channel_id:
        raise RuntimeError(f"could not open a discord DM channel: {channel}")
    return channel_id


def _discord_send(message: str) -> str:
    token, user_id = _env()
    if not token or not user_id:
        return "[ERROR] No discord config: TOKEN/USER_ID missing from env and .env."
    try:
        channel_id = _open_dm(user_id)
        sent = 0
        for i in range(0, len(message), MSG_LIMIT):
            _api("POST", f"/channels/{channel_id}/messages",
                 {"content": message[i:i + MSG_LIMIT]})
            sent += 1
        return f"[SENT to discord] {sent} message(s)"
    except Exception as exc:
        return f"[ERROR] discord send failed: {exc}"


# --- prompt pings + remote answers -------------------------------------
# ping() sends the prompt nudge and remembers (dm channel, ping message id);
# discord_reply(token) then polls the DM history for her replies newer than
# that ping. Snowflake ids give a clock-skew-free "after the ping" filter.

_prompt_lock = threading.Lock()
_prompt_seq = 0
_prompt_state: dict = {}   # token -> (channel_id, ping_snowflake)


def ping(message: str) -> int:
    """Best-effort discord nudge for interactive prompts (guard confirm,
    ask_user): fire-and-forget on a daemon thread, never raises, never
    blocks the chat loop, silent on failures (a dead network shouldn't
    stall a prompt). Long messages are truncated — it's a nudge, not a dump.

    Returns a token for discord_reply(); 0-ish states just mean "no discord
    answers for this prompt" (send failed or offline).
    """
    global _prompt_seq
    text = str(message)
    if len(text) > PING_LIMIT:
        text = text[:PING_LIMIT] + " [...]"
    with _prompt_lock:
        _prompt_seq += 1
        token = _prompt_seq

    def _send():
        try:
            _, user_id = _env()
            channel_id = _open_dm(user_id)
            msg = _api("POST", f"/channels/{channel_id}/messages", {"content": text})
            with _prompt_lock:
                _prompt_state[token] = (channel_id, int(msg.get("id", 0)))
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()
    return token


def discord_reply(token: int):
    """One non-blocking check: her newest DM text since the pinged prompt
    (anything she sends counts — y/n/notes are all valid guard answers),
    or None if there's nothing (yet) / discord is unreachable.
    """
    with _prompt_lock:
        state = _prompt_state.get(token)
    if not state:
        return None
    channel_id, after_id = state
    try:
        _, user_id = _env()
        messages = _api("GET", f"/channels/{channel_id}/messages?limit=10")
    except Exception:
        return None
    for msg in messages:                     # newest first
        author = msg.get("author") or {}
        if (author.get("id") == user_id and not author.get("bot")
                and int(msg.get("id", 0)) > after_id):
            return (msg.get("content") or "").strip() or None
    return None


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
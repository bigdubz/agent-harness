"""Shared agent pieces, reusable by any llama-server consumer.

- handle_tool_call: dispatch one tool call to the tool modules
- chat persistence: serialize_message / load_chat / save_chat / next_chat_name
- handle_overflow: context-window trimming (drop oldest, keep tool pairs)

The run_command guard and ask_user read stdin by default. Non-CLI consumers
(e.g. remote-control) pass their own callbacks instead:
  confirm(command, reason, working_dir, timeout, kind) -> str   (user's answer;
      kind is "run_command" or "edit_file")
  ask(question) -> str                                     (user's answer)
"""

import base64
import json
import mimetypes
import os
import re
from pathlib import Path

from tools import (update_memory as memory, read_memory, run_command,
                   files, web, ask_user, send_to, sandbox)
from openai import BadRequestError


CHATS_DIR = Path(__file__).resolve().parent / "chats"


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def expand_path(tok: str) -> Path:
    """Path(tok).expanduser() but never raises: py3.13+ blew up with
    RuntimeError on ~unknownuser ("Could not determine home directory"),
    which killed the jsonchat child when a chat contained e.g. ~/nope/x.
    os.path.expanduser leaves ~user as-is when the user lookup fails."""
    return Path(os.path.expanduser(tok))


def attach_images(text: str):
    """Build multimodal message content: tokens that resolve to an existing
    image file (optionally @-prefixed) become image_url data-url parts; the
    rest stays as a text part. Returns a plain str when there are no images."""
    parts, leftover = [], []
    for tok in text.split():
        # trailing punctuation ("look at ~/x.png, nice") would break the ext check
        path = expand_path(tok.rstrip(",.!?;:").lstrip("@"))
        ext = path.suffix.lower()
        if ext in IMAGE_EXTS and path.is_file():
            mime = mimetypes.guess_type(path.name)[0] or "image/png"
            data = base64.b64encode(path.read_bytes()).decode()
            parts.append({"type": "image_url",
                          "image_url": {"url": f"data:{mime};base64,{data}"}})
        else:
            leftover.append(tok)
    if not parts:
        return text
    rest = " ".join(leftover)
    if rest:
        parts.append({"type": "text", "text": rest})
    return parts


def _condense_section(md, budget=400):
    """Shrink a section markdown blob to a compact preview for tool results:
    heading + bullet count + one truncated line per bullet (as many as fit).
    Short sections pass through untouched; None (delete_section) stays None."""
    if md is None:
        return None
    if len(md) <= budget:
        return md
    lines = md.splitlines()
    heading = next((l for l in lines if l.startswith("#")), "")
    bullets, cur = [], None
    for l in lines:
        if not l.strip() or l.startswith("#"):
            continue
        if l.startswith("- "):
            cur = l
            bullets.append(cur)
        elif cur is None:
            cur = l          # intro/prefix-less line before any bullet
            bullets.append(cur)
        else:
            cur += " " + l.strip()
    parts = [heading,
             f"[{len(bullets)} bullets, {len(md)} chars — condensed; read_memory for full text]"]
    used = sum(len(p) for p in parts)
    shown = 0
    for b in bullets:
        b = b[:70] + ("…" if len(b) > 70 else "")
        parts.append(b)
        used += len(b) + 1
        shown += 1
        if used > budget:
            break
    if shown < len(bullets):
        parts.append(f"[... {len(bullets) - shown} more]")
    return "\n".join(parts)


def _stdin_confirm(command, reason, working_dir, timeout, kind="run_command") -> str:
    """Default guard prompt (run_command writes, edit_file outside the
    sandbox root): prompt on stdin, return the answer lowercased."""
    ping_text = f"[{kind}] accept?\n{command}"
    if reason:
        ping_text += f"\nreason: {reason}"
    send_to.ping(ping_text)
    print(f"\n  [{kind}] {command}")
    if reason:
        print(f"  reason: {reason}")
    if kind == "run_command":
        print(f"  working_dir: {working_dir if working_dir else 'current dir'} | timeout: {timeout}s")
    try:
        return input("  Accept? [y/n] (or type anything else to reject): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()  # keep the shell tidy after ctrl-c
        return "n"


def handle_tool_call(call, confirm=None, ask=None, notify=None,
                     unguarded=False) -> str:
    """Execute one tool call and return the output string.

    confirm/ask replace the stdin prompts for the run_command guard and
    ask_user; defaults read stdin, which is right for the CLI.
    notify replaces the "[...]" progress prints; defaults print them.
    unguarded (--unguarded) skips the safe-command guard entirely: every
    run_command executes without prompting (ask_user still prompts).
    """
    if confirm is None:
        confirm = _stdin_confirm
    if ask is None:
        ask = ask_user.ask_user
    say = notify if notify is not None else (lambda t: print(f"  [{t}]"))

    try:
        args = json.loads(call.function.arguments)
        if not isinstance(args, dict):
            args = {}
    except (json.JSONDecodeError, TypeError):
        return json.dumps({"ok": False,
                           "error": f"malformed tool arguments: {call.function.arguments!r}"})

    if call.function.name == "web_search":
        query = args.get("query", "")
        say(f"searching: {query}")
        return web.run_search_file(query)

    elif call.function.name == "fetch_source":
        url = args.get("url", "")
        max_chars = int(args.get("max_chars", 12000))
        offset = int(args.get("offset", 0))
        raw_html = bool(args.get("raw_html", False))
        say(f"fetching: {url}")
        return web.fetch_source(url, max_chars=max_chars, offset=offset, raw_html=raw_html)

    elif call.function.name == "read_memory":
        say("reading memory")
        try:
            res = read_memory.read_memory(
                section=args.get("section"),
                list_sections=args.get("list_sections", False),
                max_chars=args.get("max_chars"),
            )
            payload: dict[str, object] = {
                "ok": res.ok,
                "mode": res.mode,
                "content": res.content,
                "truncated": res.truncated,
            }
            if res.sections is not None:
                payload["sections"] = res.sections
            return json.dumps(payload)
        except read_memory.MemoryReadError as exc:
            return json.dumps({"ok": False, "error": str(exc)})

    elif call.function.name == "update_memory":
        say("updating memory")
        action = args.get("action")
        section = args.get("section")
        if not (isinstance(action, str) and action.strip()
                and isinstance(section, str) and section.strip()):
            # the model dropped/mangled a required arg — an error result,
            # not a dead child (dec 30 crash: KeyError/AttributeError
            # escaped here and killed the whole chatui backend mid-save)
            return json.dumps({"ok": False, "error":
                f"update_memory needs 'action' and 'section' as non-empty "
                f"strings (got action={action!r}, section={section!r})"})
        try:
            res = memory.update_memory(
                action=action,
                section=section,
                target=args.get("target"),
                content=args.get("content"),
                create_section=args.get("create_section", True),
                delete_section=args.get("delete_section", False),
                backup=True,
            )
            updated = _condense_section(res.section_markdown)
            return json.dumps({
                "ok": res.ok,
                "action": res.action,
                "section": res.section,
                "message": res.message,
                "updated_section": updated,
            })
        except memory.MemoryError as exc:
            return json.dumps({"ok": False, "error": str(exc)})

    elif call.function.name == "run_command":
        cmd = args.get("command")
        reason = args.get("reason", "")
        wd = args.get("working_dir", None)
        timeout = args.get("timeout_seconds", 30)

        # sandbox: outside the write root (an explicit working_dir counts)
        # or carrying unanalyzable writes -> prompt; auto-runs are bwrap-
        # enforced on linux; approved commands run bare so they can write
        needs_prompt = (
            (wd is not None and not sandbox.in_root(wd))
            or run_command.escapes_root(cmd)
        )

        if unguarded:
            output = run_command.run_command(cmd, wd, timeout)
            where = f" in {wd}" if wd else ""
            say(f"ran a command: {cmd}{where} with {timeout}s timeout")
        elif not needs_prompt:
            output = run_command.run_command(sandbox.wrap_cmd(cmd), wd, timeout)
            # auto-runs with no provable targets (python, cargo, git
            # commit, ...) rely on bwrap; a read-only failure means the
            # command DID want to write outside the root -> ask after all
            if sandbox.BWRAP is not None and "Read-only file system" in output:
                answer = confirm(cmd, reason, wd, timeout).strip().lower()
                if answer in {"y", "yes"}:
                    output = run_command.run_command(cmd, wd, timeout)
                else:
                    note = "" if answer in {"n", "no"} else answer
                    output += "\n[REJECTED by user] Not retried outside the sandbox."
                    if note:
                        output += f" User note: {note}"
            where = f" in {wd}" if wd else ""
            say(f"ran a command: {cmd}{where} with {timeout}s timeout")
        else:
            answer = confirm(cmd, reason, wd, timeout).strip().lower()

            if answer in {"y", "yes"}:
                output = run_command.run_command(cmd, wd, timeout)
                where = f" in {wd}" if wd else ""
                say(f"ran a command: {cmd}{where} with {timeout}s timeout")
            else:
                note = "" if answer in {"n", "no"} else answer
                output = "[REJECTED by user] The command was not run."
                if note:
                    output += f" User note: {note}"
                if wd:
                    output += f" (would have run in: {wd})"
        return output

    elif call.function.name == "ask_user":
        return ask(args.get("question"))

    elif call.function.name == "send_to":
        return send_to.send_to(args.get("service"), args.get("message"))

    elif call.function.name == "edit_file":
        path = args.get("path")
        if not unguarded and not sandbox.in_root(path):
            answer = confirm(
                f"{args.get('action')} {path}",
                f"write outside the sandbox root ({sandbox.get_root()})",
                None, None, kind="edit_file").strip().lower()
            if answer not in {"y", "yes"}:
                note = "" if answer in {"n", "no"} else answer
                out = "[REJECTED by user] The file was not written."
                if note:
                    out += f" User note: {note}"
                return out
        return files.edit_file(
            args.get("action"),
            args.get("path"),
            args.get("content"),
            args.get("old_text"),
            args.get("new_text"),
            args.get("overwrite", False),
            args.get("replace_all", False),
        )

    return json.dumps({"error": f"Unknown tool: {call.function.name}"})


def serialize_message(msg) -> dict:
    """Convert a message (dict or openai message object) to a JSON-safe dict."""
    if isinstance(msg, dict):
        return msg
    return msg.model_dump(exclude_none=True)


def load_chat(name: str):
    """Return (messages, ctx_total, write_root) for chat `name`, or None if
    it doesn't exist. ctx_total is the context-usage saved with the chat
    (None for old chats that predate it); write_root is the sandbox write
    root the chat was created in (None for chats predating the sandbox)."""
    path = CHATS_DIR / f"{name}.json"
    if path.exists():
        payload = json.loads(path.read_text())
        saved = payload.get("messages", [])
        # drop saved system messages; the fresh one is added by the caller
        messages = [m for m in saved
                    if not (isinstance(m, dict) and m.get("role") == "system")]
        return messages, payload.get("ctx_total"), payload.get("write_root")
    return None


def next_chat_name() -> str:
    """Return the next sequential chat name: chat_001, chat_002, ..."""
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    n = 1
    while (CHATS_DIR / f"chat_{n:03d}.json").exists():
        n += 1
    return f"chat_{n:03d}"


def next_temp_chat_name() -> str:
    """Return the next sequential temporary-chat name: temp_chat_001, ...
    (separate counter from chat_NNN so saved -t chats stay distinguishable)"""
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    n = 1
    while (CHATS_DIR / f"temp_chat_{n:03d}.json").exists():
        n += 1
    return f"temp_chat_{n:03d}"


def save_chat(name: str, messages: list, ctx_total: int | None = None,
              write_root=None):
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    path = CHATS_DIR / f"{name}.json"
    payload = {
        "chat_name": name,
        "messages": [serialize_message(m) for m in messages],
    }
    if ctx_total is not None:
        payload["ctx_total"] = ctx_total
    if write_root is not None:
        payload["write_root"] = str(write_root)
    else:
        # keep an existing write_root rather than dropping the key
        # (consumers that don't sandbox, e.g. remote-control, save blindly)
        if path.exists():
            try:
                old = json.loads(path.read_text()).get("write_root")
                if old:
                    payload["write_root"] = old
            except (OSError, ValueError):
                pass
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    return path


def handle_overflow(messages: list, exc: BadRequestError):
    """If exc is a context-overflow BadRequestError, drop oldest messages in
    place (tool msgs travel with their assistant msg) until under the limit,
    and return (needed, avail). Returns None if it's a different error.
    Caller should retry the request after a successful trim."""
    text = str(exc)
    m = re.search(r"request \((\d+) tokens\) exceeds the available context size \((\d+)",
                  text)                       # llama-server
    if m is None:
        m = re.search(r"prompt \((\d+) tokens\) leaves no room to answer "
                      r"in the context \((\d+)", text)   # strata
    if m is None:
        return None
    needed, avail = int(m.group(1)), int(m.group(2))
    while needed > avail:
        idx = next(i for i, msg in enumerate(messages)
                   if msg.get("role", "system") != "system")
        # drop the message plus any consecutive tool msgs after it
        group = [messages.pop(idx)]
        while idx < len(messages) and messages[idx].get("role") == "tool":
            group.append(messages.pop(idx))
        est = sum(len(json.dumps(serialize_message(msg), ensure_ascii=False)) // 4
                  for msg in group)
        needed -= est
    return needed, avail
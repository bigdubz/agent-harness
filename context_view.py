"""Context budget: a transformed *view* of the message list.

llama-server gets whatever list we hand it and manages nothing itself, so
compaction is a harness feature. No summarizer, no second model — instead we
track what is already in context (or no longer matters) and replace the fat
parts with a short pointer. The rules run destructively, not per request:
the chat stays raw until the server-reported usage hits COMPACT_AT of the
window, then compact_chat backs it up to chats/backups/
{name}__original.json and bakes the stubs into the messages themselves.
(ContextBudget.view / savings still exist as the rule engine, used by
compact_chat and tools/analyze_context.)

What gets replaced, cheapest information loss first:

  1. old thinking. reasoning_content is scratch for a turn that already
     finished; the newest turn keeps its thinking, older ones lose it.
  2. memory reads already in the system prompt (mandatory sections / toc).
     Kept in full when memory changed since the chat started — then the read
     carries text the injected snapshot doesn't have.
  3. byte-identical tool results: keep the newest copy, stub the older ones.
  4. re-reads of the same file whose content changed: the older reads are
     stale, stub them with the path so a re-read stays a decision instead of a
     fishing expedition.
  5. an age budget for what's left: everything except the newest
     RECENT_TOOL_RESULTS results is truncated to its head plus a pointer.

Rule 0 runs before those and ignores them: any single result bigger than
FAT_RESULT_AT of the window is cut to head + tail regardless of recency. The
recency guards assume the chat around one result is what fills the window;
when the result alone is that big, that assumption fails and popping the
oldest messages can't save the request — a 1.4M-token cat leaves nothing to
pop. See "oversized results" in dev_logs.md.

Prompt cache: the view rewrites messages *in place* (nothing is removed, so
nothing shifts), and decisions are committed in BATCHES — a decision is
monotone (once trimmed, always trimmed) and keyed by tool_call_id / message
hash, so it survives handle_overflow popping messages off the front. Between
commits only new messages are appended, which keeps llama-server's prefix cache
hitting; each commit costs one re-prefill from the oldest trimmed message on,
so BATCH_TOKENS trades re-prefill work against context size.

Guards: never touch the last KEEP_RECENT messages, never touch anything
smaller than MIN_STUB_TOKENS (a stub of a tiny result saves nothing), never
touch user messages or assistant prose (so no tool-call group is split) —
except the oversized-result rule, which overrides the recency guards.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path

from tools.read_memory import MANDATORY_SECTIONS
from agent import CHATS_DIR, serialize_message, expand_path

REPO_ROOT = Path(__file__).resolve().parent
BACKUPS_DIR = CHATS_DIR / "backups"

MIN_STUB_TOKENS = 200        # below this, stubbing saves ~nothing
KEEP_RECENT = 4              # last N messages are never touched
RECENT_TOOL_RESULTS = 6      # newest N tool results keep their full text
HEAD_CHARS = 300             # how much of a trimmed result survives
BATCH_TOKENS = 6000          # commit new trim decisions at this growth
COMPACT_AT = 0.95            # compact the chat at this fraction of the window
# A single message may not eat more than this fraction of the window. The
# recency guards above (KEEP_RECENT / RECENT_TOOL_RESULTS) exist so the model
# keeps fresh context intact, but one fat tool result — a cat of a 40MB log, a
# command that dumped everything — is bigger than the whole point of that
# guard: it can overflow the request on its own, and then the recency of
# nothing matters. Anything past the cap gets head+tail (context at both ends
# beats a head that says nothing about the middle), and this ignores recency.
FAT_RESULT_AT = 0.50
FAT_TAIL_CHARS = 800         # how much of an oversized result's tail survives

_REASONING_KEYS = ("reasoning_content", "reasoning")

# a read command whose arguments are file paths: cat/head/tail/sed
_READ_HEADS = {"cat", "head", "tail", "sed", "bat", "nl", "less"}
# a leading `cd <dir> && ...` / `cd <dir>; ...`
_CD_PREFIX_RE = re.compile(r"^\s*cd\s+(\S+)\s*(?:&&|;|\|)\s*")


def _est_tokens(text: str) -> int:
    """Crude token estimate, calibrated against /tokenize (68166 vs 68643)."""
    return len(text) // 4


def _msg_text(msg) -> str:
    """Everything a message contributes to the request payload, thinking
    included. (llama-server's template drops assistant reasoning from earlier
    turns anyway; rule 1 drops it in the harness even earlier.)"""
    if not isinstance(msg, dict):
        return ""
    parts = []
    for k in _REASONING_KEYS:
        if msg.get(k):
            parts.append(str(msg[k]))
    content = msg.get("content")
    if content:
        parts.append(content if isinstance(content, str)
                     else json.dumps(content, ensure_ascii=False))
    for tc in msg.get("tool_calls") or []:
        parts.append(json.dumps(tc, ensure_ascii=False))
    return "\n".join(parts)


def _msg_tokens(msg) -> int:
    return _est_tokens(_msg_text(msg))


def _window_tokens() -> int | None:
    """The context window in tokens, from the running server (None when it
    isn't reachable or doesn't report one — then the fat-result rule idles,
    since without a window there's no way to say a message is too big)."""
    from localhost import CONTEXT_SIZE
    return CONTEXT_SIZE


def _fat_cap() -> int:
    """Token ceiling for a single message. No known window = no ceiling."""
    window = _window_tokens()
    return int(window * FAT_RESULT_AT) if window else 0


class ContextBudget:
    """The trim rule engine: collects the trim decisions for one message list
    and builds the stubbed view. Used by compact_chat (destructive, at
    COMPACT_AT of the window) and tools/analyze_context (measurement only)."""

    def __init__(self, chat_name: str | None = None):
        self.chat_name = chat_name
        self._decided: dict[str, object] = {}   # message key -> replacement
        self._committed_len = 0
        self._committed_tokens = 0

    # ---- public ---------------------------------------------------------

    def view(self, messages: list, system_content: str = "") -> list:
        """Return the message list to send: same length, same order, with the
        fat parts of old tool results and old thinking replaced."""
        sys_text = _system_text(messages, system_content)
        total = sum(_msg_tokens(m) for m in messages)

        self._commit(messages, sys_text, total)

        out = list(messages)
        for i, msg in enumerate(out):
            key = _message_key(msg)
            if key is None:
                continue
            new = self._decided.get(key)
            if new is None or new is msg:
                continue
            if isinstance(new, str):
                # a text stub keeps the message's shape (role/tool_call_id)
                new = {**msg, "content": new}
            out[i] = new
        return out

    def savings(self, messages: list, system_content: str = "") -> dict:
        """Token totals before/after the view, plus a per-rule breakdown.

        Two "before" numbers: the raw payload, and the part the model actually
        sees (llama-server's template already drops assistant reasoning from
        earlier turns, so that part is free either way)."""
        view = self.view(messages, system_content)
        turn_start = _last_user_index(messages)
        old_thinking = kept_thinking = 0
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            for k in _REASONING_KEYS:
                if msg.get(k):
                    n = _est_tokens(str(msg[k]))
                    if i > turn_start:
                        kept_thinking += n
                    else:
                        old_thinking += n
        per_rule: dict[str, list[int]] = {}
        for orig, new in zip(messages, view):
            if orig is new:
                continue
            rule = _rule_of(orig, new)
            slot = per_rule.setdefault(rule, [0, 0, 0])
            slot[0] += _msg_tokens(orig)
            slot[1] += _msg_tokens(new)
            slot[2] += 1
        before = sum(_msg_tokens(m) for m in messages)
        after = sum(_msg_tokens(m) for m in view)
        return {
            "before": before,
            "after": after,
            "before_prompt": before - old_thinking,
            "after_prompt": after - kept_thinking,
            "by_rule": {r: {"n": v[2], "before": v[0], "after": v[1],
                            "saved": v[0] - v[1]}
                        for r, v in per_rule.items()},
        }

    # ---- internals ------------------------------------------------------

    def _commit(self, messages: list, sys_text: str, total: int) -> None:
        """Add new decisions, but only in batches: between commits the prefix
        is untouched, so the server's prompt cache keeps hitting."""
        grew = len(messages) - self._committed_len
        growth = total - self._committed_tokens
        if self._committed_tokens and grew < 4 and growth < BATCH_TOKENS:
            return
        fresh = {k: v for k, v in self._propose(messages, sys_text).items()
                 if k not in self._decided}
        self._decided.update(fresh)
        self._committed_len = len(messages)
        self._committed_tokens = total

    def _propose(self, messages: list, sys_text: str) -> dict[str, object]:
        """message key -> replacement content, for everything worth trimming."""
        calls = _collect_calls(messages)
        decided: dict[str, object] = {}

        def claim(i: int, replacement) -> bool:
            """Claim message i (if big enough and unclaimed)."""
            key = _message_key(messages[i])
            if key is None or key in decided or not _big_enough(messages[i]):
                return False
            decided[key] = replacement
            return True

        tool_idx = [i for i, m in enumerate(messages)
                    if isinstance(m, dict) and m.get("role") == "tool"]
        # results old enough to be candidates: everything but the newest few
        old = tool_idx[:-RECENT_TOOL_RESULTS] if len(tool_idx) > RECENT_TOOL_RESULTS else []

        # 0. oversized results: the recency guards never trim these. one
        #    result bigger than half the window overflows the request by
        #    itself — the chat around it is irrelevant at that point
        fat_cap = _fat_cap()
        for i in tool_idx:
            if _msg_tokens(messages[i]) > fat_cap:
                name, _ = calls.get(messages[i].get("tool_call_id"), ("?", ""))
                claim(i, _trim_fat(messages[i], name, fat_cap))

        # 1. old thinking: keep only the current turn's (after the last user msg)
        turn_start = _last_user_index(messages)
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            if i > turn_start or not any(msg.get(k) for k in _REASONING_KEYS):
                continue
            slim = {k: v for k, v in msg.items() if k not in _REASONING_KEYS}
            key = _message_key(msg)
            if key and key not in decided:
                decided[key] = slim

        # 2. memory reads already injected in the system prompt
        for i in old:
            msg = messages[i]
            name, args = calls.get(msg.get("tool_call_id"), ("?", ""))
            if name != "read_memory":
                continue
            if _already_in_prompt(args, msg.get("content") or "", sys_text):
                claim(i, _memory_stub(args))

        # 3. byte-identical results: the newest copy survives
        newest: dict[tuple[str, str], int] = {}
        for i in tool_idx:
            msg = messages[i]
            name, _ = calls.get(msg.get("tool_call_id"), ("?", ""))
            group = (name, msg.get("content") or "")
            if group not in newest or i > newest[group]:
                newest[group] = i
        for i in old:
            msg = messages[i]
            name, _ = calls.get(msg.get("tool_call_id"), ("?", ""))
            if newest[(name, msg.get("content") or "")] != i:
                claim(i, f"[{name} result — identical to a later call, deduped]")

        # 4. superseded re-reads: same path, different content
        paths: dict[str, list[int]] = {}
        for i in tool_idx:
            msg = messages[i]
            name, args = calls.get(msg.get("tool_call_id"), ("?", ""))
            if name != "run_command":
                continue
            wd = _working_dir(args)
            for path in _read_paths(args, wd):
                paths.setdefault(path, []).append(i)
        for path, idxs in paths.items():
            if len(idxs) < 2:
                continue
            if len({messages[i].get("content") or "" for i in idxs}) < 2:
                continue            # identical -> rule 3 already covers it
            for i in idxs[:-1]:
                claim(i, f"[{path} — re-read later, this copy is stale]")

        # 5. age budget: truncate everything older than the newest few results
        for rank, i in enumerate(tool_idx):
            if rank >= len(old):
                break
            name, _ = calls.get(messages[i].get("tool_call_id"), ("?", ""))
            claim(i, _trim(messages[i], name))

        return decided


# ---- destructive compaction ----------------------------------------------


def needs_compaction(used: int | None, ctx_size: int | None) -> bool:
    """True once the server-reported context usage hits COMPACT_AT of the
    window (either number None = not yet known)."""
    return bool(used and ctx_size and used >= COMPACT_AT * ctx_size)


def backup_chat(name: str, messages: list, ctx_total: int | None = None):
    """Snapshot the chat (pre-compaction) to chats/backups/{name}__original.json."""
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUPS_DIR / f"{name}__original.json"
    payload = {"chat_name": name,
               "messages": [serialize_message(m) for m in messages]}
    if ctx_total is not None:
        payload["ctx_total"] = ctx_total
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    return path


def compact_chat(name: str, messages: list,
                 system_content: str = "", ctx_total: int | None = None):
    """Compact `messages` destructively: back the chat up to
    chats/backups/{name}__original.json, then bake the trim rules' decisions
    into the message list itself. Returns (backup_path, n_messages_stubbed).
    `messages` is mutated in place; nothing is ever removed, only replaced,
    so overflow trimming and replay stay valid."""
    view = ContextBudget(name).view(messages, system_content)
    path = backup_chat(name, messages, ctx_total)
    baked = sum(1 for orig, new in zip(messages, view) if orig is not new)
    messages[:] = view
    return path, baked


# ---- helpers ------------------------------------------------------------


def _last_user_index(messages: list) -> int:
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, dict) and msg.get("role") == "user":
            return i
    return -1


def _big_enough(msg) -> bool:
    return _msg_tokens(msg) >= MIN_STUB_TOKENS


def _trim_fat(msg, tool: str, cap: int) -> dict:
    """Head + tail of an oversized result. The tail matters because command
    output usually ends where the answer is (the error, the summary, the last
    line read), so cutting only the head would keep the part nobody needed."""
    content = msg.get("content") or ""
    head = content[:HEAD_CHARS].rstrip()
    tail = content[-FAT_TAIL_CHARS:].lstrip() if len(content) > HEAD_CHARS else ""
    dropped = _est_tokens(content) - _est_tokens(head) - _est_tokens(tail)
    note = (f"[... {tool} result was ~{_est_tokens(content)} tokens — over the "
            f"{cap}-token ceiling for one message, {dropped} dropped "
            f"(re-run the command, maybe piped through head/tail)]")
    return {**msg, "content": f"{head}\n{note}\n{tail}" if tail else f"{head}\n{note}"}


def _trim(msg, tool: str) -> dict:
    content = msg.get("content") or ""
    head = content[:HEAD_CHARS].rstrip()
    dropped = _est_tokens(content) - _est_tokens(head)
    return {**msg, "content":
            f"{head}\n[... {tool} result trimmed, ~{dropped} tokens dropped "
            f"(older turn — re-run the command if you need it again)]"}


def _working_dir(args: str) -> str:
    try:
        return (json.loads(args) or {}).get("working_dir") or ""
    except (ValueError, TypeError):
        return ""


def _collect_calls(messages: list) -> dict:
    """tool_call_id -> (tool name, arguments json string)."""
    calls = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            calls[tc.get("id")] = (fn.get("name") or "?", fn.get("arguments") or "")
    return calls


def _message_key(msg):
    """Stable key for a message: tool_call_id for tool results, a content hash
    otherwise. Survives overflow trimming, unlike a list index."""
    if not isinstance(msg, dict):
        return None
    if msg.get("role") == "tool":
        if msg.get("tool_call_id"):
            return "t:" + str(msg["tool_call_id"])
        return "t:h" + hashlib.md5((msg.get("content") or "").encode()).hexdigest()
    if msg.get("role") == "assistant":
        payload = {k: v for k, v in msg.items() if k not in _REASONING_KEYS}
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return "a:" + hashlib.md5(blob.encode()).hexdigest()
    return None


def _rule_of(orig, new) -> str:
    """Which rule trimmed this message (used by the analysis script)."""
    was_thinking = isinstance(orig, dict) and any(orig.get(k) for k in _REASONING_KEYS)
    is_thinking = isinstance(new, dict) and any(new.get(k) for k in _REASONING_KEYS)
    if was_thinking and not is_thinking:
        return "old-thinking"
    content = new.get("content") if isinstance(new, dict) else None
    if isinstance(content, str):
        if "ceiling for one message" in content:
            return "fat-result"
        if "trimmed" in content:
            return "age-budget"
        if "already in the system prompt" in content or "memory toc" in content:
            return "memory-in-prompt"
        if "deduped" in content:
            return "duplicate-result"
        if "stale" in content:
            return "stale-read"
    return "other"


def _system_text(messages: list, system_content: str) -> str:
    parts = [system_content] if system_content else []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            parts.append(str(msg.get("content") or ""))
    return "\n".join(parts)


def _already_in_prompt(args: str, content: str, sys_text: str) -> bool:
    """True if this memory read is (still) part of the injected system prompt."""
    if not sys_text.strip():
        return False
    try:
        payload = json.loads(content)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or not payload.get("ok"):
        return False
    text = payload.get("content") or ""
    if not text:
        return False
    # toc / section-list reads are pure redundancy: the toc is injected
    if payload.get("mode") in {"toc", "sections"}:
        return True
    section = ""
    try:
        section = (json.loads(args) or {}).get("section") or ""
    except (ValueError, TypeError):
        pass
    if section and section.lstrip("# ").casefold() not in {
            m.casefold() for m in MANDATORY_SECTIONS}:
        return False        # not one of the injected sections
    # mandatory section: only redundant while the injected copy still matches
    probe = " ".join(text.split())[:120]
    return bool(probe) and probe in " ".join(sys_text.split())


def _memory_stub(args: str) -> str:
    section = ""
    try:
        section = (json.loads(args) or {}).get("section") or ""
    except (ValueError, TypeError):
        pass
    if section:
        return f"[{section} — already in the system prompt]"
    return "[memory toc — already in the system prompt]"


def _read_paths(args: str, working_dir: str = "") -> list[str]:
    """Files a run_command call reads, best effort.

    Handles `cd DIR && cat a b`, flags and sed expressions (anything that isn't
    an existing file is ignored), and only looks at the first pipe segment.
    """
    try:
        payload = json.loads(args) or {}
    except (ValueError, TypeError):
        return []
    cmd = payload.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    base = REPO_ROOT
    m = _CD_PREFIX_RE.match(cmd)
    if m:
        cand = expand_path(m.group(1))
        if not cand.is_absolute():
            cand = base / cand
        if cand.is_dir():
            base = cand
        cmd = cmd[m.end():]
    elif working_dir:
        cand = expand_path(working_dir)
        base = cand if cand.is_dir() else REPO_ROOT
    cmd = re.split(r"[|>]", cmd)[0]          # first segment only
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens or tokens[0] not in _READ_HEADS:
        return []
    out = []
    for tok in tokens[1:]:
        if not tok or tok.startswith("-"):
            continue
        p = expand_path(tok)
        if not p.is_absolute():
            p = base / p
        if p.is_file():
            out.append(str(p))
    return out
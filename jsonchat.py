"""JSON-events backend for the TUI frontend (tui/).

Same chat loop as localhost.py's CLI mode, but speaking newline-delimited
JSON over stdio instead of rendering ansi text. Started as:

    python localhost.py --json-events [chat_name] [-m] [-t]

stdout events (one json object per line, tagged by "type"):
    hello         {chat_name, temporary, memoryless, auto_new, ctx_size}
    status        {text}                      dim status line
    user          {text}                      user message (echo for the tui)
    undo_user     {}                          drop the last user message (connection lost)
    phase         {phase}                     thinking/responding/tool, null between turns
    thinking      {text}                      streamed reasoning delta
    response      {text}                      streamed content delta
    tool_start    {name, index}               a tool call started streaming
    tool_delta    {text, index}               streamed tool-call args chunk
    tool_note     {text}                      handle_tool_call progress line
    tool_result   {name, text}                tool output
    confirm       {id, command, reason, working_dir, timeout, kind}
                                              run_command guard
                                              (kind: "run_command" or
                                              "edit_file")
    ask_user      {id, question}              ask_user tool
    progress      {text}                      "progress {pct}%" while the
                                              prompt is processed
    elapsed       {seconds}                   total time a response took;
                                              the tui stamps it bottom-right
                                              of the response and it is
                                              saved with the chat
    thinking_elapsed {seconds}                how long a thinking block took
                                              ("thought for Xs"); saved as
                                              "thinking_elapsed" on the
                                              assistant message
    tool_elapsed  {seconds}                   wall time of one tool call
                                              (summed onto the group's
                                              header); saved as "tool_times"
                                              on the assistant message
    stats         {text}                      pp/tg timings line — updated
                                              live during the turn (strata:
                                              /status poller; llama-server:
                                              per-chunk tg), official final
                                              line overwrites at the end
    context       {used, total}               context usage: live during a
                                              turn (prompt processing + each
                                              generated token) and after a reply
    turn_start    {} / turn_end {}            generation busy window
    done          {}                          chat saved, exiting
    resolved      {id}                        prompt answered outside the tui
                                              (discord reply); composer back to Chat

On resume, the last RAW_RESPONSE_LIMIT "raw responses" (user messages and
assistant messages with actual content) are replayed through the same
events (user/thinking/response/tool_start/tool_result) so the tui shows
the transcript tail; reasoning and tool calls around them are replayed
too but don't count toward the limit. The model still gets the full
history — only the display is trimmed.

stdin commands (one json object per line):
    {"cmd":"send","text":...}        new user message
    {"cmd":"confirm","id":...,"answer":...}   guard answer ("y"/"n"/note)
    {"cmd":"answer","id":...,"text":...}      ask_user answer
    {"cmd":"interrupt"}              cancel the generation (esc)
    {"cmd":"quit"}                   save + exit (ctrl-c); stdin EOF also quits
    {"cmd":"save"}                   save a temporary chat as temp_chat_NNN (ctrl+s);
                                     repeatable — the same file is refreshed, and
                                     quitting saves it again so nothing is lost

Guard/ask prompts also ping discord (send_to.ping); a discord DM reply to
the ping answers the prompt too — first of {tui, discord} to answer wins
(_wait polls the DM history ~1Hz; "answered from discord" status line).
"""

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

from openai import LengthFinishReasonError, BadRequestError, APIConnectionError

import localhost
from localhost import client, build_tools
from tools import sandbox
from context_view import compact_chat, needs_compaction, COMPACT_AT
from agent import (handle_tool_call, handle_overflow, load_chat, save_chat,
                   next_chat_name, next_temp_chat_name, serialize_message,
                   attach_images)
from tools.send_to import ping, discord_reply


class QuitRequested(Exception):
    """Raised out of a blocking callback when the tui asks to quit."""


# how many raw responses to replay on resume (see replay_history)
RAW_RESPONSE_LIMIT = 10


def msg_text(content) -> str:
    """Plain text of a message's content (string, or list of parts)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content)


def is_raw_response(m) -> bool:
    """A 'raw response' for display purposes: a user message, or an
    assistant message with actual content. Reasoning and tool calls
    don't count, but they're replayed alongside their response."""
    return (m.get("role") in ("user", "assistant")
            and bool(msg_text(m.get("content")).strip()))


def history_window(saved: list):
    """(start index, total raw responses, raw responses shown). The window
    is the last RAW_RESPONSE_LIMIT raw responses; when it opens on an
    assistant message, the preceding assistant/tool chain of that same
    turn comes along so no response shows up stripped of its tool calls
    or reasoning — so the shown count can exceed the limit."""
    idxs = [i for i, m in enumerate(saved) if is_raw_response(m)]
    total = len(idxs)
    start = 0
    if total > RAW_RESPONSE_LIMIT:
        start = idxs[-RAW_RESPONSE_LIMIT]
        if saved[start].get("role") == "assistant":
            while start > 0 and saved[start - 1].get("role") in ("assistant", "tool"):
                start -= 1
    shown = sum(1 for m in saved[start:] if is_raw_response(m))
    return start, total, shown


def replay_history(b: "Backend", saved: list) -> None:
    """Replay the transcript tail on resume: the last RAW_RESPONSE_LIMIT
    raw responses, plus the thinking blocks and tool calls belonging to
    them, as display events. Wrapped in turn_start/turn_end so nothing
    is left marked as live/open."""
    start, _, _ = history_window(saved)
    names = {}  # tool_call_id -> tool name, for the result events
    b.emit(type="turn_start")
    for m in saved[start:]:
        role = m.get("role")
        if role == "user":
            b.emit(type="user", text=msg_text(m.get("content")))
        elif role == "assistant":
            reasoning = m.get("reasoning_content") or m.get("reasoning")
            if reasoning:
                b.emit(type="thinking", text=reasoning)
                # phase change closes the thinking block (collapses it)
                b.emit(type="phase", phase=None)
                t_el = m.get("thinking_elapsed")
                if isinstance(t_el, (int, float)):
                    b.emit(type="thinking_elapsed", seconds=t_el)
            content = msg_text(m.get("content"))
            if content:
                b.emit(type="response", text=content)
                # the response's saved total-time stamp, if it has one
                el = m.get("elapsed")
                if isinstance(el, (int, float)):
                    b.emit(type="elapsed", seconds=el)
            times = m.get("tool_times") or []
            for i, call in enumerate(m.get("tool_calls") or []):
                fn = call.get("function") or {}
                names[call.get("id")] = fn.get("name", "?")
                b.emit(type="tool_start", name=fn.get("name", "?"), index=i)
                # replay the args too — the collapsed header's summary and
                # the expanded details both need them (live mode gets them
                # via streamed tool_delta chunks)
                args = fn.get("arguments") or ""
                if args:
                    b.emit(type="tool_delta", text=args, index=i)
                # per-call wall time, same order as tool_times
                if i < len(times) and isinstance(times[i], (int, float)):
                    b.emit(type="tool_elapsed", seconds=times[i])
        elif role == "tool":
            b.emit(type="tool_result",
                   name=names.get(m.get("tool_call_id"), "?"),
                   text=msg_text(m.get("content")))
    b.emit(type="turn_end")


class Backend:
    def __init__(self):
        self.lock = threading.Lock()
        self.cmds: queue.Queue = queue.Queue()
        self.interrupt = threading.Event()
        self.quit = threading.Event()
        self._id = 0

    def emit(self, **obj):
        line = json.dumps(obj, ensure_ascii=False)
        with self.lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def next_id(self):
        self._id += 1
        return self._id

    # --- callbacks handed to handle_tool_call ---

    def confirm(self, command, reason, working_dir, timeout,
                kind="run_command"):
        cid = self.next_id()
        self.emit(type="confirm", id=cid, command=command, reason=reason,
                  working_dir=working_dir, timeout=timeout, kind=kind)
        ping_text = f"[{kind}] accept?\n{command}"
        if reason:
            ping_text += f"\nreason: {reason}"
        token = ping(ping_text)
        return self._wait(cid, token)

    def ask(self, question):
        cid = self.next_id()
        self.emit(type="ask_user", id=cid, question=question)
        token = ping(f"[question] {question}")
        answer = self._wait(cid, token)
        return answer if answer.strip() else "[NO ANSWER]"

    def notify(self, text):
        self.emit(type="tool_note", text=text)

    def _wait(self, cid, prompt_token=None):
        """Block until the response tagged `cid` arrives — from the tui or,
        when prompt_token is set, from a discord reply to the prompt ping
        (first one wins; the other answer is simply never read). Other
        commands queue up untouched for the main loop. Queued responses
        take priority over a pending quit (piped-stdin testing sends the
        answer before stdin's EOF sets the quit flag)."""
        next_discord_check = 0.0
        while True:
            try:
                msg = self.cmds.get(timeout=0.2)
            except queue.Empty:
                if prompt_token is not None and time.time() >= next_discord_check:
                    next_discord_check = time.time() + 1.0
                    reply = discord_reply(prompt_token)
                    if reply:
                        self.emit(type="status", text="answered from discord")
                        self.emit(type="resolved", id=cid)
                        return reply
                if self.quit.is_set():
                    raise QuitRequested
                continue
            if msg.get("cmd") in ("confirm", "answer") and msg.get("id") == cid:
                return msg.get("answer", msg.get("text", "")) or ""
            if msg.get("cmd") == "quit":
                raise QuitRequested
            self.cmds.put(msg)

    def reader(self):
        """Read command lines from stdin on a background thread."""
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("cmd") == "interrupt":
                self.interrupt.set()
                continue
            if msg.get("cmd") == "quit":
                self.quit.set()
            self.cmds.put(msg)
        # stdin closed: treat as quit so the loop can save and exit
        self.quit.set()
        self.cmds.put({"cmd": "quit"})


def run(parsed) -> int:
    b = Backend()
    chat_name = parsed.chat_name
    memoryless = parsed.memoryless
    temporary = parsed.temporary
    auto_new = chat_name is None
    if auto_new:
        chat_name = next_chat_name()

    # sandbox: resumed chats restore their saved write root, everything
    # else (new chats, legacy chats) writes from the cwd
    root = sandbox.init_root(chat_name)

    tools, system_content = build_tools(memoryless)
    no_compact = getattr(parsed, "no_budget", False)
    messages = [{"role": "system", "content": system_content}]
    last_ctx_total = None

    b.emit(type="hello", chat_name=chat_name, temporary=temporary,
           memoryless=memoryless, auto_new=auto_new,
           ctx_size=localhost.CONTEXT_SIZE)
    unguarded = getattr(parsed, "unguarded", False)
    b.emit(type="status",
           text=f"sandbox: writes allowed in {root} (+ {sandbox.temp_root()})")
    if memoryless:
        b.emit(type="status", text="memoryless mode: memory tools disabled")
    if unguarded:
        b.emit(type="status", text="unguarded mode: commands run without prompting")
    if auto_new and not temporary:
        b.emit(type="status", text=f"new chat '{chat_name}', will be saved on exit")

    if not auto_new:
        loaded = load_chat(chat_name)
        if loaded is not None:
            saved, last_ctx_total, _ = loaded
            messages.extend(saved)
            _, total_raw, shown = history_window(saved)
            if total_raw > RAW_RESPONSE_LIMIT:
                b.emit(type="status",
                       text=f"resumed chat '{chat_name}' ({len(saved)} messages; "
                            f"showing the last {shown} of {total_raw} responses)")
            else:
                b.emit(type="status",
                       text=f"resumed chat '{chat_name}' with {len(saved)} saved messages")
            if last_ctx_total is not None:
                b.emit(type="context", used=last_ctx_total, total=localhost.CONTEXT_SIZE)
            replay_history(b, saved)
            # resumed above the compaction threshold? compact before the
            # first request instead of waiting for the next reply
            if (not no_compact
                    and needs_compaction(last_ctx_total, localhost.CONTEXT_SIZE)):
                path, baked = compact_chat(chat_name, messages,
                                           system_content, last_ctx_total)
                b.emit(type="status",
                       text=f"context >= {round(COMPACT_AT * 100)}%: compacted ({baked} messages "
                            f"stubbed), backup at {path}")
        else:
            b.emit(type="status",
                   text=f"no chat named '{chat_name}' found, starting a new one")

    threading.Thread(target=b.reader, daemon=True).start()

    saved_temp = None  # temp chat kept via ctrl+s; refreshed on quit
    try:
        while True:
            cmd = b.cmds.get()  # blocks until the next command arrives
            while cmd.get("cmd") == "interrupt":
                cmd = b.cmds.get()
            if cmd.get("cmd") == "quit":
                break
            if cmd.get("cmd") == "root":
                # /root <path> from the tui: move the sandbox write root.
                # persists with the chat on save; the model learns of it
                # from the user (no system-prompt note to go stale)
                path = (cmd.get("path") or "").strip()
                if not path:
                    b.emit(type="status", text="usage: /root <path>")
                    continue
                p = Path(os.path.expanduser(path))
                if not p.is_absolute():
                    p = Path.cwd() / p
                p = p.resolve()
                sandbox.set_root(p)
                b.emit(type="status", text=f"sandbox root -> {p}")
                continue
            if cmd.get("cmd") == "save":
                if not temporary:
                    b.emit(type="status",
                           text="not a temporary chat, nothing to save")
                else:
                    if saved_temp is None:
                        saved_temp = next_temp_chat_name()
                    path = save_chat(saved_temp, messages,
                                     ctx_total=last_ctx_total,
                                     write_root=sandbox.get_root())
                    b.emit(type="status",
                           text=f"saved chat '{saved_temp}' to {path}")
                continue
            user_text = (cmd.get("text") or "").strip()
            if not user_text:
                continue
            if user_text.lower() in {"quit", "exit"}:
                break
            b.emit(type="user", text=user_text)
            b.emit(type="turn_start")
            messages.append({"role": "user", "content": attach_images(user_text)})
            ctx_total = _generate(b, messages, tools, time.monotonic(),
                                  system_content,
                                  chat_name=chat_name, temporary=temporary,
                                  compact=not no_compact,
                                  unguarded=unguarded,
                                  baseline_ctx=last_ctx_total)
            if ctx_total is not None:
                last_ctx_total = ctx_total
            b.emit(type="turn_end")
    except QuitRequested:
        pass
    finally:
        if temporary:
            if saved_temp is not None:
                # keep it fresh: anything said after the last ctrl+s
                path = save_chat(saved_temp, messages,
                                 ctx_total=last_ctx_total,
                                 write_root=sandbox.get_root())
                b.emit(type="status",
                       text=f"saved chat '{saved_temp}' to {path}")
            else:
                b.emit(type="status", text="temporary chat, not saved")
        elif chat_name:
            path = save_chat(chat_name, messages, ctx_total=last_ctx_total,
                             write_root=sandbox.get_root())
            b.emit(type="status", text=f"saved chat '{chat_name}' to {path}")
        b.emit(type="done")
    return 0


def _generate(b: Backend, messages, tools, t0: float,
              system_content: str = "",
              chat_name: str | None = None, temporary: bool = False,
              compact: bool = True, unguarded: bool = False,
              baseline_ctx: int | None = None):
    """One user turn: stream, run tools, loop until the model replies
    without tool calls (or the user interrupts). `t0` is the turn start
    (monotonic), used for the responses' total-time stamps. Returns the
    latest prompt_progress total (context usage) or None. Mirrors the
    inner loop of localhost.py's CLI mode, with events instead of prints."""
    ctx_total = None
    connection_lost = False
    compacted_once = False

    while True:
        timings = None
        # thinking-block timing: t0 set when reasoning starts streaming,
        # elapsed emitted once when the phase leaves thinking
        think = {"t0": None, "elapsed": None}

        def close_thinking():
            if think["t0"] is not None and think["elapsed"] is None:
                think["elapsed"] = time.monotonic() - think["t0"]
                b.emit(type="thinking_elapsed",
                       seconds=round(think["elapsed"], 1))

        try:
            with client.chat.completions.stream(
                model="local",
                messages=messages,
                tools=tools,
                stream_options={"include_usage": True},
                extra_body={"return_progress": True,
                            "timings_per_token": True},
            ) as stream:
                phase = None
                last_prog = 0.0
                last_ctx = 0.0
                last_stats = 0.0
                tool_seen: set[int] = set()
                first = True
                final = None
                interrupted = False
                auto_paused = False
                # strata sends timings only on the FINAL chunk (it ignores
                # timings_per_token), so the per-chunk live-ctx update below
                # never fires there — feed the footer counter from /status
                # while it decodes instead. llama-server keeps the timings
                # path (no /status endpoint -> SERVER_HAS_STATUS false).
                status_stop = threading.Event()
                # trips when ctx crosses COMPACT_AT mid-generation: stop the
                # stream, bake the compaction, resume where it left off
                auto_stop = threading.Event()
                # last pp rate from the prompt_progress chunks (tokens per
                # second), for the live pp/tg footer line. computed from
                # chunk-to-chunk deltas (processed/time_ms mixes cache-served
                # tokens into a tiny timer and reads absurd), lightly smoothed
                live_pp = [None]
                pp_track = [0, 0.0]  # last (processed, monotonic wall)

                def auto_ok(used_now):
                    return (localhost.CONTEXT_SIZE and compact and chat_name
                            and not temporary and not compacted_once
                            and needs_compaction(used_now,
                                                 localhost.CONTEXT_SIZE))

                def poll_status():
                    while not status_stop.is_set():
                        status_stop.wait(0.75)
                        st = localhost.fetch_server_status()
                        if not st or not st.get("busy"):
                            continue
                        used = ((st.get("prompt_tokens") or 0)
                                + (st.get("generated") or 0))
                        if used:
                            b.emit(type="context", used=used,
                                   total=localhost.CONTEXT_SIZE)
                            if auto_ok(used):
                                auto_stop.set()
                        # live pp/tg line: pp from the prompt_progress
                        # chunks, tg from /status. the official final line
                        # (from the last chunk's timings) overwrites this
                        # at the end of the turn
                        pp = live_pp[0]
                        tg = st.get("tokens_per_s")
                        if pp is not None or tg:
                            pp_str = (f"pp: {pp:.1f} t/s"
                                      if pp is not None else "pp: n/a")
                            tg_str = (f"tg: {tg:.1f} t/s" if tg
                                      else "tg: n/a")
                            b.emit(type="stats", text=f"{pp_str} | {tg_str}")

                if localhost.SERVER_HAS_STATUS:
                    threading.Thread(target=poll_status,
                                     daemon=True).start()
                try:
                    for event in stream:
                        if b.interrupt.is_set():
                            interrupted = True
                            final = stream.current_completion_snapshot
                            break
                        if auto_stop.is_set():
                            # COMPACT_AT ctx mid-generation: stop here, compact,
                            # and resume on the next pass
                            auto_paused = True
                            final = stream.current_completion_snapshot
                            break
                        if event.type == "chunk":
                            chunk = event.chunk
                            extra = getattr(chunk, "model_extra", None) or {}

                            # prompt_progress chunk (return_progress=True)
                            pp = extra.get("prompt_progress")
                            if pp:
                                total = pp.get("total", 0)
                                if total:
                                    ctx_total = total
                                    # pp rate for the live footer line
                                    processed = pp.get("processed", 0)
                                    wall = time.monotonic()
                                    last_p, last_w = pp_track
                                    if wall > last_w and processed >= last_p:
                                        rate = ((processed - last_p)
                                                / (wall - last_w))
                                        if rate > 0:
                                            live_pp[0] = (rate if live_pp[0] is None
                                                          else 0.7 * live_pp[0]
                                                          + 0.3 * rate)
                                    pp_track[0], pp_track[1] = processed, wall
                                    now = time.time()
                                    if now - last_prog > 0.1:
                                        last_prog = now
                                        b.emit(type="progress",
                                               text=f"progress "
                                                    f"{100 * pp.get('processed', 0) / total:.0f}%")
                                        # keep the footer's ctx counter live
                                        # while the prompt is processed
                                        b.emit(type="context",
                                               used=total,
                                               total=localhost.CONTEXT_SIZE)
                                continue

                            first = False

                            chunk_timings = getattr(chunk, "timings", None) or extra.get("timings")
                            if chunk_timings:
                                timings = chunk_timings
                                # live ctx while generating: prompt size plus
                                # the tokens decoded so far (throttled)
                                n_gen = chunk_timings.get("predicted_n")
                                if ctx_total is not None and n_gen:
                                    now = time.time()
                                    if now - last_ctx > 0.25:
                                        last_ctx = now
                                        b.emit(type="context",
                                               used=ctx_total + n_gen,
                                               total=localhost.CONTEXT_SIZE)
                                    if auto_ok(ctx_total + n_gen):
                                        auto_stop.set()
                                # llama-server has no /status: the per-chunk
                                # timings carry a live tg rate, so show it
                                # (throttled). on strata this block only
                                # fires on the final chunk, where the
                                # post-turn stats line covers it anyway
                                tg_now = chunk_timings.get("predicted_per_second")
                                if tg_now:
                                    now = time.time()
                                    if now - last_stats > 1.0:
                                        last_stats = now
                                        pp_str = (f"pp: {live_pp[0]:.1f} t/s"
                                                  if live_pp[0] is not None
                                                  else "pp: n/a")
                                        b.emit(type="stats",
                                               text=f"{pp_str} | tg: {tg_now:.1f} t/s")

                            if chunk.choices:
                                delta = chunk.choices[0].delta

                                reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                                if reasoning:
                                    if phase != "thinking":
                                        phase = "thinking"
                                        think["t0"] = time.monotonic()
                                        think["elapsed"] = None
                                        b.emit(type="phase", phase=phase)
                                    b.emit(type="thinking", text=reasoning)
                                    continue

                                if delta.tool_calls:
                                    if phase != "tool":
                                        close_thinking()
                                        phase = "tool"
                                        b.emit(type="phase", phase=phase)
                                    for tc in delta.tool_calls:
                                        key = tc.index if tc.index is not None else 0
                                        if key not in tool_seen and tc.function and tc.function.name:
                                            tool_seen.add(key)
                                            b.emit(type="tool_start",
                                                   name=tc.function.name,
                                                   index=key)
                                        if tc.function and tc.function.arguments:
                                            # index matters: parallel calls
                                            # interleave their arg deltas
                                            b.emit(type="tool_delta",
                                                   text=tc.function.arguments,
                                                   index=key)
                                    continue

                        if event.type == "content.delta" and event.delta:
                            if phase != "responding":
                                close_thinking()
                                phase = "responding"
                                b.emit(type="phase", phase=phase)
                            b.emit(type="response", text=event.delta)
                except LengthFinishReasonError:
                    # context/token limit hit mid-response; keep what was generated
                    final = stream.current_completion_snapshot
                    b.emit(type="status", text="length limit reached, using partial response")
                finally:
                    status_stop.set()

                b.interrupt.clear()
                if final is None:
                    final = stream.get_final_completion()

        except BadRequestError as exc:
            # prompt exceeded the context window. first try the cheap bake:
            # one destructive compaction per turn (with backup). only if
            # that trims nothing — or the retry still overflows — does
            # handle_overflow start popping oldest messages
            if (not compacted_once and compact and chat_name
                    and not temporary):
                compacted_once = True
                path, baked = compact_chat(chat_name, messages,
                                           system_content)
                b.emit(type="status",
                       text=f"context overflow: compacted ({baked} messages "
                            f"stubbed), backup at {path}")
                if baked:
                    continue
            trimmed = handle_overflow(messages, exc)
            if trimmed is None:
                raise
            needed, avail = trimmed
            b.emit(type="status",
                   text=f"context overflow: {needed} > {avail} tokens, dropping oldest messages")
            continue
        except APIConnectionError:
            # llama-server isn't running; drop the user message so a resend
            # doesn't duplicate it, and bail out to re-prompt
            messages.pop()
            base = str(client.base_url).rstrip("/").removesuffix("/v1")
            b.emit(type="status",
                   text=f"llama-server not reachable at {base} — start it, then send your message again")
            b.emit(type="undo_user")
            connection_lost = True
            break
        if connection_lost:
            return ctx_total

        # a turn (or an interrupted generation) can end while still in
        # thinking — stamp that block too
        if phase == "thinking":
            close_thinking()

        msg = final.choices[0].message

        # strata skips prompt_progress on small/cached prompts, so ctx_total
        # can be unset even though the server reported usage — fall back to
        # the usage block so the final counter and the saved ctx survive
        usage_fb = getattr(final, "usage", None)
        if ctx_total is None and usage_fb is not None \
                and getattr(usage_fb, "prompt_tokens", None):
            ctx_total = usage_fb.prompt_tokens

        # the SDK's stream accumulator concatenates role deltas, and
        # llama-server sends a role delta on every progress partial
        if msg.role and msg.role != "assistant" and msg.role.startswith("assistant"):
            msg.role = "assistant"

        # a cancelled generation can leave broken tool-call args; drop those
        broken_args = False
        for call in msg.tool_calls or []:
            try:
                json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                broken_args = True
                break
        keep_msg = bool(msg.content) or (msg.tool_calls and not broken_args)
        # total time of the turn so far; stamped on the response
        elapsed = time.monotonic() - t0
        had_reasoning = bool(getattr(msg, "reasoning_content", None)
                             or getattr(msg, "reasoning", None))
        if not interrupted or keep_msg:
            if keep_msg and (msg.content or had_reasoning):
                # dict + timing keys so the tui can stamp this message now
                # and on resume (the openai client passes extra keys
                # through, llama-server ignores them)
                md = serialize_message(msg)
                if msg.content:
                    md["elapsed"] = round(elapsed, 1)
                if had_reasoning and think["elapsed"] is not None:
                    md["thinking_elapsed"] = round(think["elapsed"], 1)
                messages.append(md)
            else:
                messages.append(msg)
        # interrupted with nothing generated -> drop the empty partial entirely
        if keep_msg and msg.content:
            b.emit(type="elapsed", seconds=elapsed)

        # COMPACT_AT ctx hit mid-generation: the partial stays in history, bake
        # the compaction now, and re-stream with a continue marker so the
        # model picks its own text back up instead of restarting cold
        if auto_paused:
            # a tool call caught mid-flight needs a result or the next
            # request dangles — and a dangling one makes the model
            # hallucinate the output as if the tool had run
            if keep_msg:
                for call in msg.tool_calls or []:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": ("[stopped for context compaction — "
                                    "rerun if you still need it]"),
                    })
            marker = (f"[context hit {round(COMPACT_AT * 100)}% — compacted, "
                      "continue where you left off]")
            messages.append({"role": "user", "content": marker})
            b.emit(type="user", text=marker)
            path, baked = compact_chat(chat_name, messages, system_content)
            compacted_once = True
            b.emit(type="status",
                   text=f"context >= {round(COMPACT_AT * 100)}%: compacted mid-turn ({baked} "
                        f"messages stubbed), continuing — backup at {path}")
            continue

        # the final context update should include what was just generated,
        # matching the live counter shown during the generation
        gen_tokens = 0
        usage = getattr(final, "usage", None)
        if usage is not None and getattr(usage, "completion_tokens", None):
            gen_tokens = usage.completion_tokens

        # what finish_context() actually emitted (prompt + gen) — the value
        # _generate must RETURN so the saved/resumed ctx matches the footer
        final_used = [None]

        if timings:
            # compact: the tui shows this in the footer, so no detail dumps
            pp_tps = timings.get("prompt_per_second")
            tg_tps = timings.get("predicted_per_second")
            pp_str = f"pp: {pp_tps:.1f} t/s" if pp_tps is not None else "pp: n/a"
            tg_str = f"tg: {tg_tps:.1f} t/s" if tg_tps is not None else "tg: n/a"
            b.emit(type="stats", text=f"{pp_str} | {tg_str}")

        def finish_context():
            """Emit the final ctx counter, compacting the chat destructively
            if we're at/over the threshold (backup -> baked-in stubs).

            ctx_total can be None even on a finished turn: strata skips
            prompt_progress on cached prompts, and an interrupted turn's
            snapshot often has no usage block. a turn must never be SILENT
            on the ctx line (the tui footer freezes on the last value), so
            fall back to the previous turn's ctx — slightly stale (missing
            this turn's prompt growth) but monotonic, and the next turn's
            emit corrects it."""
            base = ctx_total or baseline_ctx
            if not base:
                return
            used = base + gen_tokens
            final_used[0] = used
            b.emit(type="context", used=used, total=localhost.CONTEXT_SIZE)
            # (not compacted_once: this turn may have already compacted on
            # overflow — re-baking would clobber the backup with a stubbed
            # copy)
            if (compact and chat_name and not temporary
                    and not compacted_once
                    and needs_compaction(used, localhost.CONTEXT_SIZE)):
                path, baked = compact_chat(chat_name, messages,
                                           system_content, used)
                b.emit(type="status",
                       text=f"context >= {round(COMPACT_AT * 100)}%: compacted ({baked} messages "
                            f"stubbed), backup at {path}")

        if interrupted:
            # same dangling-tool-call guard as the auto-compact path:
            # close any call caught mid-flight before the marker
            if keep_msg:
                for call in msg.tool_calls or []:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": "[interrupted before running]",
                    })
            messages.append({"role": "user",
                             "content": "[interrupted the generation]"})
            b.emit(type="user", text="[interrupted the generation]")
            finish_context()
            return final_used[0] if final_used[0] is not None else ctx_total

        if not msg.tool_calls:
            finish_context()
            return final_used[0] if final_used[0] is not None else ctx_total

        # per-call wall times, saved alongside the calls for replay
        amsg = messages[-1]
        if not isinstance(amsg, dict):
            amsg = serialize_message(amsg)
            messages[-1] = amsg
        tool_times = amsg.setdefault("tool_times", [])
        for call in msg.tool_calls:
            t_call = time.monotonic()
            output = handle_tool_call(call, confirm=b.confirm, ask=b.ask,
                                      notify=b.notify, unguarded=unguarded)
            tsec = round(time.monotonic() - t_call, 1)
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": output,
            })
            b.emit(type="tool_result", name=call.function.name, text=output)
            tool_times.append(tsec)
            b.emit(type="tool_elapsed", seconds=tsec)
        # loop back around to stream the next assistant message
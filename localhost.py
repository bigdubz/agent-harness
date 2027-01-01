"""CLI chat runner. The reusable pieces (tool dispatch, chat persistence,
overflow trimming) live in agent.py; this file is only the stdin/stdout loop,
streaming display, and interrupt handling."""

import argparse
import json
import os
import select
import sys
import threading
import urllib.request

from tools import read_memory, sandbox
from agent import (handle_tool_call, handle_overflow, attach_images,
                   load_chat, save_chat, next_chat_name, next_temp_chat_name)
from context_view import compact_chat, needs_compaction, COMPACT_AT
from tool_schemas import TOOLS
from style import StreamFormatter, dim
from openai import OpenAI, LengthFinishReasonError, BadRequestError, APIConnectionError

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="local")

phase = None
formatter = None  # active markdown formatter while streaming a response


def set_phase(new_phase: str, label: str):
    global phase, formatter
    if phase != new_phase:
        if formatter is not None:
            print(formatter.flush(), end="", flush=True)
            formatter = None
        if phase is not None:
            print()
        print(dim(f"[{label}] "), end="", flush=True)
        phase = new_phase


SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]  # from spinner.sh


def get_context_size():
    """Fetch the server's context size once at startup (n_ctx from /slots)."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/slots", timeout=2) as resp:
            slots = json.loads(resp.read())
        return slots[0].get("n_ctx") if slots else None
    except Exception:
        return None


def fetch_server_status():
    """One live /status snapshot from strata (busy/phase/prompt_tokens/
    generated/tokens_per_s/tail). None when the endpoint is missing
    (llama-server doesn't have it) or unreachable."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/status", timeout=1) as resp:
            st = json.loads(resp.read())
        if isinstance(st, dict) and "generated" in st and "busy" in st:
            return st
    except Exception:
        pass
    return None


CONTEXT_SIZE = get_context_size()
SERVER_HAS_STATUS = fetch_server_status() is not None


def build_tools(memoryless: bool):
    """Return (tools, system_content) for a run, memoryless or not."""
    if memoryless:
        tools = [t for t in TOOLS
                 if t["function"]["name"] not in {"read_memory", "update_memory"}]
        system_content = ("You are Qwen running locally, in a temporary-chat style session: "
                          "memory tools are disabled for this run, so nothing persists to memory. "
                          "Call web_search whenever you need up-to-date information. "
                          "Otherwise answer directly.")
    else:
        tools = TOOLS
        system_content = (
            "Your persistent memory (memory.md) is organized in sections. The table of contents "
            "and the mandatory sections (about, communication_style, memory_rules) are injected "
            "below, so you don't need to read them via tools. Read other sections only when the "
            "topic calls for it: call read_memory with that section name (the toc lists what "
            "exists). Call web_search whenever you need up-to-date information. Otherwise answer "
            "directly.\n\n" + read_memory.bootstrap_context()
        )
    return tools, system_content


def format_usage(total: int) -> str:
    """Context-usage string, shared by the progress display, the after-reply
    line, and the on-resume line."""
    if CONTEXT_SIZE:
        return f"{total}/{CONTEXT_SIZE} ({100 * total / CONTEXT_SIZE:.0f}%)"
    return str(total)


def prompt_progress_loop(stop: threading.Event, progress: list):
    """Animate a spinner (frames from spinner.sh, 10fps) and show the prompt
    progress text in place. progress[0] is updated by the stream loop with
    llama-server's own prompt_progress values (via return_progress)."""
    frame = 0
    while not stop.is_set():
        print(f"\r  {SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]} {progress[0]}",
              end="", flush=True)
        frame += 1
        stop.wait(0.1)


def read_multiline() -> str:
    """Read a multi-line message. Empty line ends input; a truly empty
    first line returns "" (which the main loop treats as quit).
    Lines with only spaces are kept, so blank-ish lines can live inside
    a message."""
    lines = []
    while (line := input(" ... " if lines else "\nYou: ")) != "":
        lines.append(line)
    return "\n".join(lines)


def stdin_listener(stop_event: threading.Event, result: list):
    """Capture one stdin line while the model generates.
    Enter on an empty line = cancel with no message.
    A non-empty line = cancel, and the line becomes the next user message.
    Uses raw os.read on fd 0 so it doesn't fight input()'s buffering.
    """
    buf = ""
    while not stop_event.is_set():
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0.05)
        except (ValueError, OSError):
            # OSError on windows: select only accepts sockets there,
            # so the interrupt feature just stays inactive
            return
        if not ready:
            continue
        ch = os.read(0, 1)
        if ch in (b"", b"\n"):
            result.append(buf)
            return
        buf += ch.decode(errors="replace")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the local chat loop.")
    parser.add_argument("chat_name", nargs="?", default=None,
                        help="name of an existing chat in chats/ to continue")
    parser.add_argument("-m", "--memoryless", action="store_true", default=False,
                        help="run without memory tools (temporary-chat style)")
    parser.add_argument("-t", "--temporary", action="store_true", default=False,
                        help="don't save the chat on exit")
    parser.add_argument("--no-budget", action="store_true", default=False,
                        help="never compact the chat (raw history forever, "
                             "no destructive trimming at 90%%)")
    parser.add_argument("-u", "--unguarded", action="store_true", default=False,
                        help="run any command without prompting (skips the "
                             "safe-command guard; ask_user still prompts)")
    parser.add_argument("--json-events", action="store_true", default=False,
                        help="speak newline-delimited JSON on stdio (used by the TUI frontend)")
    parsed = parser.parse_args()
    if parsed.temporary and parsed.chat_name:
        parser.error("-t (temporary) cannot be combined with a chat name, "
                     "since a resumed chat would never be saved back")
    if parsed.json_events:
        import jsonchat
        sys.exit(jsonchat.run(parsed))
    chat_name = parsed.chat_name
    memoryless = parsed.memoryless
    temporary = parsed.temporary
    auto_new = chat_name is None
    if auto_new:
        chat_name = next_chat_name()
        if not temporary:
            print(dim(f"[new chat '{chat_name}', will be saved on exit]"))

    # sandbox: resumed chats restore their saved write root, everything
    # else (new chats, legacy chats) writes from the cwd
    root = sandbox.init_root(chat_name)
    print(dim(f"[sandbox: writes allowed in {root} "
              f"(+ {sandbox.temp_root()}); everywhere else is read-only]"))

    if memoryless:
        print(dim("[memoryless mode: memory tools disabled]"))
    if parsed.unguarded:
        print(dim("[unguarded mode: commands run without prompting]"))
    tools, system_content = build_tools(memoryless)

    messages = [
        {
            "role": "system",
            "content": system_content,
        }
    ]

    # context usage of the latest request; persisted with the chat so it can
    # be shown again on resume without sending a message
    last_ctx_total = None

    if not auto_new:
        loaded = load_chat(chat_name)
        if loaded is not None:
            saved, last_ctx_total, _ = loaded
            messages.extend(saved)
            print(dim(f"[resumed chat '{chat_name}' with {len(saved)} saved messages]"))
            if last_ctx_total is not None:
                print(dim(f"  context: {format_usage(last_ctx_total)}"))
            # resumed above the compaction threshold? compact before the
            # first request instead of waiting for the next reply
            if (not parsed.no_budget
                    and needs_compaction(last_ctx_total, CONTEXT_SIZE)):
                path, baked = compact_chat(chat_name, messages,
                                           system_content, last_ctx_total)
                print(dim(f"  [context >= 90%: compacted ({baked} messages "
                          f"stubbed), backup at {path}]"))
        else:
            print(dim(f"[no chat named '{chat_name}' found, starting a new one]"))

    try:
        pending_input = None
        while True:
            if pending_input is not None:
                user_input = pending_input
                pending_input = None
            else:
                try:
                    user_input = read_multiline().strip()
                except (EOFError, KeyboardInterrupt):
                    user_input = "quit"
            if not user_input or user_input.lower() in {"exit", "quit"}:
                break
            messages.append({"role": "user", "content": attach_images(user_input)})

            quit_requested = False
            connection_lost = False
            compacted_once = False

            while True:
                timings = None
                interrupt = None
                ctx_total = None

                try:
                    with client.chat.completions.stream(
                        model="local",
                        messages=messages,
                        tools=tools,
                        stream_options={"include_usage": True},
                        extra_body={"return_progress": True},
                    ) as stream:
                        stop_progress = threading.Event()
                        prompt_progress = ["progress: 0.00"]
                        threading.Thread(target=prompt_progress_loop,
                                         args=(stop_progress, prompt_progress),
                                         daemon=True).start()
                        stop_listener = threading.Event()
                        listener_out: list[str] = []
                        threading.Thread(target=stdin_listener,
                                         args=(stop_listener, listener_out), daemon=True).start()
                        first = True
                        final = None
                        try:
                            for event in stream:
                                if listener_out and not stop_listener.is_set():
                                    stop_listener.set()
                                    print("\r  [interrupt registered]", flush=True)
                                    final = stream.current_completion_snapshot
                                    break
                                if event.type == "chunk":
                                    chunk = event.chunk
                                    extra = getattr(chunk, "model_extra", None) or {}

                                    # prompt_progress chunk (return_progress=True):
                                    # llama-server's own progress, fixed total
                                    pp = extra.get("prompt_progress")
                                    if pp:
                                        total = pp.get("total", 0)
                                        if total:
                                            # remember the context usage of the
                                            # latest request to print after the
                                            # reply and persist with the chat
                                            ctx_total = total
                                            last_ctx_total = total
                                            prompt_progress[0] = (
                                                f"progress: {pp.get('processed', 0) / total:.2f}, "
                                                f"{format_usage(total)}")
                                        continue

                                    if first:
                                        first = False
                                        stop_progress.set()
                                        print("\r\033[K", end="")  # wipe the progress line

                                    chunk_timings = getattr(chunk, "timings", None) or extra.get("timings")
                                    if chunk_timings:
                                        timings = chunk_timings

                                    if chunk.choices:
                                        delta = chunk.choices[0].delta

                                        reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                                        if reasoning:
                                            set_phase("thinking", "Thinking")
                                            print(dim(reasoning), end="", flush=True)
                                            continue

                                        if delta.tool_calls:
                                            set_phase("tool_call", "Calling tool")
                                            for tc in delta.tool_calls:
                                                if tc.function and tc.function.arguments:
                                                    print(dim(tc.function.arguments), end="", flush=True)
                                            continue

                                if event.type == "content.delta" and event.delta:
                                    set_phase("responding", "Response")
                                    if formatter is None:
                                        formatter = StreamFormatter()
                                    print(formatter.feed(event.delta), end="", flush=True)
                        except KeyboardInterrupt:
                            print()
                            quit_requested = True
                        except LengthFinishReasonError as exc:
                            # context/token limit hit mid-response; keep what was generated
                            print()
                            print(dim("  [length limit reached, using partial response]"))
                            final = exc.completion

                        stop_progress.set()
                        stop_listener.set()
                        if formatter is not None:
                            print(formatter.flush(), end="", flush=True)
                            formatter = None
                        if listener_out:
                            interrupt = listener_out[0]
                        if final is None:
                            final = stream.get_final_completion()

                except BadRequestError as exc:
                    # prompt itself exceeded the context window. first try
                    # the cheap bake: one destructive compaction per turn
                    # (with backup). only if that trims nothing — or the
                    # retry still overflows — does handle_overflow start
                    # popping oldest messages
                    if (not compacted_once and not parsed.no_budget
                            and chat_name and not temporary):
                        compacted_once = True
                        path, baked = compact_chat(chat_name, messages,
                                                   system_content)
                        print(dim(f"\n  [context overflow: compacted "
                                  f"({baked} messages stubbed), backup at "
                                  f"{path}]"))
                        if baked:
                            continue
                    trimmed = handle_overflow(messages, exc)
                    if trimmed is None:
                        raise
                    needed, avail = trimmed
                    print(dim(f"\n  [context overflow: {needed} > {avail} tokens, dropping oldest messages]"))
                    continue
                except APIConnectionError:
                    # llama-server isn't running (yet); drop the message we
                    # already appended so it isn't duplicated on retry, and
                    # bail out to the outer loop to re-prompt instead of
                    # retrying (a bare continue would loop the inner retry loop)
                    messages.pop()
                    base = str(client.base_url).rstrip("/").removesuffix("/v1")
                    print(dim(f"\n  [llama-server not reachable at {base} "
                              f"— start it, then send your message again]"))
                    connection_lost = True
                    break
                if connection_lost:
                    continue
                if quit_requested:
                    break

                print()
                msg = final.choices[0].message

                # strata skips prompt_progress on small/cached prompts, so
                # ctx_total can be unset even though the server reported
                # usage — fall back to the usage block so the after-reply
                # context line (and compaction trigger) still fire
                usage_fb = getattr(final, "usage", None)
                if ctx_total is None and usage_fb is not None \
                        and getattr(usage_fb, "prompt_tokens", None):
                    ctx_total = usage_fb.prompt_tokens
                    last_ctx_total = ctx_total

                # the SDK's stream accumulator concatenates role deltas, and
                # llama-server sends a role delta on every progress partial,
                # so the saved role can come out "assistantassistant..."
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
                if interrupt is None or keep_msg:
                    messages.append(msg)
                # interrupted with nothing generated (e.g. cancelled during prompt
                # processing) -> drop the empty partial message entirely

                if timings:
                    pp_tps = timings.get("prompt_per_second")
                    tg_tps = timings.get("predicted_per_second")
                    prompt_n = timings.get("prompt_n")
                    cache_n = timings.get("cache_n")
                    pred_n = timings.get("predicted_n")

                    pp_str = f"pp: {pp_tps:.1f} t/s ({prompt_n} eval, {cache_n} cached)" if pp_tps is not None else "pp: n/a"
                    tg_str = f"tg: {tg_tps:.1f} t/s ({pred_n} toks)" if tg_tps is not None else "tg: n/a"
                    print(dim(f"\n{pp_str} | {tg_str}"))

                if interrupt is not None:
                    # close any tool call caught mid-flight: a dangling
                    # tool_call makes the model hallucinate the output as
                    # if the tool had run
                    if keep_msg:
                        for call in msg.tool_calls or []:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": call.id,
                                "content": "[interrupted before running]",
                            })
                    if interrupt.strip():
                        print(f"You: {interrupt.strip()}")
                        pending_input = interrupt.strip()
                    else:
                        messages.append({"role": "user",
                                         "content": "[interrupted the generation]"})
                    break

                if not msg.tool_calls:
                    break

                for call in msg.tool_calls:
                    output = handle_tool_call(call, unguarded=parsed.unguarded)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": output,
                    })

            if quit_requested:
                break

            # total context usage after the model's reply, right before "You: "
            # a turn can end with no ctx value (interrupted turn, no usage
            # block) — fall back to the last known ctx so the line never
            # goes silent and the footer/save don't freeze on a stale value
            if not ctx_total:
                ctx_total = last_ctx_total
            if ctx_total:
                # count what was just generated, so the printed/saved value
                # matches what the live counter showed (prompt + gen) — the
                # prompt-only value used to "lose" the last turn on resume
                ctx_total += getattr(usage_fb, "completion_tokens", None) or 0
                last_ctx_total = ctx_total
                print(dim(f"\n  context: {format_usage(ctx_total)}"))
                # destructive compaction once the window is (mostly) full
                # (skipped if this turn already compacted on overflow —
                # re-baking would clobber the backup with a stubbed copy)
                if (chat_name and not temporary and not parsed.no_budget
                        and not compacted_once
                        and needs_compaction(ctx_total, CONTEXT_SIZE)):
                    path, baked = compact_chat(chat_name, messages,
                                               system_content, ctx_total)
                    print(dim(f"  [context >= 90%: compacted ({baked} messages "
                              f"stubbed), backup at {path}]"))

    finally:
        if temporary:
            # "no wait, i want to KEEP this one" — offer to save before vanishing
            try:
                ans = input(dim("\nsave this chat? [y/N] ")).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = ""
            if ans in {"y", "yes"}:
                name = next_temp_chat_name()
                path = save_chat(name, messages, ctx_total=last_ctx_total,
                                 write_root=sandbox.get_root())
                print(dim(f"[saved chat '{name}' to {path}]"))
            else:
                print(dim("\n[temporary chat, not saved]"))
        elif chat_name:
            path = save_chat(chat_name, messages, ctx_total=last_ctx_total,
                             write_root=sandbox.get_root())
            print(dim(f"\n[saved chat '{chat_name}' to {path}]"))

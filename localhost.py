import argparse
import json
import os
import select
import sys
import threading
import urllib.request
from pathlib import Path
import update_memory as memory
import read_memory
import run_command
import files
import web
import ask_user
from tool_schemas import TOOLS
from openai import OpenAI, LengthFinishReasonError, BadRequestError

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="local")

phase = None

def set_phase(new_phase: str, label: str):
    global phase
    if phase != new_phase:
        if phase is not None:
            print()
        print(f"[{label}] ", end="", flush=True)
        phase = new_phase

def handle_tool_call(call) -> str:
    """Execute one tool call and return the output string."""
    args = json.loads(call.function.arguments)

    if call.function.name == "web_search":
        query = args.get("query", "")
        print(f"  [searching: {query}]")
        return web.run_search_file(query)

    elif call.function.name == "fetch_source":
        url = args.get("url", "")
        max_chars = int(args.get("max_chars", 12000))
        print(f"  [fetching: {url}]")
        return web.fetch_source(url, max_chars=max_chars)

    elif call.function.name == "read_memory":
        print(f"  [reading memory]")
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
        print(f"  [updating memory]")
        try:
            res = memory.update_memory(
                action=args["action"],
                section=args["section"],
                target=args.get("target"),
                content=args.get("content"),
                create_section=args.get("create_section", True),
                delete_section=args.get("delete_section", False),
                backup=True,
            )
            return json.dumps({
                "ok": res.ok,
                "action": res.action,
                "section": res.section,
                "message": res.message,
                "updated_section": res.section_markdown,
            })
        except memory.MemoryError as exc:
            return json.dumps({"ok": False, "error": str(exc)})

    elif call.function.name == "run_command":
        cmd = args.get("command")
        reason = args.get("reason", "")
        wd = args.get("working_dir", None)
        timeout = args.get("timeout_seconds", 30)

        print(f"\n  [run_command] {cmd}")
        if reason:
            print(f"  reason: {reason}")
        print(f"  working_dir: {wd if wd else 'current dir'} | timeout: {timeout}s")
        try:
            answer = input("  Accept? [y/n] (or type anything else to reject): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
            print()  # keep the shell tidy after ctrl-c

        if answer in {"y", "yes"}:
            output = run_command.run_command(cmd, wd, timeout)
            print(f"  [ran a command: {cmd} in {wd} with {timeout}s timeout]")
        else:
            reason = "" if answer in {"n", "no"} else answer
            output = "[REJECTED by user] The command was not run."
            if reason:
                output += f" User note: {reason}"
            if wd:
                output += f" (would have run in: {wd})"
        return output

    elif call.function.name == "ask_user":
        return ask_user.ask_user(args.get("question"))

    elif call.function.name == "edit_file":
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

CHATS_DIR = Path(__file__).resolve().parent / "chats"


def prompt_progress_loop(stop: threading.Event):
    """Poll llama-server /slots and print prompt-processing progress in place."""
    while not stop.is_set():
        try:
            with urllib.request.urlopen("http://127.0.0.1:8080/slots", timeout=1) as resp:
                slots = json.loads(resp.read())
            if slots:
                total = slots[0].get("n_prompt_tokens", 0)
                done = slots[0].get("n_prompt_tokens_processed", 0)
                cached = slots[0].get("n_prompt_tokens_cache", 0)
                if total:
                    print(f"\r  [prompt: {done}/{total} tokens, {cached} cached]",
                          end="", flush=True)
        except Exception:
            pass
        stop.wait(0.2)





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


def serialize_message(msg) -> dict:
    """Convert a message (dict or openai message object) to a JSON-safe dict."""
    if isinstance(msg, dict):
        return msg
    return msg.model_dump(exclude_none=True)


def load_chat(name: str):
    """Return the saved messages for chat `name`, or None if it doesn't exist."""
    path = CHATS_DIR / f"{name}.json"
    if path.exists():
        saved = json.loads(path.read_text()).get("messages", [])
        # drop saved system messages; the fresh one is added in main
        return [m for m in saved
                if not (isinstance(m, dict) and m.get("role") == "system")]
    return None


def next_chat_name() -> str:
    """Return the next sequential chat name: chat_001, chat_002, ..."""
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    n = 1
    while (CHATS_DIR / f"chat_{n:03d}.json").exists():
        n += 1
    return f"chat_{n:03d}"


def save_chat(name: str, messages: list):
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    path = CHATS_DIR / f"{name}.json"
    payload = {
        "chat_name": name,
        "messages": [serialize_message(m) for m in messages],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the local chat loop.")
    parser.add_argument("chat_name", nargs="?", default=None,
                        help="name of an existing chat in chats/ to continue")
    parser.add_argument("-m", "--memoryless", action="store_true", default=False,
                        help="run without memory tools (temporary-chat style)")
    parser.add_argument("-t", "--temporary", action="store_true", default=False,
                        help="don't save the chat on exit")
    parsed = parser.parse_args()
    if parsed.temporary and parsed.chat_name:
        parser.error("-t (temporary) cannot be combined with a chat name, "
                     "since a resumed chat would never be saved back")
    chat_name = parsed.chat_name
    memoryless = parsed.memoryless
    temporary = parsed.temporary
    auto_new = chat_name is None
    if auto_new:
        chat_name = next_chat_name()
        if not temporary:
            print(f"[new chat '{chat_name}', will be saved on exit]")

    if memoryless:
        print("[memoryless mode: memory tools disabled]")
        tools = [t for t in TOOLS
                 if t["function"]["name"] not in {"read_memory", "update_memory"}]
        system_content = ("You are Qwen running locally, in a temporary-chat style session: "
                          "memory tools are disabled for this run, so nothing persists to memory. "
                          "Call web_search whenever you need up-to-date information. "
                          "Otherwise answer directly.")
    else:
        tools = TOOLS
        system_content = ("Before your first response, call read_memory with list_sections=true to see the "
                          "table of contents, then read the sections important for the conversation. "
                          "about and communication_style are mandatory every time. Read other "
                          "sections only when the topic calls for it (check toc first, then fetch just "
                          "that section). Call web_search whenever you need up-to-date information. "
                          "Otherwise answer directly.")

    messages = [
        {
            "role": "system",
            "content": system_content,
        }
    ]

    if not auto_new:
        saved = load_chat(chat_name)
        if saved is not None:
            messages.extend(saved)
            print(f"[resumed chat '{chat_name}' with {len(saved)} saved messages]")
        else:
            print(f"[no chat named '{chat_name}' found, starting a new one]")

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
            messages.append({"role": "user", "content": user_input})
    
            quit_requested = False
    
            while True:
                timings = None
                interrupt = None
    
                try:
                    with client.chat.completions.stream(
                        model="local",
                        messages=messages,
                        tools=tools,
                        stream_options={"include_usage": True},
                    ) as stream:
                        stop_progress = threading.Event()
                        threading.Thread(target=prompt_progress_loop,
                                         args=(stop_progress,), daemon=True).start()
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
                                if first:
                                    first = False
                                    stop_progress.set()
                                    print("\r\033[K", end="")  # wipe the progress line
                                if event.type == "chunk":
                                    chunk = event.chunk
                                    extra = getattr(chunk, "model_extra", None) or {}
                                    chunk_timings = getattr(chunk, "timings", None) or extra.get("timings")
                                    if chunk_timings:
                                        timings = chunk_timings
        
                                    if chunk.choices:
                                        delta = chunk.choices[0].delta
        
                                        reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                                        if reasoning:
                                            set_phase("thinking", "Thinking")
                                            print(reasoning, end="", flush=True)
                                            continue
        
                                        if delta.tool_calls:
                                            set_phase("tool_call", "Calling tool")
                                            for tc in delta.tool_calls:
                                                if tc.function and tc.function.arguments:
                                                    print(tc.function.arguments, end="", flush=True)
                                            continue
        
                                if event.type == "content.delta" and event.delta:
                                    set_phase("responding", "Response")
                                    print(event.delta, end="", flush=True)
                        except KeyboardInterrupt:
                            print()
                            quit_requested = True
                        except LengthFinishReasonError as exc:
                            # context/token limit hit mid-response; keep what was generated
                            print()
                            print("  [length limit reached, using partial response]")
                            final = exc.completion
        
                        stop_progress.set()
                        stop_listener.set()
                        if listener_out:
                            interrupt = listener_out[0]
                        if final is None:
                            final = stream.get_final_completion()
        
    
                except BadRequestError as exc:
                    # prompt itself exceeded the context window;
                    # drop oldest messages (keeping tool pairs together) and retry
                    import re as _re
                    m = _re.search(r"request \((\d+) tokens\) exceeds the available context size \((\d+)", str(exc))
                    if m is None:
                        raise
                    needed, avail = int(m.group(1)), int(m.group(2))
                    print(f"\n  [context overflow: {needed} > {avail} tokens, dropping oldest messages]")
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
                    continue
                if quit_requested:
                    break
    
                print()
                msg = final.choices[0].message
    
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
                    print(f"\n{pp_str} | {tg_str}")
    
                if interrupt is not None:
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
                    output = handle_tool_call(call)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": output,
                    })
    
            if quit_requested:
                break

    finally:
        if temporary:
            print("\n[temporary chat, not saved]")
        elif chat_name:
            path = save_chat(chat_name, messages)
            print(f"\n[saved chat '{chat_name}' to {path}]")

# agent-harness

A local agent runtime: a streaming CLI chat loop that talks to a llama-server
model (OpenAI-compatible API) and lets it use tools — memory files, the web,
the shell, file edits, discord, and asking the user questions mid-turn.
Plus `chatui`, a ratatui TUI frontend for the same runtime.

No frameworks, no langchain. Just the `openai` SDK + stdlib.

## how it works

- `localhost.py` — the chat runner. Streams responses, shows prompt progress
  with a spinner, prints context usage, handles multi-line input
  (empty line sends), and lets you interrupt generation (enter on a line while
  streaming: empty = cancel silently, text = cancel and send it as the next
  message). Chats auto-save on exit and resume by name.
- `agent.py` — the shared core both the CLI and the tools import: tool
  dispatch (`handle_tool_call`), chat persistence (`load_chat`/`save_chat`/
  `next_chat_name`), and context-overflow trimming (`handle_overflow`, which
  drops oldest messages and retries when the prompt exceeds the context size).
- `tool_schemas.py` — the `TOOLS` list, tool JSON schemas sent to the model.
- `style.py` — tiny ANSI helpers + an incremental markdown formatter for the
  stream output.
- `jsonchat.py` — the JSON-events backend: same chat loop as the CLI, but
  newline-delimited JSON over stdio instead of terminal output. `localhost.py
  --json-events` runs it. The protocol is documented in its docstring.
- `tui/` — `chatui`, the ratatui frontend. Spawns `localhost.py --json-events`
  as a child process and renders the event stream: collapsible thinking /
  tool-call sections, a composer, confirm/ask prompts, and a status footer.

All paths (chats dir, search script, memory file) anchor on `__file__`, so the
repo is relocatable.

## tools

| tool | file | what it does |
|---|---|---|
| `web_search` | `web.py` | duckduckgo search via `do_search.py` (ddgs) |
| `fetch_source` | `web.py` | fetch a URL as text (or raw HTML), with urllib fallback |
| `read_memory` | `read_memory.py` | read the persistent memory file (list sections, read section) |
| `update_memory` | `update_memory.py` | append / replace / delete / rename sections |
| `run_command` | `run_command.py` | run shell commands; safe read-only commands auto-run without prompting |
| `edit_file` | `files.py` | create/replace files; replace returns a unified diff |
| `send_to` | `send_to.py` | send a discord DM via stateless REST (no bot process) |
| `ask_user` | `ask_user.py` | ask the user a question mid-turn, keeping the agentic loop alive |

`run_command` has a safe-command guard (`is_safe()`): pipelines of read-only
commands (`cat`, `grep`, `ls`, read-only git, ...) run silently; anything
mutating prompts for confirmation. Writes via `sed -i`/redirection count as
safe, since `edit_file` writes files without prompting either.

### sandbox (write root)

The directory `chatui`/`localhost` is launched from is the only place the
agent writes without asking (the "write root"); the temp dir (`/tmp` on
linux, `%TEMP%` on windows) is always writable. Everything else on disk is
read-only: reads never prompt, writes outside the root prompt (same y/n +
discord flow), including `edit_file` outside the root and a `run_command`
`working_dir` outside it. Mutating commands whose writes all stay inside
the root (`mkdir build`, `echo x > f`, `sed -i`, `curl -o inroot`, ...)
auto-run. Commands with no provable targets (`python`, `cargo`,
`git commit`) also auto-run WHEN bwrap is present — the kernel denies
escapes, and a "Read-only file system" failure re-prompts (pip install
& co still get their y/n). Without bwrap (windows) those prompt as before.

The root is persisted with the chat (`write_root` key): new chats stamp the
cwd, resumed chats restore theirs (pre-sandbox chats adopt the cwd on their
next save). `/root <path>` in chatui moves the root mid-chat (`~` and
relative paths resolve against the launch dir; persists on save — tell the
model, there's no system-prompt note, so nothing goes stale and the prompt
cache survives the change). On linux, auto-runs are additionally enforced by
bubblewrap
(`--ro-bind /` + rw-bind root + rw-bind temp — same pattern as drift);
approved commands run bare so the write can happen, and boxes without
bwrap (or windows) rely on the static analysis alone. Harness-internal
writes (chats/, backups, memory.md) are exempt. `sandbox.py` is the module;
`run_command.escapes_root()` is the prompt decision.

Every guard/ask prompt (CLI and chatui) also pings your discord, and in
chatui a plain DM reply to the ping answers the prompt too — y/n/note,
whichever of {tui, discord} answers first wins. The poll is stateless
(`send_to.py`'s `ping()` / `discord_reply()`), no bot process involved.

## usage

Requires a llama-server (or anything else OpenAI-compatible) on
`http://127.0.0.1:8080`.

```bash
python -m venv .venv
.venv/bin/pip install openai ddgs lxml

# start a chat (auto-named chat_NNN, saved to chats/ on exit)
python localhost.py

# resume / name a chat
python localhost.py my-chat

# flags
python localhost.py -m   # memoryless: no memory tools, temp-chat system prompt
python localhost.py -t   # temporary: nothing saved to chats/
python localhost.py -u   # unguarded: run any command without prompting
python localhost.py --no-budget   # never compact (raw history forever)
```

`-t` and a chat name don't combine (a resumed chat would never be saved
back), so that's a parser error.

Temporary chats can still be kept: the CLI asks "save this chat? [y/N]"
on exit, and in chatui `ctrl+s` saves it as `temp_chat_NNN.json`
(repeatable — the same file gets refreshed; quitting saves again). Saved
temp chats resume like any other.

In the chat: type a message and send with an empty line; first empty line
quits. `ctrl-C` exits, enter during generation interrupts it.

There's also a `~/bin/chat` wrapper that runs the venv's python from
anywhere, plus `~/bin/lastmsg` — prints the last N messages of a chat
(`lastmsg [chat] [n]`, digits = count, non-digits = chat name; no name =
the most recently saved chat).

### context budget

The server gets whatever message list the harness hands it and manages nothing
itself, so trimming is a harness feature (`context_view.py`). No summarizer and
no second model: the view keeps track of what is already in context or no longer
matters and replaces the fat parts with a pointer.

1. old thinking — assistant `reasoning_content` from finished turns is dropped
   (llama-server's template does this too; the harness does it one step earlier)
2. memory reads that are already in the system prompt (mandatory sections, toc)
3. byte-identical tool results — the newest copy survives, older ones get a stub
4. re-reads of a file whose content changed — the older reads are marked stale
5. an age budget: all but the newest 6 tool results are truncated to their head
   plus a "re-run it if you need it" pointer

Rule 0 runs before those and ignores their recency guards: any single result
bigger than **50% of the window** is cut to head + tail no matter how fresh it
is. The recency rules assume the chat *around* a result is what fills the
window; when the result alone is that big, popping oldest messages can't save
the request.

The chat stays raw until usage hits **95% of the window**, then it's compacted
destructively: the pre-compaction chat is backed up to
`chats/backups/{name}__original.json`, then the stubs replace the fat parts
in the saved messages themselves (triggers after a reply, or on resume if the
chat already resumed above the threshold; skipped for temporary chats and
`--no-budget`, which means raw forever).

Measure what the rules would trim with:

```bash
python -m tools.analyze_context          # every chat, per-rule breakdown
python -m tools.analyze_context my-chat  # one chat
```

### chatui (TUI)

```bash
cd tui && cargo build --release   # produces tui/target/release/chatui
```

Run it with the same args as the CLI (`chatui`, `chatui my-chat`, `-m`, `-t`).
A `~/bin/chatui` wrapper execs the release binary from anywhere.
Keybindings (codex-style):

| key | action |
|---|---|
| enter | send (or complete/run the selected slash command) |
| ctrl+g / shift+enter | newline |
| ctrl+u | clear composer |
| tab | toggle composer / transcript focus — cycles the slash palette when it's open |
| ↑ ↓ (transcript) | select item |
| enter (transcript) | expand / collapse the selected item |
| + / - (transcript) | expand / collapse all |
| home / end / pgup / pgdn | scroll |
| esc | interrupt generation; closes the slash palette when idle |
| ctrl+c | quit (saves the chat) |
| mouse wheel | scroll |

### slash commands

typing `/` in the composer opens a suggestion box above it; keep typing to
filter (`/ro` → `/root`). Tab cycles, enter completes an arg-taking command
(`/root ` with the cursor ready for the path) or runs an argless one
immediately, esc dismisses. the box only shows while the first word is
being typed (no space yet) — after that it's plain text. commands live in
`tui/src/app.rs`'s `SLASH_COMMANDS` table (name, description, needs_args);
adding one = a table line + a `cmd` branch in jsonchat.py. current:
`/root <path>` (move the sandbox write root), `/clear` (clear the
transcript — display only, the model keeps the history).

Back-to-back calls of the same tool bundle into one group ("ran 5 commands",
"running a command" while the next streams); expanding a group shows each
call's args and result. The footer's ctx counter updates live while the
model processes the prompt and generates.

Timings are shown and saved with the chat: each response gets a dim
total-time stamp at its bottom-right, finished thinking blocks read
"thought for Xs", and tool groups show their summed wall time on the
header ("ran 5 commands · 12s").

Resuming a named chat replays its transcript tail: the last 10 "raw
responses" (your messages and the model's replies with actual content),
along with the reasoning and tool calls belonging to them. Reasoning and
tool calls don't count toward the 10; the model still receives the full
history either way.

`CHATUI_DEBUG=1` inherits the python child's stderr for debugging.

## files in the repo

```
localhost.py     chat loop, streaming, display, interrupts
agent.py         tool dispatch, persistence, overflow trimming
tool_schemas.py  tool JSON schemas
read_memory.py   memory tool (read)
update_memory.py memory tool (write)
run_command.py   shell tool + safe-command guard + sandbox write analysis
files.py         edit_file tool
sandbox.py       write-root sandbox (root persistence, bwrap wrap, scope checks)
web.py           fetch_source / web_search helpers
do_search.py     ddgs search script (subprocess of web.py)
send_to.py       discord DM via REST
ask_user.py      mid-turn user question
style.py         ANSI + stream markdown formatting
context_view.py  context budget — request-time view + destructive compaction
jsonchat.py      JSON-events backend for chatui
tui/             chatui — ratatui TUI frontend (cargo crate)
memory.md        the agent's persistent memory (gitignored)
chats/           saved chats (gitignored)
```

## .env

For `send_to` (discord REST):

```
TOKEN=...
USER_ID=...
```

Gitignored — copy a `.env` in if you want discord output.
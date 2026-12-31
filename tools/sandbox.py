"""Filesystem write sandbox.

The directory chatui/localhost was launched from (the "write root") is the
only place the agent may write without asking: everything else on disk is
read-only. The system temp dir (/tmp on linux, %TEMP% on windows) is always
writable. Writes outside the root prompt the user; reads never prompt.

- run_command: run_command.escapes_root() decides auto-run vs prompt; when
  a command auto-runs inside the sandbox, wrap_cmd() enforces it with
  bubblewrap on linux (ro-bind / + rw-bind root + rw-bind temp). Windows
  (and boxes without bwrap) rely on the static analysis alone.
- edit_file: agent.py checks in_root() before writing and prompts outside.
- the root is persisted with the chat (write_root key): new chats stamp
  cwd; resumed chats restore theirs (legacy chats adopt cwd on next save).
- harness-internal writes (chats/, backups, memory.md) are exempt.
"""

import json
import os
import shutil
import shlex
import tempfile
from pathlib import Path

_ROOT: Path | None = None

# bubblewrap: linux-only enforcement, same pattern as drift
BWRAP = shutil.which("bwrap") if os.name == "posix" else None


def set_root(path) -> None:
    global _ROOT
    _ROOT = Path(path).resolve() if path is not None else None


def get_root() -> Path | None:
    return _ROOT


def temp_root() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def in_root(tok) -> bool:
    """True when `tok` resolves inside the write root or the temp dir.
    Relative tokens resolve against the process cwd. No root set = True
    (sandbox inactive, e.g. remote-control)."""
    root = get_root()
    if root is None:
        return True
    p = Path(os.path.expanduser(str(tok)))
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    for r in (root, temp_root()):
        if p == r or r in p.parents:
            return True
    return False


def init_root(chat_name: str | None = None) -> Path:
    """Set the write root and return it: the saved write_root of a resumed
    chat, otherwise the cwd (new chats, and legacy chats pre-key)."""
    root = None
    if chat_name:
        try:
            from agent import CHATS_DIR  # late import: agent imports us
            path = CHATS_DIR / f"{chat_name}.json"
            if path.exists():
                root = json.loads(path.read_text()).get("write_root")
        except (OSError, ValueError):
            root = None
    set_root(root if root else Path.cwd())
    return get_root()


def wrap_cmd(command: str) -> str:
    """Wrap a shell command in bubblewrap so writes outside the root are
    denied by the kernel. Returns the command unchanged when the sandbox
    is inactive or bwrap is missing."""
    root = get_root()
    if root is None or BWRAP is None:
        return command
    tmp = temp_root()
    argv = [BWRAP, "--die-with-parent",
            "--ro-bind", "/", "/",
            "--dev", "/dev", "--proc", "/proc",
            "--bind", str(tmp), str(tmp),
            "--bind", str(root), str(root),
            "--", "/bin/sh", "-c", command]
    return shlex.join(argv)


def scope_note() -> str:
    """System-prompt sentence describing the sandbox (empty when inactive)."""
    root = get_root()
    if root is None:
        return ""
    return (f"\n\nFilesystem sandbox: the write root is {root} (plus the temp dir "
            f"{temp_root()}). Everything else on disk is read-only — a write "
            f"outside the root prompts the user for approval; reads work "
            f"anywhere.")
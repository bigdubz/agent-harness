import os
import re
import signal
import subprocess
import sys
import threading
import time

from tools import sandbox

SAFE_COMMANDS = {
    "cat", "head", "tail", "grep", "egrep", "fgrep", "sed", "awk", "ls", "pwd",
    "echo", "printf", "wc", "diff", "sort", "uniq", "tr", "cut", "which",
    "basename", "dirname", "date", "find", "cd", "curl",
}

# curl flags that write a file; -o/-O also hide inside clusters like -sLo
_CURL_OUTPUT_FLAGS = {"--output", "--output-dir", "--remote-name",
                      "--remote-header-name"}


def _curl_safe(segment: str) -> bool:
    for w in segment.split()[1:]:
        if w.startswith("--"):
            if w.split("=")[0] in _CURL_OUTPUT_FLAGS:
                return False
        elif w.startswith("-") and any(ch in w for ch in "oO"):
            return False
    return True


_FIND_EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}

# read-only git subcommands; anything else (add, commit, push, checkout, ...) prompts
_GIT_SAFE = {"status", "log", "diff", "show", "ls-files", "blame", "grep",
             "rev-parse", "describe"}
_GIT_OPTS_TAKE_ARG = {"-C", "-c", "--git-dir", "--work-tree"}


def _git_subcommand_safe(segment: str) -> bool:
    """Check git's subcommand, skipping leading flags like -C <dir>."""
    words = segment.split()
    j = 1
    while j < len(words):
        w = words[j]
        if w in _GIT_OPTS_TAKE_ARG:
            j += 2
        elif w.startswith("-"):
            j += 1
        else:
            return w in _GIT_SAFE
    return False


def is_safe(command: str) -> bool:
    """True if every command in `command` is in SAFE_COMMANDS.

    The line is split on |, ||, ;, & and newlines (respecting quotes,
    heredocs, and $( ) / `substitutions`, which are checked recursively).
    A segment is safe when its first word is a safe command; `find` prompts
    when it carries -exec/-ok, and an unknown first word (e.g. $VAR, bash,
    python) prompts. Writes and redirections don't matter anymore (edit_file
    writes without prompting, so writes here are fine too).
    """
    return _text_safe(command) if command else False


def _text_safe(text: str) -> bool:
    scanned = _scan(text)
    if scanned is None:  # unbalanced quotes
        return False
    segments, bodies = scanned
    for seg in segments:
        if seg.strip() and not _segment_safe(seg):
            return False
    return all(_text_safe(body) for body in bodies)


def _segment_safe(segment: str) -> bool:
    words = segment.split()
    first = words[0]
    if first.startswith("$"):
        return False
    name = first.rsplit("/", 1)[-1]
    if name == "git":
        return _git_subcommand_safe(segment)
    if name == "curl":
        return _curl_safe(segment)
    if name not in SAFE_COMMANDS:
        return False
    if name == "find" and any(w in _FIND_EXEC_FLAGS for w in words[1:]):
        return False
    return True


# ---- sandbox: write-target analysis ---------------------------------------

# commands whose every non-flag argument is a write target
_MUTATORS = {"mkdir", "touch", "mv", "cp", "rm", "rmdir", "tee", "ln",
             "install", "truncate"}

# find flags that make the start paths write targets
_FIND_WRITE_FLAGS = {"-delete"}

_REDIR_RE = re.compile(r">>?\s*([^\s;|&]+)")


def _redir_targets(segment: str) -> list:
    """Redirection targets in a segment (`> f`, `>> f`, `&> f`). Duplicates
    of fd numbers (2>&1, >&2) and /dev/* (bwrap gets a fresh /dev, so
    /dev/null etc are always writable) don't count."""
    out = []
    for t in _REDIR_RE.findall(segment):
        t = t.strip("'\"")
        if t.startswith("&") or t.isdigit() or t.startswith("/dev/"):
            continue
        out.append(t)
    return out


def _curl_write_targets(segment: str) -> list:
    """Files curl writes: values of -o/--output/--output-dir (attached or
    separate). URLs and -O (basename into cwd) are not targets."""
    words = segment.split()[1:]
    out = []
    for i, w in enumerate(words):
        if w.startswith("--"):
            key, _, val = w.partition("=")
            if key in ("--output", "--output-dir"):
                out.append(val or (words[i + 1] if i + 1 < len(words) else ""))
        elif w.startswith("-") and len(w) > 1 and "o" in w[1:]:
            idx = w.index("o", 1)
            attached = w[idx + 1:]
            if attached:
                out.append(attached)
            elif i + 1 < len(words):
                out.append(words[i + 1])
    return [t.strip("'\"") for t in out
            if t and not t.startswith(("http://", "https://"))]


def _writes_by_command(segment: str, name: str) -> bool:
    """True when the command itself writes to argument-named files:
    mutators, `sed -i`, `find -delete`, curl with an output flag."""
    if name in _MUTATORS:
        return True
    rest = segment.split()[1:]
    if name == "sed":
        return any(w.startswith("-i") and not w.startswith("--") for w in rest)
    if name == "find":
        return any(w in _FIND_WRITE_FLAGS for w in rest)
    if name == "curl":
        return not _curl_safe(segment)
    return False


def _write_targets(segment: str) -> list:
    """Every token in a segment that names a file the segment writes:
    redirection targets + the command's argument write targets."""
    words = segment.split()
    name = words[0].rsplit("/", 1)[-1] if words else ""
    targets = _redir_targets(segment)
    rest = words[1:]
    if name in _MUTATORS:
        targets += [w.strip("'\"") for w in rest if not w.startswith("-")]
    elif name == "sed":
        targets += [w.strip("'\"") for w in rest if not w.startswith("-")]
    elif name == "find":
        targets += [w.strip("'\"") for w in rest
                    if not w.startswith(("-", "(", "!", ",")) and w not in ("{}", ";", "\\;")]
    elif name == "curl":
        targets += _curl_write_targets(segment)
    return targets


def escapes_root(command: str) -> bool:
    """True when `command` performs a write that isn't provably inside the
    sandbox root: an unknown/mutating segment, or a write target outside
    root + temp. Read-only segments only prompt when their redirections
    write outside. Without a root set this degenerates to the old
    `not is_safe` guard, so unsandboxed consumers are unchanged."""
    if sandbox.get_root() is None:
        return not is_safe(command)
    scanned = _scan(command)
    if scanned is None:
        return True
    segments, bodies = scanned
    for seg in segments:
        if not seg.strip():
            continue
        words = seg.split()
        if words[0].startswith("$"):
            return True
        name = words[0].rsplit("/", 1)[-1]
        if _writes_by_command(seg, name):
            # argument writes: auto-run only when every target is in root
            if any(not sandbox.in_root(t) for t in _write_targets(seg)):
                return True
        elif not _segment_safe(seg):
            # unknown word, mutating git subcommand, ...: no provable
            # write targets. with bwrap the kernel catches any escape, so
            # these auto-run (a read-only failure re-prompts in the
            # dispatch); without it, prompt as before
            if sandbox.BWRAP is None:
                return True
        else:
            # pure read-only segment; only redirections can write
            if any(not sandbox.in_root(t) for t in _redir_targets(seg)):
                return True
    return any(escapes_root(body) for body in bodies)


def _scan(s: str):
    """Walk a shell line, return (segments, subst_bodies) or None on
    unbalanced quotes. segments are split on top-level |, ||, ;, &, and
    newlines; subst_bodies hold the contents of $( ), ``, <(), >().
    Heredoc bodies are consumed and ignored (execution there is driven by
    the command word, which is already checked)."""
    segments = []
    bodies = []
    cur = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        prev = s[i - 1] if i else " "
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                return None
            cur.append(s[i:j + 1])
            i = j + 1
        elif c == '"':
            j = i + 1
            buf = ['"']
            while j < n and s[j] != '"':
                if s[j] == "\\":
                    buf.append(s[j:j + 2])
                    j += 2
                    continue
                if s[j] == "`":
                    body, j = _take_backtick(s, j)
                    if body is None:
                        return None
                    bodies.append(body)
                    continue
                if s[j] == "$" and j + 1 < n and s[j + 1] == "(":
                    body, j = _take_paren(s, j + 1)
                    if body is None:
                        return None
                    bodies.append(body)
                    continue
                buf.append(s[j])
                j += 1
            if j >= n:
                return None
            buf.append('"')
            cur.append("".join(buf))
            i = j + 1
        elif c == "`":
            body, j = _take_backtick(s, i)
            if body is None:
                return None
            bodies.append(body)
            i = j
        elif c == "$" and i + 1 < n and s[i + 1] == "(":
            body, j = _take_paren(s, i + 1)
            if body is None:
                return None
            bodies.append(body)
            i = j
        elif c == "#" and prev.isspace():
            j = s.find("\n", i)
            i = n if j < 0 else j
        elif c == "<":
            if i + 1 < n and s[i + 1] == "(":  # process substitution
                body, j = _take_paren(s, i + 1)
                if body is None:
                    return None
                bodies.append(body)
                i = j
            elif s.startswith("<<", i):  # heredoc
                j = i + 2
                while j < n and s[j] in " \t-":
                    j += 1
                if j < n and s[j] in "\"'":
                    q = s[j]
                    k = s.find(q, j + 1)
                    if k < 0:
                        return None
                    delim = s[j + 1:k]
                    j = k + 1
                else:
                    k = j
                    while k < n and (s[k].isalnum() or s[k] in "_.*%+"):
                        k += 1
                    delim = s[j:k]
                    j = k
                line_end = s.find("\n", j)
                if line_end < 0:
                    i = n
                else:
                    i = _take_heredoc_body(s, line_end + 1, delim)
            else:
                cur.append(c)
                i += 1
        elif c == ">":
            # keep the operator in the segment text: the sandbox guard
            # needs it to find redirection targets (2>&1's "&1" is
            # filtered out later, not by the scanner)
            if s.startswith(">>", i):
                cur.append(">>")
                i += 2
            elif i + 1 < n and s[i + 1] == "&":  # 2>&1, >&2
                cur.append(">&")
                i += 2
                while i < n and s[i].isdigit():
                    cur.append(s[i])
                    i += 1
            else:
                cur.append(">")
                i += 1
        elif c == "&":
            if s.startswith(">&", i):  # &>file, &>2
                cur.append("&>")
                i += 2
            elif s.startswith("&&", i):
                segments.append("".join(cur))
                cur = []
                i += 2
            else:
                segments.append("".join(cur))
                cur = []
                i += 1
        elif c == "|":
            if s.startswith("|&", i) or s.startswith("||", i):
                i += 2
            else:
                i += 1
            segments.append("".join(cur))
            cur = []
        elif c == ";":
            segments.append("".join(cur))
            cur = []
            i += 1
        elif c == "\n":
            segments.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(c)
            i += 1
    segments.append("".join(cur))
    return segments, bodies


def _take_paren(s: str, i: int):
    """s[i] == '('. Return (inner_body, index_after_closing) or (None, i)."""
    depth = 0
    n = len(s)
    j = i
    while j < n:
        c = s[j]
        if c == "'":
            k = s.find("'", j + 1)
            if k < 0:
                return None, j
            j = k + 1
        elif c == '"':
            j += 1
            while j < n and s[j] != '"':
                if s[j] == "\\":
                    j += 1
                j += 1
            if j >= n:
                return None, j
            j += 1
        elif c == "`":
            k = s.find("`", j + 1)
            if k < 0:
                return None, j
            j = k + 1
        elif c == "(":
            depth += 1
            j += 1
        elif c == ")":
            depth -= 1
            j += 1
            if depth == 0:
                return s[i + 1:j - 1], j
        else:
            j += 1
    return None, j


def _take_backtick(s: str, i: int):
    """s[i] == '`'. Return (inner_body, index_after_closing) or (None, i)."""
    n = len(s)
    j = i + 1
    while j < n:
        if s[j] == "\\":
            j += 2
            continue
        if s[j] == "`":
            return s[i + 1:j], j + 1
        j += 1
    return None, j


def _take_heredoc_body(s: str, j: int, delim: str) -> int:
    """Consume lines from j until a line equals delim; return index after it
    (or end of string). Whitespace around lines is ignored, so `<<-` and
    indented delimiters both work."""
    n = len(s)
    while j < n:
        line_end = s.find("\n", j)
        line = s[j:] if line_end < 0 else s[j:line_end]
        if line.strip() == delim:
            return n if line_end < 0 else line_end + 1
        j = n if line_end < 0 else line_end + 1
    return n


def _kill_tree(proc: subprocess.Popen):
    """Kill proc AND everything it spawned (including orphans).

    Orphaned grandchildren keep the stdout/stderr pipe write-handles open,
    so the post-kill communicate() never sees EOF and blocks forever (the
    tool call sits in "running" until the generation is interrupted).
    Windows: shell=True spawns cmd.exe, which spawns the real process
    (e.g. py.exe -> python.exe); proc.kill() only kills cmd.exe ->
    taskkill /T kills the whole tree. POSIX: the process runs in its own
    session (start_new_session), so SIGKILL the whole process group."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
        )
        proc.kill()
    else:
        # start_new_session made the child the group leader, so its pgid
        # == proc.pid — no getpgid() (it fails once the leader is reaped,
        # and the group outlives it as long as members do)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()


def run_command(command: str, working_dir: str = None, timeout_seconds: int = 30) -> str:
    """Run a shell command on the local machine and return its output.

    Deliberately does NOT use communicate(): that waits for pipe EOF,
    which needs every write-handle holder dead — a lingering child
    (e.g. a game the script launched) would hold the call open for the
    full timeout even after the command itself finished. Instead: reader
    threads collect output, we poll the process, and on exit (or
    deadline) kill the tree and drain what's already buffered."""
    if working_dir is not None:
        if not os.path.isdir(working_dir):
            return f"[ERROR] working_dir not found or not a directory: {working_dir}"

    # stdin: keep inheriting a console (interactive commands keep working),
    # but hand an open pipe its own null stdin. On windows a child that
    # inherits a piped parent stdin (the TUI's command pipe) parks in its
    # startup stream flush — SetFilePointerEx -> NtQueryInformationFile on
    # the pipe blocks forever while a reader thread has a pending ReadFile
    # on it — so `py ...` children never exit and every call times out.
    try:
        inherit_stdin = sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):
        inherit_stdin = False

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=working_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=None if inherit_stdin else subprocess.DEVNULL,
            start_new_session=(os.name != "nt"),  # own process group, killable as a unit
        )
    except OSError as e:
        return f"[ERROR] could not start command: {e}"

    out: list[str] = []
    err: list[str] = []

    def _drain(fh, sink):
        # os.read, NOT fh.read(): text-mode read(n) blocks until n chars
        # or EOF; os.read returns whatever is available right now
        try:
            while True:
                chunk = os.read(fh.fileno(), 4096)
                if not chunk:
                    break
                sink.append(chunk.decode("utf-8", "replace"))
        except OSError:  # fd closed under us
            pass

    readers = [
        threading.Thread(target=_drain, args=(proc.stdout, out), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True),
    ]
    for t in readers:
        t.start()

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    while proc.poll() is None:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.05)

    _kill_tree(proc)  # done (or overdue): close any lingering pipe holders
    for t in readers:
        t.join(2)  # a handle-holder outside the tree shouldn't hang us
        # (daemon threads; if stuck, we proceed with what was collected)

    if timed_out:
        partial = "".join(out).strip()
        tag = f"[TIMEOUT after {timeout_seconds}s, command killed]"
        return f"{tag}\n{partial}" if partial else tag

    stdout = "".join(out)
    stderr = "".join(err)
    output = stdout.strip()
    if stderr.strip():
        output += ("\n" if output else "") + f"[STDERR]\n{stderr.strip()}"
    if proc.returncode != 0:
        output = f"[EXIT CODE {proc.returncode}]\n{output}"
    return output or "[no output]"

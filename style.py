"""Tiny ANSI styling helpers + an incremental markdown formatter.

Colors auto-disable when stdout isn't a tty or NO_COLOR is set, so piping
and redirecting still works. The formatter buffers text until a newline
arrives, then styles the whole line, so partial markdown spans mid-stream
never leak half-colored output.
"""

import os
import re
import sys


def _enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


ENABLED = _enabled()


def _wrap(code: str, text: str) -> str:
    if not ENABLED:
        return text
    return f"\033[{code}m{text}\033[0m"


def dim(text: str) -> str:
    return _wrap("2", text)


def bold(text: str) -> str:
    return _wrap("1", text)


def italic(text: str) -> str:
    return _wrap("3", text)


def cyan(text: str) -> str:
    return _wrap("36", text)


def yellow(text: str) -> str:
    return _wrap("33", text)


_HEADING_RE = re.compile(r"^(\s*)(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(\s*)([-*+])(\s+)(.*)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d+[.)])(\s+)(.*)$")
# code spans first so bold/italic markers inside backticks stay literal
_SPAN_RE = re.compile(r"`([^`\n]+)`|\*\*(.+?)\*\*|\*(?!\s)(.+?)(?<!\s)\*")


def _inline(text: str) -> str:
    def repl(m: re.Match) -> str:
        if m.group(1) is not None:      # `code`
            return yellow(m.group(0))
        if m.group(2) is not None:      # **bold**
            return bold(m.group(0))
        return italic(m.group(0))       # *italic*
    return _SPAN_RE.sub(repl, text)


class StreamFormatter:
    """Feed streamed deltas in, get styled text back. Line-buffered:
    a line is styled only when its newline arrives."""

    def __init__(self):
        self.buf = ""
        self.in_code = False

    def feed(self, text: str) -> str:
        self.buf += text
        out = []
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            out.append(self._format_line(line))
        return "".join(out)

    def flush(self) -> str:
        out = ""
        if self.buf:
            out += self._format_line(self.buf)
            self.buf = ""
        if self.in_code:
            self.in_code = False
            out += dim("  ```") + "\n"
        return out

    def _format_line(self, line: str) -> str:
        if not ENABLED:
            return line + "\n"
        stripped = line.lstrip()
        if stripped.startswith("```"):
            self.in_code = not self.in_code
            return dim("  " + line) + "\n"
        if self.in_code:
            return dim("  " + line) + "\n"
        m = _HEADING_RE.match(line)
        if m:
            indent, _hashes, text = m.groups()
            return indent + bold(cyan(text)) + "\n"
        m = _BULLET_RE.match(line)
        if m:
            indent, bullet, sp, text = m.groups()
            return indent + cyan(bullet) + sp + _inline(text) + "\n"
        m = _ORDERED_RE.match(line)
        if m:
            indent, num, sp, text = m.groups()
            return indent + cyan(num) + sp + _inline(text) + "\n"
        return _inline(line) + "\n"
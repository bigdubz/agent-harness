import json
import os
import subprocess
import sys
import re
import html as html_lib
import urllib.request
from pathlib import Path
from ddgs import DDGS
from urllib.parse import urlparse

SEARCH_SCRIPT = str(Path(__file__).resolve().parent / "do_search.py")


def run_search_file(query: str) -> str:
    # same stdin fix as run_command: the child is python, and on windows a
    # child that inherits an open piped stdin parks in its startup stream
    # flush while the parent's reader thread has a pending ReadFile on it
    # (the TUI's command pipe). keep a console stdin, null everything else.
    try:
        inherit_stdin = sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):
        inherit_stdin = False
    try:
        proc = subprocess.run(
            [sys.executable, SEARCH_SCRIPT, query],
            capture_output=True,
            text=True,
            check=False,
            stdin=None if inherit_stdin else subprocess.DEVNULL,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return "[]"
    return proc.stdout.strip() or "[]"


def strip_html_noise(raw: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style|svg|noscript)[^>]*>.*?</\1>", " ", raw)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n\n", cleaned)
    return cleaned.strip()


def _fallback_urllib(url: str, raw_html: bool) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) LocalAgent/1.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        page = resp.read().decode("utf-8", errors="replace")
    return page if raw_html else strip_html_noise(page)


def _read_local(path: str, raw_html: bool, max_chars: int, offset: int) -> str:
    """Read a local path through the same window/truncation semantics as
    the web path: files return their content, directories list entries."""
    resolved = os.path.abspath(os.path.expanduser(path))
    if os.path.isdir(resolved):
        try:
            entries = sorted(os.listdir(resolved))
        except OSError as exc:
            return json.dumps({"error": f"Failed to list {resolved}: {exc}"})
        listed = "\n".join(e + ("/" if os.path.isdir(os.path.join(resolved, e)) else "")
                           for e in entries)
        return _window(listed or "(empty directory)", offset, max_chars)
    try:
        with open(resolved, encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError as exc:
        return json.dumps({"error": f"Failed to read {resolved}: {exc}"})
    return _window(content if raw_html else strip_html_noise(content), offset, max_chars)


def _window(text: str, offset: int, max_chars: int) -> str:
    offset = max(0, offset)
    if offset >= len(text):
        return f"[offset {offset} is past the end of content ({len(text)} chars)]"
    end = offset + max_chars
    chunk = text[offset:end]
    if end < len(text):
        return chunk + (
            f"\n\n[... truncated at {end}/{len(text)} chars — call fetch_source "
            f"again with offset={end} and the same url/max_chars to fetch more]"
        )
    return chunk + f"\n\n[end of content: {len(text)} chars total]"


def fetch_source(url: str, max_chars: int = 15000, offset: int = 0, raw_html: bool = False) -> str:
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        # not a web URL — read it from disk if it looks like a path:
        # file:// URLs, or a path that exists (relative to cwd included)
        path = clean[len("file://"):] if clean.startswith("file://") else clean
        if path and os.path.exists(os.path.expanduser(path.split("#")[0].split("?")[0])):
            return _read_local(path, raw_html, max_chars, offset)
        return json.dumps({
            "error": "Invalid URL. Provide a full http:// or https:// URL, "
                     "a file:// URL, or a path that exists on disk."
        })

    if raw_html:
        try:
            return _window(_fallback_urllib(clean, raw_html=True), offset, max_chars)
        except Exception as exc:
            return json.dumps({"error": f"Failed to fetch raw HTML for {clean}: {exc}"})

    try:
        extracted = DDGS().extract(clean)
        if isinstance(extracted, list) and extracted:
            content = extracted[0].get("content", "")
        elif isinstance(extracted, dict):
            content = extracted.get("content", "")
        else:
            content = ""

        if content and content.strip():
            return _window(content.strip(), offset, max_chars)
    except Exception:
        pass

    try:
        return _window(_fallback_urllib(clean, raw_html=False), offset, max_chars)
    except Exception as exc:
        return json.dumps({"error": f"Failed to extract or fetch {clean}: {exc}"})
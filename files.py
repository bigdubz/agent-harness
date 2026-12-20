import os
import difflib

MAX_DIFF_LINES = 60


def _resolve(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _describe(content: str) -> str:
    lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    return f"{lines} lines, {len(content)} bytes"


def _make_diff(old: str, new: str, path: str) -> str:
    diff = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        fromfile=f"{path} (before)",
        tofile=f"{path} (after)",
        lineterm="",
    )
    lines = list(diff)[2:]  # skip the +++/--- headers
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES] + [f"... [{len(lines) - MAX_DIFF_LINES} more diff lines truncated]"]
    return "\n".join(lines) if lines else "(no visible changes)"


def edit_file(
    action: str,
    path: str,
    content: str = None,
    old_text: str = None,
    new_text: str = None,
    overwrite: bool = False,
    replace_all: bool = False,
) -> str:
    """Create or edit a text file. Returns status + diff so the file need not be re-read."""
    if action not in {"create", "replace"}:
        return f"[ERROR] unknown action: {action!r} (expected 'create' or 'replace')"

    resolved = _resolve(path)

    if action == "create":
        if content is None:
            return "[ERROR] create requires 'content'"
        if os.path.exists(resolved) and not overwrite:
            return f"[ERROR] file exists: {resolved} (pass overwrite=true or use replace)"
        existed = os.path.exists(resolved)
        with open(resolved, "w") as f:
            f.write(content)
        tag = "RE-CREATED" if existed else "CREATED"
        return f"[{tag}] {resolved} ({_describe(content)})"

    # action == "replace"
    if old_text is None or new_text is None:
        return "[ERROR] replace requires 'old_text' and 'new_text'"
    if old_text == "":
        return "[ERROR] 'old_text' must not be empty"
    if old_text == new_text:
        return f"[NO-OP] old_text and new_text are identical, file untouched: {resolved}"
    if not os.path.isfile(resolved):
        return f"[ERROR] file not found: {resolved}"

    with open(resolved) as f:
        original = f.read()

    count = original.count(old_text)
    if count == 0:
        return f"[ERROR] old_text not found in {resolved} (0 matches), file untouched"
    if count > 1 and not replace_all:
        return (
            f"[ERROR] old_text matches {count} times in {resolved}, file untouched. "
            "Widen old_text for uniqueness or pass replace_all=true."
        )

    updated = original.replace(old_text, new_text)
    replacements = count if replace_all else 1
    with open(resolved, "w") as f:
        f.write(updated)

    diff = _make_diff(original, updated, resolved)
    return (
        f"[REPLACED] {resolved}: {replacements} replacement(s), now {_describe(updated)}\n"
        f"{diff}"
    )

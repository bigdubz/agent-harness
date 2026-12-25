from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ActionType = Literal["append", "replace", "delete", "rename"]


class MemoryError(Exception):
    """Raised when a memory mutation cannot be safely completed."""


@dataclass
class SectionBlock:
    heading_line: str       # e.g. "## preferences"
    name: str               # normalized key, e.g. "preferences"
    body_lines: list[str]   # lines strictly between this heading and the next heading


@dataclass
class UpdateResult:
    ok: bool
    action: ActionType
    section: str
    message: str
    section_markdown: str | None = None


from .read_memory import ensure_memory_file

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")


def normalize_section_name(section: str) -> str:
    cleaned = section.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned.lstrip("#").strip()
    if not cleaned:
        raise MemoryError("Section name cannot be empty.")
    return cleaned


def _parse_markdown_sections(text: str) -> tuple[list[str], list[SectionBlock]]:
    """
    Parse top-level preamble lines (before the first '## ') and '## ' sections,
    ignoring '##' lines inside fenced code blocks.
    """
    lines = text.splitlines()
    preamble: list[str] = []
    sections: list[SectionBlock] = []
    current: SectionBlock | None = None
    in_fence = False
    fence_marker = ""

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif line.lstrip().startswith(fence_marker):
                in_fence = False
                fence_marker = ""

        if not in_fence:
            h2_match = _H2_RE.match(line)
            if h2_match:
                sec_name = h2_match.group(1).strip()
                current = SectionBlock(
                    heading_line=f"## {sec_name}",
                    name=sec_name,
                    body_lines=[],
                )
                sections.append(current)
                continue

        if current is None:
            preamble.append(line)
        else:
            current.body_lines.append(line)

    return preamble, sections


def _render_markdown(preamble: list[str], sections: list[SectionBlock]) -> str:
    parts: list[str] = []

    preamble_text = "\n".join(preamble).strip("\n")
    if preamble_text:
        parts.append(preamble_text)

    for sec in sections:
        body_text = "\n".join(sec.body_lines).strip("\n")
        if body_text:
            parts.append(f"{sec.heading_line}\n\n{body_text}")
        else:
            parts.append(sec.heading_line)

    if not parts:
        return ""
    return "\n\n".join(parts) + "\n"


def _format_section(sec: SectionBlock) -> str:
    body_text = "\n".join(sec.body_lines).strip("\n")
    return f"{sec.heading_line}\n\n{body_text}" if body_text else sec.heading_line


def _replace_exact_once(haystack: str, needle: str, replacement: str, label: str) -> str:
    if not needle:
        raise MemoryError(f"{label} cannot be empty.")
    count = haystack.count(needle)
    if count == 0:
        raise MemoryError(f"Could not find target text in section: {needle!r}")
    if count > 1:
        raise MemoryError(
            f"Target text matched {count} places in section; provide more context to make it unique."
        )
    return haystack.replace(needle, replacement, 1)


def _atomic_write_text(path: Path, content: str, backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_mem_", suffix=".md")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _add_to_toc(sections: list[SectionBlock], sec_name: str) -> None:
    """Append sec_name to the '## toc' comma-separated list if not already present."""
    toc_sec = next((s for s in sections if s.name.casefold() == "toc"), None)
    if toc_sec is None:
        return

    sec_key = sec_name.casefold()
    toc_text = "\n".join(toc_sec.body_lines).strip()

    has_dash_prefix = toc_text.startswith("- ")
    raw_items_str = toc_text[2:].strip() if has_dash_prefix else toc_text
    items = [item.strip() for item in raw_items_str.split(",") if item.strip()]

    if any(item.casefold() == sec_key for item in items):
        return

    items.append(sec_name)
    joined = ", ".join(items)
    line = f"- {joined}" if has_dash_prefix or not items[:-1] else joined
    toc_sec.body_lines = [line]


def _rename_in_toc(sections: list[SectionBlock], old_name: str, new_name: str) -> None:
    """Replace old_name with new_name in the '## toc' list, preserving position."""
    toc_sec = next((s for s in sections if s.name.casefold() == "toc"), None)
    if toc_sec is None:
        return

    old_key = old_name.casefold()
    toc_text = "\n".join(toc_sec.body_lines).strip()
    if not toc_text:
        return

    has_dash_prefix = toc_text.startswith("- ")
    raw_items_str = toc_text[2:].strip() if has_dash_prefix else toc_text
    items = [item.strip() for item in raw_items_str.split(",") if item.strip()]

    renamed = False
    for i, item in enumerate(items):
        if item.casefold() == old_key:
            items[i] = new_name
            renamed = True
            break
    if not renamed:
        return

    joined = ", ".join(items)
    toc_sec.body_lines = [f"- {joined}" if has_dash_prefix else joined]


def _delete_from_toc(sections: list[SectionBlock], sec_name: str) -> None:
    """Remove sec_name from the '## toc' comma-separated list if present."""
    toc_sec = next((s for s in sections if s.name.casefold() == "toc"), None)
    if toc_sec is None:
        return

    sec_key = sec_name.casefold()
    toc_text = "\n".join(toc_sec.body_lines).strip()
    if not toc_text:
        return

    has_dash_prefix = toc_text.startswith("- ")
    raw_items_str = toc_text[2:].strip() if has_dash_prefix else toc_text
    items = [item.strip() for item in raw_items_str.split(",") if item.strip()]

    remaining = [item for item in items if item.casefold() != sec_key]
    if len(remaining) == len(items):
        return

    if not remaining:
        toc_sec.body_lines = []
        return

    joined = ", ".join(remaining)
    toc_sec.body_lines = [f"- {joined}" if has_dash_prefix else joined]


def update_memory(
    action: ActionType,
    section: str,
    target: str | None = None,
    content: str | None = None,
    *,
    create_section: bool = True,
    delete_section: bool = False,
    backup: bool = False,
) -> UpdateResult:
    """
    Mutate a Markdown memory file organized by '## section_name' headings.

    Actions:
      - append:  Add 'content' to 'section' (creates section if missing & create_section=True).
      - replace: Replace 'target' inside 'section' with 'content', or replace the whole
                 section body if 'target' is None.
      - delete:  Delete 'target' inside 'section', or delete the whole section if 'target'
                 is None and delete_section=True.
      - rename:  Rename 'section' to the name given in 'content'. 'target' is ignored.
                 The '## toc' entry is updated in place (position preserved). Fails if
                 the section does not exist or the new name is already taken.
    """
    ensure_memory_file()
    path = Path(__file__).resolve().parent.parent / "memory.md"
    sec_name = normalize_section_name(section)
    sec_key = sec_name.casefold()

    if action not in ("append", "replace", "delete", "rename"):
        raise MemoryError(f"Unsupported action: {action!r}")

    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    preamble, sections = _parse_markdown_sections(existing_text)

    sec_index = next(
        (i for i, s in enumerate(sections) if s.name.casefold() == sec_key),
        None,
    )

    if action in ("append", "replace", "rename"):
        if content is None or not content.strip():
            raise MemoryError(f"'content' is required for action={action!r}.")

    if sec_index is None:
        if action in ("delete", "rename"):
            raise MemoryError(f"Section {sec_name!r} does not exist.")
        if not create_section:
            raise MemoryError(
                f"Section {sec_name!r} does not exist and create_section is False."
            )
        new_sec = SectionBlock(
            heading_line=f"## {sec_name}",
            name=sec_name,
            body_lines=content.strip("\n").splitlines(),  # type: ignore[union-attr]
        )
        sections.append(new_sec)
        _add_to_toc(sections, sec_name)
        _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
        return UpdateResult(
            ok=True,
            action=action,
            section=sec_name,
            message=f"Created section '## {sec_name}' and added content.",
            section_markdown=_format_section(new_sec),
        )

    sec = sections[sec_index]

    if action == "rename":
        old_name = sec.name
        new_name = normalize_section_name(content)  # type: ignore[arg-type]
        if new_name.casefold() == old_name.casefold():
            raise MemoryError(
                f"Section {old_name!r} is already named {new_name!r}."
            )
        if any(
            s.name.casefold() == new_name.casefold()
            for s in sections
            if s is not sec
        ):
            raise MemoryError(f"Section {new_name!r} already exists.")
        sec.name = new_name
        sec.heading_line = f"## {new_name}"
        _rename_in_toc(sections, old_name, new_name)
        _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
        return UpdateResult(
            ok=True,
            action="rename",
            section=new_name,
            message=f"Renamed section '## {old_name}' to '## {new_name}'.",
            section_markdown=_format_section(sec),
        )

    body_str = "\n".join(sec.body_lines).strip("\n")

    if action == "append":
        addition = content.strip("\n")  # type: ignore[union-attr]
        updated_body = f"{body_str}\n{addition}" if body_str else addition
        sec.body_lines = updated_body.splitlines()
        _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
        return UpdateResult(
            ok=True,
            action="append",
            section=sec.name,
            message=f"Appended entry to '## {sec.name}'.",
            section_markdown=_format_section(sec),
        )

    if action == "replace":
        replacement = content.strip("\n")  # type: ignore[union-attr]
        if target is None:
            sec.body_lines = replacement.splitlines()
            msg = f"Replaced entire body of '## {sec.name}'."
        else:
            updated_body = _replace_exact_once(body_str, target, replacement, "target")
            sec.body_lines = updated_body.strip("\n").splitlines()
            msg = f"Replaced target snippet in '## {sec.name}'."

        _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
        return UpdateResult(
            ok=True,
            action="replace",
            section=sec.name,
            message=msg,
            section_markdown=_format_section(sec),
        )

    # action == "delete"
    if target is None:
        if not delete_section:
            raise MemoryError(
                f"Deleting entire section '## {sec.name}' requires delete_section=True."
            )
        removed = sections.pop(sec_index)
        _delete_from_toc(sections, removed.name)
        _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
        return UpdateResult(
            ok=True,
            action="delete",
            section=removed.name,
            message=f"Deleted section '## {removed.name}'.",
            section_markdown=None,
        )

    updated_body = _replace_exact_once(body_str, target, "", "target")
    # Clean up blank lines left behind by removing a line or block
    cleaned_lines = [
        line for line in updated_body.splitlines()
        if line.strip() != "" or target not in updated_body
    ]
    # Collapse accidental double blank lines cleanly
    compacted: list[str] = []
    for line in "\n".join(updated_body.splitlines()).splitlines():
        if line == "" and (not compacted or compacted[-1] == ""):
            continue
        compacted.append(line)
    sec.body_lines = compacted

    _atomic_write_text(path, _render_markdown(preamble, sections), backup=backup)
    return UpdateResult(
        ok=True,
        action="delete",
        section=sec.name,
        message=f"Deleted target snippet from '## {sec.name}'.",
        section_markdown=_format_section(sec),
    )


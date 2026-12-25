from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_BULLET_PREFIX_RE = re.compile(r"^\s*[-*+]\s+")

MEMORY_PATH = Path(__file__).resolve().parent.parent / "memory.md"
MANDATORY_SECTIONS = ("about", "communication_style", "memory_rules")


class MemoryReadError(Exception):
    """Raised when reading from the memory file fails."""


@dataclass
class SectionData:
    name: str
    heading: str
    body: str

    @property
    def markdown(self) -> str:
        return f"{self.heading}\n\n{self.body}" if self.body else self.heading


@dataclass
class ReadResult:
    ok: bool
    mode: str  # "toc" | "section" | "full"
    content: str
    truncated: bool = False
    sections: list[str] | None = None


def normalize_section_name(section: str) -> str:
    cleaned = section.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned.lstrip("#").strip()
    if not cleaned:
        raise MemoryReadError("Section name cannot be empty.")
    return cleaned


def _parse_sections(text: str) -> tuple[str, list[SectionData]]:
    """
    Parse top-level preamble and '## <section_name>' blocks while ignoring
    '##' lines inside fenced code blocks.
    """
    lines = text.splitlines()
    preamble_lines: list[str] = []
    raw_sections: list[tuple[str, list[str]]] = []
    current_name: str | None = None
    current_lines: list[str] = []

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
                if current_name is not None:
                    raw_sections.append((current_name, current_lines))
                current_name = h2_match.group(1).strip()
                current_lines = []
                continue

        if current_name is None:
            preamble_lines.append(line)
        else:
            current_lines.append(line)

    if current_name is not None:
        raw_sections.append((current_name, current_lines))

    sections = [
        SectionData(
            name=name,
            heading=f"## {name}",
            body="\n".join(body_lines).strip("\n"),
        )
        for name, body_lines in raw_sections
    ]
    preamble = "\n".join(preamble_lines).strip("\n")
    return preamble, sections


def _extract_toc_entries(sections: list[SectionData]) -> list[str]:
    """
    Extract section names from a '## toc' block formatted like:
      - about, languages, communication_style
    Falls back to non-toc '## <section_name>' headings if 'toc' is absent or empty.
    """
    toc_sec = next((s for s in sections if s.name.casefold() == "toc"), None)
    entries: list[str] = []

    if toc_sec and toc_sec.body.strip():
        in_fence = False
        fence_marker = ""
        for raw_line in toc_sec.body.splitlines():
            fence_match = _FENCE_RE.match(raw_line)
            if fence_match:
                marker = fence_match.group(1)
                if not in_fence:
                    in_fence = True
                    fence_marker = marker
                elif raw_line.lstrip().startswith(fence_marker):
                    in_fence = False
                    fence_marker = ""
                continue
            if in_fence:
                continue

            cleaned = _BULLET_PREFIX_RE.sub("", raw_line).strip()
            if not cleaned:
                continue
            for part in cleaned.split(","):
                item = part.strip().strip("`")
                if item and item.casefold() not in {e.casefold() for e in entries}:
                    entries.append(item)

    if entries:
        return entries

    # Fallback: all sections except 'toc'
    for sec in sections:
        if sec.name.casefold() != "toc" and sec.name.casefold() not in {
            e.casefold() for e in entries
        }:
            entries.append(sec.name)

    return entries


def ensure_memory_file() -> None:
    """
    Create memory.md with the mandatory sections and a toc listing them,
    if it doesn't exist yet. No-op otherwise.
    """
    if MEMORY_PATH.exists():
        return
    parts: list[str] = ["## toc", "", "- " + ", ".join(MANDATORY_SECTIONS), ""]
    for name in MANDATORY_SECTIONS:
        parts += [f"## {name}", ""]
    MEMORY_PATH.write_text("\n".join(parts), encoding="utf-8")
    MEMORY_PATH.chmod(0o600)  # match the existing file's permissions


def bootstrap_context() -> str:
    """
    Markdown blob for the system prompt: the memory toc followed by the
    mandatory sections, so the model gets them injected without a tool call.
    Creates memory.md first if missing.
    """
    ensure_memory_file()
    _, sections = _parse_sections(MEMORY_PATH.read_text(encoding="utf-8"))
    toc = _extract_toc_entries(sections)
    mandatory_keys = {name.casefold() for name in MANDATORY_SECTIONS}
    blocks = [sec.markdown for sec in sections if sec.name.casefold() in mandatory_keys]
    parts: list[str] = []
    if toc:
        parts.append("## memory toc\n\n- " + ", ".join(toc))
    parts.extend(blocks)
    return "\n\n".join(parts)


def _apply_max_chars(text: str, max_chars: int | None) -> tuple[str, bool]:
    if max_chars is None:
        return text, False
    if max_chars < 0:
        raise MemoryReadError("max_chars must be a non-negative integer.")
    if len(text) <= max_chars:
        return text, False
    if max_chars == 0:
        return "", True
    suffix = "\n... [truncated]"
    if max_chars <= len(suffix):
        return text[:max_chars], True
    return text[: max_chars - len(suffix)] + suffix, True


def read_memory(
    section: str | None = None,
    list_sections: bool = False,
    max_chars: int | None = None,
) -> ReadResult:
    """
    Read persistent Markdown memory.
    - If list_sections=True: return TOC entries (from '## toc' comma-separated items,
      with fallback to section headings).
    - If section is provided: return that specific '## section_name' block.
    - Otherwise: return the full memory document.
    """
    path = MEMORY_PATH
    ensure_memory_file()
    if not path.exists():
        if list_sections:
            return ReadResult(ok=True, mode="toc", content="", truncated=False, sections=[])
        return ReadResult(ok=True, mode="full", content="", truncated=False)

    text = path.read_text(encoding="utf-8")
    preamble, sections = _parse_sections(text)

    if list_sections:
        toc_items = _extract_toc_entries(sections)
        formatted = "\n".join(f"- {name}" for name in toc_items)
        clipped, truncated = _apply_max_chars(formatted, max_chars)
        return ReadResult(
            ok=True,
            mode="toc",
            content=clipped,
            truncated=truncated,
            sections=toc_items,
        )

    if section is not None:
        target_name = normalize_section_name(section)
        target_key = target_name.casefold()
        matched = next((s for s in sections if s.name.casefold() == target_key), None)
        if matched is None:
            available = _extract_toc_entries(sections)
            raise MemoryReadError(
                f"Section {target_name!r} not found. Available sections: {', '.join(available) or 'none'}."
            )
        clipped, truncated = _apply_max_chars(matched.markdown, max_chars)
        return ReadResult(
            ok=True,
            mode="section",
            content=clipped,
            truncated=truncated,
        )

    parts: list[str] = []
    if preamble:
        parts.append(preamble)
    parts.extend(sec.markdown for sec in sections)
    full_doc = "\n\n".join(parts) + ("\n" if parts else "")
    clipped, truncated = _apply_max_chars(full_doc, max_chars)
    return ReadResult(
        ok=True,
        mode="full",
        content=clipped,
        truncated=truncated,
    )

"""Measure how much of the corpus context_view.py wins back.

usage: python -m tools.analyze_context [chat ...]   (default: every chat)
Prints per-chat before/after token estimates plus the corpus totals, and a
breakdown of what got stubbed.
"""

from __future__ import annotations

import json
import sys
from collections import Counter


from agent import CHATS_DIR, load_chat
from context_view import ContextBudget
from tools import read_memory


def main(names: list[str]) -> None:
    sys_content = read_memory.bootstrap_context()
    files = [CHATS_DIR / f"{n}.json" for n in names] if names \
        else sorted(CHATS_DIR.glob("*.json"))

    tot_before = tot_after = 0
    tot_prompt_before = tot_prompt_after = 0
    rows = []
    rule_saved: Counter[str] = Counter()
    rule_n: Counter[str] = Counter()

    for path in files:
        if not path.exists():
            continue
        messages, _, _ = load_chat(path.stem)
        if not messages:
            continue
        budget = ContextBudget(chat_name=path.stem)
        rep = budget.savings(messages, sys_content)
        before, after = rep["before"], rep["after"]
        for rule, info in rep["by_rule"].items():
            rule_saved[rule] += info["saved"]
            rule_n[rule] += info["n"]
        tot_before += before
        tot_after += after
        tot_prompt_before += rep["before_prompt"]
        tot_prompt_after += rep["after_prompt"]
        rows.append((path.stem, before, after))

    rows.sort(key=lambda r: r[1] - r[2], reverse=True)
    print(f"  biggest wins (of {len(files)} chats):")
    for name, before, after in rows[:10]:
        print(f"    {name:<34} {before:>7} -> {after:>7}  (-{before - after})")
    print("\n  per rule:")
    for rule, saved in rule_saved.most_common():
        n = rule_n[rule]
        print(f"    {rule:<20} {n:>4} messages, {saved:>7} tokens back "
              f"({saved // max(n, 1)} avg)")
    print()
    if tot_before:
        print(f"  payload:   {tot_before} -> {tot_after} tokens "
              f"({100 * (tot_before - tot_after) / tot_before:.1f}% back)")
    if tot_prompt_before:
        pct = 100 * (tot_prompt_before - tot_prompt_after) / tot_prompt_before
        print(f"  in prompt: {tot_prompt_before} -> {tot_prompt_after} tokens "
              f"({pct:.1f}% back) — old thinking excluded, the template drops it anyway")


if __name__ == "__main__":
    main(sys.argv[1:])
"""Which brand or product name is printed on an item, from the lines of text read off it (blueprint 3.5)."""
from __future__ import annotations

import re

MIN_RATIO = 0.8


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _ratio(a: str, b: str) -> float:
    """1 for the same text, less for each letter that has to change (Levenshtein)."""
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return 1 - row[-1] / max(len(a), len(b), 1)


def shows(lines: list[str], name: str) -> bool:
    """True if a run of words on one line reads as `name`. A letter may be misread, but never a
    digit: DualShock 2 is not DualShock 3, and neither is plain DualShock."""
    want = "".join(_words(name))
    digits = re.sub(r"\D", "", want)
    for words in map(_words, lines):
        for i in range(len(words)):
            for j in range(i + 1, len(words) + 1):
                if re.fullmatch(r"\d\d?", "".join(words[j:j + 1])):
                    continue  # the number belongs to the name, so this is another model
                run = "".join(words[i:j])
                if re.sub(r"\D", "", run) == digits and _ratio(run, want) >= MIN_RATIO:
                    return True
    return False


def models_shown(lines: list[str], models: set[str]) -> set[str]:
    """The product names read, longest only: "AirPods Pro" doesn't also count as "AirPods"."""
    seen = {m for m in models if shows(lines, m)}
    return {m for m in seen if not any(m != o and m.lower() in o.lower() for o in seen)}

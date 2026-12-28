"""Is the member's name on the page?

"full": first and last name within a few words of each other, either order ("John Vaughn", "VAUGHN, JOHN A").
"last": only the last name. OCR slips ("Vaughm") still count for names of 4+ letters.
"""
from __future__ import annotations

import re

NEAR = 4  # words allowed between first and last name (middle names, initials, "Patient:")


def words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", (text or "").lower())


def name_parts(full_name: str) -> tuple[list[str], list[str]]:
    """(first, last) word lists from "Last, First M" or "First M Last"."""
    if "," in full_name:
        last, rest = full_name.split(",", 1)
        return words(rest)[:1], words(last)
    parts = words(full_name)
    if len(parts) < 2:
        return [], parts
    return parts[:1], parts[-1:]


def edits(a: str, b: str) -> int:
    """Edit distance counting a swap of neighbouring letters as one edit ("Jonh")."""
    d = [[i + j if i * j == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def similar(a: str, b: str) -> bool:
    """Exact for names under 4 letters; one OCR slip up to 6 letters, two beyond."""
    if a == b:
        return True
    n = len(b)
    if n < 4 or abs(len(a) - n) > 2:
        return False
    return edits(a, b) <= (1 if n <= 6 else 2)


def _runs(page: list[str], name: list[str]) -> list[int]:
    n = len(name)
    return [i for i in range(len(page) - n + 1) if all(similar(page[i + k], name[k]) for k in range(n))]


def find(full_name: str, text: str) -> str:
    """full | last | none"""
    first, last = name_parts(full_name)
    if not last:
        return "none"
    page = words(text)
    hits = _runs(page, last)
    if not hits:
        return "none"
    if first:
        firsts = _runs(page, first)
        if any(abs(f - h) <= NEAR + len(last) for h in hits for f in firsts):
            return "full"
    return "last"


def summary(per_page: list[str]) -> str:
    """The inventory's Same Patient value."""
    if "full" in per_page:
        return "Yes"
    if "last" in per_page:
        return "Last name only"
    return "No"

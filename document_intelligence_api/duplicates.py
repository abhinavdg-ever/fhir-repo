"""Which downloaded files repeat an earlier one.

Files are taken in date order (same date: the order they were sent), and a file is only ever marked against
one that came before it, so the earlier file is the one kept.

  duplicate          same bytes, or the same text           -> "Duplicate Of" the earlier file
  partial duplicate  text at least DOCINTEL_PARTIAL_MATCH % alike (default 98),
                     or every page of one found inside the other
                                                            -> "Partial Duplicate Of" the earlier file
Each page also gets the earlier page it repeats (at least DOCINTEL_PAGE_MATCH % alike, default 90).
"""
from __future__ import annotations

import difflib
import os
from collections import Counter
from dataclasses import dataclass, field

from document_intelligence_api.patient import words

SHINGLE = 3
MIN_PAGE_WORDS = 10  # pages with fewer words (blank, scanned without text) are not compared


def threshold(name: str, default: float) -> float:
    return float(os.getenv(name) or default) / 100


@dataclass
class Doc:
    index: int           # order it was sent in
    file: str
    date: str
    sha256: str
    pages: list[str]     # text per page
    page_words: list[list[str]] = field(default_factory=list)
    page_shingles: list[set[str]] = field(default_factory=list)

    def __post_init__(self):
        self.page_words = [words(t) for t in self.pages]
        self.page_shingles = [shingles(w) for w in self.page_words]

    @property
    def all_words(self) -> list[str]:
        return [w for page in self.page_words for w in page]

    def comparable(self) -> list[int]:
        return [i for i, w in enumerate(self.page_words) if len(w) >= MIN_PAGE_WORDS]


def shingles(ws: list[str]) -> set[str]:
    return {" ".join(ws[i:i + SHINGLE]) for i in range(max(0, len(ws) - SHINGLE + 1))}


def ratio(a: list[str], b: list[str]) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def page_ratio(a: Doc, i: int, b: Doc, j: int) -> float:
    sa, sb = a.page_shingles[i], b.page_shingles[j]
    if not sa or not sb or len(sa & sb) / max(len(sa), len(sb)) < 0.5:  # clearly different: skip the slow compare
        return 0.0
    return ratio(a.page_words[i], b.page_words[j])


def doc_ratio(a: Doc, b: Doc) -> float:
    sa = set().union(*a.page_shingles) if a.page_shingles else set()
    sb = set().union(*b.page_shingles) if b.page_shingles else set()
    if not sa or not sb or len(sa & sb) / max(len(sa), len(sb)) < 0.85:
        return 0.0
    return ratio(a.all_words, b.all_words)


def contained(small: Doc, big: Doc, page_min: float) -> float:
    """How alike small's pages are to their pages in big (mean), when every comparable page of small is
    found in big and big has more to it; else 0."""
    pages = small.comparable()
    if not pages or len(big.comparable()) <= len(pages):
        return 0.0
    best = [max((page_ratio(small, i, big, j) for j in big.comparable()), default=0.0) for i in pages]
    return sum(best) / len(best) if min(best) >= page_min else 0.0


def order_key(d: Doc) -> tuple:
    return (d.date or "9999-99-99", d.index)  # undated files go last


def find(docs: list[Doc]) -> dict[int, dict]:
    """index -> {"duplicateOf", "partialDuplicateOf", "reason", "match", "pages": [page duplicate or None]}"""
    partial_min = threshold("DOCINTEL_PARTIAL_MATCH", 98)
    page_min = threshold("DOCINTEL_PAGE_MATCH", 90)
    ordered = sorted(docs, key=order_key)
    index: dict[str, set[tuple[int, int]]] = {}  # shingle -> (doc position, page) seen so far
    out: dict[int, dict] = {}

    kept: list[Doc] = []  # earlier files that are not exact duplicates: only these are pointed to
    for pos, doc in enumerate(ordered):
        text = " ".join(doc.all_words)
        result = {"duplicateOf": None, "partialDuplicateOf": None, "reason": None, "match": None, "pages": []}

        exact = next((e for e in kept if e.sha256 == doc.sha256 or (text and " ".join(e.all_words) == text)), None)
        if exact:
            result.update(duplicateOf=exact.file, reason="same file" if exact.sha256 == doc.sha256 else "same text",
                          match=100.0)
        else:
            best = None
            for e in kept:  # a whole-file match beats containment; then the higher %; then the earlier file
                r = doc_ratio(doc, e)
                rank, reason = (2, f"{round(r * 100, 1)}% match") if r >= partial_min else (0, None)
                if not reason and (r := contained(doc, e, page_min)):
                    rank, reason = 1, f"contained in {e.file}"
                elif not reason and (r := contained(e, doc, page_min)):
                    rank, reason = 1, f"contains {e.file}"
                if reason and (best is None or (rank, r) > best[:2]):
                    best = (rank, r, e, reason)
            if best:
                result.update(partialDuplicateOf=best[2].file, reason=best[3], match=round(best[1] * 100, 1))

        # the earlier page each page repeats, found through the pages that share most of its shingles
        for i, sh in enumerate(doc.page_shingles):
            hit = None
            if len(doc.page_words[i]) >= MIN_PAGE_WORDS:
                shared = Counter(loc for s in sh for loc in index.get(s, ()))
                for (p, j), _ in sorted(shared.most_common(5), key=lambda t: (-t[1], t[0])):
                    r = page_ratio(doc, i, ordered[p], j)
                    if r >= page_min and (hit is None or r > hit["match"] / 100):
                        hit = {"file": ordered[p].file, "page": j + 1, "match": round(r * 100, 1)}
            result["pages"].append(hit)
        out[doc.index] = result
        if exact:
            continue
        kept.append(doc)
        for i, sh in enumerate(doc.page_shingles):
            for s in sh:
                index.setdefault(s, set()).add((pos, i))
    return out

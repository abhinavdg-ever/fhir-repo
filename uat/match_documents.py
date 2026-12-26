"""Compare FHIR-downloaded documents with the documents pulled by hand, page by page, using Tesseract OCR.

    python uat/match_documents.py --fhir-downloaded <folder> --manual-pull <folder> [--out report.xlsx]

Each FHIR file is paired with its closest manual file, one to one: all pairs are scored, the highest pair is
taken first, and a file already paired is not used again. A pair counts only at or above --min-match percent
(default 60). Score: how much of each file's pages are found in the other (F1 of both directions), so a
2-page file prefers its 2-page twin over a 10-page file that contains it.

When one file's pages are all inside another (a 1-page FHIR note inside a 10-page manual pull, or the
reverse) it is listed under "Contained / Contains", whatever the match percent.

Inside the FHIR folder, files that match another FHIR file at or above --min-match get its reference number
(the long number in the file name). A second sheet lists the manual files left without a FHIR match.

Reads PDF, PNG, JPG, TIFF, BMP, GIF and TXT. Needs the tesseract program (Windows: UB Mannheim installer, then
add it to PATH or pass --tesseract) and: pip install pypdfium2 pillow openpyxl
OCR text is cached next to the report (.ocr_cache), so a second run over the same files is fast.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif"}
READABLE = IMAGE_TYPES | {".pdf", ".txt"}
SHINGLE = 3          # words per shingle
PAGE_MATCH = 0.5     # two pages are "the same" when this share of the smaller page's shingles is shared
MIN_SHINGLES = 5     # pages with less text than this (blank, cover sheets) are not compared


@dataclass
class Doc:
    path: Path
    pages: list[str]
    shingles: list[set[str]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def reference(self) -> str:
        """The long number in the file name (Coding_Summary_6793744079.pdf -> 6793744079), else the name."""
        numbers = re.findall(r"\d{6,}", self.path.stem)
        return numbers[-1] if numbers else self.path.stem


def shingles(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    if len(words) < SHINGLE:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def overlap(a: set[str], b: set[str]) -> float:
    """Share of the smaller page found in the other, so a page cropped or with an extra header still matches."""
    if len(a) < MIN_SHINGLES or len(b) < MIN_SHINGLES:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# ---- OCR

def ocr_image(image, tesseract: str, lang: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "page.png"
        image.save(png)
        result = subprocess.run([tesseract, str(png), "stdout", "-l", lang, "--psm", "3"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"tesseract exited {result.returncode}")
    return result.stdout


def read_pages(path: Path, tesseract: str, lang: str, dpi: int) -> list[str]:
    suffix = path.suffix.lower()
    if suffix == ".txt":
        return [path.read_text(encoding="utf-8", errors="replace")]
    from PIL import Image, ImageSequence
    if suffix in IMAGE_TYPES:
        with Image.open(path) as img:
            return [ocr_image(frame.convert("RGB"), tesseract, lang) for frame in ImageSequence.Iterator(img)]
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(path))
    try:
        return [ocr_image(page.render(scale=dpi / 72).to_pil().convert("L"), tesseract, lang) for page in pdf]
    finally:
        pdf.close()


def load(path: Path, cache: Path, tesseract: str, lang: str, dpi: int) -> Doc:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:32]
    cached = cache / f"{digest}-{dpi}-{lang}.json"
    if cached.exists():
        pages = json.loads(cached.read_text(encoding="utf-8"))
    else:
        pages = read_pages(path, tesseract, lang, dpi)
        cached.write_text(json.dumps(pages), encoding="utf-8")
    return Doc(path, pages, [shingles(p) for p in pages])


def load_folder(folder: Path, cache: Path, args) -> list[Doc]:
    files = sorted(p for p in folder.rglob("*")
                   if p.is_file() and p.suffix.lower() in READABLE and not p.name.startswith(("._", "~$")))
    docs: list[Doc] = []

    def one(p: Path):
        try:
            return load(p, cache, args.tesseract, args.lang, args.dpi)
        except Exception as exc:  # one unreadable file should not stop the run
            print(f"  skipped {p.name}: {exc}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for i, doc in enumerate(pool.map(one, files), 1):
            if doc:
                docs.append(doc)
            print(f"\r  {folder.name}: {i}/{len(files)}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    return docs


# ---- matching

def compare(a: Doc, b: Doc) -> tuple[float, list[tuple[int, int, float]]]:
    """Each page of a paired with its best page in b. Score: share of a's comparable pages found in b."""
    pairs = []
    comparable = 0
    for i, sa in enumerate(a.shingles):
        if len(sa) < MIN_SHINGLES:
            continue
        comparable += 1
        best = max(((overlap(sa, sb), j) for j, sb in enumerate(b.shingles)), default=(0.0, -1))
        if best[0] >= PAGE_MATCH:
            pairs.append((i + 1, best[1] + 1, best[0]))
    score = len(pairs) / comparable if comparable else 0.0
    return score, pairs


def page_list(pairs: list[tuple[int, int, float]]) -> str:
    return ", ".join(f"{a}->{b}" for a, b, _ in pairs)


FULL = 0.999


@dataclass
class Match:
    score: float     # F1 of the two coverages: 1.0 only when every page of each file is found in the other
    ab: float        # share of a's pages found in b
    ba: float        # share of b's pages found in a
    pairs: list


def similarity(a: Doc, b: Doc) -> Match:
    ab, pairs = compare(a, b)
    if not ab:
        return Match(0.0, 0.0, 0.0, [])
    ba, _ = compare(b, a)
    return Match(2 * ab * ba / (ab + ba) if ab + ba else 0.0, ab, ba, pairs)


def relation(m: Match, other: Doc) -> str:
    if m.ab >= FULL and m.ba >= FULL:
        return f"Matches with {other.name}"
    if m.ab >= FULL:
        pages = sorted({b for _, b, _ in m.pairs})
        return f"Contained in {other.name} (its pages {', '.join(map(str, pages))} of {len(other.pages)})"
    if m.ba >= FULL:
        return f"Contains {other.name} ({len(other.pages)} of this file's pages)"
    return f"Partly matches {other.name} ({pct(m.ab)}% of this file, {pct(m.ba)}% of {other.name})"


def containments(doc: Doc, others: list[Doc], cache: dict) -> list[str]:
    """Files that wholly hold this one, or that this one wholly holds, whatever the overall match %."""
    out = []
    for other in others:
        if other is doc:
            continue
        m = cache[(id(doc), id(other))] if (id(doc), id(other)) in cache else similarity(doc, other)
        if (m.ab >= FULL) != (m.ba >= FULL):   # exactly one side contained; equal files are a "match"
            out.append(relation(m, other))
    return out


def pct(score: float) -> int:
    return round(score * 100)


def run(args) -> int:
    fhir_dir, manual_dir = Path(args.fhir_downloaded), Path(args.manual_pull)
    for d in (fhir_dir, manual_dir):
        if not d.is_dir():
            sys.exit(f"not a folder: {d}")
    tesseract = shutil.which(args.tesseract) or args.tesseract
    if not Path(tesseract).exists():
        sys.exit("tesseract not found: install it and add it to PATH, or pass --tesseract <path to tesseract.exe>")
    args.tesseract = tesseract
    threshold = args.min_match / 100

    out = Path(args.out)
    cache = out.parent / ".ocr_cache"
    cache.mkdir(parents=True, exist_ok=True)

    print("OCR", file=sys.stderr)
    fhir = load_folder(fhir_dir, cache, args)
    manual = load_folder(manual_dir, cache, args)

    # every FHIR x manual pair, best first; each file is used once
    sim = {(id(f), id(m)): similarity(f, m) for f in fhir for m in manual}
    sim.update({(id(m), id(f)): similarity(m, f) for f in fhir for m in manual})
    sim.update({(id(a), id(b)): similarity(a, b) for a in fhir for b in fhir if a is not b})
    scored = sorted(((sim[(id(f), id(m))].score, i, j) for i, f in enumerate(fhir) for j, m in enumerate(manual)),
                    key=lambda t: -t[0])
    best_manual: dict[int, tuple[float, int]] = {}
    for score, i, j in scored:
        if score > best_manual.get(i, (0.0, -1))[0]:
            best_manual[i] = (score, j)
    paired: dict[int, int] = {}
    taken: set[int] = set()
    for score, i, j in scored:
        if score < threshold:
            break
        if i in paired or j in taken:
            continue
        paired[i] = j
        taken.add(j)

    rows = []
    for i, doc in enumerate(fhir):
        row = {"File Name": doc.name, "Reference": doc.reference, "Pages FHIR": len(doc.pages),
               "Manual Match": "", "Pages Manual": "", "Match %": "", "Matched Pages (FHIR->Manual)": "",
               "Comment": "", "Contained / Contains (Manual)": "", "Same As (FHIR)": "",
               "Contained / Contains (FHIR)": "", "Same As Pages": ""}
        if i in paired:
            other = manual[paired[i]]
            m = sim[(id(doc), id(other))]
            row.update({"Manual Match": other.name, "Pages Manual": len(other.pages), "Match %": pct(m.score),
                        "Matched Pages (FHIR->Manual)": page_list(m.pairs), "Comment": relation(m, other)})
        else:
            score, j = best_manual.get(i, (0.0, -1))
            if j >= 0 and score >= threshold:
                row["Comment"] = f"No unique match: closest {manual[j].name} ({pct(score)}%) went to another file"
            elif j >= 0 and score > 0:
                row["Comment"] = f"No match: closest {manual[j].name} ({pct(score)}%) is below {args.min_match:g}%"
            else:
                row["Comment"] = "No match in manual pull"
        row["Contained / Contains (Manual)"] = "; ".join(containments(doc, manual, sim))
        row["Contained / Contains (FHIR)"] = "; ".join(containments(doc, fhir, sim))

        twins = sorted(((sim[(id(doc), id(o))], o) for o in fhir if o is not doc
                        and sim[(id(doc), id(o))].score >= threshold), key=lambda t: -t[0].score)
        if twins:
            row["Same As (FHIR)"] = "; ".join(f"{o.reference} ({pct(m.score)}%)" for m, o in twins)
            row["Same As Pages"] = "; ".join(f"{o.reference}: {page_list(m.pairs)}" for m, o in twins)
        rows.append(row)

    unmatched = []
    for j, doc in enumerate(manual):
        if j in taken:
            continue
        near = max(((sim[(id(doc), id(f))].score, f) for f in fhir), key=lambda t: t[0], default=(0.0, None))
        unmatched.append({"Manual File": doc.name, "Pages": len(doc.pages),
                          "Nearest FHIR File": near[1].name if near[1] and near[0] > 0 else "",
                          "Match %": pct(near[0]),
                          "Contained / Contains (FHIR)": "; ".join(containments(doc, fhir, sim))})

    write(out, rows, unmatched)
    dup = sum(1 for r in rows if r["Same As (FHIR)"])
    print(f"{len(rows)} FHIR files: {len(paired)} matched a manual file (>= {args.min_match:g}%), "
          f"{dup} repeat another FHIR file; {len(unmatched)} manual files unmatched -> {out}", file=sys.stderr)
    return 0


def write(out: Path, rows: list[dict], unmatched: list[dict]) -> None:
    if out.suffix.lower() == ".xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook()
        for ws, data, title in ((wb.active, rows, "FHIR vs Manual"), (None, unmatched, "Manual not matched")):
            ws = ws or wb.create_sheet()
            ws.title = title
            headers = list(data[0]) if data else ["(none)"]
            ws.append(headers)
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for r in data:
                ws.append([r[h] for h in headers])
            for col in ws.columns:
                ws.column_dimensions[col[0].column_letter].width = min(60, max(10, *(len(str(c.value or "")) for c in col)) + 2)
            ws.freeze_panes = "A2"
        wb.save(out)
        return
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["File Name"])
        w.writeheader()
        w.writerows(rows)
    side = out.with_name(out.stem + "_manual_not_matched.csv")
    with side.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["Manual File", "Pages", "Nearest FHIR File", "Match %", "Contained / Contains (FHIR)"])
        w.writeheader()
        w.writerows(unmatched)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--fhir-downloaded", required=True, help="folder of files downloaded through FHIR")
    p.add_argument("--manual-pull", required=True, help="folder of files pulled by hand from the EHR")
    p.add_argument("--out", default="uat_match_report.xlsx", help=".xlsx (two sheets) or .csv (default: %(default)s)")
    p.add_argument("--min-match", type=float, default=60,
                   help="lowest match percent that counts as a match, 0-100 (default %(default)s)")
    p.add_argument("--tesseract", default="tesseract", help="tesseract program, if it is not on PATH")
    p.add_argument("--lang", default="eng")
    p.add_argument("--dpi", type=int, default=200)
    p.add_argument("--workers", type=int, default=4, help="files OCR'd at once")
    return run(p.parse_args())


if __name__ == "__main__":
    sys.exit(main())

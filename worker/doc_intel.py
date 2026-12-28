"""After a packet's files are downloaded: send them to the Document Intelligence API (DOCINTEL_URL) and build
the packet's inventory.csv from what it finds.

Without DOCINTEL_URL nothing is sent, and the inventory has empty Same Patient and duplicate columns.
A file that is an exact duplicate of an earlier one is left out of the packet (the earlier one is kept)
unless DOCINTEL_DROP_DUPLICATES=false; partial duplicates stay in and are only flagged.
"""
from __future__ import annotations

import csv
import io
import json
import os

import httpx


def configured() -> bool:
    return bool((os.getenv("DOCINTEL_URL") or "").strip())


def drop_duplicates() -> bool:
    return (os.getenv("DOCINTEL_DROP_DUPLICATES") or "true").strip().lower() in ("1", "true", "yes")


async def analyze(files: list[tuple[str, bytes, dict]], patient_name: str) -> dict[str, dict]:
    """files: (file name, bytes, FHIR doc summary). Returns file name -> the API's answer for it."""
    if not files:
        return {}
    url = os.getenv("DOCINTEL_URL", "").strip().rstrip("/") + "/v1/analyze"
    headers = {"X-API-Key": os.getenv("DOCINTEL_API_KEY", "").strip()} if os.getenv("DOCINTEL_API_KEY") else {}
    form = {"patient_name": patient_name,
            "documents": json.dumps([{"file": n, "date": (d.get("date") or "")[:10], "id": d.get("id")}
                                     for n, _, d in files])}
    if os.getenv("DOCINTEL_ENGINE"):
        form["engine"] = os.getenv("DOCINTEL_ENGINE", "").strip()
    upload = [("files", (n, data, (d.get("contentType") or "application/octet-stream").split(";")[0]))
              for n, data, d in files]
    async with httpx.AsyncClient(timeout=float(os.getenv("DOCINTEL_TIMEOUT") or 900)) as client:
        r = await client.post(url, data=form, files=upload, headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"Document Intelligence API {r.status_code}: {r.text[:300]}")
    return {d["file"]: d for d in r.json().get("documents", [])}


def pages_text(numbers: list[int], total: int) -> str:
    return f"{', '.join(map(str, numbers))} of {total}" if numbers else ""


def page_duplicates(a: dict) -> str:
    return "; ".join(f"p{p['page']} = {p['duplicateOf']['file']} p{p['duplicateOf']['page']} ({p['duplicateOf']['match']:g}%)"
                     for p in a.get("pageDetail", []) if p.get("duplicateOf"))


COLUMNS = ["File", "Document Type", "Code", "Title", "Date", "Document ID", "Facility", "Content Type",
           "Download", "In Packet", "Pages", "Same Patient", "Patient Name On Pages", "Duplicate Of",
           "Partial Duplicate Of", "Duplicate Reason", "Match %", "Duplicate Pages", "Analysis"]


def inventory_rows(entries: dict[str, tuple[dict, str, str]], downloaded: set[str], errors: dict[str, str],
                   analysis: dict[str, dict], analysis_error: str | None, dropped: set[str]) -> list[dict]:
    """entries: file name -> (doc summary, document type label, code), in packet order."""
    rows = []
    for name, (d, label, code) in entries.items():
        a = analysis.get(name) or {}
        if name in errors:
            note = ""
        elif analysis_error:
            note = analysis_error
        elif not configured():
            note = "not analysed (DOCINTEL_URL not set)"
        else:
            note = a.get("error") or ""
        rows.append({
            "File": name, "Document Type": label, "Code": code, "Title": d.get("title") or "",
            "Date": d.get("date") or "", "Document ID": d.get("id") or "", "Facility": d.get("facility") or "",
            "Content Type": d.get("contentType") or "",
            "Download": f"failed: {errors[name]}" if name in errors else ("done" if name in downloaded else ""),
            "In Packet": "No (duplicate)" if name in dropped else ("Yes" if name in downloaded else "No"),
            "Pages": a.get("pages", ""), "Same Patient": a.get("samePatient") or "",
            "Patient Name On Pages": pages_text(a.get("patientNamePages") or [], a.get("pages") or 0),
            "Duplicate Of": a.get("duplicateOf") or "", "Partial Duplicate Of": a.get("partialDuplicateOf") or "",
            "Duplicate Reason": a.get("duplicateReason") or "",
            "Match %": a.get("match") if a.get("match") is not None else "",
            "Duplicate Pages": page_duplicates(a), "Analysis": note,
        })
    return rows


def inventory_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\r\n")
    w.writeheader()
    w.writerows(rows)
    return "\ufeff" + buf.getvalue()  # BOM so Excel reads UTF-8

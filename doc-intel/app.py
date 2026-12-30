"""Document Intelligence API: read downloaded records, check they are the member's, find repeats.

  GET  /health       which engines are ready
  POST /v1/analyze   multipart form:
         patient_name  the member's name, e.g. "Vaughn, John" or "John Vaughn"
         files         the downloaded files (repeat the field per file)
         documents     optional JSON list, one entry per file in the same order:
                       [{"file": "...", "date": "YYYY-MM-DD", "id": "..."}]; the date decides which file is
                       the earlier one when two match (same date: the order sent)
         engine        tesseract | azure (default DOCINTEL_ENGINE, else tesseract)
       Answers, per file: pages, Same Patient (Yes | Last name only | No) and the pages the name is on,
       Duplicate Of / Partial Duplicate Of an earlier file, and for each page the earlier page it repeats.
       Text is never returned or logged.

Auth: set DOCINTEL_API_KEY and send it as X-API-Key. Run:  python -m document_intelligence_api
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile  # noqa: E402

from document_intelligence_api import duplicates, extract, patient  # noqa: E402

app = FastAPI(title="Document Intelligence API")
MAX_FILE_MB = float(os.getenv("DOCINTEL_MAX_FILE_MB") or 50)


def check_key(given: str | None) -> None:
    expected = (os.getenv("DOCINTEL_API_KEY") or "").strip()
    if expected and not hmac.compare_digest((given or "").encode(), expected.encode()):
        raise HTTPException(401, "missing or wrong X-API-Key")


@app.get("/health")
def health():
    return {"ok": True, "defaultEngine": extract.default_engine(),
            "engines": {"tesseract": bool(extract.tesseract_path()), "azure": extract.azure_configured()}}


@app.post("/v1/analyze")
async def analyze(patient_name: str = Form(...), files: list[UploadFile] = File(...),
                  documents: str = Form("[]"), engine: str | None = Form(None),
                  x_api_key: str | None = Header(None)):
    check_key(x_api_key)
    engine = (engine or extract.default_engine()).lower()
    if engine not in extract.ENGINES:
        raise HTTPException(400, f"engine must be one of {', '.join(extract.ENGINES)}")
    try:
        meta = json.loads(documents or "[]")
        assert isinstance(meta, list)
    except (ValueError, AssertionError):
        raise HTTPException(400, "documents must be a JSON list")
    if meta and len(meta) != len(files):
        raise HTTPException(400, f"documents has {len(meta)} entries for {len(files)} files")

    blobs = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            raise HTTPException(413, f"{f.filename} is over {MAX_FILE_MB:g} MB")
        blobs.append((f.filename or "file", f.content_type or "", data))

    sem = asyncio.Semaphore(max(1, int(os.getenv("DOCINTEL_CONCURRENCY") or 4)))

    async def read(i: int):
        name, ctype, data = blobs[i]
        async with sem:
            try:
                return await extract.read_pages(data, ctype, name, engine), None
            except Exception as e:  # one unreadable file is reported on its own row
                return [], f"{type(e).__name__}: {e}"[:300]

    read_results = await asyncio.gather(*(read(i) for i in range(len(blobs))))

    docs, out = [], []
    for i, ((name, ctype, data), (pages, error)) in enumerate(zip(blobs, read_results)):
        m = meta[i] if meta else {}
        sha = hashlib.sha256(data).hexdigest()
        found = [patient.find(patient_name, p.text) for p in pages]
        docs.append(duplicates.Doc(i, m.get("file") or name, m.get("date") or "", sha, [p.text for p in pages]))
        out.append({"file": m.get("file") or name, "id": m.get("id"), "date": m.get("date"), "sha256": sha,
                    "error": error, "pages": len(pages),
                    "samePatient": patient.summary(found) if pages else None,
                    "patientNamePages": [p.number for p, f in zip(pages, found) if f == "full"],
                    "lastNamePages": [p.number for p, f in zip(pages, found) if f == "last"],
                    "pageDetail": [{"page": p.number, "source": p.source, "words": len(p.text.split()),
                                    "patient": f} for p, f in zip(pages, found)]})

    found_dups = await asyncio.to_thread(duplicates.find, docs)
    for i, row in enumerate(out):
        d = found_dups[i]
        row.update(duplicateOf=d["duplicateOf"], partialDuplicateOf=d["partialDuplicateOf"],
                   duplicateReason=d["reason"], match=d["match"])
        for detail, page_dup in zip(row["pageDetail"], d["pages"]):
            detail["duplicateOf"] = page_dup
    return {"engine": engine, "documents": out}

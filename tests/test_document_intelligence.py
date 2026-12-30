import asyncio
import csv
import io
import json
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "doc-intel"))  # its modules import each other by name

from fastapi.testclient import TestClient  # noqa: E402

import duplicates  # noqa: E402
import patient  # noqa: E402
from app import app  # noqa: E402

api = TestClient(app)

WORDS = ("visit cardiology echo ventricle ejection fraction normal mitral valve follow clinic aspirin metoprolol "
         "pressure stable chest pain denied assessment plan hemoglobin glucose ordered review lipid panel").split()


def note(seed: int, n: int = 120) -> str:
    import random
    r = random.Random(seed)
    return " ".join(r.choice(WORDS) for _ in range(n))


# ---- same patient

def test_name_found_in_either_order_and_with_ocr_slips():
    assert patient.find("Vaughn, John", "Patient: VAUGHN, JOHN A  DOB 07/17/1960") == "full"
    assert patient.find("John Vaughn", "Name John A. Vaughn") == "full"
    assert patient.find("John Vaughn", "Patient Jonh Vaughm seen today") == "full"
    assert patient.find("John Vaughn", "Mr Vaughn was seen") == "last"
    assert patient.find("John Vaughn", "Joan Vaughan") == "full"   # one slip each
    assert patient.find("John Vaughn", "Jean Vaughan") == "last"   # two slips in a 4-letter name
    assert patient.find("John Vaughn", "Jane Smith was seen") == "none"


def test_short_names_need_an_exact_hit():
    assert patient.find("Amy Li", "Patient Amy Lu") == "none"
    assert patient.find("Amy Li", "Patient Amy Li") == "full"


def test_same_patient_summary():
    assert patient.summary(["none", "full"]) == "Yes"
    assert patient.summary(["last", "none"]) == "Last name only"
    assert patient.summary(["none"]) == "No"


# ---- duplicates

def doc(i, file, date, pages, sha=None):
    return duplicates.Doc(i, file, date, sha or f"sha-{i}", pages)


def test_exact_duplicate_marks_the_later_file():
    found = duplicates.find([doc(0, "b.pdf", "2026-02-01", [note(1)]), doc(1, "a.pdf", "2026-01-01", [note(1)])])
    assert found[1]["duplicateOf"] is None          # a.pdf is earlier: kept
    assert found[0]["duplicateOf"] == "a.pdf"
    assert found[0]["reason"] == "same text"
    assert found[0]["pages"][0] == {"file": "a.pdf", "page": 1, "match": 100.0}


def test_same_date_goes_by_order_sent_and_same_bytes_count():
    found = duplicates.find([doc(0, "first.pdf", "2026-01-01", [""], sha="x"),
                             doc(1, "second.pdf", "2026-01-01", [""], sha="x")])
    assert found[0]["duplicateOf"] is None
    assert found[1]["duplicateOf"] == "first.pdf" and found[1]["reason"] == "same file"


def test_near_identical_text_is_a_partial_duplicate():
    a = note(2, 400)
    b = a.replace("aspirin", "asprin", 1)  # one OCR slip in 400 words
    found = duplicates.find([doc(0, "a.pdf", "2026-01-01", [a]), doc(1, "b.pdf", "2026-01-02", [b])])
    assert found[1]["duplicateOf"] is None
    assert found[1]["partialDuplicateOf"] == "a.pdf"
    assert found[1]["match"] >= 98


def test_contained_either_way_is_a_partial_duplicate():
    big = [note(3), note(4), note(5)]
    found = duplicates.find([doc(0, "big.pdf", "2026-01-01", big), doc(1, "small.pdf", "2026-01-02", big[1:2])])
    assert found[1]["partialDuplicateOf"] == "big.pdf" and found[1]["reason"] == "contained in big.pdf"
    assert found[1]["match"] == 100.0
    found = duplicates.find([doc(0, "small.pdf", "2026-01-01", big[1:2]), doc(1, "big.pdf", "2026-01-02", big)])
    assert found[1]["partialDuplicateOf"] == "small.pdf" and found[1]["reason"] == "contains small.pdf"
    assert [p and p["file"] for p in found[1]["pages"]] == [None, "small.pdf", None]


def test_pages_point_at_the_kept_file_not_its_dropped_copy():
    a = [note(10), note(11)]
    found = duplicates.find([doc(0, "a.pdf", "2026-01-01", a), doc(1, "a-copy.pdf", "2026-01-01", a),
                             doc(2, "later.pdf", "2026-02-01", a[1:])])
    assert found[1]["duplicateOf"] == "a.pdf"
    assert found[2]["partialDuplicateOf"] == "a.pdf" and found[2]["pages"][0]["file"] == "a.pdf"


def test_whole_file_match_beats_containment():
    a = [note(12, 300), note(13, 300)]
    edited = [a[0], a[1].replace("aspirin", "asprin", 1)]
    found = duplicates.find([doc(0, "a.pdf", "2026-01-01", a), doc(1, "part.pdf", "2026-01-02", a[:1]),
                             doc(2, "edited.pdf", "2026-01-03", edited)])
    assert found[2]["partialDuplicateOf"] == "a.pdf" and found[2]["reason"].endswith("% match")


def test_different_notes_are_not_duplicates():
    found = duplicates.find([doc(0, "a.pdf", "2026-01-01", [note(6)]), doc(1, "b.pdf", "2026-01-02", [note(7)])])
    assert found[1] == {"duplicateOf": None, "partialDuplicateOf": None, "reason": None, "match": None, "pages": [None]}


# ---- the API

def post(files, name="Vaughn, John", meta=None, **extra):
    data = {"patient_name": name, **extra}
    if meta is not None:
        data["documents"] = json.dumps(meta)
    return api.post("/v1/analyze", data=data, files=[("files", f) for f in files])


def test_analyze_text_files():
    body = note(8)
    r = post([("n1.txt", f"Patient: Vaughn, John\n{body}".encode(), "text/plain"),
              ("n2.html", f"<html><p>Patient: <b>Vaughn, John</b></p> {body}</html>".encode(), "text/html"),
              ("n3.txt", b"Patient: Smith, Jane " + note(9).encode(), "text/plain")],
             meta=[{"file": "n1.txt", "date": "2026-01-01"}, {"file": "n2.html", "date": "2026-01-02"},
                   {"file": "n3.txt", "date": "2026-01-03"}])
    assert r.status_code == 200, r.text
    docs = {d["file"]: d for d in r.json()["documents"]}
    assert docs["n1.txt"]["samePatient"] == "Yes" and docs["n1.txt"]["patientNamePages"] == [1]
    assert docs["n3.txt"]["samePatient"] == "No"
    assert docs["n2.html"]["duplicateOf"] == "n1.txt"     # same words once the HTML is stripped
    answer = json.dumps(r.json()).lower()
    assert not any(w in answer for w in ("vaughn", "smith", "metoprolol", "cardiology"))  # no page text comes back


def test_analyze_checks_the_key_and_the_engine(monkeypatch):
    monkeypatch.setenv("DOCINTEL_API_KEY", "k" * 30)
    assert post([("a.txt", b"x", "text/plain")]).status_code == 401
    assert api.post("/v1/analyze", data={"patient_name": "A B", "engine": "nope"}, headers={"X-API-Key": "k" * 30},
                    files=[("files", ("a.txt", b"x", "text/plain"))]).status_code == 400


def test_unreadable_file_is_reported_on_its_row():
    r = post([("blob.bin", b"\x00\x01\x02", "application/octet-stream")])
    assert r.status_code == 200
    assert "cannot read" in r.json()["documents"][0]["error"]


@pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract not installed")
def test_scanned_pdf_goes_through_tesseract():
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype("Arial.ttf", 40)
    except OSError:
        font = ImageFont.load_default(size=40)
    img = Image.new("L", (1275, 800), 255)
    ImageDraw.Draw(img).text((80, 100), "Patient: Vaughn, John   DOB 07/17/1960", fill=0, font=font)
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    r = post([("scan.pdf", buf.getvalue(), "application/pdf")])
    d = r.json()["documents"][0]
    assert d["error"] is None and d["pageDetail"][0]["source"] == "tesseract"
    assert d["samePatient"] == "Yes"


# ---- the packet

def test_packet_drops_exact_duplicates_and_writes_the_inventory(monkeypatch):
    from worker import doc_intel, fhir_client
    from worker.main import build_packet

    async def fake_download(self, url, content_type):
        return b"%PDF-1.4 " + url[-1].encode(), "application/pdf"

    async def fake_analyze(files, patient_name):
        assert patient_name == "Doe, Jane" and [f[0] for f in files] == ["2026-01-01_Note_1.pdf", "2026-01-02_Note_2.pdf"]
        return {"2026-01-01_Note_1.pdf": {"pages": 2, "samePatient": "Yes", "patientNamePages": [1, 2]},
                "2026-01-02_Note_2.pdf": {"pages": 2, "samePatient": "Yes", "patientNamePages": [1],
                                          "duplicateOf": "2026-01-01_Note_1.pdf", "duplicateReason": "same text",
                                          "match": 100.0, "pageDetail": [
                                              {"page": 1, "duplicateOf": {"file": "2026-01-01_Note_1.pdf", "page": 1, "match": 100.0}}]}}

    monkeypatch.setenv("DOCINTEL_URL", "http://docintel.test")
    monkeypatch.setattr(fhir_client.FhirClient, "download_binary", fake_download)
    monkeypatch.setattr(doc_intel, "analyze", fake_analyze)
    from agent import app as app_module
    base = app_module.get_ehr("cerner").base
    result = {"patient": {"id": "1", "name": "Doe, Jane"}, "window": {"start": None, "end": None}, "observations": [],
              "rows": [{"code": "11506-3", "label": "Progress note", "count": 2, "docs": [
                  {"id": "1", "date": "2026-01-01", "file": "2026-01-01_Note_1.pdf", "binaryUrl": f"{base}/Binary/XR-1"},
                  {"id": "2", "date": "2026-01-02", "file": "2026-01-02_Note_2.pdf", "binaryUrl": f"{base}/Binary/XR-2"}]}]}
    from common.models import Plan
    states = []
    c = app_module.client("cerner")
    buf, _, failed = asyncio.run(build_packet(c, Plan(start="2026-01-01", end="2026-12-31"), result,
                                              on_analysis=lambda s, inv=None: states.append(s)))
    z = zipfile.ZipFile(buf)
    assert "2026-01-01_Note_1.pdf" in z.namelist() and "2026-01-02_Note_2.pdf" not in z.namelist()
    rows = list(csv.DictReader(io.StringIO(z.read("inventory.csv").decode("utf-8-sig"))))
    assert rows[1]["Duplicate Of"] == "2026-01-01_Note_1.pdf" and rows[1]["In Packet"] == "No (duplicate)"
    assert rows[0]["Same Patient"] == "Yes" and rows[0]["Patient Name On Pages"] == "1, 2 of 2"
    assert rows[1]["Duplicate Pages"] == "p1 = 2026-01-01_Note_1.pdf p1 (100%)"
    assert states == ["running", "done"] and failed == 0


def test_packet_without_the_api_still_has_an_inventory(monkeypatch):
    from worker import fhir_client
    from worker.main import build_packet

    async def fake_download(self, url, content_type):
        return b"%PDF-1.4", "application/pdf"

    monkeypatch.delenv("DOCINTEL_URL", raising=False)
    monkeypatch.setattr(fhir_client.FhirClient, "download_binary", fake_download)
    from agent import app as app_module
    from common.models import Plan
    base = app_module.get_ehr("cerner").base
    result = {"patient": {"name": "Doe, Jane"}, "window": {"start": None, "end": None}, "observations": [],
              "rows": [{"code": "11506-3", "label": "Progress note", "docs": [
                  {"id": "1", "file": "n1.pdf", "binaryUrl": f"{base}/Binary/XR-1"}]}]}
    buf, _, _ = asyncio.run(build_packet(app_module.client("cerner"), Plan(start="2026-01-01", end="2026-12-31"), result))
    rows = list(csv.DictReader(io.StringIO(zipfile.ZipFile(buf).read("inventory.csv").decode("utf-8-sig"))))
    assert rows[0]["In Packet"] == "Yes" and "DOCINTEL_URL not set" in rows[0]["Analysis"]


def test_azure_engine_reads_pages_from_document_intelligence(monkeypatch):
    import httpx

    import extract

    monkeypatch.setenv("DOCINTEL_AZURE_ENDPOINT", "https://docintel.test/")
    monkeypatch.setenv("DOCINTEL_AZURE_KEY", "test-key")
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), request.headers.get("Ocp-Apim-Subscription-Key")))
        if request.method == "POST":
            return httpx.Response(202, headers={"Operation-Location": "https://docintel.test/ops/1", "Retry-After": "0"})
        return httpx.Response(200, json={"status": "succeeded", "analyzeResult": {"pages": [
            {"pageNumber": 1, "lines": [{"content": "Patient: Vaughn, John"}]},
            {"pageNumber": 2, "lines": [{"content": "Plan"}, {"content": "follow up"}]}]}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await extract.azure_pages(b"%PDF-1.4", client)

    pages = asyncio.run(go())
    assert [(p.number, p.text, p.source) for p in pages] == [(1, "Patient: Vaughn, John", "azure"),
                                                             (2, "Plan\nfollow up", "azure")]
    assert seen[0][1] == ("https://docintel.test/documentintelligence/documentModels/prebuilt-read:analyze"
                          "?api-version=2024-11-30") and seen[0][2] == "test-key"

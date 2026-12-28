"""The text of each page of a downloaded file.

engine "tesseract": a PDF page's own text layer when it has one (DOCINTEL_TEXT_LAYER, on by default), else
the page is rendered and read by Tesseract. Images are always read by Tesseract.
engine "azure": Azure AI Document Intelligence, prebuilt-read model.
HTML, XML, RTF and plain text are read as text with either engine: they have no pages, so they count as one.
"""
from __future__ import annotations

import asyncio
import html
import io
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass

import httpx

ENGINES = ("tesseract", "azure")
AZURE_API_VERSION = "2024-11-30"
_PDFIUM = threading.Lock()  # pdfium is not thread-safe; Tesseract runs outside the lock


def env(name: str, default: str) -> str:
    return (os.getenv(name) or default).strip()


def default_engine() -> str:
    return env("DOCINTEL_ENGINE", "tesseract").lower()


def tesseract_path() -> str | None:
    configured = env("DOCINTEL_TESSERACT", "tesseract")
    return shutil.which(configured) or (configured if os.path.isfile(configured) else None)


def azure_configured() -> bool:
    return bool(env("DOCINTEL_AZURE_ENDPOINT", "") and env("DOCINTEL_AZURE_KEY", ""))


class ExtractError(Exception):
    pass


@dataclass
class Page:
    number: int
    text: str
    source: str  # text-layer | tesseract | azure | text


def kind(data: bytes, content_type: str = "", name: str = "") -> str:
    """pdf | image | text | other, from the bytes first (FHIR content types are not always right)."""
    head = data[:8]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith((b"\x89PNG", b"\xff\xd8", b"II*\x00", b"MM\x00*", b"GIF8", b"BM")):
        return "image"
    ct = (content_type or "").split(";")[0].strip().lower()
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ct.startswith("text/") or ct in ("application/xml", "application/xhtml+xml", "application/rtf") \
            or ext in ("txt", "html", "htm", "xml", "rtf"):
        return "text"
    return "other"


def plain_text(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    if text.lstrip().startswith("{\\rtf"):
        text = re.sub(r"\{\\\*[^{}]*\}", " ", text)
        text = re.sub(r"\\[a-zA-Z]+-?\d* ?|[{}]", " ", text)
    elif "<" in text and ">" in text:
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return text


# ---- Tesseract

def ocr_png(png: bytes) -> str:
    exe = tesseract_path()
    if not exe:
        raise ExtractError("tesseract is not installed (or set DOCINTEL_TESSERACT to its path)")
    result = subprocess.run([exe, "stdin", "stdout", "-l", env("DOCINTEL_TESSERACT_LANG", "eng"), "--psm", "3"],
                            input=png, capture_output=True, timeout=int(env("DOCINTEL_OCR_TIMEOUT", "180")))
    if result.returncode != 0:
        raise ExtractError("tesseract: " + result.stderr.decode("utf-8", "replace").strip()[:300])
    return result.stdout.decode("utf-8", "replace")


def _png(image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def pdf_pages(data: bytes) -> list[tuple[str, bytes | None]]:
    """Per page: (text layer, PNG to OCR or None when the text layer is used)."""
    import pypdfium2 as pdfium

    use_layer = env("DOCINTEL_TEXT_LAYER", "true").lower() in ("1", "true", "yes")
    min_words = int(env("DOCINTEL_TEXT_LAYER_MIN_WORDS", "20"))
    scale = int(env("DOCINTEL_DPI", "200")) / 72
    out = []
    with _PDFIUM:
        pdf = pdfium.PdfDocument(data)
        try:
            for page in pdf:
                textpage = page.get_textpage()
                layer = textpage.get_text_bounded()
                textpage.close()
                if use_layer and len(layer.split()) >= min_words:
                    out.append((layer, None))
                else:
                    out.append((layer, _png(page.render(scale=scale).to_pil().convert("L"))))
                page.close()
        finally:
            pdf.close()
    return out


def image_pngs(data: bytes) -> list[bytes]:
    from PIL import Image, ImageSequence

    with Image.open(io.BytesIO(data)) as img:
        return [_png(frame.convert("L")) for frame in ImageSequence.Iterator(img)]


async def tesseract_pages(data: bytes, what: str) -> list[Page]:
    if what == "pdf":
        parts = await asyncio.to_thread(pdf_pages, data)
    else:
        parts = [(None, png) for png in await asyncio.to_thread(image_pngs, data)]

    async def one(n: int, layer: str | None, png: bytes | None) -> Page:
        if png is None:
            return Page(n, layer or "", "text-layer")
        return Page(n, await asyncio.to_thread(ocr_png, png), "tesseract")

    return list(await asyncio.gather(*(one(i + 1, layer, png) for i, (layer, png) in enumerate(parts))))


# ---- Azure AI Document Intelligence

async def azure_pages(data: bytes, client: httpx.AsyncClient | None = None) -> list[Page]:
    endpoint, key = env("DOCINTEL_AZURE_ENDPOINT", "").rstrip("/"), env("DOCINTEL_AZURE_KEY", "")
    if not (endpoint and key):
        raise ExtractError("engine azure needs DOCINTEL_AZURE_ENDPOINT and DOCINTEL_AZURE_KEY")
    model = env("DOCINTEL_AZURE_MODEL", "prebuilt-read")
    url = f"{endpoint}/documentintelligence/documentModels/{model}:analyze?api-version={AZURE_API_VERSION}"
    headers = {"Ocp-Apim-Subscription-Key": key}
    own = client is None
    client = client or httpx.AsyncClient(timeout=float(env("DOCINTEL_AZURE_TIMEOUT", "120")))
    try:
        r = await client.post(url, content=data, headers={**headers, "Content-Type": "application/octet-stream"})
        if r.status_code != 202:
            raise ExtractError(f"Document Intelligence {r.status_code}: {r.text[:300]}")
        poll = r.headers["Operation-Location"]
        deadline = asyncio.get_running_loop().time() + float(env("DOCINTEL_AZURE_TIMEOUT", "120"))
        while True:
            await asyncio.sleep(float(r.headers.get("Retry-After", "1")))
            r = await client.get(poll, headers=headers)
            body = r.json()
            status = body.get("status")
            if status == "succeeded":
                break
            if status == "failed" or r.status_code >= 400:
                raise ExtractError(f"Document Intelligence failed: {str(body.get('error') or body)[:300]}")
            if asyncio.get_running_loop().time() > deadline:
                raise ExtractError("Document Intelligence did not finish in time")
    finally:
        if own:
            await client.aclose()
    pages = body.get("analyzeResult", {}).get("pages", [])
    return [Page(p.get("pageNumber", i + 1), "\n".join(line.get("content", "") for line in p.get("lines", [])), "azure")
            for i, p in enumerate(pages)]


async def read_pages(data: bytes, content_type: str, name: str, engine: str) -> list[Page]:
    what = kind(data, content_type, name)
    if what == "text":
        return [Page(1, plain_text(data), "text")]
    if what == "other":
        raise ExtractError(f"cannot read {content_type or 'this file type'}")
    if engine == "azure":
        return await azure_pages(data)
    return await tesseract_pages(data, what)

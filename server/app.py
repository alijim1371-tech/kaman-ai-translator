import os
import uuid
import json
import time
import threading
import traceback
import zipfile
import html
from pathlib import Path
from io import BytesIO

os.environ.setdefault("HOME", "/data")
os.environ.setdefault("XDG_CONFIG_HOME", "/data/.config")
Path("/data/uploads").mkdir(parents=True, exist_ok=True)
Path("/data/exports").mkdir(parents=True, exist_ok=True)

import pymupdf
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_PARAGRAPH_ALIGNMENT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_RIGHT, TA_LEFT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from xml.sax.saxutils import escape

import kaman_core as core
from translation_providers import TranslationProvider, ProviderError, test_provider

app = FastAPI(title="Kaman Book Translation Engine", version="1.0.0")
LOCK = threading.RLock()
JOBS = {}

def public_job(j):
    return {
        "id": j["id"], "job_id": j["id"], "status": j["status"], "progress": j.get("progress", 0),
        "total_pages": j.get("total_pages", 0), "completed_pages": j.get("completed_pages", 0),
        "translated_pages": j.get("completed_pages", 0), "reviewed_pages": 0,
        "current_page": min(j.get("total_pages", 0), j.get("completed_pages", 0) + 1) if j.get("status") == "processing" else None,
        "message": j.get("message", ""), "error": j.get("error"),
        "direction": j.get("direction"), "source_name": j.get("source_name"),
        "available_exports": ["docx", "epub", "pdf"] if j["status"] == "completed" else [],
        "started_at": j.get("started_at"), "updated_at": j.get("updated_at"),
        "elapsed_seconds": round(max(0, time.time() - j["started_at"])) if j.get("started_at") else 0,
        "estimated_remaining_seconds": (round(j.get("average_page_seconds", 0) * max(0, j.get("total_pages", 0) - j.get("completed_pages", 0))) if j.get("average_page_seconds") and j.get("status") in ("processing", "queued", "paused") else (0 if j.get("status") == "completed" else None))
    }

def translate_direct_page(provider, page_obj, direction, rich_context, source_path, should_continue):
    """Translate a text-only page through a dedicated MT API.

    OCR/image-bearing pages are rejected explicitly rather than silently
    dropping text embedded in figures or scans.
    """
    if should_continue and not should_continue():
        raise core.CancelledError()
    extraction = core.extract_page_structured(page_obj, source_path=source_path)
    if extraction.get("has_image"):
        raise ProviderError(
            "This page contains images or scanned content. DeepL, Google Cloud Translation, "
            "and Azure Translator handle text only here; use an AI/OCR provider for this page."
        )
    source_text = (extraction.get("text") or "").strip()
    if not source_text:
        return "", "", None
    source_lang, target_lang = direction.split("2", 1)
    context = (rich_context or "")[:5000]
    translated = provider.translate(source_text, source_lang, target_lang, context=context)
    if should_continue and not should_continue():
        raise core.CancelledError()
    return translated, translated[-1200:], source_text


def worker(job_id):
    with LOCK:
        j = JOBS[job_id]
        if j.get("worker_active"):
            return
        j["worker_active"] = True
        j["status"] = "processing"
        j.setdefault("started_at", time.time())
        j["updated_at"] = time.time()
    doc = None
    try:
        doc = pymupdf.open(j["source_path"])
        total = int(doc.page_count)
        j["total_pages"] = total
        cfg = dict(core.CONFIG_DEFAULTS)
        cfg.update({
            "provider": j["provider"], "api_key": j["api_key"],
            "base_url": j.get("base_url", ""), "model": j.get("model", ""),
            "temperature": float(j.get("temperature", 0.1)),
            "quality_mode": j.get("quality_mode", "max"),
            "structure_auto": True, "structure_ai": False,
        })
        if j["provider"] == "anthropic" and j.get("base_url"):
            cfg["anthropic_base_mode"] = "custom"
        store = core.JobStore(j["source_path"]).load()
        store.switch_direction(j["direction"])
        structure = store.structure
        if not structure:
            structure = core.analyze_structure(doc)
            store.structure = structure
            store.save()
        book_context = core.build_book_context(doc=doc, source_path=j["source_path"], structure=structure)
        rich_context = json.dumps(book_context, ensure_ascii=False)
        direct_provider = None
        if j["provider"] in ("deepl", "google", "azure"):
            direct_provider = TranslationProvider(
                j["provider"], j["api_key"], j.get("azure_region", ""),
                j.get("provider_endpoint", "")
            )
            engine = None
        else:
            engine = core.make_engine(cfg, proxy_url="")
        j["total_pages"] = total
        j["completed_pages"] = store.count()
        for page_no in range(total):
            while j["paused"] and not j["cancelled"]:
                j["status"] = "paused"
                time.sleep(0.35)
            if j["cancelled"]:
                j["status"] = "cancelled"
                break
            if store.get(page_no) is not None:
                continue
            j["status"] = "processing"
            page = doc.load_page(page_no)
            page_started = time.time()
            def keep_running():
                return not j["cancelled"] and not j["paused"]
            try:
                if direct_provider:
                    translated, new_tail, source = translate_direct_page(
                        direct_provider, page, j["direction"], rich_context,
                        j["source_path"], keep_running
                    )
                else:
                    translated, new_tail, source = core.translate_page(
                        engine, page, cfg, j["direction"],
                        context_tail=store.context_tail,
                        structure_block=None,
                        should_continue=keep_running,
                        source_path=j["source_path"],
                        rich_context=rich_context
                    )
            except core.CancelledError:
                if j["cancelled"]:
                    j["status"] = "cancelled"
                    break
                while j["paused"] and not j["cancelled"]:
                    j["status"] = "paused"
                    time.sleep(0.35)
                if j["cancelled"]:
                    j["status"] = "cancelled"
                    break
                if direct_provider:
                    translated, new_tail, source = translate_direct_page(
                        direct_provider, page, j["direction"], rich_context,
                        j["source_path"], keep_running
                    )
                else:
                    translated, new_tail, source = core.translate_page(
                        engine, page, cfg, j["direction"],
                        context_tail=store.context_tail,
                        should_continue=keep_running,
                        source_path=j["source_path"], rich_context=rich_context
                    )
            store.set(page_no, translated or "")
            store.context_tail = new_tail or store.context_tail
            store.save()
            j["completed_pages"] = store.count()
            page_duration = max(0.1, time.time() - page_started)
            previous_samples = j.get("timed_pages", 0)
            previous_average = j.get("average_page_seconds", 0.0)
            j["average_page_seconds"] = ((previous_average * previous_samples) + page_duration) / (previous_samples + 1)
            j["timed_pages"] = previous_samples + 1
            j["updated_at"] = time.time()
            j["progress"] = round(100 * j["completed_pages"] / max(1, total), 1)
        if j["status"] not in ("cancelled",):
            j["status"] = "completed" if store.count() >= total else ("paused" if j["paused"] else "failed")
        j["message"] = f'{j["completed_pages"]} / {total} pages translated'
    except Exception as exc:
        j["status"] = "failed"
        j["error"] = str(exc)[:1200]
        j["message"] = "Translation stopped. Completed pages remain saved and can be resumed."
        j["traceback"] = traceback.format_exc()[-5000:]
    finally:
        if doc is not None:
            doc.close()
        j["api_key"] = ""
        j["finished_at"] = time.time()
        j["updated_at"] = j["finished_at"]
        with LOCK:
            j["worker_active"] = False

@app.get("/api/kaman/providers")
def list_translation_providers():
    return {
        "providers": [
            {"id": "gemini", "name": "Google Gemini", "kind": "ai", "supports_images": True},
            {"id": "openai", "name": "OpenAI-compatible", "kind": "ai", "supports_images": True},
            {"id": "anthropic", "name": "Anthropic Claude", "kind": "ai", "supports_images": True},
            {"id": "deepl", "name": "DeepL", "kind": "machine_translation", "supports_images": False},
            {"id": "google", "name": "Google Cloud Translation", "kind": "machine_translation", "supports_images": False},
            {"id": "azure", "name": "Microsoft Azure Translator", "kind": "machine_translation", "supports_images": False}
        ]
    }


@app.post("/api/kaman/providers/test")
def test_translation_provider(
    provider: str = Form(...),
    api_key: str = Form(...),
    azure_region: str = Form(""),
    provider_endpoint: str = Form("")
):
    if provider not in ("deepl", "google", "azure"):
        raise HTTPException(400, "Only dedicated translation APIs can be tested here")
    try:
        return test_provider(provider, api_key, azure_region, provider_endpoint)
    except ProviderError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/healthz")
@app.get("/api/kaman/healthz")
def health():
    return {"ok": True, "service": "kaman-book-translation-engine", "engine": core.APP_VERSION}

@app.post("/api/kaman/jobs")
async def create_job(
    file: UploadFile = File(...),
    direction: str = Form("en2fa"),
    provider: str = Form("gemini"),
    api_key: str = Form(""),
    model: str = Form(""),
    base_url: str = Form(""),
    temperature: float = Form(0.1),
    quality_mode: str = Form("max"),
    azure_region: str = Form(""),
    provider_endpoint: str = Form("")
):
    if direction not in core.DIRECTIONS:
        raise HTTPException(400, "Unsupported translation direction")
    if provider not in ("gemini", "openai", "anthropic", "deepl", "google", "azure"):
        raise HTTPException(400, "Unsupported provider")
    if provider in ("gemini", "anthropic", "deepl", "google", "azure") and not api_key.strip():
        raise HTTPException(400, "An API key is required for this provider")
    if provider == "azure" and not azure_region.strip():
        raise HTTPException(400, "Azure Translator requires the resource region")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".pdf", ".epub"):
        raise HTTPException(415, "Upload a PDF or EPUB file")
    job_id = uuid.uuid4().hex
    source_path = f"/data/uploads/{job_id}{suffix}"
    size = 0
    try:
        with open(source_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 250 * 1024 * 1024:
                    raise HTTPException(413, "Maximum upload size is 250 MB")
                out.write(chunk)
        with pymupdf.open(source_path) as check:
            pages = int(check.page_count)
            if pages < 1:
                raise HTTPException(400, "The uploaded book has no readable pages")
    except Exception:
        try: os.remove(source_path)
        except OSError: pass
        raise
    job = {
        "id": job_id, "status": "queued", "progress": 0, "total_pages": pages,
        "completed_pages": 0, "message": "Queued", "error": None,
        "direction": direction, "provider": provider, "api_key": api_key,
        "model": model.strip(), "base_url": base_url.strip(),
        "azure_region": azure_region.strip(), "provider_endpoint": provider_endpoint.strip(),
        "temperature": max(0.0, min(1.0, temperature)),
        "quality_mode": quality_mode if quality_mode in ("max", "fast") else "max",
        "source_path": source_path, "source_name": Path(file.filename or "book").name,
        "paused": False, "cancelled": False, "started_at": None,
        "updated_at": time.time(), "average_page_seconds": 0.0, "timed_pages": 0
    }
    with LOCK: JOBS[job_id] = job
    threading.Thread(target=worker, args=(job_id,), daemon=True).start()
    return public_job(job)

@app.get("/api/kaman/jobs/{job_id}")
def get_job(job_id: str):
    with LOCK:
        j = JOBS.get(job_id)
    if not j: raise HTTPException(404, "Job not found on this running instance")
    return public_job(j)

@app.post("/api/kaman/jobs/{job_id}/pause")
def pause_job(job_id: str):
    with LOCK:
        j = JOBS.get(job_id)
        if not j: raise HTTPException(404, "Job not found")
        j["paused"] = True
        if j["status"] == "queued": j["status"] = "paused"
        return public_job(j)

@app.post("/api/kaman/jobs/{job_id}/resume")
async def resume_job(
    job_id: str,
    provider: str = Form("gemini"),
    api_key: str = Form(""),
    model: str = Form(""),
    base_url: str = Form(""),
    direction: str = Form("en2fa"),
    quality_mode: str = Form("max"),
    azure_region: str = Form(""),
    provider_endpoint: str = Form("")
):
    with LOCK:
        j = JOBS.get(job_id)
        if not j: raise HTTPException(404, "Job not found")
        if not api_key.strip():
            raise HTTPException(400, "An API key is required to resume translation")
        if provider not in ("gemini", "openai", "anthropic", "deepl", "google", "azure"):
            raise HTTPException(400, "Unsupported provider")
        if provider == "azure" and not azure_region.strip():
            raise HTTPException(400, "Azure Translator requires the resource region")
        j["provider"] = provider
        j["api_key"] = api_key.strip()
        j["model"] = model.strip()
        j["base_url"] = base_url.strip()
        j["azure_region"] = azure_region.strip()
        j["provider_endpoint"] = provider_endpoint.strip()
        j["direction"] = direction if direction in core.DIRECTIONS else j["direction"]
        j["quality_mode"] = quality_mode if quality_mode in ("max", "fast") else "max"
        if j["status"] == "failed":
            j["error"] = None
        j["paused"] = False
        j["cancelled"] = False
        if j["status"] in ("failed", "cancelled"):
            threading.Thread(target=worker, args=(job_id,), daemon=True).start()
        return public_job(j)

@app.post("/api/kaman/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    with LOCK:
        j = JOBS.get(job_id)
        if not j: raise HTTPException(404, "Job not found")
        j["cancelled"] = True
        j["paused"] = False
        return public_job(j)

def translated_pages(j):
    store = core.JobStore(j["source_path"]).load()
    store.switch_direction(j["direction"])
    return [(n, store.get(n) or "") for n in store.ordered_pages()]

def rtl_direction(direction):
    return core.DIRECTIONS[direction].get("rtl", True)

def make_docx(j, path):
    doc = Document()
    section = doc.sections[0]
    section.top_margin = section.bottom_margin = Pt(48)
    doc.add_heading(Path(j["source_name"]).stem, 0)
    rtl = rtl_direction(j["direction"])
    for n, content in translated_pages(j):
        p = doc.add_paragraph()
        p.alignment = WD_PARAGRAPH_ALIGNMENT.RIGHT if rtl else WD_PARAGRAPH_ALIGNMENT.LEFT
        p.add_run(f"صفحه {n+1}" if rtl else f"Page {n+1}").bold = True
        for block in (content or "").split("\n\n"):
            p = doc.add_paragraph(block)
            p.alignment = WD_PARAGRAPH_ALIGNMENT.RIGHT if rtl else WD_PARAGRAPH_ALIGNMENT.LEFT
            p.paragraph_format.space_after = Pt(8)
    doc.save(path)

def make_pdf(j, path):
    font_path = "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf"
    bold_path = "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf"
    if os.path.exists(font_path):
        pdfmetrics.registerFont(TTFont("KamanNoto", font_path))
        font = "KamanNoto"
    else:
        font = "Helvetica"
    styles = getSampleStyleSheet()
    style = ParagraphStyle("KamanBody", parent=styles["BodyText"], fontName=font,
        fontSize=11, leading=19, alignment=TA_RIGHT if rtl_direction(j["direction"]) else TA_LEFT,
        wordWrap="RTL" if rtl_direction(j["direction"]) else None, spaceAfter=8)
    story = [Paragraph(escape(Path(j["source_name"]).stem), style), Spacer(1, 12)]
    for n, content in translated_pages(j):
        story.append(Paragraph(escape(f"صفحه {n+1}"), style))
        for block in (content or "").split("\n\n"):
            story.append(Paragraph(escape(block).replace("\n", "<br/>") or " ", style))
    SimpleDocTemplate(path, pagesize=A4, rightMargin=48, leftMargin=48, topMargin=48, bottomMargin=48).build(story)

def make_epub(j, path):
    rtl = rtl_direction(j["direction"])
    lang = j["direction"].split("2")[-1]
    title = html.escape(Path(j["source_name"]).stem)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>']
        spine = []
        pages = translated_pages(j)
        for idx, (n, content) in enumerate(pages):
            name = f"page{n+1}.xhtml"
            manifest.append(f'<item id="p{n+1}" href="{name}" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="p{n+1}"/>')
            body = "".join(f"<p>{html.escape(p).replace(chr(10), '<br/>')}</p>" for p in (content or "").split("\n\n"))
            xhtml = f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}" dir="{"rtl" if rtl else "ltr"}"><head><title>{title} — {n+1}</title><meta charset="utf-8"/></head><body><h1>{title}</h1>{body}</body></html>'
            z.writestr("OEBPS/" + name, xhtml)
        nav_items = "".join('<li><a href="page' + str(n + 1) + '.xhtml">Page ' + str(n + 1) + '</a></li>' for n, _ in pages)
        nav_xhtml = f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Contents</title></head><body><nav epub:type="toc"><h1>{title}</h1><ol>{nav_items}</ol></nav></body></html>'
        z.writestr("OEBPS/nav.xhtml", nav_xhtml)
        z.writestr("OEBPS/content.opf", f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="bookid">urn:uuid:{j["id"]}</dc:identifier><dc:title>{title}</dc:title><dc:language>{lang}</dc:language></metadata><manifest>{"".join(manifest)}</manifest><spine>{"".join(spine)}</spine></package>')

@app.get("/api/kaman/jobs/{job_id}/export")
def export_job(job_id: str, format: str):
    with LOCK: j = JOBS.get(job_id)
    if not j: raise HTTPException(404, "Job not found")
    if j["status"] != "completed": raise HTTPException(409, "Translation is not complete")
    fmt = format.lower()
    if fmt not in ("docx", "epub", "pdf"): raise HTTPException(400, "Format must be docx, epub, or pdf")
    out = f'/data/exports/{job_id}.{fmt}'
    try:
        {"docx": make_docx, "epub": make_epub, "pdf": make_pdf}[fmt](j, out)
    except Exception as exc:
        raise HTTPException(500, f"Export failed: {str(exc)[:500]}")
    return FileResponse(out, filename=f'{Path(j["source_name"]).stem}-translated.{fmt}')

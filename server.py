from __future__ import annotations

import asyncio
import copy
import csv
import html as html_lib
import io
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from urllib.request import urlopen

import fitz
import markdown
from bs4 import BeautifulSoup
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Inches
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile as FormFile
from starlette.concurrency import run_in_threadpool
from openpyxl import Workbook, load_workbook
from PIL import Image
from pdf2docx import Converter as PDFToDOCXConverter
from pillow_heif import register_heif_opener
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.util import Inches as PptxInches
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak, Table, TableStyle

register_heif_opener()

ROOT = Path(__file__).resolve().parent
ON_VERCEL = bool(os.environ.get("VERCEL"))
# Vercel Functions reject request and response bodies over 4.5 MB; leave room for multipart overhead.
# Bigger files go through Vercel Blob (see /api JSON requests and api/blob-upload.mjs).
# Container hosts default to 200 MB; override with MAZEDOCS_MAX_UPLOAD_MB.
MAX_FILE_BYTES = int(os.environ.get("MAZEDOCS_MAX_UPLOAD_MB", "200")) * 1024 * 1024
MAX_UPLOAD_BYTES = 4 * 1024 * 1024 if ON_VERCEL else MAX_FILE_BYTES
MAX_RESPONSE_BYTES = 4 * 1024 * 1024 + 400 * 1024 if ON_VERCEL else None


def blob_host() -> str | None:
    """Public hostname of this project's Blob store, from its read-write token."""
    try:
        from vercel.blob._internal.credentials import store_from_read_write_token

        store_id = store_from_read_write_token(os.environ["BLOB_READ_WRITE_TOKEN"])
    except Exception:
        return None

    return f"{store_id.lower()}.public.blob.vercel-storage.com"


# On Vercel the Python packages fill most of /tmp (about 116 MB left), so Blob jobs keep
# the upload and the result in memory (memfd) and link them into the work folder.
IN_MEMORY_FILES = hasattr(os, "memfd_create") and os.path.isdir("/proc/self/fd")
_memory_files: dict[str, list[int]] = {}

# One big (Blob) job per instance at a time: each can hold ~400 MB in memory.
BIG_JOBS = asyncio.Semaphore(1)


def blob_limit() -> int:
    """Largest Blob upload this instance accepts (0 = no Blob, post files directly)."""
    return MAX_FILE_BYTES if ON_VERCEL and blob_host() and IN_MEMORY_FILES else 0


def memory_link(path: Path) -> int:
    """Make `path` a link to a new in-memory file; returns its descriptor."""
    fd = os.memfd_create(path.name)
    _memory_files.setdefault(str(path.parent), []).append(fd)
    path.symlink_to(f"/proc/{os.getpid()}/fd/{fd}")
    return fd


def release_memory_files(workdir: Path) -> None:
    for fd in _memory_files.pop(str(workdir), []):
        os.close(fd)


def own_blob_url(url: str, folder: str) -> bool:
    """Only touch files in this project's store and folder (no fetching arbitrary URLs)."""
    host = blob_host()
    parsed = urlparse(url)

    return bool(
        host
        and parsed.scheme == "https"
        and parsed.hostname == host
        and parsed.path.startswith(f"/{folder}/")
        and ".." not in parsed.path
    )

app = FastAPI(
    title="MazeDocs V2 API",
    description="Student-focused document conversion API.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    # Same-origin by default; a page on another host must be listed here.
    allow_origins=[o.strip() for o in os.environ.get("MAZEDOCS_ALLOWED_ORIGINS", "").split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # Lets the page read the download name when the converter runs on another origin.
    expose_headers=["Content-Disposition", "X-MazeDocs-Result"],
)


ROUTES: dict[str, list[dict[str, Any]]] = {
    "pdf": [
        {"target": "docx", "description": "Editable Word document reconstructed from the PDF with text, images, tables, and layout preserved as closely as possible."},
        {"target": "pptx", "description": "One visually faithful PDF page per PowerPoint slide."},
        {"target": "txt", "description": "Plain text extracted from every PDF page."},
        {"target": "png", "description": "PNG page images packaged as a ZIP file."},
        {"target": "jpg", "description": "JPEG page images packaged as a ZIP file."},
    ],
    "docx": [
        {"target": "pdf", "description": "PDF output. Uses LibreOffice when available, with a basic fallback."},
        {"target": "txt", "description": "Plain text from the Word document."},
        {"target": "html", "description": "Simple HTML reconstructed from Word paragraphs and tables."},
    ],
    "doc": [
        {"target": "docx", "description": "Upgrade legacy Word .doc to modern .docx.", "requires_libreoffice": True},
        {"target": "pdf", "description": "Convert legacy Word .doc to PDF.", "requires_libreoffice": True},
        {"target": "txt", "description": "Extract text from legacy Word .doc.", "requires_libreoffice": True},
    ],
    "pptx": [
        {"target": "docx", "description": "Word handout with slide headings, text, tables, and available images."},
        {"target": "pdf", "description": "PDF slides. Full visual fidelity uses LibreOffice; portable mode exports a text-first PDF."},
        {"target": "txt", "description": "Plain text extracted slide by slide."},
    ],
    "ppt": [
        {"target": "docx", "description": "Convert legacy PowerPoint to a Word handout.", "requires_libreoffice": True},
        {"target": "pdf", "description": "Convert legacy PowerPoint directly to PDF.", "requires_libreoffice": True},
        {"target": "txt", "description": "Extract slide text from legacy PowerPoint.", "requires_libreoffice": True},
    ],
    "xlsx": [
        {"target": "csv", "description": "CSV export. Multi-sheet workbooks are returned as a ZIP."},
        {"target": "json", "description": "Workbook data grouped by worksheet in JSON."},
        {"target": "pdf", "description": "Spreadsheet PDF. Uses LibreOffice when available, with a basic fallback."},
    ],
    "xls": [
        {"target": "xlsx", "description": "Upgrade legacy Excel .xls to .xlsx.", "requires_libreoffice": True},
        {"target": "csv", "description": "Export legacy Excel data to CSV.", "requires_libreoffice": True},
        {"target": "json", "description": "Export legacy Excel data to JSON.", "requires_libreoffice": True},
        {"target": "pdf", "description": "Convert legacy Excel workbook to PDF.", "requires_libreoffice": True},
    ],
    "csv": [
        {"target": "xlsx", "description": "Turn CSV rows into an Excel workbook."},
        {"target": "json", "description": "Convert CSV rows into JSON objects."},
    ],
    "json": [
        {"target": "csv", "description": "Flatten common JSON records into a CSV table."},
        {"target": "xlsx", "description": "Turn common JSON records into an Excel workbook."},
    ],
    "txt": [
        {"target": "docx", "description": "Put plain text into a Word document."},
        {"target": "pdf", "description": "Turn plain text into a clean printable PDF."},
    ],
    "md": [
        {"target": "html", "description": "Render Markdown as HTML."},
        {"target": "docx", "description": "Turn Markdown content into a simple Word document."},
        {"target": "pdf", "description": "Turn Markdown text into a printable PDF."},
    ],
    "html": [
        {"target": "txt", "description": "Strip HTML into plain readable text."},
        {"target": "docx", "description": "Convert headings, paragraphs, and lists into Word."},
        {"target": "pdf", "description": "Create a basic printable PDF from page text."},
    ],
    "htm": [
        {"target": "txt", "description": "Strip HTML into plain readable text."},
        {"target": "docx", "description": "Convert headings, paragraphs, and lists into Word."},
        {"target": "pdf", "description": "Create a basic printable PDF from page text."},
    ],
    "jpg": [
        {"target": "png", "description": "Convert JPEG to PNG."},
        {"target": "webp", "description": "Convert JPEG to WEBP."},
        {"target": "pdf", "description": "Place the image into a PDF page."},
    ],
    "jpeg": [
        {"target": "png", "description": "Convert JPEG to PNG."},
        {"target": "webp", "description": "Convert JPEG to WEBP."},
        {"target": "pdf", "description": "Place the image into a PDF page."},
    ],
    "png": [
        {"target": "jpg", "description": "Convert PNG to JPEG on a white background."},
        {"target": "webp", "description": "Convert PNG to WEBP."},
        {"target": "pdf", "description": "Place the image into a PDF page."},
    ],
    "webp": [
        {"target": "jpg", "description": "Convert WEBP to JPEG."},
        {"target": "png", "description": "Convert WEBP to PNG."},
        {"target": "pdf", "description": "Place the image into a PDF page."},
    ],
    "heic": [
        {"target": "jpg", "description": "Convert HEIC phone photo to JPEG."},
        {"target": "png", "description": "Convert HEIC phone photo to PNG."},
        {"target": "pdf", "description": "Place the HEIC image into a PDF page."},
    ],
}


def find_libreoffice() -> str | None:
    candidates = [
        shutil.which("libreoffice"),
        shutil.which("soffice"),
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]

    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)

    return None


def source_extension(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def safe_stem(filename: str) -> str:
    stem = Path(filename).stem.strip() or "mazedocs-file"
    bad = '<>:"/\\|?*'
    return "".join("-" if char in bad else char for char in stem)[:100]


def mime_for(path: Path) -> str:
    mapping = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".csv": "text/csv; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".zip": "application/zip",
    }
    return mapping.get(path.suffix.lower(), "application/octet-stream")


def response_for(
    path: Path,
    download_name: str | None = None,
    cleanup: BackgroundTask | None = None,
) -> Response:
    if not path.exists():
        raise RuntimeError("The converter did not produce an output file.")

    name = download_name or path.name

    # Streamed from disk so a 500 MB result never sits in memory.
    return FileResponse(
        path,
        media_type=mime_for(path),
        background=cleanup,
        headers={
            # ASCII fallback plus RFC 5987 form, so names like "Résumé.pdf" don't break the header.
            "Content-Disposition": (
                f'attachment; filename="{name.encode("ascii", "ignore").decode() or "mazedocs-file"}"; '
                f"filename*=UTF-8''{quote(name)}"
            ),
            "Cache-Control": "no-store",
        },
    )


def libreoffice_convert(input_path: Path, target: str, workdir: Path) -> Path:
    executable = find_libreoffice()
    if not executable:
        raise RuntimeError(
            "This conversion route requires LibreOffice. Install LibreOffice locally or deploy the provided Dockerfile for the full MazeDocs V2 engine."
        )

    output_dir = workdir / "libreoffice-output"
    output_dir.mkdir(parents=True, exist_ok=True)

    command = [
        executable,
        "--headless",
        "--convert-to",
        target,
        "--outdir",
        str(output_dir),
        str(input_path),
    ]

    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=120,
    )

    if completed.returncode != 0:
        raise RuntimeError(
            completed.stderr.strip()
            or completed.stdout.strip()
            or "LibreOffice conversion failed."
        )

    candidates = list(output_dir.glob(f"{input_path.stem}.*"))
    matching = [path for path in candidates if path.suffix.lower() == f".{target.lower()}"]

    if matching:
        return matching[0]

    if candidates:
        return candidates[0]

    raise RuntimeError("LibreOffice finished without creating an output file.")


def pdf_to_txt(input_path: Path, output_path: Path) -> None:
    document = fitz.open(input_path)
    parts = []

    for index, page in enumerate(document, start=1):
        text = page.get_text("text").strip()
        parts.append(f"--- PAGE {index} ---\n\n{text}")

    output_path.write_text("\n\n".join(parts), encoding="utf-8")


# pPr children that must follow w:shd (OOXML schema order).
AFTER_SHADING = (
    "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
    "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd",
    "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents",
    "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment",
    "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr",
    "w:sectPr", "w:pPrChange",
)


def make_docx_editable(docx_path: Path) -> None:
    """
    pdf2docx keeps layout by wrapping loose text in borderless tables (callout
    boxes, stacked blocks). Unwrap single-column tables into plain paragraphs,
    keeping each cell's background colour. Tables with
    several columns stay tables: they hold real data, or fixed-height footers
    that would spill onto a new page as paragraphs.
    """
    document = Document(str(docx_path))
    for table in list(document.element.body.iter(qn("w:tbl"))):
        rows = [row.findall(qn("w:tc")) for row in table.findall(qn("w:tr"))]
        if not rows or max(map(len, rows)) > 1:
            continue
        content = []
        for row in rows:
            for cell in row:
                shading = cell.find(f"{qn('w:tcPr')}/{qn('w:shd')}")
                for child in cell:
                    if child.tag == qn("w:tcPr"):
                        continue
                    if child.tag == qn("w:p") and shading is not None:
                        properties = child.get_or_add_pPr()
                        if properties.find(qn("w:shd")) is None:
                            properties.insert_element_before(copy.deepcopy(shading), *AFTER_SHADING)
                    content.append(child)
        parent = table.getparent()
        position = parent.index(table)
        parent.remove(table)
        for offset, element in enumerate(content):
            parent.insert(position + offset, element)
    document.save(str(docx_path))


def pdf_to_docx(input_path: Path, output_path: Path) -> None:
    """
    Reconstruct a PDF as an editable Word document.

    pdf2docx reads PDF geometry, text spans, images, tables, and page
    structure, then rebuilds them as Word elements. This gives much
    better editability and layout preservation than simply extracting
    text into paragraphs.

    Note: PDF and DOCX use fundamentally different layout models, so no
    converter can guarantee pixel-perfect results for every complex PDF.
    """

    converter = None

    try:
        # Fail clearly for PDFs with no pages instead of producing a
        # misleading empty Word document.
        with fitz.open(input_path) as source_pdf:
            if len(source_pdf) == 0:
                raise RuntimeError("The PDF contains no pages.")

        converter = PDFToDOCXConverter(
            str(input_path)
        )

        converter.convert(
            str(output_path)
        )
        make_docx_editable(output_path)

    except RuntimeError:
        raise

    except Exception as error:
        raise RuntimeError(
            f"PDF to Word conversion failed: {error}"
        ) from error

    finally:
        if converter is not None:
            try:
                converter.close()
            except Exception:
                pass

    if (
        not output_path.exists()
        or
        output_path.stat().st_size == 0
    ):
        raise RuntimeError(
            "PDF to Word conversion did not create a valid DOCX file."
        )


def pdf_to_pptx(input_path: Path, output_path: Path, workdir: Path) -> None:
    source = fitz.open(input_path)
    presentation = Presentation()

    first_rect = source[0].rect if len(source) else fitz.Rect(0, 0, 595, 842)
    ratio = first_rect.width / first_rect.height if first_rect.height else 0.707

    presentation.slide_width = PptxInches(10)
    presentation.slide_height = PptxInches(10 / ratio)

    blank_layout = presentation.slide_layouts[6]

    for index, page in enumerate(source, start=1):
        pixmap = page.get_pixmap(matrix=fitz.Matrix(1.7, 1.7), alpha=False)
        image_path = workdir / f"page-{index:03d}.png"
        pixmap.save(image_path)

        slide = presentation.slides.add_slide(blank_layout)
        slide.shapes.add_picture(
            str(image_path),
            0,
            0,
            width=presentation.slide_width,
            height=presentation.slide_height,
        )

    presentation.save(output_path)


def pdf_to_image_zip(input_path: Path, output_path: Path, image_format: str, workdir: Path) -> None:
    source = fitz.open(input_path)
    image_paths: list[Path] = []

    for index, page in enumerate(source, start=1):
        pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
        path = workdir / f"page-{index:03d}.{image_format}"

        if image_format == "png":
            pixmap.save(path)
        else:
            png_bytes = pixmap.tobytes("png")
            with Image.open(io.BytesIO(png_bytes)) as image:
                image.convert("RGB").save(path, format="JPEG", quality=90, optimize=True)

        image_paths.append(path)

    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in image_paths:
            archive.write(path, arcname=path.name)


def docx_to_txt(input_path: Path, output_path: Path) -> None:
    document = Document(input_path)
    parts = [paragraph.text for paragraph in document.paragraphs]

    for table in document.tables:
        parts.append("")
        for row in table.rows:
            parts.append("\t".join(cell.text for cell in row.cells))

    output_path.write_text("\n".join(parts), encoding="utf-8")


def docx_to_html(input_path: Path, output_path: Path) -> None:
    document = Document(input_path)
    pieces = ["<!doctype html><html><head><meta charset='utf-8'><title>MazeDocs Export</title></head><body>"]

    for paragraph in document.paragraphs:
        text = html_lib.escape(paragraph.text)
        style_name = (paragraph.style.name or "").lower()

        if not text.strip():
            continue

        if style_name.startswith("heading"):
            level = 2
            try:
                level = max(1, min(6, int(style_name.split()[-1])))
            except Exception:
                pass
            pieces.append(f"<h{level}>{text}</h{level}>")
        else:
            pieces.append(f"<p>{text}</p>")

    for table in document.tables:
        pieces.append("<table border='1' cellspacing='0' cellpadding='6'>")
        for row in table.rows:
            pieces.append("<tr>" + "".join(f"<td>{html_lib.escape(cell.text)}</td>" for cell in row.cells) + "</tr>")
        pieces.append("</table>")

    pieces.append("</body></html>")
    output_path.write_text("\n".join(pieces), encoding="utf-8")


def pptx_text_lines(input_path: Path) -> list[str]:
    presentation = Presentation(input_path)
    output: list[str] = []

    for slide_number, slide in enumerate(presentation.slides, start=1):
        output.append(f"--- SLIDE {slide_number} ---")

        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                text = shape.text.strip()
                if text:
                    output.append(text)

            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    output.append("\t".join(cell.text for cell in row.cells))

        output.append("")

    return output


def pptx_to_txt(input_path: Path, output_path: Path) -> None:
    output_path.write_text("\n".join(pptx_text_lines(input_path)), encoding="utf-8")


def pptx_to_docx(input_path: Path, output_path: Path) -> None:
    presentation = Presentation(input_path)
    document = Document()
    document.add_heading(input_path.stem, level=0)

    for slide_number, slide in enumerate(presentation.slides, start=1):
        document.add_heading(f"Slide {slide_number}", level=1)

        seen_text: set[str] = set()

        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                text = shape.text.strip()
                if text and text not in seen_text:
                    document.add_paragraph(text)
                    seen_text.add(text)

            if getattr(shape, "has_table", False):
                source_table = shape.table
                word_table = document.add_table(
                    rows=len(source_table.rows),
                    cols=len(source_table.columns),
                )
                word_table.style = "Table Grid"

                for row_index, row in enumerate(source_table.rows):
                    for col_index, cell in enumerate(row.cells):
                        word_table.cell(row_index, col_index).text = cell.text

            try:
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    document.add_picture(io.BytesIO(shape.image.blob), width=Inches(5.8))
            except Exception:
                pass

        if slide_number < len(presentation.slides):
            document.add_page_break()

    document.save(output_path)


def text_to_docx(text: str, output_path: Path, title: str = "MazeDocs Export") -> None:
    document = Document()
    document.add_heading(title, level=0)

    for line in text.splitlines():
        if line.strip():
            document.add_paragraph(line)
        else:
            document.add_paragraph("")

    document.save(output_path)


def text_to_pdf(text: str, output_path: Path, title: str = "MazeDocs Export") -> None:
    styles = getSampleStyleSheet()
    body = ParagraphStyle(
        "MazeDocsBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=10,
        leading=14,
        spaceAfter=6,
    )

    document = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=title,
    )

    story = [Paragraph(html_lib.escape(title), styles["Title"]), Spacer(1, 8)]

    for line in text.splitlines():
        escaped = html_lib.escape(line) or "&nbsp;"
        story.append(Paragraph(escaped, body))

    document.build(story)


def basic_docx_to_pdf(input_path: Path, output_path: Path) -> None:
    document = Document(input_path)
    lines = [paragraph.text for paragraph in document.paragraphs]

    for table in document.tables:
        lines.append("")
        lines.extend(" | ".join(cell.text for cell in row.cells) for row in table.rows)

    text_to_pdf("\n".join(lines), output_path, input_path.stem)


def basic_pptx_to_pdf(input_path: Path, output_path: Path) -> None:
    styles = getSampleStyleSheet()
    document = SimpleDocTemplate(str(output_path), pagesize=landscape(A4), title=input_path.stem)
    story = []

    presentation = Presentation(input_path)

    for slide_number, slide in enumerate(presentation.slides, start=1):
        story.append(Paragraph(f"Slide {slide_number}", styles["Heading1"]))

        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text.strip():
                story.append(Paragraph(html_lib.escape(shape.text).replace("\n", "<br/>"), styles["BodyText"]))
                story.append(Spacer(1, 5))

        if slide_number < len(presentation.slides):
            story.append(PageBreak())

    document.build(story)


def xlsx_to_json(input_path: Path, output_path: Path) -> None:
    workbook = load_workbook(io.BytesIO(input_path.read_bytes()), data_only=True, read_only=True)
    result: dict[str, list[dict[str, Any]]] = {}

    for sheet in workbook.worksheets:
        rows = list(sheet.iter_rows(values_only=True))
        if not rows:
            result[sheet.title] = []
            continue

        headers = [str(value) if value is not None else f"column_{index + 1}" for index, value in enumerate(rows[0])]
        records = []

        for row in rows[1:]:
            records.append({headers[index]: row[index] if index < len(row) else None for index in range(len(headers))})

        result[sheet.title] = records

    output_path.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def xlsx_to_csv(input_path: Path, output_path: Path, workdir: Path) -> Path:
    workbook = load_workbook(io.BytesIO(input_path.read_bytes()), data_only=True, read_only=True)

    if len(workbook.worksheets) == 1:
        sheet = workbook.worksheets[0]
        with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            for row in sheet.iter_rows(values_only=True):
                writer.writerow(["" if value is None else value for value in row])
        return output_path

    zip_path = output_path.with_suffix(".zip")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for sheet in workbook.worksheets:
            csv_path = workdir / f"{sheet.title[:50] or 'sheet'}.csv"
            with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                for row in sheet.iter_rows(values_only=True):
                    writer.writerow(["" if value is None else value for value in row])
            archive.write(csv_path, arcname=csv_path.name)

    return zip_path


def xlsx_to_basic_pdf(input_path: Path, output_path: Path) -> None:
    workbook = load_workbook(io.BytesIO(input_path.read_bytes()), data_only=True, read_only=True)
    styles = getSampleStyleSheet()
    story = []

    for sheet_index, sheet in enumerate(workbook.worksheets):
        story.append(Paragraph(html_lib.escape(sheet.title), styles["Heading1"]))
        rows = [["" if value is None else str(value) for value in row] for row in sheet.iter_rows(values_only=True)]

        if rows:
            max_columns = min(max(len(row) for row in rows), 10)
            trimmed = [row[:max_columns] for row in rows[:150]]
            table = Table(trimmed, repeatRows=1)
            table.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d7dcff")),
                ("FONTSIZE", (0, 0), (-1, -1), 6),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]))
            story.append(table)

        if sheet_index < len(workbook.worksheets) - 1:
            story.append(PageBreak())

    document = SimpleDocTemplate(str(output_path), pagesize=landscape(A4), title=input_path.stem)
    document.build(story)


def csv_to_xlsx(input_path: Path, output_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            sheet.append(row)

    workbook.save(output_path)


def csv_to_json(input_path: Path, output_path: Path) -> None:
    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        records = list(reader)

    output_path.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")


def normalize_json_records(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        if all(isinstance(item, dict) for item in data):
            return data
        return [{"value": item} for item in data]

    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list) and all(isinstance(item, dict) for item in value):
                return value
        return [data]

    return [{"value": data}]


def json_to_csv(input_path: Path, output_path: Path) -> None:
    data = json.loads(input_path.read_text(encoding="utf-8-sig"))
    records = normalize_json_records(data)
    headers: list[str] = []

    for record in records:
        for key in record.keys():
            if key not in headers:
                headers.append(key)

    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        for record in records:
            writer.writerow({key: json.dumps(record.get(key), ensure_ascii=False) if isinstance(record.get(key), (dict, list)) else record.get(key) for key in headers})


def json_to_xlsx(input_path: Path, output_path: Path) -> None:
    data = json.loads(input_path.read_text(encoding="utf-8-sig"))
    records = normalize_json_records(data)
    headers: list[str] = []

    for record in records:
        for key in record.keys():
            if key not in headers:
                headers.append(key)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(headers)

    for record in records:
        sheet.append([
            json.dumps(record.get(key), ensure_ascii=False) if isinstance(record.get(key), (dict, list)) else record.get(key)
            for key in headers
        ])

    workbook.save(output_path)


def image_convert(input_path: Path, output_path: Path, target: str) -> None:
    with Image.open(input_path) as image:
        if target == "pdf":
            if image.mode in ("RGBA", "LA"):
                canvas = Image.new("RGB", image.size, "white")
                alpha = image.getchannel("A") if "A" in image.getbands() else None
                canvas.paste(image.convert("RGB"), mask=alpha)
                image = canvas
            else:
                image = image.convert("RGB")
            image.save(output_path, "PDF", resolution=150)
            return

        if target in {"jpg", "jpeg"}:
            if image.mode in ("RGBA", "LA"):
                background = Image.new("RGB", image.size, "white")
                alpha = image.getchannel("A") if "A" in image.getbands() else None
                background.paste(image.convert("RGB"), mask=alpha)
                image = background
            else:
                image = image.convert("RGB")
            image.save(output_path, "JPEG", quality=92, optimize=True)
            return

        if target == "png":
            image.save(output_path, "PNG", optimize=True)
            return

        if target == "webp":
            image.save(output_path, "WEBP", quality=90, method=6)
            return

    raise RuntimeError("Unsupported image target.")


def html_to_text_and_docx(input_path: Path, target: str, output_path: Path) -> None:
    raw = input_path.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(raw, "html.parser")

    if target == "txt":
        output_path.write_text(soup.get_text("\n", strip=True), encoding="utf-8")
        return

    document = Document()

    for node in soup.find_all(["h1", "h2", "h3", "h4", "p", "li"]):
        text = node.get_text(" ", strip=True)
        if not text:
            continue
        if node.name and node.name.startswith("h"):
            document.add_heading(text, level=min(int(node.name[1]), 4))
        else:
            document.add_paragraph(text, style="List Bullet" if node.name == "li" else None)

    document.save(output_path)


def convert_file(input_path: Path, source: str, target: str, workdir: Path) -> Path:
    base = safe_stem(input_path.name)
    output_path = workdir / f"{base}-mazedocs.{target}"

    if source == "pdf":
        if target == "docx":
            pdf_to_docx(input_path, output_path)
        elif target == "pptx":
            pdf_to_pptx(input_path, output_path, workdir)
        elif target == "txt":
            pdf_to_txt(input_path, output_path)
        elif target in {"png", "jpg"}:
            output_path = workdir / f"{base}-pages.zip"
            pdf_to_image_zip(input_path, output_path, target, workdir)
        else:
            raise RuntimeError("Unsupported PDF conversion.")
        return output_path

    if source == "docx":
        if target == "txt":
            docx_to_txt(input_path, output_path)
        elif target == "html":
            docx_to_html(input_path, output_path)
        elif target == "pdf":
            if find_libreoffice():
                output_path = libreoffice_convert(input_path, "pdf", workdir)
            else:
                basic_docx_to_pdf(input_path, output_path)
        else:
            raise RuntimeError("Unsupported DOCX conversion.")
        return output_path

    if source == "doc":
        if not find_libreoffice():
            raise RuntimeError("Legacy .doc conversion requires LibreOffice.")
        if target == "docx":
            return libreoffice_convert(input_path, "docx", workdir)
        if target == "pdf":
            return libreoffice_convert(input_path, "pdf", workdir)
        if target == "txt":
            intermediate = libreoffice_convert(input_path, "docx", workdir)
            docx_to_txt(intermediate, output_path)
            return output_path

    if source == "pptx":
        if target == "docx":
            pptx_to_docx(input_path, output_path)
        elif target == "txt":
            pptx_to_txt(input_path, output_path)
        elif target == "pdf":
            if find_libreoffice():
                output_path = libreoffice_convert(input_path, "pdf", workdir)
            else:
                basic_pptx_to_pdf(input_path, output_path)
        else:
            raise RuntimeError("Unsupported PPTX conversion.")
        return output_path

    if source == "ppt":
        if not find_libreoffice():
            raise RuntimeError("Legacy .ppt conversion requires LibreOffice.")
        if target == "pdf":
            return libreoffice_convert(input_path, "pdf", workdir)
        intermediate = libreoffice_convert(input_path, "pptx", workdir)
        if target == "docx":
            pptx_to_docx(intermediate, output_path)
            return output_path
        if target == "txt":
            pptx_to_txt(intermediate, output_path)
            return output_path

    if source == "xlsx":
        if target == "json":
            xlsx_to_json(input_path, output_path)
        elif target == "csv":
            output_path = xlsx_to_csv(input_path, output_path, workdir)
        elif target == "pdf":
            if find_libreoffice():
                output_path = libreoffice_convert(input_path, "pdf", workdir)
            else:
                xlsx_to_basic_pdf(input_path, output_path)
        else:
            raise RuntimeError("Unsupported XLSX conversion.")
        return output_path

    if source == "xls":
        if not find_libreoffice():
            raise RuntimeError("Legacy .xls conversion requires LibreOffice.")
        if target == "xlsx":
            return libreoffice_convert(input_path, "xlsx", workdir)
        if target == "pdf":
            return libreoffice_convert(input_path, "pdf", workdir)
        intermediate = libreoffice_convert(input_path, "xlsx", workdir)
        if target == "json":
            xlsx_to_json(intermediate, output_path)
            return output_path
        if target == "csv":
            return xlsx_to_csv(intermediate, output_path, workdir)

    if source == "csv":
        if target == "xlsx":
            csv_to_xlsx(input_path, output_path)
        elif target == "json":
            csv_to_json(input_path, output_path)
        else:
            raise RuntimeError("Unsupported CSV conversion.")
        return output_path

    if source == "json":
        if target == "csv":
            json_to_csv(input_path, output_path)
        elif target == "xlsx":
            json_to_xlsx(input_path, output_path)
        else:
            raise RuntimeError("Unsupported JSON conversion.")
        return output_path

    if source == "txt":
        text = input_path.read_text(encoding="utf-8", errors="replace")
        if target == "docx":
            text_to_docx(text, output_path, input_path.stem)
        elif target == "pdf":
            text_to_pdf(text, output_path, input_path.stem)
        else:
            raise RuntimeError("Unsupported text conversion.")
        return output_path

    if source == "md":
        text = input_path.read_text(encoding="utf-8", errors="replace")
        if target == "html":
            body = markdown.markdown(text, extensions=["tables", "fenced_code"])
            output_path.write_text(f"<!doctype html><html><head><meta charset='utf-8'></head><body>{body}</body></html>", encoding="utf-8")
        elif target == "docx":
            temp_html = workdir / "markdown.html"
            body = markdown.markdown(text, extensions=["tables", "fenced_code"])
            temp_html.write_text(f"<html><body>{body}</body></html>", encoding="utf-8")
            html_to_text_and_docx(temp_html, "docx", output_path)
        elif target == "pdf":
            text_to_pdf(text, output_path, input_path.stem)
        else:
            raise RuntimeError("Unsupported Markdown conversion.")
        return output_path

    if source in {"html", "htm"}:
        if target in {"txt", "docx"}:
            html_to_text_and_docx(input_path, target, output_path)
        elif target == "pdf":
            soup = BeautifulSoup(input_path.read_text(encoding="utf-8", errors="replace"), "html.parser")
            text_to_pdf(soup.get_text("\n", strip=True), output_path, input_path.stem)
        else:
            raise RuntimeError("Unsupported HTML conversion.")
        return output_path

    if source in {"jpg", "jpeg", "png", "webp", "heic"}:
        image_convert(input_path, output_path, target)
        return output_path

    raise RuntimeError("This conversion route is not implemented.")


def health_payload() -> dict[str, Any]:
    executable = find_libreoffice()

    return {
        "ok": True,
        "libreoffice_available": bool(executable),
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        # Larger files can be uploaded to Vercel Blob first, when a store is connected.
        "max_blob_bytes": blob_limit(),
    }


def resolve_route(filename: str, target: str) -> tuple[str, str]:
    source = source_extension(filename)
    target = target.lower().strip().lstrip(".")

    if source not in ROUTES:
        raise HTTPException(400, f".{source or '?'} is not supported.")

    route = next((route for route in ROUTES[source] if route["target"] == target), None)

    if route is None:
        raise HTTPException(400, f"Cannot convert .{source} to .{target}.")

    if route.get("requires_libreoffice") and not find_libreoffice():
        raise HTTPException(422, "This conversion route requires LibreOffice.")

    return source, target


async def run_conversion(filename: str, target: str, fill_input, result_to_blob: bool = False) -> Response:
    """fill_input(path) writes the source file and returns its size."""
    source, target = resolve_route(filename, target)
    workdir = Path(tempfile.mkdtemp(prefix="mazedocs-"))
    input_path = workdir / f"source.{source}"

    def remove_workdir() -> None:
        release_memory_files(workdir)
        shutil.rmtree(workdir, ignore_errors=True)

    cleanup = BackgroundTask(remove_workdir)

    try:
        size = await run_in_threadpool(fill_input, input_path)

        if size == 0:
            raise HTTPException(400, "The uploaded file is empty.")

        if result_to_blob and IN_MEMORY_FILES:
            # Every name convert_file can write its result to (see convert_file and xlsx_to_csv).
            for name in {f"source-mazedocs.{target}", "source-mazedocs.zip", "source-pages.zip"}:
                memory_link(workdir / name)

        try:
            # Conversions are CPU-bound; a thread keeps the server answering other requests.
            output_path = await run_in_threadpool(convert_file, input_path, source, target, workdir)
        except RuntimeError as error:
            raise HTTPException(422, str(error)) from error
        except OSError as error:
            if error.errno == 28:
                raise HTTPException(
                    507,
                    "The converted file is too large for the server. Try fewer pages or a smaller file.",
                ) from error
            raise HTTPException(500, f"Conversion failed: {error}") from error
        except Exception as error:
            raise HTTPException(500, f"Conversion failed: {error}") from error

        final_name = output_path.name

        if output_path.stem.startswith("source"):
            final_name = output_path.name.replace("source", safe_stem(filename), 1)

        if MAX_RESPONSE_BYTES and output_path.stat().st_size > MAX_RESPONSE_BYTES:
            if not result_to_blob:
                raise HTTPException(
                    422,
                    "The converted file is too large to send back. Try fewer pages or a smaller file.",
                )

            url = await run_in_threadpool(put_result, output_path, final_name)
            remove_workdir()
            return Response(
                json.dumps({"url": url, "filename": final_name}),
                media_type="application/json",
                headers={"X-MazeDocs-Result": "blob"},
            )

        return response_for(output_path, final_name, cleanup)
    except BaseException:
        remove_workdir()
        raise


async def convert_upload(file: UploadFile, target: str) -> Response:
    return await run_conversion(
        file.filename or "upload",
        target,
        lambda path: copy_upload(file, path),
    )


def download_blob(url: str, destination: Path) -> int:
    """Stream the uploaded blob to disk, then delete it from the store."""
    from vercel.blob.sync import delete_blob

    size = 0

    if IN_MEMORY_FILES:
        output = os.fdopen(os.dup(memory_link(destination)), "wb")
    else:
        output = destination.open("wb")

    try:
        with urlopen(url, timeout=120) as source, output:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)

                if size > MAX_FILE_BYTES:
                    raise HTTPException(
                        413,
                        f"This file is larger than the {MAX_FILE_BYTES // (1024 * 1024)} MB converter limit.",
                    )

                output.write(chunk)
    except HTTPException:
        raise
    except OSError as error:
        free = shutil.disk_usage(destination.parent).free
        raise HTTPException(
            507,
            f"The server ran out of room for this file ({size // 1048576} MB read, {free // 1048576} MB free): {error}",
        ) from error
    finally:
        try:
            delete_blob(url)
        except Exception as error:
            # Not fatal: uploads expire after a day anyway.
            print(f"Could not delete upload: {error}")

    return size


def put_result(path: Path, name: str) -> str:
    from vercel.blob.sync import put_blob

    with path.open("rb") as body:
        result = put_blob(
            f"results/{name}",
            body,
            access="public",
            content_length=path.stat().st_size,
            content_type=mime_for(path),
            add_random_suffix=True,
        )

    return result.url


def copy_upload(file: UploadFile, destination: Path) -> int:
    """Copy the upload to disk in chunks, stopping as soon as it passes the limit."""
    size = 0

    with destination.open("wb") as output:
        while chunk := file.file.read(1024 * 1024):
            size += len(chunk)

            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    413,
                    f"This file is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB converter limit.",
                )

            output.write(chunk)

    return size


@app.get("/api")
def health() -> dict[str, Any]:
    """
    Stable Vercel entrypoint used by the frontend health check.
    """
    return health_payload()


@app.post("/api")
async def convert_from_root_api(request: Request) -> Response:
    """
    One endpoint, three requests (Vercel maps api/index.py to exactly /api):
    - form data {file, target}: small files, converted and sent straight back
    - JSON {url, name, target}: a file already uploaded to Blob (api/blob-upload.mjs)
    - JSON {done: url}: the browser has downloaded a Blob result; delete it
    """
    if not request.headers.get("content-type", "").startswith("application/json"):
        form = await request.form()
        file = form.get("file")

        if not isinstance(file, FormFile) or not form.get("target"):
            raise HTTPException(400, "Send a file and a target format.")

        return await convert_upload(file, str(form["target"]))

    data = await request.json()

    if not isinstance(data, dict):
        raise HTTPException(400, "Expected a JSON object.")

    if "done" in data:
        url = str(data["done"])

        if own_blob_url(url, "results"):
            from vercel.blob.sync import delete_blob

            await run_in_threadpool(delete_blob, url)

        return Response(status_code=204)

    url = str(data.get("url", ""))

    if not own_blob_url(url, "uploads"):
        raise HTTPException(400, "Unknown upload.")

    async with BIG_JOBS:
        return await run_conversion(
            str(data.get("name") or "upload"),
            str(data.get("target", "")),
            lambda path: download_blob(url, path),
            result_to_blob=True,
        )


# Local all-in-one server routes. On Vercel, root static files can still be served normally.
app.mount("/assets", StaticFiles(directory=ROOT / "assets"), name="assets")


@app.get("/")
def frontend() -> FileResponse:
    return FileResponse(ROOT / "index.html")


@app.get("/styles.css")
def frontend_styles() -> FileResponse:
    return FileResponse(ROOT / "styles.css", media_type="text/css")


@app.get("/script.js")
def frontend_script() -> FileResponse:
    return FileResponse(ROOT / "script.js", media_type="application/javascript")

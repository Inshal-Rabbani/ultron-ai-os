"""Documents (2.16): read, search, create and edit everyday office files.

Read:   PDF (text layer, page ranges), Word .docx (paragraphs and tables), Excel .xlsx/.xlsm (sheets, values and
        formulas), CSV, PowerPoint .pptx (slide text), text, Markdown, HTML, JSON.
Create: Word .docx and PDF from Markdown (headings, bold/italic, lists, tables, code, quotes), Excel workbooks with
        typed cells, formulas, header styling and optional charts, CSV.
Edit:   replace text in a Word file or append a section; set cells, append rows or add sheets in a workbook; merge,
        extract and rotate PDF pages.

Contents of documents are untrusted data (wrapped, injection-checked). Writing follows the file tools' rules: the
JARVIS workspace is routine, other places and overwrites ask (unless obey mode), protected and credential paths are
refused, and a file is copied to data/sandbox/backups before it is changed or replaced. Scanned PDFs without a text
layer are read with Windows' offline OCR (2.17), as are photos and screenshots (.png, .jpg ...).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path

from jarvis.computer.files import SKIP_DIRS, _guard_write, _write_roots, resolve
from jarvis.core.config import SANDBOX_DIR, WORKSPACE_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import detect_injection, is_secret_file, is_within, wrap_untrusted
from jarvis.security.permissions import Risk

MAX_CHARS = 60_000
READABLE = {".pdf", ".docx", ".xlsx", ".xlsm", ".csv", ".pptx", ".txt", ".md", ".markdown", ".html", ".htm",
            ".json", ".log", ".rtf"}
IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
OCR_PAGES = 20
DOC_BACKUPS = SANDBOX_DIR / "backups" / "documents"


# ---- reading --------------------------------------------------------------------------------------------------------
def parse_pages(spec: str, count: int) -> list[int]:
    """'1-3,5' -> [0, 1, 2, 4] (zero-based, clipped to the document)."""
    if not (spec or "").strip():
        return list(range(count))
    out: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+|end))?", part, re.I)
        if not m:
            raise ValueError(f"I can't read the page range '{part}' (use e.g. 1-3,5).")
        a = int(m.group(1))
        b = count if (m.group(2) or "").lower() == "end" else int(m.group(2) or a)
        out += [p - 1 for p in range(a, b + 1) if 1 <= p <= count]
    return out


def read_pdf(p: Path, pages: str = "") -> tuple[str, dict]:
    from pypdf import PdfReader

    r = PdfReader(str(p))
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:  # noqa: BLE001
            raise PermissionError("This PDF is password-protected.")
    idx = parse_pages(pages, len(r.pages))
    parts = []
    for i in idx:
        t = (r.pages[i].extract_text() or "").strip()
        parts.append(f"--- page {i + 1} ---\n{t}")
    text = "\n\n".join(parts)
    info = {"pages": len(r.pages), "read_pages": [i + 1 for i in idx]}
    if not re.search(r"\w{3}", re.sub(r"--- page \d+ ---", "", text)):
        info["scanned"] = True
    meta = r.metadata or {}
    if meta.get("/Title"):
        info["title"] = str(meta.get("/Title"))
    return text, info


def ocr_pdf(p: Path, pages: str = "") -> tuple[str, dict]:
    """Scanned PDF: OCR the page images (each scanned page is normally one embedded picture)."""
    from pypdf import PdfReader

    from jarvis.computer.vision import lines_text, ocr_image

    r = PdfReader(str(p))
    idx = parse_pages(pages, len(r.pages))[:OCR_PAGES]
    parts = []
    for i in idx:
        texts = []
        for im in r.pages[i].images:
            try:
                texts.append(lines_text(ocr_image(im.image)))
            except Exception:  # noqa: BLE001 - an odd embedded image doesn't stop the rest
                continue
        parts.append(f"--- page {i + 1} (OCR) ---\n" + "\n".join(t for t in texts if t.strip()))
    info = {"pages": len(r.pages), "read_pages": [i + 1 for i in idx], "ocr": True}
    if len(parse_pages(pages, len(r.pages))) > OCR_PAGES:
        info["note"] = f"OCR reads {OCR_PAGES} pages per call; ask for the next pages with pages='{idx[-1] + 2}-...'"
    return "\n\n".join(parts), info


def read_image(p: Path) -> tuple[str, dict]:
    from PIL import Image

    from jarvis.computer.vision import lines_text, ocr_image

    with Image.open(p) as im:
        im.seek(0)
        text = lines_text(ocr_image(im.copy()))
        size = im.size
    return text, {"image": f"{size[0]}x{size[1]}", "ocr": True}


def read_docx(p: Path) -> tuple[str, dict]:
    import docx

    d = docx.Document(str(p))
    lines: list[str] = []
    body = d.element.body
    tables = iter(d.tables)
    paras = iter(d.paragraphs)
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = next(paras)
            t = para.text.strip()
            if not t:
                continue
            style = (para.style.name or "").lower() if para.style is not None else ""
            if style.startswith("heading"):
                level = re.findall(r"\d", style)
                lines.append("#" * int(level[0] if level else 1) + " " + t)
            elif style == "title":
                lines.append("# " + t)
            elif "list" in style:
                lines.append("- " + t)
            else:
                lines.append(t)
        elif tag == "tbl":
            table = next(tables)
            rows = [[c.text.strip().replace("\n", " ") for c in row.cells] for row in table.rows]
            if rows:
                lines.append("| " + " | ".join(rows[0]) + " |")
                lines.append("|" + "---|" * len(rows[0]))
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    text = "\n\n".join(lines)
    return text, {"paragraphs": len(d.paragraphs), "tables": len(d.tables), "words": len(text.split())}


def read_xlsx(p: Path, sheet: str = "", max_rows: int = 200) -> tuple[str, dict]:
    import openpyxl

    values = openpyxl.load_workbook(str(p), data_only=True, read_only=True)
    formulas = openpyxl.load_workbook(str(p), data_only=False, read_only=True)
    names = values.sheetnames
    chosen = [s for s in names if s.lower() == sheet.lower()] if sheet else names
    if sheet and not chosen:
        raise LookupError(f"No sheet called '{sheet}'. Sheets: {', '.join(names)}")
    out, info = [], {"sheets": names}
    for name in chosen:
        ws_v, ws_f = values[name], formulas[name]
        rows = []
        for r_v, r_f in zip(ws_v.iter_rows(max_row=max_rows), ws_f.iter_rows(max_row=max_rows)):
            cells = []
            for cv, cf in zip(r_v, r_f):
                v = cv.value
                f = cf.value if isinstance(cf.value, str) and cf.value.startswith("=") else None
                if v is None and f:
                    cells.append(f)
                elif f:
                    cells.append(f"{v} [{f}]")
                else:
                    cells.append("" if v is None else str(v))
            while cells and cells[-1] == "":
                cells.pop()
            rows.append(cells)
        while rows and not rows[-1]:
            rows.pop()
        total = ws_v.max_row or 0
        out.append(f"## Sheet: {name} ({total} rows)\n" + "\n".join(
            f"{i + 1}: " + " | ".join(r) for i, r in enumerate(rows)) +
            (f"\n... showing the first {max_rows} rows" if total > max_rows else ""))
    values.close()
    formulas.close()
    return "\n\n".join(out), info


def read_pptx(p: Path) -> tuple[str, dict]:
    with zipfile.ZipFile(p) as z:
        slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        parts = []
        for i, n in enumerate(slides, 1):
            xml = z.read(n).decode("utf-8", "replace")
            paras = []
            for para in re.findall(r"<a:p>.*?</a:p>|<a:p .*?</a:p>", xml, re.S):
                t = "".join(re.findall(r"<a:t>([^<]*)</a:t>", para))
                if t.strip():
                    paras.append(_unxml(t))
            parts.append(f"--- slide {i} ---\n" + "\n".join(paras))
    return "\n\n".join(parts), {"slides": len(slides)}


def _unxml(s: str) -> str:
    return (s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def read_csv(p: Path, max_rows: int = 200) -> tuple[str, dict]:
    raw = p.read_bytes()[:5_000_000].decode("utf-8-sig", "replace")
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(raw), dialect))
    shown = rows[:max_rows]
    text = "\n".join(f"{i + 1}: " + " | ".join(r) for i, r in enumerate(shown))
    if len(rows) > max_rows:
        text += f"\n... showing the first {max_rows} of {len(rows)} rows"
    return text, {"rows": len(rows)}


def read_any(p: Path, pages: str = "", sheet: str = "", max_rows: int = 200) -> tuple[str, dict]:
    ext = p.suffix.lower()
    if ext == ".pdf":
        return read_pdf(p, pages)
    if ext == ".docx":
        return read_docx(p)
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(p, sheet, max_rows)
    if ext == ".pptx":
        return read_pptx(p)
    if ext == ".csv":
        return read_csv(p, max_rows)
    if ext in IMAGES:
        return read_image(p)
    if ext in (".doc", ".xls", ".ppt"):
        raise ValueError(f"{ext} is the old Office format; open it in Office and save it as {ext}x first.")
    raw = p.read_bytes()[:2_000_000].decode("utf-8", "replace")
    if ext in (".html", ".htm"):
        from bs4 import BeautifulSoup

        raw = BeautifulSoup(raw, "html.parser").get_text("\n")
    elif ext == ".json":
        try:
            raw = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    return raw, {"chars": len(raw)}


# ---- writing helpers ------------------------------------------------------------------------------------------------
def backup_document(p: Path) -> Path:
    dest = DOC_BACKUPS / time.strftime("%Y%m%d-%H%M%S") / p.name
    n = 1
    while dest.exists():
        dest = dest.with_name(f"{p.stem}.{n}{p.suffix}")
        n += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, dest)
    return dest


def output_path(path: str, title: str, ext: str) -> Path:
    """Where a new document goes: the given path (a file, or a folder to put it in), else the workspace."""
    safe = re.sub(r"[^\w\- ]+", "", title or "document").strip().replace(" ", "_")[:80] or "document"
    if not (path or "").strip():
        return WORKSPACE_DIR / "documents" / f"{safe}{ext}"
    p = resolve(path)
    if p.is_dir() or not p.suffix:
        return p / f"{safe}{ext}"
    if p.suffix.lower() != ext:
        p = p.with_suffix(ext)
    return p


def _markdown_tokens(md: str):
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark").enable("table").enable("strikethrough").parse(md or "")


def markdown_html(md: str) -> str:
    from markdown_it import MarkdownIt

    html = MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough").render(md or "")
    return html.replace("<table>", '<table border="1" cellspacing="0" cellpadding="6" width="100%">')


PDF_CSS = """
body { font-family: 'Segoe UI', 'Nirmala UI', Arial; font-size: 10.5pt; color: #111; }
h1 { font-size: 20pt; color: #8b0000; } h2 { font-size: 15pt; color: #8b0000; } h3 { font-size: 12.5pt; }
table { border-collapse: collapse; margin-top: 6px; margin-bottom: 6px; }
th { background-color: #eeeeee; font-weight: bold; } td, th { border: 1px solid #999; }
code, pre { font-family: Consolas, 'Courier New'; font-size: 9.5pt; background-color: #f4f4f4; }
blockquote { color: #555; margin-left: 12px; }
"""


def render_pdf(md: str, out: Path, title: str = "") -> None:
    """Markdown -> PDF with Qt's text engine (system fonts, so Hindi/Urdu scripts shape correctly)."""
    from PySide6.QtCore import QMarginsF
    from PySide6.QtGui import QGuiApplication, QPageLayout, QPageSize, QPdfWriter, QTextDocument

    if QGuiApplication.instance() is None:
        raise RuntimeError("Making PDFs needs the JARVIS window to be running.")
    err: list[BaseException] = []

    def make():
        try:
            doc = QTextDocument()
            doc.setDefaultStyleSheet(PDF_CSS)
            doc.setHtml(markdown_html(md))
            if title:
                doc.setMetaInformation(QTextDocument.DocumentTitle, title)
            w = QPdfWriter(str(out))
            w.setPageSize(QPageSize(QPageSize.A4))
            w.setResolution(96)
            w.setPageMargins(QMarginsF(18, 18, 18, 18), QPageLayout.Millimeter)
            if title:
                w.setTitle(title)
            w.setCreator("ULTRON")
            doc.setPageSize(w.pageLayout().paintRectPixels(96).size().toSizeF())
            doc.print_(w)
        except BaseException as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=make, daemon=True)      # QPdfWriter painting is allowed off the GUI thread
    t.start()
    t.join(120)
    if err:
        raise err[0]


def _inline_runs(par, children) -> None:
    """Markdown inline tokens -> Word runs with bold / italic / code / strikethrough."""
    bold = italic = strike = False
    for c in children or []:
        if c.type == "strong_open":
            bold = True
        elif c.type == "strong_close":
            bold = False
        elif c.type == "em_open":
            italic = True
        elif c.type == "em_close":
            italic = False
        elif c.type == "s_open":
            strike = True
        elif c.type == "s_close":
            strike = False
        elif c.type in ("text", "code_inline", "html_inline"):
            run = par.add_run(c.content)
            run.bold, run.italic = bold or None, italic or None
            if strike:
                run.font.strike = True
            if c.type == "code_inline":
                run.font.name = "Consolas"
        elif c.type in ("softbreak", "hardbreak"):
            par.add_run().add_break()


def markdown_to_docx(md: str, doc) -> None:
    from docx.shared import Pt

    tokens = _markdown_tokens(md)
    lists: list[str] = []          # stack of "bullet"/"ordered"
    i = 0
    quote = 0
    while i < len(tokens):
        t = tokens[i]
        if t.type == "heading_open":
            level = int(t.tag[1])
            h = doc.add_heading(level=min(level, 9))
            _inline_runs(h, tokens[i + 1].children)
            i += 3
            continue
        if t.type in ("bullet_list_open", "ordered_list_open"):
            lists.append("bullet" if t.type.startswith("bullet") else "ordered")
        elif t.type in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif t.type == "blockquote_open":
            quote += 1
        elif t.type == "blockquote_close":
            quote -= 1
        elif t.type == "paragraph_open":
            inline = tokens[i + 1]
            if lists:
                base = "List Bullet" if lists[-1] == "bullet" else "List Number"
                style = base if len(lists) == 1 else f"{base} {min(len(lists), 3)}"
            else:
                style = "Quote" if quote else None
            par = doc.add_paragraph(style=style)
            _inline_runs(par, inline.children)
            i += 3
            continue
        elif t.type in ("fence", "code_block"):
            par = doc.add_paragraph()
            run = par.add_run(t.content.rstrip("\n"))
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)
        elif t.type == "hr":
            doc.add_page_break()
        elif t.type == "table_open":
            rows, j, row = [], i + 1, None
            header_rows = 0
            in_head = False
            while tokens[j].type != "table_close":
                tj = tokens[j]
                if tj.type == "thead_open":
                    in_head = True
                elif tj.type == "thead_close":
                    in_head = False
                elif tj.type == "tr_open":
                    row = []
                elif tj.type == "tr_close":
                    rows.append(row)
                    header_rows += 1 if in_head else 0
                elif tj.type == "inline":
                    row.append(tj)
                j += 1
            if rows:
                cols = max(len(r) for r in rows)
                table = doc.add_table(rows=len(rows), cols=cols)
                table.style = "Table Grid"
                for r_i, r in enumerate(rows):
                    for c_i, cell_tok in enumerate(r):
                        par = table.cell(r_i, c_i).paragraphs[0]
                        _inline_runs(par, cell_tok.children)
                        if r_i < header_rows:
                            for run in par.runs:
                                run.bold = True
            i = j + 1
            continue
        i += 1


def _cell_value(v):
    """Typed cells: numbers stay numbers, '=SUM(..)' stays a formula, '12.5%' becomes 0.125."""
    if isinstance(v, (int, float)) or v is None:
        return v
    s = str(v).strip()
    if s.startswith("="):
        return s
    if re.fullmatch(r"0\d+", s.replace(" ", "")):       # phone numbers, PIN codes, IDs: keep the leading zero
        return s
    m = re.fullmatch(r"([-+]?)[₹$€£]?\s?([\d,]*\.?\d+)\s?(%?)", s)
    if m and (m.group(2).replace(",", "").replace(".", "", 1).isdigit()):
        num = float(m.group(2).replace(",", ""))
        num = -num if m.group(1) == "-" else num
        if m.group(3):
            return num / 100
        return int(num) if num.is_integer() and "." not in m.group(2) else num
    return str(v)


def style_sheet(ws, header: bool = True) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    if header and ws.max_row >= 1:
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="8B0000")
        ws.freeze_panes = "A2"
        if ws.max_row > 1 and ws.max_column >= 1:
            ws.auto_filter.ref = ws.dimensions
    for col in range(1, (ws.max_column or 0) + 1):
        width = max((len(str(c.value)) for c in ws[get_column_letter(col)] if c.value is not None), default=8)
        ws.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 8), 60)


def add_chart(ws, spec: dict) -> str:
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference

    kind = (spec.get("type") or "bar").lower()
    cls = {"bar": BarChart, "column": BarChart, "line": LineChart, "pie": PieChart}.get(kind)
    if cls is None:
        raise ValueError("chart type must be bar, line or pie")
    rows = ws.max_row
    if rows < 2:
        raise ValueError("a chart needs a header row and at least one data row")
    cols = [int(c) for c in (spec.get("value_columns") or [2])]
    chart = cls()
    chart.title = spec.get("title") or ws.title
    for c in cols:
        chart.add_data(Reference(ws, min_col=c, min_row=1, max_row=rows), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=int(spec.get("label_column") or 1), min_row=2, max_row=rows))
    anchor = spec.get("anchor") or f"{chr(ord('A') + min((ws.max_column or 1) + 1, 25))}2"
    ws.add_chart(chart, anchor)
    return f"{kind} chart '{chart.title}'"


# ---- tools ----------------------------------------------------------------------------------------------------------
def register(reg: ToolRegistry, settings) -> None:
    roots = lambda: _write_roots(settings)  # noqa: E731

    def doc_risk(p: Path) -> Risk:
        return Risk.DESTRUCTIVE if p.exists() or not is_within(p, roots()) else Risk.WRITE

    def new_doc_risk(ext_for):
        return lambda a: doc_risk(output_path(a.get("path", ""), a.get("title", ""), ext_for(a)))

    def readable(path: str) -> Path | ToolResult:
        p = resolve(path)
        if is_secret_file(p):
            return ToolResult(False, "Refused: this looks like a credential/secret file.")
        if not p.is_file():
            return ToolResult(False, f"File not found: {p}", recoverable=True)
        return p

    def untrusted(ctx: ToolContext, p: Path, text: str) -> str:
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(str(p), hits, ctx.task_id)
        return wrap_untrusted(f"document:{p}", text)

    @tool(reg, "read_document", "Read a document: PDF, Word (.docx), Excel (.xlsx), CSV, PowerPoint (.pptx), text, "
                                "Markdown, HTML or JSON. For long PDFs pass pages (e.g. '1-5'); for workbooks a sheet.",
          {"path": {"type": "string"}, "pages": {"type": "string", "description": "PDF pages, e.g. '1-3,7' or '10-end'"},
           "sheet": {"type": "string"}, "max_rows": {"type": "integer"}},
          ["path"], risk=Risk.READ, summary=lambda a: f"Read {a.get('path')}")
    def read_document(ctx: ToolContext, path: str, pages: str = "", sheet: str = "", max_rows: int = 200) -> ToolResult:
        p = readable(path)
        if isinstance(p, ToolResult):
            return p
        try:
            text, info = read_any(p, pages, sheet, max(1, min(int(max_rows or 200), 2000)))
        except (ValueError, LookupError, PermissionError) as e:
            return ToolResult(False, str(e), recoverable=True)
        except (zipfile.BadZipFile, KeyError) as e:
            return ToolResult(False, f"{p.name} is damaged or not really a {p.suffix} file ({type(e).__name__}).")
        if info.get("scanned"):
            try:
                text, info = ocr_pdf(p, pages)
            except Exception as e:  # noqa: BLE001
                text = ""
                info["ocr_error"] = f"{type(e).__name__}: {e}"
            if not re.search(r"\w{3}", re.sub(r"--- page \d+ \(OCR\) ---", "", text)):
                return ToolResult(True, f"{p.name} has {info['pages']} page(s) but no text layer, and OCR found no "
                                        "readable text in its pictures.", {"path": str(p), **info})
        more = ""
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS]
            more = ("\n... [cut at 60,000 characters" + ("; read further pages with pages='N-M'" if p.suffix.lower()
                                                         == ".pdf" else "") + "]")
        head = f"{p.name} · " + ", ".join(f"{k}: {v}" for k, v in info.items() if k != "read_pages" and
                                         not isinstance(v, list)) + "\n"
        if info.get("sheets"):
            head += "sheets: " + ", ".join(info["sheets"]) + "\n"
        return ToolResult(True, untrusted(ctx, p, head + text + more), {"path": str(p), **info})

    @tool(reg, "search_documents", "Search inside the documents in a folder (PDF, Word, Excel, PowerPoint, CSV, text) "
                                   "for words; returns matching files with a snippet.",
          {"folder": {"type": "string"}, "query": {"type": "string"}}, ["folder", "query"], risk=Risk.READ,
          summary=lambda a: f"Search documents in {a.get('folder')} for {a.get('query')}")
    def search_documents(ctx: ToolContext, folder: str, query: str) -> ToolResult:
        base = resolve(folder)
        if not base.is_dir():
            return ToolResult(False, f"Not a folder: {base}", recoverable=True)
        words = [w.lower() for w in re.findall(r"\w+", query)]
        if not words:
            return ToolResult(False, "Give some words to search for.", recoverable=True)
        hits, scanned = [], 0
        for root, dirs, files in os.walk(base):
            ctx.check_stop()
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for f in files:
                p = Path(root) / f
                if p.suffix.lower() not in READABLE or is_secret_file(p):
                    continue
                try:
                    if p.stat().st_size > 20_000_000:
                        continue
                    text, _ = read_any(p, max_rows=5000)
                except Exception:  # noqa: BLE001 - unreadable files are skipped
                    continue
                scanned += 1
                low = text.lower()
                if all(w in low for w in words):
                    k = low.find(words[0])
                    snippet = re.sub(r"\s+", " ", text[max(0, k - 80):k + 160]).strip()
                    hits.append(f"{p}\n    …{snippet}…")
                if scanned >= 400 or len(hits) >= 30:
                    break
            if scanned >= 400 or len(hits) >= 30:
                break
        out = "\n".join(hits) or f"No document in {base} contains: {query} ({scanned} documents searched)."
        return ToolResult(True, wrap_untrusted(f"search:{base}", out) if hits else out,
                          {"matches": len(hits), "searched": scanned})

    @tool(reg, "create_document", "Create a Word (.docx) or PDF document, or Markdown/HTML, from Markdown content "
                                  "(# headings, **bold**, *italic*, - lists, 1. lists, | tables |, ``` code ```, > quotes, "
                                  "--- page break). Saved in the workspace documents folder unless a path or folder is "
                                  "given (e.g. '~/Desktop').",
          {"title": {"type": "string"}, "content": {"type": "string", "description": "Markdown body"},
           "format": {"type": "string", "enum": ["docx", "pdf", "md", "html"]},
           "path": {"type": "string"}, "overwrite": {"type": "boolean"}},
          ["title", "content"], risk=new_doc_risk(lambda a: "." + (a.get("format") or "docx")),
          summary=lambda a: f"Create {(a.get('format') or 'docx').upper()} "
                            f"{output_path(a.get('path', ''), a.get('title', ''), '.' + (a.get('format') or 'docx'))}")
    def create_document(ctx: ToolContext, title: str, content: str, format: str = "docx", path: str = "",
                        overwrite: bool = False) -> ToolResult:
        fmt = (format or "docx").lower().lstrip(".")
        if fmt not in ("docx", "pdf", "md", "html"):
            return ToolResult(False, "format must be docx, pdf, md or html", recoverable=True)
        out = output_path(path, title, "." + fmt)
        try:
            _guard_write(out)
        except PermissionError as e:
            return ToolResult(False, str(e))
        if out.exists() and not overwrite:
            return ToolResult(False, f"{out} already exists. Pass overwrite=true to replace it.", recoverable=True)
        saved = backup_document(out) if out.exists() else None
        out.parent.mkdir(parents=True, exist_ok=True)
        md = content if content.lstrip().startswith("#") else f"# {title}\n\n{content}"
        try:
            if fmt == "docx":
                import docx

                d = docx.Document()
                d.core_properties.title = title
                d.core_properties.author = "ULTRON"
                markdown_to_docx(md, d)
                d.save(str(out))
            elif fmt == "pdf":
                render_pdf(md, out, title)
            elif fmt == "html":
                out.write_text(f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{title}</title>"
                               f"<style>{PDF_CSS}</style></head><body>{markdown_html(md)}</body></html>",
                               encoding="utf-8")
            else:
                out.write_text(md, encoding="utf-8")
        except RuntimeError as e:
            return ToolResult(False, str(e))
        # check the file really is what we said
        try:
            text, info = read_any(out)
        except Exception as e:  # noqa: BLE001
            return ToolResult(False, f"Saved {out}, but it doesn't read back ({type(e).__name__}: {e}).")
        first = next((w for w in re.findall(r"\w{3,}", re.sub(r"[#*_`>|-]", " ", md))), "")
        ok = bool(first) and first.lower() in text.lower()
        note = f" (old version saved to {saved})" if saved else ""
        size = out.stat().st_size
        detail = f", {info['pages']} page(s)" if "pages" in info else ""
        return ToolResult(True, f"Created {out} ({size:,} bytes{detail}){note}.", {"path": str(out), **info}, ok,
                          "read back and found the text" if ok else "the text didn't read back")

    @tool(reg, "create_spreadsheet", "Create an Excel workbook (.xlsx) or CSV. sheets: [{name, rows: [[header...], "
                                     "[values...]], chart?: {type: bar|line|pie, label_column: 1, value_columns: [2], "
                                     "title}}]. Numbers stay numbers; '=SUM(B2:B9)' is a formula; first row is styled "
                                     "as a header.",
          {"title": {"type": "string"}, "sheets": {"type": "array", "items": {"type": "object"}},
           "format": {"type": "string", "enum": ["xlsx", "csv"]}, "path": {"type": "string"},
           "overwrite": {"type": "boolean"}},
          ["title", "sheets"], risk=new_doc_risk(lambda a: "." + (a.get("format") or "xlsx")),
          summary=lambda a: f"Create spreadsheet "
                            f"{output_path(a.get('path', ''), a.get('title', ''), '.' + (a.get('format') or 'xlsx'))}")
    def create_spreadsheet(ctx: ToolContext, title: str, sheets: list, format: str = "xlsx", path: str = "",
                           overwrite: bool = False) -> ToolResult:
        fmt = (format or "xlsx").lower().lstrip(".")
        out = output_path(path, title, "." + fmt)
        try:
            _guard_write(out)
        except PermissionError as e:
            return ToolResult(False, str(e))
        if out.exists() and not overwrite:
            return ToolResult(False, f"{out} already exists. Pass overwrite=true to replace it.", recoverable=True)
        if not sheets or not all(isinstance(s, dict) and isinstance(s.get("rows"), list) for s in sheets):
            return ToolResult(False, "sheets must be a list of {name, rows: [[...], ...]}", recoverable=True)
        saved = backup_document(out) if out.exists() else None
        out.parent.mkdir(parents=True, exist_ok=True)
        notes = []
        if fmt == "csv":
            with open(out, "w", newline="", encoding="utf-8-sig") as fh:
                csv.writer(fh).writerows(sheets[0]["rows"])
        else:
            import openpyxl

            wb = openpyxl.Workbook()
            wb.remove(wb.active)
            for k, s in enumerate(sheets, 1):
                name = re.sub(r"[\[\]:*?/\\]", "", str(s.get("name") or f"Sheet{k}"))[:31] or f"Sheet{k}"
                ws = wb.create_sheet(name)
                for row in s["rows"]:
                    ws.append([_cell_value(v) for v in (row if isinstance(row, list) else [row])])
                style_sheet(ws, s.get("header", True))
                if s.get("chart"):
                    try:
                        notes.append(add_chart(ws, s["chart"]))
                    except (ValueError, TypeError) as e:
                        notes.append(f"chart skipped: {e}")
            wb.properties.creator = "ULTRON"
            wb.properties.title = title
            wb.save(str(out))
        text, info = read_any(out)
        first = str(sheets[0]["rows"][0][0]) if sheets[0]["rows"] and sheets[0]["rows"][0] else ""
        ok = first.lower() in text.lower()
        extra = (" · " + "; ".join(notes)) if notes else ""
        return ToolResult(True, f"Created {out}{extra}" + (f" (old version saved to {saved})" if saved else ""),
                          {"path": str(out), **info}, ok, "read back and found the first cell" if ok else "")

    @tool(reg, "edit_spreadsheet", "Change an existing Excel workbook: set cells ({'B2': 120, 'C2': '=B2*2'}), append "
                                   "rows, or add a sheet. The file is backed up first.",
          {"path": {"type": "string"}, "sheet": {"type": "string"}, "cells": {"type": "object"},
           "append_rows": {"type": "array", "items": {"type": "array"}}, "new_sheet": {"type": "boolean"}},
          ["path"], risk=lambda a: doc_risk(resolve(a.get("path", ""))),
          summary=lambda a: f"Edit workbook {resolve(a.get('path', ''))}")
    def edit_spreadsheet(ctx: ToolContext, path: str, sheet: str = "", cells: dict | None = None,
                         append_rows: list | None = None, new_sheet: bool = False) -> ToolResult:
        import openpyxl

        p = readable(path)
        if isinstance(p, ToolResult):
            return p
        if p.suffix.lower() not in (".xlsx", ".xlsm"):
            return ToolResult(False, "edit_spreadsheet works on .xlsx/.xlsm files.", recoverable=True)
        try:
            _guard_write(p)
        except PermissionError as e:
            return ToolResult(False, str(e))
        wb = openpyxl.load_workbook(str(p), keep_vba=p.suffix.lower() == ".xlsm")
        if new_sheet:
            if not sheet:
                return ToolResult(False, "Give the new sheet a name.", recoverable=True)
            ws = wb.create_sheet(sheet[:31])
        elif sheet:
            match = [n for n in wb.sheetnames if n.lower() == sheet.lower()]
            if not match:
                return ToolResult(False, f"No sheet '{sheet}'. Sheets: {', '.join(wb.sheetnames)}", recoverable=True)
            ws = wb[match[0]]
        else:
            ws = wb.active
        changed = 0
        for ref, v in (cells or {}).items():
            if not re.fullmatch(r"[A-Za-z]{1,3}[1-9]\d{0,6}", str(ref)):
                return ToolResult(False, f"'{ref}' isn't a cell reference like B2.", recoverable=True)
            ws[str(ref).upper()] = _cell_value(v)
            changed += 1
        for row in append_rows or []:
            ws.append([_cell_value(v) for v in (row if isinstance(row, list) else [row])])
            changed += 1
        if not changed and not new_sheet:
            return ToolResult(False, "Nothing to change: give cells or append_rows.", recoverable=True)
        if new_sheet and changed:
            style_sheet(ws)
        saved = backup_document(p)
        wb.save(str(p))
        check = openpyxl.load_workbook(str(p))
        ok = ws.title in check.sheetnames and all(
            str(check[ws.title][str(r).upper()].value) == str(_cell_value(v)) for r, v in (cells or {}).items())
        return ToolResult(True, f"Updated sheet '{ws.title}' of {p.name}: {changed} change(s); backup {saved}.",
                          {"path": str(p), "backup": str(saved)}, ok, "re-opened and checked the cells" if ok else "")

    @tool(reg, "edit_word_document", "Change an existing Word (.docx) file: replace text (keeps the paragraph's style) "
                                     "and/or append a Markdown section at the end. The file is backed up first.",
          {"path": {"type": "string"},
           "replace": {"type": "array", "items": {"type": "object"},
                       "description": "[{old: 'text', new: 'text'}, ...]"},
           "append_markdown": {"type": "string"}},
          ["path"], risk=lambda a: doc_risk(resolve(a.get("path", ""))),
          summary=lambda a: f"Edit Word document {resolve(a.get('path', ''))}")
    def edit_word_document(ctx: ToolContext, path: str, replace: list | None = None,
                           append_markdown: str = "") -> ToolResult:
        import docx

        p = readable(path)
        if isinstance(p, ToolResult):
            return p
        if p.suffix.lower() != ".docx":
            return ToolResult(False, "edit_word_document works on .docx files.", recoverable=True)
        try:
            _guard_write(p)
        except PermissionError as e:
            return ToolResult(False, str(e))
        d = docx.Document(str(p))
        paragraphs = list(d.paragraphs)
        for table in d.tables:
            for row in table.rows:
                for cell in row.cells:
                    paragraphs += cell.paragraphs
        counts = []
        for item in replace or []:
            old, new = str(item.get("old", "")), str(item.get("new", ""))
            if not old:
                continue
            n = 0
            for par in paragraphs:
                if old not in par.text:
                    continue
                runs = [r for r in par.runs if old in r.text]
                if runs:                                  # inside one run: formatting kept exactly
                    for r in runs:
                        n += r.text.count(old)
                        r.text = r.text.replace(old, new)
                else:                                     # spans runs: keep the first run's formatting
                    n += par.text.count(old)
                    full = par.text.replace(old, new)
                    for k, r in enumerate(par.runs):
                        r.text = full if k == 0 else ""
            counts.append((old, n))
        missing = [o for o, n in counts if n == 0]
        if missing and not append_markdown and all(n == 0 for _, n in counts):
            return ToolResult(False, f"Not found in {p.name}: {', '.join(repr(m[:40]) for m in missing)}",
                              recoverable=True)
        if append_markdown:
            markdown_to_docx(append_markdown, d)
        saved = backup_document(p)
        d.save(str(p))
        text, _ = read_docx(p)
        ok = all(str(i.get("new", "")) in text for i in (replace or []) if dict(counts).get(str(i.get("old", ""))))
        parts = [f"replaced {o[:30]!r} ×{n}" for o, n in counts if n]
        if append_markdown:
            parts.append("appended a section")
        if missing:
            parts.append("not found: " + ", ".join(repr(m[:30]) for m in missing))
        return ToolResult(True, f"Edited {p.name}: " + "; ".join(parts) + f". Backup {saved}.",
                          {"path": str(p), "backup": str(saved)}, ok, "re-read shows the new text" if ok else "")

    @tool(reg, "pdf_tools", "Work with PDF files: merge several into one, extract pages into a new PDF, or rotate "
                            "pages. Never changes the input files; writes a new output file.",
          {"action": {"type": "string", "enum": ["merge", "extract", "rotate"]},
           "inputs": {"type": "array", "items": {"type": "string"}}, "pages": {"type": "string"},
           "degrees": {"type": "integer", "enum": [90, 180, 270]}, "output": {"type": "string"}},
          ["action", "inputs", "output"], risk=lambda a: doc_risk(resolve(a.get("output", "") or "x.pdf")),
          summary=lambda a: f"PDF {a.get('action')} -> {resolve(a.get('output', '') or 'x.pdf')}")
    def pdf_tools(ctx: ToolContext, action: str, inputs: list, output: str, pages: str = "",
                  degrees: int = 90) -> ToolResult:
        from pypdf import PdfReader, PdfWriter

        out = resolve(output)
        if out.suffix.lower() != ".pdf":
            out = out.with_suffix(".pdf")
        srcs = []
        for s in inputs or []:
            p = readable(s)
            if isinstance(p, ToolResult):
                return p
            if p.suffix.lower() != ".pdf":
                return ToolResult(False, f"{p.name} isn't a PDF.", recoverable=True)
            srcs.append(p)
        if not srcs:
            return ToolResult(False, "Give at least one input PDF.", recoverable=True)
        if any(out == s for s in srcs):
            return ToolResult(False, "The output must be a new file, not one of the inputs.", recoverable=True)
        try:
            _guard_write(out)
        except PermissionError as e:
            return ToolResult(False, str(e))
        w = PdfWriter()
        try:
            if action == "merge":
                for s in srcs:
                    for page in PdfReader(str(s)).pages:
                        w.add_page(page)
            elif action in ("extract", "rotate"):
                r = PdfReader(str(srcs[0]))
                chosen = set(parse_pages(pages, len(r.pages)))
                for i, page in enumerate(r.pages):
                    if action == "extract":
                        if i in chosen:
                            w.add_page(page)
                    else:
                        added = w.add_page(page)
                        if i in chosen:
                            added.rotate(int(degrees) % 360)
            else:
                return ToolResult(False, "action must be merge, extract or rotate", recoverable=True)
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        if not len(w.pages):
            return ToolResult(False, "No pages selected.", recoverable=True)
        saved = backup_document(out) if out.exists() else None
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "wb") as fh:
            w.write(fh)
        n = len(PdfReader(str(out)).pages)
        ok = n == len(w.pages)
        return ToolResult(True, f"Wrote {out} ({n} page(s))" + (f"; old file saved to {saved}" if saved else "") + ".",
                          {"path": str(out), "pages": n}, ok, "re-opened, page count matches" if ok else "")


DOCUMENTS = ["read_document", "search_documents", "create_document", "create_spreadsheet", "edit_spreadsheet",
             "edit_word_document", "pdf_tools"]

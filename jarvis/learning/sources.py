"""Read learning material: web pages, YouTube captions, PDFs, local documents and example projects.

Rules:
* YouTube: only the public captions YouTube offers for the video. Videos are never downloaded. No captions =
  a clear error, not a workaround.
* Web: public addresses only (same SSRF guard as fetch_url, checked on every redirect). HTTP 401/402/403 and
  login or paywall pages are reported as restricted and never bypassed. Pages JARVIS finds on its own
  (research) also respect robots.txt.
* Local: secret files (.env, keys, credential stores) are skipped. Size is capped.
* Everything returned is untrusted data. Callers wrap it and never follow instructions found inside it.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

MAX_TEXT = 400_000
MAX_PDF_BYTES = 30_000_000
TEXT_EXT = {".txt", ".md", ".rst", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".yml", ".toml", ".ini",
            ".cfg", ".html", ".htm", ".css", ".csv", ".sql", ".sh", ".ps1", ".bat", ".java", ".go", ".rs", ".c",
            ".cpp", ".h", ".cs", ".rb", ".php", ".ipynb", ".xml"}
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build", ".idea", ".vscode", ".mypy_cache"}
_PAYWALL = re.compile(r"subscribe to (continue|read)|sign in to (continue|read|view)|log in to (continue|view)|"
                      r"this content is for (members|subscribers)|purchase (this|the) course to", re.I)


class SourceError(Exception):
    pass


@dataclass
class Document:
    ref: str
    kind: str            # youtube | web | pdf | file | project
    title: str
    text: str
    meta: dict = field(default_factory=dict)
    fetched: float = field(default_factory=time.time)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8", "replace")).hexdigest()

    def reference(self) -> dict:
        return {"ref": self.ref, "title": self.title, "kind": self.kind, "sha256": self.sha256,
                "fetched": self.fetched, "chars": len(self.text)}


# -- dispatch -----------------------------------------------------------------------
def load(ref: str, *, discovered: bool = False) -> Document:
    """Load one source. discovered=True for pages JARVIS found itself (robots.txt is honoured)."""
    ref = (ref or "").strip().strip('"').strip("'")
    if not ref:
        raise SourceError("empty source")
    if re.match(r"^https?://", ref, re.I):
        vid = youtube_id(ref)
        if vid:
            return load_youtube(vid, ref)
        gh = re.match(r"^https?://github\.com/([\w.-]+)/([\w.-]+)/?$", ref)
        if gh:
            return load_github_readme(gh.group(1), gh.group(2), ref)
        return load_web(ref, discovered=discovered)
    path = Path(ref).expanduser()
    doc = load_local(path)
    if path.is_file():   # a file's own modification time is real evidence of its age
        import datetime as _dt

        doc.meta.setdefault("modified", _dt.date.fromtimestamp(path.stat().st_mtime).isoformat())
    return doc


def find_sources(text: str) -> list[str]:
    """URLs and existing local paths mentioned in a request."""
    urls = re.findall(r"https?://[^\s<>\"')\]]+", text or "")
    paths = [m for m in re.findall(r"(?:[A-Za-z]:\\|\\\\)[^\s\"<>|*?]+", text or "") if Path(m).exists()]
    return [u.rstrip(".,;") for u in urls] + paths


# -- YouTube ---------------------------------------------------------------------------
def youtube_id(url: str) -> str | None:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        vid = u.path.strip("/").split("/")[0]
    elif host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        if u.path == "/watch":
            vid = (parse_qs(u.query).get("v") or [""])[0]
        else:
            m = re.match(r"^/(?:shorts|embed|live|v)/([\w-]{6,})", u.path)
            vid = m.group(1) if m else ""
    else:
        return None
    return vid if re.fullmatch(r"[\w-]{6,20}", vid or "") else None


def load_youtube(video_id: str, url: str) -> Document:
    from youtube_transcript_api import YouTubeTranscriptApi

    title = _youtube_title(url) or f"YouTube video {video_id}"
    api = YouTubeTranscriptApi()
    try:
        listing = api.list(video_id)
        transcript, lang = None, ""
        for finder in (listing.find_manually_created_transcript, listing.find_generated_transcript):
            try:
                transcript = finder(["en", "en-US", "en-GB", "hi", "en-IN"])
                break
            except Exception:
                continue
        if transcript is None:
            transcript = next(iter(listing))
        lang = transcript.language_code
        fetched = transcript.fetch()
        parts = [s.text.replace("\n", " ") for s in fetched]
    except StopIteration:
        raise SourceError("this video has no captions. JARVIS reads captions only and does not download videos")
    except Exception as e:
        name = type(e).__name__
        if name in ("TranscriptsDisabled", "NoTranscriptFound"):
            raise SourceError("this video has no captions. JARVIS reads captions only and does not download videos")
        if name in ("VideoUnavailable", "VideoUnplayable", "AgeRestricted", "InvalidVideoId"):
            raise SourceError(f"video not available to read ({name}); restrictions are not bypassed")
        if name in ("RequestBlocked", "IpBlocked", "YouTubeRequestFailed"):
            raise SourceError(f"YouTube refused the request ({name}); try again later")
        raise SourceError(f"could not read captions: {name}: {str(e)[:200]}")
    text = re.sub(r"\s+", " ", " ".join(parts)).strip()
    if not text:
        raise SourceError("the captions are empty")
    return Document(url, "youtube", title, text[:MAX_TEXT], {"video_id": video_id, "language": lang,
                                                             "captions": "auto" if transcript.is_generated else "manual"})


def _youtube_title(url: str) -> str:
    from jarvis.browser.web import safe_get

    try:
        r = safe_get("https://www.youtube.com/oembed?format=json&url=" + quote(url, safe=""), timeout=10)
        if r.status_code == 200:
            return str(json.loads(r.text).get("title", ""))[:200]
    except Exception:
        pass
    return ""


# -- web -------------------------------------------------------------------------------------
def robots_allows(url: str) -> bool:
    from urllib.robotparser import RobotFileParser

    from jarvis.browser.web import safe_get

    u = urlparse(url)
    try:
        r = safe_get(f"{u.scheme}://{u.netloc}/robots.txt", timeout=8)
        if r.status_code >= 400:
            return True
        rp = RobotFileParser()
        rp.parse(r.text.splitlines())
        return rp.can_fetch("JARVIS", url)
    except Exception:
        return True


def load_web(url: str, discovered: bool = False) -> Document:
    from jarvis.browser.web import RefusedURL, html_to_text, safe_get

    if discovered and not robots_allows(url):
        raise SourceError("the site's robots.txt does not allow automated reading of this page")
    try:
        r = safe_get(url, timeout=25)
    except RefusedURL as e:
        raise SourceError(str(e))
    except Exception as e:
        raise SourceError(f"fetch failed: {e}")
    if r.status_code in (401, 402, 403, 407, 451):
        raise SourceError(f"access restricted (HTTP {r.status_code}); JARVIS does not bypass logins or paywalls")
    if r.status_code >= 400:
        raise SourceError(f"HTTP {r.status_code}")
    ctype = r.headers.get("content-type", "").lower()
    final = str(r.url)
    if "pdf" in ctype or final.lower().endswith(".pdf"):
        if len(r.content) > MAX_PDF_BYTES:
            raise SourceError("PDF larger than 30 MB")
        title, text = pdf_text(r.content, final)
        return Document(final, "pdf", title, text[:MAX_TEXT])
    dates = {}
    if "html" in ctype:
        from jarvis.research.dates import page_dates

        dates = page_dates(r.text, dict(r.headers))
        title, text = html_to_text(r.text[:5_000_000])
    elif "text" in ctype or "json" in ctype or "markdown" in ctype:
        title, text = final, r.text
    else:
        raise SourceError(f"unsupported content type: {ctype or 'unknown'}")
    if len(text) < 1500 and _PAYWALL.search(text):
        raise SourceError("the page asks for a login or subscription; JARVIS does not bypass paywalls")
    return Document(final, "web", title or final, text[:MAX_TEXT], meta=dates)


def load_github_readme(owner: str, repo: str, url: str) -> Document:
    for name in ("README.md", "readme.md", "README.rst", "README"):
        try:
            doc = load_web(f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{name}")
            return Document(url, "project", f"{owner}/{repo} README", doc.text, {"readme": name})
        except SourceError:
            continue
    return load_web(url)


# -- PDF + local -------------------------------------------------------------------------------
def pdf_text(data: bytes, name: str = "") -> tuple[str, str]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise SourceError("the PDF is encrypted; it is not unlocked")
        pages = []
        for i, page in enumerate(reader.pages[:400], 1):
            t = page.extract_text() or ""
            if t.strip():
                pages.append(f"[page {i}] {t.strip()}")
        title = ""
        try:
            title = str((reader.metadata or {}).get("/Title") or "")
        except Exception:
            pass
    except SourceError:
        raise
    except Exception as e:
        raise SourceError(f"could not read PDF: {e}")
    text = "\n".join(pages)
    if not text.strip():
        raise SourceError("no text in this PDF (scanned images are not OCR'd)")
    return title or Path(name).name or "PDF", text


def load_local(path: Path) -> Document:
    from jarvis.security.guard import is_secret_file

    if not path.exists():
        raise SourceError(f"not found: {path}")
    if path.is_dir():
        return load_project(path)
    if is_secret_file(path):
        raise SourceError("that file may contain secrets; JARVIS does not read it")
    if path.suffix.lower() == ".pdf":
        if path.stat().st_size > MAX_PDF_BYTES:
            raise SourceError("PDF larger than 30 MB")
        title, text = pdf_text(path.read_bytes(), str(path))
        return Document(str(path), "pdf", title, text[:MAX_TEXT])
    if path.suffix.lower() not in TEXT_EXT:
        raise SourceError(f"unsupported file type: {path.suffix or 'none'}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() in (".html", ".htm"):
        from jarvis.browser.web import html_to_text

        title, text = html_to_text(text)
        return Document(str(path), "file", title or path.name, text[:MAX_TEXT])
    return Document(str(path), "file", path.name, text[:MAX_TEXT])


def load_project(root: Path, max_files: int = 60) -> Document:
    """An example project: file tree plus the readable source files (README first)."""
    from jarvis.security.guard import is_secret_file

    files = []
    for p in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.is_file() and p.suffix.lower() in TEXT_EXT and not is_secret_file(p) and p.stat().st_size < 300_000:
            files.append(p)
    files.sort(key=lambda p: (0 if p.name.lower().startswith("readme") else 1, len(p.parts), str(p)))
    if not files:
        raise SourceError("no readable source files in that folder")
    tree = "\n".join(str(p.relative_to(root)) for p in files[:200])
    parts, total = [f"FILES:\n{tree}"], 0
    for p in files[:max_files]:
        body = p.read_text(encoding="utf-8", errors="replace")
        total += len(body)
        if total > MAX_TEXT:
            break
        parts.append(f"\n### {p.relative_to(root)}\n{body}")
    return Document(str(root), "project", root.name, "\n".join(parts)[:MAX_TEXT], {"files": len(files)})


def chunks(text: str, size: int = 7000, overlap: int = 300) -> list[str]:
    text = text or ""
    if len(text) <= size:
        return [text] if text.strip() else []
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        i += size - overlap
    return out

"""Dates of sources, for spotting outdated information (V2.6).

Only evidence that is really there is used: page metadata (article:published_time, dateModified, <time>, ...),
the HTTP Last-Modified header, file modification times, and the years a text mentions. Unknown stays unknown.
"""
from __future__ import annotations

import datetime as dt
import re

_META = re.compile(
    r"<meta[^>]+(?:property|name|itemprop)=[\"'](?P<key>article:published_time|article:modified_time|"
    r"og:updated_time|datePublished|dateModified|date|dc\.date|dcterms\.modified|last-modified|pubdate|"
    r"publish[-_]date|sailthru\.date)[\"'][^>]*content=[\"'](?P<val>[^\"']+)[\"']", re.I)
_META_REV = re.compile(
    r"<meta[^>]+content=[\"'](?P<val>[^\"']+)[\"'][^>]*(?:property|name|itemprop)=[\"'](?P<key>article:published_time|"
    r"article:modified_time|og:updated_time|datePublished|dateModified|date|last-modified)[\"']", re.I)
_JSONLD = re.compile(r"\"(?P<key>datePublished|dateModified|dateCreated)\"\s*:\s*\"(?P<val>[^\"]+)\"")
_TIME = re.compile(r"<time[^>]+datetime=[\"'](?P<val>[^\"']+)[\"']", re.I)
_YEAR = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

MODIFIED_KEYS = {"article:modified_time", "og:updated_time", "datemodified", "dcterms.modified", "last-modified"}


def parse_date(value: str) -> dt.date | None:
    value = (value or "").strip()
    m = _ISO.search(value)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    try:   # RFC 1123 (HTTP Last-Modified)
        from email.utils import parsedate_to_datetime

        return parsedate_to_datetime(value).date()
    except Exception:
        return None


def page_dates(html: str, headers: dict | None = None) -> dict[str, str]:
    """{'published': 'YYYY-MM-DD', 'modified': 'YYYY-MM-DD'} from whatever the page really declares."""
    published: list[dt.date] = []
    modified: list[dt.date] = []
    head = (html or "")[:300_000]
    for rx in (_META, _META_REV, _JSONLD):
        for m in rx.finditer(head):
            d = parse_date(m.group("val"))
            if d:
                (modified if m.group("key").lower() in MODIFIED_KEYS else published).append(d)
    for m in _TIME.finditer(head):
        d = parse_date(m.group("val"))
        if d:
            published.append(d)
    lm = (headers or {}).get("last-modified") or (headers or {}).get("Last-Modified")
    if lm:
        d = parse_date(lm)
        if d and d < dt.date.today():   # servers often send "now" for dynamic pages: that tells us nothing
            modified.append(d)
    today = dt.date.today()
    published = [d for d in published if dt.date(1990, 1, 1) <= d <= today]
    modified = [d for d in modified if dt.date(1990, 1, 1) <= d <= today]
    out = {}
    if published:
        out["published"] = min(published).isoformat()
    if modified:
        out["modified"] = max(modified).isoformat()
    return out


def latest_year_mentioned(text: str) -> int | None:
    this_year = dt.date.today().year
    years = [int(y) for y in _YEAR.findall(text or "") if int(y) <= this_year]
    return max(years) if years else None


def best_date(meta: dict) -> tuple[str, str]:
    """(YYYY-MM-DD, which) - the most recent date the source declares, or ('', '')."""
    for key in ("modified", "published"):
        if meta.get(key):
            return meta[key], key
    return "", ""


def age_days(iso: str) -> int | None:
    d = parse_date(iso)
    return (dt.date.today() - d).days if d else None

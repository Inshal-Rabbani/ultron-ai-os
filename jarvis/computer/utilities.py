"""Everyday utilities (2.20): exact maths, unit/currency conversion, world time and date arithmetic, a dictionary,
Wikipedia and news headlines, image editing, QR codes, zip archives, disk usage, duplicate files, checksums and the
programs that start with Windows.

All free and keyless: Frankfurter (ECB exchange rates, open.er-api.com as a backup), Open-Meteo geocoding (time zones),
dictionaryapi.dev, Wikipedia's REST API and Google News RSS. Only the query is sent. Everything that comes back from the
web is wrapped as untrusted content. Nothing here deletes or overwrites: new files get a fresh name, archives are
extracted only into a new or empty folder with path-traversal and size checks.
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import math
import operator
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from jarvis.computer.files import _guard_write, _write_roots, resolve
from jarvis.core.config import WORKSPACE_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import detect_injection, is_within, wrap_untrusted
from jarvis.security.permissions import Risk

UA = {"User-Agent": "ULTRON-desktop-assistant/2.20 (personal use)"}


def _get(url: str, params: dict | None = None, timeout: float = 15) -> httpx.Response:
    r = httpx.get(url, params=params, headers=UA, timeout=timeout, follow_redirects=True)
    r.raise_for_status()
    return r


# ---- calculator -----------------------------------------------------------------------------------------------------
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {"sqrt": math.sqrt, "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x), "abs": abs, "round": round,
          "floor": math.floor, "ceil": math.ceil, "log": math.log, "log10": math.log10, "log2": math.log2,
          "ln": math.log, "exp": math.exp, "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin,
          "acos": math.acos, "atan": math.atan, "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
          "degrees": math.degrees, "radians": math.radians, "factorial": math.factorial, "gcd": math.gcd,
          "lcm": math.lcm, "min": min, "max": max, "sum": lambda *a: sum(a), "avg": lambda *a: sum(a) / len(a),
          "mean": lambda *a: sum(a) / len(a), "comb": math.comb, "perm": math.perm, "hypot": math.hypot}
_CONST = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}


def _prep(expr: str) -> str:
    s = expr.strip().lower().rstrip("=?. ")
    s = re.sub(r"^(?:what(?:'s| is)|calculate|calc|compute|evaluate|solve)\s+", "", s)
    s = s.replace("×", "*").replace("÷", "/").replace("−", "-").replace("^", "**").replace(",", "")
    s = re.sub(r"(\d)\s*x\s*(\d)", r"\1*\2", s)                     # 12 x 4
    s = re.sub(r"\b(?:times|multiplied by)\b", "*", s)
    s = re.sub(r"\b(?:divided by|over)\b", "/", s)
    s = re.sub(r"\bplus\b", "+", s)
    s = re.sub(r"\bminus\b", "-", s)
    s = re.sub(r"\bmod(?:ulo)?\b", " MOD ", s)                      # kept apart from the percent rules below
    s = re.sub(r"\bsquare root of\s+([\d.]+)", r"sqrt(\1)", s)
    # "15% of 480" -> (15/100)*480 ; "480 + 18%" -> 480*(1+18/100) ; "480 - 10%" -> 480*(1-10/100)
    s = re.sub(r"([\d.]+)\s*%\s*of\s*", r"(\1/100)*", s)
    s = re.sub(r"([\d.)]+)\s*([+-])\s*([\d.]+)\s*%", r"\1*(1\2\3/100)", s)
    s = re.sub(r"([\d.]+)\s*%", r"(\1/100)", s)
    return s.replace(" MOD ", "%")


def calculate(expr: str) -> float | int:
    """Evaluate arithmetic exactly and safely: numbers, + - * / // % **, maths functions and constants only."""
    tree = ast.parse(_prep(expr), mode="eval")

    def ev(n: ast.AST) -> Any:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and (abs(b) > 10_000 or (abs(a) > 1e6 and abs(b) > 100)):
                raise ValueError("that power is too large")
            return _BIN[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _UN:
            return _UN[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Name) and n.id in _CONST:
            return _CONST[n.id]
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS and not n.keywords:
            args = [ev(a) for a in n.args]
            if n.func.id == "factorial" and args and args[0] > 5000:
                raise ValueError("factorial is limited to 5000")
            return _FUNCS[n.func.id](*args)
        raise ValueError("only numbers, arithmetic and maths functions are allowed")

    out = ev(tree)
    if isinstance(out, float) and out.is_integer() and abs(out) < 1e15:
        return int(out)
    return out


def fmt_number(x: float | int) -> str:
    if isinstance(x, int):
        return f"{x:,}" if abs(x) < 10 ** 30 else f"{x:.6e}"
    if x != 0 and (abs(x) >= 1e15 or abs(x) < 1e-6):
        return f"{x:.6e}"
    return f"{x:,.10f}".rstrip("0").rstrip(".")


# ---- units ------------------------------------------------------------------------------------------------------------
_UNITS: dict[str, dict[str, float]] = {
    "length": {"mm": 0.001, "cm": 0.01, "m": 1, "km": 1000, "in": 0.0254, "ft": 0.3048, "yd": 0.9144,
               "mi": 1609.344, "nmi": 1852, "um": 1e-6, "nm": 1e-9},
    "mass": {"mg": 1e-6, "g": 0.001, "kg": 1, "t": 1000, "oz": 0.028349523125, "lb": 0.45359237, "st": 6.35029318,
             "ct": 0.0002, "quintal": 100, "tola": 0.0116638},
    "volume": {"ml": 0.001, "l": 1, "m3": 1000, "cl": 0.01, "tsp": 0.00492892, "tbsp": 0.0147868, "cup": 0.24,
               "floz": 0.0295735, "pt": 0.473176, "qt": 0.946353, "gal": 3.78541, "ukgal": 4.54609},
    "area": {"mm2": 1e-6, "cm2": 1e-4, "m2": 1, "km2": 1e6, "ha": 1e4, "acre": 4046.8564224, "ft2": 0.09290304,
             "in2": 0.00064516, "mi2": 2589988.110336, "yd2": 0.83612736, "bigha": 2529.29, "gaj": 0.83612736},
    "speed": {"m/s": 1, "km/h": 1 / 3.6, "mph": 0.44704, "knot": 0.514444, "ft/s": 0.3048},
    "time": {"ms": 0.001, "s": 1, "min": 60, "h": 3600, "day": 86400, "week": 604800, "month": 2629746,
             "year": 31556952},
    "data": {"bit": 0.125, "b": 1, "kb": 1000, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 1024 ** 2,
             "gib": 1024 ** 3, "tib": 1024 ** 4},
    "energy": {"j": 1, "kj": 1000, "cal": 4.184, "kcal": 4184, "wh": 3600, "kwh": 3.6e6, "btu": 1055.06},
    "pressure": {"pa": 1, "kpa": 1000, "bar": 1e5, "atm": 101325, "psi": 6894.757, "mmhg": 133.322},
    "power": {"w": 1, "kw": 1000, "hp": 745.7, "mw": 1e6},
}
_ALIASES = {
    "millimeter": "mm", "millimetre": "mm", "centimeter": "cm", "centimetre": "cm", "meter": "m", "metre": "m",
    "kilometer": "km", "kilometre": "km", "inch": "in", "inches": "in", "foot": "ft", "feet": "ft", "yard": "yd",
    "mile": "mi", "miles": "mi", "nautical mile": "nmi", "micrometer": "um", "micron": "um", "nanometer": "nm",
    "milligram": "mg", "gram": "g", "gm": "g", "kilogram": "kg", "kilo": "kg", "kgs": "kg", "tonne": "t", "ton": "t",
    "ounce": "oz", "pound": "lb", "lbs": "lb", "stone": "st", "carat": "ct",
    "milliliter": "ml", "millilitre": "ml", "liter": "l", "litre": "l", "ltr": "l", "cubic meter": "m3",
    "teaspoon": "tsp", "tablespoon": "tbsp", "cups": "cup", "fluid ounce": "floz", "fl oz": "floz", "pint": "pt",
    "quart": "qt", "gallon": "gal", "us gallon": "gal", "uk gallon": "ukgal", "imperial gallon": "ukgal",
    "square meter": "m2", "sq m": "m2", "sqm": "m2", "square kilometer": "km2", "sq km": "km2", "hectare": "ha",
    "acres": "acre", "square foot": "ft2", "square feet": "ft2", "sq ft": "ft2", "sqft": "ft2", "square inch": "in2",
    "square mile": "mi2", "square yard": "yd2", "sq yd": "yd2",
    "kmph": "km/h", "kph": "km/h", "kilometers per hour": "km/h", "miles per hour": "mph", "knots": "knot",
    "meters per second": "m/s", "mps": "m/s",
    "millisecond": "ms", "second": "s", "sec": "s", "seconds": "s", "minute": "min", "minutes": "min", "hour": "h",
    "hours": "h", "hr": "h", "hrs": "h", "days": "day", "weeks": "week", "months": "month", "years": "year", "yr": "year",
    "bits": "bit", "byte": "b", "bytes": "b", "kilobyte": "kb", "megabyte": "mb", "gigabyte": "gb", "terabyte": "tb",
    "joule": "j", "kilojoule": "kj", "calorie": "cal", "kilocalorie": "kcal", "calories": "kcal",
    "kilowatt hour": "kwh", "unit": "kwh", "units": "kwh", "watt": "w", "kilowatt": "kw", "horsepower": "hp",
    "pascal": "pa", "atmosphere": "atm",
    "celsius": "c", "°c": "c", "centigrade": "c", "fahrenheit": "f", "°f": "f", "kelvin": "k",
}


def _unit(u: str) -> str:
    s = u.strip().lower().replace("²", "2").replace("³", "3").replace("µ", "u")
    known = lambda u: u in {"c", "f", "k"} or any(u in t for t in _UNITS.values())  # noqa: E731
    for cand in (s, _ALIASES.get(s, ""), s[:-1] if s.endswith("s") else "", _ALIASES.get(s[:-1], "")):
        if cand and known(cand):
            return cand
    return s


def convert_units(value: float, src: str, dst: str) -> float:
    a, b = _unit(src), _unit(dst)
    temps = {"c", "f", "k"}
    if a in temps or b in temps:
        if not (a in temps and b in temps):
            raise ValueError(f"can't convert {src} to {dst}")
        c = value if a == "c" else (value - 32) * 5 / 9 if a == "f" else value - 273.15
        return c if b == "c" else c * 9 / 5 + 32 if b == "f" else c + 273.15
    for table in _UNITS.values():
        if a in table and b in table:
            return value * table[a] / table[b]
    known = [u for u in (a, b) if not any(u in t for t in _UNITS.values())]
    raise ValueError(f"unknown unit: {', '.join(known)}" if known else f"can't convert {src} to {dst} (different kinds)")


# ---- currency -------------------------------------------------------------------------------------------------------
_CUR = {"rupee": "INR", "rupees": "INR", "rs": "INR", "₹": "INR", "dollar": "USD", "dollars": "USD", "$": "USD",
        "euro": "EUR", "euros": "EUR", "€": "EUR", "pound": "GBP", "pounds": "GBP", "£": "GBP", "yen": "JPY",
        "¥": "JPY", "dirham": "AED", "yuan": "CNY", "riyal": "SAR", "taka": "BDT", "ruble": "RUB", "won": "KRW"}


def currency_code(c: str) -> str:
    s = c.strip()
    code = _CUR.get(s.lower(), s.upper())
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"'{c}' isn't a currency code (use e.g. USD, INR, EUR)")
    return code


def exchange_rate(src: str, dst: str) -> tuple[float, str, str]:
    """(rate, date, source). Frankfurter (ECB reference rates), then open.er-api.com."""
    a, b = currency_code(src), currency_code(dst)
    if a == b:
        return 1.0, dt.date.today().isoformat(), "same currency"
    try:
        j = _get("https://api.frankfurter.dev/v1/latest", {"base": a, "symbols": b}).json()
        if b in j.get("rates", {}):
            return float(j["rates"][b]), j.get("date", ""), "European Central Bank (Frankfurter)"
    except (httpx.HTTPError, ValueError):
        pass
    j = _get(f"https://open.er-api.com/v6/latest/{a}").json()
    if j.get("result") != "success" or b not in j.get("rates", {}):
        raise LookupError(f"no exchange rate found for {a} → {b}")
    return float(j["rates"][b]), (j.get("time_last_update_utc") or "")[:16], "ExchangeRate-API (open.er-api.com)"


# ---- time -----------------------------------------------------------------------------------------------------------
_TZ_ALIASES = {"ist": "Asia/Kolkata", "india": "Asia/Kolkata", "utc": "UTC", "gmt": "Etc/GMT", "est": "America/New_York",
               "edt": "America/New_York", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
               "cst": "America/Chicago", "mst": "America/Denver", "bst": "Europe/London", "cet": "Europe/Paris",
               "jst": "Asia/Tokyo", "aest": "Australia/Sydney", "uk": "Europe/London", "usa": "America/New_York",
               "dubai": "Asia/Dubai", "london": "Europe/London", "new york": "America/New_York", "tokyo": "Asia/Tokyo"}


def find_zone(place: str) -> tuple[str, str]:
    """(IANA zone, label) for a zone name, abbreviation or city (cities via Open-Meteo's free geocoder)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    s = place.strip()
    z = _TZ_ALIASES.get(s.lower())
    if z:
        return z, s.title() if len(s) > 4 else s.upper()
    if "/" in s or s.upper() == "UTC":
        try:
            ZoneInfo(s)
            return s, s
        except (ZoneInfoNotFoundError, ValueError):
            pass
    hits = _get("https://geocoding-api.open-meteo.com/v1/search", {"name": s, "count": 1}).json().get("results") or []
    if not hits or not hits[0].get("timezone"):
        raise LookupError(f"I couldn't find a place or time zone called '{place}'")
    h = hits[0]
    return h["timezone"], ", ".join(x for x in (h.get("name"), h.get("country")) if x)


def _offset(t: dt.datetime) -> str:
    z = t.strftime("%z")
    return f"{z[:3]}:{z[3:]}" if z else ""


def world_time(place: str, at: str = "") -> str:
    from zoneinfo import ZoneInfo

    zone, label = find_zone(place)
    z = ZoneInfo(zone)
    local = dt.datetime.now().astimezone()
    if at:
        from jarvis.integrations.mail_calendar import parse_when

        start = parse_when(at)[0]
        local = start.astimezone() if isinstance(start, dt.datetime) else local
        there = local.astimezone(z)
        return f"{local:%a %d %b %H:%M} your time is {there:%a %d %b, %H:%M} in {label} ({zone}, UTC{_offset(there)})"
    there = dt.datetime.now(z)
    diff = (there.utcoffset() - local.utcoffset()).total_seconds() / 3600
    rel = "same time as here" if diff == 0 else f"{abs(diff):g} h {'ahead of' if diff > 0 else 'behind'} you"
    return f"{label}: {there:%A %d %B, %H:%M} ({zone}; {rel})"


def _date(s: str) -> dt.date:
    s = s.strip().lower()
    if s in ("", "today", "now"):
        return dt.date.today()
    if s == "tomorrow":
        return dt.date.today() + dt.timedelta(days=1)
    if s == "yesterday":
        return dt.date.today() - dt.timedelta(days=1)
    for f in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y",
              "%B %d, %Y", "%b %d, %Y", "%d %B", "%d %b", "%B %d", "%b %d"):
        try:
            d = dt.datetime.strptime(s.title(), f).date()
            if "%Y" not in f:
                d = d.replace(year=dt.date.today().year)
            return d
        except ValueError:
            continue
    raise ValueError(f"I couldn't read the date '{s}' (use e.g. 2027-03-15 or 15 March 2027)")


def date_calc(action: str, date: str = "", other: str = "", days: int = 0, weeks: int = 0, months: int = 0,
              years: int = 0) -> str:
    a = _date(date)
    if action == "between":
        b = _date(other)
        n = (b - a).days
        wd = sum(1 for i in range(min(abs(n), 36600)) if (min(a, b) + dt.timedelta(days=i)).weekday() < 5)
        y, rem = divmod(abs(n), 365)
        extra = f" (about {y} y {rem // 30} mo)" if abs(n) > 60 else ""
        return f"{abs(n):,} days{extra} from {a:%d %b %Y} to {b:%d %b %Y}; {wd:,} of them weekdays" + \
            (" (the second date is earlier)" if n < 0 else "")
    if action == "add":
        m = a.month - 1 + months + 12 * years
        y, mo = a.year + m // 12, m % 12 + 1
        import calendar

        d = dt.date(y, mo, min(a.day, calendar.monthrange(y, mo)[1])) + dt.timedelta(days=days, weeks=weeks)
        return f"{d:%A %d %B %Y}"
    if action == "weekday":
        return f"{a:%d %B %Y} is a {a:%A} (week {a.isocalendar()[1]}, day {a.timetuple().tm_yday} of the year)"
    if action == "age":
        t = _date(other) if other else dt.date.today()
        yrs = t.year - a.year - ((t.month, t.day) < (a.month, a.day))
        nxt = a.replace(year=t.year) if (a.month, a.day) >= (t.month, t.day) else a.replace(year=t.year + 1)
        return f"{yrs} years old; next birthday in {(nxt - t).days} days ({nxt:%A %d %B %Y})"
    raise ValueError("action must be between, add, weekday or age")


# ---- web knowledge ------------------------------------------------------------------------------------------------
def define(word: str) -> str:
    try:
        j = _get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word.strip().lower())}").json()
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise LookupError(f"No dictionary entry for '{word}'.") from e
        raise
    e = j[0]
    lines = [e.get("word", word) + (f"  {e['phonetic']}" if e.get("phonetic") else "")]
    for m in e.get("meanings", [])[:4]:
        for d in m.get("definitions", [])[:2]:
            ex = f'  e.g. "{d["example"]}"' if d.get("example") else ""
            lines.append(f"({m.get('partOfSpeech', '')}) {d.get('definition', '')}{ex}")
        syn = m.get("synonyms", [])[:5]
        if syn:
            lines.append("  synonyms: " + ", ".join(syn))
    return "\n".join(lines)


def wikipedia(query: str, lang: str = "en") -> dict:
    lang = lang if re.fullmatch(r"[a-z]{2,3}", lang or "") else "en"
    s = _get(f"https://{lang}.wikipedia.org/w/rest.php/v1/search/page", {"q": query, "limit": 3}).json()
    pages = s.get("pages") or []
    if not pages:
        raise LookupError(f"Wikipedia has no article matching '{query}'.")
    key = pages[0]["key"]
    j = _get(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(key, safe='')}").json()
    return {"title": j.get("title", key), "description": j.get("description", ""), "extract": j.get("extract", ""),
            "url": (j.get("content_urls", {}).get("desktop", {}) or {}).get("page", ""),
            "others": [p.get("title") for p in pages[1:]]}


def news(topic: str = "", region: str = "IN", limit: int = 8) -> list[dict]:
    from lxml import etree

    region = region.upper() if re.fullmatch(r"[A-Za-z]{2}", region or "") else "IN"
    q = {"hl": f"en-{region}", "gl": region, "ceid": f"{region}:en"}
    url = "https://news.google.com/rss"
    if topic.strip():
        url += "/search"
        q["q"] = topic.strip()
    raw = _get(url, q).content
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=True)
    root = etree.fromstring(raw, parser)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        out.append({"title": title, "source": src, "date": (it.findtext("pubDate") or "")[:22],
                    "link": it.findtext("link") or ""})
        if len(out) >= limit:
            break
    return out


# ---- files ----------------------------------------------------------------------------------------------------------
def fresh_path(p: Path) -> Path:
    """p, or p with -1, -2 ... when it already exists: nothing is ever overwritten."""
    if not p.exists():
        return p
    for i in range(1, 1000):
        q = p.with_name(f"{p.stem}-{i}{p.suffix}")
        if not q.exists():
            return q
    raise FileExistsError(f"too many files named like {p.name}")


def _human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


IMAGE_FORMATS = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP", "bmp": "BMP", "gif": "GIF",
                 "tiff": "TIFF", "ico": "ICO", "pdf": "PDF"}


def edit_image(src: Path, action: str, out: Path | None = None, width: int = 0, height: int = 0, fmt: str = "",
               quality: int = 85, angle: float = 0, box: list[int] | None = None, percent: float = 0) -> tuple[Path, str]:
    from PIL import Image, ImageOps

    im = Image.open(src)
    im.load()
    info = f"{im.width}×{im.height} {im.format or src.suffix.upper()[1:]} {im.mode}"
    if action == "info":
        return src, f"{src.name}: {info}, {_human(src.stat().st_size)}"
    im = ImageOps.exif_transpose(im)
    ext = (fmt or src.suffix[1:]).lower().lstrip(".")
    if ext not in IMAGE_FORMATS:
        raise ValueError(f"unsupported format '{ext}' (use {', '.join(sorted(IMAGE_FORMATS))})")
    if action in ("resize", "thumbnail"):
        if percent:
            width, height = round(im.width * percent / 100), round(im.height * percent / 100)
        if not width and not height:
            raise ValueError("give width and/or height (pixels) or percent")
        w = width or round(im.width * height / im.height)          # one side given: keep the aspect ratio
        h = height or round(im.height * width / im.width)
        if action == "thumbnail":
            im.thumbnail((w, h), Image.LANCZOS)                     # fits inside w×h, never enlarges
        else:
            im = im.resize((max(1, w), max(1, h)), Image.LANCZOS)
    elif action == "crop":
        if not box or len(box) != 4:
            raise ValueError("crop needs box = [left, top, right, bottom] in pixels")
        im = im.crop(tuple(int(v) for v in box))
    elif action == "rotate":
        im = im.rotate(-angle, expand=True)                        # positive = clockwise, like photo apps
    elif action == "flip":
        im = ImageOps.mirror(im)
    elif action == "grayscale":
        im = ImageOps.grayscale(im)
    elif action not in ("convert", "compress"):
        raise ValueError("action must be info, resize, thumbnail, crop, rotate, flip, grayscale, convert or compress")
    pil_fmt = IMAGE_FORMATS[ext]
    if pil_fmt in ("JPEG", "BMP", "PDF") and im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    suffix = {"resize": "resized", "thumbnail": "thumb", "crop": "cropped", "rotate": "rotated", "flip": "flipped",
              "grayscale": "gray", "convert": "", "compress": "compressed"}[action]
    target = out or src.with_name(f"{src.stem}{'-' + suffix if suffix else ''}.{ext}")
    target = fresh_path(target)
    kw: dict[str, Any] = {}
    if pil_fmt in ("JPEG", "WEBP"):
        kw = {"quality": max(10, min(int(quality), 95)), "optimize": True}
    elif pil_fmt == "PNG":
        kw = {"optimize": True}
    im.save(target, pil_fmt, **kw)
    after = Image.open(target)
    return target, (f"{src.name} ({info}, {_human(src.stat().st_size)}) → {target.name} ({after.width}×{after.height}, "
                    f"{_human(target.stat().st_size)})")


def make_qr(text: str, out: Path) -> Path:
    import qrcode

    q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    q.add_data(text)
    q.make(fit=True)
    out = fresh_path(out)
    q.make_image(fill_color="black", back_color="white").save(out)
    return out


MAX_EXTRACT = 4 * 1024 ** 3          # 4 GB unpacked
MAX_MEMBERS = 20_000


def zip_paths(paths: list[Path], out: Path) -> tuple[Path, int]:
    out = fresh_path(out)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in paths:
            if p.is_dir():
                for f in sorted(p.rglob("*")):
                    if f.is_file() and f.resolve() != out.resolve():
                        z.write(f, Path(p.name) / f.relative_to(p))
                        n += 1
            elif p.is_file():
                z.write(p, p.name)
                n += 1
            else:
                raise FileNotFoundError(str(p))
    return out, n


def archive_members(src: Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(src) as z:
        return z.infolist()


def extract_zip(src: Path, dest: Path) -> tuple[Path, int]:
    """Extract into dest (created; must be new or empty). Refuses absolute paths, '..' escapes, zip bombs."""
    with zipfile.ZipFile(src) as z:
        members = z.infolist()
        if len(members) > MAX_MEMBERS:
            raise ValueError(f"archive has {len(members):,} entries (limit {MAX_MEMBERS:,})")
        total = sum(m.file_size for m in members)
        if total > MAX_EXTRACT:
            raise ValueError(f"archive would unpack to {_human(total)} (limit {_human(MAX_EXTRACT)})")
        packed = sum(m.compress_size for m in members) or 1
        if total > 200 * 1024 ** 2 and total / packed > 200:
            raise ValueError("archive compression ratio is suspicious (possible zip bomb); not extracted")
        if dest.exists() and any(dest.iterdir()):
            raise FileExistsError(f"{dest} isn't empty; choose a new folder")
        root = dest.resolve()
        for m in members:
            name = m.filename.replace("\\", "/")
            target = (root / name).resolve()
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or not is_within(target, [str(root)]):
                raise ValueError(f"unsafe path inside the archive: {m.filename}")
        dest.mkdir(parents=True, exist_ok=True)
        n = 0
        for m in members:
            if m.is_dir():
                continue
            z.extract(m, root)
            n += 1
    return dest, n


def scan_usage(root: Path, top: int = 15, time_limit: float = 25) -> dict:
    t0 = time.time()
    files: list[tuple[int, str]] = []
    folders: dict[str, int] = {}
    count, truncated = 0, False
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        if time.time() - t0 > time_limit or count > 500_000:
            truncated = True
            break
        rel = Path(dirpath)
        first = rel.relative_to(root).parts[0] if rel != root else "(files here)"
        for f in filenames:
            try:
                size = os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                continue
            count += 1
            files.append((size, os.path.join(dirpath, f)))
            folders[first] = folders.get(first, 0) + size
    files.sort(reverse=True)
    return {"files": files[:top], "folders": sorted(folders.items(), key=lambda kv: -kv[1])[:top],
            "total": sum(folders.values()), "count": count, "truncated": truncated}


def file_hash(p: Path, algo: str = "sha256") -> str:
    h = hashlib.new(algo)
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duplicates(root: Path, min_size: int = 1024, time_limit: float = 60) -> tuple[list[list[str]], bool]:
    t0 = time.time()
    by_size: dict[int, list[str]] = {}
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d.lower() not in {".git", "node_modules", "__pycache__", ".venv"}]
        if time.time() - t0 > time_limit / 2:
            truncated = True
            break
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                s = os.lstat(fp).st_size
            except OSError:
                continue
            if s >= min_size:
                by_size.setdefault(s, []).append(fp)
    groups: list[list[str]] = []
    for size, paths in sorted(by_size.items(), key=lambda kv: -kv[0]):
        if len(paths) < 2:
            continue
        if time.time() - t0 > time_limit:
            truncated = True
            break
        by_hash: dict[str, list[str]] = {}
        for fp in paths:
            try:
                by_hash.setdefault(file_hash(Path(fp), "sha1"), []).append(fp)
            except OSError:
                continue
        groups += [g for g in by_hash.values() if len(g) > 1]
    return groups, truncated


def startup_entries() -> list[dict]:
    import winreg

    out = []
    keys = [(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", "you"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", "all users"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "all users")]
    disabled: set[str] = set()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run") as k:
            for i in range(winreg.QueryInfoKey(k)[1]):
                name, data, _ = winreg.EnumValue(k, i)
                if isinstance(data, bytes) and data and data[0] % 2 == 1:     # 02/06 enabled, 03/07 disabled
                    disabled.add(name.lower())
    except OSError:
        pass
    for hive, path, scope in keys:
        try:
            with winreg.OpenKey(hive, path) as k:
                for i in range(winreg.QueryInfoKey(k)[1]):
                    name, cmd, _ = winreg.EnumValue(k, i)
                    out.append({"name": name, "command": str(cmd)[:200], "scope": scope,
                                "enabled": name.lower() not in disabled})
        except OSError:
            continue
    for folder, scope in ((Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup", "you"),
                          (Path(os.environ.get("PROGRAMDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\StartUp",
                           "all users")):
        if folder.is_dir():
            for f in folder.iterdir():
                if f.suffix.lower() in (".lnk", ".exe", ".bat", ".cmd", ".url"):
                    out.append({"name": f.stem, "command": str(f), "scope": scope + " (Startup folder)",
                                "enabled": True})
    return out


# ---- tools ----------------------------------------------------------------------------------------------------------
def register(reg: ToolRegistry, settings) -> None:
    roots = lambda: _write_roots(settings)  # noqa: E731

    def untrusted(ctx: ToolContext, label: str, text: str) -> str:
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(label, hits, ctx.task_id)
        return wrap_untrusted(label, text)

    def out_risk(target: Path) -> Risk:
        """A new file inside the workspace or write roots is a plain write; elsewhere it asks (like the file tools)."""
        return Risk.WRITE if is_within(target, roots()) else Risk.DESTRUCTIVE

    @tool(reg, "calculate", "Exact arithmetic - ALWAYS use this instead of doing maths in your head: + - * / ** % "
                            "(also '15% of 480', '480 + 18%', 'sqrt(2)', sin/cos/log/factorial/comb, pi, e).",
          {"expression": {"type": "string"}}, ["expression"], risk=Risk.READ,
          summary=lambda a: f"Calculate {a.get('expression')}")
    def calc_tool(ctx: ToolContext, expression: str) -> ToolResult:
        try:
            v = calculate(expression)
        except ZeroDivisionError:
            return ToolResult(False, "Division by zero.")
        except (SyntaxError, ValueError, TypeError, OverflowError) as e:
            return ToolResult(False, f"Couldn't calculate that: {e}", recoverable=True)
        return ToolResult(True, f"{expression.strip()} = {fmt_number(v)}", {"value": v}, True, "computed exactly")

    @tool(reg, "convert_units", "Convert between units: length, weight, volume, area (incl. acre, hectare, bigha, gaj), "
                                "speed, temperature, time, data size, energy, pressure, power.",
          {"value": {"type": "number"}, "from_unit": {"type": "string"}, "to_unit": {"type": "string"}},
          ["value", "from_unit", "to_unit"], risk=Risk.READ,
          summary=lambda a: f"Convert {a.get('value')} {a.get('from_unit')} to {a.get('to_unit')}")
    def convert_tool(ctx: ToolContext, value: float, from_unit: str, to_unit: str) -> ToolResult:
        try:
            v = convert_units(float(value), from_unit, to_unit)
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        return ToolResult(True, f"{fmt_number(value)} {from_unit} = {fmt_number(round(v, 6))} {to_unit}",
                          {"value": v}, True, "computed from fixed conversion factors")

    @tool(reg, "convert_currency", "Convert money between currencies at today's reference exchange rate (information "
                                   "only; it doesn't move money).",
          {"amount": {"type": "number"}, "from_currency": {"type": "string", "description": "e.g. USD, INR, EUR"},
           "to_currency": {"type": "string"}}, ["amount", "from_currency", "to_currency"], risk=Risk.READ,
          summary=lambda a: f"Convert {a.get('amount')} {a.get('from_currency')} to {a.get('to_currency')}")
    def currency_tool(ctx: ToolContext, amount: float, from_currency: str, to_currency: str) -> ToolResult:
        try:
            rate, date, source = exchange_rate(from_currency, to_currency)
        except (ValueError, LookupError, httpx.HTTPError) as e:
            return ToolResult(False, f"Couldn't get the exchange rate: {e}", recoverable=True)
        a, b = currency_code(from_currency), currency_code(to_currency)
        return ToolResult(True, f"{fmt_number(amount)} {a} = {float(amount) * rate:,.2f} {b} (1 {a} = {rate:.4f} {b}; "
                                f"{source}, {date}). Banks and cards charge a margin on top.",
                          {"rate": rate, "value": float(amount) * rate, "date": date}, True, f"rate from {source}")

    @tool(reg, "world_time", "Current time in any city, country or time zone (and the difference from the user's time), "
                             "or convert a time: place='Tokyo', at='tomorrow 6pm' gives Tokyo's time then.",
          {"place": {"type": "string"}, "at": {"type": "string", "description": "Optional local time to convert"}},
          ["place"], risk=Risk.READ, summary=lambda a: f"Time in {a.get('place')}")
    def time_tool(ctx: ToolContext, place: str, at: str = "") -> ToolResult:
        try:
            return ToolResult(True, world_time(place, at), None, True, "computed with the IANA time-zone database")
        except (LookupError, ValueError, httpx.HTTPError) as e:
            return ToolResult(False, str(e), recoverable=True)

    @tool(reg, "date_calc", "Date arithmetic: days between two dates (action=between, with weekdays), add/subtract "
                            "days/weeks/months/years (action=add; negative to subtract), the weekday of a date "
                            "(action=weekday), or age from a birth date (action=age).",
          {"action": {"type": "string", "enum": ["between", "add", "weekday", "age"]},
           "date": {"type": "string", "description": "e.g. 2027-03-15, 15 March 2027, today"},
           "other": {"type": "string", "description": "second date for between/age"},
           "days": {"type": "integer"}, "weeks": {"type": "integer"}, "months": {"type": "integer"},
           "years": {"type": "integer"}}, ["action"], risk=Risk.READ,
          summary=lambda a: f"Date calculation ({a.get('action')})")
    def date_tool(ctx: ToolContext, action: str, date: str = "", other: str = "", days: int = 0, weeks: int = 0,
                  months: int = 0, years: int = 0) -> ToolResult:
        try:
            return ToolResult(True, date_calc(action, date, other, days, weeks, months, years), None, True,
                              "computed from the calendar")
        except (ValueError, OverflowError) as e:
            return ToolResult(False, str(e), recoverable=True)

    @tool(reg, "define_word", "Dictionary: meanings, pronunciation, examples and synonyms of an English word.",
          {"word": {"type": "string"}}, ["word"], risk=Risk.READ, summary=lambda a: f"Define {a.get('word')}")
    def define_tool(ctx: ToolContext, word: str) -> ToolResult:
        try:
            text = define(word)
        except (LookupError, httpx.HTTPError, KeyError, IndexError) as e:
            return ToolResult(False, str(e) or f"No entry for '{word}'.", recoverable=True)
        return ToolResult(True, untrusted(ctx, "dictionaryapi.dev", text), None, True, "dictionary entry found")

    @tool(reg, "wikipedia", "Look up a topic, person, place or event on Wikipedia and return the article summary and "
                            "link (any language code, default en).",
          {"query": {"type": "string"}, "lang": {"type": "string", "description": "e.g. en, hi"}}, ["query"],
          risk=Risk.READ, summary=lambda a: f"Wikipedia: {a.get('query')}")
    def wiki_tool(ctx: ToolContext, query: str, lang: str = "en") -> ToolResult:
        try:
            w = wikipedia(query, lang)
        except (LookupError, httpx.HTTPError, KeyError) as e:
            return ToolResult(False, str(e), recoverable=True)
        text = f"{w['title']} - {w['description']}\n{w['extract']}\nSource: {w['url']}"
        if w["others"]:
            text += "\nOther matches: " + ", ".join(w["others"])
        return ToolResult(True, untrusted(ctx, "wikipedia.org", text), w, True, "article found")

    @tool(reg, "news_headlines", "Latest news headlines (Google News), optionally about a topic, for a country "
                                 "(2-letter code, default IN).",
          {"topic": {"type": "string"}, "region": {"type": "string"}, "limit": {"type": "integer"}}, [],
          risk=Risk.READ, summary=lambda a: f"News headlines {a.get('topic') or ''}".strip())
    def news_tool(ctx: ToolContext, topic: str = "", region: str = "IN", limit: int = 8) -> ToolResult:
        try:
            items = news(topic, region, max(1, min(int(limit or 8), 20)))
        except (httpx.HTTPError, ValueError) as e:
            return ToolResult(False, f"Couldn't fetch the news: {e}", recoverable=True)
        if not items:
            return ToolResult(False, f"No headlines found{' about ' + topic if topic else ''}.", recoverable=True)
        text = "\n".join(f"- {i['title']} ({i['source']}, {i['date']})" for i in items)
        return ToolResult(True, untrusted(ctx, "news.google.com", text), {"items": items}, True,
                          f"{len(items)} headlines")

    @tool(reg, "image_tools", "Edit an image file: info, resize (width/height or percent, keeps aspect ratio), "
                              "thumbnail, crop (box), rotate (angle, clockwise), flip, grayscale, convert (format: jpg, "
                              "png, webp, bmp, gif, ico, pdf) or compress (quality). Saves a NEW file next to the "
                              "original (never overwrites).",
          {"path": {"type": "string"},
           "action": {"type": "string", "enum": ["info", "resize", "thumbnail", "crop", "rotate", "flip", "grayscale",
                                                 "convert", "compress"]},
           "width": {"type": "integer"}, "height": {"type": "integer"}, "percent": {"type": "number"},
           "format": {"type": "string"}, "quality": {"type": "integer"}, "angle": {"type": "number"},
           "box": {"type": "array", "items": {"type": "integer"}}, "output": {"type": "string"}},
          ["path", "action"],
          risk=lambda a: Risk.READ if a.get("action") == "info" else
          out_risk(resolve(a.get("output") or a.get("path", ""))),
          summary=lambda a: f"Image {a.get('action')}: {resolve(a.get('path', ''))}")
    def image_tool(ctx: ToolContext, path: str, action: str, width: int = 0, height: int = 0, percent: float = 0,
                   format: str = "", quality: int = 85, angle: float = 0, box: list | None = None,  # noqa: A002
                   output: str = "") -> ToolResult:
        src = resolve(path)
        if not src.is_file():
            return ToolResult(False, f"Image not found: {src}", recoverable=True)
        out = resolve(output) if output else None
        if action != "info":
            _guard_write(out or src)          # never write into protected, secret or JARVIS-internal places
        try:
            target, msg = edit_image(src, action, out, int(width or 0), int(height or 0), format, int(quality or 85),
                                     float(angle or 0), box, float(percent or 0))
        except (ValueError, OSError) as e:
            return ToolResult(False, f"Image {action} failed: {e}", recoverable=True)
        if action == "info":
            return ToolResult(True, msg, None, True, "image opened")
        return ToolResult(True, msg, {"path": str(target)}, target.is_file(), "new image saved and re-opened")

    @tool(reg, "make_qr_code", "Make a QR code image from text, a link, contact or Wi-Fi details "
                               "(Wi-Fi: WIFI:T:WPA;S:<name>;P:<password>;;). Saved as PNG in the workspace.",
          {"text": {"type": "string"}, "filename": {"type": "string"}}, ["text"], risk=Risk.WRITE,
          summary=lambda a: "Make a QR code")
    def qr_tool(ctx: ToolContext, text: str, filename: str = "") -> ToolResult:
        name = re.sub(r"[^\w\- ]", "", filename or "qr-code").strip() or "qr-code"
        folder = WORKSPACE_DIR / "qr"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            out = make_qr(text, folder / f"{name}.png")
        except Exception as e:  # noqa: BLE001 - data too long etc.
            return ToolResult(False, f"Couldn't make the QR code: {e}", recoverable=True)
        return ToolResult(True, f"QR code saved: {out}", {"path": str(out)}, out.is_file(), "image saved")

    @tool(reg, "zip_files", "Compress files and/or folders into a new .zip archive (never overwrites).",
          {"paths": {"type": "array", "items": {"type": "string"}}, "output": {"type": "string",
                                                                               "description": "the .zip path"}},
          ["paths", "output"], risk=lambda a: out_risk(resolve(a.get("output", ""))),
          summary=lambda a: f"Zip {len(a.get('paths') or [])} item(s) into {resolve(a.get('output', ''))}")
    def zip_tool(ctx: ToolContext, paths: list, output: str) -> ToolResult:
        out = resolve(output if output.lower().endswith(".zip") else output + ".zip")
        _guard_write(out)
        try:
            target, n = zip_paths([resolve(p) for p in paths], out)
        except (OSError, ValueError) as e:
            return ToolResult(False, f"Zip failed: {e}", recoverable=True)
        ok = zipfile.is_zipfile(target) and len(archive_members(target)) >= n
        return ToolResult(True, f"Zipped {n} file(s) into {target} ({_human(target.stat().st_size)}).",
                          {"path": str(target), "files": n}, ok, "archive re-opened and counted")

    @tool(reg, "list_archive", "List what's inside a .zip file (names and sizes) without extracting it.",
          {"path": {"type": "string"}}, ["path"], risk=Risk.READ, summary=lambda a: f"List {a.get('path')}")
    def list_archive_tool(ctx: ToolContext, path: str) -> ToolResult:
        p = resolve(path)
        if not zipfile.is_zipfile(p):
            return ToolResult(False, f"{p} isn't a zip archive (only .zip is supported).", recoverable=True)
        ms = archive_members(p)
        files = [m for m in ms if not m.is_dir()]
        lines = [f"{m.filename}  {_human(m.file_size)}" for m in files[:60]]
        more = f"\n... and {len(files) - 60} more" if len(files) > 60 else ""
        return ToolResult(True, f"{len(files)} file(s), {_human(sum(m.file_size for m in files))} unpacked:\n" +
                          "\n".join(lines) + more, None, True, "archive read")

    @tool(reg, "extract_archive", "Extract a .zip into a new (or empty) folder; defaults to a folder named after the "
                                  "archive. Unsafe paths and zip bombs are refused; nothing is run.",
          {"path": {"type": "string"}, "destination": {"type": "string"}}, ["path"],
          risk=lambda a: out_risk(resolve(a.get("destination") or str(resolve(a.get("path", "x")).with_suffix("")))),
          summary=lambda a: f"Extract {resolve(a.get('path', ''))}")
    def extract_tool(ctx: ToolContext, path: str, destination: str = "") -> ToolResult:
        src = resolve(path)
        if not zipfile.is_zipfile(src):
            return ToolResult(False, f"{src} isn't a zip archive (only .zip is supported).", recoverable=True)
        dest = resolve(destination) if destination else fresh_path(src.with_suffix(""))
        _guard_write(dest)
        try:
            out, n = extract_zip(src, dest)
        except (ValueError, FileExistsError, OSError, zipfile.BadZipFile) as e:
            return ToolResult(False, f"Not extracted: {e}", recoverable=True)
        count = sum(1 for f in out.rglob("*") if f.is_file())
        return ToolResult(True, f"Extracted {n} file(s) to {out}", {"path": str(out)}, count >= n,
                          f"{count} files on disk")

    @tool(reg, "disk_usage", "What's taking up space: the biggest files and sub-folders inside a folder (default your "
                             "home folder), plus free space on that drive.",
          {"path": {"type": "string"}, "top": {"type": "integer"}}, [], risk=Risk.READ,
          summary=lambda a: f"Disk usage of {a.get('path') or '~'}")
    def usage_tool(ctx: ToolContext, path: str = "~", top: int = 12) -> ToolResult:
        import shutil

        root = resolve(path or "~")
        if not root.is_dir():
            return ToolResult(False, f"Folder not found: {root}", recoverable=True)
        r = scan_usage(root, max(3, min(int(top or 12), 40)))
        du = shutil.disk_usage(root)
        lines = [f"{root}: {_human(r['total'])} in {r['count']:,} files"
                 + (" (scan stopped early; partial)" if r["truncated"] else "")
                 + f". Drive free: {_human(du.free)} of {_human(du.total)}.", "Biggest folders:"]
        lines += [f"  {_human(s)}  {name}" for name, s in r["folders"]]
        lines.append("Biggest files:")
        lines += [f"  {_human(s)}  {p}" for s, p in r["files"]]
        return ToolResult(True, "\n".join(lines), {"total": r["total"]}, True, "folder scanned")

    @tool(reg, "find_duplicates", "Find duplicate files (identical content) in a folder, biggest first, with the space "
                                  "they waste. Read-only: deleting goes through delete_path (Recycle Bin, asks).",
          {"path": {"type": "string"}, "min_size_kb": {"type": "integer"}}, ["path"], risk=Risk.READ,
          summary=lambda a: f"Find duplicates in {a.get('path')}")
    def dup_tool(ctx: ToolContext, path: str, min_size_kb: int = 1) -> ToolResult:
        root = resolve(path)
        if not root.is_dir():
            return ToolResult(False, f"Folder not found: {root}", recoverable=True)
        groups, truncated = duplicates(root, max(0, int(min_size_kb or 0)) * 1024)
        if not groups:
            return ToolResult(True, f"No duplicate files in {root}" + (" (partial scan)" if truncated else "") + ".",
                              {"groups": []}, True, "folder scanned")
        waste = sum(os.path.getsize(g[0]) * (len(g) - 1) for g in groups)
        lines = [f"{len(groups)} set(s) of duplicates; {_human(waste)} could be freed"
                 + (" (partial scan)" if truncated else "") + ":"]
        for g in groups[:15]:
            lines.append(f"- {_human(os.path.getsize(g[0]))} × {len(g)}: " + " | ".join(g[:4]))
        return ToolResult(True, "\n".join(lines), {"groups": groups[:50]}, True, "content hashes compared")

    @tool(reg, "file_checksum", "Checksum of a file (sha256 default, or md5/sha1/sha512), optionally compared with an "
                                "expected value - e.g. to verify a download.",
          {"path": {"type": "string"}, "algorithm": {"type": "string", "enum": ["sha256", "sha1", "md5", "sha512"]},
           "expected": {"type": "string"}}, ["path"], risk=Risk.READ, summary=lambda a: f"Checksum {a.get('path')}")
    def checksum_tool(ctx: ToolContext, path: str, algorithm: str = "sha256", expected: str = "") -> ToolResult:
        p = resolve(path)
        if not p.is_file():
            return ToolResult(False, f"File not found: {p}", recoverable=True)
        algo = algorithm if algorithm in ("sha256", "sha1", "md5", "sha512") else "sha256"
        h = file_hash(p, algo)
        if expected:
            match = h.lower() == expected.strip().lower()
            return ToolResult(True, f"{algo} {h} - {'MATCHES' if match else 'DOES NOT MATCH'} the expected value.",
                              {"hash": h, "match": match}, True, "hash computed")
        return ToolResult(True, f"{algo} of {p.name}: {h}", {"hash": h}, True, "hash computed")

    @tool(reg, "startup_apps", "List the programs that start automatically with Windows (registry Run keys and Startup "
                               "folders), and whether each is enabled. Read-only: changing them is done in Task "
                               "Manager > Startup apps.",
          {}, [], risk=Risk.READ, summary=lambda a: "List startup apps")
    def startup_tool(ctx: ToolContext) -> ToolResult:
        items = startup_entries()
        if not items:
            return ToolResult(True, "No startup programs found.", {"items": []}, True, "registry read")
        lines = [f"- {i['name']} ({i['scope']}{'' if i['enabled'] else ', disabled'}): {i['command'][:90]}"
                 for i in items]
        return ToolResult(True, f"{len(items)} startup item(s):\n" + "\n".join(lines), {"items": items}, True,
                          "registry and Startup folders read")


UTILITY_TOOLS = ["calculate", "convert_units", "convert_currency", "world_time", "date_calc"]
KNOWLEDGE_TOOLS = ["define_word", "wikipedia", "news_headlines"]
FILE_UTILITY_TOOLS = ["image_tools", "make_qr_code", "zip_files", "list_archive", "extract_archive", "disk_usage",
                      "find_duplicates", "file_checksum"]

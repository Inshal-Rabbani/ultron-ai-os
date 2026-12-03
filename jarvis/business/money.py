"""Money and dates without floating-point errors: amounts are integers in minor units (cents, paise)."""
from __future__ import annotations

import datetime as dt
import re
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

SYMBOLS = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "rs": "INR", "rs.": "INR", "inr": "INR",
           "usd": "USD", "eur": "EUR", "gbp": "GBP", "jpy": "JPY", "aed": "AED", "cad": "CAD", "aud": "AUD"}
ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "ISK"}
DISPLAY = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}


class MoneyError(ValueError):
    pass


def _locale_info(lctype: int) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(85)
        ctypes.windll.kernel32.GetLocaleInfoEx(None, lctype, buf, 85)
        return buf.value
    except Exception:  # noqa: BLE001
        return ""


def default_currency() -> str:
    """The currency of the Windows region setting (a default only; each business has its own)."""
    c = _locale_info(0x15).upper()
    return c if re.fullmatch(r"[A-Z]{3}", c) else "USD"


def default_day_first() -> bool:
    pattern = _locale_info(0x1F).lower()          # e.g. 'M/d/yyyy' or 'dd-MM-yyyy'
    return pattern.find("d") < pattern.find("m") if "d" in pattern and "m" in pattern else True


def decimals(currency: str) -> int:
    return 0 if currency.upper() in ZERO_DECIMAL else 2


def to_minor(value: str | int | float | Decimal, currency: str) -> int:
    try:
        d = Decimal(str(value))
    except InvalidOperation as e:
        raise MoneyError(f"not an amount: {value!r}") from e
    q = Decimal(1).scaleb(-decimals(currency))
    return int((d.quantize(q, rounding=ROUND_HALF_UP) * (10 ** decimals(currency))).to_integral_value())


def from_minor(minor: int, currency: str) -> Decimal:
    return Decimal(minor).scaleb(-decimals(currency))


def fmt(minor: int | None, currency: str) -> str:
    if minor is None:
        return "-"
    d = from_minor(abs(minor), currency)
    n = decimals(currency)
    if currency.upper() == "INR":           # Indian grouping: 12,34,567.89
        whole, _, frac = f"{d:.{n}f}".partition(".")
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        body = (head + "," + tail if head else tail) + (f".{frac}" if n else "")
    else:
        body = f"{d:,.{n}f}"
    sym = DISPLAY.get(currency.upper())
    return ("-" if minor < 0 else "") + (f"{sym}{body}" if sym else f"{body} {currency.upper()}")


_AMOUNT = re.compile(r"^\s*(?P<sign>[-+])?\s*(?P<cur>₹|\$|€|£|¥|rs\.?|inr|usd|eur|gbp|jpy|aed|cad|aud)?\s*"
                     r"(?P<num>\d[\d,]*(?:\.\d+)?|\.\d+)\s*(?P<k>k|lakh|lakhs|lac|crore|cr|m)?\s*"
                     r"(?P<cur2>₹|\$|€|£|¥|rs\.?|inr|usd|eur|gbp|jpy|aed|cad|aud)?\s*$", re.I)
_MULT = {"k": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "crore": 10_000_000, "cr": 10_000_000,
         "m": 1_000_000}


def parse_amount(text: str, currency: str) -> int:
    """'1,200.50', '₹1,20,000', 'Rs. 500', '$12', '2.5k', '1 lakh' -> minor units in `currency`.
    A different currency symbol is an error: amounts are never converted silently."""
    m = _AMOUNT.match(str(text or ""))
    if not m:
        raise MoneyError(f"not an amount: {text!r}")
    cur = (m.group("cur") or m.group("cur2") or "").lower()
    if cur and SYMBOLS.get(cur, cur.upper()) != currency.upper():
        raise MoneyError(f"{text!r} is in {SYMBOLS.get(cur, cur.upper())}, but this business uses {currency.upper()}; "
                         "JARVIS does not convert currencies")
    value = Decimal(m.group("num").replace(",", ""))
    if m.group("k"):
        value *= _MULT[m.group("k").lower()]
    minor = to_minor(value, currency)
    return -minor if m.group("sign") == "-" else minor


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], 1)}


def parse_date(text: str, day_first: bool | None = None, today: dt.date | None = None) -> dt.date:
    """ISO, d/m/y or m/d/y (day_first decides when both are possible), '3 Dec', 'Dec 3 2026', 'today',
    'yesterday'. Raises MoneyError rather than guessing wildly."""
    s = str(text or "").strip().lower().rstrip(".,")
    today = today or dt.date.today()
    if s in ("", "today"):
        return today
    if s == "yesterday":
        return today - dt.timedelta(days=1)
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[t ].*)?", s)
    if m:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        if a > 12:
            d, mo = a, b
        elif b > 12:
            d, mo = b, a
        else:
            first = default_day_first() if day_first is None else day_first
            d, mo = (a, b) if first else (b, a)
        return dt.date(y, mo, d)
    m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3})[a-z]*\.?(?:,?\s+(\d{4}))?", s) or None
    if m:
        d, mon, y = int(m.group(1)), m.group(2), m.group(3)
    else:
        m = re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", s)
        if not m:
            raise MoneyError(f"not a date: {text!r}")
        mon, d, y = m.group(1), int(m.group(2)), m.group(3)
    if mon not in MONTHS:
        raise MoneyError(f"not a date: {text!r}")
    date = dt.date(int(y) if y else today.year, MONTHS[mon], d)
    if not y and date > today + dt.timedelta(days=31):      # "28 Dec" said in January means last December
        date = date.replace(year=date.year - 1)
    return date

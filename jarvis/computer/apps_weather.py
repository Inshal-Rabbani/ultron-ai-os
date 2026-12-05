"""Apps and weather (2.14).

Apps: Windows' own package manager (winget, community source only) finds, installs, updates and uninstalls programs.
Installing or updating runs an installer (risk execute: asks unless obey mode); uninstalling is destructive. Packages
come from winget's reviewed manifests with checked installer hashes; nothing is downloaded from arbitrary links.

Weather: Open-Meteo (free, no key, no account). Only the city name or coordinates are sent.
"""
from __future__ import annotations

import re
import subprocess

import httpx

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk

NO_WINDOW = 0x08000000
_ID = re.compile(r"^[A-Za-z0-9][\w.+-]{1,100}$")


def _winget(args: list[str], timeout: float = 120) -> tuple[int, str]:
    r = subprocess.run(["winget", *args, "--disable-interactivity"], capture_output=True, timeout=timeout,
                       creationflags=NO_WINDOW)
    out = (r.stdout or b"").decode("utf-8", "replace")
    return r.returncode, out


def parse_table(out: str) -> list[dict]:
    """winget's fixed-width table -> rows of {name, id, version, ...} (column starts come from the header)."""
    lines = [ln.rstrip("\r") for ln in out.splitlines()]
    sep = next((i for i, ln in enumerate(lines) if ln.startswith("---")), None)
    if sep is None or sep == 0:
        return []
    # progress spinners ("\r - \r\b") can precede the header on the same line
    header = lines[sep - 1].split("\r")[-1].lstrip(" \b-\\|/")
    cols = [(m.start(), m.group().strip().lower()) for m in re.finditer(r"\S+(?: \S+)*", header)]
    rows = []
    for ln in lines[sep + 1:]:
        if not ln.strip() or ln.startswith("<") or "upgrades available" in ln.lower() or "package(s)" in ln.lower():
            continue
        row = {}
        for k, (start, name) in enumerate(cols):
            end = cols[k + 1][0] if k + 1 < len(cols) else None
            row[name] = ln[start:end].strip() if start < len(ln) else ""
        if row.get("id"):
            rows.append(row)
    return rows


def search(query: str, count: int = 5) -> list[dict]:
    code, out = _winget(["search", query, "--source", "winget", "--count", str(count)])
    return parse_table(out)


def resolve(name: str) -> dict | None:
    """Best package for 'vlc', 'google chrome' or an exact id ('VideoLAN.VLC')."""
    rows = search(name, 8)
    low = name.lower().strip()
    for r in rows:
        if r["id"].lower() == low or r.get("name", "").lower() == low:
            return r
    for r in rows:
        if "moniker" in r.get("match", "").lower() and low in r.get("match", "").lower():
            return r
    return rows[0] if rows else None


def installed(name: str) -> list[dict]:
    code, out = _winget(["list", "--query", name])
    return parse_table(out)


def upgrades() -> list[dict]:
    code, out = _winget(["upgrade", "--source", "winget"])
    return [r for r in parse_table(out) if r.get("available")]


def install(pkg_id: str) -> tuple[bool, str]:
    code, out = _winget(["install", "--id", pkg_id, "--exact", "--source", "winget", "--silent",
                         "--accept-package-agreements", "--accept-source-agreements"], timeout=1200)
    return code == 0, out


def upgrade(pkg_id: str | None) -> tuple[bool, str]:
    target = ["--all"] if not pkg_id else ["--id", pkg_id, "--exact"]
    code, out = _winget(["upgrade", *target, "--source", "winget", "--silent", "--accept-package-agreements",
                         "--accept-source-agreements"], timeout=3600)
    return code == 0, out


def uninstall(pkg_id: str) -> tuple[bool, str]:
    code, out = _winget(["uninstall", "--id", pkg_id, "--exact", "--silent"], timeout=900)
    return code == 0, out


def _tail(out: str) -> str:
    keep = [ln.strip() for ln in out.splitlines() if ln.strip() and not set(ln.strip()) <= set("-\\|/ █▒")]
    return " | ".join(keep[-3:])[:300]


# ---- weather ------------------------------------------------------------------------------------------------------
CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog", 51: "light drizzle",
         53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain",
         67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers",
         81: "rain showers", 82: "violent rain showers", 85: "snow showers", 86: "snow showers", 95: "thunderstorm",
         96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def weather(city: str) -> dict:
    g = httpx.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1}, timeout=15)
    g.raise_for_status()
    hits = g.json().get("results") or []
    if not hits:
        raise LookupError(f"I couldn't find a place called '{city}'")
    p = hits[0]
    f = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=15, params={
        "latitude": p["latitude"], "longitude": p["longitude"], "timezone": "auto", "forecast_days": 3,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"})
    f.raise_for_status()
    j = f.json()
    return {"place": ", ".join(x for x in (p.get("name"), p.get("admin1"), p.get("country")) if x),
            "current": j["current"], "daily": j["daily"]}


def weather_text(w: dict) -> str:
    c, d = w["current"], w["daily"]
    lines = [f"{w['place']}: {c['temperature_2m']:.0f}°C (feels {c['apparent_temperature']:.0f}°C), "
             f"{CODES.get(c['weather_code'], 'unknown')}, humidity {c['relative_humidity_2m']}%, wind "
             f"{c['wind_speed_10m']:.0f} km/h."]
    for i, day in enumerate(d["time"][:3]):
        label = ("Today", "Tomorrow")[i] if i < 2 else day
        lines.append(f"{label}: {d['temperature_2m_min'][i]:.0f}-{d['temperature_2m_max'][i]:.0f}°C, "
                     f"{CODES.get(d['weather_code'][i], 'unknown')}, rain chance {d['precipitation_probability_max'][i]}%.")
    return "\n".join(lines)


def register(reg: ToolRegistry) -> None:
    @tool(reg, "find_app", "Search Windows' package manager (winget) for a program to install; also shows whether it "
                           "is installed.",
          {"query": {"type": "string"}}, ["query"], risk=Risk.READ, summary=lambda a: f"Find app {a.get('query')}")
    def find_app(ctx: ToolContext, query: str) -> ToolResult:
        rows = search(query, 6)
        if not rows:
            return ToolResult(False, f"winget found nothing for '{query}'.", recoverable=True)
        return ToolResult(True, "\n".join(f"{r.get('name')} · {r['id']} · {r.get('version', '')}" for r in rows),
                          {"results": rows})

    @tool(reg, "install_app", "Install a program with winget (e.g. 'vlc', 'google chrome', '7zip', or an exact id like "
                              "'VideoLAN.VLC'). Silent install; accepts the package's licence.",
          {"name": {"type": "string"}}, ["name"], risk=Risk.EXECUTE,
          summary=lambda a: f"Install {a.get('name')} with winget (accepts its licence)")
    def install_app(ctx: ToolContext, name: str) -> ToolResult:
        pkg = resolve(name)
        if not pkg or not _ID.match(pkg["id"]):
            return ToolResult(False, f"winget has no package for '{name}'.", recoverable=True)
        ok, out = install(pkg["id"])
        if not ok and "already installed" in out.lower():
            return ToolResult(True, f"{pkg.get('name')} is already installed.", {"id": pkg["id"]}, True, "winget")
        check = installed(pkg["id"]) if ok else []
        verified = any(r["id"].lower() == pkg["id"].lower() for r in check)
        return ToolResult(ok, (f"Installed {pkg.get('name')} ({pkg['id']} {pkg.get('version', '')})." if ok else
                               f"Install of {pkg['id']} failed: {_tail(out)}"), {"id": pkg["id"]},
                          verified if ok else None, "found in winget's installed list" if verified else "")

    @tool(reg, "update_apps", "List available app updates, or update one app (by name or id) or all apps with winget.",
          {"action": {"type": "string", "enum": ["list", "one", "all"]}, "name": {"type": "string"}}, ["action"],
          risk=lambda a: Risk.READ if a.get("action") == "list" else Risk.EXECUTE,
          summary=lambda a: "List app updates" if a.get("action") == "list" else
          f"Update {'all apps' if a.get('action') == 'all' else a.get('name')} with winget")
    def update_apps(ctx: ToolContext, action: str, name: str = "") -> ToolResult:
        if action == "list":
            ups = upgrades()
            return ToolResult(True, "\n".join(f"{r.get('name')}: {r.get('version')} -> {r.get('available')}" for r in ups)
                              or "Everything is up to date.", {"updates": ups})
        pkg_id = None
        if action == "one":
            pkg = resolve(name) if name else None
            if not pkg:
                return ToolResult(False, f"winget has no package for '{name}'.", recoverable=True)
            pkg_id = pkg["id"]
        ok, out = upgrade(pkg_id)
        return ToolResult(ok, ("Updated " + (pkg_id or "all apps") + ".") if ok else f"Update failed: {_tail(out)}")

    @tool(reg, "uninstall_app", "Uninstall a program with winget (by name or exact id).",
          {"name": {"type": "string"}}, ["name"], risk=Risk.DESTRUCTIVE, summary=lambda a: f"Uninstall {a.get('name')}")
    def uninstall_app(ctx: ToolContext, name: str) -> ToolResult:
        rows = installed(name)
        if not rows:
            return ToolResult(False, f"No installed program matches '{name}'.", recoverable=True)
        pkg = rows[0]
        ok, out = uninstall(pkg["id"])
        still = any(r["id"] == pkg["id"] for r in installed(pkg["id"])) if ok else True
        return ToolResult(ok and not still, f"Uninstalled {pkg.get('name')}." if ok and not still else
                          f"Uninstall of {pkg.get('name')} failed: {_tail(out)}", {"id": pkg["id"]},
                          (not still) if ok else None, "gone from the installed list")

    @tool(reg, "weather", "Current weather and a 3-day forecast for a city (free Open-Meteo service). Without a city, "
                          "uses the user's saved city.",
          {"city": {"type": "string"}}, [], risk=Risk.READ, summary=lambda a: f"Weather {a.get('city', '')}".strip())
    def weather_tool(ctx: ToolContext, city: str = "") -> ToolResult:
        city = (city or ctx.services.settings.get("weather.city") or "").strip()
        if not city:
            return ToolResult(False, "I don't know your city yet. Tell me once: 'my city is Mumbai'.", recoverable=True)
        try:
            w = weather(city)
        except LookupError as e:
            return ToolResult(False, str(e), recoverable=True)
        except httpx.HTTPError as e:
            return ToolResult(False, f"The weather service didn't answer: {type(e).__name__}")
        return ToolResult(True, weather_text(w), w)


APPS_WEATHER = ["find_app", "install_app", "update_apps", "uninstall_app", "weather"]

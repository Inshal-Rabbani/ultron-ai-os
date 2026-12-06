"""2.20 utilities: calculator, conversions, time and dates, dictionary / Wikipedia / news (fake HTTP), images, QR codes,
zip archives (with traversal and bomb checks), disk usage, duplicates, checksums, the quick commands and agent wiring.
No network: every web call goes to a fake httpx.get."""
import hashlib
import zipfile

import httpx
import pytest
from PIL import Image

from jarvis.agents import registry
from jarvis.computer import utilities as u
from jarvis.core import commands
from jarvis.core.tools import execute_tool
from jarvis.security.permissions import Risk


def run(j, name, **args):
    return execute_tool(j.services, name, args, "computer")


class FakeGet:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, params=None, headers=None, timeout=None, follow_redirects=None):
        self.calls.append((url, params))
        for key, (status, body) in self.routes.items():
            if key in url:
                req = httpx.Request("GET", url)
                if isinstance(body, (bytes, str)):
                    return httpx.Response(status, content=body if isinstance(body, bytes) else body.encode(),
                                          request=req)
                return httpx.Response(status, json=body, request=req)
        raise AssertionError(f"unexpected URL {url}")


# ---- maths and conversions ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("expr,want", [("15% of 480", 72), ("480 + 18%", 566.4), ("2^10", 1024), ("what is 12 x 7", 84),
                                       ("100 divided by 8", 12.5), ("square root of 81", 9), ("factorial(10)", 3628800),
                                       ("(2+3)*4 - 1", 19), ("1,000 * 3", 3000), ("10 mod 3", 1)])
def test_calculator(expr, want):
    assert u.calculate(expr) == pytest.approx(want)


@pytest.mark.parametrize("bad", ["__import__('os').system('x')", "open('f')", "2**99999", "a + 1", "[1,2]",
                                 "factorial(99999)", "().__class__"])
def test_calculator_refuses_anything_but_maths(bad):
    with pytest.raises((ValueError, SyntaxError)):
        u.calculate(bad)


def test_unit_conversions():
    assert u.convert_units(5, "km", "miles") == pytest.approx(3.10686, rel=1e-4)
    assert u.convert_units(100, "fahrenheit", "celsius") == pytest.approx(37.7778, rel=1e-4)
    assert u.convert_units(0, "c", "k") == pytest.approx(273.15)
    assert u.convert_units(1, "acre", "sq ft") == pytest.approx(43560, rel=1e-4)
    assert u.convert_units(1, "gb", "mib") == pytest.approx(953.674, rel=1e-4)
    with pytest.raises(ValueError):
        u.convert_units(1, "kg", "km")
    with pytest.raises(ValueError):
        u.convert_units(1, "c", "kg")


def test_dates():
    assert "51 days" in u.date_calc("between", "2026-12-06", "2027-01-26")
    assert u.date_calc("add", "31 January 2027", months=1) == "Sunday 28 February 2027"
    assert u.date_calc("add", "2027-03-01", days=-1).endswith("28 February 2027")
    assert "Friday" in u.date_calc("weekday", "15 august 1947")
    assert u.date_calc("age", "2000-05-10", "2026-12-06").startswith("26 years old")
    with pytest.raises(ValueError):
        u.date_calc("between", "not a date", "today")


def test_world_time_with_zone_alias_needs_no_network(monkeypatch):
    monkeypatch.setattr(httpx, "get", FakeGet({}))
    assert "Asia/Kolkata" in u.world_time("IST")
    assert "Europe/London" in u.world_time("Europe/London")


def test_world_time_city_through_geocoder(monkeypatch):
    fake = FakeGet({"geocoding-api": (200, {"results": [{"name": "Osaka", "country": "Japan",
                                                         "timezone": "Asia/Tokyo"}]})})
    monkeypatch.setattr(httpx, "get", fake)
    out = u.world_time("Osaka")
    assert out.startswith("Osaka, Japan") and "Asia/Tokyo" in out
    assert fake.calls[0][1]["name"] == "Osaka"          # only the place name is sent


def test_currency_uses_ecb_then_backup(jarvis, monkeypatch):
    monkeypatch.setattr(httpx, "get", FakeGet({"frankfurter": (200, {"date": "2026-12-04", "rates": {"INR": 90.5}})}))
    r = run(jarvis, "convert_currency", amount=100, from_currency="dollars", to_currency="inr")
    assert r.ok and "9,050.00 INR" in r.output and "European Central Bank" in r.output
    monkeypatch.setattr(httpx, "get", FakeGet({"frankfurter": (500, {}),
                                               "er-api": (200, {"result": "success", "rates": {"JPY": 150.0}})}))
    r = run(jarvis, "convert_currency", amount=2, from_currency="USD", to_currency="JPY")
    assert r.ok and "300.00 JPY" in r.output
    r = run(jarvis, "convert_currency", amount=2, from_currency="moon", to_currency="JPY")
    assert not r.ok


# ---- web knowledge (untrusted) --------------------------------------------------------------------------------------
def test_dictionary_wikipedia_news_are_wrapped_untrusted(jarvis, monkeypatch):
    rss = """<?xml version="1.0"?><rss><channel>
      <item><title>Big launch today - The Daily</title><source>The Daily</source><pubDate>Sun, 06 Dec 2026 10:00:00 GMT</pubDate><link>https://n/1</link></item>
      <item><title>Second story - Wire</title><source>Wire</source><pubDate>Sun, 06 Dec 2026 09:00:00 GMT</pubDate><link>https://n/2</link></item>
    </channel></rss>"""
    monkeypatch.setattr(httpx, "get", FakeGet({
        "dictionaryapi": (200, [{"word": "serendipity", "phonetic": "/x/", "meanings": [
            {"partOfSpeech": "noun", "definitions": [{"definition": "luck in finding good things", "example": "pure"}],
             "synonyms": ["fluke"]}]}]),
        "search/page": (200, {"pages": [{"key": "ISRO", "title": "ISRO"}, {"key": "G", "title": "Gaganyaan"}]}),
        "page/summary": (200, {"title": "ISRO", "description": "space agency", "extract": "The Indian Space Research",
                               "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/ISRO"}}}),
        "news.google.com": (200, rss)}))
    r = run(jarvis, "define_word", word="serendipity")
    assert r.ok and "luck in finding" in r.output and "<untrusted_content" in r.output
    r = run(jarvis, "wikipedia", query="isro")
    assert r.ok and "space agency" in r.output and "Gaganyaan" in r.output and "<untrusted_content" in r.output
    r = run(jarvis, "news_headlines", topic="space")
    assert r.ok and "- Big launch today (The Daily" in r.output and "<untrusted_content" in r.output


def test_news_parser_ignores_external_entities(monkeypatch):
    evil = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///c:/windows/win.ini">]>
      <rss><channel><item><title>&x;hello</title><source>S</source></item></channel></rss>"""
    monkeypatch.setattr(httpx, "get", FakeGet({"news.google.com": (200, evil)}))
    items = u.news("x")
    assert items and "fonts" not in items[0]["title"].lower() and "[" not in items[0]["title"]


def test_dictionary_unknown_word(jarvis, monkeypatch):
    monkeypatch.setattr(httpx, "get", FakeGet({"dictionaryapi": (404, {"title": "No Definitions Found"})}))
    r = run(jarvis, "define_word", word="qwzx")
    assert not r.ok and "No dictionary entry" in r.output


# ---- files -----------------------------------------------------------------------------------------------------------
@pytest.fixture
def ws(jarvis, tmp_path):
    """A folder inside the workspace (a write root), so plain writes don't need approval."""
    from jarvis.core.config import WORKSPACE_DIR
    import shutil
    import uuid

    d = WORKSPACE_DIR / "_pytest" / ("u" + uuid.uuid4().hex[:8])
    d.mkdir(parents=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_image_tools_new_files_never_overwrite(jarvis, ws):
    src = ws / "photo.png"
    Image.new("RGBA", (400, 200), (255, 0, 0, 128)).save(src)
    r = run(jarvis, "image_tools", path=str(src), action="info")
    assert r.ok and "400×200" in r.output
    r = run(jarvis, "image_tools", path=str(src), action="resize", width=100)
    assert r.ok and r.verified and Image.open(ws / "photo-resized.png").size == (100, 50)
    r = run(jarvis, "image_tools", path=str(src), action="resize", width=100)
    assert (ws / "photo-resized-1.png").exists()                     # second run gets a fresh name
    r = run(jarvis, "image_tools", path=str(src), action="convert", format="jpg", quality=70)
    assert r.ok and Image.open(ws / "photo.jpg").mode == "RGB"          # transparency flattened for JPEG
    r = run(jarvis, "image_tools", path=str(src), action="crop", box=[0, 0, 50, 40])
    assert Image.open(ws / "photo-cropped.png").size == (50, 40)
    r = run(jarvis, "image_tools", path=str(src), action="rotate", angle=90)
    assert Image.open(ws / "photo-rotated.png").size == (200, 400)
    assert Image.open(src).size == (400, 200)                           # original untouched
    r = run(jarvis, "image_tools", path=str(src), action="convert", format="exe")
    assert not r.ok


def test_qr_code(jarvis, monkeypatch, ws):
    monkeypatch.setattr(u, "WORKSPACE_DIR", ws)
    r = run(jarvis, "make_qr_code", text="https://example.com", filename="site")
    assert r.ok and r.verified and (ws / "qr" / "site.png").exists()
    assert Image.open(ws / "qr" / "site.png").size[0] > 100


def test_zip_list_extract_round_trip(jarvis, ws):
    (ws / "src" / "sub").mkdir(parents=True)
    (ws / "src" / "a.txt").write_text("alpha")
    (ws / "src" / "sub" / "b.txt").write_text("beta")
    r = run(jarvis, "zip_files", paths=[str(ws / "src")], output=str(ws / "bundle"))
    assert r.ok and r.verified and (ws / "bundle.zip").exists()
    r = run(jarvis, "list_archive", path=str(ws / "bundle.zip"))
    assert r.ok and "2 file(s)" in r.output
    r = run(jarvis, "extract_archive", path=str(ws / "bundle.zip"))
    assert r.ok and r.verified and (ws / "bundle" / "src" / "sub" / "b.txt").read_text() == "beta"
    r = run(jarvis, "extract_archive", path=str(ws / "bundle.zip"))
    assert r.ok and (ws / "bundle-1" / "src" / "a.txt").exists()       # new folder, nothing overwritten
    r = run(jarvis, "extract_archive", path=str(ws / "bundle.zip"), destination=str(ws / "src"))
    assert not r.ok and "isn't empty" in r.output


def test_extract_refuses_path_traversal(jarvis, ws):
    bad = ws / "evil.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../../escaped.txt", "x")
    r = run(jarvis, "extract_archive", path=str(bad), destination=str(ws / "out"))
    assert not r.ok and "unsafe path" in r.output
    assert not (ws.parent / "escaped.txt").exists() and not (ws / "out").exists()


def test_extract_refuses_zip_bomb(jarvis, ws, monkeypatch):
    monkeypatch.setattr(u, "MAX_EXTRACT", 1000)
    bomb = ws / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("zeros.bin", b"\0" * 5000)
    r = run(jarvis, "extract_archive", path=str(bomb), destination=str(ws / "out"))
    assert not r.ok and "limit" in r.output


def test_disk_usage_duplicates_checksum(jarvis, ws):
    (ws / "big").mkdir()
    (ws / "big" / "large.bin").write_bytes(b"x" * 50_000)
    (ws / "one.txt").write_bytes(b"same content here" * 100)
    (ws / "big" / "two.txt").write_bytes(b"same content here" * 100)
    (ws / "other.txt").write_bytes(b"different" * 200)
    r = run(jarvis, "disk_usage", path=str(ws))
    assert r.ok and "large.bin" in r.output and "big" in r.output
    r = run(jarvis, "find_duplicates", path=str(ws), min_size_kb=1)
    assert r.ok and len(r.data["groups"]) == 1 and len(r.data["groups"][0]) == 2
    want = hashlib.sha256((ws / "one.txt").read_bytes()).hexdigest()
    r = run(jarvis, "file_checksum", path=str(ws / "one.txt"), expected=want.upper())
    assert r.ok and "MATCHES" in r.output and r.data["match"]
    r = run(jarvis, "file_checksum", path=str(ws / "one.txt"), expected="00")
    assert "DOES NOT MATCH" in r.output


def test_write_risks(jarvis):
    t = jarvis.services.tools
    assert t.get("calculate").risk_for({}) == Risk.READ
    assert t.get("image_tools").risk_for({"path": "C:/Users/x/Pictures/a.png", "action": "info"}) == Risk.READ
    assert t.get("image_tools").risk_for({"path": "C:/Users/x/Pictures/a.png", "action": "resize"}) == Risk.DESTRUCTIVE
    assert t.get("extract_archive").risk_for({"path": "ws.zip"}) == Risk.WRITE           # relative = workspace


def test_startup_apps_reads_only(jarvis):
    r = run(jarvis, "startup_apps")
    assert r.ok and r.verified


# ---- commands and wiring ---------------------------------------------------------------------------------------------
class O:
    pass


@pytest.mark.parametrize("text,reply", [("15% of 480", "= 72"), ("5 km to miles", "3.106856 miles"),
                                        ("square root of 81", "= 9"), ("how many feet in 3 meters", "9.84252 feet")])
def test_instant_commands(text, reply):
    r = commands.match(O(), text)
    assert r is not None and reply in r.reply


@pytest.mark.parametrize("text,tool", [("100 usd to inr", "convert_currency"), ("time in tokyo", "world_time"),
                                       ("what time is it in new york", "world_time"),
                                       ("define serendipity", "define_word"), ("news about cricket", "news_headlines"),
                                       ("headlines", "news_headlines")])
def test_tool_commands(text, tool):
    r = commands.match(O(), text)
    assert r is not None and r.task.steps[0].tool == tool


@pytest.mark.parametrize("text", ["2026", "12/05/2026", "5 minutes", "what is the capital of france"])
def test_not_stolen_from_the_ai(text):
    assert commands.match(O(), text) is None


def test_agents_get_the_tools(jarvis):
    names = set(jarvis.services.tools.names())
    for spec in registry.AGENTS.values():
        missing = [t for t in spec.tools if t not in names]
        assert not missing, (spec.name, missing)
    orch = registry.AGENTS["orchestrator"]
    assert "calculate" in registry.select_tools(orch, "hello")
    assert "convert_currency" in registry.select_tools(orch, "how much is 50 euro in rupees")
    assert "wikipedia" in registry.select_tools(orch, "tell me about the Mughal empire")
    assert "extract_archive" in registry.select_tools(orch, "unzip the file in downloads")
    assert "startup_apps" in registry.select_tools(orch, "my laptop is slow at boot")

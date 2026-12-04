"""V2.11 command-center overview: read-only, from stored records, one broken section never hides the others."""
import time

import pytest

from jarvis.core import overview
from jarvis.core.commands import match
from jarvis.core.tools import execute_tool

KEYS = {"tasks", "agents", "insights", "learning", "research", "memory", "business", "trading", "health", "security"}


def test_empty_install_has_every_section_and_no_errors(jarvis):
    snap = overview.snapshot(jarvis.services)
    assert set(snap["sections"]) == KEYS
    for sec in snap["sections"].values():
        assert sec["status"] in overview.STATUS_ORDER and sec["headline"] != "Unavailable", sec
    t = overview.text(snap)
    assert "Trading · paper: Not used yet" in t and "Simulation only" in t
    assert "Security gate armed" in t and "No active tasks" in t


def test_figures_come_from_records(jarvis):
    s = jarvis.services
    from jarvis.business.service import get_business

    led = get_business(s).ledger
    led.add_business("Shop", "INR")
    led.add("income", "1000", "today", "sales")
    led.add("expense", "400", "today", "ads")
    led.add("income", "600", "today", source="agent", status="pending")
    s.store.add_memory("likes tea", source="agent")                  # an unapproved suggestion
    s.store.add_memory("my name is Sam", source="user", approved=True)
    s.store.add_alert("warning", "monitor", "Disk C: is 97% full") if hasattr(s.store, "add_alert") else \
        s.store.execute("INSERT INTO alerts(ts, level, source, text) VALUES (?,?,?,?)",
                    (time.time(), "warning", "monitor", "Disk C: is 97% full"))
    s.store.save_task("t1", "Do a thing", "failed", {})
    snap = overview.snapshot(s)["sections"]

    biz = snap["business"]
    assert biz["status"] == "attention"
    assert any("income ₹1,000.00" in ln and "expenses ₹400.00" in ln and "profit ₹600.00" in ln
               for ln in biz["lines"]), biz["lines"]
    assert "1 transaction(s) await your approval" in biz["lines"]      # the pending one is not counted as income

    mem = snap["memory"]
    assert mem["headline"] == "1 approved item(s)" and "1 suggestion(s) await your approval" in mem["lines"]
    assert snap["health"]["status"] == "attention" and "Disk C: is 97% full" in snap["health"]["lines"][0]
    assert snap["tasks"]["status"] == "attention" and "1 failed or interrupted" in snap["tasks"]["lines"][-1]


def test_paper_trading_reads_the_lab_database_without_network(jarvis, tmp_path):
    from jarvis.trading.lab import TradingLab

    def no_net(*a, **k):
        raise AssertionError("the overview must not fetch anything")

    lab = TradingLab(jarvis.services, tmp_path / "trading.db", http_get=no_net, price_fn=no_net)
    try:
        aid = lab.broker.create_account("Practice", cash=1000)
        sec = overview.snapshot(jarvis.services)["sections"]["trading"]
        assert sec["status"] == "ok" and sec["headline"] == "1 paper account(s)"
        assert sec["lines"][0] == "Practice: equity 1,000.00 USDT (+0.00% since start), valued just now, 0 open position(s)"
        lab.db.execute("INSERT INTO equity(account_id, ts, equity) VALUES (?,?,?)", (aid, time.time() + 1, 1050.0))
        lab.broker.halt_all("testing the kill switch", source="agent")
        sec = overview.snapshot(jarvis.services)["sections"]["trading"]
        assert sec["status"] == "warning" and sec["lines"][0].startswith("KILL SWITCH ON")
        assert any("equity 1,050.00 USDT (+5.00% since start)" in ln for ln in sec["lines"]), sec["lines"]
        assert sec["lines"][-1] == "Simulation only: no real orders exist."
    finally:
        lab.close()


def test_a_broken_section_is_reported_and_the_rest_still_come(jarvis, monkeypatch, caplog):
    def boom(s, now):
        raise RuntimeError("research db locked")

    monkeypatch.setitem(overview.SECTIONS, "research", boom)
    snap = overview.snapshot(jarvis.services)
    r = snap["sections"]["research"]
    assert r["status"] == "warning" and r["headline"] == "Unavailable" and "research db locked" in r["lines"][0]
    assert r["page"] == "Research" and len(snap["sections"]) == len(KEYS)


def test_emergency_stop_and_pending_approvals_show(jarvis):
    s = jarvis.services
    s.security.emergency_stop("test")
    try:
        snap = overview.snapshot(s)
        assert snap["stopped"] and snap["sections"]["security"]["headline"] == "EMERGENCY STOP ENGAGED"
        assert "EMERGENCY STOP IS ENGAGED" in overview.text(snap)
    finally:
        s.security.reset_stop()
    assert overview.snapshot(s)["sections"]["security"]["status"] == "ok"


def test_tool_and_command(jarvis):
    s = jarvis.services
    r = execute_tool(s, "system_overview", {"sections": ["memory", "security"]}, "assistant")
    assert r.ok and r.verified and set(r.data["sections"]) == {"memory", "security"}
    assert s.tools.get("system_overview").risk.value == "read"
    for phrase in ("overview", "Jarvis, give me an overview", "command center", "sitrep", "status of everything"):
        res = match(jarvis.orchestrator, phrase)
        assert res is not None and res.task.steps[0].tool == "system_overview", phrase
    assert match(jarvis.orchestrator, "system status").task.steps[0].tool == "system_status"   # unchanged


@pytest.mark.parametrize("key", sorted(KEYS))
def test_sections_change_nothing(jarvis, key):
    s = jarvis.services
    tables = [r["name"] for r in s.store.query("SELECT name FROM sqlite_master WHERE type='table' "
                                               "AND name NOT LIKE '%fts%' AND name NOT LIKE 'sqlite_%'")]
    before = {t: s.store.query(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in tables}
    overview.snapshot(s, only=[key])
    after = {t: s.store.query(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in tables}
    assert before == after

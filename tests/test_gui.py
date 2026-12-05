"""GUI tests (pytest-qt). Rendered off-screen so nothing appears on the desktop."""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QPushButton  # noqa: E402

from jarvis.core.tools import execute_tool  # noqa: E402


@pytest.fixture
def win(jarvis, qtbot, monkeypatch):
    from jarvis.interface import main_window
    from jarvis.interface.theme import QSS

    # never grab the real global emergency-stop hotkey from a running JARVIS
    monkeypatch.setattr(main_window.GlobalHotkey, "start", lambda self: None)
    monkeypatch.setattr(main_window.GlobalHotkey, "stop", lambda self: None)
    qtbot_app = qtbot  # noqa: F841
    from PySide6.QtWidgets import QApplication

    QApplication.instance().setStyleSheet(QSS)
    jarvis.settings.set("voice.clap_to_open", False, persist=False)  # never open the real microphone in tests
    jarvis.settings.set("voice.enabled", False, persist=False)
    w = main_window.MainWindow(jarvis)
    qtbot.addWidget(w)
    w.show()
    yield w
    # stop page refresh timers before the jarvis fixture closes the database
    from PySide6.QtCore import QTimer

    for t in w.findChildren(QTimer):
        t.stop()
    w.tray.hide()
    w.bridge.close()
    w.hide()
    w.deleteLater()
    QApplication.processEvents()


def chat_text(w):
    return w.chat.view.toPlainText()


def test_window_and_all_pages_render(win, qtbot):
    assert win.isVisible() and win.width() >= 1000
    assert win.stack.count() == 17 == len(win.nav_buttons)
    assert win.stack.currentWidget() is win.command_page       # V2.11: the command center is the landing page
    for i in range(win.stack.count()):
        win._nav(i)
        qtbot.wait(30)
        assert win.stack.currentIndex() == i and win.nav_buttons[i].isChecked()
    assert "offline" in win.provider_label.text().lower()
    assert "All systems online" in chat_text(win)


def test_chat_command_round_trip(win, qtbot):
    win.chat.input.setPlainText("help") if hasattr(win.chat.input, "setPlainText") else win.chat.input.setText("help")
    win._on_send("help", False)
    qtbot.waitUntil(lambda: "YOU" in chat_text(win) and chat_text(win).count("JARVIS") >= 2, timeout=5000)


def test_chat_escapes_html(win):
    win.chat.add("assistant", "<img src=x onerror=alert(1)> **bold** https://example.com", "research")
    text = chat_text(win)
    assert "<img src=x onerror=alert(1)>" in text  # shown literally, not rendered
    assert "**bold**" not in text and "bold" in text


def _run_in_thread(fn):
    box = {}

    def run():
        try:
            box["r"] = fn()
        except BaseException as e:  # noqa: BLE001 - inspected by the test
            box["e"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def _dialog(win, qtbot):
    qtbot.waitUntil(lambda: bool(win._approvals), timeout=5000)
    return next(iter(win._approvals.values()))


def _button(dlg, label):
    return next(b for b in dlg.findChildren(QPushButton) if b.text() == label)


def test_approval_dialog_approve(win, jarvis, qtbot, workdir):
    jarvis.security.approver = None  # real UI approval path
    f = workdir / "draft.txt"
    f.write_text("old", encoding="utf-8")
    t, box = _run_in_thread(lambda: execute_tool(jarvis.services, "write_text_file",
                                                 {"path": str(f), "content": "new", "overwrite": True}, "content"))
    dlg = _dialog(win, qtbot)
    assert "DESTRUCTIVE" in dlg.findChildren(type(dlg.countdown))[0].text() or dlg.req["risk"] == "destructive"
    assert str(f) in dlg.req["summary"]
    qtbot.mouseClick(_button(dlg, "Approve"), Qt.LeftButton)
    t.join(10)
    assert box["r"].ok and f.read_text(encoding="utf-8") == "new"
    assert not win._approvals


def test_approval_dialog_deny_is_default(win, jarvis, qtbot, workdir):
    jarvis.security.approver = None
    f = workdir / "keep.txt"
    f.write_text("keep me", encoding="utf-8")
    t, box = _run_in_thread(lambda: execute_tool(jarvis.services, "write_text_file",
                                                 {"path": str(f), "content": "x", "overwrite": True}, "content"))
    dlg = _dialog(win, qtbot)
    assert _button(dlg, "Deny").isDefault()
    qtbot.mouseClick(_button(dlg, "Deny"), Qt.LeftButton)
    t.join(10)
    assert not box["r"].ok and "Permission denied" in box["r"].output
    assert f.read_text(encoding="utf-8") == "keep me"


def test_closing_dialog_denies(win, jarvis, qtbot, workdir):
    jarvis.security.approver = None
    f = workdir / "keep2.txt"
    f.write_text("keep", encoding="utf-8")
    t, box = _run_in_thread(lambda: execute_tool(jarvis.services, "write_text_file",
                                                 {"path": str(f), "content": "x", "overwrite": True}, "content"))
    _dialog(win, qtbot).close()
    t.join(10)
    assert not box["r"].ok and f.read_text(encoding="utf-8") == "keep"


def test_emergency_stop_button_cancels_pending_approval(win, jarvis, qtbot, workdir):
    jarvis.security.approver = None
    f = workdir / "keep3.txt"
    f.write_text("keep", encoding="utf-8")
    t, box = _run_in_thread(lambda: execute_tool(jarvis.services, "write_text_file",
                                                 {"path": str(f), "content": "x", "overwrite": True}, "content"))
    _dialog(win, qtbot)
    qtbot.mouseClick(win.stop_btn, Qt.LeftButton)
    t.join(10)
    assert jarvis.security.stopped
    assert not t.is_alive() and f.read_text(encoding="utf-8") == "keep"
    assert type(box.get("e")).__name__ == "EmergencyStop"  # the waiting tool call was aborted, not approved
    qtbot.waitUntil(lambda: "RESUME" in win.stop_btn.text(), timeout=3000)
    qtbot.waitUntil(lambda: not win._approvals, timeout=3000)
    qtbot.waitUntil(lambda: "Emergency stop engaged" in chat_text(win), timeout=3000)
    # tools refuse to run while stopped
    with pytest.raises(Exception):
        execute_tool(jarvis.services, "list_windows", {}, "computer")
    qtbot.mouseClick(win.stop_btn, Qt.LeftButton)
    assert not jarvis.security.stopped
    qtbot.waitUntil(lambda: "EMERGENCY STOP" in win.stop_btn.text(), timeout=3000)


def test_close_hides_to_tray_and_clap_summons(win, jarvis, qtbot):
    jarvis.settings.set("voice.clap_greeting", False, persist=False)  # no speech in tests
    win.close()
    assert not win.isVisible()  # still running in the tray
    from jarvis.core import events

    jarvis.bus.publish(events.CLAP_DETECTED)
    qtbot.waitUntil(win.isVisible, timeout=3000)


def test_clap_greeting_in_chat(win, jarvis, qtbot, monkeypatch):
    monkeypatch.setattr(win, "_ensure_voice", lambda: False)  # no audio output in tests
    win.hide()
    win.summon("clap")
    assert win.isVisible()
    qtbot.waitUntil(lambda: any(w in chat_text(win) for w in ("At your service", "All systems online",
                                                              "You rang", "Online and ready")), timeout=3000)


def test_state_label_reflects_halt(win, jarvis, qtbot):
    jarvis.security.emergency_stop("test")
    qtbot.waitUntil(lambda: win.state_label.text() == "HALTED", timeout=3000)
    jarvis.security.reset_stop()
    qtbot.waitUntil(lambda: win.state_label.text() == "OFFLINE MODE", timeout=3000)


def test_skills_page_approval_is_a_user_action(win, jarvis, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    from jarvis.learning.library import SkillLibrary

    lib = SkillLibrary(jarvis.services.store)
    code = "def run(x):\n    return x * 2\n"
    tests = "from skill import run\n" + "".join(f"def test_{i}():\n    assert run({i}) == {2 * i}\n" for i in range(4))
    sid, v = lib.save("double it", "Double a number.", kind="code", stage="implemented", code=code, tests=tests)
    lib.record_tests(sid, v, 4, 0, "4 passed")
    lib.save("double it", "Double a number.", kind="code", stage="implemented", code=code, tests=tests, note="v2")
    lib.record_tests(sid, 2, 4, 0, "4 passed")
    page = win.skills_page
    win._nav(win.stack.indexOf(page))
    assert page.table.rowCount() == 1 and page.table.item(0, 2).text() == "verified"
    assert not page.buttons["Approve"].isEnabled()                 # nothing selected yet
    page.table.selectRow(0)
    assert page.buttons["Approve"].isEnabled() and not page.buttons["Revoke"].isEnabled()
    assert "double_it" in page.details.toPlainText() and "test_skill.py" in page.details.toPlainText()

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    page.buttons["Approve"].click()
    assert not lib.get(sid)["approved"]                             # declining the dialog changes nothing
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    page.buttons["Approve"].click()
    assert lib.get(sid)["approved"] and page.table.item(0, 7).text() == "in use"
    assert jarvis.services.store.query("SELECT 1 FROM audit_log WHERE action='skill.approve'")

    page.table.selectRow(0)
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: (a[3][0], True))
    page.buttons["Roll back…"].click()
    s = lib.get(sid)
    assert s["current_version"] == 3 and not s["approved"]           # a rollback needs approval again
    page.table.selectRow(0)
    page.buttons["Disable"].click()
    assert not lib.get(sid)["enabled"]
    page.table.selectRow(0)
    page.buttons["Delete"].click()
    assert lib.get(sid) is None and page.table.rowCount() == 0


def test_memory_page_domains_search_and_domain_deletion(win, jarvis, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    st = jarvis.store
    st.add_memory("RSI above 70 is overbought", "knowledge", approved=True)
    st.add_memory("I prefer dark mode", "preference", approved=True, source_ref="you (chat/voice)")
    page = win.memory_page
    win._nav(win.stack.indexOf(page))
    page.refresh()
    assert page.table.rowCount() == 2 and "Semantic search off" in page.search_mode.text()
    page.domain.setCurrentIndex(page.domain.findData("trading"))
    assert page.table.rowCount() == 1 and page.table.item(0, 2).text() == "Trading research"
    page.domain.setCurrentIndex(0)
    page.search.setText("dark mode")
    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=3000)
    assert "keyword only" in page.search_mode.text() and "you (chat/voice)" in page.table.item(0, 5).text()
    page.search.setText("")
    qtbot.waitUntil(lambda: page.table.rowCount() == 2, timeout=3000)

    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: (a[3][list(a[3]).index(
        next(x for x in a[3] if x.startswith("Trading research")))], True))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    page._delete_domain()
    assert st.domain_counts()["trading"] == 1                       # declined: nothing deleted
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    page._delete_domain()
    assert st.domain_counts()["trading"] == 0 and st.domain_counts()["preferences"] == 1
    assert st.query("SELECT 1 FROM audit_log WHERE action='memory.delete_domain'")


def test_research_page_lists_shows_and_deletes_reports(win, jarvis, qtbot, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from jarvis.research.engine import get_engine

    eng = get_engine(jarvis.services)
    f = tmp_path / "report.md"
    f.write_text("# Research report: csv\n## Summary\nReaders give lists [S1].\n", encoding="utf-8")
    rid = eng.reports.new("csv.reader vs DictReader", None)
    eng.reports.update(rid, status="partial", report=f.read_text(encoding="utf-8"), path=str(f),
                       sources=[{"n": 1, "ref": "https://docs.example/csv"}], flags=["[S1] published 2015-03-01"])
    page = win.research_page
    win._nav(win.stack.indexOf(page))
    assert page.table.rowCount() == 1 and page.table.item(0, 1).text() == "partial"
    assert page.table.item(0, 3).text() == "1"
    assert not page.buttons["Delete"].isEnabled()                    # nothing selected yet
    page.table.selectRow(0)
    assert "Readers give lists" in page.viewer.toPlainText() and page.buttons["Re-check sources"].isEnabled()
    page.search.setText("nothing like this")
    assert page.table.rowCount() == 0
    page.search.setText("")
    page.table.selectRow(0)
    monkeypatch.setattr("send2trash.send2trash", lambda p: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    page._delete()
    assert eng.reports.get(rid)                                       # declined: kept
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    page._delete()
    qtbot.waitUntil(lambda: page.table.rowCount() == 0, timeout=3000)
    assert eng.reports.get(rid) is None
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='research.delete'")


def test_improvements_page_shows_issues_and_needs_confirmation_to_deploy(win, jarvis, qtbot, monkeypatch, tmp_path):
    import json as _json
    import time as _time

    from PySide6.QtWidgets import QMessageBox

    from jarvis.selfimprove.engine import get_engine

    eng = get_engine(jarvis.services)
    issue = {"id": "abcd1234", "kind": "code", "severity": "low", "title": "Unused import 'os' in jarvis/x.py",
             "detail": "", "file": "jarvis/x.py", "line": 1, "count": 1, "fixable": True, "suggestion": "Remove it."}
    jarvis.store.execute("INSERT INTO health_reports VALUES (?,?,?,?,?,?)",
                         ("r1", "quick", "1 issue(s)", _json.dumps([issue]), "{}", _time.time()))
    jarvis.store.execute("INSERT INTO improvements(id, title, status, branch, diff, tests_after, created, updated) "
                         "VALUES (?,?,?,?,?,?,?,?)", ("feed0001", "Remove unused import", "ready", "improve/feed0001",
                                                      "-import os\n", _json.dumps({"summary": "3 passed"}),
                                                      _time.time(), _time.time()))
    page = win.improve_page
    win._nav(win.stack.indexOf(page))
    assert page.issues.rowCount() == 1 and page.props.rowCount() == 1
    assert "1 issue(s)" in page.report_label.text()
    page.props.selectRow(0)
    assert page.buttons["Approve && deploy"].isEnabled() and not page.buttons["Roll back"].isEnabled()
    assert "-import os" in page.prop_view.toPlainText()
    started = []
    monkeypatch.setattr(eng, "start_deploy", lambda pid, approved_by, source: started.append((pid, approved_by)))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    page._deploy()
    assert started == []                                               # declined: nothing happens
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    page._deploy()
    assert started == [("feed0001", "user")]
    assert not page.buttons["Build update"].isEnabled()               # running from source: no app update


def test_business_page_dashboard_ledger_import_and_opportunities(win, jarvis, qtbot, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    from jarvis.business.service import get_business

    svc = get_business(jarvis.services)
    svc.ledger.update_business(svc.ledger.business()["id"], currency="USD")
    page = win.business_page
    win._nav(win.stack.indexOf(page))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    page.tabs.setCurrentWidget(page.dash)
    assert page.kpi["income"].text() == "$0.00" and "nothing to report" in page.report.toPlainText()
    assert not page.dash_buttons["AI commentary (checked)"].isEnabled()

    page.tabs.setCurrentWidget(page.ledger_tab)
    assert page.add_transaction("income", "1,200", "today", "sales", "Logo job")
    assert page.add_transaction("expense", "€5", "today") is None            # wrong currency: refused, not converted
    svc.record("expense", "300", description="proposed by agent", actor="agent")
    page.status_filter.setCurrentIndex(page.status_filter.findData("pending"))
    assert page.tx_table.rowCount() == 1 and not page.tx_buttons["Approve"].isEnabled()
    page.tx_table.selectRow(0)
    assert page.tx_buttons["Approve"].isEnabled()
    page._approve()
    assert page.tx_table.rowCount() == 0 and svc.ledger.transactions(status="pending") == []

    f = tmp_path / "shop.csv"
    f.write_text("Order Date,Item,Amount\n2026-11-02,Order 1001,49.00\n2026-11-03,Refund 1001,-49.00\n",
                 encoding="utf-8")
    seen = []
    assert page.import_csv(str(f), confirm=lambda p: seen.append(p) or False) is None   # cancelled: nothing saved
    assert len(seen[0]["rows"]) == 2 and len(svc.ledger.transactions()) == 2
    assert page.import_csv(str(f), confirm=lambda p: True) == (2, 0)
    assert page.import_csv(str(f), confirm=lambda p: True) == (0, 2)                    # duplicates skipped

    page.tabs.setCurrentWidget(page.dash)
    page.period.setCurrentIndex(page.period.findData("all"))
    assert page.kpi["income"].text() == "$1,249.00" and page.kpi["expense"].text() == "$349.00"
    assert page.kpi["profit"].text() == "$900.00"
    assert page.chart_view is None or page.chart.series()

    page.tabs.setCurrentWidget(page.opp_tab)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Sell logo templates", True))
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a, **k: ("", True))
    page._new_opp()
    assert page.opp_table.rowCount() == 1
    page.opp_table.selectRow(0)
    assert "never invented" not in page.opp_view.toPlainText()
    page.assume["price"].setText("20")
    page.assume["unit_cost"].setText("2")
    page._save_opp()
    page.opp_table.selectRow(0)
    assert "Needed: units sold per month" in page.opp_view.toPlainText()
    page.assume["units_per_month"].setText("30")
    page._save_opp()
    page.opp_table.selectRow(0)
    text = page.opp_view.toPlainText()
    assert "not a forecast" in text and page.assume_src["price"].text() == "source: you"
    assert page.opp_table.item(0, 3).text() == "$540.00"
    page._suggest()                                                      # offline: says so, invents nothing
    assert "No AI model" in page.opp_view.toPlainText()
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='business.set_assumptions'")


def test_trading_page_backtest_paper_order_halt_and_resume(win, jarvis, qtbot, monkeypatch):
    import time

    from PySide6.QtWidgets import QInputDialog, QMessageBox

    from jarvis.trading.lab import TradingLab
    from tests.test_trading import FakeExchange

    ex = FakeExchange()
    lab = TradingLab(jarvis.services, ":memory:", http_get=ex,
                     price_fn=lambda s: {"price": ex.bars[s][-1]["close"], "time": time.time(), "source": "fake"})
    page = win.trading_page
    old, page.lab = page.lab, lab
    try:
        win._nav(win.stack.indexOf(page))
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

        page.tabs.setCurrentWidget(page.bt_tab)
        page.b_strat.setCurrentIndex(page.b_strat.findData("sma_cross"))
        page.b_days.setValue(500)
        r = page.run_backtest_now()
        page.show_backtest(r)
        assert "not guarantee" in page.b_text.toPlainText() and page.b_trades.rowCount() == len(r["trades"])

        page.tabs.setCurrentWidget(page.paper_tab)
        o = page.place_order("BTCUSDT", "buy", 500)
        assert o["status"] == "filled" and o["source"] == "user"
        page.refresh_paper()
        assert page.pos_table.rowCount() == 1 and page.ord_table.rowCount() == 1

        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("gui test", True))
        page._halt()
        assert lab.broker.halted() == "gui test" and page.halt_banner.isVisible()
        assert "halted" in page.place_order("BTCUSDT", "buy", 10)["reason"]
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
        page._resume()
        assert lab.broker.halted()                                   # declined: still halted
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
        page._resume()
        assert not lab.broker.halted() and not page.halt_banner.isVisible()

        page.tabs.setCurrentWidget(page.journal_tab)
        assert page.j_table.rowCount() >= 3
    finally:
        page.lab = old
        lab.close()


def test_insights_page_lists_acts_and_saves_preferences(win, jarvis, qtbot, monkeypatch):
    import time

    from PySide6.QtWidgets import QMessageBox

    s = jarvis.services
    jarvis.settings.set("proactive.quiet_hours", "", persist=False)
    s.store.add_todo("Call bank", due=time.time() - 3600)
    s.store.add_memory("likes tea", source="agent")
    page = win.insights_page
    win._nav(win.stack.indexOf(page))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    page.eng.scan(notify=False)
    page.refresh()
    titles = [page.table.item(r, 2).text() for r in range(page.table.rowCount())]
    assert "1 overdue to-do(s)" in titles and "1 memory suggestion(s) await your review" in titles
    qtbot.waitUntil(lambda: win.nav_buttons[win.stack.indexOf(page)].text().endswith("(2)"), timeout=3000)
    page.table.selectRow(titles.index("1 memory suggestion(s) await your review"))
    assert page.buttons["Accept"].isEnabled() and page.buttons["Accept"].text() == "Open Memory"
    assert "Evidence" in page.detail.toHtml()
    page._accept()
    assert win.stack.currentWidget() is win.memory_page                    # 'open' actions navigate
    win._nav(win.stack.indexOf(page))
    titles = [page.table.item(r, 2).text() for r in range(page.table.rowCount())]
    page.table.selectRow(titles.index("1 overdue to-do(s)"))
    assert not page.buttons["Accept"].isEnabled()                          # no suggested action
    page._snooze(3)
    assert page.eng.insights.list("snoozed")
    page.tabs.setCurrentWidget(page.prefs_tab)
    page.p_quiet.setText("nonsense")
    assert page.save_prefs() is False
    page.p_quiet.setText("23:00-06:00")
    page.p_scan.setValue(30)
    page.p_cats["trading"].setChecked(False)
    assert page.save_prefs()
    assert jarvis.settings.get("proactive.quiet_hours") == "23:00-06:00"
    assert jarvis.settings.get("proactive.categories.trading") is False
    assert [r["spec"] for r in s.scheduler.list() if r["action"] == "proactive_scan"] == ["1800"]
    page.tabs.setCurrentWidget(page.hist_tab)
    assert page.hist.rowCount() == 1 and page.hist.item(0, 0).text() == "done"


def test_command_center_shows_live_state_and_navigates(win, jarvis, qtbot, monkeypatch):
    s = jarvis.services
    page = win.command_page
    assert win.stack.currentWidget() is page and set(page.tiles) == {
        "tasks", "agents", "insights", "learning", "research", "memory", "business", "trading", "health", "security"}
    assert page.chips["SAFETY"].text().endswith("ARMED</b>") and "NONE" in page.chips["APPROVALS"].text()
    assert page.tiles["trading"].headline.text() in ("Not used yet", "No paper accounts")   # simulation only

    s.store.add_memory("likes tea", source="agent")                       # pending suggestion -> attention
    s.activity("research", "think", "looking something up")               # -> pulse + agents panel, via the bus
    qtbot.waitUntil(lambda: sum(page.pulse.counts) >= 1, timeout=3000)
    assert page.tiles["memory"].status == "attention"
    assert "await your approval" in page.tiles["memory"].body.text()
    assert "looking something up" in page.tiles["agents"].body.text()
    assert page.attention_count() >= 1

    s.security.emergency_stop("test")                                     # EMERGENCY_STOP event -> refresh
    try:
        qtbot.waitUntil(lambda: "HALTED" in page.chips["SAFETY"].text(), timeout=3000)
        assert page.tiles["security"].headline.text() == "EMERGENCY STOP ENGAGED"
    finally:
        s.security.reset_stop()

    qtbot.mouseClick(page.tiles["memory"], Qt.LeftButton)                 # a panel opens its page
    assert win.stack.currentWidget() is win.memory_page
    win._nav(win.stack.indexOf(page))
    page.tiles["trading"].open_btn.click()
    assert win.stack.currentWidget() is win.trading_page

    sent = []
    monkeypatch.setattr(win, "_on_send", lambda text, screen: sent.append(text))
    win._nav(win.stack.indexOf(page))
    page.command.setText("what needs my attention?")
    qtbot.keyClick(page.command, Qt.Key_Return)                           # the command line goes to the chat
    assert sent == ["what needs my attention?"] and win.stack.currentWidget() is win.chat
    assert page.command.text() == ""


def test_start_page_setting(jarvis, qtbot, monkeypatch):
    from jarvis.interface import main_window

    monkeypatch.setattr(main_window.GlobalHotkey, "start", lambda self: None)
    monkeypatch.setattr(main_window.GlobalHotkey, "stop", lambda self: None)
    jarvis.settings.set("voice.clap_to_open", False, persist=False)
    jarvis.settings.set("voice.enabled", False, persist=False)
    jarvis.settings.set("ui.start_page", "chat", persist=False)
    w = main_window.MainWindow(jarvis)
    qtbot.addWidget(w)
    try:
        assert w.stack.currentWidget() is w.chat
        assert w.settings_page.start_chat.isChecked()
    finally:
        from PySide6.QtCore import QTimer

        for t in w.findChildren(QTimer):
            t.stop()
        w.tray.hide()
        w.bridge.close()
        w.deleteLater()


def test_providers_page_lists_toggles_and_never_shows_keys(win, jarvis, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    s = jarvis.services
    page = win.providers_page
    win._nav(win.stack.indexOf(page))
    names = [page.table.item(i, 0).data(Qt.UserRole) for i in range(page.table.rowCount())]
    assert {"anthropic", "gemini", "openai", "groq", "ollama", "tavily", "duckduckgo", "elevenlabs", "piper"} <= set(names)
    row = names.index("anthropic")
    assert page.table.item(row, 2).text().lower().startswith("paid")

    monkeypatch.setenv("GEMINI_API_KEY", "AQ.test-value-that-must-never-appear-0123456789")
    page.refresh()
    shown = " ".join(page.table.item(i, j).text() for i in range(page.table.rowCount())
                     for j in range(page.table.columnCount()))
    assert "test-value-that-must-never-appear" not in shown + page.summary.text() + page.detail.text()

    page.table.selectRow(names.index("groq"))                              # turn a provider off and on again
    assert page.hub is s.extras["provider_hub"] and page.hub.enabled("groq")
    page.buttons["Turn on/off"].click()
    assert not page.hub.enabled("groq") and page.table.item(names.index("groq"), 4).text() == "off"
    page.buttons["Turn on/off"].click()
    assert page.hub.enabled("groq")

    warned = []                                                            # tests never write the real store
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("gsk_" + "x" * 40, True))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    page.buttons["Set key…"].click()
    assert warned and "turned off" in warned[0] and "gsk_" not in warned[0]

    page.order.setText("nonsense, gemini")                                 # bad order is refused, not saved
    page.order.editingFinished.emit()
    assert "nonsense" not in page.order.text() and len(warned) == 2
    page.order.setText("ollama, gemini")
    page.order.editingFinished.emit()
    assert page.hub.llm_order()[:2] == ["ollama", "gemini"]

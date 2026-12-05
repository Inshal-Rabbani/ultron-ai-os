"""Providers page (V2.12): API keys, enable/disable, connection tests, order and paid-fallback rule, usage and cost.

Keys are typed into a password field and go straight to Windows Credential Manager; this page never shows a key,
only whether one is set and where it comes from. Tests use free endpoints (no generation, search credit or
characters).
"""
from __future__ import annotations

import html
import threading
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QInputDialog,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from jarvis.integrations.providers import LLM_ORDER, PROVIDERS
from jarvis.interface import theme
from jarvis.interface.pages import page_title

COLS = ["Provider", "Used for", "Billing", "Key", "On", "Status", "Today", "Month"]
KIND = {"llm": "AI model", "search": "Web search", "voice": "Voice"}


def _usage(u: dict) -> str:
    if not u or not u.get("calls"):
        return "—"
    bits = [f"{u['calls']} call(s)"]
    tok = (u.get("tin") or 0) + (u.get("tout") or 0)
    if tok:
        bits.append(f"{tok:,} tok")
    if u.get("units") and u.get("unit_name") not in ("searches",):
        bits.append(f"{u['units']:,.0f} {u['unit_name']}")
    if u.get("cost") is not None:
        bits.append(f"~${u['cost']:.4f}")
    if u.get("errors"):
        bits.append(f"{u['errors']} failed")
    return ", ".join(bits)


class ProvidersPage(QWidget):
    tested = Signal(str)       # provider name; emitted from the test thread, handled on the UI thread

    def __init__(self, services):
        super().__init__()
        self.s = services
        self.hub = services.extras["provider_hub"]
        st = services.settings
        lay = QVBoxLayout(self)
        lay.addWidget(page_title(
            "Providers", "External services JARVIS may use. Keys are stored in Windows Credential Manager and are never "
                         "shown. Paid providers are used only when first in the order, or as a fallback if you allow "
                         "it. A Claude Pro or ChatGPT subscription does not include API credits."))
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.Interactive)     # sized to contents (plus theme padding) in refresh()
        hdr.setSectionResizeMode(5, QHeaderView.Stretch)      # status gets the room; the full text is in its tooltip
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._selected)
        lay.addWidget(self.table, 1)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.RichText)
        self.detail.setOpenExternalLinks(True)
        lay.addWidget(self.detail)

        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for label, fn in [("Set key…", self._set_key), ("Remove key", self._remove_key), ("Turn on/off", self._toggle),
                          ("Test", self._test), ("Test all", self._test_all), ("Move .env keys here", self._migrate)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            self.buttons[label] = b
        row.addStretch()
        lay.addLayout(row)

        opts = QHBoxLayout()
        opts.addWidget(QLabel("AI order:"))
        self.order = QLineEdit(", ".join(self.hub.llm_order()))
        self.order.setToolTip("Comma-separated. The first enabled provider with a key is used; the rest are fallbacks.")
        self.order.editingFinished.connect(self._save_order)
        opts.addWidget(self.order, 1)
        self.paid = QCheckBox("Allow fallback to paid providers")
        self.paid.setChecked(bool(st.get("llm.allow_paid_fallback", False)))
        self.paid.toggled.connect(lambda v: (st.set("llm.allow_paid_fallback", v), self.s.audit.record(
            "user", "provider.paid_fallback", decision="allowed" if v else "blocked"), self.refresh()))
        opts.addWidget(self.paid)
        opts.addWidget(QLabel("Web search:"))
        self.search = QComboBox()
        self.search.addItems(["auto", "tavily", "duckduckgo"])
        self.search.setCurrentText(st.get("search.engine", "auto"))
        self.search.currentTextChanged.connect(lambda v: (st.set("search.engine", v), self.refresh()))
        opts.addWidget(self.search)
        lay.addLayout(opts)
        self.summary = QLabel("")
        self.summary.setObjectName("muted")
        self.summary.setWordWrap(True)
        lay.addWidget(self.summary)
        self.tested.connect(lambda _n: self.refresh())
        self._testing: set[str] = set()
        self.refresh()

    # -- view --------------------------------------------------------------------------------------
    def current(self) -> str | None:
        r = self.table.currentRow()
        if r < 0 or not self.table.item(r, 0):
            return None
        return self.table.item(r, 0).data(Qt.UserRole)

    def refresh(self) -> None:
        keep = self.current()
        rows = self.hub.rows()
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            lt = r["last_test"]
            failed = bool(lt and not lt[0])
            status = "testing…" if r["name"] in self._testing else (
                ("test failed" if failed else "ready · tested" if lt else "ready") if r["usable"] else r["status"])
            if r["key_name"] and not r["usable"] and r["enabled"] and r["key"] == "not set":
                status = "no key"
            tip = r["status"] if not r["usable"] else status
            if lt and r["name"] not in self._testing:
                when = time.strftime('%H:%M', time.localtime(lt[2]))
                tip += f"\nTest at {when}: {'OK' if lt[0] else 'FAILED'} – {lt[1]}"
            key = {"credential manager": "stored", "environment": "from .env"}.get(r["key"], r["key"])
            vals = [r["label"], KIND[r["kind"]], r["billing_label"].replace(" (limits)", ""), key,
                    "on" if r["enabled"] else "off", status, _usage(r["today"]), _usage(r["month"])]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j == 0:
                    it.setData(Qt.UserRole, r["name"])
                if j == 2 and r["billing"] == "paid":
                    it.setForeground(Qt.GlobalColor.yellow)
                if j == 5:
                    from PySide6.QtGui import QColor

                    it.setForeground(QColor(theme.OK if r["usable"] and not failed else theme.MUTED if not r["enabled"]
                                            else theme.WARN))
                    it.setToolTip(tip)
                if j == 2:
                    it.setToolTip(r["billing_label"])
                if j == 3:
                    it.setToolTip(f"{r['key_name']}: {r['key']}" if r["key_name"] else "No key needed")
                self.table.setItem(i, j, it)
            if r["name"] == keep:
                self.table.selectRow(i)
        self.table.resizeColumnsToContents()
        for c in range(len(COLS)):
            if c != 5:
                self.table.setColumnWidth(c, self.table.columnWidth(c) + 22)
        router = self.s.router
        active = router.active_provider()
        held = router.skipped_paid() if hasattr(router, "skipped_paid") else []
        from jarvis.browser.web import search_engine

        self.summary.setText(
            f"AI in use: <b>{html.escape(router.describe())}</b>" + (f" (preferred: {router.preferred()})"
                                                                    if active and hasattr(router, "preferred") and
                                                                    router.preferred() != active.name else "")
            + (f" · held back (paid, fallback not allowed): {', '.join(held)}" if held else "")
            + f" · web search: <b>{search_engine(self.hub)}</b>")
        self.summary.setTextFormat(Qt.RichText)
        self._selected()

    def _selected(self) -> None:
        name = self.current()
        for k in ("Set key…", "Remove key", "Turn on/off", "Test"):
            self.buttons[k].setEnabled(bool(name))
        if not name:
            self.detail.setText("")
            return
        info = PROVIDERS[name]
        self.buttons["Set key…"].setEnabled(bool(info.key))
        self.buttons["Remove key"].setEnabled(bool(info.key) and self.hub.key_set(name))
        link = f" <a style='color:{theme.ACCENT}' href='{info.url}'>Get a key</a>" if info.url and info.key else ""
        self.detail.setText(f"<b>{html.escape(info.label)}</b>: {html.escape(info.note)}{link}")

    # -- actions (the user's own clicks) ---------------------------------------------------------------
    def _set_key(self) -> None:
        name = self.current()
        info = PROVIDERS.get(name or "")
        if not info or not info.key:
            return
        extra = " API credits are bought separately; a Claude Pro subscription does not include them." \
            if name == "anthropic" else ""
        key, ok = QInputDialog.getText(self, f"{info.label} API key",
                                       f"Paste the {info.label} key. It is stored in Windows Credential Manager and "
                                       f"never shown again.{extra}", QLineEdit.Password)
        if not ok or not key.strip():
            return
        from jarvis.security import credentials

        try:
            credentials.set(info.key, key.strip())
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "API key", f"Could not store the key: {type(e).__name__}: {e}"[:200])
            return
        self.hub.health.reset(name)
        if name == "anthropic":
            self.s.router.providers["anthropic"]._client = None
        self.s.audit.record("user", "credential.set", info.key, decision="stored in Credential Manager")
        self.s.router.refresh()
        self.refresh()
        self._test()

    def _remove_key(self) -> None:
        name = self.current()
        info = PROVIDERS.get(name or "")
        if not info or not info.key:
            return
        if QMessageBox.question(self, "Remove key", f"Delete the {info.label} key from Windows Credential Manager? "
                                "This can't be undone; you'd need to paste it again.") != QMessageBox.Yes:
            return
        from jarvis.security import credentials

        removed = credentials.delete(info.key)
        self.s.audit.record("user", "credential.delete", info.key, decision="deleted" if removed else "not found")
        if credentials.source(info.key) == "environment":
            QMessageBox.information(self, "Remove key", f"{info.key} is also set in .env or the environment; remove it "
                                    "there too.")
        self.s.router.refresh()
        self.refresh()

    def _toggle(self) -> None:
        name = self.current()
        if not name:
            return
        on = not self.hub.enabled(name)
        self.s.settings.set(f"providers.{name}.enabled", on)
        self.s.audit.record("user", "provider.enable" if on else "provider.disable", name)
        self.s.router.refresh()
        self.refresh()

    def _run_tests(self, names: list[str]) -> None:
        self._testing.update(names)
        self.refresh()

        def work():
            for n in names:
                try:
                    self.hub.test(n)
                finally:
                    self._testing.discard(n)
                    self.tested.emit(n)

        threading.Thread(target=work, name="provider-tests", daemon=True).start()

    def _test(self) -> None:
        name = self.current()
        if name:
            self._run_tests([name])

    def _test_all(self) -> None:
        self._run_tests(list(PROVIDERS))

    def _save_order(self) -> None:
        names = [n.strip().lower() for n in self.order.text().split(",") if n.strip()]
        bad = [n for n in names if n not in LLM_ORDER]
        if bad:
            QMessageBox.warning(self, "AI order", f"Unknown provider(s): {', '.join(bad)}. Use: {', '.join(LLM_ORDER)}")
            self.order.setText(", ".join(self.hub.llm_order()))
            return
        self.s.settings.set("llm.order", names + [n for n in LLM_ORDER if n not in names])
        self.order.setText(", ".join(self.hub.llm_order()))
        self.s.audit.record("user", "provider.order", ", ".join(self.hub.llm_order()))
        self.s.router.refresh()
        self.refresh()

    def _migrate(self) -> None:
        from jarvis.core.config import ENV_FILE
        from jarvis.security import credentials

        wanted = [p.key for p in PROVIDERS.values() if p.key]
        try:
            moved = credentials.migrate_env(ENV_FILE, wanted)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Move keys", f"Could not move the keys: {type(e).__name__}")
            return
        if moved:
            self.s.audit.record("user", "credential.migrate", ", ".join(moved), decision="moved to Credential Manager")
        QMessageBox.information(self, "Move keys", f"Moved {', '.join(moved)} from .env to Credential Manager."
                                if moved else "No provider keys found in .env.")
        self.s.router.refresh()
        self.refresh()

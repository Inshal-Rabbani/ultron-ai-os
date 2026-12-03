"""Business page (V2.8): dashboard, ledger, inventory, opportunities, experiments and customer support.

Everything entered here is the user's own action ('confirmed'). Figures shown are computed from confirmed ledger rows
only; estimates are labelled; AI text is either number-checked (commentary) or labelled as suggestions or drafts.
"""
from __future__ import annotations

import html
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableWidget,
                               QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout, QWidget)

from jarvis.business import analytics
from jarvis.business.money import default_currency, fmt
from jarvis.business.planning import LABELS, MONEY_KEYS, describe, ledger_baseline
from jarvis.business.service import ERRORS, get_business
from jarvis.interface import theme

PERIODS = [("This month", "this_month"), ("Last month", "last_month"), ("Year to date", "ytd"),
           ("Last 12 months", "last_12_months"), ("All time", "all")]
STATUS_COLOR = {"confirmed": theme.OK, "pending": theme.WARN, "void": theme.MUTED}


def _table(headers: list[str], stretch: int = 0) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().setVisible(False)
    return t


def _fill(t: QTableWidget, rows: list[list[str]], colors: dict[tuple[int, int], str] | None = None) -> None:
    t.setRowCount(len(rows))
    for i, r in enumerate(rows):
        for j, v in enumerate(r):
            it = QTableWidgetItem(str(v))
            if colors and (i, j) in colors:
                it.setForeground(QColor(colors[(i, j)]))
            t.setItem(i, j, it)


def _selected_row(t: QTableWidget) -> int:
    r = t.currentRow()
    return r if r >= 0 and t.selectionModel().isRowSelected(r, t.rootIndex()) else -1


class _Bridge(QObject):
    done = Signal(object, object)   # callback, result (delivered on the GUI thread)


class BusinessPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        self.svc = get_business(services)
        self._bridge = _Bridge()
        self._bridge.done.connect(lambda cb, res: cb(res))
        lay = QVBoxLayout(self)
        from jarvis.interface.pages import page_title

        lay.addWidget(page_title(
            "Business", "Your books, stock, opportunities and experiments. Figures come only from records you "
                        "entered, imported or approved; estimates are arithmetic on stated assumptions. JARVIS never "
                        "spends, buys, publishes or messages customers. Shop and ad platforms are not connected: "
                        "import their CSV exports."))
        top = QHBoxLayout()
        top.addWidget(QLabel("Business:"))
        self.biz = QComboBox()
        self.biz.currentIndexChanged.connect(lambda _: self.refresh())
        top.addWidget(self.biz, 1)
        self.cur_label = QLabel()
        self.cur_label.setObjectName("muted")
        top.addWidget(self.cur_label)
        for label, fn in [("New business…", self._new_business), ("Rename / currency…", self._edit_business)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            top.addWidget(b)
        lay.addLayout(top)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)
        self._build_dashboard()
        self._build_ledger()
        self._build_inventory()
        self._build_opportunities()
        self._build_experiments()
        self._build_support()
        self._rows: dict[str, list[dict]] = {}
        self.tabs.currentChanged.connect(lambda _: self.refresh())
        self.refresh()

    # -- helpers --------------------------------------------------------------------------------------
    def bid(self) -> str:
        return self.biz.currentData() or self.svc.ledger.business()["id"]

    def currency(self) -> str:
        return self.svc.ledger.business(self.bid())["currency"]

    def _bg(self, fn, cb) -> None:
        """Run fn (an AI call) off the GUI thread; cb gets the result or the exception."""
        def run():
            try:
                res = fn()
            except Exception as e:  # noqa: BLE001
                res = e
            self._bridge.done.emit(cb, res)
        threading.Thread(target=run, name="business-ai", daemon=True).start()

    def _error(self, e: Exception) -> None:
        QMessageBox.warning(self, "Business", str(e))

    def _buttons(self, specs, into: dict) -> QHBoxLayout:
        row = QHBoxLayout()
        for label, fn in specs:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            into[label] = b
        row.addStretch()
        return row

    def refresh(self) -> None:
        bs = self.svc.ledger.businesses() or [self.svc.ledger.business()]
        cur = self.biz.currentData()
        self.biz.blockSignals(True)
        self.biz.clear()
        for b in bs:
            self.biz.addItem(b["name"], b["id"])
        i = self.biz.findData(cur)
        self.biz.setCurrentIndex(i if i >= 0 else 0)
        self.biz.blockSignals(False)
        self.cur_label.setText(f"currency {self.currency()}")
        w = self.tabs.currentWidget()
        {self.dash: self.refresh_dashboard, self.ledger_tab: self.refresh_ledger, self.inv_tab: self.refresh_inventory,
         self.opp_tab: self.refresh_opportunities, self.exp_tab: self.refresh_experiments,
         self.sup_tab: self.refresh_support}.get(w, lambda: None)()

    def _new_business(self):
        name, ok = QInputDialog.getText(self, "New business", "Name:")
        if not (ok and name.strip()):
            return
        cur, ok = QInputDialog.getText(self, "New business", "Currency code (amounts are never converted):",
                                       text=default_currency())
        if ok:
            try:
                bid = self.svc.ledger.add_business(name.strip(), cur.strip().upper() or None)
                self.svc.audit("user", "add_business", bid, detail=name)
                self.refresh()
                self.biz.setCurrentIndex(self.biz.findData(bid))
            except ERRORS as e:
                self._error(e)

    def _edit_business(self):
        b = self.svc.ledger.business(self.bid())
        name, ok = QInputDialog.getText(self, "Business", "Name:", text=b["name"])
        if not ok:
            return
        cur, ok = QInputDialog.getText(self, "Business", "Currency code:", text=b["currency"])
        if ok:
            try:
                self.svc.ledger.update_business(b["id"], name.strip() or None,
                                                cur.strip().upper() if cur.strip().upper() != b["currency"] else None)
                self.svc.audit("user", "update_business", b["id"], detail={"name": name, "currency": cur})
                self.refresh()
            except ERRORS as e:
                self._error(e)

    # -- dashboard ------------------------------------------------------------------------------------
    def _build_dashboard(self):
        self.dash = QWidget()
        lay = QVBoxLayout(self.dash)
        row = QHBoxLayout()
        row.addWidget(QLabel("Period:"))
        self.period = QComboBox()
        for label, key in PERIODS:
            self.period.addItem(label, key)
        self.period.currentIndexChanged.connect(lambda _: self.refresh_dashboard())
        row.addWidget(self.period)
        row.addStretch()
        self.dash_buttons: dict = {}
        row.addLayout(self._buttons([("AI commentary (checked)", self._commentary)], self.dash_buttons))
        lay.addLayout(row)
        grid = QGridLayout()
        self.kpi: dict[str, QLabel] = {}
        for i, (key, label) in enumerate([("income", "Income"), ("expense", "Expenses"), ("profit", "Profit"),
                                          ("margin", "Margin"), ("pending", "Awaiting approval")]):
            cap = QLabel(label.upper())
            cap.setObjectName("muted")
            val = QLabel("-")
            val.setStyleSheet(f"font-size: 20px; color: {theme.ACCENT_GLOW};")
            grid.addWidget(cap, 0, i)
            grid.addWidget(val, 1, i)
            self.kpi[key] = val
        lay.addLayout(grid)
        self.chart_view = None
        try:
            from PySide6.QtCharts import QChart, QChartView
            from PySide6.QtGui import QPainter

            self.chart = QChart()
            self.chart.setBackgroundVisible(False)
            self.chart.legend().setLabelColor(QColor(theme.TEXT))
            self.chart_view = QChartView(self.chart)
            self.chart_view.setRenderHint(QPainter.Antialiasing)
            self.chart_view.setMinimumHeight(220)
            lay.addWidget(self.chart_view, 3)
        except ImportError:
            lay.addWidget(QLabel("(charts unavailable in this build)"))
        self.report = QTextBrowser()
        self.report.setObjectName("panel")
        lay.addWidget(self.report, 2)
        self.tabs.addTab(self.dash, "Dashboard")

    def refresh_dashboard(self):
        r = self.svc.report(self.period.currentData() or "this_month", self.bid())
        s, c = r["summary"], r["summary"]["currency"]
        self._last_report = r
        self.kpi["income"].setText(fmt(s["income"], c))
        self.kpi["expense"].setText(fmt(s["expense"], c))
        self.kpi["profit"].setText(fmt(s["profit"], c))
        self.kpi["profit"].setStyleSheet(f"font-size: 20px; color: {theme.OK if s['profit'] >= 0 else theme.DANGER};")
        self.kpi["margin"].setText(f"{s['margin_pct']}%" if s["margin_pct"] is not None else "-")
        self.kpi["pending"].setText(str(s["pending"]))
        self.report.setPlainText(r["text"])
        self.dash_buttons["AI commentary (checked)"].setEnabled(bool(s["rows"]))
        self._draw_chart()

    def _draw_chart(self):
        if self.chart_view is None:
            return
        from PySide6.QtCharts import QBarCategoryAxis, QBarSeries, QBarSet, QValueAxis

        start, end, _ = analytics.period("last_12_months")
        s = analytics.summary(self.svc.ledger, self.bid(), start, end, "")
        c = s["currency"]
        self.chart.removeAllSeries()
        for ax in self.chart.axes():
            self.chart.removeAxis(ax)
        months = s["months"]
        self.chart.setTitle(f"Monthly income and expenses ({c}, confirmed records)" if months else
                            "No confirmed records in the last 12 months")
        self.chart.setTitleBrush(QColor(theme.MUTED))
        if not months:
            return
        from jarvis.business.money import from_minor

        inc, exp = QBarSet("Income"), QBarSet("Expenses")
        inc.setColor(QColor(theme.OK))
        exp.setColor(QColor(theme.AMBER))
        for m in months:
            inc.append(float(from_minor(m["income"], c)))
            exp.append(float(from_minor(m["expense"], c)))
        series = QBarSeries()
        series.append(inc)
        series.append(exp)
        self.chart.addSeries(series)
        ax = QBarCategoryAxis()
        ax.append([m["month"] for m in months])
        ax.setLabelsColor(QColor(theme.TEXT))
        ay = QValueAxis()
        ay.setLabelsColor(QColor(theme.TEXT))
        ay.setLabelFormat("%.0f")
        ay.setMin(0)
        for a in (ax, ay):
            a.setGridLineColor(QColor(theme.BORDER))
            a.setLinePenColor(QColor(theme.BORDER))
        self.chart.addAxis(ax, Qt.AlignBottom)
        self.chart.addAxis(ay, Qt.AlignLeft)
        series.attachAxis(ax)
        series.attachAxis(ay)

    def _commentary(self):
        r = getattr(self, "_last_report", None)
        if not r or not r["summary"]["rows"]:
            return
        provider = self.svc.provider()
        if provider is None:
            self.report.append("\n[AI commentary unavailable: no AI model is running.]")
            return
        self.dash_buttons["AI commentary (checked)"].setEnabled(False)
        allowed = analytics.figures(r["summary"], r["previous"])
        self._bg(lambda: analytics.commentary(provider, r["text"], allowed), self._commentary_done)

    def _commentary_done(self, res):
        self.dash_buttons["AI commentary (checked)"].setEnabled(True)
        if isinstance(res, Exception):
            self.report.append(f"\n[AI commentary failed: {res}]")
            return
        text, status = res
        self.report.append(f"\nAI commentary (every number checked against the ledger):\n{text}" if text else
                           f"\n[AI commentary {status}. Only the computed figures above are shown.]")

    # -- ledger ---------------------------------------------------------------------------------------
    def _build_ledger(self):
        self.ledger_tab = QWidget()
        lay = QVBoxLayout(self.ledger_tab)
        row = QHBoxLayout()
        row.addWidget(QLabel("Show:"))
        self.status_filter = QComboBox()
        for s in ("confirmed", "pending", "void", "all"):
            self.status_filter.addItem(s, s)
        self.status_filter.currentIndexChanged.connect(lambda _: self.refresh_ledger())
        row.addWidget(self.status_filter)
        row.addStretch()
        lay.addLayout(row)
        self.tx_table = _table(["Date", "Kind", "Amount", "Category", "Description", "Counterparty", "Source",
                                "Status", "Id"], 4)
        self.tx_table.itemSelectionChanged.connect(self._tx_buttons)
        lay.addWidget(self.tx_table, 1)
        self.tx_buttons: dict = {}
        lay.addLayout(self._buttons([("Add…", self._add_tx), ("Import CSV…", self._import_csv),
                                     ("Approve", self._approve), ("Void…", self._void),
                                     ("Export CSV…", self._export)], self.tx_buttons))
        self.tabs.addTab(self.ledger_tab, "Ledger")

    def refresh_ledger(self):
        st = self.status_filter.currentData()
        rows = self.svc.ledger.transactions(self.bid(), None if st == "all" else st, limit=2000)
        self._rows["tx"] = rows
        c = self.currency()
        _fill(self.tx_table, [[t["date"], t["kind"], fmt(t["amount"], c), t["category"], t["description"],
                               t["counterparty"], t["source"], t["status"], t["id"]] for t in rows],
              {**{(i, 7): STATUS_COLOR.get(t["status"], theme.TEXT) for i, t in enumerate(rows)},
               **{(i, 2): theme.OK if t["kind"] == "income" else theme.AMBER for i, t in enumerate(rows)}})
        self._tx_buttons()

    def _tx(self) -> dict | None:
        r = _selected_row(self.tx_table)
        return self._rows.get("tx", [])[r] if r >= 0 else None

    def _tx_buttons(self):
        t = self._tx()
        self.tx_buttons["Approve"].setEnabled(bool(t and t["status"] == "pending"))
        self.tx_buttons["Void…"].setEnabled(bool(t and t["status"] != "void"))

    def _add_tx(self):
        d = QDialog(self)
        d.setWindowTitle("Add transaction")
        form = QFormLayout(d)
        kind = QComboBox()
        kind.addItems(["expense", "income"])
        amount, date, cat, desc, party = (QLineEdit() for _ in range(5))
        amount.setPlaceholderText(f"e.g. 1,250.50 ({self.currency()})")
        date.setPlaceholderText("today, yesterday, 3 Dec, 2026-12-03")
        product = QComboBox()
        product.addItem("(none)", "")
        for p in self.svc.ledger.products(self.bid()):
            product.addItem(p["name"], p["id"])
        qty = QDoubleSpinBox()
        qty.setRange(0, 1e9)
        for label, w in [("Kind", kind), ("Amount", amount), ("Date", date), ("Category", cat),
                         ("Description", desc), ("Counterparty", party), ("Product", product), ("Quantity", qty)]:
            form.addRow(label, w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        form.addRow(bb)
        if d.exec() != QDialog.Accepted:
            return
        self.add_transaction(kind.currentText(), amount.text(), date.text(), cat.text(), desc.text(), party.text(),
                             product.currentData() or None, qty.value() or None)

    def add_transaction(self, kind, amount, date="", category="", description="", counterparty="", product=None,
                        quantity=None) -> dict | None:
        try:
            t = self.svc.record(kind, amount, date, category, description, counterparty, product, quantity,
                                self.bid(), actor="user")
        except ERRORS as e:
            self._error(e)
            return None
        self.refresh()
        return t

    def _approve(self):
        t = self._tx()
        if t:
            try:
                self.svc.approve(t["id"], actor="user")
            except (PermissionError, *ERRORS) as e:
                self._error(e)
            self.refresh()

    def _void(self):
        t = self._tx()
        if not t:
            return
        reason, ok = QInputDialog.getText(self, "Void transaction", f"Void {self.svc.ledger.describe(t, self.currency())}"
                                          "?\nIt stays in the history, marked void. Reason:")
        if ok:
            try:
                self.svc.void(t["id"], reason, actor="user")
            except (PermissionError, *ERRORS) as e:
                self._error(e)
            self.refresh()

    def _import_csv(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import bank or marketplace CSV", "", "CSV files (*.csv *.txt)")
        if path:
            self.import_csv(path)

    def import_csv(self, path: str, confirm=None) -> tuple[int, int] | None:
        """Preview first; nothing is saved until the user presses Import. confirm(preview) -> bool replaces the
        dialog (tests)."""
        try:
            prev = self.svc.ledger.preview_csv(path, self.bid())
        except (OSError, *ERRORS) as e:
            self._error(e)
            return None
        ok = confirm(prev) if confirm else self._preview_dialog(prev)
        if not ok:
            return None
        if isinstance(ok, dict):          # the dialog re-parsed with a different date order
            prev = ok
        added, skipped = self.svc.import_preview(prev, self.bid())
        QMessageBox.information(self, "Import", f"Imported {added} transaction(s); skipped {skipped} "
                                                f"(duplicates or invalid).") if not confirm else None
        self.refresh()
        return added, skipped

    def _preview_dialog(self, prev: dict):
        d = QDialog(self)
        d.setWindowTitle("Import preview: nothing is saved yet")
        d.resize(900, 560)
        lay = QVBoxLayout(d)
        info = QLabel()
        info.setWordWrap(True)
        lay.addWidget(info)
        dayfirst = QCheckBox("Dates are day/month/year")
        lay.addWidget(dayfirst)
        t = _table(["Line", "Date", "Kind", "Amount", "Description", "Counterparty", "Duplicate"], 4)
        lay.addWidget(t, 1)
        state = {"prev": prev}

        def show(p):
            c = p["currency"]
            info.setText(f"{len(p['rows'])} row(s) read for {p['business']} ({c}); columns: "
                         + ", ".join(f"{k} = '{v}'" for k, v in p["mapping"].items())
                         + f". {p['duplicates']} already in the ledger (skipped)."
                         + (f" {len(p['errors'])} problem(s): " + "; ".join(p["errors"][:5]) if p["errors"] else ""))
            dayfirst.blockSignals(True)
            dayfirst.setChecked(bool(p["day_first"]) if p["day_first"] is not None else True)
            dayfirst.blockSignals(False)
            _fill(t, [[r["line"], r["date"], r["kind"], fmt(r["amount"], c), r["description"], r["counterparty"],
                       "yes" if r["duplicate"] else ""] for r in p["rows"]],
                  {(i, 6): theme.WARN for i, r in enumerate(p["rows"]) if r["duplicate"]})

        def reparse(checked):
            try:
                state["prev"] = self.svc.ledger.preview_csv(prev["file"], self.bid(), day_first=bool(checked))
                show(state["prev"])
            except ERRORS as e:
                self._error(e)
        dayfirst.toggled.connect(reparse)
        show(prev)
        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        imp = bb.addButton("Import", QDialogButtonBox.AcceptRole)
        imp.setEnabled(bool(prev["rows"]))
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        return state["prev"] if d.exec() == QDialog.Accepted else None

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export ledger", "ledger.csv", "CSV files (*.csv)")
        if path:
            n = self.svc.ledger.export_csv(path, self.bid())
            self.svc.audit("user", "export_csv", path, detail={"rows": n})
            QMessageBox.information(self, "Export", f"Exported {n} transaction(s) to\n{path}")

    # -- inventory ------------------------------------------------------------------------------------
    def _build_inventory(self):
        self.inv_tab = QWidget()
        lay = QVBoxLayout(self.inv_tab)
        self.inv_table = _table(["Product", "SKU", "Stock", "Reorder at", "Unit cost", "Price", "Status"], 0)
        lay.addWidget(self.inv_table, 1)
        self.inv_buttons: dict = {}
        lay.addLayout(self._buttons([("Add product…", self._add_product), ("Adjust stock…", self._adjust)],
                                    self.inv_buttons))
        hint = QLabel("Sales and purchases recorded with a product and quantity move stock automatically; use "
                      "'Adjust stock' for counts, breakage or returns (a reason is kept).")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.tabs.addTab(self.inv_tab, "Inventory")

    def refresh_inventory(self):
        prods = self.svc.ledger.products(self.bid())
        self._rows["inv"] = prods
        c = self.currency()
        rows, colors = [], {}
        for i, p in enumerate(prods):
            low = p["track_stock"] and p["stock"] <= p["reorder_level"]
            rows.append([p["name"], p["sku"], f"{p['stock']:g}" if p["track_stock"] else "not tracked",
                         f"{p['reorder_level']:g}", fmt(p["unit_cost"], c), fmt(p["price"], c),
                         "LOW" if low else "ok"])
            colors[(i, 6)] = theme.WARN if low else theme.OK
        _fill(self.inv_table, rows, colors)

    def _add_product(self):
        d = QDialog(self)
        d.setWindowTitle("Add product")
        form = QFormLayout(d)
        name, sku, cost, price = (QLineEdit() for _ in range(4))
        stock, reorder = QDoubleSpinBox(), QDoubleSpinBox()
        for w in (stock, reorder):
            w.setRange(0, 1e9)
        for label, w in [("Name", name), ("SKU", sku), (f"Unit cost ({self.currency()})", cost),
                         (f"Price ({self.currency()})", price), ("Stock now", stock), ("Reorder at", reorder)]:
            form.addRow(label, w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        form.addRow(bb)
        if d.exec() == QDialog.Accepted and name.text().strip():
            try:
                pid = self.svc.ledger.add_product(name.text(), self.bid(), sku.text(), cost.text() or None,
                                                  price.text() or None, stock.value(), reorder.value())
                self.svc.audit("user", "add_product", pid, detail=name.text())
            except ERRORS as e:
                self._error(e)
            self.refresh()

    def _adjust(self):
        r = _selected_row(self.inv_table)
        if r < 0:
            QMessageBox.information(self, "Adjust stock", "Select a product first.")
            return
        p = self._rows["inv"][r]
        delta, ok = QInputDialog.getDouble(self, "Adjust stock", f"Change to {p['name']} stock (+ or -):", 0,
                                           -1e9, 1e9, 2)
        if not ok or not delta:
            return
        reason, ok = QInputDialog.getText(self, "Adjust stock", "Reason (count, breakage, return…):")
        if ok:
            try:
                self.svc.ledger.adjust_stock(p["id"], delta, reason)
                self.svc.audit("user", "adjust_stock", p["id"], detail={"delta": delta, "reason": reason})
            except ERRORS as e:
                self._error(e)
            self.refresh()

    # -- opportunities --------------------------------------------------------------------------------
    def _build_opportunities(self):
        self.opp_tab = QWidget()
        lay = QHBoxLayout(self.opp_tab)
        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        ll = QVBoxLayout(left)
        self.opp_table = _table(["Opportunity", "Status", "Break-even", "Base profit/month"], 0)
        self.opp_table.itemSelectionChanged.connect(self._show_opp)
        ll.addWidget(self.opp_table, 1)
        self.opp_buttons: dict = {}
        ll.addLayout(self._buttons([("New…", self._new_opp), ("Status…", self._opp_status)], self.opp_buttons))
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        form = QFormLayout()
        self.assume: dict[str, QLineEdit] = {}
        self.assume_src: dict[str, QLabel] = {}
        for k, label in LABELS.items():
            e = QLineEdit()
            src = QLabel()
            src.setObjectName("muted")
            row = QHBoxLayout()
            row.addWidget(e, 2)
            row.addWidget(src, 1)
            form.addRow(label + (" (money)" if k in MONEY_KEYS else ""), row)
            self.assume[k], self.assume_src[k] = e, src
        rl.addLayout(form)
        rl.addLayout(self._buttons([("Save && evaluate", self._save_opp), ("Fill from ledger", self._fill_ledger),
                                    ("AI risks && experiments", self._suggest), ("Research…", self._research)],
                                   self.opp_buttons))
        self.opp_view = QTextBrowser()
        self.opp_view.setObjectName("panel")
        rl.addWidget(self.opp_view, 1)
        split.addWidget(right)
        split.setSizes([380, 620])
        lay.addWidget(split)
        self.tabs.addTab(self.opp_tab, "Opportunities")

    def refresh_opportunities(self):
        sel = self._opp()
        opps = self.svc.planner.opportunities(self.bid())
        self._rows["opp"] = opps
        c = self.currency()
        rows = []
        for o in opps:
            r = o["results"] or {}
            be = r.get("break_even_units_per_month") if r.get("ok") else None
            base = (r.get("scenarios") or {}).get("base", {}).get("profit_per_month") if r.get("ok") else None
            rows.append([o["title"], o["status"], f"{be} units/month" if be is not None else "-",
                         fmt(base, c) if base is not None else "-"])
        _fill(self.opp_table, rows)
        for i, o in enumerate(opps):
            if sel and o["id"] == sel["id"]:
                self.opp_table.selectRow(i)
        self._show_opp()

    def _opp(self) -> dict | None:
        r = _selected_row(self.opp_table)
        return self._rows.get("opp", [])[r] if r >= 0 and r < len(self._rows.get("opp", [])) else None

    def _show_opp(self):
        o = self._opp()
        for k in LABELS:
            a = (o or {}).get("assumptions", {}).get(k)
            self.assume[k].setText(a["value"] if a else "")
            self.assume_src[k].setText(f"source: {a['source']}" if a else "")
            self.assume[k].setEnabled(bool(o))
        for k in ("Save && evaluate", "Fill from ledger", "AI risks && experiments", "Research…", "Status…"):
            self.opp_buttons[k].setEnabled(bool(o))
        if not o:
            self.opp_view.setHtml(f"<span style='color:{theme.MUTED}'>Add an opportunity, enter the numbers you know "
                                  "(and where they came from), and JARVIS computes break-even, scenarios, payback and "
                                  "ROI. Missing numbers are listed, never invented.</span>")
            return
        e = html.escape
        parts = [f"<b>{e(o['title'])}</b> · {e(o['status'])}", e(o["description"]) if o["description"] else ""]
        if o["results"]:
            parts.append("<pre>" + e(describe(o["results"])) + "</pre>")
        sug = o["suggestions"]
        if sug:
            parts.append(f"<b style='color:{theme.WARN}'>{e(sug.get('label', 'AI suggestions'))}</b>")
            for k in ("risks", "questions"):
                if sug.get(k):
                    parts.append(f"<b>{k.title()}</b><ul>" + "".join(f"<li>{e(x)}</li>" for x in sug[k]) + "</ul>")
            if sug.get("experiments"):
                parts.append("<b>Experiments</b><ul>" + "".join(
                    f"<li>{e(x['hypothesis'])} — measure {e(x['metric'])}; {e(x['how'])}</li>"
                    for x in sug["experiments"]) + "</ul>")
        rep = self.svc.linked_report(o)
        if rep:
            parts.append(f"<b>Research</b>: report {e(rep['id'])} [{e(rep['status'])}] {e(rep['question'])} "
                         "(open it on the Research page)")
        elif o.get("report_id"):
            parts.append("<b>Research</b>: running (progress on the Tasks page)")
        self.opp_view.setHtml("<br>".join(p for p in parts if p))

    def _new_opp(self):
        title, ok = QInputDialog.getText(self, "New opportunity", "What's the idea?")
        if ok and title.strip():
            desc, _ = QInputDialog.getMultiLineText(self, "New opportunity", "Details (optional):")
            oid = self.svc.planner.add_opportunity(title, desc or "", business=self.bid())
            self.svc.audit("user", "add_opportunity", oid, detail=title)
            self.refresh()
            for i, o in enumerate(self._rows["opp"]):
                if o["id"] == oid:
                    self.opp_table.selectRow(i)

    def _save_opp(self):
        o = self._opp()
        if not o:
            return
        values = {}
        for k, w in self.assume.items():
            v = w.text().strip()
            old = o["assumptions"].get(k)
            if old and v == old["value"]:
                continue                                     # unchanged: keep its original source
            values[k] = {"value": v, "source": "you"} if v else {"value": ""}
        try:
            self.svc.planner.set_assumptions(o["id"], values)
            self.svc.audit("user", "set_assumptions", o["id"], detail=values)
        except ERRORS as e:
            self._error(e)
        self.refresh_opportunities()

    def _fill_ledger(self):
        o = self._opp()
        if not o:
            return
        prods = [p["name"] for p in self.svc.ledger.products(self.bid())]
        product = None
        if prods:
            product, ok = QInputDialog.getItem(self, "Fill from ledger", "Use sales of which product? (or none for "
                                               "fixed costs only)", ["(none)"] + prods, 0, False)
            if not ok:
                return
            product = None if product == "(none)" else product
        try:
            base = ledger_baseline(self.svc.ledger, self.bid(), product)
        except ERRORS as e:
            self._error(e)
            return
        if not base:
            QMessageBox.information(self, "Fill from ledger", "The last 3 full months have no matching confirmed "
                                                              "records to use.")
            return
        self.svc.planner.set_assumptions(o["id"], base)
        self.svc.audit("user", "assumptions_from_ledger", o["id"], detail=base)
        self.refresh_opportunities()

    def _suggest(self):
        o = self._opp()
        provider = self.svc.provider()
        if not o:
            return
        if provider is None:
            self.opp_view.append("<br><i>No AI model is running, so no suggestions.</i>")
            return
        self.opp_buttons["AI risks && experiments"].setEnabled(False)
        self.opp_view.append("<br><i>Asking the AI for risks, questions and experiments…</i>")
        self._bg(lambda: self.svc.planner.suggest(o["id"], provider), self._suggest_done)

    def _suggest_done(self, res):
        if isinstance(res, Exception):
            self.opp_view.append(f"<br><i>No suggestions: {html.escape(str(res))}</i>")
        self.refresh_opportunities()

    def _research(self):
        o = self._opp()
        if not o:
            return
        q, ok = QInputDialog.getMultiLineText(self, "Market / competitor research",
                                              "What should JARVIS research for this opportunity? (add links or file "
                                              "paths to include them)", f"Market and competitors for: {o['title']}")
        if ok and len(q.strip()) >= 4:
            from jarvis.learning.sources import find_sources

            refs = find_sources(q)
            try:
                self.svc.start_research(q.strip(), o["id"], refs, source="user")
            except ERRORS as e:
                self._error(e)
            self.refresh_opportunities()

    def _opp_status(self):
        o = self._opp()
        if not o:
            return
        opts = ["idea", "evaluating", "testing", "go", "no-go", "parked"]
        st, ok = QInputDialog.getItem(self, "Status", "Status:", opts, opts.index(o["status"]), False)
        if ok:
            self.svc.planner.set_status(o["id"], st)
            self.svc.audit("user", "opportunity_status", o["id"], detail=st)
            self.refresh_opportunities()

    # -- experiments ----------------------------------------------------------------------------------
    def _build_experiments(self):
        self.exp_tab = QWidget()
        lay = QVBoxLayout(self.exp_tab)
        self.exp_table = _table(["Hypothesis", "Metric", "Baseline", "Target", "Result", "Verdict", "Status"], 0)
        lay.addWidget(self.exp_table, 1)
        self.exp_buttons: dict = {}
        lay.addLayout(self._buttons([("New experiment…", self._new_exp), ("Record result…", self._record)],
                                    self.exp_buttons))
        self.tabs.addTab(self.exp_tab, "Experiments")

    def refresh_experiments(self):
        exps = self.svc.planner.experiments(self.bid())
        self._rows["exp"] = exps

        def n(v):
            return "-" if v is None else f"{v:g}"
        colors = {(i, 5): theme.OK if e["verdict"].startswith("target met") else theme.WARN
                  if e["verdict"].startswith("target not") else theme.MUTED for i, e in enumerate(exps)}
        _fill(self.exp_table, [[e["hypothesis"], e["metric"], n(e["baseline"]), n(e["target"]), n(e["result"]),
                                e["verdict"], e["status"]] for e in exps], colors)

    def _new_exp(self):
        hyp, ok = QInputDialog.getText(self, "New experiment", "Hypothesis (what you expect to happen):")
        if not (ok and hyp.strip()):
            return
        metric, ok = QInputDialog.getText(self, "New experiment", "Metric (what you will measure):")
        if not (ok and metric.strip()):
            return
        target, ok = QInputDialog.getDouble(self, "New experiment", "Target value:", 0, -1e12, 1e12, 2)
        if not ok:
            return
        o = self._opp()
        eid = self.svc.planner.add_experiment(hyp, metric, target, None, True, o["id"] if o else None,
                                              business=self.bid())
        self.svc.audit("user", "add_experiment", eid, detail=hyp)
        self.refresh()

    def _record(self):
        r = _selected_row(self.exp_table)
        if r < 0:
            QMessageBox.information(self, "Record result", "Select an experiment first.")
            return
        e = self._rows["exp"][r]
        v, ok = QInputDialog.getDouble(self, "Record result", f"Measured {e['metric']}:", 0, -1e12, 1e12, 2)
        if ok:
            note, _ = QInputDialog.getText(self, "Record result", "Note (optional):")
            self.svc.planner.record_result(e["id"], v, note or "")
            self.svc.audit("user", "experiment_result", e["id"], detail={"value": v})
            self.refresh()

    # -- support --------------------------------------------------------------------------------------
    def _build_support(self):
        self.sup_tab = QWidget()
        lay = QVBoxLayout(self.sup_tab)
        self.tk_table = _table(["Subject", "Customer", "Channel", "Status", "Draft"], 0)
        self.tk_table.itemSelectionChanged.connect(self._show_ticket)
        lay.addWidget(self.tk_table, 1)
        self.tk_view = QPlainTextEdit()
        self.tk_view.setReadOnly(True)
        lay.addWidget(self.tk_view, 1)
        self.tk_buttons: dict = {}
        lay.addLayout(self._buttons([("New ticket…", self._new_ticket), ("Draft reply (AI)", self._draft),
                                     ("Copy draft", self._copy), ("Mark answered", lambda: self._tk_status("answered")),
                                     ("Close", lambda: self._tk_status("closed"))], self.tk_buttons))
        hint = QLabel("Paste customer messages here. JARVIS writes a draft for you to check and send yourself; it "
                      "cannot send messages. [CHECK: …] marks facts you must confirm.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.tabs.addTab(self.sup_tab, "Support")

    def refresh_support(self):
        tks = self.svc.planner.tickets(self.bid())
        self._rows["tk"] = tks
        _fill(self.tk_table, [[t["subject"], t["customer"], t["channel"], t["status"], "yes" if t["draft"] else ""]
                              for t in tks])
        self._show_ticket()

    def _ticket(self) -> dict | None:
        r = _selected_row(self.tk_table)
        return self._rows.get("tk", [])[r] if r >= 0 else None

    def _show_ticket(self):
        t = self._ticket()
        for k in ("Draft reply (AI)", "Mark answered", "Close"):
            self.tk_buttons[k].setEnabled(bool(t))
        self.tk_buttons["Copy draft"].setEnabled(bool(t and t["draft"]))
        if not t:
            self.tk_view.setPlainText("")
            return
        self.tk_view.setPlainText(f"From: {t['customer'] or '?'} ({t['channel'] or '?'})\nSubject: {t['subject']}\n\n"
                                  f"{t['body']}\n\n--- Draft reply (not sent) ---\n{t['draft'] or '(none yet)'}")

    def _new_ticket(self):
        body, ok = QInputDialog.getMultiLineText(self, "New ticket", "Paste the customer's message:")
        if not (ok and body.strip()):
            return
        customer, _ = QInputDialog.getText(self, "New ticket", "Customer (optional):")
        tid = self.svc.planner.add_ticket(body.strip().splitlines()[0][:80], body, customer or "", "",
                                          self.bid())
        self.svc.audit("user", "add_ticket", tid)
        self.refresh()

    def _draft(self):
        t = self._ticket()
        provider = self.svc.provider()
        if not t:
            return
        if provider is None:
            QMessageBox.information(self, "Draft reply", "No AI model is running.")
            return
        self.tk_buttons["Draft reply (AI)"].setEnabled(False)
        self._bg(lambda: self.svc.planner.draft_reply(t["id"], provider), self._draft_done)

    def _draft_done(self, res):
        if isinstance(res, Exception):
            self._error(res)
        self.refresh_support()

    def _copy(self):
        t = self._ticket()
        if t and t["draft"]:
            QGuiApplication.clipboard().setText(t["draft"])

    def _tk_status(self, status: str):
        t = self._ticket()
        if t:
            self.svc.planner.set_ticket_status(t["id"], status)
            self.refresh_support()

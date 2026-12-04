"""Trading page (V2.9): market data, backtests, strategy comparison and overfitting checks, paper trading with risk
limits and the kill switch, bots, the journal and price alerts. Simulation only: there is no live trading."""
from __future__ import annotations

import html
import threading

from PySide6.QtCore import QDateTime, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout,
                               QWidget)

from jarvis.interface import theme
from jarvis.trading.data import INTERVALS, fmt_ts
from jarvis.trading.paper import DEFAULT_LIMITS, SIM_NOTE
from jarvis.trading.strategies import STRATEGIES


def _table(headers: list[str], stretch: int = 0) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().setVisible(False)
    return t


def _fill(t: QTableWidget, rows: list[list], colors: dict | None = None) -> None:
    t.setRowCount(len(rows))
    for i, r in enumerate(rows):
        for j, v in enumerate(r):
            it = QTableWidgetItem("" if v is None else str(v))
            if colors and (i, j) in colors:
                it.setForeground(QColor(colors[(i, j)]))
            t.setItem(i, j, it)


def _sel(t: QTableWidget) -> int:
    r = t.currentRow()
    return r if r >= 0 and t.selectionModel().isRowSelected(r, t.rootIndex()) else -1


class _Bridge(QObject):
    done = Signal(object, object)


class _Chart:
    """A line chart of time series (optional when QtCharts is missing)."""

    def __init__(self, layout, height=230):
        self.view = None
        try:
            from PySide6.QtCharts import QChart, QChartView
            from PySide6.QtGui import QPainter

            self.chart = QChart()
            self.chart.setBackgroundVisible(False)
            self.chart.legend().setLabelColor(QColor(theme.TEXT))
            self.view = QChartView(self.chart)
            self.view.setRenderHint(QPainter.Antialiasing)
            self.view.setMinimumHeight(height)
            layout.addWidget(self.view, 3)
        except ImportError:
            layout.addWidget(QLabel("(charts unavailable in this build)"))

    def plot(self, title: str, series: list[tuple[str, list[int], list[float], str]]) -> None:
        if self.view is None:
            return
        from PySide6.QtCharts import QDateTimeAxis, QLineSeries, QValueAxis

        self.chart.removeAllSeries()
        for ax in self.chart.axes():
            self.chart.removeAxis(ax)
        self.chart.setTitle(title)
        self.chart.setTitleBrush(QColor(theme.MUTED))
        if not series or not series[0][1]:
            return
        ax = QDateTimeAxis()
        ax.setFormat("yyyy-MM-dd")
        ax.setLabelsColor(QColor(theme.TEXT))
        ay = QValueAxis()
        ay.setLabelsColor(QColor(theme.TEXT))
        for a in (ax, ay):
            a.setGridLineColor(QColor(theme.BORDER))
            a.setLinePenColor(QColor(theme.BORDER))
        self.chart.addAxis(ax, Qt.AlignBottom)
        self.chart.addAxis(ay, Qt.AlignLeft)
        lo, hi = None, None
        for name, ts, ys, color in series:
            s = QLineSeries()
            s.setName(name)
            pen = s.pen()
            pen.setColor(QColor(color))
            pen.setWidthF(1.6)
            s.setPen(pen)
            step = max(1, len(ts) // 1500)            # keep the chart responsive
            for x, y in list(zip(ts, ys))[::step]:
                if y is not None:
                    s.append(x * 1000.0, float(y))
                    lo = y if lo is None else min(lo, y)
                    hi = y if hi is None else max(hi, y)
            self.chart.addSeries(s)
            s.attachAxis(ax)
            s.attachAxis(ay)
        if lo is not None:
            pad = (hi - lo) * 0.05 or abs(hi) * 0.05 or 1
            ay.setRange(lo - pad, hi + pad)
        ax.setRange(QDateTime.fromSecsSinceEpoch(int(series[0][1][0])),
                    QDateTime.fromSecsSinceEpoch(int(series[0][1][-1])))


class TradingPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        from jarvis.trading.lab import get_lab

        self.lab = get_lab(services)
        self._bridge = _Bridge()
        self._bridge.done.connect(lambda cb, res: cb(res))
        lay = QVBoxLayout(self)
        from jarvis.interface.pages import page_title

        lay.addWidget(page_title(
            "Trading lab", "Research and simulation only: market data from public APIs or your CSV files, backtests "
                           "with fees and slippage, overfitting checks and paper trading with risk limits. No real "
                           "orders: there is no broker connection. Past results don't guarantee future returns."))
        self.halt_banner = QLabel()
        self.halt_banner.setWordWrap(True)
        self.halt_banner.setStyleSheet(f"color: {theme.DANGER}; font-weight: bold;")
        lay.addWidget(self.halt_banner)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)
        self._build_market()
        self._build_backtest()
        self._build_paper()
        self._build_journal()
        self._build_alerts()
        self.tabs.currentChanged.connect(lambda _: self.refresh())
        self.refresh()

    # -- helpers --------------------------------------------------------------------------------------
    def _bg(self, fn, cb, busy: QPushButton | None = None) -> None:
        if busy is not None:
            busy.setEnabled(False)

        def run():
            try:
                res = fn()
            except Exception as e:  # noqa: BLE001
                res = e
            self._bridge.done.emit(lambda r: (busy.setEnabled(True) if busy is not None else None, cb(r)), res)
        threading.Thread(target=run, name="trading-ui", daemon=True).start()

    def _err(self, e) -> None:
        QMessageBox.warning(self, "Trading lab", str(e))

    def _buttons(self, specs, into) -> QHBoxLayout:
        row = QHBoxLayout()
        for label, fn in specs:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            into[label] = b
        row.addStretch()
        return row

    def refresh(self) -> None:
        g = self.lab.broker.halted()
        self.halt_banner.setText(f"TRADING HALTED: {g}. Only you can resume (Paper tab)." if g else "")
        self.halt_banner.setVisible(bool(g))
        w = self.tabs.currentWidget()
        {self.market_tab: self.refresh_market, self.paper_tab: self.refresh_paper, self.journal_tab: self.refresh_journal,
         self.alerts_tab: self.refresh_alerts}.get(w, lambda: None)()

    # -- market ---------------------------------------------------------------------------------------
    def _build_market(self):
        self.market_tab = QWidget()
        lay = QVBoxLayout(self.market_tab)
        row = QHBoxLayout()
        self.m_symbol = QLineEdit("BTCUSDT")
        self.m_symbol.setPlaceholderText("Symbol (Binance pair, or a symbol you imported)")
        self.m_iv = QComboBox()
        self.m_iv.addItems(list(INTERVALS))
        self.m_iv.setCurrentText("1d")
        row.addWidget(QLabel("Symbol:"))
        row.addWidget(self.m_symbol, 1)
        row.addWidget(self.m_iv)
        self.m_buttons: dict = {}
        row.addLayout(self._buttons([("Fetch && analyse", self._analyse), ("Import CSV…", self._import)],
                                    self.m_buttons))
        lay.addLayout(row)
        self.sym_table = _table(["Symbol", "Interval", "Bars", "From", "To", "Source"], 0)
        self.sym_table.itemSelectionChanged.connect(self._pick_symbol)
        self.sym_table.setMaximumHeight(150)
        lay.addWidget(self.sym_table)
        self.m_chart = _Chart(lay)
        self.m_text = QTextBrowser()
        self.m_text.setObjectName("panel")
        lay.addWidget(self.m_text, 2)
        self.tabs.addTab(self.market_tab, "Market")

    def refresh_market(self):
        self._syms = self.lab.market.symbols()
        _fill(self.sym_table, [[r["symbol"], r["interval"], r["n"], fmt_ts(r["first"]), fmt_ts(r["last"]), r["source"]]
                               for r in self._syms])

    def _pick_symbol(self):
        r = _sel(self.sym_table)
        if r >= 0:
            s = self._syms[r]
            self.m_symbol.setText(s["symbol"])
            self.m_iv.setCurrentText(s["interval"])
            self._analyse(refresh=False)

    def _analyse(self, refresh=True):
        sym, iv = self.m_symbol.text().strip(), self.m_iv.currentText()
        if not sym:
            return
        refresh = refresh is not False
        self.m_text.setPlainText("Loading…")
        self._bg(lambda: (self.lab.analysis_text(sym, iv, refresh), self.lab.market.bars(sym, iv)),
                 self._analysed, self.m_buttons["Fetch && analyse"])

    def _analysed(self, res):
        if isinstance(res, Exception):
            self.m_text.setPlainText(f"Can't load that: {res}")
            return
        text, bars = res
        self.m_text.setPlainText(text)
        from jarvis.trading.indicators import sma

        c = [b["close"] for b in bars]
        ts = [b["ts"] for b in bars]
        self.m_chart.plot(f"{self.m_symbol.text().strip().upper()} {self.m_iv.currentText()} close",
                          [("Close", ts, c, theme.ACCENT), ("SMA 50", ts, sma(c, 50), theme.AMBER),
                           ("SMA 200", ts, sma(c, 200), theme.MUTED)])
        self.refresh_market()

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import OHLC CSV", "", "CSV files (*.csv *.txt)")
        if not path:
            return
        sym, ok = QInputDialog.getText(self, "Import CSV", "Symbol for this file (e.g. RELIANCE.NS, AAPL):")
        if ok and sym.strip():
            try:
                r = self.lab.market.import_csv(path, sym, self.m_iv.currentText())
                self.lab.broker.log("data", f"Imported {r['rows']} bars for {r['symbol']} from {path}",
                                    symbol=r["symbol"], source="user")
                QMessageBox.information(self, "Import", f"Imported {r['rows']} bars for {r['symbol']} "
                                                        f"({fmt_ts(r['first'])} to {fmt_ts(r['last'])})."
                                        + (f"\n{len(r['errors'])} rows skipped." if r["errors"] else ""))
                self.m_symbol.setText(r["symbol"])
                self._analyse(refresh=False)
            except Exception as e:  # noqa: BLE001
                self._err(e)

    # -- backtest -------------------------------------------------------------------------------------
    def _build_backtest(self):
        self.bt_tab = QWidget()
        lay = QHBoxLayout(self.bt_tab)
        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        form = QFormLayout(left)
        self.b_symbol = QLineEdit("BTCUSDT")
        self.b_iv = QComboBox()
        self.b_iv.addItems(list(INTERVALS))
        self.b_iv.setCurrentText("1d")
        self.b_days = QSpinBox()
        self.b_days.setRange(60, 3650)
        self.b_days.setValue(730)
        self.b_strat = QComboBox()
        for s in STRATEGIES.values():
            self.b_strat.addItem(s.title, s.name)
        self.b_strat.setCurrentIndex(self.b_strat.findData("sma_cross"))
        self.b_strat.currentIndexChanged.connect(self._params_form)
        self.b_params_box = QWidget()
        self.b_params = QFormLayout(self.b_params_box)
        self.b_fee, self.b_slip = QDoubleSpinBox(), QDoubleSpinBox()
        for w, v in ((self.b_fee, 10), (self.b_slip, 5)):
            w.setRange(0, 500)
            w.setValue(v)
            w.setSuffix(" bps")
        for label, w in [("Symbol", self.b_symbol), ("Interval", self.b_iv), ("Days", self.b_days),
                         ("Strategy", self.b_strat), ("Parameters", self.b_params_box), ("Fee", self.b_fee),
                         ("Slippage", self.b_slip)]:
            form.addRow(label, w)
        self.b_buttons: dict = {}
        form.addRow(self._buttons([("Run backtest", self._run_bt)], self.b_buttons))
        form.addRow(self._buttons([("Compare all", self._compare), ("Overfitting check", self._overfit)],
                                  self.b_buttons))
        self.b_desc = QLabel()
        self.b_desc.setWordWrap(True)
        self.b_desc.setObjectName("muted")
        form.addRow(self.b_desc)
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        self.b_chart = _Chart(rl)
        self.b_text = QTextBrowser()
        self.b_text.setObjectName("panel")
        rl.addWidget(self.b_text, 2)
        self.b_trades = _table(["Entry", "Price", "Exit", "Price", "Return", "P/L"], 0)
        rl.addWidget(self.b_trades, 1)
        split.addWidget(right)
        split.setSizes([330, 870])
        lay.addWidget(split)
        self.tabs.addTab(self.bt_tab, "Backtest")
        self._param_edits: dict[str, QLineEdit] = {}
        self._params_form()

    def _params_form(self):
        while self.b_params.rowCount():
            self.b_params.removeRow(0)
        spec = STRATEGIES[self.b_strat.currentData()]
        self._param_edits = {}
        for k, (default, lo, hi) in spec.params.items():
            e = QLineEdit(f"{default:g}")
            e.setToolTip(f"{lo:g} to {hi:g}")
            self.b_params.addRow(k, e)
            self._param_edits[k] = e
        self.b_desc.setText(spec.describe)

    def _bt_args(self):
        params = {k: float(e.text()) for k, e in self._param_edits.items() if e.text().strip()}
        return (self.b_symbol.text().strip(), self.b_strat.currentData(), params, self.b_iv.currentText(),
                self.b_days.value(), self.b_fee.value(), self.b_slip.value())

    def run_backtest_now(self, refresh=True) -> dict:
        sym, strat, params, iv, days, fee, slip = self._bt_args()
        return self.lab.backtest(sym, strat, params, iv, days, fee_bps=fee, slippage_bps=slip, refresh=refresh)

    def _run_bt(self):
        try:
            self._bt_args()
        except ValueError as e:
            return self._err(f"Parameters must be numbers ({e})")
        self.b_text.setPlainText("Running…")
        self._bg(self.run_backtest_now, self.show_backtest, self.b_buttons["Run backtest"])

    def show_backtest(self, r):
        if isinstance(r, Exception):
            self.b_text.setPlainText(f"Can't run that: {r}")
            return
        self.b_text.setPlainText(r["text"])
        series = [(r["title"], r["ts"], r["equity"], theme.OK)]
        if r.get("benchmark"):
            series.append(("Buy and hold", r["ts"], r["benchmark"]["equity"], theme.AMBER))
        self.b_chart.plot(f"Equity, {r['symbol']} (simulated)", series)
        _fill(self.b_trades, [[fmt_ts(t["entry_ts"]), f"{t['entry']:,.6g}", fmt_ts(t["exit_ts"]), f"{t['exit']:,.6g}",
                               f"{t['return']:+.2%}", f"{t['pnl']:+,.2f}"] for t in reversed(r["trades"])],
              {(i, 4): theme.OK if t["pnl"] > 0 else theme.DANGER for i, t in enumerate(reversed(r["trades"]))})

    def _compare(self):
        sym, iv, days = self.b_symbol.text().strip(), self.b_iv.currentText(), self.b_days.value()
        fee, slip = self.b_fee.value(), self.b_slip.value()
        self.b_text.setPlainText("Comparing…")
        self._bg(lambda: self.lab.compare_text(self.lab.compare(sym, None, iv, days, fee_bps=fee, slippage_bps=slip),
                                               sym), self._text_done(self.b_text), self.b_buttons["Compare all"])

    def _overfit(self):
        sym, strat, _, iv, days, fee, slip = self._bt_args()
        self.b_text.setPlainText("Optimising on the first 70% and testing on the rest…")
        self._bg(lambda: self.lab.robustness(sym, strat, iv, max(days, 365), fee_bps=fee, slippage_bps=slip)["text"],
                 self._text_done(self.b_text), self.b_buttons["Overfitting check"])

    @staticmethod
    def _text_done(view):
        def cb(res):
            view.setPlainText(f"Can't do that: {res}" if isinstance(res, Exception) else res)
        return cb

    # -- paper ----------------------------------------------------------------------------------------
    def _build_paper(self):
        self.paper_tab = QWidget()
        lay = QVBoxLayout(self.paper_tab)
        top = QHBoxLayout()
        top.addWidget(QLabel("Account:"))
        self.p_acc = QComboBox()
        self.p_acc.currentIndexChanged.connect(lambda _: self.refresh_paper(live=False))
        top.addWidget(self.p_acc, 1)
        self.p_buttons: dict = {}
        top.addLayout(self._buttons([("New account…", self._new_acc), ("Refresh prices", self._refresh_live)],
                                    self.p_buttons))
        self.halt_btn = QPushButton("■  HALT ALL TRADING")
        self.halt_btn.setObjectName("estop")
        self.halt_btn.setStyleSheet(f"background: {theme.DANGER}; color: white; font-weight: bold; padding: 6px 14px;")
        self.halt_btn.clicked.connect(self._halt)
        top.addWidget(self.halt_btn)
        self.resume_btn = QPushButton("Resume trading")
        self.resume_btn.clicked.connect(self._resume)
        top.addWidget(self.resume_btn)
        lay.addLayout(top)
        self.p_summary = QLabel()
        self.p_summary.setWordWrap(True)
        lay.addWidget(self.p_summary)
        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        ll = QVBoxLayout(left)
        self.pos_table = _table(["Symbol", "Qty", "Avg cost", "Price", "Value", "Unrealised"], 0)
        ll.addWidget(QLabel("Positions"))
        ll.addWidget(self.pos_table, 1)
        orow = QHBoxLayout()
        self.o_symbol = QLineEdit("BTCUSDT")
        self.o_side = QComboBox()
        self.o_side.addItems(["buy", "sell"])
        self.o_value = QDoubleSpinBox()
        self.o_value.setRange(0, 1e12)
        self.o_value.setValue(500)
        self.o_value.setPrefix("value ")
        for w in (self.o_symbol, self.o_side, self.o_value):
            orow.addWidget(w)
        b = QPushButton("Place paper order")
        b.clicked.connect(self._order)
        orow.addWidget(b)
        self.p_buttons["Place paper order"] = b
        ll.addLayout(orow)
        ll.addWidget(QLabel("Orders"))
        self.ord_table = _table(["Time", "Side", "Qty", "Symbol", "Price", "Fee", "Realised", "Status", "Source",
                                 "Reason"], 9)
        ll.addWidget(self.ord_table, 2)
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.addWidget(QLabel("Risk limits (only you can change them)"))
        lf = QFormLayout()
        self.lim_edits: dict[str, QLineEdit] = {}
        for k in DEFAULT_LIMITS:
            e = QLineEdit()
            lf.addRow(k.replace("_", " "), e)
            self.lim_edits[k] = e
        rl.addLayout(lf)
        rl.addLayout(self._buttons([("Save limits", self._save_limits), ("Resume account", self._resume_acc)],
                                   self.p_buttons))
        rl.addWidget(QLabel("Bots (run a strategy on each new closed bar)"))
        self.bot_table = _table(["Id", "Strategy", "Symbol", "Interval", "Alloc", "Status"], 5)
        rl.addWidget(self.bot_table, 1)
        rl.addLayout(self._buttons([("New bot…", self._new_bot), ("Start", lambda: self._bot(True)),
                                    ("Stop", lambda: self._bot(False)), ("Delete", self._del_bot)], self.p_buttons))
        split.addWidget(right)
        split.setSizes([760, 440])
        lay.addWidget(split, 1)
        self.tabs.addTab(self.paper_tab, "Paper trading")

    def _acc_id(self) -> str:
        return self.p_acc.currentData() or self.lab.broker.account()["id"]

    def refresh_paper(self, live: bool = False):
        accs = self.lab.broker.accounts() or [self.lab.broker.account()]
        cur = self.p_acc.currentData()
        self.p_acc.blockSignals(True)
        self.p_acc.clear()
        for a in accs:
            self.p_acc.addItem(f"{a['name']} ({a['currency']})", a["id"])
        i = self.p_acc.findData(cur)
        self.p_acc.setCurrentIndex(i if i >= 0 else 0)
        self.p_acc.blockSignals(False)
        self._show_perf(self.lab.broker.performance(self._acc_id(), live=live))

    def _refresh_live(self):
        aid = self._acc_id()
        self._bg(lambda: self.lab.broker.performance(aid, live=True), self._show_perf, self.p_buttons["Refresh prices"])

    def _show_perf(self, p):
        if isinstance(p, Exception):
            self.p_summary.setText(f"Can't value the account: {p}")
            return
        a = self.lab.broker.account(self._acc_id())
        color = theme.OK if p["return"] >= 0 else theme.DANGER
        self.p_summary.setText(
            f"<span style='color:{theme.MUTED}'>{html.escape(SIM_NOTE)}</span><br>"
            f"<b style='font-size:18px;color:{color}'>{p['equity']:,.2f} {p['currency']}</b> "
            f"({p['return']:+.2%} from {p['start_cash']:,.2f}) · cash {p['cash']:,.2f} · max drawdown "
            f"{p['max_drawdown']:.1%} · {p['closed_trades']} closed trades, realised {p['realized']:+,.2f}, fees "
            f"{p['fees']:,.2f} · {p['rejected']} rejected by risk checks"
            + (f"<br><b style='color:{theme.DANGER}'>Account halted: {html.escape(p['halt_reason'])}</b>"
               if p["halted"] else "")
            + ("" if p["enough"] else f"<br><span style='color:{theme.WARN}'>Too early to judge: needs 30+ days and "
                                      "20+ closed trades.</span>"))
        _fill(self.pos_table, [[x["symbol"], f"{x['qty']:.8g}", f"{x['avg_price']:,.6g}", f"{x['price']:,.6g}",
                                f"{x['value']:,.2f}", f"{x['unrealized']:+,.2f}"] for x in p["positions"]],
              {(i, 5): theme.OK if x["unrealized"] >= 0 else theme.DANGER for i, x in enumerate(p["positions"])})
        orders = self.lab.broker.orders(a["id"], 300)
        _fill(self.ord_table, [[_hm(o["ts"]), o["side"], f"{o['qty']:.8g}",
                                o["symbol"], "" if o["price"] is None else f"{o['price']:,.6g}", f"{o['fee']:,.4f}",
                                "" if o["realized"] is None else f"{o['realized']:+,.2f}", o["status"], o["source"],
                                o["reason"]] for o in orders],
              {(i, 7): theme.OK if o["status"] == "filled" else theme.DANGER for i, o in enumerate(orders)})
        for k, e in self.lim_edits.items():
            e.setText(f"{a['limits'][k]:g}")
        self.bots_rows = self.lab.broker.bots(a["id"])
        _fill(self.bot_table, [[b["id"], b["strategy"], b["symbol"], b["interval"], f"{b['allocation']:.0%}", b["status"]]
                               for b in self.bots_rows],
              {(i, 5): theme.OK if b["enabled"] else theme.MUTED for i, b in enumerate(self.bots_rows)})
        g = self.lab.broker.halted()
        self.resume_btn.setEnabled(bool(g))
        self.halt_banner.setText(f"TRADING HALTED: {g}. Only you can resume (Paper tab)." if g else "")
        self.halt_banner.setVisible(bool(g))

    def _new_acc(self):
        name, ok = QInputDialog.getText(self, "New paper account", "Name:")
        if not (ok and name.strip()):
            return
        cur, ok = QInputDialog.getItem(self, "New paper account", "Currency (the quote currency it trades in):",
                                       ["USDT", "USDC", "FDUSD", "BTC", "EUR"], 0, False)
        if not ok:
            return
        cash, ok = QInputDialog.getDouble(self, "New paper account", "Starting (simulated) cash:", 10000, 1, 1e12, 2)
        if ok:
            try:
                aid = self.lab.broker.create_account(name, cur, cash)
                self.refresh_paper()
                self.p_acc.setCurrentIndex(self.p_acc.findData(aid))
            except ValueError as e:
                self._err(e)

    def place_order(self, symbol: str, side: str, value: float) -> dict:
        return self.lab.broker.place(self._acc_id(), symbol, side, None, value, "user", "placed on the Trading page")

    def _order(self):
        sym, side, value = self.o_symbol.text().strip(), self.o_side.currentText(), self.o_value.value()
        if side == "sell":
            pos = [p for p in self.lab.broker.positions(self._acc_id()) if p["symbol"] == sym.upper()]
            if pos and QMessageBox.question(self, "Sell", f"Sell your whole {sym.upper()} position?") == QMessageBox.Yes:
                self._bg(lambda: self.lab.broker.place(self._acc_id(), sym, "sell", pos[0]["qty"], None, "user",
                                                       "closed on the Trading page"), self._ordered,
                         self.p_buttons["Place paper order"])
                return
        self._bg(lambda: self.place_order(sym, side, value), self._ordered, self.p_buttons["Place paper order"])

    def _ordered(self, o):
        if isinstance(o, Exception):
            self._err(o)
        elif o["status"] != "filled":
            QMessageBox.information(self, "Paper order rejected", o["reason"])
        self.refresh_paper()

    def _save_limits(self):
        try:
            vals = {k: float(e.text()) for k, e in self.lim_edits.items() if e.text().strip()}
            self.lab.broker.set_limits(self._acc_id(), vals, source="user")
        except (ValueError, PermissionError) as e:
            self._err(e)
        self.refresh_paper()

    def _halt(self):
        reason, ok = QInputDialog.getText(self, "Halt all trading", "Reason (kept in the journal):",
                                          text="manual emergency shutdown")
        if ok:
            self.lab.broker.halt_all(reason or "manual emergency shutdown", source="user")
            self.refresh()
            self.refresh_paper()

    def _resume(self):
        if QMessageBox.question(self, "Resume trading", "Resume paper trading? Bots stay paused until you start "
                                                        "them.") == QMessageBox.Yes:
            self.lab.broker.resume_all("user")
            self.refresh()
            self.refresh_paper()

    def _resume_acc(self):
        a = self.lab.broker.account(self._acc_id())
        if a["halted"] and QMessageBox.question(self, "Resume account", f"{a['name']} was halted: {a['halt_reason']}"
                                                f"\n\nResume it?") == QMessageBox.Yes:
            self.lab.broker.resume_account(a["id"], "user")
            self.refresh_paper()

    def _new_bot(self):
        sym, ok = QInputDialog.getText(self, "New bot", "Symbol (Binance pair):", text=self.b_symbol.text() or "BTCUSDT")
        if not (ok and sym.strip()):
            return
        names = [s.name for s in STRATEGIES.values() if s.name != "buy_and_hold"]
        strat, ok = QInputDialog.getItem(self, "New bot", "Strategy (default parameters; tune them in Backtest "
                                                          "first):", names, 0, False)
        if not ok:
            return
        iv, ok = QInputDialog.getItem(self, "New bot", "Interval:", ["15m", "1h", "4h", "1d"], 1, False)
        if not ok:
            return
        alloc, ok = QInputDialog.getDouble(self, "New bot", "Capital per position (%):", 20, 1, 100, 1)
        if ok:
            params = {k: float(e.text()) for k, e in self._param_edits.items()} \
                if self.b_strat.currentData() == strat else None
            try:
                self.lab.broker.add_bot(self._acc_id(), sym, strat, params, iv, alloc / 100, source="user")
            except (ValueError, RuntimeError) as e:
                self._err(e)
            self.refresh_paper()

    def _bot(self, enabled: bool):
        r = _sel(self.bot_table)
        if r < 0:
            return
        try:
            self.lab.broker.set_bot(self.bots_rows[r]["id"], enabled, "user")
        except (PermissionError, RuntimeError) as e:
            self._err(e)
        self.refresh_paper()

    def _del_bot(self):
        r = _sel(self.bot_table)
        if r >= 0:
            self.lab.broker.delete_bot(self.bots_rows[r]["id"], "user")
            self.refresh_paper()

    # -- journal and alerts ------------------------------------------------------------------------------
    def _build_journal(self):
        self.journal_tab = QWidget()
        lay = QVBoxLayout(self.journal_tab)
        row = QHBoxLayout()
        row.addWidget(QLabel("Show:"))
        self.j_kind = QComboBox()
        for k in ("all", "order", "rejected", "decision", "halt", "risk", "bot", "backtest", "alert", "account", "data"):
            self.j_kind.addItem(k, "" if k == "all" else k)
        self.j_kind.currentIndexChanged.connect(lambda _: self.refresh_journal())
        row.addWidget(self.j_kind)
        row.addStretch()
        lay.addLayout(row)
        self.j_table = _table(["Time (UTC)", "Kind", "Symbol", "Entry", "By"], 3)
        lay.addWidget(self.j_table, 1)
        self.tabs.addTab(self.journal_tab, "Journal")

    def refresh_journal(self):
        rows = self.lab.broker.journal(None, 1000, self.j_kind.currentData() or "")
        _fill(self.j_table, [[_hm(r["ts"]), r["kind"], r["symbol"] or "", r["text"], r["source"]] for r in rows],
              {(i, 1): theme.DANGER if r["kind"] in ("halt", "rejected") else theme.ACCENT for i, r in enumerate(rows)})

    def _build_alerts(self):
        self.alerts_tab = QWidget()
        lay = QVBoxLayout(self.alerts_tab)
        self.a_table = _table(["Id", "Symbol", "When", "Price", "Note", "Status"], 4)
        lay.addWidget(self.a_table, 1)
        self.a_buttons: dict = {}
        lay.addLayout(self._buttons([("New alert…", self._new_alert), ("Cancel alert", self._cancel_alert)],
                                    self.a_buttons))
        self.tabs.addTab(self.alerts_tab, "Alerts")

    def refresh_alerts(self):
        self.alert_rows = self.lab.broker.alerts()
        _fill(self.a_table, [[a["id"], a["symbol"], a["op"], f"{a['price']:,.6g}", a["note"],
                              "active" if a["active"] else (f"triggered {_hm(a['triggered'])}" if a["triggered"]
                                                            else "cancelled")] for a in self.alert_rows])

    def _new_alert(self):
        sym, ok = QInputDialog.getText(self, "Price alert", "Symbol:", text="BTCUSDT")
        if not (ok and sym.strip()):
            return
        op, ok = QInputDialog.getItem(self, "Price alert", "Notify when the price is:", ["above", "below"], 0, False)
        if not ok:
            return
        px, ok = QInputDialog.getDouble(self, "Price alert", "Price:", 0, 0, 1e12, 6)
        if ok and px > 0:
            self.lab.broker.add_alert(sym, op, px, source="user")
            self.refresh_alerts()

    def _cancel_alert(self):
        r = _sel(self.a_table)
        if r >= 0:
            self.lab.broker.cancel_alert(self.alert_rows[r]["id"])
            self.refresh_alerts()


def _hm(ts) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if ts else ""

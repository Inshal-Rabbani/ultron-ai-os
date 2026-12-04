"""V2.9 trading lab (spec module 6): market data, indicators, backtests, paper trading, risk limits and reports.

Isolation: the lab has its own database file (trading.db next to jarvis.db), is imported only when used, and every
entry point from the main app catches its errors, so a problem here cannot break the rest of JARVIS.

Scope: research and simulation only (stages A-E). There is no broker integration and no code path that places a real
order: stage F (limited live execution) needs the user's explicit authorisation and is not built. Results are
simulations and are labelled that way; nothing here promises or implies future profits.
"""

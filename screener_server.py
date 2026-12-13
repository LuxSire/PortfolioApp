"""
screener_server.py -- the screener/recommendations/scoring/backtest/dataset
half of ib_server.py, served with NO IB Gateway connection at all. For
running the web app against the screener-only tabs (Screener,
Recommendations, Sectors, Scoring, Assets, Dataset, plus Portfolio, which
reads a plain synced-to-disk file rather than a live IB read) on a machine
without IB Gateway running, or when you just don't want an IB client
connection opened.

Safe to import ib_server.py directly: every IB-Gateway-touching piece in
that file (app.connect(), run_ib_client and its asyncio tasks) only runs
inside its own main()/__main__ guard, never at module import time -- `app =
IBApp()` at import time only constructs the wrapper, it doesn't connect.
This file reuses ib_server's Handler methods for every endpoint that's
already pure file/subprocess I/O (no reference to `app`, last_price_by_
ticker, positions_by_ticker, etc.) and never calls main()/run_ib_client, so
no IB Gateway connection is ever opened by this process.

Run: python screener_server.py [port]   (port default 8767, so it can run
alongside ib_server.py's own 8765 without a conflict.)

Endpoints: every ib_server.py STATIC_FILES path except trades.json,
cash.json, l2_depth.json (no process here ever writes or refreshes those,
and the only tabs that read them -- Positions, Trades -- are dropped from
this frontend in screener-only mode anyway), plus the file/subprocess-
backed /api/* routes: dataset-status, scoring-formula, admin/pid,
admin/run-status, symbols, sectors, score-history, admin/run-dataset,
admin/toggle-symbol, admin/add-symbol, admin/set-sector. Everything IB-
specific (stream, last-prices, positions, account, trades, open-orders,
news, news/article, take-profit/log, chat, gemini-positions-analysis,
refresh-ib-daily, refresh-ib-hourly, export-daily-history, dedupe-news,
refresh-news-now) is dropped -- 404.
"""

import sys
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import ib_server

# Same static-file map as ib_server.py, minus the entries that only feed
# the Positions/Trades tabs this frontend drops in screener-only mode
# (today's fills, cash tags, L2 depth -- all three come solely from a live
# IB Gateway connection this server never opens). portfolio_performance.json
# stays -- the Portfolio tab stays in screener-only mode (see App.jsx's
# SCREENER_ONLY) and this just serves whatever's already on disk (same as
# recommendations.json/backtest.json -- written by another process, not
# refreshed live by this one, but still served from disk as-is).
_DROPPED_STATIC_PATHS = {
    "/trades.json",
    "/cash.json",
    "/l2_depth.json",
}
STATIC_FILES = {
    path: fs_path
    for path, fs_path in ib_server.STATIC_FILES.items()
    if path not in _DROPPED_STATIC_PATHS
}

_ALLOWED_GET = {
    "/api/dataset-status",
    "/api/scoring-formula",
    "/api/admin/pid",
    "/api/admin/run-status",
    "/api/symbols",
    "/api/sectors",
    "/api/score-history",
}
_ALLOWED_POST = {
    "/api/admin/run-dataset",
    "/api/admin/toggle-symbol",
    "/api/admin/add-symbol",
    "/api/admin/set-sector",
}


class Handler(ib_server.Handler):
    """Subclasses ib_server.Handler purely to reuse its already-pure
    file/subprocess-backed _handle_* methods (_handle_dataset_status,
    _handle_scoring_formula, _handle_pid, _handle_run_status,
    _handle_symbols, _handle_sectors, _handle_score_history,
    _handle_run_dataset, _handle_toggle_symbol, _handle_add_symbol,
    _handle_set_sector, _handle_static_file, _send_json) without
    duplicating them -- do_GET/do_POST are overridden here to a strict
    allowlist instead of inheriting ib_server.Handler's own (which
    includes the IB/portfolio-only routes this process must never
    serve, since it never opens an IB Gateway connection and has none of
    the in-memory state -- last_price_by_ticker, positions_by_ticker,
    account_status, trades_by_ticker, open_orders -- those routes read)."""

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in STATIC_FILES:
            self._handle_static_file(STATIC_FILES[parsed.path])
        elif parsed.path == "/api/dataset-status":
            self._handle_dataset_status()
        elif parsed.path == "/api/scoring-formula":
            self._handle_scoring_formula()
        elif parsed.path == "/api/admin/pid":
            self._handle_pid()
        elif parsed.path == "/api/admin/run-status":
            self._handle_run_status()
        elif parsed.path == "/api/symbols":
            self._handle_symbols()
        elif parsed.path == "/api/sectors":
            self._handle_sectors()
        elif parsed.path == "/api/score-history":
            self._handle_score_history(parse_qs(parsed.query))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/admin/run-dataset":
            self._handle_run_dataset()
        elif parsed.path == "/api/admin/toggle-symbol":
            self._handle_toggle_symbol()
        elif parsed.path == "/api/admin/add-symbol":
            self._handle_add_symbol()
        elif parsed.path == "/api/admin/set-sector":
            self._handle_set_sector()
        else:
            self.send_response(404)
            self.end_headers()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8767
    server = ThreadingHTTPServer(("localhost", port), Handler)
    print(f"Serving screener-only API (no IB, no portfolio) on http://localhost:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()

"""
ib_server.py — tiny local HTTP server pushing IB Gateway last-price
and position updates to App.jsx over Server-Sent Events while the table is
open.

Talks to IB Gateway via ib_insync's socket API (the same connection
IBApp.connect() already uses), NOT the Client Portal Gateway's REST API —
that's a separate piece of IBKR software this project doesn't have running.
What's actually listening on IBApp.IBKR_BASE_URL's port (4001) is the
classic IB Gateway's TWS-API socket, a raw binary protocol that only
ib_insync speaks; hitting it with HTTPS/REST just gets you a TLS handshake
reset, no matter the client.

Both price ticks and position changes arrive as IB Gateway pushes them
(reqMktData/pendingTickersEvent, reqPositions/positionEvent) — nothing here
polls IB Gateway on a timer. /api/stream then re-pushes the current
snapshot to every connected browser the moment either changes, over one
long-lived SSE connection, instead of the browser polling on its own timer.

Run: python ib_server.py [port] [no_news]   (port default 8765)
Requires IB Gateway running and reachable at 127.0.0.1:4001, same
precondition as IBApp.connect(). Note reqMarketDataType(3) in
IBApp.connect() means delayed (15-20 min) price data unless your account
has a live data subscription and that's changed to type 1.

`no_news` (in either arg position, e.g. `python ib_server.py no_news`
or `python ib_server.py 8765 no_news`) skips *re-downloading* news
headlines from IB this run -- everything else (ticks, positions,
snapshots, trades, candlestick history) is unaffected, and news.json /
news_sentiment.json still get (re)written once at startup from whatever
was already cached on disk (see run_ib_client), so PeTable.jsx's News
Sentiment column keeps working off the last real download instead of
going empty. Useful for a quick restart when you just want prices back
and don't want to wait through FinBERT scoring a fresh backlog of
headlines, or don't want another IB news-headline pacing budget spent
this session.

Endpoints:
  GET /api/stream       -> text/event-stream; each `data:` line is
                           {"prices": {ticker: {last, bid, ask, timestamp}},
                            "positions": {ticker: {shares, avgCost}},
                            "account": {tag: value},
                            "trades": {ticker: {qty, value, realizedPnl,
                            commission}},
                            "pnl": {ticker: {dailyPnL, unrealizedPnL,
                            realizedPnL, position, value}},
                            "openOrders": [{ticker, action, orderType,
                            quantity, limitPrice, auxPrice, status,
                            filled, remaining}, ...]} — the full
                           current snapshot, sent on connect and again
                           whenever any of the six changes. `openOrders`
                           is every currently-working order (see
                           refresh_open_orders / IBApp.
                           get_open_orders_async) -- a LIST, not keyed by
                           ticker like the others, since one ticker can
                           have more than one working order at once.
                           Polled (IB Gateway has no "order changed" push
                           this file subscribes to) every
                           OPEN_ORDERS_REFRESH_SECONDS (30s -- much
                           tighter than `trades`' own 5-minute poll,
                           since a working order can fill or get
                           rejected at any moment, unlike a past fill).
                           `pnl` is
                           IBKR's own reqPnLSingle figures (see IBApp.
                           subscribe_position_pnl and this file's own
                           on_position/on_pnl_single) for every symbol
                           that's been held at any point since this
                           process started -- authoritative, IB-computed
                           per-position P&L, not the price-reconstruction
                           PositionsView.jsx used to compute client-side.
                           Deliberately never removed once a symbol
                           appears here, even after its position goes to
                           0 (fully closed out) -- IBKR keeps reporting
                           dailyPnL/realizedPnL for the rest of the
                           session, which is what lets PositionsView.jsx
                           show a same-day-closed position's P&L instead
                           of it just vanishing the moment shares hit 0
                           (a ticker present in `pnl` with position 0 is
                           exactly that case). Positions cover the whole account, not
                           just the top-ranked tickers: stream_prices_and_positions
                           asks for positions right after connecting and streams all
                           of them, uncapped, filling whatever's left of the
                           MAX_STREAMED_SYMBOLS budget with the
                           highest-ranked RATED_FOR_EXTRAS (Strong Buy/Buy/
                           Sell/Strong Sell) screener tickers; on_position
                           catches anything opened later the same way.
                           `prices` ends up covering every held stock plus
                           as many ranked, actionably-rated tickers as fit.
                           Stocks only — an
                           option and its underlying share a ticker symbol,
                           which this doesn't disambiguate. `trades` is
                           today's fills only (qty = signed net shares
                           traded today, value = sum(signedQty *
                           fillPrice), realizedPnl/commission = IB's own
                           FIFO-cost-basis figures, None rather than 0 if
                           this connection wasn't alive to see a fill live
                           -- see refresh_trades / IBApp.
                           get_today_executions_async's own docstring for
                           why realizedPnl needs a live-tracked fill) — and
                           only has an entry for a symbol actually traded
                           today. PositionsView.jsx separately derives
                           today's realized P&L client-side from `trades` +
                           `positions` + price history for any symbol
                           traded today but no longer held (see its own
                           comments) — mark-to-market vs. yesterday's
                           close, same convention every other daily figure
                           on that page uses, not
                           IB's FIFO-cost-basis definition.
  GET /api/last-prices  -> the current {ticker: {last, bid, ask, timestamp}} snapshot
                           as a one-shot JSON response. Kept for manual/curl
                           debugging.
  GET /api/positions    -> the current {ticker: {shares, avgCost}} snapshot
                           as a one-shot JSON response. Kept for
                           manual/curl debugging.
  GET /api/account      -> the current {tag: value} account-summary
                           snapshot (see IBApp.ACCOUNT_STATUS_TAGS) as a
                           one-shot JSON response. Kept for manual/curl
                           debugging.
  GET /api/trades       -> the current {ticker: {qty, value}} snapshot (see
                           `trades` above) as a one-shot JSON response.
                           Kept for manual/curl debugging.
  GET /api/open-orders  -> the current openOrders list (see above) as a
                           one-shot JSON response. Kept for manual/curl
                           debugging.
  GET /api/news         -> the current {ticker: [{articleId, time,
                           provider, headline, sentiment}, ...]} snapshot
                           (news_by_ticker, newest first per ticker) as a
                           one-shot JSON response. `sentiment` is FinBERT's
                           1 (very bearish) - 5 (very bullish) score (see
                           news_sentiment.py); same rolling NEWS_WINDOW_DAYS
                           window as news.json.

Also writes (not served — Asset.jsx/PeTable.jsx fetch these as static
files, same as main.py's data/price_history.json; all JSON downloader
output lives under data/, see main.py's DATA_DIR):
  data/price_history_hourly.json    {ticker: [{date, open, high, low, close,
                                volume}]} 1 month of hourly bars, IB
                                Gateway's own historical data
                                (reqHistoricalData), for candlestick +
                                volume charts.
  data/price_history_daily_3mo.json Same shape, 3 months of daily bars (plus
                                a one-off 2-year backfill, 2026-10-19 -- see
                                that file's own note -- merged in by date,
                                never pruned by the regular 3-month refresh).
  data/news_sentiment.json          {ticker: {articleId: score}} -- every
                                scored article's raw 1-5 FinBERT score
                                (see news_loop / news_sentiment.py), for
                                PeTable.jsx's screener column to average
                                per ticker itself, same rolling
                                NEWS_WINDOW_DAYS window as news.json.
  data/IB/news_bodies.json          {articleId: bodyText} -- a backend-only
                                scoring-input cache (see NEWS_BODIES_FILE's
                                own comment) of every article body fetched
                                for a headline+body re-score (news_sentiment.
                                score_articles), rather than the headline-only
                                score (news_sentiment.score_headlines) news_loop
                                gives every article automatically. Populated
                                two ways, both on demand rather than
                                automatically for every new headline
                                (reqNewsArticle has no bulk form, unlike
                                reqHistoricalNews -- see news_loop's own
                                docstring): GET /api/news/article
                                piggybacks a free re-score onto a user
                                viewing an article's body, and the Dataset
                                tab's news_sentiment Run button
                                (_force_rescore_news, via
                                _run_in_process_job) runs a deliberate,
                                scoped bulk pass. NOT synced into
                                web/public/ -- the frontend never reads
                                this file directly.
Both cover the top CANDLESTICK_TOP_N ranked tickers, every RATED_FOR_EXTRAS
ticker (Strong Buy/Buy/Sell/Strong Sell -- CANDLESTICK_TOP_N alone only
ever reaches the best-scoring/Buy end, since it's a top-N slice of a file
sorted ascending by score), and every ticker this process actually streams
a live price for (so a held position outside both of those, like an ETF
not even in sorted_screen.csv, still gets covered) — fetched once at
startup (see fetch_candlestick_history).
reqHistoricalData's pacing limit (IBApp.get_ib_historical_bars_async
defaults to 200 requests/6min, confirmed live against this account well
above IB's ~60/10min textbook figure) means this can still take a while
for hundreds of tickers x 2 series; it runs as a
background asyncio task on the same single IB Gateway connection as
everything else in this file (get_ib_historical_bars_async awaits each
request and sleeps via asyncio.sleep for pacing, instead of blocking),
so it never stalls live price/position streaming.

Any screener ticker (all of sorted_screen.csv) outside MAX_STREAMED_SYMBOLS
(so no live reqMktData subscription) still gets a `prices` entry — just
refreshed every SNAPSHOT_INTERVAL_SECONDS instead of live-ticking, via a
one-shot IB snapshot request (see snapshot_loop), also a background task
on that same single connection. A snapshot resolves once and releases its
market-data line immediately, so this costs nothing against
MAX_STREAMED_SYMBOLS regardless of how many tickers it covers.

Everything IB-facing in this file — live ticks/positions, candlestick
history, and snapshot polling — shares exactly one IB Gateway connection
(clientId 0, run_ib_client) as concurrent asyncio tasks on one event loop,
running in its own background thread; the HTTP server below runs on the
main thread and never touches IB Gateway, so it doesn't add a second
client. IB Gateway/TWS shows one connected API client for this process,
not three.

The streaming server also refreshes PORTFOLIO_PERFORMANCE_FILE AND
TRADES_FILE (this account's real Flex-Query trade history, NOT
trades_loop's own TODAY-only live-socket fills below) on its own -- see
performance_loop, one of the background asyncio tasks run_ib_client
starts (same pattern as snapshot_loop/trades_loop): once immediately on
startup, then every PERFORMANCE_REFRESH_SECONDS for as long as the
process stays up. Both share this one cycle deliberately -- explicit
instruction: the trades Flex Query should refresh "at the same time" as
the portfolio one, since both are Flex Web Service queries against the
same account. `python ib_server.py performance [YYYY-MM-DD]`/`python
ib_server.py trades [YYYY-MM-DD]` (below) are the standalone one-shot
versions of the exact same fetches, for a manual refresh or a specific
start date without waiting on the server's own schedule or running the
streaming server at all.

One-shot mode: `python ib_server.py performance [YYYY-MM-DD]`
fetches real day-by-day account NAV history via an IBKR Flex Query — not
the streaming server, doesn't touch IB Gateway on port 4001 at all — then
writes PORTFOLIO_PERFORMANCE_FILE and exits. See fetch_account_performance
for why a Flex Query, not the TWS-API socket, is what this needs.
"""

import asyncio
import csv
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from dateutil.parser import isoparse

from modules.IBApp import IBApp
from ib_insync import ContFuture, Future
from modules.styles import STYLE_TILT_LIMIT, load_ticker_styles, style_sign
from main import (
    HISTORY_DIR,
    IB_REFRESH_COOLDOWN_SECONDS,
    OUTPUT_CSV,
    RATED_FOR_EXTRAS,
    RAW_DATA_FILE,
    RAW_STATEMENTS_FILE,
    SORTED_SCREEN_CSV,
    SYMBOLS_FILE,
    _ib_refresh_recently_completed,
    _mark_ib_refresh_completed,
    _merge_bar_series,
    _prune_inactive_tickers,
    _update_missings,
    load_rated_tickers,
    load_top_tickers,
)
from modules.finra import SHORT_INTEREST_FILE
from main import PRICE_HISTORY_FILE as YAHOO_PRICE_HISTORY_FILE
from modules.news_sentiment import (
    clean_headline,
    fast_path_score,
    headline_importance,
    score_articles,
    score_headlines,
    strip_boilerplate,
)
from modules.eulerpool import (
    CASHFLOW_FILE,
    FAIR_VALUE_FILE,
    FORWARD_EPS_FILE,
    GRADES_FILE,
    INCOME_STATEMENT_FILE,
    QUARTERLY_INCOME_STATEMENT_FILE,
    SHORT_VOLUME_FILE,
)
from modules.scoring import FACTOR_WEIGHTS, is_biotech_sector, most_recent_completed_trading_day, most_recent_expected_ib_bar_date
from modules.sector_groups import EXACT as SECTOR_GROUP_EXACT
from modules.sec_edgar import FORM4_FILE, THIRTEENF_FILE, THIRTEENF_HOLDERS_FILE, XBRL_FACTS_FILE
from modules.social_sentiment import SENTIMENT_FILE
from modules.theme_classifier import TAXONOMY_FILE, TICKER_THEMES_FILE

# IB caps this account at ~100 CONCURRENT market-data lines (100 hits error
# 101, "Max number of tickers has been reached"). That pool is shared with
# fetch_snapshot_prices' reqTickersAsync bursts (SNAPSHOT_CHUNK_SIZE lines
# at once), NOT just the persistent reqMktData subscriptions here -- the
# old comment claiming snapshots don't count was wrong (confirmed live:
# error 101 on every snapshot sweep while 99 persistent lines were held).
# So this is held well below the ceiling to leave SNAPSHOT_CHUNK_SIZE of
# headroom: 75 persistent + a 20-line snapshot burst = ~95 peak.
MAX_STREAMED_SYMBOLS = 75
# Every JSON file this process writes lives here -- see main.py's DATA_DIR
# for why. Duplicated rather than imported from main.py's own DATA_DIR
# since main.py already creates the directory on import and this module
# already imports from main.py (SORTED_SCREEN_CSV, load_top_tickers) --
# no need for a second os.makedirs.
DATA_DIR = "data"
# IB Gateway-derived files -- bars, live-account exports, news headlines,
# and today's fills -- see main.py's own IB_DIR for why; same
# duplicated-not-imported reasoning as DATA_DIR above.
IB_DIR = os.path.join(DATA_DIR, "IB")
# Computed/rewritten-every-run outputs, blended from multiple sources
# rather than straight from any one of them (sorted_screen.csv itself,
# and recommendations.json, built from sorted_screen.csv + news + SEC
# EDGAR + FINRA + raw_data.json) -- see main.py's own OUTPUT_DIR; same
# duplicated-not-imported reasoning.
OUTPUT_DIR = os.path.join(DATA_DIR, "output")
HOURLY_HISTORY_FILE = os.path.join(IB_DIR, "price_history_hourly.json")
DAILY_HISTORY_FILE = os.path.join(IB_DIR, "price_history_daily_3mo.json")
PORTFOLIO_PERFORMANCE_FILE = os.path.join(DATA_DIR, "portfolio_performance.json")
TRADES_FILE = os.path.join(IB_DIR, "trades.json")
NEWS_FILE = os.path.join(IB_DIR, "news.json")
NEWS_SENTIMENT_FILE = os.path.join(OUTPUT_DIR, "news_sentiment.json")
# {articleId: bodyText} -- a backend-only scoring-input cache for
# news_sentiment.score_articles (see _fetch_article_bodies), deliberately
# separate from NEWS_FILE: the frontend never needs bulk article bodies
# (News tab/GET /api/news show headlines only; a single body is fetched
# lazily via GET /api/news/article only when a user expands one), so this
# is never added to the sync-data copy into web/public/. Pruned in lockstep
# with news_by_ticker (see _prune_and_write_news) -- bounded by the same
# NEWS_WINDOW_DAYS rolling window, not kept forever. Exists so a future
# scoring-algorithm change (like fast_path_score's own market-recap rule)
# can re-score an already-fetched article's real body text without
# spending reqNewsArticle's paced budget on IB a second time.
NEWS_BODIES_FILE = os.path.join(IB_DIR, "news_bodies.json")
RECOMMENDATIONS_FILE = os.path.join(OUTPUT_DIR, "recommendations.json")
BACKTEST_FILE = os.path.join(OUTPUT_DIR, "backtest.json")
# Hand-maintained list of cash / short-term-Treasury-equivalent tickers
# (IB01, SGOV, ...) the frontend keeps out of every exposure/long-short
# figure -- served static, same as the generated files above.
CASH_FILE = os.path.join(DATA_DIR, "cash.json")
# See modules/l2_depth.py's own L2_DEPTH_FILE -- same path, served static
# the same way, for RecommendationsView.tsx's position-sizer modal.
L2_DEPTH_FILE = os.path.join(IB_DIR, "l2_depth.json")
# See export_daily_history_on_demand -- a one-off multi-year backtest
# export, IB-derived like everything else under IB_DIR, but -- unlike
# every other file in it, which stays gitignored generated output (see
# .gitignore's individually-listed entries) -- is meant to be committed
# into git by hand afterward, so it's deliberately NOT in that list.
TS_EXPORT_FILE = os.path.join(IB_DIR, "ts.json")

# GET /api/dataset-status (see _handle_dataset_status) -- every generated
# file the web app's Dataset tab reports on, paired with the exact command
# that regenerates it (None for a hand-maintained input no command
# produces) and a one-line note on what that command needs (network,
# live IB Gateway, or neither). This is the single place that pairing is
# defined; the endpoint just stat()s each path at request time -- nothing
# here is refreshed on a timer, so the tab always reflects the real files
# on disk, not a cached snapshot of them.
# "id" is this row's own stable identity -- what the client sends back to
# say which row's button it means (see _handle_run_dataset) and what the
# frontend keys the table row on. Separate from "path" because more than
# one row can point at the same file (Screener ranking and its Rescore
# row below both regenerate SORTED_SCREEN_CSV, just via a different,
# lighter command), so path alone isn't a safe unique key any more.
#
# "run", where not None, is what that row's single Run button executes
# (see _handle_run_dataset/_run_subprocess_job/_run_in_process_job) --
# exactly one command per row/button, never a choice of several: a row
# that can be regenerated more than one way (all/prices/rescore) gets one
# row per command instead (see Screener ranking/Screener ranking
# (prices)/Screener ranking (rescore) below), so every button always
# just says "Run" and does the one thing its row's label/command/notes
# describe.
#   {"kind": "subprocess", "argv": [...]} spawns `python -u <argv>` (e.g.
#     ["main.py", "rescore"] or ["ib_server.py", "performance"]) as a
#     real child process and streams its stdout.
#   {"kind": "in_process", "target": "daily"|"hourly"} instead calls
#     refresh_daily_history_on_demand/refresh_hourly_history_on_demand
#     directly on this server's own already-connected IB Gateway
#     connection, the same routing `python main.py ibprices`/`ibhprices`
#     themselves fall into once they notice this server is up (see
#     main.py's refresh_ib_daily_history) -- spawning `python main.py
#     ibprices` as a literal child process here would just print that
#     routing message and then sit blocked on an HTTP call back to this
#     same process for however long the fetch takes, with zero per-
#     ticker output of its own to show.
#   {"kind": "in_process", "target": "rescore_news"} calls
#     _force_rescore_news directly, same "no useful child-process output"
#     reasoning -- makes no IB API calls of its own (re-scores from
#     already-cached article bodies only, never fetches a new one -- see
#     that function's own docstring), but is still scheduled onto the
#     shared ib_loop (see _run_in_process_job's own comment on why, not a
#     separate event loop of its own), so it still needs that loop
#     actually running.
# None means no button: the only command for that file needs an argument
# this UI doesn't collect (`symbol TICKER ...`, `themes TICKER ...` for a
# specific ticker), or there's no one-shot command for that file at all
# (hand-maintained input, or written only by a background loop while the
# server itself runs).
DATASETS = [
    {
        "id": "screener_ranking",
        "path": SORTED_SCREEN_CSV,
        "label": "Screener ranking",
        "command": "python main.py all",
        "notes": "or `prices` (lighter, skips fresh-within-FRESH_HOURS tickers) / `rescore` (offline, no fetch, just re-ranks what's already downloaded) -- see the two rows below",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "all"]},
    },
    {
        "id": "screener_ranking_prices",
        "path": SORTED_SCREEN_CSV,
        "label": "Screener ranking (prices)",
        "command": "python main.py prices",
        "notes": "reuses screen_data.csv as-is, only refreshes the momentum score (still hits yfinance once per ticker) -- lighter than `all`, which also re-fetches forward P/E itself",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "prices"]},
    },
    {
        "id": "screener_ranking_rescore",
        "path": SORTED_SCREEN_CSV,
        "label": "Screener ranking (rescore)",
        "command": "python main.py rescore",
        "notes": "zero network calls -- recomputes momentum/meanReversion from IB's daily/hourly bars + price_history.json's cached yfinance closes already on disk (see add_momentum_from_cache), then re-ranks; for when only the scoring itself changed, or to pick up ibprices/ibhprices without a full fetch",
        "network": None,
        "run": {"kind": "subprocess", "argv": ["main.py", "rescore"]},
    },
    {
        "id": "screen_data",
        "path": OUTPUT_CSV,
        "label": "Screen data (raw, unranked)",
        "command": "python main.py all",
        "notes": "or `prices` / `rescore` -- see the Screener ranking rows above, both of which rewrite this file too",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "all"]},
    },
    {
        "id": "gross_margins",
        "path": OUTPUT_CSV,
        "label": "Gross margins (backfill)",
        "command": "python main.py grossmargin",
        "notes": "backfills grossMargins (scoring.margin_rank's third component) onto tickers already in screen_data.csv from before this factor existed -- `all`/`prices` also pick it up as a side effect for any ticker they fetch fresh",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "grossmargin"]},
    },
    {
        "id": "insider_ownership",
        "path": OUTPUT_CSV,
        "label": "Insider ownership (backfill)",
        "command": "python main.py insiderown",
        "notes": "backfills heldPercentInsiders (scoring.insiders_rank's ownership component) onto tickers already in screen_data.csv from before this factor existed -- `all`/`prices` also pick it up as a side effect for any ticker they fetch fresh",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "insiderown"]},
    },
    {
        "id": "symbol_universe",
        "path": SYMBOLS_FILE,
        "label": "Symbol universe",
        "command": None,
        "notes": "hand-maintained input -- not written by any command",
        "network": None,
        "run": None,
    },
    {
        "id": "raw_yahoo_payloads",
        "path": RAW_DATA_FILE,
        "label": "Raw Yahoo Finance payloads",
        "command": "python main.py all",
        "notes": "or `symbol TICKER ...` -- not `prices`/`rescore`, neither of which touches this file",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "all"]},
    },
    {
        "id": "yahoo_price_history",
        "path": YAHOO_PRICE_HISTORY_FILE,
        "label": "Daily price history, 1mo (Yahoo)",
        "command": "python main.py yfprices",
        "notes": "lightest option -- yfinance closes only, no forward-PE/momentum-score pipeline; `all`/`prices`/`symbol TICKER ...` also refresh this as a side effect",
        "network": "Yahoo Finance",
        "run": {"kind": "subprocess", "argv": ["main.py", "yfprices"]},
    },
    {
        "id": "ib_hourly",
        "path": HOURLY_HISTORY_FILE,
        "label": "Hourly candlesticks (IB Gateway)",
        "command": "python main.py ibhprices",
        "notes": "restarting this server also refreshes it (same fetch, plus daily candlesticks); the CLI command routes through this server's own IB Gateway connection when it's running (see main.py's refresh_ib_hourly_history), so it no longer needs the server stopped first",
        "network": "Live IB Gateway",
        "run": {"kind": "in_process", "target": "hourly"},
    },
    {
        "id": "ib_daily",
        "path": DAILY_HISTORY_FILE,
        "label": "Daily candlesticks, 3mo (IB Gateway)",
        "command": "python main.py ibprices",
        "notes": "restarting this server also refreshes it (same fetch, plus hourly candlesticks); the CLI command routes through this server's own IB Gateway connection when it's running (see main.py's refresh_ib_daily_history), so it no longer needs the server stopped first",
        "network": "Live IB Gateway",
        "run": {"kind": "in_process", "target": "daily"},
    },
    {
        "id": "social_sentiment",
        "path": SENTIMENT_FILE,
        "label": "Social sentiment (StockTwits)",
        "command": "python main.py all",
        "notes": "only `all`, not `prices`/`rescore`",
        "network": "StockTwits",
        "run": {"kind": "subprocess", "argv": ["main.py", "all"]},
    },
    {
        "id": "news_headlines",
        "path": NEWS_FILE,
        "label": "News headlines",
        "command": None,
        "notes": "written by this server's own news_loop while it's running -- no one-shot command",
        "network": "Live IB Gateway",
        "run": None,
    },
    {
        "id": "news_sentiment",
        "path": NEWS_SENTIMENT_FILE,
        "label": "News sentiment (FinBERT)",
        "command": None,
        "notes": "headline-only at first sight, upgraded to headline+body within the last 24h as body_fetch_loop catches up; Run force-rescores the WHOLE cache with current rules using whatever bodies are already cached -- no IB Gateway needed, local CPU only",
        "network": "Live IB Gateway (body_fetch_loop) + local CPU",
        "run": {"kind": "in_process", "target": "rescore_news"},
    },
    {
        "id": "form4",
        "path": FORM4_FILE,
        "label": "Insider transactions (SEC Form 4)",
        "command": "python main.py form4",
        "notes": None,
        "network": "SEC EDGAR",
        "run": {"kind": "subprocess", "argv": ["main.py", "form4"]},
    },
    {
        "id": "xbrl",
        "path": XBRL_FACTS_FILE,
        "label": "Company financials (SEC XBRL)",
        "command": "python main.py xbrl",
        "notes": None,
        "network": "SEC EDGAR",
        "run": {"kind": "subprocess", "argv": ["main.py", "xbrl"]},
    },
    {
        "id": "13f",
        "path": THIRTEENF_FILE,
        "label": "Institutional holdings (13F)",
        "command": "python main.py 13f",
        "notes": "bulk SEC download, ~90MB",
        "network": "SEC EDGAR",
        "run": {"kind": "subprocess", "argv": ["main.py", "13f"]},
    },
    {
        "id": "short_interest",
        "path": SHORT_INTEREST_FILE,
        "label": "Short interest (FINRA)",
        "command": "python main.py shortinterest",
        "notes": None,
        "network": "FINRA",
        "run": {"kind": "subprocess", "argv": ["main.py", "shortinterest"]},
    },
    {
        "id": "eulerpool_grades",
        "path": GRADES_FILE,
        "label": "Analyst grades (Eulerpool)",
        "command": "python main.py eulerpool",
        "notes": "full upgrade/downgrade/init/maintain history, maintain included -- self-throttling, no-ops if already younger than GRADES_MAX_AGE_DAYS (3d) unless run with `overwrite`; feeds scoring.analyst_grade_mix / analyst_consensus_score",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpool"]},
    },
    {
        "id": "eulerpool_fair_value",
        "path": FAIR_VALUE_FILE,
        "label": "Fair-value upside (Eulerpool)",
        "command": "python main.py eulerpool",
        "notes": "same-day snapshot, always refetched (no history to preserve) -- feeds scoring.fair_value_rank, its own factor in every scoring column",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpool"]},
    },
    {
        "id": "eulerpool_forward_estimates",
        "path": FORWARD_EPS_FILE,
        "label": "Forward EPS/revenue estimates (Eulerpool)",
        "command": "python main.py eulerpool",
        "notes": "same-day snapshot, always refetched -- EPS pair blends 50/50 with yfinance into forwardEps/fwdEps0y/1y (derive.reconcile_forward_eps); revenue pair derives eulerRevGrowth1y, feeding scoring.exp_revenue_growth_rank and simulations.py's own ownGrowthRate",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpool"]},
    },
    {
        "id": "eulerpool_short_volume",
        "path": SHORT_VOLUME_FILE,
        "label": "Daily short-volume ratio (Eulerpool)",
        "command": "python main.py eulerpool",
        "notes": "10-trading-day trailing average of FINRA's own daily short-sale volume tape, same-day snapshot, always refetched -- feeds scoring.short_volume_ratio_rank, its own standalone factor (split out of short_interest_rank 2026-10-31)",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpool"]},
    },
    {
        "id": "eulerpool_cashflow",
        "path": CASHFLOW_FILE,
        "label": "Cashflow statements, annual (Eulerpool)",
        "command": "python main.py eulerpoolcashflow",
        "notes": "full-replace snapshot (no point-in-time archive, always overwrites with today's figures), confirmed live NOT stale the way Eulerpool's own balance sheet is -- feeds derive.reconcile_price_to_fcf's own 2-way yfinance/Eulerpool blend (fcf_rank), {{out:2026-12-13}}",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpoolcashflow"]},
    },
    {
        "id": "eulerpool_income_annual",
        "path": INCOME_STATEMENT_FILE,
        "label": "Income statements, annual (Eulerpool)",
        "command": "python main.py eulerpoolincome",
        "notes": "full-replace snapshot, confirmed live not stale -- feeds derive.reconcile_sec_fundamentals' own 3rd (Eulerpool) leg for profitMargins/operatingMargins (margin_rank) and derive.fy_diluted_eps_growth's own full-fiscal-year confirming leg for earningsGrowth (earnings_growth_rank), {{out:2026-12-13}}",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpoolincome"]},
    },
    {
        "id": "eulerpool_income_quarterly",
        "path": QUARTERLY_INCOME_STATEMENT_FILE,
        "label": "Income statements, quarterly (Eulerpool)",
        "command": "python main.py eulerpoolincome",
        "notes": "same command as the annual row above (one fetch, both cadences) -- trailing-4-quarter diluted EPS sum feeds derive.reconcile_trailing_eps, now trailingPE's own PRIMARY source whenever yfinance's quarterlyIncomeStmt has no Diluted EPS row at all (confirmed live, the common case as of {{out:2026-12-13}})",
        "network": "Eulerpool",
        "run": {"kind": "subprocess", "argv": ["main.py", "eulerpoolincome"]},
    },
    {
        "id": "raw_yf_statements",
        "path": RAW_STATEMENTS_FILE,
        "label": "Raw Yahoo Finance statement DataFrames",
        "command": "python main.py download",
        "notes": "income_stmt/quarterly_income_stmt/eps_trend/earnings_estimate/earnings_dates/upgrades_downgrades per ticker (modules.IBApp.get_yf_statements) -- feeds epsVolatility, the epsRevision trend, revenueGrowth's cross-check, earnings_surprise/earnings_pead, and (added {{out:2026-12-13}}) analyst_conviction_rank's own yfinance-sourced consensus leg (blended with Eulerpool's). 72h freshness window per ticker (STATEMENTS_FRESH_HOURS), not refetched on every download run",
        "network": "yfinance",
        "run": {"kind": "subprocess", "argv": ["main.py", "download"]},
    },
    {
        "id": "theme_taxonomy",
        "path": TAXONOMY_FILE,
        "label": "Theme taxonomy",
        "command": None,
        "notes": "hand-maintained input -- not written by any command",
        "network": None,
        "run": None,
    },
    {
        "id": "ticker_themes",
        "path": TICKER_THEMES_FILE,
        "label": "Ticker → theme classification",
        "command": "python main.py themes [TICKER ...]",
        "notes": "Run button classifies every held position (no tickers given -- needs a live IB Gateway connection just to list them); for specific tickers instead, use the CLI form, which is fully offline",
        "network": "Live IB Gateway only via the Run button (no tickers)",
        "run": {"kind": "subprocess", "argv": ["main.py", "themes"]},
    },
    {
        "id": "recommendations",
        "path": RECOMMENDATIONS_FILE,
        "label": "Recommendations",
        "command": "python main.py recommendations",
        "notes": "offline, reads only files already on disk; also auto-rebuilt now by anything that rewrites Screener ranking (all/prices/rescore/symbol)",
        "network": None,
        "run": {"kind": "subprocess", "argv": ["main.py", "recommendations"]},
    },
    {
        "id": "portfolio_performance",
        "path": PORTFOLIO_PERFORMANCE_FILE,
        "label": "Portfolio performance (Flex Query)",
        "command": "python ib_server.py performance [YYYY-MM-DD]",
        "notes": "Run button omits the date, which falls back to PORTFOLIO_START_DATE (see fetch_account_performance); for a specific start date instead, use the CLI form -- also auto-refreshed every 6h by the running server regardless",
        "network": "IBKR Flex Web Service (not IB Gateway)",
        "run": {"kind": "subprocess", "argv": ["ib_server.py", "performance"]},
    },
    {
        "id": "trades",
        "path": TRADES_FILE,
        "label": "Past trades (Flex Query)",
        "command": "python ib_server.py trades [YYYY-MM-DD]",
        "notes": "Run button omits the date (no client-side trim); for a specific start date instead, use the CLI form. Merges by tradeID into whatever's already on disk, so repeated runs accumulate rather than only ever showing the query's own configured window -- also auto-refreshed every 6h by the running server regardless, in the same cycle as portfolio performance (same Flex Web Service account, one shared timer)",
        "network": "IBKR Flex Web Service (not IB Gateway)",
        "run": {"kind": "subprocess", "argv": ["ib_server.py", "trades"]},
    },
    {
        "id": "backtest",
        "path": BACKTEST_FILE,
        "label": "Backtesting",
        "command": "python main.py backtest",
        "notes": "offline; scores every data/output/history/sorted_screen <YYYYMMDD>.csv snapshot forward one week against IB's daily bars -- per rating bucket, equal-weight weekly return / vol / Sharpe. New weeks appear by dropping another dated snapshot into that folder; also re-run by `rescore`",
        "network": None,
        "run": {"kind": "subprocess", "argv": ["main.py", "backtest"]},
    },
]

# {request path: file path} served fresh from disk on every request (see
# _handle_static_file) -- every file web/'s own sync-data npm script
# copies into web/public/ once at `npm run dev` startup (see
# package.json), which is why every page's own fetch('/sorted_screen.csv')-
# style call used to go stale the moment a Dataset-tab Run (or any CLI
# download) rewrote the REAL file: that public/ copy never updates again
# until the dev server restarts. vite.config.js proxies exactly these
# same request paths to this server during `npm run dev` instead, so
# these keys must match what every page's existing fetch() calls already
# use, unchanged -- keep both dicts in sync by hand if either changes.
STATIC_FILES = {
    "/sorted_screen.csv": SORTED_SCREEN_CSV,
    "/raw_data.json": RAW_DATA_FILE,
    "/social_sentiment.json": SENTIMENT_FILE,
    "/news_sentiment.json": NEWS_SENTIMENT_FILE,
    "/price_history.json": YAHOO_PRICE_HISTORY_FILE,
    "/price_history_hourly.json": HOURLY_HISTORY_FILE,
    "/price_history_daily_3mo.json": DAILY_HISTORY_FILE,
    "/portfolio_performance.json": PORTFOLIO_PERFORMANCE_FILE,
    "/trades.json": TRADES_FILE,
    "/theme_taxonomy.json": TAXONOMY_FILE,
    "/ticker_themes.json": TICKER_THEMES_FILE,
    "/sec/form4/insider_transactions.json": FORM4_FILE,
    "/sec/13f/institutional_holdings.json": THIRTEENF_FILE,
    "/sec/13f/institutional_holders.json": THIRTEENF_HOLDERS_FILE,
    "/recommendations.json": RECOMMENDATIONS_FILE,
    "/backtest.json": BACKTEST_FILE,
    "/cash.json": CASH_FILE,
    "/l2_depth.json": L2_DEPTH_FILE,
    "/ARKK_HOLDINGS.csv": os.path.join(DATA_DIR, "ARKK_HOLDINGS.csv"),
}

# Which DATASETS entries are {ticker: [{date, close, ...}, ...]} time series
# worth a staleness check in the first place -- every other file either
# isn't a series at all (raw_data.json, sorted_screen.csv) or is itself the
# authoritative "last touched" signal (mtime IS the real freshness there).
# These two are exactly the pair the RecommendationsView.tsx/PositionsView.
# tsx/ScreenerView.tsx previousClose() helpers read from -- see their own
# "pick whichever of daily/monthly is more recent" logic.
_PRICE_HISTORY_STALENESS_PATHS = {YAHOO_PRICE_HISTORY_FILE, DAILY_HISTORY_FILE}

# most_recent_completed_trading_day (see scoring.py) is the "what date
# should a settled close exist for by now" heuristic this staleness check
# is built on. Confirmed live (2026-08-18): yfinance's own period="1mo"
# history call skips 2026-08-17 entirely for every ticker checked, so even
# a same-morning re-fetch still shows Friday 08-14 as the latest prior-day
# bar until the next real trading day's close arrives and ages the gap out
# of relevance. That's not a bug in this check -- that's exactly the
# condition the Dataset tab's warning exists to surface, since the same
# gap is what silently flipped the sign on RecommendationsView.tsx's
# daily-move reading for at least one held ticker (PUMP) before it was
# caught.


def _price_history_staleness(path):
    """{"latestBarDate": "YYYY-MM-DD", "expectedBarDate": ..., "stale":
    bool} for a {ticker: [{date, close}, ...]} file -- latestBarDate is
    the MODE (most common) last-bar date BEFORE today across every ticker,
    not simply each series' raw last entry. Today's own bar is deliberately
    excluded from consideration, mirroring previousClose()'s own
    lastBarBeforeToday on the frontend exactly (see PositionsView.tsx/
    RecommendationsView.tsx/ScreenerView.tsx): yfinance's intraday fetch
    often carries a same-day "close" that's really just the latest trade
    price, not a settled close, so a file can have a bar dated today
    while still being missing the one previousClose() actually needs.
    Confirmed live: right after a same-morning re-fetch, this file's raw
    last entry was already today's date, which would've read as "fresh"
    -- but the bar previousClose() actually falls back to was still
    Friday's, 3 calendar days stale, because the real Monday close was
    simply never returned by yfinance for anyone. Using the mode (not the
    max) means a handful of individually-stuck tickers (a delisting, a
    persistent fetch failure) don't flip this on when the universe as a
    whole is current -- the mode is what most tickers actually have,
    which is what a systemic fetch failure actually moves (confirmed
    live: a partial yfinance rate-limit once left ~99% of tickers stuck
    days behind while the file's own mtime still looked fresh, since it
    gets rewritten even when most of its content didn't change). None if
    the file is missing/unparseable or carries no qualifying series at
    all."""
    try:
        with open(path) as f:
            history = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    today = datetime.now().date().isoformat()
    prev_dates = []
    for series in history.values():
        for bar in reversed(series):
            bar_date = bar["date"][:10]
            if bar_date < today:
                prev_dates.append(bar_date)
                break
    if not prev_dates:
        return None
    latest_bar_date = Counter(prev_dates).most_common(1)[0][0]
    expected_bar_date = most_recent_completed_trading_day()
    return {
        "latestBarDate": latest_bar_date,
        "expectedBarDate": expected_bar_date,
        "stale": latest_bar_date < expected_bar_date,
    }
# The query's own range starts 2026-06-30/07-01, but the Portfolio tab's
# charts are meant to start later than that -- explicit instruction: show
# from Oct 1 on, not from just after the account's real first trading day.
# Only trims rows client-side, same as passing this as fetch_account_
# performance's start_date argument -- doesn't shrink what IBKR generates.
PORTFOLIO_START_DATE = "2026-07-03"
# Candlestick coverage is capped separately from MAX_STREAMED_SYMBOLS — it's
# not a live-data budget, it's how many tickers IB's paced reqHistoricalData
# (200 requests/6min, see IBApp.get_ib_historical_bars_async) can
# realistically cover in one run. 500 tickers x 2 series is ~30 minutes;
# the full sorted_screen.csv (~1,663 tickers) would be ~1.7 hours.
CANDLESTICK_TOP_N = 500
HEARTBEAT_SECONDS = 15

app = IBApp()
last_price_by_ticker = {}
# Front-month equity-index futures shown on the Positions page (explicit instruction):
# {"ES": {...}, "NQ": {...}} -- kept out of last_price_by_ticker on purpose, since
# "ES" is also Eversource's stock ticker. Filled by on_pending_tickers (secType FUT)
# from the subscriptions index_futures_loop maintains.
INDEX_FUTURES = (("ES", "CME", "S&P 500 e-mini"), ("NQ", "CME", "Nasdaq-100 e-mini"))
index_futures = {}
_index_future_contracts = {}  # {root: subscribed Future}
positions_by_ticker = {}
account_status = {}
# {ticker: {"qty": signed net shares traded today, "value": sum(signedQty *
# fillPrice)}} — see IBApp.get_today_executions_async / refresh_trades.
# PositionsView.jsx uses this to mark shares traded today at their own
# fill price instead of assuming the whole position was held since
# yesterday's close.
trades_by_ticker = {}
# [{ticker, action, orderType, quantity, limitPrice, auxPrice, status,
# filled, remaining}, ...] -- every currently-working order (see
# refresh_open_orders / IBApp.get_open_orders_async). A list, not a
# ticker-keyed map (see refresh_open_orders' own comment on why).
open_orders = []
# {ticker: {dailyPnL, unrealizedPnL, realizedPnL, position, value}} -- IBKR's
# own reqPnLSingle figures, kept for every symbol ever held this process
# (never removed on going flat -- see on_position/on_pnl_single below and
# this file's own module docstring). The live PnLSingle OBJECTS themselves
# (not this serializable snapshot) live in _pnl_singles_by_conid/
# _symbol_by_conid just below.
pnl_by_ticker = {}
# conId -> the live PnLSingle object ib_insync updates in place (see
# IBApp.subscribe_position_pnl) -- held onto so on_position doesn't
# re-subscribe a conId it's already watching. conId -> symbol is a
# separate map since PnLSingle updates (on_pnl_single) only carry conId,
# never the symbol itself.
_pnl_singles_by_conid = {}
_symbol_by_conid = {}
lock = threading.Lock()
# Set once by run_ib_client to the asyncio event loop it owns -- lets the
# HTTP handler thread (GET /api/news/article) schedule a one-off coroutine
# (app.get_news_article_async) onto that loop via run_coroutine_threadsafe,
# the same way every other IB Gateway call in this file is confined to
# run_ib_client's single connection/event loop.
ib_loop = None

# Symbols with an active reqMktData subscription — every held position plus
# the highest-ranked tickers up to MAX_STREAMED_SYMBOLS up front, plus
# anything on_position finds a new nonzero position for afterward. Guards
# against double-subscribing the same symbol.
streamed_symbols = set()

# One Queue per connected SSE client; broadcast() drops the latest snapshot
# into each. maxsize=1 because only the current state matters here, not a
# history of every intermediate tick — a slow client just skips ahead to
# whatever's newest instead of falling behind on a backlog.
subscribers = []
subscribers_lock = threading.Lock()

# Throttles the high-frequency event callbacks below (on_pending_tickers/
# on_position/on_pnl_single/on_account_value -- IBKR pushes PnL updates
# "roughly once a second per subscribed conId" per on_pnl_single's own
# docstring, so with N held/streamed tickers that's on the order of N
# broadcasts/sec) -- explicit instruction, 2026-10-19, after the frontend
# review found this was the root cause of the Positions/Recommendations
# pages "getting stuck": every one of those broadcasts replaces
# positions/prices with a brand-new object on the frontend, which
# invalidates several expensive useMemo chains (portfolio VaR, the
# ~1,900-candidate gate-filtering) that were only meant to recompute when
# something actually changed, not several times a second. Those four
# handlers now just set this flag instead of calling broadcast() directly;
# broadcast_loop() below flushes it at most once every
# BROADCAST_INTERVAL_SECONDS. The OTHER broadcast() call sites (snapshot_
# loop, trades_loop, open_orders_loop, take-profit, startup) are already on
# their own multi-second-or-longer cadence and call broadcast() directly,
# unthrottled -- immediate delivery there is both correct and cheap (one
# call every few minutes, not several a second).
BROADCAST_INTERVAL_SECONDS = 5
_broadcast_dirty = False
_broadcast_dirty_lock = threading.Lock()


def _mark_broadcast_dirty():
    global _broadcast_dirty
    with _broadcast_dirty_lock:
        _broadcast_dirty = True


async def broadcast_loop():
    """Flushes _mark_broadcast_dirty()'s flag into an actual broadcast() at
    most once every BROADCAST_INTERVAL_SECONDS -- see that flag's own
    comment for why. A quiet period (no ticks) costs nothing: the flag
    stays False and this loop just sleeps."""
    global _broadcast_dirty
    while True:
        await asyncio.sleep(BROADCAST_INTERVAL_SECONDS)
        with _broadcast_dirty_lock:
            dirty, _broadcast_dirty = _broadcast_dirty, False
        if dirty:
            broadcast()


def _extract_price(ticker):
    """Mirrors IBApp.on_pending_tickers' last/bid/ask/close fallback, since
    `last` is often stale or NaN outside of regular trading hours."""
    price = ticker.last
    if price is None or math.isnan(price) or price <= 0:
        for alt in (ticker.bid, ticker.ask, ticker.close):
            if alt and not math.isnan(alt) and alt > 0:
                return alt
        return None
    return price


def broadcast():
    with lock:
        payload = json.dumps({
            "prices": last_price_by_ticker,
            "positions": positions_by_ticker,
            "account": account_status,
            "trades": trades_by_ticker,
            "pnl": pnl_by_ticker,
            "openOrders": open_orders,
            "futures": index_futures,
        })
    with subscribers_lock:
        for q in subscribers:
            if q.full():
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
            q.put_nowait(payload)


def _clean(v):
    """A real, positive quote, or None — IB Gateway reports NaN (or a
    stale 0/negative) for bid/ask outside regular trading hours or on a
    thinly-quoted symbol, same as the last/close fields _extract_price
    already guards against."""
    return v if v is not None and not math.isnan(v) and v > 0 else None


def on_pending_tickers(tickers):
    now = datetime.now().isoformat(timespec="seconds")
    with lock:
        for t in tickers:
            if getattr(t.contract, "secType", "") == "FUT":
                _on_index_future_tick(t, now)
                continue
            price = _extract_price(t)
            if price is not None:
                last_price_by_ticker[t.contract.symbol] = {
                    "last": price,
                    "bid": _clean(t.bid),
                    "ask": _clean(t.ask),
                    "timestamp": now,
                }
    _mark_broadcast_dirty()


def _on_index_future_tick(t, now):
    """Caller holds `lock`. Level = last (bid/ask/close fallback); change is vs the
    previous session's close/settle IB reports as ticker.close."""
    c = t.contract
    root = c.symbol
    if root not in dict((r, None) for r, _, _ in INDEX_FUTURES):
        return
    price = _extract_price(t)
    prev = _clean(t.close)
    entry = index_futures.setdefault(root, {})
    label = next(lbl for r, _, lbl in INDEX_FUTURES if r == root)
    entry.update(label=label, contract=c.localSymbol or root, expiry=c.lastTradeDateOrContractMonth, timestamp=now)
    if price is not None:
        entry["last"] = price
    if prev and prev > 0:
        entry["prevClose"] = prev
    if entry.get("last") and entry.get("prevClose"):
        entry["change"] = entry["last"] - entry["prevClose"]
        entry["changePct"] = entry["last"] / entry["prevClose"] - 1


async def index_futures_loop():
    """Subscribes to the front-month contract of each INDEX_FUTURES root and
    re-checks the front month every hour, so a quarterly roll moves the
    subscription to the new contract on its own."""
    while True:
        for root, exchange, _ in INDEX_FUTURES:
            try:
                cont = ContFuture(root, exchange)
                qualified = await app.ib.qualifyContractsAsync(cont)
                if not qualified or not cont.conId:
                    print(f"Index futures: could not resolve the front month of {root}")
                    continue
                current = _index_future_contracts.get(root)
                if current is not None and current.conId == cont.conId:
                    continue
                fut = Future(conId=cont.conId, exchange=exchange)
                await app.ib.qualifyContractsAsync(fut)
                if current is not None:
                    app.ib.cancelMktData(current)
                app.ib.reqMktData(fut, "", False, False)
                _index_future_contracts[root] = fut
                print(f"Index futures: streaming {root} front month {fut.localSymbol} (conId={fut.conId})")
            except Exception as exc:
                print(f"Index futures: {root} subscription failed: {exc!r}")
        await asyncio.sleep(3600)


def _safe_float(v):
    """Coerces to a plain float, or None if that's not possible/meaningful.
    Guards three real gotchas: ib_insync can hand back a Decimal (JSON-
    serializable floats only, not Decimal — a bare Decimal here would throw
    inside json.dumps and break every subsequent broadcast, not just this
    one field); IBKR occasionally reports NaN avgCost for positions with an
    unknown cost basis (e.g. certain corporate actions) — a NaN that
    reaches json.dumps gets written out as the bare token `NaN`, which is
    not valid JSON and makes the browser's JSON.parse reject the whole
    message; and PnLSingle's realizedPnL is IBKR's C++ DBL_MAX sentinel
    (sys.float_info.max, 1.7976931348623157e+308 -- not NaN, so the
    isnan() check alone doesn't catch it) for a conId with no realized P&L
    yet today -- confirmed live (GOOG, a long held but not traded today).
    That's a real (JSON-legal) float, so it would otherwise sail through
    to the frontend as a nonsense multi-hundred-digit number instead of
    the "nothing realized today" it actually means."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or abs(f) >= sys.float_info.max:
        return None
    return f


def on_position(position):
    """Fired once per existing position right after reqPositions() is
    called (an initial snapshot burst — see stream_prices_and_positions, which waits
    for this before building its subscription list), then again on every
    future change for the life of the process. The streamed_symbols check
    below is what catches a position opened after that startup batch: a
    newly-held ticker outside the top-ranked set gets its price
    subscription added here, on the fly, using the contract IBKR already
    gave us (a real account position always has a resolved conId, no
    qualifyContracts round-trip needed).

    Also subscribes reqPnLSingle the same reactive way, the first time a
    given conId is seen with a nonzero position -- see IBApp.
    subscribe_position_pnl. Deliberately NOT re-subscribed or torn down
    when this same conId later reports shares back to 0 (a closed
    position): the whole point is that IBKR keeps reporting that conId's
    dailyPnL/realizedPnL for the rest of the session even after it goes
    flat (see this file's own module docstring) -- tearing the
    subscription down here the moment shares hit 0 would throw that
    away right when it becomes useful."""
    symbol = position.contract.symbol
    shares = _safe_float(position.position)
    with lock:
        if not shares:
            positions_by_ticker.pop(symbol, None)
        else:
            positions_by_ticker[symbol] = {"shares": shares, "avgCost": _safe_float(position.avgCost)}

    if shares and symbol not in streamed_symbols:
        streamed_symbols.add(symbol)
        c = position.contract
        # IBKR's position report reflects the contract's actual execution/
        # booking venue (e.g. BATS for a stock also listed elsewhere) —
        # that's not necessarily an exchange this account has market-data
        # permissions for. Every other contract in this codebase routes
        # through SMART (see IBApp.make_contract); force this one to match
        # rather than silently subscribing to a venue that returns nothing.
        c.exchange = "SMART"
        print(f"reqMktData (from position): {symbol} (conId={c.conId}, exchange={c.exchange})")
        app.ib.reqMktData(c, "", False, False)

    con_id = position.contract.conId
    if shares and con_id not in _pnl_singles_by_conid:
        _symbol_by_conid[con_id] = symbol
        print(f"reqPnLSingle (from position): {symbol} (conId={con_id})")
        _pnl_singles_by_conid[con_id] = app.subscribe_position_pnl(con_id)

    _mark_broadcast_dirty()


def on_pnl_single(pnl_single):
    """Fired on every reqPnLSingle update for a conId subscribed by
    on_position above -- IBKR pushes these on its own cadence (roughly
    once a second per subscribed conId while the market's open),
    independent of price ticks or position changes, so this needs its
    own broadcast() call rather than piggybacking on-position's. Keeps
    reporting (position 0, dailyPnL/realizedPnL still populated,
    unrealizedPnL 0) for a symbol closed out earlier today -- see this
    file's own module docstring -- since on_position never cancels the
    subscription just because shares went to 0."""
    symbol = _symbol_by_conid.get(pnl_single.conId)
    if symbol is None:
        return
    with lock:
        pnl_by_ticker[symbol] = {
            "dailyPnL": _safe_float(pnl_single.dailyPnL),
            "unrealizedPnL": _safe_float(pnl_single.unrealizedPnL),
            "realizedPnL": _safe_float(pnl_single.realizedPnL),
            "position": _safe_float(pnl_single.position),
            "value": _safe_float(pnl_single.value),
        }
    _mark_broadcast_dirty()


# Attempts per symbol, so a genuinely-unfixable 10168 (e.g. no market
# data permission for that contract at all) doesn't retry forever.
_market_data_retries = {}


def on_market_data_error(reqId, errorCode, errorString, contract):
    """Retries a reqMktData call that failed with error 10168 ("Requested
    market data is not subscribed. Delayed market data is not enabled.").
    This fires when a request races ahead of reqMarketDataType(3)'s own
    confirmation landing at IB Gateway — stream_prices_and_positions' asyncio.sleep(1)
    before reqPositions() narrows that window but doesn't close it, since
    IB Gateway's ack for reqMarketDataType has no fixed latency; whichever
    of on_position's reactive subscribes happen to fire before it lands
    get this error, and ib_insync itself never retries a failed request,
    so a symbol caught in that window would otherwise go the entire
    process lifetime with no live price. By the time this error round-
    trips back here, reqMarketDataType(3) is certain to have landed, so
    the retry succeeds."""
    if errorCode != 10168 or contract is None:
        return
    symbol = contract.symbol
    attempts = _market_data_retries.get(symbol, 0)
    if attempts >= 3:
        print(f"Giving up on {symbol} after {attempts} reqMktData retries (error 10168)")
        return
    _market_data_retries[symbol] = attempts + 1
    print(f"Retrying reqMktData for {symbol} after error 10168 (attempt {attempts + 1})")
    app.ib.reqMktData(contract, "", False, False)


def on_account_value(av):
    """Fired per account-value update once subscribed (see
    reqAccountUpdates in stream_prices_and_positions) — an initial burst covering
    everything IBKR reports, then again whenever a value changes. Only
    IBApp.ACCOUNT_STATUS_TAGS are kept, same curated set
    format_account_status prints as a table."""
    if av.tag not in IBApp.ACCOUNT_STATUS_TAGS:
        return
    with lock:
        try:
            account_status[av.tag] = float(av.value)
        except (TypeError, ValueError):
            account_status[av.tag] = av.value
    _mark_broadcast_dirty()


async def fetch_candlestick_history(streamed_tickers):
    """Runs as a background asyncio task on the single shared IB Gateway
    connection (see run_ib_client) — get_ib_historical_bars_async awaits
    each reqHistoricalData call and paces via asyncio.sleep rather than
    blocking, so fetching two series for hundreds of tickers (which can
    take hours) never stalls live prices/positions or snapshot polling
    sharing that same connection's event loop.

    Covers the top CANDLESTICK_TOP_N ranked tickers, unioned with every
    RATED_FOR_EXTRAS ticker (Strong Buy/Buy/Sell/Strong Sell) and with
    streamed_tickers (every ticker actually streamed a live price —
    positions and ranked fill alike) so a held position outside the top
    N, like an ETF that isn't even in sorted_screen.csv, still gets
    covered rather than silently dropped.

    The RATED_FOR_EXTRAS union matters because CANDLESTICK_TOP_N alone
    only ever reaches the BEST-scoring end of the ranking -- load_top_tickers
    takes the first N rows of a file already sorted ascending by score, so
    a Strong Sell sitting near the bottom of ~1900 scored tickers is never
    in that slice no matter how large N is, only a held position would
    pull it in via streamed_tickers. Confirmed in practice: before this
    union, 96% of Buy/Strong Buy tickers had hourly bars (and so a real
    meanReversion reading) but only 11% of Sell/Strong Sell ones did --
    explicit instruction to fix that gap, since RecommendationsView.jsx's
    Short-side mean-reversion gate is only as good as this coverage.
    Same RATED_FOR_EXTRAS scope MAX_STREAMED_SYMBOLS already uses to fill
    out live-price streaming (see this module's own docstring above), just
    applied here too.

    Writes HOURLY_HISTORY_FILE and DAILY_HISTORY_FILE once each series is
    done; Asset.jsx fetches them as static files, same as
    main.py's price_history.json. Merges BY DATE into whatever's already
    on disk (see main._merge_bar_series) rather than replacing each file
    wholesale -- explicit instruction: this used to overwrite both files
    outright on every server startup, which both dropped any ticker that
    had fallen out of today's top-N/rated/streamed scope entirely AND
    truncated every remaining ticker back to just its "3 M" window,
    silently losing older history (e.g. an August snapshot) on nothing
    more than a routine restart."""
    ranked = set(load_top_tickers(SORTED_SCREEN_CSV, CANDLESTICK_TOP_N))
    rated = set(load_rated_tickers(SORTED_SCREEN_CSV, RATED_FOR_EXTRAS))
    covered = ranked | rated
    tickers = sorted(covered | set(streamed_tickers))
    print(
        f"Candlestick history covers {len(tickers)} ticker(s): top {len(ranked)} ranked "
        f"+ {len(rated - ranked)} rated-for-extras-but-outside-top-N "
        f"+ {len(set(tickers) - covered)} streamed-but-otherwise-uncovered "
        f"(e.g. positions outside both of those)"
    )

    print(f"Fetching 3mo hourly bars for {len(tickers)} ticker(s) (this can take a while, paced by IB's rate limit)...")
    hourly = await app.get_ib_historical_bars_async(tickers, "3 M", "1 hour")
    try:
        with open(HOURLY_HISTORY_FILE) as f:
            existing_hourly = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        existing_hourly = {}
    hourly = _merge_bar_series(existing_hourly, hourly)
    hourly = _prune_inactive_tickers(hourly, keep_extra=tickers)
    with open(HOURLY_HISTORY_FILE, "w") as f:
        json.dump(hourly, f)
    print(f"Wrote {HOURLY_HISTORY_FILE} ({sum(1 for v in hourly.values() if v)}/{len(hourly)} tickers with bars, {len(tickers)} in this run's scope)")

    print(f"Fetching 3mo daily bars for {len(tickers)} ticker(s)...")
    daily = await app.get_ib_historical_bars_async(tickers, "3 M", "1 day")
    try:
        with open(DAILY_HISTORY_FILE) as f:
            existing_daily = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        existing_daily = {}
    daily = _merge_bar_series(existing_daily, daily)
    daily = _prune_inactive_tickers(daily, keep_extra=tickers)
    with open(DAILY_HISTORY_FILE, "w") as f:
        json.dump(daily, f)
    print(f"Wrote {DAILY_HISTORY_FILE} ({sum(1 for v in daily.values() if v)}/{len(daily)} tickers with bars, {len(tickers)} in this run's scope)")


async def refresh_daily_history_on_demand(log_fn=None, tickers=None, overwrite=False, duration="3 M", force=False):
    """POST /api/admin/refresh-ib-daily (see _handle_refresh_ib_daily) --
    runs main.py's own download_ib_daily_history logic (same staleness
    gate: only a ticker whose existing bar is missing or older than
    most_recent_expected_ib_bar_date() actually gets refetched) on THIS
    process's already-connected clientId-0 IB Gateway connection, instead
    of main.py opening a second one itself. Exists because IB Gateway
    refuses a second simultaneous API connection while this server is
    running (confirmed live, times out regardless of clientId -- see
    main.py's IB_HISTORY_CLIENT_ID comment) -- `python main.py ibprices`
    (and, now, `all` -- see main.py's download_all) calls this endpoint
    instead of app.connect()-ing whenever it detects this server is up
    (see main.py's refresh_ib_daily_history).

    tickers, if given (the request body's own JSON array -- see
    _handle_refresh_ib_daily), is used as-is instead of the default
    scope -- explicit instruction: `ibprices`/`all` now request this for
    the WHOLE active universe, not just the ranked/rated/held subset.
    Default (no tickers given, e.g. the Dataset tab's Run button, which
    posts no body) is unchanged: top CANDLESTICK_TOP_N ranked union
    RATED_FOR_EXTRAS union every currently-held ticker -- held read
    straight off positions_by_ticker (already populated live by
    on_position) rather than a fresh reqPositions() round-trip.

    An explicit tickers list is also gated by a 3h cooldown, shared with
    main.py via the same on-disk IB_REFRESH_STATE_FILE (see
    _ib_refresh_recently_completed/_mark_ib_refresh_completed, imported
    from main.py) -- if an explicit-scope refresh already completed
    within the last IB_REFRESH_COOLDOWN_SECONDS, this returns immediately
    without touching IB Gateway at all, unless overwrite=True (only
    `python main.py all overwrite` sets that). The default (implicit)
    scope is never gated by this cooldown -- it keeps only its own
    per-ticker staleness gate below, same as before.

    Merges BY DATE into the existing DAILY_HISTORY_FILE (see
    main._merge_bar_series), same as fetch_candlestick_history's own
    startup fetch now does too -- explicit instruction: a refetched
    ticker's IB "3 M" window must never silently drop bars older than
    that window, whether from this staleness-gated on-demand path or the
    startup one.

    log_fn, if given, is called with a line of progress text as it
    happens (one ticker at a time via get_ib_historical_bars_async's own
    on_ticker, plus a line before/after the batch) -- used by the
    Dataset tab's Run button (see _run_in_process_job) to show live
    per-ticker progress; the HTTP endpoint above calls this with no
    log_fn, unchanged from before.

    duration/force (explicit instruction, 2026-10-19): a one-off deeper
    pull -- e.g. main.py's `backfill-daily` mode asking for "2 Y" -- without
    permanently widening the regular 3-month refresh everything else here
    keeps using by default. force=True skips the staleness gate entirely
    (every requested ticker is refetched, not just the ones whose last bar
    is behind) -- needed because a ticker already current-as-of-today under
    the normal 3-month window would otherwise never be seen as "stale"
    just because its HISTORY is shallow; depth, not recency, is what a
    backfill is for. Still merges BY DATE into DAILY_HISTORY_FILE (see
    main._merge_bar_series) exactly like the regular path -- a backfill
    only ever adds bars, never replaces or truncates what's already there."""
    explicit_scope = tickers is not None
    if explicit_scope and not overwrite and _ib_refresh_recently_completed("daily"):
        msg = f"IB daily history was already fully refreshed within the last {IB_REFRESH_COOLDOWN_SECONDS // 3600}h -- skipping (run `python main.py all overwrite` to force)"
        if log_fn:
            log_fn(msg)
        return {"skipped": True, "tickersTotal": len(tickers)}
    if tickers is None:
        ranked = set(load_top_tickers(SORTED_SCREEN_CSV, CANDLESTICK_TOP_N))
        rated = set(load_rated_tickers(SORTED_SCREEN_CSV, RATED_FOR_EXTRAS))
        with lock:
            held = set(positions_by_ticker)
        tickers = sorted(ranked | rated | held)

    try:
        with open(DAILY_HISTORY_FILE) as f:
            existing = json.load(f)
    except FileNotFoundError:
        existing = {}
    expected = most_recent_expected_ib_bar_date()
    stale = list(tickers) if force else [t for t in tickers if not existing.get(t) or existing[t][-1]["date"][:10] < expected]
    if not stale:
        if log_fn:
            log_fn(f"IB daily history already current for all {len(tickers)} candidate ticker(s); skipping IB Gateway fetch")
        if explicit_scope:
            _mark_ib_refresh_completed("daily")
            _update_missings("ib_daily", [t for t in tickers if not existing.get(t)])
        return {"skipped": True, "tickersTotal": len(tickers)}

    if log_fn:
        log_fn(f"Fetching IB {duration} daily bars for {len(stale)}/{len(tickers)} stale/missing ticker(s) (paced, can take a while)...")
    fresh = await app.get_ib_historical_bars_async(stale, duration, "1 day", on_ticker=(lambda s: log_fn(f"Fetching {s}...")) if log_fn else None)
    existing = _merge_bar_series(existing, fresh)
    existing = _prune_inactive_tickers(existing, keep_extra=tickers)
    with open(DAILY_HISTORY_FILE, "w") as f:
        json.dump(existing, f)
    got = sum(1 for v in fresh.values() if v)
    if log_fn:
        log_fn(f"Wrote {DAILY_HISTORY_FILE} ({got}/{len(stale)} fetched tickers had bars; {len(existing)} tickers total on file)")
    if explicit_scope:
        _mark_ib_refresh_completed("daily")
        _update_missings("ib_daily", [t for t in tickers if not existing.get(t)])
    return {"skipped": False, "tickersTotal": len(tickers), "staleFetched": len(stale), "gotBars": got}


async def refresh_hourly_history_on_demand(log_fn=None, tickers=None, overwrite=False):
    """POST /api/admin/refresh-ib-hourly (see _handle_refresh_ib_hourly)
    -- the hourly twin of refresh_daily_history_on_demand: same reason
    for existing, same scope/tickers-param/overwrite-param/cooldown/
    log_fn behavior (see that function's docstring), just against
    HOURLY_HISTORY_FILE via "3 M"/"1 hour" bars instead of the daily
    file/duration."""
    explicit_scope = tickers is not None
    if explicit_scope and not overwrite and _ib_refresh_recently_completed("hourly"):
        msg = f"IB hourly history was already fully refreshed within the last {IB_REFRESH_COOLDOWN_SECONDS // 3600}h -- skipping (run `python main.py all overwrite` to force)"
        if log_fn:
            log_fn(msg)
        return {"skipped": True, "tickersTotal": len(tickers)}
    if tickers is None:
        ranked = set(load_top_tickers(SORTED_SCREEN_CSV, CANDLESTICK_TOP_N))
        rated = set(load_rated_tickers(SORTED_SCREEN_CSV, RATED_FOR_EXTRAS))
        with lock:
            held = set(positions_by_ticker)
        tickers = sorted(ranked | rated | held)

    try:
        with open(HOURLY_HISTORY_FILE) as f:
            existing = json.load(f)
    except FileNotFoundError:
        existing = {}
    expected = most_recent_expected_ib_bar_date()
    stale = [t for t in tickers if not existing.get(t) or existing[t][-1]["date"][:10] < expected]
    if not stale:
        if log_fn:
            log_fn(f"IB hourly history already current for all {len(tickers)} candidate ticker(s); skipping IB Gateway fetch")
        if explicit_scope:
            _mark_ib_refresh_completed("hourly")
            _update_missings("ib_hourly", [t for t in tickers if not existing.get(t)])
        return {"skipped": True, "tickersTotal": len(tickers)}

    if log_fn:
        log_fn(f"Fetching IB 3mo hourly bars for {len(stale)}/{len(tickers)} stale/missing ticker(s) (paced, can take a while)...")
    fresh = await app.get_ib_historical_bars_async(stale, "3 M", "1 hour", on_ticker=(lambda s: log_fn(f"Fetching {s}...")) if log_fn else None)
    existing = _merge_bar_series(existing, fresh)
    existing = _prune_inactive_tickers(existing, keep_extra=tickers)
    with open(HOURLY_HISTORY_FILE, "w") as f:
        json.dump(existing, f)
    got = sum(1 for v in fresh.values() if v)
    if log_fn:
        log_fn(f"Wrote {HOURLY_HISTORY_FILE} ({got}/{len(stale)} fetched tickers had bars; {len(existing)} tickers total on file)")
    if explicit_scope:
        _mark_ib_refresh_completed("hourly")
        _update_missings("ib_hourly", [t for t in tickers if not existing.get(t)])
    return {"skipped": False, "tickersTotal": len(tickers), "staleFetched": len(stale), "gotBars": got}


async def export_daily_history_on_demand(duration, log_fn=None):
    """POST /api/admin/export-daily-history (see
    _handle_export_daily_history) -- a one-off bulk daily-bars pull for
    backtesting/analysis, NOT the regular scoring pipeline (that's
    refresh_daily_history_on_demand, DAILY_3MO_HISTORY_FILE, always "3
    M"). Same connection-routing reasoning as every other on-demand
    endpoint here, same ranked/rated/held ticker scope as
    refresh_daily_history_on_demand -- but takes `duration` as a
    parameter (e.g. "2 Y") instead of hardcoding "3 M", and always
    fetches every ticker in scope rather than only the stale ones, since
    an export like this wants one consistent, complete pull, not a
    merge with whatever partial history happens to already be on disk.
    Writes TS_EXPORT_FILE (ts.json) fresh each call -- overwritten
    wholesale, not merged, since this is a standalone snapshot for
    someone to move into git themselves, not a file the rest of this
    app reads back."""
    ranked = set(load_top_tickers(SORTED_SCREEN_CSV, CANDLESTICK_TOP_N))
    rated = set(load_rated_tickers(SORTED_SCREEN_CSV, RATED_FOR_EXTRAS))
    with lock:
        held = set(positions_by_ticker)
    tickers = sorted(ranked | rated | held)

    if log_fn:
        log_fn(f"Fetching {duration} of daily bars for {len(tickers)} ticker(s) (paced, can take a while)...")
    fresh = await app.get_ib_historical_bars_async(
        tickers, duration, "1 day", on_ticker=(lambda s: log_fn(f"Fetching {s}...")) if log_fn else None
    )
    with open(TS_EXPORT_FILE, "w") as f:
        json.dump(fresh, f)
    got = sum(1 for v in fresh.values() if v)
    if log_fn:
        log_fn(f"Wrote {TS_EXPORT_FILE} ({got}/{len(tickers)} tickers had bars)")
    return {"tickersTotal": len(tickers), "gotBars": got, "outputPath": TS_EXPORT_FILE}


# Prices for every screener ticker (all of sorted_screen.csv, not just a
# top-ranked slice) NOT among the MAX_STREAMED_SYMBOLS this process holds
# a persistent reqMktData subscription for — refreshed periodically via
# IB's *snapshot* request (reqMktData with snapshot=True), which resolves
# once and releases its market-data line rather than holding one open.
# A snapshot line is short-lived, but while it's open it still counts
# toward IB's ~100-concurrent-line cap (confirmed: error 101 when a
# SNAPSHOT_CHUNK_SIZE burst overlapped the persistent subscriptions) --
# hence MAX_STREAMED_SYMBOLS is set to leave a chunk's worth of headroom.
SNAPSHOT_INTERVAL_SECONDS = 300  # 5 minutes
# reqTickersAsync fires one CONCURRENT snapshot reqMktData line per
# contract in the chunk and awaits them all, so the chunk size is bounded
# by IB's ~100-concurrent-line cap MINUS the MAX_STREAMED_SYMBOLS
# persistent subscriptions this process already holds (they share one
# pool -- see MAX_STREAMED_SYMBOLS' own comment). 75 persistent + 20 here
# = ~95 peak, safely under 100. A full ~1,600-ticker sweep is then ~80
# chunks of (resolve + 1s delay) ≈ 3-4 min, which still fits inside the
# 5-minute SNAPSHOT_INTERVAL_SECONDS cycle -- 4x more often than the old
# 20-minute one, so off-live-stream rows (much of the 100-name target
# portfolio) refresh far sooner AND without tripping error 101.
SNAPSHOT_CHUNK_SIZE = 20
SNAPSHOT_CHUNK_DELAY_SECONDS = 1


async def fetch_snapshot_prices(tickers):
    """One-shot {last, bid, ask} per ticker via ib_insync's reqTickersAsync
    (a snapshot reqMktData per contract, awaited concurrently within each
    chunk and released the moment each resolves — no separate connection
    and no fixed sleep(11) needed, unlike the old per-symbol sync
    version). Skips (rather than raising on) any ticker make_contract or
    qualifyContracts can't resolve, same as stream_prices_and_positions'
    own batch subscribe."""
    contracts = {}
    for t in tickers:
        c = app.make_contract(t)
        if c is not None:
            contracts[t] = c
    if not contracts:
        return {}

    qualified = await app.ib.qualifyContractsAsync(*contracts.values())
    unqualified = sorted(set(contracts) - {c.symbol for c in qualified})
    if unqualified:
        print(f"Snapshot: qualifyContracts() rejected: {', '.join(unqualified)}")

    results = {}
    for i in range(0, len(qualified), SNAPSHOT_CHUNK_SIZE):
        chunk = qualified[i : i + SNAPSHOT_CHUNK_SIZE]
        snapshot_tickers = await app.ib.reqTickersAsync(*chunk)
        for tk in snapshot_tickers:
            price = _extract_price(tk)
            if price is not None:
                results[tk.contract.symbol] = {"last": price, "bid": _clean(tk.bid), "ask": _clean(tk.ask)}
        if i + SNAPSHOT_CHUNK_SIZE < len(qualified):
            await asyncio.sleep(SNAPSHOT_CHUNK_DELAY_SECONDS)
    return results


async def snapshot_loop():
    """Runs forever as a background asyncio task on the single shared IB
    Gateway connection (see run_ib_client) — reqTickersAsync + asyncio.sleep
    mean a slow round-trip here never risks stalling live prices/positions
    or the candlestick fetch sharing that same connection's event loop.

    Every SNAPSHOT_INTERVAL_SECONDS, refreshes the price for every ticker
    in sorted_screen.csv that isn't already covered by a live reqMktData
    subscription — the whole screener, not just a top-ranked slice, so
    every asset in the Screener tab shows a price even when it's far
    outside the MAX_STREAMED_SYMBOLS live-streamed set. Recomputed fresh
    each cycle (not once at startup) since streamed_symbols can grow over
    the process's life as on_position picks up newly opened positions,
    and sorted_screen.csv's own ranking can change between cycles too.

    Ordered by _priority_tickers -- whatever's actually rendering as a
    card on the Recommendations tab (Long/Short first, then the
    Strong Buy/Strong Sell "blocked" audit section, see that function's
    own docstring) goes first, then every other ranked ticker. A full
    sweep of ~1,600+ tickers can take several SNAPSHOT_CHUNK_SIZE-chunks
    to complete, and the old plain-file-order sweep meant Strong Sell
    (sorted_screen.csv's very last rows) was consistently the LAST thing
    refreshed each cycle -- exactly backwards from priority. This way the
    names actually on-screen right now get a fresh price earliest in the
    cycle even while the rest of the sweep is still in progress."""
    while True:
        priority = _priority_tickers()
        ranked = load_top_tickers(SORTED_SCREEN_CSV)
        ordered = priority + [t for t in ranked if t not in priority]
        with lock:
            tickers = [t for t in ordered if t not in streamed_symbols]
        if tickers:
            print(f"Snapshot: fetching {len(tickers)} screener ticker(s) outside the live stream...")
            results = await fetch_snapshot_prices(tickers)
            now = datetime.now().isoformat(timespec="seconds")
            with lock:
                for symbol, data in results.items():
                    last_price_by_ticker[symbol] = {**data, "timestamp": now}
            broadcast()
            print(f"Snapshot: got a price for {len(results)}/{len(tickers)} ticker(s)")
        await asyncio.sleep(SNAPSHOT_INTERVAL_SECONDS)


# A trade isn't pushed like a tick — IB Gateway has no "fills changed"
# event this file subscribes to — so today's executions need polling.
# Cheap and not paced (unlike reqHistoricalData), so a short interval is
# fine; this just trades off how stale a same-day trade's contribution to
# `trades` can be against how often it's worth re-asking.
TRADES_REFRESH_SECONDS = 300  # 5 minutes


async def refresh_trades():
    """Re-fetches today's fills (IBApp.get_today_executions_async) and
    replaces trades_by_ticker wholesale — each call already returns every
    fill for the day, not just new ones since last time, so there's
    nothing to merge incrementally."""
    global trades_by_ticker
    trades = await app.get_today_executions_async()
    with lock:
        trades_by_ticker = trades
    broadcast()
    if trades:
        print(f"Trades: {len(trades)} symbol(s) traded today: {', '.join(sorted(trades))}")


async def trades_loop():
    """Runs forever as a background asyncio task on the single shared IB
    Gateway connection (see run_ib_client), same pattern as snapshot_loop.
    Refreshes immediately on startup (the while loop's first iteration
    runs before its first sleep) so a trade made earlier today is already
    reflected in the very first /api/stream snapshot, not just after the
    first TRADES_REFRESH_SECONDS tick."""
    while True:
        await refresh_trades()
        await asyncio.sleep(TRADES_REFRESH_SECONDS)


# Same "no push event to key off, so poll" situation as trades above, but
# a materially shorter interval -- a working order is actionable (it can
# fill or get rejected any moment) in a way a past fill isn't, so letting
# this run as stale as TRADES_REFRESH_SECONDS would show a stale "still
# working" order well after it's actually filled or been cancelled.
OPEN_ORDERS_REFRESH_SECONDS = 30


def _serialize_open_trade(t):
    """One ib_insync Trade (order + contract + live orderStatus) down to
    the plain fields TradesView.tsx actually shows -- quantity/filled/
    remaining coerced through _safe_float for the same reasons every
    other numeric field in this file is (Decimal/NaN aren't JSON-safe).
    limitPrice/auxPrice are None for an order type that doesn't use them
    (e.g. a plain market order has no lmtPrice) rather than IB's own 0.0/
    unset-sentinel reading, which would otherwise show as a real $0 price."""
    o, st = t.order, t.orderStatus
    return {
        "ticker": t.contract.symbol,
        "action": o.action,
        "orderType": o.orderType,
        "quantity": _safe_float(o.totalQuantity),
        "limitPrice": _safe_float(o.lmtPrice) or None,
        "auxPrice": _safe_float(o.auxPrice) or None,
        "status": st.status,
        "filled": _safe_float(st.filled),
        "remaining": _safe_float(st.remaining),
    }


async def refresh_open_orders():
    """Re-fetches every currently-working order (IBApp.
    get_open_orders_async) and replaces open_orders wholesale -- same
    "each call already returns the full current set, nothing to merge
    incrementally" shape as refresh_trades. A list, not a {ticker: ...}
    map like trades_by_ticker -- a single ticker can have more than one
    working order at once (e.g. separate buy and sell orders), which a
    ticker-keyed map couldn't represent."""
    global open_orders
    trades = await app.get_open_orders_async()
    with lock:
        open_orders = [_serialize_open_trade(t) for t in trades]
    broadcast()
    if open_orders:
        print(f"Open orders: {len(open_orders)} working order(s): {', '.join(o['ticker'] for o in open_orders)}")


async def open_orders_loop():
    """Runs forever as a background asyncio task on the single shared IB
    Gateway connection (see run_ib_client), same pattern as trades_loop --
    refreshes immediately on startup, then every OPEN_ORDERS_REFRESH_SECONDS."""
    while True:
        await refresh_open_orders()
        await asyncio.sleep(OPEN_ORDERS_REFRESH_SECONDS)

# ---------------------------------------------------------------------- #
#  Automatic take-profit orders                                          #
# ---------------------------------------------------------------------- #
# Weekdays 10:00-16:00 America/New_York, every TAKE_PROFIT_CHECK_SECONDS: for each
# HELD position (cash equivalents excluded) whose live price is >=
# TAKE_PROFIT_TRIGGER_SD sd in its favour vs. the previous close, AND has
# moved no more than TAKE_PROFIT_MAX_STEP_SD sd over the last hour (checked every TAKE_PROFIT_CHECK_SECONDS),
# place a closing LIMIT for the whole position at previous close x
# (1 +/- TAKE_PROFIT_LIMIT_SD sd): SELL for a long, BUY for a short. DAY,
# regular hours only, transmitted. One order per ticker per day, none while
# a closing order for it is already working. Same rule the backtest uses
# (modules/backtest.py _position_pnl). Kill switch: AUTO_TAKE_PROFIT=0 in
# .env; log-only mode: AUTO_TAKE_PROFIT_DRY_RUN=1.
from types import SimpleNamespace  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from modules.backtest import RESTRICTED_PCT_2, TAKE_PROFIT_LIMIT_SD, TAKE_PROFIT_TRIGGER_SD  # noqa: E402
from modules.sector_groups import get_sector_group  # noqa: E402
from modules.derive import DAILY_MOVE_MIN_DAYS, DAILY_MOVE_SD_DAYS  # noqa: E402

AUTO_TAKE_PROFIT_ENABLED = os.getenv("AUTO_TAKE_PROFIT", "1") != "0"
AUTO_TAKE_PROFIT_DRY_RUN = os.getenv("AUTO_TAKE_PROFIT_DRY_RUN", "0") == "1"
# Window and every timestamp this robot uses are anchored to America/New_York
# (explicit instruction, 2026-10-26), not the server's local time zone -- NYSE
# hours are what this is actually tracking, and a Rome- (or any other-)
# local-time window drifts against them for a week every spring/fall, during
# the gap between the US and Europe's own DST switchovers (seen live:
# 2026-10-25 Europe fell back a week before the US does, so a Rome-anchored
# 16:00-22:00 window started an hour late against the market it's supposed
# to track). Anchoring to the market's own zone has no such gap, in either
# direction, on either side of the Atlantic.
TAKE_PROFIT_WINDOW = ((10, 0), (16, 0))   # America/New_York local time, weekdays
TAKE_PROFIT_CHECK_SECONDS = 600           # every 10 minutes
TAKE_PROFIT_MAX_STEP_SD = 0.5             # max move over the stability lookback
TAKE_PROFIT_STABILITY_SECONDS = 3600      # stability lookback: 1 hour (was 10 minutes), same as the backtest
# Explicit instruction, 2026-11-27: the live take-profit EXIT order (_tp_check
# only -- not _tp_closing_trades, which anchors to a fresh quote rather than
# prevClose*sd) should rest a bit further out than the bare TAKE_PROFIT_LIMIT_SD
# (1.6sd) level, so it isn't sitting exactly at the last-observed trigger level.
# Added on top of TAKE_PROFIT_LIMIT_SD before the bid/offer floor/ceiling check,
# so it only ever pushes the limit FURTHER from the market (the floor/ceiling
# logic still protects the other direction, pulling the limit back to the
# current bid/offer only when THAT is already more favorable).
TAKE_PROFIT_LIMIT_EXTRA_SD = 0.2
TAKE_PROFIT_STATE_FILE = os.path.join(IB_DIR, "take_profit_orders.json")
TAKE_PROFIT_LOG_FILE = os.path.join(IB_DIR, "take_profit_orders.log")
_TP_TZ = ZoneInfo("America/New_York")
_tp_bases = {"date": None, "base": {}}    # {ticker: (prev_close, sd)} for today
_tp_prev_price = {}                       # {ticker: [(epoch, price)]} recent samples, ~2h kept


def _tp_price_ago(hist, ticker, last):
    """Records `last` and returns the price TAKE_PROFIT_STABILITY_SECONDS ago
    (the newest sample at least that old), or None while there is no such
    sample yet -- the caller then waits, e.g. the first hour of the session."""
    now = time.time()
    samples = [x for x in hist.get(ticker, []) if now - x[0] <= 2 * TAKE_PROFIT_STABILITY_SECONDS]
    ref = next((p for t, p in reversed(samples) if now - t >= TAKE_PROFIT_STABILITY_SECONDS), None)
    samples.append((now, last))
    hist[ticker] = samples
    return ref


def _tp_read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _tp_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _tp_log(entry):
    line = json.dumps(entry)
    print(f"take-profit: {line}")
    verb = "Would place (dry run)" if entry.get("dryRun") else ("Placed" if entry.get("placed") else "FAILED to place")
    label = {"closing trade": "CLOSING TRADE: ", "entry": "ENTRY: "}.get(entry.get("tradeType"), "")
    # Entry orders carry a Sharpe gain (updatedSharpe - currentSharpe, see
    # _tp_entry_scan's Sharpe-improvement gate) -- shown in the feed so it's
    # visible WHY this trade was sent, not just that it was.
    sharpe_txt = ""
    if entry.get("updatedSharpe") is not None:
        cur = entry.get("currentSharpe")
        gain = entry.get("sharpeGain")
        cur_txt = "n/a" if cur is None else f"{cur:.2f}"
        gain_txt = "" if gain is None else f", +{gain:.2f}"
        sharpe_txt = f" (Sharpe {cur_txt} -> {entry['updatedSharpe']:.2f}{gain_txt})"
    # Day performance + sigma multiplier of the move vs. prevClose at order
    # time -- explicit instruction, 2026-11-10, so the feed shows WHAT move
    # triggered the order, not just the resulting Sharpe gain.
    move_txt = ""
    day_pct, move_sd = entry.get("dayPct"), entry.get("moveSd")
    if day_pct is not None and move_sd is not None:
        move_txt = f" [{day_pct:+.2%}, {move_sd:+.2f}σ vs prev close]"
    _tp_event("order", f"{label}{verb} {entry.get('action')} {entry.get('quantity')} {entry.get('ticker')} LMT "
                       f"{entry.get('limit')}{sharpe_txt}{move_txt}", order=entry)
    with open(TAKE_PROFIT_LOG_FILE, "a") as f:
        f.write(line + "\n")


def _tp_window_open(now):
    (h0, m0), (h1, m1) = TAKE_PROFIT_WINDOW
    return now.weekday() < 5 and (h0, m0) <= (now.hour, now.minute) < (h1, m1)


def _tp_day_bases(today_iso):
    """{ticker: (previous close, daily sd)} from bars dated before today."""
    if _tp_bases["date"] == today_iso:
        return _tp_bases["base"]
    base = {}
    for ticker, bars in _tp_read_json(DAILY_HISTORY_FILE).items():
        closes = [_safe_float(b.get("close")) for b in bars or [] if (b.get("date") or "")[:10] < today_iso]
        closes = [c for c in closes[-(DAILY_MOVE_SD_DAYS + 1):] if c and c > 0]
        rets = [b / a - 1 for a, b in zip(closes, closes[1:])]
        if len(rets) < DAILY_MOVE_MIN_DAYS:
            continue
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        if sd > 0:
            base[ticker] = (closes[-1], sd)
    _tp_bases.update(date=today_iso, base=base)
    return base


# ---- Closing trades for positions that are no longer Strong Buy / Strong Sell ----
# Explicit instruction (2026-10-04): a HELD long whose rating is no longer Strong
# Buy, or a HELD short whose rating is no longer Strong Sell, AND whose day is
# positive for the portfolio (a long above the previous close, a short below it),
# gets a closing LIMIT for the whole position CLOSING_TRADE_OFFSET_SD x sd (the
# 3-month daily sd, same as the take-profit rule) away from the offer (long:
# SELL at ask x (1 + 0.1 sd), i.e. 0.1 sd above the offer) / the bid (short: BUY
# at bid x (1 - 0.1 sd), 0.1 sd below the bid). Called a "closing trade" in the
# robot feed. Same window, 10-minute loop, regular hours only, one order per
# ticker per day (shared with take-profit via the day's state file), none while
# a closing order for it is already working. Needs a live ask/bid from today.
# Kill switch: AUTO_CLOSING_TRADES=0 in .env; it also obeys AUTO_TAKE_PROFIT=0
# and AUTO_TAKE_PROFIT_DRY_RUN=1 (log only, nothing sent).
CLOSING_TRADE_OFFSET_SD = 0.1
AUTO_CLOSING_TRADES_ENABLED = os.getenv("AUTO_CLOSING_TRADES", "1") != "0"
_tp_ratings = {"mtime": None, "ratings": {}}


def _tp_all_ratings():
    """{ticker: rating} for EVERY row of sorted_screen.csv (all five ratings,
    unlike _tp_screen_rows which keeps Strong Buy / Strong Sell only), reloaded
    when the file changes."""
    try:
        mtime = os.path.getmtime(SORTED_SCREEN_CSV)
    except OSError:
        return _tp_ratings["ratings"]
    if mtime != _tp_ratings["mtime"]:
        with open(SORTED_SCREEN_CSV, newline="") as f:
            ratings = {r["ticker"]: r.get("rating") for r in csv.DictReader(f) if r.get("ticker")}
        _tp_ratings.update(mtime=mtime, ratings=ratings)
    return _tp_ratings["ratings"]


# ---- Entry signals: gated by a Sharpe-improvement check, then SENT -------
# Explicit instruction (2026-10-03, revised 2026-10-23): in the same 10-minute
# loop, scan every Strong Buy / Strong Sell that is NOT blocked (same gates as
# the Recommendations tab: _passes_long_gates/_passes_short_gates incl. trend,
# earnings, low-vol, growth, plus the sim-return gate; the daily-move gate is
# replaced by the live move test below) -- but ONLY while the portfolio beta is
# inside +/-ENTRY_BETA_BAND (Positions page definition: sum(value x beta) / sum
# |value|, missing beta = 1).
# Candidate universe (explicit instruction, 2026-10-23, narrowed from 5% back
# to 2.5%): restricted to the "2.5% portfolio" -- RESTRICTED_PCT_2, the same
# cut RecommendationsView.tsx's in25RestrictedPortfolio and
# modules/backtest.py's entryRuleRestricted2 use -- i.e. a Strong Buy in the
# best 2.5% / Strong Sell in the worst 2.5% of sorted_screen.csv's own score
# ranking (that file is already written in ascending-score order by main.py's
# write_sorted_screen_csv, so this is just the row's own file-order index / n,
# same as recommendations.py's percentile_by_ticker -- no need to re-sort).
# Never a ticker already held (no adding to an open position).
# Trigger (explicit instruction, 2026-11-10, replaces the old single-sided
# favour_sd <= ENTRY_TRIGGER_SD_MAX cap): now a buy-the-dip/sell-the-high
# FLOOR, not a cap -- the live move must have already gone INTO the dip/
# rally (a Strong Buy trading BELOW its previous close, a Strong Sell
# trading ABOVE it) by at least ENTRY_TRIGGER_SD_MIN_ADVERSE sd before it's
# even a candidate. A move that's flat or the wrong way (a Strong Buy that's
# UP, a Strong Sell that's DOWN) no longer qualifies on its own -- the whole
# point of the change is to wait for the dip/rally rather than chase or,
# worse, enter against the stock's own current direction. Deliberately
# decoupled from TAKE_PROFIT_TRIGGER_SD (1.4sd, take-profit EXITS only,
# unchanged).
# Sharpe gate (explicit instruction, 2026-10-23): the single biggest change --
# a candidate that clears every gate above still only gets SENT when adding
# its exact order size to the account's current book would both IMPROVE the
# portfolio Sharpe ratio and leave it positive. Same Expected Return/
# Volatility/Sharpe formula as RecommendationsView.tsx's own position-sizer
# card (see _tp_sizer_sharpe below) -- "the same check the recommendation
# card runs," computed here against the account's REAL current positions
# instead of whatever's on screen. When there's no current Sharpe to compare
# against (e.g. the book is empty), only "positive" is required.
# The order that passes every gate would be sent at previous close -/+ LIMIT
# sd (Buy / Sell short); if the price is already beyond that level it rests
# on the passive quote instead (bid for a Buy, ask for a Sell). Size: see
# ENTRY_TARGET_PCT/ENTRY_MAX_PRICE_PCT below. Kill switches: AUTO_ENTRY_TRADES=0
# in .env disables the scan's sending path entirely (candidates are still
# scanned and logged as "considered"/"recommended"); AUTO_ENTRY_TRADES_DRY_RUN
# logs what WOULD be sent without transmitting -- same two-switch convention
# as AUTO_CLOSING_TRADES/AUTO_TAKE_PROFIT_DRY_RUN. DRY_RUN defaults ON here
# (explicit instruction, 2026-10-23, after ALB got actually entered live the
# first day this ran: entries are a recommendation only -- "it was effectively
# entered. that's wrong" -- unlike take-profit/closing trades, which stay
# live by default). Set AUTO_ENTRY_TRADES_DRY_RUN=0 in .env to actually send.
# One order attempt per ticker per day either way.
AUTO_ENTRY_TRADES_ENABLED = os.getenv("AUTO_ENTRY_TRADES", "1") != "0"
AUTO_ENTRY_TRADES_DRY_RUN = os.getenv("AUTO_ENTRY_TRADES_DRY_RUN", "1") == "1"
ENTRY_BETA_BAND = 0.5
# Explicit instruction: a signal the beta rule would block is still logged (betaBlocked=True,
# shown as "beta-blocked" in the activity feed) so it can be reviewed; every other gate still applies.
# Exposure rules (explicit instruction, 2026-10-03), on top of the beta rule:
# beta -> a BUY needs portfolio beta < +ENTRY_BETA_BAND and a SELL needs beta >
# -ENTRY_BETA_BAND (so inside the band both are allowed, above it only sells,
# below -band only buys); a BUY is not entered into a sector whose NET weight
# (signed position value / NetLiquidation, cash equivalents excluded) is above
# +ENTRY_SECTOR_NET_LIMIT, nor an industry above +ENTRY_INDUSTRY_NET_LIMIT_LONG; a
# SELL is not entered when that sector net weight is below -ENTRY_SECTOR_NET_LIMIT,
# nor an industry below -ENTRY_INDUSTRY_NET_LIMIT_SHORT. Sector =
# modules.sector_groups.get_sector_group(industry), industry = sorted_screen.csv's
# `sector` column. Existing positions only (the log-only signals never change the
# account).
ENTRY_SECTOR_NET_LIMIT = 0.05
# Industry limit is asymmetric (explicit instruction, 2026-10-15): the short side is
# tighter than the long side -- a cluster of correlated shorts in one industry (the
# nuclear/uranium cluster -- VST/CEG/CCJ/LEU -- is what prompted this) is capped more
# strictly than the same concentration on the long side. Mirrors modules/backtest.py
# ENTRY_INDUSTRY_NET_LIMIT/_SHORT and modules/portfolio_optimizer.py
# INDUSTRY_NET_LIMIT/_SHORT.
ENTRY_INDUSTRY_NET_LIMIT_LONG = 0.05
ENTRY_INDUSTRY_NET_LIMIT_SHORT = 0.03
# Theme limit (explicit instruction): same rule per theme of data/ticker_themes.json --
# no BUY into a theme whose net weight is above +ENTRY_THEME_NET_LIMIT, no SELL into one
# below -ENTRY_THEME_NET_LIMIT. Multi-theme tickers count fully in each theme; untagged
# tickers in none. Mirrors modules/backtest.py NET_LIMIT_THEME.
ENTRY_THEME_NET_LIMIT = 0.05
# Entry trigger floor (explicit instruction, 2026-11-10) -- see the block
# comment above: a candidate must have moved against its own recommendation
# by at least this many sd (buy the dip / sell the high) before it's even
# considered. Take-profit exits are unaffected (TAKE_PROFIT_TRIGGER_SD).
ENTRY_TRIGGER_SD_MIN_ADVERSE = 0.5
ENTRY_SHARPE_DROP_TOLERANCE_PCT = 0.05  # a trade that drops Sharpe by less than 5% still counts as good (explicit instruction, 2026-10-23; widened from 1% to 5%, explicit instruction 2026-11-10)
# Size (explicit instruction, 2026-10-03): the integer number of shares whose
# value (shares x limit price) is as close as possible to ENTRY_TARGET_PCT of
# NetLiquidation; no order at all when the price itself is above
# ENTRY_MAX_PRICE_PCT of NetLiquidation (logged once per ticker per day).
ENTRY_TARGET_PCT = 0.02
ENTRY_MAX_PRICE_PCT = 0.03
ENTRY_STATE_FILE = os.path.join(IB_DIR, "take_profit_entry_signals.json")
ENTRY_LOG_FILE = os.path.join(IB_DIR, "take_profit_entry_signals.log")
_tp_screen = {"mtime": None, "rows": {}}
_tp_entry_prev = {}              # {ticker: [(epoch, price)]} recent samples (candidates only)
# Both sample dicts are saved after every check and reloaded at startup, so a server
# restart doesn't blank the 1-hour stability reference (samples older than ~2h are
# dropped by _tp_price_ago anyway, so a stale file is harmless).
TP_PRICE_SAMPLES_FILE = os.path.join(IB_DIR, "tp_price_samples.json")


def _tp_save_price_samples():
    _tp_write_json(TP_PRICE_SAMPLES_FILE, {"held": _tp_prev_price, "entry": _tp_entry_prev})


def _tp_load_price_samples():
    data = _tp_read_json(TP_PRICE_SAMPLES_FILE)
    for key, target in (("held", _tp_prev_price), ("entry", _tp_entry_prev)):
        for ticker, samples in (data.get(key) or {}).items():
            target[ticker] = [tuple(x) for x in samples if isinstance(x, (list, tuple)) and len(x) == 2]


_tp_load_price_samples()
_tp_entry_gate = {"state": None}  # last (buys allowed, sells allowed), to log only changes


def _tp_screen_rows():
    """{ticker: sorted_screen.csv row} for Strong Buy / Strong Sell, reloaded
    when the file changes."""
    try:
        mtime = os.path.getmtime(SORTED_SCREEN_CSV)
    except OSError:
        return _tp_screen["rows"]
    if mtime != _tp_screen["mtime"]:
        with open(SORTED_SCREEN_CSV, newline="") as f:
            rows = {r["ticker"]: r for r in csv.DictReader(f)
                    if r.get("ticker") and r.get("rating") in ("Strong Buy", "Strong Sell")}
        _tp_screen.update(mtime=mtime, rows=rows)
    return _tp_screen["rows"]


def _tp_portfolio_beta(held, ticks, screen_betas, net_liq):
    """sum(value x beta) / NetLiquidation over held non-cash positions -- explicit
    instruction: beta relative to the WHOLE account, not to the invested gross
    (same as the Positions page's Portfolio Beta); None with no positions."""
    num = gross = 0.0
    for t, shares in held.items():
        price = _safe_float((ticks.get(t) or {}).get("last")) or _safe_float(positions_by_ticker.get(t, {}).get("avgCost"))
        if not price:
            continue
        value = shares * price
        beta = screen_betas.get(t)
        num += value * (1.0 if beta is None else beta)
        gross += abs(value)
    return num / net_liq if gross and net_liq else None


# ---- Sharpe-improvement gate for new entries (explicit instruction, 2026-
# 10-23) -- "the same check that we run on the recommendation card": same
# Expected Return/Volatility/Sharpe formula as RecommendationsView.tsx's own
# position-sizer card (sizerStats/sizerVolDollar): Sigma(simReturn x
# signed $ value) / NetLiquidation for the return; a $-P&L day-to-day replay
# of the book's OWN daily closes (not a covariance matrix) for the vol,
# annualized x sqrt(252); Sharpe = return / vol, RF=0. Computed here against
# the account's real current positions, not whatever the UI happens to have
# open. simReturn per ticker comes from data/output/simulations.json's own
# field -- the Monte-Carlo mean, same number the sim-return entry gate above
# already uses, and (as of 2026-11-24) the same one RecommendationsView.tsx's
# own sizer reads via tickerSimReturn. UPDATE (2026-11-24, explicit
# instruction): this used to read forecastReturn instead -- a DIFFERENT,
# confidence-shrunk/discount-adjusted number (forecastPrice/currentPrice-1)
# that can diverge sharply from simReturn (e.g. GSAT: forecastReturn -53% vs
# simReturn -97%, see modules/simulations.py's own comment on that pair) --
# switched so this gate and the UI's own "Sim Perf" line agree on which
# expected-return figure is driving the Sharpe math.
SIMULATIONS_FILE = os.path.join(OUTPUT_DIR, "simulations.json")
TRADING_DAYS_PER_YEAR = 252
_tp_forecast = {"mtime": None, "data": {}}


def _tp_forecast_returns():
    """{ticker: simReturn} from simulations.json (the Monte-Carlo mean, NOT
    forecastReturn -- see the module comment above), reloaded when the file
    changes. A ticker with an error or no sim result is simply absent --
    same "no data, no line" convention as every other optional factor here."""
    try:
        mtime = os.path.getmtime(SIMULATIONS_FILE)
    except OSError:
        return _tp_forecast["data"]
    if mtime != _tp_forecast["mtime"]:
        data = {}
        try:
            with open(SIMULATIONS_FILE) as f:
                for row in json.load(f):
                    if row.get("error") or "ticker" not in row:
                        continue
                    fr = row.get("simReturn")
                    if fr is not None:
                        data[row["ticker"]] = fr
        except (OSError, json.JSONDecodeError):
            pass
        _tp_forecast.update(mtime=mtime, data=data)
    return _tp_forecast["data"]


def _tp_sizer_vol_dollar(rows, daily_history):
    """Same $ vol method as RecommendationsView.tsx's sizerVolDollar: price
    each row's EXACT share count against its own daily closes (IB's 3-month
    bars), then take the (ddof=1) stdev of the day-to-day $ change of the
    summed book, restricted to dates every priced row has in common. A
    ticker with fewer than 6 daily bars is left out of the replay entirely --
    not treated as flat. None when fewer than 2 rows end up priced, or fewer
    than 6 common dates survive the intersection."""
    priced = []
    for ticker, shares in rows:
        if not shares:
            continue
        by_date = {}
        for bar in daily_history.get(ticker) or []:
            d = (bar.get("date") or "")[:10]
            c = _safe_float(bar.get("close"))
            if d and c:
                by_date[d] = c
        if len(by_date) >= 6:
            priced.append((shares, by_date))
    if not priced:
        return None
    common = set(priced[0][1])
    for _, by_date in priced[1:]:
        common &= set(by_date)
    dates = sorted(common)
    if len(dates) < 6:
        return None
    values = [sum(shares * by_date[d] for shares, by_date in priced) for d in dates]
    diffs = [values[i] - values[i - 1] for i in range(1, len(values))]
    if len(diffs) < 5:
        return None
    mean = sum(diffs) / len(diffs)
    variance = sum((d - mean) ** 2 for d in diffs) / (len(diffs) - 1)
    return math.sqrt(variance)


def _tp_sizer_sharpe(rows, forecast, prices, daily_history, net_liq):
    """{expectedReturn, annualizedVolPct, sharpe} for a hypothetical book of
    (ticker, shares) pairs -- RecommendationsView.tsx's sizerStats, ported.
    sharpe is None when there isn't enough data (no NetLiquidation, no
    priced/forecast rows, or too little daily history to size a vol)."""
    weighted_return = 0.0
    for ticker, shares in rows:
        if not shares:
            continue
        price = prices.get(ticker)
        fr = forecast.get(ticker)
        if not price or fr is None:
            continue
        weighted_return += fr * shares * price
    expected_return = weighted_return / net_liq if net_liq else None
    vol_dollar = _tp_sizer_vol_dollar(rows, daily_history)
    annualized_vol_pct = (vol_dollar / net_liq) * math.sqrt(TRADING_DAYS_PER_YEAR) if vol_dollar is not None and net_liq else None
    sharpe = expected_return / annualized_vol_pct if expected_return is not None and annualized_vol_pct else None
    return {"expectedReturn": expected_return, "annualizedVolPct": annualized_vol_pct, "sharpe": sharpe}


def _tp_entry_log(entry):
    """Appends the attempt to ENTRY_LOG_FILE (this scan's own audit trail,
    independent of TAKE_PROFIT_LOG_FILE's dedup) and feeds the same visible
    order event _tp_log gives take-profit/closing trades (kind 'order',
    'ENTRY: Placed'/'Would place (dry run)'/'FAILED to place ...')."""
    line = json.dumps(entry)
    try:
        with open(ENTRY_LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    _tp_log(entry)


_tp_entry_noted = {"date": None, "seen": {}}
ENTRY_NOTE_RELOG_SECONDS = TAKE_PROFIT_CHECK_SECONDS  # re-show an unchanged candidate every scan (explicit instruction, 2026-10-23)


def _tp_entry_note(now, today, ticker, message):
    """Logs a considered-but-skipped entry candidate: on message change (rounded σ
    figures change slowly, so this stays a handful of lines per name), or at least
    once every ENTRY_NOTE_RELOG_SECONDS even when unchanged, so the feed keeps
    showing the candidate is still being reconsidered rather than going silent."""
    if _tp_entry_noted["date"] != today:
        _tp_entry_noted.update(date=today, seen={})
    key = re.sub(r"[-+]?\d+\.\d+", "#", message)  # ignore the numbers when deduplicating
    seen = _tp_entry_noted["seen"].get(ticker)
    if seen is not None and seen["key"] == key and (now - seen["time"]).total_seconds() < ENTRY_NOTE_RELOG_SECONDS:
        return
    _tp_entry_noted["seen"][ticker] = {"key": key, "time": now}
    print(f"take-profit entry considered: {message}")
    _tp_event("consider", message)


async def _tp_entry_scan(now, today, bases, held, cash=frozenset(), busy=frozenset()):
    entered = 0
    held = {t: sh for t, sh in held.items() if t not in cash}  # cash equivalents aren't directional exposure
    rows = _tp_screen_rows()
    if not rows:
        return entered
    with lock:
        ticks = {t: dict(last_price_by_ticker.get(t) or {}) for t in set(rows) | set(held)}
        net_liq = _safe_float(account_status.get("NetLiquidation"))
    screen_betas, held_industry, pct_by_ticker = {}, {}, {}
    try:  # held tickers are usually not Strong Buy/Sell, so read the whole screen file
        with open(SORTED_SCREEN_CSV, newline="") as f:
            all_screen_rows = list(csv.DictReader(f))
        for r in all_screen_rows:
            if r.get("ticker") in held:
                screen_betas[r["ticker"]] = _to_float(r.get("beta"))
                held_industry[r["ticker"]] = r.get("sector") or ""
        # The "2.5% portfolio" entry universe (see the block comment above):
        # sorted_screen.csv is already written in ascending-score file order
        # (main.py's write_sorted_screen_csv), so a row's own index among the
        # scored rows IS its percentile -- same approach as
        # recommendations.py's percentile_by_ticker, no re-sort needed.
        scored_screen_rows = [r for r in all_screen_rows if r.get("score") and r.get("ticker")]
        n_scored = len(scored_screen_rows)
        if n_scored:
            pct_by_ticker = {r["ticker"]: i / n_scored for i, r in enumerate(scored_screen_rows)}
    except OSError:
        pass
    if not net_liq or net_liq <= 0:
        return entered  # can't size an order without NetLiquidation
    beta = _tp_portfolio_beta(held, ticks, screen_betas, net_liq)
    buy_ok = beta is None or beta < ENTRY_BETA_BAND
    sell_ok = beta is None or beta > -ENTRY_BETA_BAND
    if (buy_ok, sell_ok) != _tp_entry_gate["state"]:
        _tp_event("beta", (f"Portfolio beta {beta:+.2f}: " if beta is not None else "No positions: ")
                  + f"buys {'ON' if buy_ok else 'OFF'}, sells {'ON' if sell_ok else 'OFF'}")
        _tp_entry_gate["state"] = (buy_ok, sell_ok)
    # net weights of the held book by sector group and by industry (signed value / NetLiquidation)
    try:
        with open(TICKER_THEMES_FILE) as f:
            ticker_themes = json.load(f)
    except (OSError, json.JSONDecodeError):
        ticker_themes = {}
    sector_net, industry_net, theme_net = {}, {}, {}
    ticker_styles = load_ticker_styles()
    style_tilt = 0.0  # net growth - net defensive, as a share of NetLiquidation (modules/styles.py)
    for t, shares in held.items():
        price = _safe_float((ticks.get(t) or {}).get("last")) or _safe_float(positions_by_ticker.get(t, {}).get("avgCost"))
        if not price:
            continue
        w = shares * price / net_liq
        ind = held_industry.get(t, "")
        industry_net[ind] = industry_net.get(ind, 0.0) + w
        sg = get_sector_group(ind)
        sector_net[sg] = sector_net.get(sg, 0.0) + w
        for th in ticker_themes.get(t, []):
            theme_net[th] = theme_net.get(th, 0.0) + w
        style_tilt += w * style_sign(ticker_styles.get(t))
    # Sharpe-improvement gate precompute (explicit instruction, 2026-10-23):
    # the CURRENT book's own Expected Return/Vol/Sharpe, computed once here
    # rather than per candidate -- every candidate this scan considers gets
    # compared against this same baseline. held_prices mirrors
    # _tp_portfolio_beta's own live-tick-else-avgCost price fallback.
    daily_history = _tp_read_json(DAILY_HISTORY_FILE)
    forecast = _tp_forecast_returns()
    held_prices = {t: _safe_float((ticks.get(t) or {}).get("last")) or _safe_float(positions_by_ticker.get(t, {}).get("avgCost"))
                   for t in held}
    current_rows = list(held.items())
    current_sharpe = _tp_sizer_sharpe(current_rows, forecast, held_prices, daily_history, net_liq)["sharpe"]
    state = _tp_read_json(ENTRY_STATE_FILE)
    done = state.get(today, {})
    for ticker, row in sorted(rows.items()):
        tick = ticks.get(ticker) or {}
        last = _safe_float(tick.get("last"))
        if not last or not str(tick.get("timestamp") or "").startswith(today) or ticker not in bases:
            continue
        prev_check = _tp_price_ago(_tp_entry_prev, ticker, last)  # always track, so the stability check is ready when the gate opens
        if ticker in done or ticker in held or ticker in busy:
            continue  # (busy = IB already has an order for the symbol)
        is_long = row["rating"] == "Strong Buy"
        pct = pct_by_ticker.get(ticker)
        if pct is None or (is_long and pct >= RESTRICTED_PCT_2) or (not is_long and pct < 1 - RESTRICTED_PCT_2):
            continue  # outside the top/bottom 2.5% of the scored universe -- not a candidate at all
        prev_close, sd = bases[ticker]
        day_pct = last / prev_close - 1
        move_sd = day_pct / sd
        # favour_sd > 0 means the move so far has gone the position's way (a
        # Strong Buy trading below prevClose -- a dip to buy, a Strong Sell
        # trading above it -- a rally to sell into); favour_sd < 0 means the
        # stock has moved the OTHER way (a Strong Buy trading UP, a Strong
        # Sell trading DOWN) -- chasing it would be the opposite of buy-the-
        # dip/sell-the-high. Buy-the-dip/sell-the-high floor (explicit
        # instruction, 2026-11-10): only a candidate that's already moved
        # INTO the dip/rally by at least ENTRY_TRIGGER_SD_MIN_ADVERSE sd is a
        # fresh setup; flat or the wrong-way move no longer qualifies.
        favour_sd = -move_sd if is_long else move_sd
        if favour_sd < ENTRY_TRIGGER_SD_MIN_ADVERSE:
            continue  # hasn't moved into the dip/rally enough yet -- not a fresh setup
        # Past the trigger: from here every skip is logged (once per reason per ticker
        # per day) -- explicit instruction, so the feed shows what is being considered.
        beta_blocked = (is_long and not buy_ok) or (not is_long and not sell_ok)
        industry = row.get("sector") or ""
        sg = get_sector_group(industry)
        sec_w, ind_w = sector_net.get(sg, 0.0), industry_net.get(industry, 0.0)
        cand_themes = ticker_themes.get(ticker, [])
        gate_row = dict(row, dailyMoveZ=None)  # the live move replaces the file-based daily-move gate
        sim = _to_float(row.get("simReturn"))
        sgn = 1 if is_long else -1
        reason = None
        if sgn * sec_w > ENTRY_SECTOR_NET_LIMIT:
            reason = f"sector {sg} net {sec_w:+.1%} beyond ±{ENTRY_SECTOR_NET_LIMIT:.0%}"
        elif (is_long and ind_w > ENTRY_INDUSTRY_NET_LIMIT_LONG) or (not is_long and ind_w < -ENTRY_INDUSTRY_NET_LIMIT_SHORT):
            ind_limit = ENTRY_INDUSTRY_NET_LIMIT_LONG if is_long else ENTRY_INDUSTRY_NET_LIMIT_SHORT
            reason = f"industry {industry} net {ind_w:+.1%} beyond {'+' if is_long else '-'}{ind_limit:.0%}"
        elif any(sgn * theme_net.get(th, 0.0) > ENTRY_THEME_NET_LIMIT for th in cand_themes):
            th = next(th for th in cand_themes if sgn * theme_net.get(th, 0.0) > ENTRY_THEME_NET_LIMIT)
            reason = f"theme {th} net {theme_net[th]:+.1%} beyond ±{ENTRY_THEME_NET_LIMIT:.0%}"
        elif sgn * style_sign(ticker_styles.get(ticker)) * style_tilt > STYLE_TILT_LIMIT:
            reason = (f"{ticker_styles.get(ticker)} style: Defensive vs Growth tilt {style_tilt:+.1%} "
                      f"beyond ±{STYLE_TILT_LIMIT:.0%} (growth - defensive)")
        elif not (_passes_long_gates(gate_row) if is_long else _passes_short_gates(gate_row)):
            reason = f"blocked by a Recommendations gate ({', '.join(_gate_block_reasons(gate_row, 'long' if is_long else 'short'))})"
        elif sim is not None and sgn * sim < 0:
            reason = f"simulation return {sim:+.1%} points the other way"
        # The 1-hour stability test (removed, explicit instruction 2026-10-16: no
        # longer needed once the trigger itself is a tight cap) still informs
        # stepSd below, purely informational -- it no longer blocks or delays
        # an entry.
        step_sd = round(abs(last / prev_check - 1) / sd, 2) if prev_check is not None else None
        if reason:
            _tp_entry_note(now, today, ticker, f"{ticker} ({row['rating']}) {day_pct:+.2%} ({move_sd:+.2f}σ) vs prev close -- {reason}")
            continue
        side = 1 if is_long else -1
        raw_limit = prev_close * (1 - side * TAKE_PROFIT_LIMIT_SD * sd)
        limit_basis = f"{TAKE_PROFIT_LIMIT_SD}sd"
        if side * (last - raw_limit) <= 0:
            # Fresh on-demand quote, not the possibly-stale streamed tick --
            # explicit instruction, 2026-11-24 (see get_quote_async's own
            # docstring).
            quote_data = await app.get_quote_async(ticker)
            quote = _safe_float((quote_data or {}).get("bid" if is_long else "ask"))
            raw_limit = quote if quote and quote > 0 else last
            limit_basis = "bid" if is_long else "ask"
        limit = round(raw_limit, 2) if raw_limit >= 1 else round(raw_limit, 4)
        if limit <= 0:
            continue
        if limit > net_liq * ENTRY_MAX_PRICE_PCT:
            done[ticker] = {"time": now.isoformat(timespec="seconds"), "skipped": "price above max"}
            _tp_write_json(ENTRY_STATE_FILE, {today: done})
            _tp_event("entry_skip", f"{ticker}: price {limit} is above {ENTRY_MAX_PRICE_PCT:.0%} of net liquidation "
                                    f"({net_liq * ENTRY_MAX_PRICE_PCT:,.0f}) -- no order")
            continue
        # integer shares with shares x price closest to ENTRY_TARGET_PCT of NetLiquidation
        target = net_liq * ENTRY_TARGET_PCT
        qty = max(1, int(target / limit + 0.5))
        signed_qty = qty if is_long else -qty
        # Sharpe-improvement gate (explicit instruction, 2026-10-23, tolerance
        # added 2026-10-23): this EXACT order size, added to the account's real
        # current book, must leave the Sharpe ratio positive, and must not make
        # it worse by more than ENTRY_SHARPE_DROP_TOLERANCE_PCT -- better, equal,
        # or down by less than 1% all count as a good trade. With no current
        # Sharpe to compare against (e.g. an empty book), "positive" is the only
        # requirement.
        updated_rows = current_rows + [(ticker, signed_qty)]
        updated_prices = dict(held_prices, **{ticker: last})
        updated_sharpe = _tp_sizer_sharpe(updated_rows, forecast, updated_prices, daily_history, net_liq)["sharpe"]
        sharpe_floor = (current_sharpe - abs(current_sharpe) * ENTRY_SHARPE_DROP_TOLERANCE_PCT
                        if current_sharpe is not None else None)
        if updated_sharpe is None or updated_sharpe <= 0 or (sharpe_floor is not None and updated_sharpe < sharpe_floor):
            cur_txt = "n/a" if current_sharpe is None else f"{current_sharpe:.2f}"
            new_txt = "n/a" if updated_sharpe is None else f"{updated_sharpe:.2f}"
            _tp_entry_note(now, today, ticker, f"{ticker} ({row['rating']}) {day_pct:+.2%} ({move_sd:+.2f}σ) vs prev close -- "
                                          f"Sharpe {cur_txt} -> {new_txt} doesn't improve on / isn't positive vs. the current book")
            continue
        trade = None
        if AUTO_ENTRY_TRADES_ENABLED and not AUTO_ENTRY_TRADES_DRY_RUN:
            trade = app.place_order(SimpleNamespace(symbol=ticker), "BUY" if is_long else "SELL", qty, "LMT", limit,
                                    transmit=True, outside_rth=False)
        entry = {"time": now.isoformat(timespec="seconds"), "tradeType": "entry", "ticker": ticker,
                 "action": "BUY" if is_long else "SELL", "rating": row["rating"], "quantity": qty, "limit": limit,
                 "limitBasis": limit_basis, "value": round(qty * limit, 2), "valuePctOfNetLiq": round(qty * limit / net_liq, 4),
                 "prevClose": prev_close, "sd": round(sd, 6), "last": last, "dayPct": round(day_pct, 4),
                 "moveSd": round(move_sd, 2),
                 "stepSd": step_sd, "portfolioBeta": None if beta is None else round(beta, 3),
                 "sector": sg, "sectorNet": round(sec_w, 4), "industry": industry, "industryNet": round(ind_w, 4),
                 "betaBlocked": beta_blocked, "currentSharpe": None if current_sharpe is None else round(current_sharpe, 3),
                 "updatedSharpe": round(updated_sharpe, 3),
                 "sharpeGain": round(updated_sharpe - current_sharpe, 3) if current_sharpe is not None else None,
                 "dryRun": AUTO_ENTRY_TRADES_DRY_RUN or not AUTO_ENTRY_TRADES_ENABLED, "placed": trade is not None,
                 "orderId": getattr(getattr(trade, "order", None), "orderId", None)}
        _tp_entry_log(entry)
        done[ticker] = entry
        busy.add(ticker)
        entered += 1
        _tp_write_json(ENTRY_STATE_FILE, {today: done})
        if trade is not None:
            _tp_watch(trade)
            await refresh_open_orders()
    return entered


# IB's own order-status stream has been observed to report a spurious
# Cancelled (or Inactive) a moment before the real Submitted/Filled status
# for the SAME order catches up -- same orderId, same second (seen for NVT,
# CPNG, AX in take_profit_activity.log: "...: ApiPending" / "...: Cancelled"
# / "...: Submitted" back to back). Nothing in this codebase ever calls
# cancelOrder, so that Cancelled is noise from IB's own status churn, not a
# real cancellation -- but logged as-is it reads as "the robot's order got
# cancelled." _tp_watch below holds a Cancelled/ApiCancelled/Inactive status
# for this long before logging it; if a further status arrives for the same
# order first, the held one is dropped as transient and never logged at all.
_CANCEL_DEBOUNCE_SECONDS = 1.5


def _tp_watch(trade):
    """Logs what IB does with an order this loop placed -- each status change
    (Submitted, Filled, Cancelled, ...) and each execution (shares @ price) --
    into the Trading robot feed. ib_insync fires these on the shared IB event
    loop. Only orders placed in THIS process are watched: after a restart,
    an order from before it is no longer followed (it still shows in the
    Trades tab's working orders)."""
    sym = trade.contract.symbol
    o = trade.order
    desc = f"{o.action} {int(o.totalQuantity)} {sym} LMT {o.lmtPrice}"
    pending_cancel = {"handle": None}

    def emit(status, msg):
        pending_cancel["handle"] = None
        _tp_event("fill" if status == "Filled" else "ib", msg, ticker=sym, status=status)

    def on_status(t):
        try:
            st = t.orderStatus
            msg = f"{desc}: {st.status}"
            if st.status == "Filled":
                msg += f" ({int(st.filled)} @ avg {st.avgFillPrice})"
            elif st.filled:
                msg += f" ({int(st.filled)} filled, {int(st.remaining)} remaining)"
            elif st.status in ("Cancelled", "ApiCancelled", "Inactive") and t.log:
                # IB's own rejection reason (e.g. "Order TIF was set to DAY
                # based on order preset.") -- otherwise the feed just says
                # "Cancelled" with no indication of WHY.
                reason = t.log[-1].message
                if reason:
                    msg += f" -- {reason}"
            if pending_cancel["handle"] is not None:
                pending_cancel["handle"].cancel()
                pending_cancel["handle"] = None
            if st.status in ("Cancelled", "ApiCancelled", "Inactive"):
                loop = asyncio.get_event_loop()
                pending_cancel["handle"] = loop.call_later(_CANCEL_DEBOUNCE_SECONDS, emit, st.status, msg)
                return
            emit(st.status, msg)
        except Exception as exc:
            print(f"take-profit: status callback failed: {exc!r}")

    def on_fill(t, fill):
        try:
            ex = fill.execution
            _tp_event("fill", f"{desc}: executed {int(ex.shares)} @ {ex.price}", ticker=sym, shares=ex.shares, price=ex.price)
        except Exception as exc:
            print(f"take-profit: fill callback failed: {exc!r}")

    trade.statusEvent += on_status
    trade.fillEvent += on_fill


# One-order-per-symbol rule (explicit instruction, 2026-10-04): the robot enters a
# trade ONLY if IB shows no working order at all for that symbol -- whatever its
# action, whoever placed it (reqAllOpenOrders also returns orders from other
# clients/TWS). The open-order list is re-fetched from IB at the start of every
# check, and the check is skipped entirely (fail closed) if that fetch fails.
_FINAL_ORDER_STATUSES = ("Filled", "Cancelled", "ApiCancelled", "Inactive")
_tp_busy_logged = {"date": None, "tickers": set()}


async def _tp_refresh_open_orders_strict():
    """Like refresh_open_orders, but an IB failure RAISES instead of silently
    becoming an empty list (IBApp.get_open_orders_async swallows errors and
    returns [], which would make every symbol look free). Used right before the
    robot decides to place anything."""
    global open_orders
    if not app.ib.isConnected():
        raise ConnectionError("IB Gateway is not connected")
    trades = await app.ib.reqAllOpenOrdersAsync()
    with lock:
        open_orders = [_serialize_open_trade(t) for t in trades]
    broadcast()


# Symbols the robot never places orders on (IBKR = the broker's own stock).
TP_EXCLUDED_SYMBOLS = frozenset({"IBKR"})


def _tp_busy_symbols():
    """Symbols the robot must not place another order for: those with a working
    order in IB (from open_orders) plus those already traded (any fill) today."""
    with lock:
        return ({o["ticker"] for o in open_orders if o.get("status") not in _FINAL_ORDER_STATUSES}
                | set(trades_by_ticker) | TP_EXCLUDED_SYMBOLS)


def _tp_note_busy(ticker, today, what):
    """Logs, once per ticker per day, that an order was NOT placed because IB
    already has an order for, or already traded, the symbol."""
    if _tp_busy_logged["date"] != today:
        _tp_busy_logged.update(date=today, tickers=set())
    if ticker in _tp_busy_logged["tickers"]:
        return
    _tp_busy_logged["tickers"].add(ticker)
    if ticker in TP_EXCLUDED_SYMBOLS:
        msg = f"{ticker}: excluded symbol -- not placing the {what}"
    else:
        msg = f"{ticker}: IB already has an order for / already traded this symbol today -- not placing the {what}"
    print(f"take-profit: {msg}")
    _tp_event("skip", msg)


async def _tp_closing_trades(now, today, bases, held, ticks, busy, done_today, cash):
    """Closing trades for held positions that are no longer Strong Buy (long) /
    Strong Sell (short) and are up on the day -- see the CLOSING_TRADE_OFFSET_SD
    block comment. Returns how many orders were entered in this pass."""
    ratings = _tp_all_ratings()
    entered = 0
    for ticker, shares in sorted(held.items()):
        if ticker in cash or ticker not in bases or ticker in done_today:
            continue
        rating = ratings.get(ticker)
        if rating is None:
            continue  # not in the screen: can't tell whether it is still strong
        side = 1 if shares > 0 else -1
        if rating == ("Strong Buy" if side > 0 else "Strong Sell"):
            continue  # still a strong idea on its own side: keep
        tick = ticks.get(ticker) or {}
        last = _safe_float(tick.get("last"))
        if not last or not str(tick.get("timestamp") or "").startswith(today):
            continue
        prev_close, sd = bases[ticker]
        day_move = side * (last / prev_close - 1)
        if day_move <= 0:
            continue  # not positive for the portfolio today
        action = "SELL" if side > 0 else "BUY"
        if ticker in busy:
            _tp_note_busy(ticker, today, "closing trade")
            continue
        # Fresh on-demand quote, not the possibly-stale streamed tick --
        # explicit instruction, 2026-11-24 (see get_quote_async's own docstring).
        quote_data = await app.get_quote_async(ticker)
        quote = _safe_float((quote_data or {}).get("ask" if side > 0 else "bid"))
        if not quote or quote <= 0:
            continue  # no live offer / bid to anchor on
        raw_limit = quote * (1 + side * CLOSING_TRADE_OFFSET_SD * sd)
        limit = round(raw_limit, 2) if raw_limit >= 1 else round(raw_limit, 4)
        qty = abs(int(round(shares)))
        trade = None
        if AUTO_TAKE_PROFIT_ENABLED and not AUTO_TAKE_PROFIT_DRY_RUN:
            trade = app.place_order(SimpleNamespace(symbol=ticker), action, qty, "LMT", limit,
                                    transmit=True, outside_rth=False)
        entry = {"time": now.isoformat(timespec="seconds"), "tradeType": "closing trade", "ticker": ticker,
                 "action": action, "quantity": qty, "limit": limit,
                 "limitBasis": f"{'offer' if side > 0 else 'bid'} {quote} {'+' if side > 0 else '-'} {CLOSING_TRADE_OFFSET_SD}sd",
                 "rating": rating, "prevClose": prev_close, "sd": round(sd, 6), "last": last,
                 "dayMovePct": round(day_move * 100, 2),
                 "dryRun": AUTO_TAKE_PROFIT_DRY_RUN or not AUTO_TAKE_PROFIT_ENABLED, "placed": trade is not None,
                 "orderId": getattr(getattr(trade, "order", None), "orderId", None)}
        _tp_log(entry)
        done_today[ticker] = entry
        busy.add(ticker)
        entered += 1
        _tp_write_json(TAKE_PROFIT_STATE_FILE, {today: done_today})
        if trade is not None:
            _tp_watch(trade)
            await refresh_open_orders()
    return entered


async def _tp_check(cash):
    global trades_by_ticker
    now = datetime.now(_TP_TZ)
    if not _tp_window_open(now):
        _tp_prev_price.clear()  # stability check restarts each session
        _tp_entry_prev.clear()
        return {"entered": 0, "today": 0}
    today = now.date().isoformat()
    try:  # fresh view of IB's working orders before deciding anything (fail closed)
        await _tp_refresh_open_orders_strict()
        trades = await app.get_today_executions_async()  # today's fills: one trade per asset per day
        with lock:
            trades_by_ticker = trades
    except Exception as exc:
        print(f"take-profit: could not refresh IB open orders -- skipping this check: {exc!r}")
        _tp_event("error", f"Could not read IB's open orders ({exc!r}) -- no order placed this check")
        return {"entered": 0, "today": 0}
    bases = _tp_day_bases(today)
    state = _tp_read_json(TAKE_PROFIT_STATE_FILE)
    done_today = state.get(today, {})
    entered_now = 0  # orders entered during THIS check
    with lock:
        held = {t: p["shares"] for t, p in positions_by_ticker.items() if p.get("shares")}
        ticks = {t: dict(last_price_by_ticker.get(t) or {}) for t in held}
    busy = _tp_busy_symbols()  # symbols with any working order in IB
    for ticker, shares in sorted(held.items()):
        if ticker in cash or ticker not in bases:
            continue
        tick = ticks.get(ticker) or {}
        last = _safe_float(tick.get("last"))
        if not last or not str(tick.get("timestamp") or "").startswith(today):
            continue  # no live price from today
        prev_check = _tp_price_ago(_tp_prev_price, ticker, last)
        if ticker in done_today or prev_check is None:
            continue  # already handled today / need a price from 1 hour ago
        prev_close, sd = bases[ticker]
        side = 1 if shares > 0 else -1
        day_pct = last / prev_close - 1
        move_sd = side * day_pct / sd
        if move_sd < TAKE_PROFIT_TRIGGER_SD:
            continue
        step_sd = abs(last / prev_check - 1) / sd
        if step_sd > TAKE_PROFIT_MAX_STEP_SD:
            print(f"take-profit: {ticker} +{move_sd:.2f}sd but moved {step_sd:.2f}sd in 1 hour -- waiting")
            _tp_event("skip", f"{ticker} is +{move_sd:.2f}σ but moved {step_sd:.2f}σ in the last hour "
                              f"(max {TAKE_PROFIT_MAX_STEP_SD}σ) -- waiting")
            continue
        action = "SELL" if side > 0 else "BUY"
        if ticker in busy:
            _tp_note_busy(ticker, today, "take-profit order")
            continue
        qty = abs(int(round(shares)))
        raw_limit = prev_close * (1 + side * (TAKE_PROFIT_LIMIT_SD + TAKE_PROFIT_LIMIT_EXTRA_SD) * sd)
        limit_basis = f"{TAKE_PROFIT_LIMIT_SD + TAKE_PROFIT_LIMIT_EXTRA_SD}sd"
        # Fresh on-demand quote, not the possibly-stale streamed tick --
        # explicit instruction, 2026-11-24 (see get_quote_async's own
        # docstring). Never rest the closing order worse than what's
        # already on the book: at least the current bid for a sell, at
        # most the current offer for a buy -- take the max(raw_limit,
        # bid) for a sell, min(raw_limit, offer) for a buy (explicit
        # instruction, 2026-11-24).
        quote_data = await app.get_quote_async(ticker)
        quote = _safe_float((quote_data or {}).get("bid" if side > 0 else "ask"))
        if quote and quote > 0 and side * (quote - raw_limit) > 0:
            raw_limit = quote
            limit_basis = "bid" if side > 0 else "offer"
        limit = round(raw_limit, 2) if raw_limit >= 1 else round(raw_limit, 4)
        trade = None
        if not AUTO_TAKE_PROFIT_DRY_RUN:
            trade = app.place_order(SimpleNamespace(symbol=ticker), action, qty, "LMT", limit,
                                    transmit=True, outside_rth=False)
        entry = {"time": now.isoformat(timespec="seconds"), "ticker": ticker, "action": action,
                 "quantity": qty, "limit": limit, "limitBasis": limit_basis, "prevClose": prev_close,
                 "sd": round(sd, 6), "last": last, "dayPct": round(day_pct, 4), "moveSd": round(move_sd, 2), "stepSd": round(step_sd, 2),
                 "dryRun": AUTO_TAKE_PROFIT_DRY_RUN, "placed": trade is not None,
                 "orderId": getattr(getattr(trade, "order", None), "orderId", None)}

        _tp_log(entry)
        done_today[ticker] = entry
        busy.add(ticker)
        entered_now += 1
        _tp_write_json(TAKE_PROFIT_STATE_FILE, {today: done_today})
        if trade is not None:
            _tp_watch(trade)
            await refresh_open_orders()
    if AUTO_CLOSING_TRADES_ENABLED:
        try:
            entered_now += await _tp_closing_trades(now, today, bases, held, ticks, busy, done_today, cash)
        except Exception as exc:  # never disturb the rest of the loop
            print(f"take-profit: closing-trade pass failed: {exc!r}")
            _tp_event("error", f"Closing-trade pass failed: {exc!r}")
    try:  # scan always runs (candidates are logged as "considered" either way) --
          # AUTO_ENTRY_TRADES/_DRY_RUN only gate whether a clearing candidate is sent
        entered_now += await _tp_entry_scan(now, today, bases, held, cash, busy)
    except Exception as exc:  # never disturb the rest of the loop
        print(f"take-profit: entry scan failed: {exc!r}")
        _tp_event("error", f"Entry scan failed: {exc!r}")
    _tp_save_price_samples()
    return {"entered": entered_now, "today": len(done_today)}


# Activity feed for the Positions page's "Take-profit robot" panel
# (GET /api/take-profit/log) -- explicit instruction: show when the loop runs
# and when it places an order. Logging only: kept in memory (last
# TAKE_PROFIT_ACTIVITY_MAX events) and appended to TAKE_PROFIT_ACTIVITY_FILE
# so it survives a restart. "Outside the trading window" is only logged when
# the window opens/closes, not on every idle 10-minute tick.
TAKE_PROFIT_ACTIVITY_FILE = os.path.join(IB_DIR, "take_profit_activity.log")
# Full, never-trimmed history of everything the robot does about ORDERS --
# orders sent (or dry-run), entry signals (NOT sent), IB status changes and
# fills, one text line each -- explicit instruction (the panel itself only
# shows the 3 newest events). Append-only.
ORDERS_SENT_LOG_FILE = os.path.join(IB_DIR, "orders_sent_log.log")
_ORDER_LOG_KINDS = {"order": "ORDER", "entry": "ENTRY (not sent)", "entry_skip": "ENTRY skipped",
                    "ib": "IB", "fill": "FILLED"}
TAKE_PROFIT_ACTIVITY_MAX = 500
_tp_activity = deque(maxlen=TAKE_PROFIT_ACTIVITY_MAX)
_tp_status = {"state": "not started", "lastCheck": None, "nextCheck": None, "windowOpen": None}


def _tp_event(kind, message, **extra):
    entry = {"time": datetime.now(_TP_TZ).isoformat(timespec="seconds"), "kind": kind, "message": message, **extra}
    with lock:
        _tp_activity.append(entry)
    try:
        with open(TAKE_PROFIT_ACTIVITY_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")
        if kind in _ORDER_LOG_KINDS:
            with open(ORDERS_SENT_LOG_FILE, "a") as f:
                f.write(f"{entry['time'].replace('T', ' ')} | {_ORDER_LOG_KINDS[kind]:<16} | {message}\n")
    except OSError:
        pass


def _tp_load_activity():
    try:
        with open(TAKE_PROFIT_ACTIVITY_FILE) as f:
            lines = f.readlines()[-TAKE_PROFIT_ACTIVITY_MAX:]
    except OSError:
        return
    with lock:
        for line in lines:
            try:
                _tp_activity.append(json.loads(line))
            except json.JSONDecodeError:
                continue


TAKE_PROFIT_FULL_LOG_MAX = 5000  # lines served by ?full=1 (the Trades tab's complete log)


def take_profit_log_snapshot(full=False):
    """JSON-ready payload for GET /api/take-profit/log (newest event first).
    full=True (?full=1) serves the whole on-disk activity log (last
    TAKE_PROFIT_FULL_LOG_MAX events, across restarts) instead of the in-memory
    last TAKE_PROFIT_ACTIVITY_MAX -- used by the Trades tab's full-log window."""
    with lock:
        events = list(_tp_activity)[::-1]
        status = dict(_tp_status)
    if full:
        events = []
        try:
            with open(TAKE_PROFIT_ACTIVITY_FILE) as f:
                lines = f.readlines()[-TAKE_PROFIT_FULL_LOG_MAX:]
        except OSError:
            lines = []
        for line in reversed(lines):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {
        "status": status,
        "config": {
            "enabled": AUTO_TAKE_PROFIT_ENABLED,
            "dryRun": AUTO_TAKE_PROFIT_DRY_RUN,
            "window": f"{TAKE_PROFIT_WINDOW[0][0]:02d}:{TAKE_PROFIT_WINDOW[0][1]:02d}-"
                      f"{TAKE_PROFIT_WINDOW[1][0]:02d}:{TAKE_PROFIT_WINDOW[1][1]:02d} America/New_York, weekdays",
            "intervalMinutes": TAKE_PROFIT_CHECK_SECONDS // 60,
            "triggerSd": TAKE_PROFIT_TRIGGER_SD,
            "limitSd": TAKE_PROFIT_LIMIT_SD,
            "maxStepSd": TAKE_PROFIT_MAX_STEP_SD,
        },
        "events": events,
    }


async def take_profit_loop():
    """Background task on the shared IB connection (see run_ib_client)."""
    _tp_load_activity()
    if not AUTO_TAKE_PROFIT_ENABLED:
        print("take-profit: disabled (AUTO_TAKE_PROFIT=0)")
        _tp_status["state"] = "disabled"
        _tp_event("status", "Disabled (AUTO_TAKE_PROFIT=0) -- no checks, no orders")
        return
    cash = set(_tp_read_json(CASH_FILE).get("tickers", []))
    print(f"take-profit: armed{' (DRY RUN, no orders sent)' if AUTO_TAKE_PROFIT_DRY_RUN else ''} -- "
          f"trigger {TAKE_PROFIT_TRIGGER_SD}sd, limit {TAKE_PROFIT_LIMIT_SD}sd, max 1-hour move "
          f"{TAKE_PROFIT_MAX_STEP_SD}sd, every {TAKE_PROFIT_CHECK_SECONDS // 60} min, 10:00-16:00 America/New_York")
    _tp_status["state"] = "dry run" if AUTO_TAKE_PROFIT_DRY_RUN else "armed"
    _tp_event("status", f"Started ({_tp_status['state']}) -- trigger {TAKE_PROFIT_TRIGGER_SD}σ, limit "
                        f"{TAKE_PROFIT_LIMIT_SD}σ, max 1-hour move {TAKE_PROFIT_MAX_STEP_SD}σ, every "
                        f"{TAKE_PROFIT_CHECK_SECONDS // 60} min")
    while True:
        now = datetime.now(_TP_TZ)
        window_open = _tp_window_open(now)
        with lock:
            n_held = sum(1 for p in positions_by_ticker.values() if p.get("shares"))
        if window_open != _tp_status["windowOpen"]:
            _tp_event("window", "Trading window OPEN (10:00-16:00 America/New_York) -- checking positions"
                      if window_open else "Trading window CLOSED -- idle until the next weekday 10:00 America/New_York")
        try:
            result = await _tp_check(cash)
            if window_open:
                _tp_event("check", f"Checked {n_held} held position(s) · {result['entered']} order(s) entered "
                                   f"({result['today']} today)", positions=n_held, **result)
        except Exception as exc:  # never let this kill the shared event loop
            print(f"take-profit: check failed: {exc!r}")
            _tp_event("error", f"Check failed: {exc!r}")
        _tp_status.update(windowOpen=window_open, lastCheck=now.isoformat(timespec="seconds"),
                          nextCheck=(now + timedelta(seconds=TAKE_PROFIT_CHECK_SECONDS)).isoformat(timespec="seconds"))
        await asyncio.sleep(TAKE_PROFIT_CHECK_SECONDS)


# ---------------------------------------------------------------------- #
#  News headlines (IBApp.get_news_headlines_async)                       #
# ---------------------------------------------------------------------- #
# Both how far back get_news_headlines_async asks IB for on each fetch and
# the _prune_and_write_news cutoff below share this one constant -- a
# month gives NewsView.jsx (the News tab) and the screener's News Sentiment
# column real history to work with, instead of the 3-day window this
# started at, which only really served the live per-ticker news panel/
# popup.
NEWS_WINDOW_DAYS = 30
# Full screener is ~1,600+ tickers; get_news_headlines_async's own pacing
# budget (~55 requests/10min, no documented IB limit otherwise) makes one
# full pass take multiple hours -- see that method's docstring. Chunking
# here means news.json gets updated incrementally as each chunk finishes,
# instead of the whole multi-hour pass being invisible until the end.
NEWS_CHUNK_SIZE = 40
# Gap between finishing one full pass over the screener and starting the
# next one -- headlines don't need to be fresher than this to be useful.
NEWS_LOOP_PASS_DELAY_SECONDS = 1800  # 30 minutes

# Dow Jones runs a recurring auto-generated "<Company> Files 8K - <reason>
# ><TICKER>" headline for every SEC Form 8-K filing (routine or material --
# the headline text alone doesn't say which). It's pure filing-noise, not
# news to score or show: no scoring adjustment fixes it, so unlike
# news_sentiment.py's own headline-pattern handling (which retags a
# headline's sentiment) this one is dropped entirely at merge time, before
# it ever reaches news_by_ticker/news.json.
_FILES_8K_RE = re.compile(r"\bFiles 8K\b", re.I)

# IBD/Dow Jones republish an ongoing "Live Coverage" story (e.g. "Dow
# Jones Futures: ...") under a FRESH articleId every ~20-90 minutes as it
# ticks forward, often with the headline text completely unchanged
# between republishes -- confirmed live: one such headline appeared 6
# times for a single ticker within about 3 hours, and because that span
# crossed a UTC midnight, it even reads as "reported on two different
# dates." articleId-based dedup (see the bucket check in news_loop below)
# can't catch this at all, since every republish genuinely is a new,
# distinct articleId from IB's own feed -- this is a second, content-
# based dedup layer on top of it. A generous multi-hour window, not
# same-calendar-day: confirmed against this project's own cached data
# that the gap between consecutive occurrences of the same (ticker,
# headline) pair is sharply bimodal -- a "live coverage republish"
# cluster (2,370 gaps, median ~19 minutes) and a "genuinely separate
# recurring report" cluster (Substantial Insider Sales' daily digest,
# CFA's weekly Insider Review, an insider's own repeated Form 4 filing --
# 1,755 gaps, median 4 days) -- with nothing in between, so any threshold
# from a couple hours up to a day cleanly separates the two without ever
# risking suppressing a genuinely new daily/weekly report.
DUPLICATE_HEADLINE_WINDOW_HOURS = 24


def _find_recent_duplicate(bucket, headline, time_str):
    """Returns the articleId of an existing entry in `bucket` (one
    ticker's news_by_ticker dict) with the identical headline text
    within DUPLICATE_HEADLINE_WINDOW_HOURS of `time_str`, or None if
    there isn't one -- see this module's own comment above for why that
    window is a safe, well-separated threshold.

    Callers use this to decide which of the two duplicates to actually
    keep -- always the LATER one by time, never just "whichever was
    already there first." A same-headline republish of a "Live Coverage"
    story is not always identical noise: it can be a genuinely more
    complete revision of a still-developing story. Confirmed live and
    corrected after getting this wrong the first time: an earlier
    Semtech earnings republish still read "Earnings report details to
    follow" and closed on a bearish technical note ("STOCK DOWN FROM
    RECORD HIGH"); a later republish of the SAME headline, two hours on,
    had the full earnings-call CEO quote and had swapped that section for
    a bullish one ("STOCK RISES AFTER REPORT"). An earlier version of
    this dedup logic kept whichever occurrence came first and discarded
    the rest -- for this story, that meant keeping the stale, less
    accurate read and deleting the better one. O(bucket size) per call
    (at most ~100, IB's own max_headlines_per_ticker cap), negligible
    against the network round-trip this is already gating."""
    try:
        t = isoparse(time_str)
    except (ValueError, TypeError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    for article_id, existing in bucket.items():
        if existing.get("headline") != headline:
            continue
        try:
            et = isoparse(existing["time"])
        except (ValueError, TypeError, KeyError):
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=timezone.utc)
        if abs((t - et).total_seconds()) <= DUPLICATE_HEADLINE_WINDOW_HOURS * 3600:
            return article_id
    return None


# {ticker: {articleId: {articleId, time, provider, headline, sentiment}}}
# -- keyed by articleId (not a flat list) so re-fetching an already-seen
# headline within the rolling window on a later pass is a no-op merge,
# never a duplicate. Mutated from this connection's own asyncio event
# loop (news_loop) but, unlike fetch_candlestick_history's file writes,
# also read from the HTTP handler thread (GET /api/news) -- every access
# (read or write) must hold `lock`.
news_by_ticker = {}

# {articleId: bodyText} -- see NEWS_BODIES_FILE's own comment for what
# this is and why it's kept separate from news_by_ticker. Same locking
# rule as news_by_ticker: every access (read or write) holds `lock`.
news_bodies_by_id = {}

# Guards _force_rescore_news against a second overlapping pass (see its
# own docstring) -- a separate, dedicated lock rather than reusing `lock`,
# since this flag is checked from the HTTP handler thread and must never
# block on whatever `lock` happens to be held for elsewhere.
_rescore_state_lock = threading.Lock()
_rescore_running = False


def _load_news_file():
    """Seeds news_by_ticker from an existing news.json on startup, so a
    server restart doesn't forget headlines still inside the rolling
    window and re-request them from IB before it has to. Called from
    run_ib_client, which races the HTTP server thread starting up (not
    strictly "before" it any more, since a no_news run has nothing else
    to sequence this against) -- reassignment happens under `lock` so a
    concurrent GET /api/news never observes a half-built news_by_ticker."""
    global news_by_ticker
    try:
        with open(NEWS_FILE) as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    seeded = {ticker: {a["articleId"]: a for a in articles} for ticker, articles in raw.items()}
    with lock:
        news_by_ticker = seeded


def _load_news_bodies_file():
    """Seeds news_bodies_by_id from an existing news_bodies.json on
    startup -- same reasoning as _load_news_file, just for the body cache:
    a restart shouldn't force re-fetching (and re-spending IB's paced
    reqNewsArticle budget on) a body already fetched last run."""
    global news_bodies_by_id
    try:
        with open(NEWS_BODIES_FILE) as f:
            seeded = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    with lock:
        news_bodies_by_id = seeded


def _news_snapshot():
    """news_by_ticker (dict-of-dicts, keyed by articleId for cheap merges)
    reshaped into {ticker: [article, ...]}, newest first per ticker -- the
    shape both news.json and GET /api/news serve. Caller must hold `lock`."""
    return {
        ticker: sorted(articles.values(), key=lambda a: a["time"], reverse=True)
        for ticker, articles in news_by_ticker.items()
    }


def _news_sentiment_snapshot():
    """news_by_ticker collapsed to just {ticker: {articleId: score}} --
    everything PeTable.jsx's screener column (averaged per ticker) needs,
    without the headline/time/provider fields news.json already carries.
    A ticker with no scored articles yet (sentiment scoring is best-effort,
    on first sight only -- see news_loop) is left out entirely, same as a
    ticker with no news at all. Caller must hold `lock`."""
    out = {}
    for ticker, articles in news_by_ticker.items():
        scored = {aid: a["sentiment"] for aid, a in articles.items() if "sentiment" in a}
        if scored:
            out[ticker] = scored
    return out


def _prune_and_write_news():
    """Drops anything older than NEWS_WINDOW_DAYS from news_by_ticker and
    writes news.json (newest headline first per ticker) and
    news_sentiment.json (per-article FinBERT scores, for the screener's
    averaged column) -- keeps both files a rolling window instead of
    growing forever. news_bodies_by_id (see NEWS_BODIES_FILE) is pruned in
    lockstep -- any articleId no longer present in news_by_ticker after
    this pass is dropped from the body cache too, so it stays bounded by
    the same window rather than accumulating forever on its own."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=NEWS_WINDOW_DAYS)
    with lock:
        for ticker in list(news_by_ticker):
            kept = {}
            for article_id, article in news_by_ticker[ticker].items():
                try:
                    article_time = isoparse(article["time"])
                except (ValueError, TypeError):
                    continue
                if article_time.tzinfo is None:
                    article_time = article_time.replace(tzinfo=timezone.utc)
                if article_time >= cutoff:
                    kept[article_id] = article
            if kept:
                news_by_ticker[ticker] = kept
            else:
                news_by_ticker.pop(ticker, None)
        live_article_ids = {aid for articles in news_by_ticker.values() for aid in articles}
        stale_body_ids = [aid for aid in news_bodies_by_id if aid not in live_article_ids]
        for aid in stale_body_ids:
            news_bodies_by_id.pop(aid, None)
        snapshot = _news_snapshot()
        sentiment_snapshot = _news_sentiment_snapshot()
        bodies_snapshot = dict(news_bodies_by_id)
    with open(NEWS_FILE, "w") as f:
        json.dump(snapshot, f)
    with open(NEWS_SENTIMENT_FILE, "w") as f:
        json.dump(sentiment_snapshot, f)
    with open(NEWS_BODIES_FILE, "w") as f:
        json.dump(bodies_snapshot, f)


# reqNewsArticle (article body) shares the same undocumented per-account
# news pacing IB doesn't publish a limit for (see IBApp.
# get_news_headlines_async's own docstring on reqHistoricalNews) -- own
# independent sliding-window budget here, separate from
# get_news_headlines_async's own budget (a different IB request kind, no
# evidence they share one account-wide bucket).
# 55->30 (explicit instruction, 2026-11-09): 55 was still hitting the
# sliding-window cap repeatedly in practice (seen live logging back-to-back
# "sleeping 2s"/"sleeping 15s" waits), i.e. the real undocumented limit
# bites sooner than that conservative-sounding number assumed -- 30 gives
# more headroom before the window fills up.
_ARTICLE_BODY_MAX_REQUESTS_PER_10MIN = 30
_article_body_request_times = deque()


async def _fetch_article_bodies(articles):
    """Fetches each article's full body (IBApp.get_news_article_async) for
    news_sentiment.score_articles to combine with the headline -- see
    NEWS_BODIES_FILE's own comment for why the result is cached in
    news_bodies_by_id (and written to NEWS_BODIES_FILE by
    _prune_and_write_news) rather than fetched-and-discarded every time.

    Skips the fetch entirely for an article news_sentiment.fast_path_score
    would short-circuit anyway (its four recurring-template cases are
    decided from the headline alone, see that function's own docstring),
    so the paced reqNewsArticle budget is only spent on articles that
    actually need real classification. Checks news_bodies_by_id before
    hitting IB at all -- a cache hit (e.g. re-scoring after a
    news_sentiment.py change, or a retry after a previous run only got
    partway through a batch) costs nothing.

    Returns a list[str | None] aligned 1:1 with `articles` -- None
    wherever the fast-path applies, the article has no provider/articleId,
    or the fetch itself fails/times out (get_news_article_async's own
    fallback); score_articles falls back to headline-only scoring for
    those rather than dropping the article."""
    bodies = [None] * len(articles)
    for i, article in enumerate(articles):
        if fast_path_score(article.get("headline")) is not None:
            continue
        provider = article.get("provider")
        article_id = article.get("articleId")
        if not provider or not article_id:
            continue
        with lock:
            cached = news_bodies_by_id.get(article_id)
        if cached is not None:
            bodies[i] = cached
            continue
        now = time.monotonic()
        while _article_body_request_times and now - _article_body_request_times[0] > 600:
            _article_body_request_times.popleft()
        if len(_article_body_request_times) >= _ARTICLE_BODY_MAX_REQUESTS_PER_10MIN:
            sleep_for = 600 - (now - _article_body_request_times[0]) + 1
            print(f"News: article-body pacing limit reached, sleeping {sleep_for:.0f}s")
            await asyncio.sleep(sleep_for)
        _article_body_request_times.append(time.monotonic())
        try:
            body = await app.get_news_article_async(provider, article_id)
        except Exception as e:
            print(f"News: body fetch failed for {article_id}: {e}")
            continue
        if body:
            body = strip_boilerplate(body)
            bodies[i] = body
            with lock:
                news_bodies_by_id[article_id] = body
    return bodies


# How often body_fetch_loop below sweeps -- frequent enough that a fresh
# headline gets its body (and headline+body re-score) within a reasonable
# delay of first appearing, cheap enough that it's a small fraction of
# each cycle's own duration: the loop only ever looks at the last 24h of
# articles (BODY_FETCH_WINDOW_HOURS), not the whole NEWS_WINDOW_DAYS
# cache, so a day's worth of real (non-fast-path) headlines is on the
# order of a couple hundred requests at most -- a few minutes of IB calls
# per cycle, confirmed against this project's own recent cache (~35
# articles/day so far today, ~11 needing a real fetch).
BODY_FETCH_INTERVAL_SECONDS = 600  # 10 minutes
BODY_FETCH_WINDOW_HOURS = 24


async def body_fetch_loop():
    """Runs forever as a background asyncio task (see run_ib_client),
    fetching each article body for whatever's currently within the last
    BODY_FETCH_WINDOW_HOURS -- a small, bounded, cheap slice of the full
    rolling NEWS_WINDOW_DAYS window news_loop maintains. Explicit design
    choice: reqNewsArticle has no bulk form (one paced IB request per
    article, see _ARTICLE_BODY_MAX_REQUESTS_PER_10MIN), which makes
    fetching a body for the ENTIRE cache prohibitively slow (days, see
    _force_rescore_news's own docstring) but a rolling 24h slice easily
    sustainable indefinitely.

    _fetch_article_bodies already skips a fast-path headline (needs no
    body at all) and an already-cached body (news_bodies_by_id) -- so
    each cycle here only spends the pacing budget on genuinely new,
    real-classification-needed articles from the last day. Every article
    in the window is then re-scored headline+body
    (news_sentiment.score_articles) and its `sentiment` updated in
    place -- unconditionally preferring the headline+body read the
    moment a body is available (whether freshly fetched this cycle or
    already cached from a previous one), even over a headline-only score
    news_loop's own first-sight pass already gave it. Explicit
    instruction, with a known tradeoff: this can occasionally dilute an
    already-correct headline-only read into a mushier one (see
    news_sentiment.py's own module docstring for the empirical A/B
    comparison that found this) -- accepted in exchange for using the
    article's actual substance whenever it's cheaply available, rather
    than never using it at all."""
    while True:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=BODY_FETCH_WINDOW_HOURS)
        with lock:
            recent = []
            for articles in news_by_ticker.values():
                for a in articles.values():
                    try:
                        t = isoparse(a["time"])
                    except (ValueError, TypeError, KeyError):
                        continue
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=timezone.utc)
                    if t >= cutoff:
                        recent.append(a)
        if recent:
            print(f"News: body-fetch sweep over {len(recent)} article(s) from the last {BODY_FETCH_WINDOW_HOURS}h...")
            bodies = await _fetch_article_bodies(recent)
            scores = await asyncio.to_thread(score_articles, [a["headline"] for a in recent], bodies)
            with lock:
                for article, score in zip(recent, scores):
                    article["sentiment"] = score
            _prune_and_write_news()
            print(f"News: body-fetch sweep complete ({len(recent)} article(s))")
        await asyncio.sleep(BODY_FETCH_INTERVAL_SECONDS)


async def _backfill_news_sentiment():
    """One-shot pass, scheduled once at startup regardless of no_news (see
    run_ib_client), over whatever news_by_ticker was seeded with from disk
    (see _load_news_file) -- cleans and FinBERT-scores any article that
    predates scoring entirely (e.g. news.json written before
    news_sentiment.py existed) or just hasn't been reached yet by
    news_loop's own per-chunk scoring, same treatment news_loop gives a
    newly fetched article. Without this, a no_news run against an
    unscored cache would leave news_sentiment.json permanently empty --
    no_news skips the only thing that would otherwise ever score them.

    Also backfills article["importance"] (see _merge_article's own
    comment) for any article that predates that field entirely -- a
    LARGER set than `unscored` above, since every article cached before
    this feature existed is missing importance regardless of whether it
    already has a sentiment score. Synchronous (pure regex, no model
    inference), so this runs inline under `lock` rather than needing
    score_headlines' asyncio.to_thread offload."""
    with lock:
        unscored = [a for articles in news_by_ticker.values() for a in articles.values() if "sentiment" not in a]
        for article in unscored:
            article["headline"] = clean_headline(article.get("headline"))
        unrated = [a for articles in news_by_ticker.values() for a in articles.values() if "importance" not in a]
        for article in unrated:
            article["importance"] = headline_importance(clean_headline(article.get("headline")))
    if unrated:
        print(f"News: backfilled importance for {len(unrated)} cached article(s) without one")
    if unscored:
        print(f"News: backfilling FinBERT sentiment for {len(unscored)} cached article(s) without one...")
        # Headline-only, same as news_loop's own scoring -- see that
        # function's docstring for why the bulk/automatic path never
        # fetches a body (reqNewsArticle has no bulk form, one paced
        # request per article makes that unsustainable at this project's
        # scale); a headline+body re-score is available on demand, via
        # _handle_news_article (piggybacked on a user actually viewing an
        # article) or the Dataset tab's news_sentiment Run button (a
        # deliberate, scoped bulk pass) -- see _force_rescore_news. CPU-bound (see
        # news_sentiment.py), offloaded to a worker thread, and done
        # without `lock` held so it doesn't block ticks, snapshots, or
        # GET /api/news for however long this takes.
        scores = await asyncio.to_thread(score_headlines, [a["headline"] for a in unscored])
        with lock:
            for article, score in zip(unscored, scores):
                article["sentiment"] = score
        print(f"News: backfilled {len(unscored)} article(s)")
    _prune_and_write_news()


async def _force_rescore_news(tickers=None, log_fn=None):
    """Re-scores EVERY cached article in scope -- not just the unscored
    ones _backfill_news_sentiment/news_loop touch -- via the CURRENT
    news_sentiment scoring logic (fast_path_score's regex shortcuts, plus
    headline+body via score_articles for whatever already has a cached
    body in news_bodies_by_id -- see body_fetch_loop, which is what
    actually populates that cache; this function never triggers a new
    body fetch of its own, see below), ignoring whatever `sentiment` an
    article already carries. Exists for one reason: this project's
    scoring is "once, on first sight" by design (see news_loop's own
    docstring) -- adding a new fast_path_score regex (the market-recap
    rule, the futures-recap rule, etc.) never retroactively touches an
    article that was already scored before that regex existed. This is
    the explicit, manually-triggered "yes, redo it" path (the Dataset
    tab's news_sentiment Run button) -- most useful right after adding a new
    fast-path pattern, to sweep it across the whole existing cache at
    once instead of waiting for each affected headline to individually
    age back out of the rolling window and get re-fetched.

    Deliberately reads news_bodies_by_id as a snapshot rather than calling
    _fetch_article_bodies (which WOULD trigger a live fetch on a cache
    miss): reqNewsArticle has no bulk form -- one paced IB request per
    article -- so letting a full-cache pass (tens of thousands of
    articles) attempt a live fetch for everything missing a body would
    reintroduce the days-long cost body_fetch_loop's own bounded 24h
    window exists to avoid. This function itself makes no IB API calls
    (pure local CPU, FinBERT inference only), so re-scoring the entire
    cache is realistically minutes regardless of scope -- callers still
    schedule it onto the shared ib_loop rather than running it standalone
    (see _run_in_process_job's own comment on why: serializing every
    _prune_and_write_news call through ib_loop's single thread avoids a
    real file-write race with news_loop/body_fetch_loop's own calls),
    so ib_loop does still need to be up. tickers, if given, still narrows
    the pass to just those tickers' cached articles when a full sweep
    isn't needed.

    Processes and saves in NEWS_CHUNK_SIZE-sized batches so news.json
    reflects progress throughout the pass rather than only at the very
    end, and so it's safe to interrupt (server restart) and resume later
    via another call. Clears _rescore_running (see that flag's own
    comment) when done, however this pass ends -- including a mid-batch
    exception, so one failure doesn't permanently wedge future rescore
    requests."""
    global _rescore_running

    def _report(line):
        print(line)
        if log_fn:
            log_fn(line)

    try:
        with lock:
            scope = tickers if tickers is not None else list(news_by_ticker.keys())
            all_articles = [a for ticker in scope for a in news_by_ticker.get(ticker, {}).values()]
            bodies_snapshot = dict(news_bodies_by_id)
        total = len(all_articles)
        _report(f"News: force-rescoring {total} cached article(s) across {len(scope)} ticker(s)...")
        done = 0
        for i in range(0, total, NEWS_CHUNK_SIZE):
            batch = all_articles[i : i + NEWS_CHUNK_SIZE]
            bodies = [bodies_snapshot.get(a.get("articleId")) for a in batch]
            scores = await asyncio.to_thread(score_articles, [a["headline"] for a in batch], bodies)
            with lock:
                for article, score in zip(batch, scores):
                    article["sentiment"] = score
            _prune_and_write_news()
            done += len(batch)
            _report(f"News: force-rescore {done}/{total} done")
        _report(f"News: force-rescore complete ({total} article(s))")
    finally:
        with _rescore_state_lock:
            _rescore_running = False


def _dedupe_news(tickers=None):
    """One-time cleanup pass: applies _find_recent_duplicate's own dedup
    rule (see that function's own comment) retroactively to whatever's
    ALREADY cached in news_by_ticker, removing a live-coverage story's
    republished duplicates that predate _find_recent_duplicate's own
    addition to news_loop's merge step -- that only prevents NEW
    duplicates from being added going forward, it doesn't touch anything
    already in the cache.

    Walks each ticker's articles in ASCENDING time order; whenever an
    article's headline duplicates one already kept (within
    DUPLICATE_HEADLINE_WINDOW_HOURS), the earlier one is dropped and this
    later one takes its place -- since the walk is ascending, whatever's
    just been reached is always the newer of the two, so this always
    converges on keeping the LATEST occurrence of each duplicate cluster,
    never the first. See _find_recent_duplicate's own comment for why
    that direction matters: a later republish of a "Live Coverage" story
    can be a genuinely more complete revision, not just noise, and an
    earlier version of this function got that backwards.

    tickers, if given, scopes the pass to just those tickers; omit for
    the whole cache. Pure local processing -- no IB Gateway involved, no
    network calls, no FinBERT -- so unlike a body-fetch operation this is
    fast (milliseconds to low seconds) regardless of scope; safe to call
    synchronously from an HTTP handler rather than needing the fire-and-
    forget pattern the Dataset tab's rescore job uses. Returns {"scanned": int,
    "removed": int}; _prune_and_write_news's own body-cache pruning drops
    any now-orphaned news_bodies_by_id entry for a removed article for
    free."""
    with lock:
        scope = tickers if tickers is not None else list(news_by_ticker.keys())
        scanned = 0
        removed = 0
        for ticker in scope:
            bucket = news_by_ticker.get(ticker)
            if not bucket:
                continue
            scanned += len(bucket)
            ordered = sorted(bucket.values(), key=lambda a: a.get("time") or "")
            kept = {}
            for article in ordered:
                headline = article.get("headline", "")
                dup_id = _find_recent_duplicate(kept, headline, article.get("time"))
                if dup_id is not None:
                    del kept[dup_id]
                    removed += 1
                kept[article["articleId"]] = article
            news_by_ticker[ticker] = kept
    _prune_and_write_news()
    return {"scanned": scanned, "removed": removed}


def _merge_article(bucket, article):
    """Merges one freshly-fetched article into `bucket` (one ticker's
    news_by_ticker dict) -- shared by news_loop's own rotation and
    refresh_news_now's on-demand fetch, so this bug-prone piece of logic
    only exists in one place. Applies, in order:
      1. Skip entirely if articleId is missing or already in the bucket
         (a re-fetch of something already known -- see news_loop's own
         docstring for why this is a no-op, not a duplicate).
      2. Skip entirely if the headline matches _FILES_8K_RE (pure SEC
         filing-noise, dropped before it ever reaches news_by_ticker).
      3. Resolve a same-headline "Live Coverage" republish via
         _find_recent_duplicate -- see that function's own comment for
         why the LATER of two duplicates always wins (replacing the
         earlier entry), not just whichever was seen first.
    Mutates `bucket` in place. Returns the article dict (headline
    cleaned) if it was actually added or replaced something -- meaning
    it needs a fresh FinBERT score -- or None if it was skipped
    entirely. Caller must hold `lock`.

    Also sets article["importance"] (see news_sentiment.headline_importance
    -- a separate 0/1/3-star "does this matter at all" read, independent
    of the sentiment score) here, once, since it's a pure regex read of
    the headline alone -- unlike sentiment, it never needs a body-based
    re-score, so there's no reason to defer it the way sentiment scoring
    is deferred to news_loop's own chunked pass."""
    article_id = article.get("articleId")
    if not article_id or article_id in bucket:
        return None
    headline = clean_headline(article.get("headline"))
    if _FILES_8K_RE.search(headline):
        return None
    dup_id = _find_recent_duplicate(bucket, headline, article.get("time"))
    if dup_id is not None:
        if (bucket[dup_id].get("time") or "") >= (article.get("time") or ""):
            return None  # existing entry is the same age or newer -- this fetch is the stale one
        del bucket[dup_id]  # this one supersedes the existing entry -- drop the stale one
    article["headline"] = headline
    article["importance"] = headline_importance(headline)
    bucket[article_id] = article
    return article


async def news_loop():
    """Runs forever as a background asyncio task on the single shared IB
    Gateway connection (see run_ib_client), same pattern as snapshot_loop.

    Cycles over the FULL screener universe (every ranked ticker in
    sorted_screen.csv, not just a top-N slice -- see main.py's
    load_top_tickers) in NEWS_CHUNK_SIZE chunks, so news.json gets
    incremental updates throughout a pass instead of only at the very
    end of what IB's pacing makes a multi-hour cycle. Headlines are
    merged into news_by_ticker keyed by articleId (see
    IBApp.get_news_headlines_async), so re-seeing an already-known
    headline on a later pass is a no-op, not a duplicate -- and
    _find_recent_duplicate catches the OTHER kind of duplicate this
    misses, a fresh articleId for a "Live Coverage" story IBD/Dow Jones
    republished with unchanged headline text (see that function's own
    comment). Each new article is run through FinBERT on its headline alone
    (news_sentiment.score_headlines) once, on first sight, and gets a
    `sentiment` field (1 very bearish - 5 very bullish); _prune_and_write_news
    then drops anything older than NEWS_WINDOW_DAYS and rewrites news.json
    after every chunk.

    Headline-only, not headline+body, is deliberate here: reqNewsArticle
    (the body fetch) has no bulk form the way reqHistoricalNews does --
    one paced IB request PER ARTICLE -- so fetching a body for every new
    headline this loop discovers, continuously, forever, would compete
    with this loop's own coverage of the full screener universe for the
    same underlying IB connection. A headline+body re-score is available
    on demand instead: _handle_news_article piggybacks one for free onto
    a user actually viewing an article (its body is being fetched for
    display anyway), and the Dataset tab's news_sentiment Run button
    (_force_rescore_news) runs a deliberate, scoped bulk pass whenever
    that's worth the cost.

    load_top_tickers is re-read fresh at the start of each full pass (not
    cached once at startup) since sorted_screen.csv's ranking, and the
    set of tickers with a score at all, can change between passes.
    Assumes news_by_ticker is already seeded (see run_ib_client's
    _load_news_file call) -- not done here, so that a no_news run (which
    never starts this loop at all) still seeds it for GET /api/news to
    serve the existing rolling window from disk."""
    while True:
        tickers = load_top_tickers(SORTED_SCREEN_CSV)
        print(f"News: starting a pass over {len(tickers)} screener ticker(s)...")
        for i in range(0, len(tickers), NEWS_CHUNK_SIZE):
            chunk = tickers[i : i + NEWS_CHUNK_SIZE]
            try:
                results = await app.get_news_headlines_async(chunk, days=NEWS_WINDOW_DAYS)
            except Exception as e:
                print(f"News: chunk starting at {i} failed: {e}")
                continue
            # _merge_article (see its own docstring) handles the 8-K
            # filter, articleId-based dedup, and the "later republish
            # wins" content-based dedup all in one place.
            new_articles = []
            with lock:
                for ticker, articles in results.items():
                    if not articles:
                        continue
                    bucket = news_by_ticker.setdefault(ticker, {})
                    for article in articles:
                        merged = _merge_article(bucket, article)
                        if merged is not None:
                            new_articles.append(merged)
            if new_articles:
                # FinBERT inference is CPU-bound (see news_sentiment.py) --
                # offloaded to a worker thread (and run without `lock` held,
                # unlike the merge above) so it doesn't stall this
                # connection's shared event loop, or block GET /api/news,
                # for however long a batch of ~40 tickers' worth of
                # headlines takes.
                scores = await asyncio.to_thread(score_headlines, [a["headline"] for a in new_articles])
                with lock:
                    for article, score in zip(new_articles, scores):
                        article["sentiment"] = score
            _prune_and_write_news()
            print(f"News: {min(i + NEWS_CHUNK_SIZE, len(tickers))}/{len(tickers)} done, news.json updated")
        print(f"News: pass complete, sleeping {NEWS_LOOP_PASS_DELAY_SECONDS}s before the next one")
        await asyncio.sleep(NEWS_LOOP_PASS_DELAY_SECONDS)


async def refresh_news_now(tickers, log_fn=None):
    """One-shot, on-demand refresh of news headlines (IBApp.
    get_news_headlines_async) for a specific, small list of tickers --
    POST /api/admin/refresh-news-now. The manual counterpart to
    news_loop's own continuous full-screener rotation: useful when a
    ticker's cache needs to reflect IB's CURRENT feed right now rather
    than waiting for that ticker's own turn in news_loop's
    NEWS_LOOP_PASS_DELAY_SECONDS-paced rotation over the whole screener,
    which can take a while depending on where in the ranking it falls.
    Same merge logic as news_loop (_merge_article, including
    _find_recent_duplicate's own "later republish wins" rule) and same
    headline-only scoring (news_sentiment.score_headlines) -- this
    doesn't fetch bodies, same reasoning news_loop's own docstring gives
    for staying headline-only at fetch time."""

    def _report(line):
        print(line)
        if log_fn:
            log_fn(line)

    _report(f"News: on-demand refresh for {len(tickers)} ticker(s)...")
    try:
        results = await app.get_news_headlines_async(tickers, days=NEWS_WINDOW_DAYS)
    except Exception as e:
        _report(f"News: refresh failed: {e}")
        return {"error": str(e)}
    new_articles = []
    with lock:
        for ticker, articles in results.items():
            if not articles:
                continue
            bucket = news_by_ticker.setdefault(ticker, {})
            for article in articles:
                merged = _merge_article(bucket, article)
                if merged is not None:
                    new_articles.append(merged)
    if new_articles:
        scores = await asyncio.to_thread(score_headlines, [a["headline"] for a in new_articles])
        with lock:
            for article, score in zip(new_articles, scores):
                article["sentiment"] = score
    _prune_and_write_news()
    _report(f"News: on-demand refresh complete ({len(new_articles)} new/updated article(s))")
    return {"newOrUpdated": len(new_articles)}


# ---------------------------------------------------------------------- #
#  Account performance (Flex Query)                                      #
# ---------------------------------------------------------------------- #
# Real day-by-day cash/NAV/realized/unrealized -- accounting for actual
# trades, dividends, fees, deposits/withdrawals -- isn't obtainable over
# the TWS-API socket this file otherwise uses (reqAccountSummary/reqPnL
# are live-only, no historical call exists), and there's no Client Portal
# Gateway REST server running locally to ask instead (see the module
# docstring). IBKR's Flex Query web service is the one place this data
# actually lives: IBApp.fetch_flex_query hits it directly over the open
# internet, so none of the local-port-4001 TLS trouble applies here.
#
# This project's query has returned both XML and CSV in practice -- the
# query's own Report Format is an IBKR Account Management setting, not
# something this code controls, and it's already changed once mid-project
# (Results.csv, then Results.xml, both kept in the repo root as reference
# samples of the exact shape each format takes). _parse_portfolio_report
# below sniffs the response's first byte to dispatch between them.
#
# Either way, IBKR concatenates one full copy of every configured section
# per calendar day when a query spans a multi-day range with daily-
# frequency sections -- in XML that's one <FlexStatement> per day (see
# Results.xml), each with its own <EquitySummaryInBase> and <ChangeInNAV>;
# in CSV it's the same repeated-header-block shape _flex_csv_sections
# already handles. Only two sections matter here either way.


def _iso_date(yyyymmdd):
    return f"{yyyymmdd[0:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"


def _blank_day(d):
    return {
        "date": d, "cash": None, "nav": None, "mtm": None, "realized": None, "unrealized": None,
        "stockLong": None, "stockShort": None, "stockNet": None, "stockGross": None,
        "depositsWithdrawals": None, "commissions": None, "dividends": None, "interest": None,
        "withholdingTax": None,
    }


def _apply_unrealized_from_nav(rows):
    """Overwrites each row's `unrealized` with (today's NAV - yesterday's
    NAV) - today's realized - today's depositsWithdrawals - today's
    commissions - today's dividends - today's interest: the standard
    decomposition of a day's total NAV move into its components (total
    change = realized + change in unrealized + cash flows + fees +
    income), solved for the unrealized side. Deposits/withdrawals move
    NAV without being any kind of trading P&L at all, commissions are a
    real cost but not a market-driven mark on a position, and dividends
    and interest are cash income rather than a price move on the
    position/balance generating them, so all four need backing out for
    `unrealized` to mean "P&L from price movement on what's still open"
    -- without them, e.g. a withdrawal would show up as a paper loss that
    never happened, or a dividend or interest payment as a paper gain.

    Needed in the first place because ChangeInNAV's own changeInUnrealized
    attribute is unpopulated (always 0) for this account, and summing
    FIFOPerformanceSummaryUnderlying's totalUnrealizedPnl per day gives a
    level (the mark on positions still open that day), not this day's own
    change -- differencing that level day over day would get corrupted by
    positions simply entering or leaving the set as they open and close.
    Deriving it from NAV instead sidesteps that: NAV already nets every
    position regardless of which ones are open on a given day. The first
    row has no prior NAV to diff against, so its unrealized stays None."""
    prev_nav = None
    for row in rows:  # rows is already date-ascending
        if (
            prev_nav is not None
            and row["nav"] is not None
            and row["realized"] is not None
            and row["depositsWithdrawals"] is not None
            and row["commissions"] is not None
            and row["dividends"] is not None
            and row["interest"] is not None
        ):
            row["unrealized"] = (
                (row["nav"] - prev_nav)
                - row["realized"]
                - row["depositsWithdrawals"]
                - row["commissions"]
                - row["dividends"]
                - row["interest"]
                - (row.get("withholdingTax") or 0)  # absent when the Flex query doesn't include it
            )
        else:
            row["unrealized"] = None
        if row["nav"] is not None:
            prev_nav = row["nav"]
    return rows

EQUITY_SUMMARY_HEADER = (
    "ClientAccountID", "ReportDate", "Cash", "CashLong", "CashShort",
    "Stock", "StockLong", "StockShort", "Options", "OptionsLong", "OptionsShort",
    "Bonds", "BondsLong", "BondsShort", "Funds", "FundsLong", "FundsShort",
    "Total", "TotalLong", "TotalShort", "CurrencyPrimary",
)
CHANGE_IN_NAV_HEADER = (
    "ClientAccountID", "FromDate", "ToDate", "StartingValue", "EndingValue",
    "Mtm", "Realized", "ChangeInUnrealized", "DepositsWithdrawals",
    "Commissions", "Dividends", "Interest", "CurrencyPrimary",
)


def _flex_csv_sections(text):
    """Splits a multi-section Flex Query CSV export into {header_tuple:
    [rows]}. A header row is any row whose first column is literally the
    string "ClientAccountID" -- every section's header starts with it, and
    it's never a real value there (real rows carry an actual account ID
    like "U12043450"), so it's an unambiguous marker regardless of how
    many times a section repeats (once per day, here) or how many
    distinct sections the query has configured. Rows for the same header
    accumulate across every occurrence, so a section repeated once per
    day naturally merges into one continuous list."""
    sections = {}
    current = None
    for row in csv.reader(text.splitlines()):
        if not row:
            continue
        if row[0] == "ClientAccountID":
            current = tuple(row)
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(row)
    return sections


def _parse_portfolio_csv(text):
    """Parses the two sections that matter for the Portfolio tab out of a
    Flex Query CSV export, joined by date into one row per day: {date
    (ISO 8601), cash, nav, mtm, realized, unrealized, stockLong,
    stockShort, stockNet, stockGross}. cash/nav/stockLong/stockShort come
    from "Equity Summary by Report Date in Base Currency" (nav = its
    Total column, already net long+short -- stockNet is that same figure
    restated from the two side columns directly, stockGross is their
    combined magnitude); mtm/realized come from "Change in NAV" (its own
    unrealized/changeInUnrealized column is NOT used -- see
    _apply_unrealized_from_nav for why). The Equity Summary section
    carries one extra leading date (the day before the range starts,
    IBKR's opening balance) with no matching Change in NAV row; it's
    kept, just with those other fields left None, since it's still a
    real cash/NAV data point."""
    sections = _flex_csv_sections(text)
    equity_rows = sections.get(EQUITY_SUMMARY_HEADER, [])
    nav_rows = sections.get(CHANGE_IN_NAV_HEADER, [])
    if not equity_rows and not nav_rows:
        return []

    by_date = {}
    for row in equity_rows:
        d = _iso_date(row[1])
        by_date.setdefault(d, _blank_day(d))
        by_date[d]["cash"] = float(row[2])
        by_date[d]["nav"] = float(row[17])
        stock_long, stock_short = float(row[6]), float(row[7])
        by_date[d]["stockLong"] = stock_long
        by_date[d]["stockShort"] = stock_short
        by_date[d]["stockNet"] = stock_long + stock_short
        by_date[d]["stockGross"] = abs(stock_long) + abs(stock_short)

    for row in nav_rows:
        d = _iso_date(row[2])
        by_date.setdefault(d, _blank_day(d))
        by_date[d]["mtm"] = float(row[5])
        by_date[d]["realized"] = float(row[6])
        by_date[d]["depositsWithdrawals"] = float(row[8])
        by_date[d]["commissions"] = float(row[9])
        by_date[d]["dividends"] = float(row[10])
        by_date[d]["interest"] = float(row[11])

    rows = sorted(by_date.values(), key=lambda r: r["date"])
    return _apply_unrealized_from_nav(rows)


def _parse_portfolio_xml(text):
    """Parses a Flex Query XML export into one row per day: {date, cash,
    nav, mtm, realized, unrealized, stockLong, stockShort, stockNet,
    stockGross}.

    cash/nav/stockLong/stockShort come from EquitySummaryByReportDateInBase
    (nav = its `total`, already net long+short -- stockNet restates that
    from the two side values directly, stockGross is their combined
    magnitude), searched document-wide with root.iter() since it carries
    its own date (reportDate) regardless of which <FlexStatement> it's
    nested under. ChangeInNAV, FIFOPerformanceSummaryUnderlying, and
    CashReportCurrency are all instead read per-<FlexStatement> (via its
    own toDate) rather than trusting an own toDate attribute on the child
    element itself -- confirmed some query configurations (e.g. this
    account's "NAVs" query) omit that attribute on ChangeInNAV even
    though it's always present and identical on the enclosing
    <FlexStatement>, which every <FlexStatement> here is itself scoped to
    a single day for (fromDate == toDate) anyway.

    realized does NOT come from ChangeInNAV's own realized attribute --
    confirmed against a real export that it's unpopulated (always 0) for
    this account, even on days with obvious trading activity. The real
    number lives in each day's own FIFOPerformanceSummaryUnderlying rows
    instead: totalRealizedPnl, summed across a statement's symbols,
    behaves like a real daily flow (confirmed: it resets to 0 or swings
    both directions day to day, which a cumulative-to-date total could
    never do). unrealized is derived separately -- see
    _apply_unrealized_from_nav."""
    root = ET.fromstring(text)
    by_date = {}
    for el in root.iter("EquitySummaryByReportDateInBase"):
        report_date = el.get("reportDate")
        if not report_date:
            continue
        d = _iso_date(report_date)
        by_date.setdefault(d, _blank_day(d))
        by_date[d]["cash"] = float(el.get("cash"))
        by_date[d]["nav"] = float(el.get("total"))
        # A query configured without the Long/Short Stock columns omits
        # these attributes entirely rather than reporting them as 0 --
        # `or 0` would silently turn "not in this query" into a real
        # (wrong) zero, which then corrupts a merge with a fuller fetch
        # that DOES have the real figure (see _merge_portfolio_rows: a
        # field is only overlaid when the new source has a non-None
        # value). Leave stockLong/stockShort/stockNet/stockGross alone
        # entirely when genuinely absent, instead of defaulting to 0.
        if el.get("stockLong") is not None or el.get("stockShort") is not None:
            stock_long = float(el.get("stockLong") or 0)
            stock_short = float(el.get("stockShort") or 0)
            by_date[d]["stockLong"] = stock_long
            by_date[d]["stockShort"] = stock_short
            by_date[d]["stockNet"] = stock_long + stock_short
            by_date[d]["stockGross"] = abs(stock_long) + abs(stock_short)

    for stmt in root.iter("FlexStatement"):
        to_date = stmt.get("toDate")
        if not to_date:
            continue
        d = _iso_date(to_date)

        change_in_nav = stmt.find("ChangeInNAV")
        if change_in_nav is not None:
            by_date.setdefault(d, _blank_day(d))
            by_date[d]["mtm"] = float(change_in_nav.get("mtm") or 0)
            by_date[d]["depositsWithdrawals"] = float(change_in_nav.get("depositsWithdrawals") or 0)
            by_date[d]["commissions"] = float(change_in_nav.get("commissions") or 0)
            by_date[d]["dividends"] = float(change_in_nav.get("dividends") or 0)
            by_date[d]["interest"] = float(change_in_nav.get("interest") or 0)
            # Withholding tax on dividends/interest (negative). Only present when the
            # Flex query's Change in NAV section has "Withholding Tax" selected; without
            # it the tax silently lands inside the NAV-derived `unrealized`.
            if change_in_nav.get("withholdingTax") is not None:
                by_date[d]["withholdingTax"] = float(change_in_nav.get("withholdingTax") or 0)

        fifo_rows = list(stmt.iter("FIFOPerformanceSummaryUnderlying"))
        if fifo_rows:
            by_date.setdefault(d, _blank_day(d))
            by_date[d]["realized"] = sum(float(el.get("totalRealizedPnl") or 0) for el in fifo_rows)

        # CashReportCurrency: only present in a query configured without
        # ChangeInNAV -- one row per currency sub-bucket the account
        # touches, then a final base-currency aggregate row last.
        # Confirmed against this same account's ChangeInNAV for an
        # overlapping date: the last row's commissions/dividends match
        # exactly. Only fills what ChangeInNAV hasn't already supplied, so
        # a fuller fetch's data (which also has mtm/interest, which
        # CashReportCurrency doesn't carry) always wins.
        if by_date.get(d, {}).get("commissions") is None:
            cash_rows = list(stmt.iter("CashReportCurrency"))
            if cash_rows:
                aggregate = cash_rows[-1]
                by_date.setdefault(d, _blank_day(d))
                by_date[d]["commissions"] = float(aggregate.get("commissions") or 0)
                by_date[d]["dividends"] = float(aggregate.get("dividends") or 0)
                if aggregate.get("withholdingTax") is not None:
                    by_date[d]["withholdingTax"] = float(aggregate.get("withholdingTax") or 0)
                by_date[d]["depositsWithdrawals"] = float(aggregate.get("deposits") or 0) + float(
                    aggregate.get("withdrawals") or 0
                )

    rows = sorted(by_date.values(), key=lambda r: r["date"])
    return _apply_unrealized_from_nav(rows)


def _parse_portfolio_report(raw_bytes):
    """Dispatches to the XML or CSV parser based on the response's first
    non-whitespace character ('<' for XML, anything else for CSV) — see
    the module-level comment above for why this account's query has
    needed both."""
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("<"):
        return _parse_portfolio_xml(text)
    return _parse_portfolio_csv(text)


# Manually re-exported from IBKR Account Management (Reports > Flex
# Queries > Run), same shape the live Flex Query API returns -- checked as
# a fallback when the API itself fails (see fetch_account_performance).
# NAVs.xml (kept under IB_DIR, like this account's other IB-derived files
# -- see that constant's own comment) is this account's second, narrower
# query (Equity Summary + Change in NAV + FIFO, no options/bonds/funds
# breakdown -- see _parse_portfolio_xml); whichever file is actually
# newest wins, not whichever is listed first. Results.xml/Results.csv
# stay at the root as historical reference samples of the two report
# formats this account's query has actually returned (see the comment
# above _iso_date) -- neither currently exists on disk; this tuple just
# keeps both formats recognized if one is ever re-exported again.
# Gitignored: these are real account exports.
LOCAL_FLEX_EXPORT_FILES = ("Results.xml", "Results.csv", os.path.join(IB_DIR, "NAVs.xml"))


def _local_flex_export_fallback():
    """Finds the most recently modified file among LOCAL_FLEX_EXPORT_FILES
    that's newer than PORTFOLIO_PERFORMANCE_FILE's current mtime -- i.e.
    actually fresher data, not just re-parsing whatever export already
    produced the file on disk. Returns (path, rows), or (None, None) if no
    candidate file exists, none is fresher than the current output, or the
    freshest one fails to parse."""
    candidates = [f for f in LOCAL_FLEX_EXPORT_FILES if os.path.exists(f)]
    if not candidates:
        return None, None
    newest = max(candidates, key=os.path.getmtime)

    try:
        current_mtime = os.path.getmtime(PORTFOLIO_PERFORMANCE_FILE)
    except FileNotFoundError:
        current_mtime = 0
    if os.path.getmtime(newest) <= current_mtime:
        return None, None

    with open(newest, "rb") as f:
        raw = f.read()
    rows = _parse_portfolio_report(raw)
    return (newest, rows) if rows else (None, None)


def _merge_portfolio_rows(existing, new_rows):
    """Merges a freshly parsed set of rows into the existing set, by date,
    field by field -- a date only in `existing` (e.g. the current fetch's
    source is a narrower query, like "NAVs", that doesn't cover it) is
    kept as-is, not dropped; a date in both gets each field upgraded from
    `new_rows` only where the new source actually has a non-None value
    for it, so a narrower fetch can freshen cash/NAV/commissions without
    blanking out realized/stockLong/etc. an earlier fuller fetch already
    established; a date only in `new_rows` is added as-is. Returns a
    date-ascending list -- unrealized isn't recomputed here, since which
    fields actually changed can shift what's derivable; call
    _apply_unrealized_from_nav on the result."""
    by_date = {r["date"]: dict(r) for r in existing}
    for row in new_rows:
        d = row["date"]
        if d not in by_date:
            by_date[d] = dict(row)
            continue
        for field, value in row.items():
            if field != "date" and value is not None:
                by_date[d][field] = value
    return sorted(by_date.values(), key=lambda r: r["date"])


def fetch_account_performance(start_date=None):
    """Fetches real, IB-computed daily cash/NAV/realized/unrealized via a
    Flex Query and writes PORTFOLIO_PERFORMANCE_FILE as
    {"kind": "daily", "rows": [...]}. Requires QUERY_TOKEN and QUERY_ID in
    the environment (see .env) -- a token from IBKR Account Management's
    Flex Web Service Configuration, and the query ID of a Flex Query with
    "Equity Summary by Report Date in Base Currency", "Change in NAV", and
    "Realized and Unrealized Performance Summary" (the FIFO one, not
    MTD/YTD) all configured at Daily frequency over the date range you
    want (the range itself lives in the query definition on IBKR's side,
    not in this call -- start_date here only trims rows client-side, it
    doesn't ask IBKR for a different range; see _parse_portfolio_xml for
    why realized/unrealized come from the FIFO section, not Change in
    NAV's own same-named fields). A narrower query -- e.g. one configured
    with just Equity Summary + Cash Report, no Change in NAV/FIFO, like
    this account's "NAVs" query -- still works, just without
    realized/stockLong/etc. for the dates it covers; see
    _parse_portfolio_xml's CashReportCurrency handling. start_date is ISO
    8601 (e.g. "2026-07-01"); omit it (or pass None) to fall back to
    PORTFOLIO_START_DATE.

    The live API has proven flaky in practice (IBKR's error 1001,
    "Statement could not be generated at this time", sometimes for a
    while) -- rather than failing outright, this falls back to the
    freshest local Results.xml/Results.csv export (see
    _local_flex_export_fallback) if one is newer than the current
    PORTFOLIO_PERFORMANCE_FILE. Without that fallback, a failed run
    silently leaves the old (possibly days-stale) output file in place
    with no visible error in the UI.

    Whatever this run's source produces is then merged into the existing
    PORTFOLIO_PERFORMANCE_FILE (see _merge_portfolio_rows) rather than
    replacing it outright -- a date or field the new source doesn't cover
    is kept from what's already on file, not lost."""
    token = os.getenv("QUERY_TOKEN")
    query_id = os.getenv("QUERY_ID")

    rows = None
    source = None
    if token and query_id:
        print("Requesting Flex Query statement (IBKR generates it on demand, can take a while for a multi-day query)...")
        raw = IBApp().fetch_flex_query(token, query_id)
        if raw:
            rows = _parse_portfolio_report(raw)
        if rows:
            source = "live Flex Query"
            # Keep the raw statement on disk as Results.xml (or Results.csv
            # for a CSV-format query) -- the same file a manual Account
            # Management export lands in, which _local_flex_export_fallback
            # reads when a later live fetch fails. Only written on a
            # successful, parseable fetch, so a failed one never clobbers a
            # good manual export.
            export_path = "Results.xml" if raw.lstrip().startswith(b"<") else "Results.csv"
            try:
                with open(export_path, "wb") as f:
                    f.write(raw)
                print(f"Saved the raw Flex Query statement to {export_path}")
            except OSError as exc:
                print(f"Could not save {export_path}: {exc}")
        else:
            print("Live Flex Query fetch failed or returned no usable sections; checking for a fresher local export...")
    else:
        print("QUERY_TOKEN/QUERY_ID not set in .env; checking for a local export instead...")

    if not rows:
        path, fallback_rows = _local_flex_export_fallback()
        if fallback_rows:
            rows = fallback_rows
            source = path
            print(f"Using {path} (newer than the current {PORTFOLIO_PERFORMANCE_FILE})")

    if not rows:
        sys.exit(
            "Flex Query fetch failed and no fresher local Results.xml/Results.csv export was found -- "
            "check QUERY_TOKEN/QUERY_ID and that the query is active, or re-export Results.xml from IBKR "
            "Account Management (Reports > Flex Queries > Run) and try again"
        )

    try:
        with open(PORTFOLIO_PERFORMANCE_FILE) as f:
            existing_rows = json.load(f).get("rows", [])
    except FileNotFoundError:
        existing_rows = []
    merged_count = len(rows)
    rows = _merge_portfolio_rows(existing_rows, rows)
    rows = _apply_unrealized_from_nav(rows)
    if len(rows) != merged_count:
        print(f"Merged with {PORTFOLIO_PERFORMANCE_FILE}: {len(rows)} day(s) total ({merged_count} from this fetch)")

    start_date = start_date or PORTFOLIO_START_DATE
    rows = [r for r in rows if r["date"] >= start_date]

    output = {"kind": "daily", "rows": rows}
    with open(PORTFOLIO_PERFORMANCE_FILE, "w") as f:
        json.dump(output, f, indent=2)
    print(f"Wrote {PORTFOLIO_PERFORMANCE_FILE} (source: {source}): {len(rows)} day(s), {rows[0]['date']} to {rows[-1]['date']}")
    return output


PERFORMANCE_REFRESH_SECONDS = 6 * 3600  # 6 hours -- daily-granularity NAV data doesn't need finer than this, and the Flex Query API is slow/flaky (see fetch_account_performance's own docstring), so a patient interval beats a tight one.
# Gap between the performance and trades SendRequest calls in
# performance_loop below -- see that loop's own comment on why (IBKR's
# per-token rate limit, errorCode 1018, confirmed hit live when both
# fired back-to-back).
FLEX_QUERY_BACK_TO_BACK_COOLDOWN_SECONDS = 60


async def performance_loop():
    """Runs forever as a background asyncio task on the single shared IB
    Gateway connection (see run_ib_client) -- keeps
    PORTFOLIO_PERFORMANCE_FILE (the Portfolio tab's NAV history) AND
    TRADES_FILE (the Trades tab's fill history) refreshed automatically
    for as long as this server is running, instead of only ever updating
    via the separate one-shot `python ib_server.py performance`/`python
    ib_server.py trades` commands. Explicit instruction: the trades fetch
    should run "at the same time" as the portfolio one -- both are Flex
    Web Service queries against the same account (same QUERY_TOKEN, two
    different query IDs -- see fetch_account_performance/
    fetch_trades_report), so one shared cycle here is both literally "at
    the same time" and avoids a second independent timer hitting IBKR's
    Flex Web Service on its own schedule. Before this, TRADES_FILE had NO
    loop refreshing it at all (same bug PORTFOLIO_PERFORMANCE_FILE used
    to have, see the DATASETS entries' own notes for the fix's precedent)
    -- confirmed live: the Trades tab was silently stuck days stale with
    nobody noticing. Refreshes immediately on startup (so a fresh server
    start backfills whatever trading days piled up since the last run),
    then every PERFORMANCE_REFRESH_SECONDS.

    Both fetch_account_performance/fetch_trades_report are blocking
    synchronous HTTP round-trips (IBKR's Flex Web Service has no async
    client, and each can take 10-100+ seconds polling for its own
    statement to finish generating -- see their own docstrings) -- each
    run via asyncio.to_thread so neither ever stalls this process's live
    price/position streaming the way calling them directly on this
    shared event loop would. Sequential, not concurrent (one
    asyncio.to_thread call, then the next) -- deliberately, so a slow
    trades poll doesn't pile up behind a slow performance one on the same
    underlying Flex Web Service rate limit. A
    FLEX_QUERY_BACK_TO_BACK_COOLDOWN_SECONDS gap sits between the two
    calls -- confirmed live: without it, a FAST-failing performance fetch
    (rejected before it even reaches its own poll loop) let the trades
    fetch's SendRequest follow immediately after on the same QUERY_TOKEN,
    which IBKR's Flex Web Service rejected outright (errorCode 1018, "Too
    many requests have been made from this token").

    Both also call sys.exit() on a hard failure (no live fetch AND no
    local export fallback for performance; no token/query-id/rows for
    trades) -- correct for the one-shot CLI mode, where killing the
    process on failure is fine, but fatal here: called from this loop
    unguarded, one flaky Flex Query response would take down the ENTIRE
    server, live price streaming included. Each caught explicitly and
    independently (SystemExit isn't an Exception subclass, so a bare
    `except Exception` wouldn't catch it) and logged instead, so a
    failure in one doesn't skip the other, and this loop just retries
    both next cycle."""
    while True:
        try:
            await asyncio.to_thread(fetch_account_performance)
        except SystemExit as e:
            print(f"performance_loop: fetch_account_performance exited without writing (code {e.code}) -- will retry next cycle")
        except Exception as e:
            print(f"performance_loop: fetch_account_performance failed: {e}")
        # Confirmed live: when fetch_account_performance's own SendRequest
        # fails FAST (rejected immediately, never even reaching its 15s
        # GetStatement poll loop), fetch_trades_report's SendRequest used
        # to fire essentially back-to-back on the same QUERY_TOKEN right
        # after -- IBKR's Flex Web Service rate-limits by TOKEN, not by
        # query id, and rejected the second one outright (errorCode 1018,
        # "Too many requests have been made from this token"). A short
        # cooldown between the two sequential SendRequest calls is enough
        # to clear that -- IBKR's own error message says "try again
        # shortly", not a multi-minute lockout.
        await asyncio.sleep(FLEX_QUERY_BACK_TO_BACK_COOLDOWN_SECONDS)
        try:
            await asyncio.to_thread(fetch_trades_report)
        except SystemExit as e:
            print(f"performance_loop: fetch_trades_report exited without writing (code {e.code}) -- will retry next cycle")
        except Exception as e:
            print(f"performance_loop: fetch_trades_report failed: {e}")
        await asyncio.sleep(PERFORMANCE_REFRESH_SECONDS)


# ---------------------------------------------------------------------- #
#  Past trades (Flex Query)                                              #
# ---------------------------------------------------------------------- #
# Same Flex Web Service the Portfolio tab's NAV history already uses (see
# fetch_account_performance's own docstring for why: reqExecutions over
# the TWS-API socket only reliably surfaces TODAY's fills, not real
# history -- see IBApp.get_past_trades). A separate Flex Query
# (QUERY_TRADES_ID, same QUERY_TOKEN as the NAV query -- one Flex Web
# Service token authorizes every query configured under it) with a "Trade
# Confirmation" or "Trades" section configured, over whatever date range
# that query itself is set to on IBKR's side (same as the NAV query, the
# range lives in the query definition, not in this request).
#
# Unlike the NAV query, this account's Trades query hasn't been run live
# yet as of this writing, so the exact column set is unconfirmed -- IBKR's
# XML export uses fixed attribute names (symbol, tradeDate, buySell,
# quantity, tradePrice, ...) but its CSV export's column headers are
# whatever the query's own Report Format configuration picked (commonly
# more human-readable, e.g. "T. Price" instead of "tradePrice") and can
# differ from account to account. _normalize_trade_fields below is
# deliberately alias-tolerant (tries several known spellings per logical
# field, case-insensitively) rather than hardcoded to one naming
# convention, and always keeps the complete original field set under
# "raw" -- so a real trade is never silently dropped just because this
# account's query happens to use a column name that isn't in the alias
# list, and the actual raw values are there to check by hand.


def _first(fields, *keys):
    """Case-insensitive lookup trying multiple candidate key spellings in
    order, returning the first present non-empty value (or None) -- see
    the module comment above for why: IBKR's Trades CSV export's column
    headers aren't as fixed as the XML attribute names are."""
    lower = {k.lower(): v for k, v in fields.items()}
    for key in keys:
        v = lower.get(key.lower())
        if v not in (None, ""):
            return v
    return None


def _trade_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _normalize_trade_fields(fields):
    """One raw {field name: string value} dict (an XML <Trade> element's
    .attrib, or a CSV Trades-section row zipped against its own header) --
    normalized into the shape TradesView renders, plus the untouched
    original under "raw" (see module comment above)."""
    trade_date = _first(fields, "tradeDate", "Date/Time", "TradeDate", "Date")
    date = None
    if trade_date:
        digits = "".join(ch for ch in str(trade_date) if ch.isdigit())
        if len(digits) >= 8:
            date = _iso_date(digits[:8])
    return {
        "tradeID": _first(fields, "tradeID", "TradeID"),
        "symbol": _first(fields, "symbol", "Symbol"),
        "assetCategory": _first(fields, "assetCategory", "AssetClass", "Asset Category"),
        "currency": _first(fields, "currency", "Currency"),
        "date": date,
        "buySell": _first(fields, "buySell", "Buy/Sell"),
        "quantity": _trade_float(_first(fields, "quantity", "Quantity")),
        "price": _trade_float(_first(fields, "tradePrice", "T. Price", "TradePrice")),
        "proceeds": _trade_float(_first(fields, "proceeds", "Proceeds")),
        "commission": _trade_float(_first(fields, "ibCommission", "Comm/Fee", "IBCommission", "Commission")),
        "netCash": _trade_float(_first(fields, "netCash", "Net Cash", "NetCash")),
        "realizedPnl": _trade_float(_first(fields, "fifoPnlRealized", "Realized P/L", "RealizedPL", "MTM P/L")),
        "openClose": _first(fields, "openCloseIndicator", "Open/Close", "Code"),
        "orderType": _first(fields, "orderType", "OrderType"),
        "exchange": _first(fields, "exchange", "Exchange"),
        "raw": fields,
    }


def _parse_trades_xml(text):
    root = ET.fromstring(text)
    return [_normalize_trade_fields(el.attrib) for el in root.iter("Trade")]


def _parse_trades_csv(text):
    """Trades section(s) out of a Flex Query CSV export -- reuses
    _flex_csv_sections (already generic, not portfolio-specific: any
    section whose rows start with a repeated header block splits out on
    its own). Picks whichever section(s) look like trade rows (a Symbol
    column plus a Quantity or T. Price column) rather than assuming
    there's exactly one section, since a query can have more than one
    trade-shaped section (e.g. Trades and Trade Confirmation both
    enabled)."""
    sections = _flex_csv_sections(text)
    trades = []
    for header, rows in sections.items():
        lower = {h.lower() for h in header}
        if "symbol" not in lower:
            continue
        if not ({"quantity", "t. price", "tradeprice"} & lower):
            continue
        for row in rows:
            fields = dict(zip(header, row))
            trades.append(_normalize_trade_fields(fields))
    return trades


def _parse_trades_report(raw_bytes):
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("<"):
        return _parse_trades_xml(text)
    return _parse_trades_csv(text)


def fetch_trades_report(start_date=None):
    """Fetches this account's real trade history via a Flex Query and
    writes TRADES_FILE as {"kind": "trades", "rows": [...]}. Requires
    QUERY_TOKEN and QUERY_TRADES_ID in the environment (see .env) -- the
    same Flex Web Service token the NAV query already uses (see
    fetch_account_performance), and the query ID of a separate Flex Query
    with a Trades/Trade Confirmation section configured (the date range
    lives in that query's own definition on IBKR's side, same as the NAV
    query -- start_date here only trims rows client-side afterward).

    Merges into whatever's already in TRADES_FILE by tradeID (a trade,
    once executed, never changes -- unlike the NAV query's per-day rows,
    there's no "freshen this row's fields" case to handle, just "add
    whatever's new"), so a query whose configured range doesn't cover the
    account's full history still accumulates a growing local record
    across repeated runs rather than only ever showing its own window.
    A row with no tradeID (shouldn't happen, but _normalize_trade_fields
    doesn't assume the account's query configuration always includes it)
    is kept unconditionally rather than risked being deduped away."""
    token = os.getenv("QUERY_TOKEN")
    query_id = os.getenv("QUERY_TRADES_ID")
    if not (token and query_id):
        sys.exit("QUERY_TOKEN/QUERY_TRADES_ID not set in .env -- see IBKR Account Management's Flex Web Service Configuration")

    print("Requesting Trades Flex Query statement (IBKR generates it on demand, can take a while)...")
    raw = IBApp().fetch_flex_query(token, query_id)
    if not raw:
        sys.exit("Flex Query fetch failed -- check QUERY_TOKEN/QUERY_TRADES_ID and that the query is active")
    trades = _parse_trades_report(raw)
    if not trades:
        sys.exit("Trades Flex Query returned no rows -- check the query has a Trades/Trade Confirmation section configured")

    try:
        with open(TRADES_FILE) as f:
            existing = json.load(f).get("rows", [])
    except FileNotFoundError:
        existing = []
    by_id = {r["tradeID"]: r for r in existing if r.get("tradeID")}
    no_id = [r for r in existing if not r.get("tradeID")]
    for t in trades:
        if t.get("tradeID"):
            by_id[t["tradeID"]] = t
        else:
            no_id.append(t)
    rows = list(by_id.values()) + no_id
    rows.sort(key=lambda r: (r.get("date") or "", r.get("tradeID") or ""))

    if start_date:
        rows = [r for r in rows if (r.get("date") or "") >= start_date]

    output = {"kind": "trades", "rows": rows}
    with open(TRADES_FILE, "w") as f:
        json.dump(output, f, indent=2)
    print(f"Wrote {TRADES_FILE}: {len(rows)} trade(s)" + (f", {rows[0]['date']} to {rows[-1]['date']}" if rows else ""))
    return output


def _interleave(a, b):
    """[a0, b0, a1, b1, ...], trailing off into whichever list is longer
    once the other runs out -- used by _priority_tickers below to blend two
    same-size-ish priority buckets fairly instead of exhausting one before
    the other ever gets a slot."""
    out = []
    for x, y in zip(a, b):
        out.append(x)
        out.append(y)
    out.extend(a[len(b):])
    out.extend(b[len(a):])
    return out


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# Recommendations tab entry-gate thresholds -- MUST match
# RecommendationsView.tsx's own MOMENTUM_* / MEAN_REVERSION_* /
# MAX_SHORT_INTEREST exactly (kept in sync by hand, same "duplicated, not
# shared" convention this project already uses for previousClose across
# three frontend files -- see _passes_long_gates/_passes_short_gates below
# for why this needed a Python copy at all). momentum is IBApp's Money
# Flow Index/RSI, bounded [0, 100]. MSI is a pure two-threshold
# continuation gate: a Long is blocked at/below NO_BUY (the whole
# weak-momentum half -- oversold and falling knife alike), a Short at/above
# NO_SELL (the whole strong half -- strong uptrend and overbought alike).
# Nothing else: the old far-extreme mean-reversion carve-outs (buy-the-dip
# below OVERSOLD, short-the-top above OVERBOUGHT) were dropped -- hourly
# entry-timing analysis showed those counter-trend entries lost ~1.5-3.4%
# over 3 days while every continuation entry made ~1.4-3.4%. This is the
# continuation read, deliberately different from scoring.py's own
# momentum_rank sweet-spot curve for the composite score.
# The never-short-high-growth gate (was _REC_REVENUE_GROWTH_THRESHOLD,
# 10%) is gone now too -- explicit instruction, 2026-11-14, after
# modules/backtest.py's own removal (2026-11-04) found the blocked
# population had a POSITIVE forward return (same shape of finding as
# sim_return's removal). Its LONG-side use had already gone stale earlier
# (explicit instruction, 2026-10-26): _passes_long_gates used to apply it
# as "sufficientGrowthForLong," but the frontend replaced that specific
# gate with simReturnOkForLong a while back, so _passes_long_gates checks
# simReturn < 0 instead, matching the frontend exactly.
#
# meanReversionOkForLong/meanReversionOkForShort (the _REC_MEAN_REVERSION_*
# checks below) were removed here too, catching this file up with the
# frontend's own removal -- meanReversion was found backwards on both
# books (rho=+0.071 long/-0.106 short, wrong sign for the "overbought
# predicts a pullback"/"oversold predicts a bounce" premise) and is
# retired entirely now (see modules/derive.py's reconcile_mean_reversion
# retirement comment) -- this Python mirror had drifted stale, still
# gating on a signal the live app stopped gating on.
#
# The old crowded-short INFORMATIONAL threshold (MAX_SHORT_INTEREST, 10%)
# was removed entirely as an entry gate -- backtesting showed it was
# consistently counterproductive. A SEPARATE, much looser hard cap (30%
# of float, _REC_SHORT_INTEREST_ENTRY_CAP) was reinstated after a real
# case slipped through (a Strong Sell recommended with 69% of float
# already short) -- then retired again still later, once a full 5
# backtested weeks showed it excluded names that compounded +16.95%,
# almost double short_strong_sell's own +9.29%. Folded into
# scoring.short_interest_rank's weight instead (continuous, not a gate)
# -- nothing left for this file to mirror.
# Trend (momentum) gate REMOVED (was _REC_MOMENTUM_NO_BUY=35/_NO_SELL=65)
# -- explicit instruction (2026-10-01): its effect on 2-5 day forward returns isn't established. Same removal as RecommendationsView.tsx/backtest.py/
# portfolio_optimizer.py.
_REC_REVENUE_GROWTH_THRESHOLD = 0.1
# Blocks a NEW entry (either side) with earnings due within this many
# calendar days -- explicit instruction after BBW (-23% Strong Buy) and
# CRWD (-13.8% Strong Sell) both turned out to be clean earnings-day gaps
# with no visible pre-earnings setup: neither the momentum/mean-reversion
# gates nor a price-run-up check could have caught either one, so the only
# generalizable defense is not holding a binary event at all. Matches
# RecommendationsView.tsx's own EARNINGS_BLOCK_DAYS/EARNINGS_BLOCK_DAYS_BACK
# and modules/portfolio_optimizer.py's own pair.
#
# _REC_EARNINGS_BLOCK_DAYS_BACK added, explicit instruction 2026-11-12
# (CDNL: -60% the session after reporting, while the cached screen row --
# not yet refreshed past the report -- still showed pre-earnings
# fundamentals and a Strong Buy): earningsTimestampStart is yfinance's
# NEXT scheduled report date, which only advances once the provider
# refreshes it, so right after the report actually happens but before
# that refresh, the field reads as a date now in the PAST (days_away < 0)
# instead of disappearing -- exactly the gap this backward check closes.
# 5/2 days -- explicit instruction, narrowed from the old forward-only 7
# ("exclude all the stocks reporting during the week in object").
_REC_EARNINGS_BLOCK_DAYS = 5
_REC_EARNINGS_BLOCK_DAYS_BACK = 2
# Must match RecommendationsView.tsx's own VOL_GATE_MIN_ANNUALIZED/
# lowVolBlocksEntry -- a stock whose trailing 1-month annualized price
# volatility (modules/derive.py's reconcile_price_volatility) is under
# this floor is blocked on BOTH sides, unlike every other gate here.
# Catches names frozen at/near an announced acquisition price.
_REC_VOL_GATE_MIN_ANNUALIZED = 0.05


def _rec_low_vol_blocks(row):
    vol = _to_float(row.get("priceVolAnnualized"))
    return vol is not None and vol < _REC_VOL_GATE_MIN_ANNUALIZED


# Must match RecommendationsView.tsx's dailyMoveBlocks / modules/portfolio_
# optimizer.py: no new long above +1 sd daily move, no new short below -1 sd
# (sd = prior ~3 months of daily returns, derive.reconcile_daily_move).
# File-based (last completed day) -- the page itself recomputes it live.
# Live-only -- NOT applied in modules/backtest.py (removed there, user
# request 2026-10-21: it's a fresh-entry gate, backtesting it against
# already-dated history doesn't match what the live page actually gates).
_REC_DAILY_MOVE_GATE_SD = 1.0


# Trend entry filter REMOVED as a gate, explicit instruction 2026-11-13 --
# same removal as RecommendationsView.tsx's trendBlocks (12-week backtest:
# the blocked population returned as well or better than what was actually
# traded instead). Kept as a function (always False) so every call site
# below stays unchanged, same pattern as this file's other retired gates.
def _rec_trend_blocks(row, side):
    return False


# Absolute short-side run-up guard REMOVED, explicit instruction
# 2026-11-14 -- added 2026-10-29 after SGRY/VSAT both ran up hard in
# absolute terms while `trend`'s own cross-sectional percentile stayed
# mid-pack, but subsequent backtesting (n=36 blocked) showed no real edge
# over actually taking the short. Same removal in RecommendationsView.tsx's
# shortRunUpBlocksEntry and modules/backtest.py's/portfolio_optimizer.py's
# own copies. Kept as a function (always False) so every call site below
# stays unchanged, same pattern as this file's other retired gates.
def _rec_short_run_up_blocks(row):
    return False


# Never short Biotechnology -- explicit instruction, 2026-12-12, after the
# backtest's ACTUAL (live-rating) model showed Healthcare shorts a
# consistent ~20pp drag vs. the rest of the short book, and the
# RECALCULATED (today's-weights) model showed Biotech specifically losing
# -11% compounded on its own short leg -- see modules/scoring.py's own
# FACTOR_WEIGHTS comment. Long side untouched (Biotech stays fully scored/
# longable). Same gate added in RecommendationsView.tsx's
# biotechBlocksEntry, modules/backtest.py's _biotech_short_blocks, and
# modules/portfolio_optimizer.py's own copy.
def _rec_biotech_short_blocks(row):
    return is_biotech_sector(row.get("sector"))


def _rec_daily_move_blocks(row, side):
    z = _to_float(row.get("dailyMoveZ"))
    if z is None:
        return False
    return z > _REC_DAILY_MOVE_GATE_SD if side == "long" else z < -_REC_DAILY_MOVE_GATE_SD


def _rec_earnings_blocks(row):
    ts = _to_float(row.get("earningsTimestampStart"))
    if ts is None:
        return False
    days_away = (ts - time.time()) / 86400.0
    return -_REC_EARNINGS_BLOCK_DAYS_BACK <= days_away <= _REC_EARNINGS_BLOCK_DAYS


# Reliable-beater-into-earnings guard, short side only -- must match
# modules/backtest.py's _reliable_beater_blocks / modules/portfolio_
# optimizer.py's _reliable_beater_blocks_entry / RecommendationsView.tsx's
# reliableBeaterBlocksEntry. Explicit instruction, 2026-10-29, after this
# week's worst short losers (VSAT, TXG, AEHR, AOSL, MRCY, PTCT among
# others) mostly shared a strong earnings-beat track record with a report
# due soon -- a binary risk gate, not a score nudge, since a strong
# bearish signal elsewhere can (and did) drown out a small weight penalty.
_REC_RELIABLE_BEATER_SURPRISE_MIN = 0.05
_REC_RELIABLE_BEATER_WINDOW_BDAYS = 10


def _rec_reliable_beater_blocks(row):
    avg = _to_float(row.get("earningsSurpriseAvg"))
    ts = _to_float(row.get("earningsTimestampStart"))
    if avg is None or ts is None or avg <= _REC_RELIABLE_BEATER_SURPRISE_MIN:
        return False
    days_away = (ts - time.time()) / 86400.0
    return 0 <= days_away <= _REC_RELIABLE_BEATER_WINDOW_BDAYS * 7 / 5


def _gate_block_reasons(row, side):
    """Every Recommendations-gate check that actually fails for this row on
    this side, as short human-readable strings -- explicit instruction,
    2026-10-26: the entry-scan feed used to report a blocked candidate as
    "trend / earnings / sim return / low vol" regardless of which of those
    four actually tripped, which just restates the whole gate set rather
    than the real reason. _passes_long_gates/_passes_short_gates themselves
    stay bool short-circuits (used elsewhere for pass/fail only); this is
    a separate, non-short-circuiting pass over the same checks, used only
    to build the entry-scan's log message."""
    reasons = []
    if _rec_daily_move_blocks(row, side):
        z = _to_float(row.get("dailyMoveZ"))
        reasons.append(f"daily move {z:+.2f}sd" if z is not None else "daily move")
    trend = _to_float(row.get("trend"))
    if _rec_trend_blocks(row, side):
        reasons.append(f"trend {trend:.1f}" if trend is not None else "trend")
    if side == "short" and _rec_short_run_up_blocks(row):
        r10 = _to_float(row.get("trendR10"))
        reasons.append(f"run-up {r10:+.1%}" if r10 is not None else "run-up")
    if side == "short" and _rec_reliable_beater_blocks(row):
        avg = _to_float(row.get("earningsSurpriseAvg"))
        reasons.append(f"reliable beater {avg:+.1%}" if avg is not None else "reliable beater")
    if _rec_earnings_blocks(row):
        ts = _to_float(row.get("earningsTimestampStart"))
        days_away = (ts - time.time()) / 86400.0 if ts is not None else None
        if days_away is None:
            reasons.append("earnings")
        elif days_away < 0:
            reasons.append(f"reported {-days_away:.1f}d ago")
        else:
            reasons.append(f"earnings in {days_away:.1f}d")
    if side == "long":
        sim_return = _to_float(row.get("simReturn"))
        if sim_return is not None and sim_return < 0:
            reasons.append(f"simReturn {sim_return:+.1%}")
    # Never-short-high-growth check REMOVED, explicit instruction
    # 2026-11-14 -- see _passes_short_gates' own comment.
    if _rec_low_vol_blocks(row):
        vol = _to_float(row.get("priceVolAnnualized"))
        reasons.append(f"vol {vol:.1%}" if vol is not None else "low vol")
    if side == "short" and _rec_biotech_short_blocks(row):
        reasons.append("biotech")
    return reasons


def _passes_long_gates(row):
    """Mirrors RecommendationsView.tsx's eligibleToBuy + simReturnOkForLong +
    lowVolBlocksEntry -- the exact set of checks a Strong Buy candidate must
    clear to appear in the Long list (the entry-side EPS-trend gate and
    meanReversionOkForLong are both removed -- see the crowded-short/mean-
    reversion removal notes above). The revenueGrowth floor this used to
    apply on the long side is gone too (explicit instruction, 2026-10-26):
    the frontend replaced it with simReturnOkForLong a while back and this
    Python mirror had drifted stale, still gating real entries on a check
    the live page no longer applies. See _priority_tickers' own docstring
    for why this needed replicating in Python at all: without it, this file
    has no way to tell "will actually show up on the Recommendations page"
    apart from "is RATED_FOR_EXTRAS," and the Long/Short lists are a much
    smaller, gated subset of that. No momentum gate (removed, see the
    _REC_* comment above)."""
    if _rec_daily_move_blocks(row, "long"):
        return False
    if _rec_trend_blocks(row, "long"):
        return False
    if _rec_earnings_blocks(row):
        return False
    sim_return = _to_float(row.get("simReturn"))
    if sim_return is not None and sim_return < 0:
        return False
    if _rec_low_vol_blocks(row):
        return False
    return True


def _passes_short_gates(row):
    """Mirrors RecommendationsView.tsx's Short pool gates -- daily move,
    trend, earnings, lowVolBlocksEntry. meanReversionOkForShort, the old
    crowded-short INFORMATIONAL threshold, the later short-interest hard
    cap, and the EPS-trend gate are all removed (see _passes_long_gates'
    own comment and the mean-reversion/short-interest removal notes
    above). No momentum gate (removed, same as _passes_long_gates).

    Never-short-high-growth (both trailing and expected revenue growth
    above 10%) REMOVED as a gate, explicit instruction 2026-11-14 --
    modules/backtest.py already dropped this gate from the backtest
    itself on 2026-11-04 after testing showed the blocked population had
    a POSITIVE forward return. Same removal in RecommendationsView.tsx's
    shortGrowthBlocksEntry and modules/portfolio_optimizer.py's own copy.
    The warning-only "⚠ >10%" tag on the page's Revenue growth line is
    unchanged -- still fires on one or both legs above 10%, just never
    blocks the entry.

    Biotechnology ADDED as a short-side gate, 2026-12-12 -- see
    _rec_biotech_short_blocks' own comment. The one sector-based gate
    here; long side untouched."""
    if _rec_daily_move_blocks(row, "short"):
        return False
    if _rec_trend_blocks(row, "short"):
        return False
    if _rec_short_run_up_blocks(row):
        return False
    if _rec_reliable_beater_blocks(row):
        return False
    if _rec_earnings_blocks(row):
        return False
    if _rec_low_vol_blocks(row):
        return False
    if _rec_biotech_short_blocks(row):
        return False
    return True


def _priority_tickers():
    """RATED_FOR_EXTRAS tickers (Strong Buy/Buy/Sell/Strong Sell) from
    sorted_screen.csv, reordered so whatever would ACTUALLY appear on the
    Recommendations tab goes first -- explicit instruction: prices/price
    changes for every recommendation shown, as a priority, over tickers
    that are merely RATED_FOR_EXTRAS but don't actually surface anywhere
    on that page. Three tiers, in order:

      1. page_tickers -- candidates that clear the Long/Short entry gates
         (_passes_long_gates/_passes_short_gates) and so actually render
         as a card in Long or Short, interleaved best/worst-score-first
         the same way those two lists sort themselves. This used to be
         nothing but "every Strong Buy/Strong Sell, regardless of
         gates" -- which meant the scarce live-stream budget (and
         the front of the snapshot sweep) went to Strong-tier
         names that FAILED a gate and never even render on the page,
         while a plain Buy/Sell that cleared every gate and IS sitting on
         the page as an actionable idea could go the entire sweep with
         no live price at all.
      2. Every remaining Strong Buy/Strong Sell not already in tier 1 --
         still worth a price even though they failed a gate, since they
         render in the "Strong Buy/Strong Sell -- blocked" audit section.
      3. Everything else RATED_FOR_EXTRAS covers (plain Buy/Sell that
         failed a gate) -- doesn't render on the Recommendations page at
         all, lowest priority.

    Both stream_prices_and_positions' live-budget fill (see main()) and
    snapshot_loop's periodic sweep order consult this, so the scarce
    MAX_STREAMED_SYMBOLS live budget, and whichever ticker gets fetched
    EARLIEST in a snapshot cycle (SNAPSHOT_INTERVAL_SECONDS), both go to what the
    Recommendations tab is actually showing right now."""
    try:
        with open(SORTED_SCREEN_CSV, newline="") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return []

    def tickers_for(rating):
        return [r["ticker"] for r in rows if r.get("rating") == rating]

    def by_score(rows_subset, worst_first):
        return [
            r["ticker"]
            for r in sorted(rows_subset, key=lambda r: _to_float(r.get("score")) or 0, reverse=not worst_first)
        ]

    # Strong-only -- explicit instruction, matching RecommendationsView.tsx's
    # own Long/Short idea lists (narrowed from Buy/Sell to Strong-only); this
    # tuple had drifted stale until caught here.
    long_ok = by_score([r for r in rows if r.get("rating") == "Strong Buy" and _passes_long_gates(r)], worst_first=False)
    short_ok = by_score([r for r in rows if r.get("rating") == "Strong Sell" and _passes_short_gates(r)], worst_first=True)
    page_tickers = _interleave(long_ok, short_ok)

    # Sell/Strong Sell reversed (worst score first) -- the most extreme,
    # most-actionable end of each bucket goes first, same "worst first"
    # convention the Recommendations tab's own Short list already uses.
    strong = _interleave(tickers_for("Strong Buy"), list(reversed(tickers_for("Strong Sell"))))
    rest = _interleave(tickers_for("Buy"), list(reversed(tickers_for("Sell"))))

    seen = set(page_tickers)
    remaining_strong = [t for t in strong if t not in seen]
    seen.update(remaining_strong)
    remaining_rest = [t for t in rest if t not in seen]
    return page_tickers + remaining_strong + remaining_rest


async def stream_prices_and_positions(ranked_tickers):
    """Opens one streaming market-data subscription batch on the already-
    connected shared `app` (see run_ib_client, clientId 0) — every
    currently held position first (never truncated: a P&L blind spot on
    your own holdings is worse than bumping into IBKR's market-data-line
    budget), then the highest-ranked remaining tickers from
    `ranked_tickers` up to MAX_STREAMED_SYMBOLS total (ranked_tickers is
    already RATED_FOR_EXTRAS-filtered by the caller -- see main() -- so a
    Hold-rated ticker never competes for one of these slots regardless of
    its raw rank position) — and subscribes to account position updates.
    Live ticks/position updates keep arriving afterward purely through
    the event handlers registered below, driven by run_ib_client's
    app.ib.run(); this coroutine itself finishes once setup is done."""
    # IBApp's own tick handler prints a line per tick, meant for a single
    # symbol in a foreground script; too noisy across MAX_STREAMED_SYMBOLS
    # streaming symbols here, so we swap in our own instead.
    app.ib.pendingTickersEvent -= app.on_pending_tickers
    app.ib.pendingTickersEvent += on_pending_tickers
    app.ib.positionEvent += on_position
    app.ib.pnlSingleEvent += on_pnl_single
    app.ib.accountValueEvent += on_account_value
    # Alongside IBApp's own on_error (still just logs) — this one retries
    # the specific race that leaves a held position with no live price
    # for the rest of the process (see on_market_data_error).
    app.ib.errorEvent += on_market_data_error

    # No explicit reqAccountUpdates() call needed: ib_insync's own
    # reqAccountUpdates docstring says connect()'s sync step already does
    # this at startup. (Its signature is also just `account: str = ""` in
    # this ib_insync version, not `(subscribe, account)` — an earlier
    # version of this call passed both and crashed with a TypeError.)
    # That sync step's own initial AccountValue burst fires BEFORE the
    # accountValueEvent += on_account_value line above ever runs, though
    # -- app.connect() (called before this coroutine even starts)
    # already completed it -- so on_account_value never saw those first
    # values and account_status started out missing every tag until each
    # one happened to change again on its own. Confirmed live: only
    # NetLiquidation (recalculated on every price tick, so it always
    # fires a fresh event soon) ever showed up on /api/account; slower-
    # moving tags like AvailableFunds/BuyingPower/ExcessLiquidity could
    # sit unpopulated for the life of the process. ib_insync still has
    # that whole initial burst cached in app.ib.accountValues() though,
    # so replay it through the same handler now to seed account_status
    # from it directly, same "seed from existing state, then track live"
    # pattern _load_news_file() uses for news_by_ticker.
    for av in app.ib.accountValues():
        on_account_value(av)

    # connect() calls reqMarketDataType(3) (delayed data), but that doesn't
    # take effect synchronously — a reqMktData fired too soon after can race
    # ahead of it, default to requesting live data instead, and fail with
    # error 10168 ("Delayed market data is not enabled") since this account
    # has no live subscription. on_position's reactive subscribe (below)
    # can fire within milliseconds of reqPositions() below returning
    # results, right into that gap, so give the market data type a moment
    # to land first — before reqPositions() is even called, not just before
    # our own batch further down.
    await asyncio.sleep(1)

    # Positions live in IB Gateway, not sorted_screen.csv, so they're only
    # knowable once connected: ask for them and pump the event loop for a
    # couple seconds so the initial burst of on_position calls lands and
    # populates positions_by_ticker before we build the subscription list.
    await app.ib.reqPositionsAsync()
    await asyncio.sleep(2)
    with lock:
        held_tickers = sorted(positions_by_ticker)
    if len(held_tickers) > MAX_STREAMED_SYMBOLS:
        print(
            f"{len(held_tickers)} held tickers exceed the {MAX_STREAMED_SYMBOLS}-symbol budget on their own; "
            "streaming all of them anyway, zero room left for ranked screener tickers"
        )

    budget = max(0, MAX_STREAMED_SYMBOLS - len(held_tickers))
    fill = [t for t in ranked_tickers if t not in positions_by_ticker][:budget]
    all_tickers = held_tickers + fill

    # on_position's own reactive subscribe (see below) may have already
    # claimed some of these during the sleep() above — it doesn't wait for
    # this batch. Re-requesting market data for an already-streamed symbol
    # wastes a second line on it for nothing, which is exactly what was
    # blowing the MAX_STREAMED_SYMBOLS budget and surfacing as IB error 101
    # ("Max number of tickers has been reached").
    to_subscribe = [t for t in all_tickers if t not in streamed_symbols]
    print(f"Held tickers ({len(held_tickers)}): {', '.join(held_tickers)}")
    print(
        f"Streaming {len(held_tickers)} held ticker(s) + {len(fill)} top-ranked Strong Buy/Buy/Sell/Strong Sell ticker(s) "
        f"({len(all_tickers) - len(to_subscribe)} already subscribed by on_position)"
    )

    contracts = [app.make_contract(t) for t in to_subscribe]
    unmade = [t for t, c in zip(to_subscribe, contracts) if c is None]
    if unmade:
        print(f"make_contract() returned nothing for: {', '.join(unmade)}")
    contracts = [c for c in contracts if c is not None]

    qualified = await app.ib.qualifyContractsAsync(*contracts)
    unqualified = sorted({c.symbol for c in contracts} - {c.symbol for c in qualified})
    if unqualified:
        print(f"qualifyContracts() rejected: {', '.join(unqualified)}")
    print(f"Qualified {len(qualified)}/{len(to_subscribe)} contracts")

    for c in qualified:
        streamed_symbols.add(c.symbol)
        print(f"reqMktData: {c.symbol} (conId={c.conId}, exchange={c.exchange})")
        app.ib.reqMktData(c, "", False, False)

    still_missing = sorted(set(held_tickers) - streamed_symbols)
    if still_missing:
        print(f"WARNING: {len(still_missing)} held ticker(s) got no price subscription at all: {', '.join(still_missing)}")

    # A held ticker can end up with no live price for reasons a restart
    # alone won't fix — outside the screener universe entirely (never in
    # symbols.json, e.g. an ETF), or missing account market-data
    # permissions for its exchange (see the ARKK/BATS case). Either way,
    # the position still needs *a* price for Value/Weight/P&L to mean
    # anything, so fetch each held ticker's last month of yfinance daily
    # closes (same fetch shape as IBApp.get_momentum's history_out) and
    # seed last_price_by_ticker with the most recent one — but only where
    # nothing live has come in yet, so this never clobbers a real IB tick.
    if held_tickers:
        print(f"Fetching 1mo price history for {len(held_tickers)} held ticker(s) as a fallback for missing live prices...")
        # get_price_history is a blocking yfinance call — offloaded to a
        # worker thread so it doesn't stall this connection's shared event
        # loop (ticks, snapshot polling) for however long yfinance takes.
        # Best-effort: a failure here (network, yfinance, or the method
        # itself going missing in a refactor, as it once did) must not kill
        # this task -- everything below it, including the candlestick
        # history refresh, would silently never start.
        try:
            history = await asyncio.to_thread(app.get_price_history, held_tickers)
        except Exception as exc:
            print(f"Historical price fallback failed, continuing without it: {exc!r}")
            history = {}
        with lock:
            filled = [
                ticker
                for ticker, series in history.items()
                if series and last_price_by_ticker.get(ticker, {}).get("last") is None
            ]
            for ticker in filled:
                series = history[ticker]
                last_price_by_ticker[ticker] = {"last": series[-1]["close"], "timestamp": series[-1]["date"]}
        if filled:
            print(f"Filled {len(filled)} held ticker(s) with a historical fallback price: {', '.join(sorted(filled))}")
        broadcast()

    # Background task on this same connection — see fetch_candlestick_history,
    # which unions all_tickers with its own top-CANDLESTICK_TOP_N pull and
    # every RATED_FOR_EXTRAS ticker.
    # Started here (not from run_ib_client) because all_tickers — every
    # ticker this process actually streams a price for, not just the ranked
    # pool — only exists once this function has built it.
    asyncio.ensure_future(fetch_candlestick_history(all_tickers))


# Dataset tab's Run button (see DATASETS' own "run" field,
# _handle_run_dataset/_handle_run_status below, and DatasetView.tsx) --
# one job at a time, globally, across every row: two dataset-refresh
# commands racing each other (e.g. two yfinance pulls, or an IB fetch
# racing the in-process ibprices/ibhprices path against itself) would
# just corrupt each other's output the same way running two of these by
# hand in separate terminals already would, so this is a single mutable
# slot rather than a job queue/table. Holds the MOST RECENT job even
# after it finishes (not cleared back to None) so a client that starts
# polling a few seconds late, or reloads the page mid-run, still sees
# it.
_job_lock = threading.Lock()
_current_job = None  # {"id", "label", "status": "running"|"done"|"error", "log": [line, ...], "returncode", "startedAt", "endedAt"}


def _job_log(line):
    """Appends one line to the current job's log, under _job_lock. Safe
    to call from any thread -- the subprocess reader thread
    (_run_subprocess_job) and the ib_loop asyncio thread (via the
    log_fn callbacks refresh_daily_history_on_demand/
    refresh_hourly_history_on_demand accept) both do."""
    with _job_lock:
        if _current_job is not None:
            _current_job["log"].append(line)


def _job_finish(status, returncode=None):
    with _job_lock:
        if _current_job is not None:
            _current_job["status"] = status
            _current_job["returncode"] = returncode
            _current_job["endedAt"] = datetime.now(timezone.utc).isoformat()


def _run_subprocess_job(argv):
    """Runs `python <argv>` as a real child process (see DATASETS' "run":
    [{"kind": "subprocess", "argv": [...], ...}, ...] options -- argv is
    everything after the interpreter, e.g. ["main.py", "rescore"] or
    ["ib_server.py", "performance"]) -- genuine process isolation, same
    as running it by hand in a terminal, with its stdout captured line
    by line into the current job's log as it prints
    (IBApp.get_forward_pe/get_momentum's own per-ticker "Fetching X..."
    lines, plus each mode's own summary prints). stderr is merged into
    stdout so a traceback shows up in the log too, not just in this
    server's own console. Runs in its own thread (started by
    _handle_run_dataset) so the HTTP request that kicked the job off can
    return immediately instead of blocking for however long the fetch
    takes.

    -u (unbuffered): stdout is block-buffered, not line-buffered, the
    moment Python detects it's writing to a pipe instead of a real
    terminal -- without this, the child's print() lines would all sit in
    that buffer and arrive here in one burst when the process exits
    (or the buffer happens to fill), instead of streaming in as each
    ticker is actually fetched, defeating the whole point of a live
    log."""
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", *argv],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except Exception as e:
        _job_log(f"Failed to start: {e}")
        _job_finish("error")
        return
    for line in proc.stdout:
        _job_log(line.rstrip("\n"))
    returncode = proc.wait()
    _job_finish("done" if returncode == 0 else "error", returncode)


def _run_in_process_job(target):
    """Runs a job directly in this server process rather than as a child
    process (see DATASETS' "run": {"kind": "in_process", ...} rows).

    target == "rescore_news": _force_rescore_news (see its own docstring)
    -- re-scores from already-cached article bodies only, never fetches a
    new one, so unlike the daily/hourly targets below it does no IB API
    calls of its own. Still scheduled onto the shared ib_loop via
    run_coroutine_threadsafe, same as daily/hourly, rather than spinning
    up a separate event loop in this thread (an earlier version did
    that): _prune_and_write_news writes news.json/news_sentiment.json/
    news_bodies.json OUTSIDE `lock` (only the in-memory mutation is
    guarded), so two different OS threads both calling it around the
    same time -- this one and news_loop/body_fetch_loop's own calls,
    already running on ib_loop -- risked two threads writing the same
    file concurrently. Running everything through ib_loop's own single-
    threaded event loop serializes them instead: only one coroutine
    actually executes between await points, however many are scheduled
    on it. Guarded by _rescore_running so two Dataset-tab-triggered
    rescore jobs can't run overlapping passes -- this is the ONLY way to
    trigger _force_rescore_news; there is deliberately no standalone HTTP
    endpoint for it, so a rescore always goes through the Dataset tab's
    Run button / run-status tracking rather than a side channel.

    target in ("daily", "hourly"): the IB daily/hourly on-demand refresh,
    which DOES need this server's own already-connected IB Gateway
    connection (see refresh_daily_history_on_demand/
    refresh_hourly_history_on_demand's own docstrings for why: `python
    main.py ibprices`/`ibhprices` as a child process would just route
    straight back to this same server over HTTP and block there with no
    per-ticker output of its own). Submits the coroutine onto ib_loop via
    run_coroutine_threadsafe and blocks this thread on its result -- same
    pattern _handle_refresh_ib_daily/_handle_refresh_ib_hourly already use
    for the HTTP-routed callers, just with log_fn wired to this job's log."""
    if target == "rescore_news":
        global _rescore_running
        if ib_loop is None or not app.is_connected:
            _job_log("IB Gateway not connected")
            _job_finish("error")
            return
        with _rescore_state_lock:
            if _rescore_running:
                _job_log("A rescore pass is already running -- check server logs for progress")
                _job_finish("error")
                return
            _rescore_running = True
        try:
            future = asyncio.run_coroutine_threadsafe(_force_rescore_news(log_fn=_job_log), ib_loop)
            future.result(timeout=3600)
        except Exception as e:
            _job_log(f"Failed: {e}")
            _job_finish("error")
            return
        _job_finish("done", 0)
        return

    if ib_loop is None or not app.is_connected:
        _job_log("IB Gateway not connected")
        _job_finish("error")
        return
    coro = refresh_daily_history_on_demand(log_fn=_job_log) if target == "daily" else refresh_hourly_history_on_demand(log_fn=_job_log)
    try:
        future = asyncio.run_coroutine_threadsafe(coro, ib_loop)
        result = future.result(timeout=3600)
    except Exception as e:
        _job_log(f"Failed: {e}")
        _job_finish("error")
        return
    if result.get("error"):
        _job_log(result["error"])
        _job_finish("error")
    else:
        _job_finish("done", 0)


def _start_job(row_id, label, run_cfg):
    """Claims the single job slot for `row_id`/`run_cfg` (a DATASETS
    row's own "id"/"run") and starts it in a background thread; False
    (no-op) if a job is already running, regardless of which row it's
    for -- see _current_job's own comment on why this is global, not
    per-row."""
    global _current_job
    with _job_lock:
        if _current_job is not None and _current_job["status"] == "running":
            return False
        _current_job = {
            "id": row_id,
            "label": label,
            "status": "running",
            "log": [],
            "returncode": None,
            "startedAt": datetime.now(timezone.utc).isoformat(),
            "endedAt": None,
        }
    if run_cfg["kind"] == "subprocess":
        threading.Thread(target=_run_subprocess_job, args=(run_cfg["argv"],), daemon=True).start()
    else:
        threading.Thread(target=_run_in_process_job, args=(run_cfg["target"],), daemon=True).start()
    return True


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # socketserver's default handle_error prints a full traceback for
        # ANY exception mid-request, including a client resetting the
        # connection before we even finish reading its request line — routine
        # (tab refresh, an EventSource reconnecting) and not a real failure.
        # Anything else still gets the traceback.
        if sys.exc_info()[0] in (ConnectionResetError, BrokenPipeError):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # BaseHTTPRequestHandler logs every request to stderr by default; too noisy for a poll/stream endpoint.

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in STATIC_FILES:
            self._handle_static_file(STATIC_FILES[parsed.path])
        elif parsed.path == "/api/stream":
            self._handle_stream()
        elif parsed.path == "/api/last-prices":
            self._send_json(last_price_by_ticker)
        elif parsed.path == "/api/positions":
            self._send_json(positions_by_ticker)
        elif parsed.path == "/api/account":
            self._send_json(account_status)
        elif parsed.path == "/api/trades":
            self._send_json(trades_by_ticker)
        elif parsed.path == "/api/open-orders":
            self._send_json(open_orders)
        elif parsed.path == "/api/news":
            with lock:
                snapshot = _news_snapshot()
            self._send_json(snapshot)
        elif parsed.path == "/api/news/article":
            self._handle_news_article(parse_qs(parsed.query))
        elif parsed.path == "/api/dataset-status":
            self._handle_dataset_status()
        elif parsed.path == "/api/scoring-formula":
            self._handle_scoring_formula()
        elif parsed.path == "/api/admin/pid":
            self._handle_pid()
        elif parsed.path == "/api/admin/run-status":
            self._handle_run_status()
        elif parsed.path == "/api/take-profit/log":
            self._send_json(take_profit_log_snapshot(full="full" in parse_qs(parsed.query)))
        elif parsed.path == "/api/symbols":
            self._handle_symbols()
        elif parsed.path == "/api/sectors":
            self._handle_sectors()
        elif parsed.path == "/api/score-history":
            self._handle_score_history(parse_qs(parsed.query))
        else:
            self.send_response(404)
            self.end_headers()

    def do_OPTIONS(self):
        # Browsers preflight a POST carrying a Content-Type: application/json
        # body (not a CORS "simple" content type, unlike the plain GETs
        # every other endpoint here only ever receives) with an OPTIONS
        # request before /api/chat's own POST -- without an explicit
        # response here, the browser blocks the real request before it's
        # even sent.
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/chat":
            self._handle_chat()
        elif parsed.path == "/api/gemini-positions-analysis":
            self._handle_gemini_positions_analysis()
        elif parsed.path == "/api/admin/refresh-ib-daily":
            self._handle_refresh_ib_daily()
        elif parsed.path == "/api/admin/refresh-ib-hourly":
            self._handle_refresh_ib_hourly()
        elif parsed.path == "/api/admin/export-daily-history":
            self._handle_export_daily_history()
        elif parsed.path == "/api/admin/run-dataset":
            self._handle_run_dataset()
        elif parsed.path == "/api/admin/dedupe-news":
            self._handle_dedupe_news()
        elif parsed.path == "/api/admin/refresh-news-now":
            self._handle_refresh_news_now()
        elif parsed.path == "/api/admin/toggle-symbol":
            self._handle_toggle_symbol()
        elif parsed.path == "/api/admin/add-symbol":
            self._handle_add_symbol()
        elif parsed.path == "/api/admin/set-sector":
            self._handle_set_sector()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_symbols(self):
        """GET /api/symbols -- the full contents of SYMBOLS_FILE (every
        entry, active and inactive alike), for the Assets tab's table.
        Re-read from disk each call, same as main.py's own load_tickers/
        load_sectors -- no in-memory cache to invalidate."""
        rows = _tp_read_json(SYMBOLS_FILE)
        self._send_json({"symbols": rows if isinstance(rows, list) else []})

    def _handle_sectors(self):
        """GET /api/sectors -- the fixed list of granular industry values
        this app recognizes (modules.sector_groups.EXACT's own keys, the
        same Yahoo-Finance-style taxonomy main.apply_sector_overrides/
        derive.py's `industry` lookup already use), sorted, for the Asset
        page's sector-edit dropdown. Static -- not re-derived from any
        ticker's live data -- so every option in the dropdown is one
        get_sector_group already has a coarse-sector mapping for."""
        self._send_json({"sectors": sorted(SECTOR_GROUP_EXACT.keys())})

    def _handle_set_sector(self):
        """POST /api/admin/set-sector -- {"symbol": "TSLA", "sector":
        "Software - Infrastructure"} (single-industry shorthand) OR
        {"symbol": "AMZN", "sectors": [{"industry": "Internet Retail",
        "weight": 0.5}, {"industry": "Software - Infrastructure",
        "weight": 0.5}]} (explicit multi-industry split) writes a curated
        override into SYMBOLS_FILE's "sectors" field for that ticker, the
        same field main.load_sectors/apply_sector_overrides read to
        override yfinance's live `industry` lookup for every downstream
        consumer (scoring, the weighted sectorRelStrength blend -- see
        derive.reconcile_sector_relative_strength -- the Screener/
        Recommendations sector column). Takes effect the next time
        main.py rebuilds sorted_screen.csv -- this just edits the input,
        same "write now, picked up on next recalc" contract as
        _handle_toggle_symbol's own active/inactive flip.

        Every entry's "industry" must be one of /api/sectors' own list;
        weights must be positive and sum to 1.0 (within float tolerance).
        An empty "sector" string and no "sectors" list clears the
        override, falling back to live yfinance data again. The single-
        industry `sector` shorthand exists because the current Asset-page
        UI is still a single <select> -- `sectors` is the multi-industry
        path a future multi-select editor would call directly."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        symbol = (body.get("symbol") or "").strip().upper()
        if not symbol:
            self._send_json({"error": "symbol is required"})
            return
        raw_sectors = body.get("sectors")
        sector = (body.get("sector") or "").strip()
        if raw_sectors:
            entries = raw_sectors
        elif sector:
            entries = [{"industry": sector, "weight": 1.0}]
        else:
            entries = []
        for e in entries:
            if not isinstance(e, dict) or e.get("industry") not in SECTOR_GROUP_EXACT:
                self._send_json({"error": f"Unrecognized sector: {e!r}"})
                return
            if not isinstance(e.get("weight"), (int, float)) or e["weight"] <= 0:
                self._send_json({"error": f"Each sector entry needs a positive weight: {e!r}"})
                return
        weight_total = sum(e["weight"] for e in entries)
        if entries and abs(weight_total - 1.0) > 1e-6:
            self._send_json({"error": f"Sector weights must sum to 1.0, got {weight_total}"})
            return
        rows = _tp_read_json(SYMBOLS_FILE)
        if not isinstance(rows, list):
            self._send_json({"error": f"{SYMBOLS_FILE} is missing or not a list -- refusing to overwrite"})
            return
        entry = next((r for r in rows if (r.get("symbol") or "").strip().upper() == symbol), None)
        if entry is None:
            self._send_json({"error": f"{symbol} not found in {SYMBOLS_FILE}"})
            return
        if entries:
            entry["sectors"] = entries
        else:
            entry.pop("sectors", None)
        _tp_write_json(SYMBOLS_FILE, rows)
        self._send_json({"symbol": symbol, "sectors": entry.get("sectors")})

    def _handle_toggle_symbol(self):
        """POST /api/admin/toggle-symbol -- {"symbol": "SGRY", "active": 0|1,
        "inactiveReason": "..." (optional, only meaningful when active=0)}.
        The ONLY writer of SYMBOLS_FILE besides hand-editing (see DATASETS'
        own "hand-maintained input" note) -- added for the Assets tab's
        per-row switch, explicit instruction 2026-10-29, after SGRY's
        acquisition-driven deactivation turned out to be undiscoverable
        from the UI (see symbols.json's own inactiveReason on that row).
        active is kept as an int (0/1), NOT bool -- main.py's load_tickers/
        load_sectors filter with `s.get("active") == 1`, which a JSON
        true would silently fail to match. Atomic tmp+os.replace write
        (_tp_write_json), same pattern as the take-profit state files --
        this file is also read by main.py CLI runs that may be mid-flight
        at the same time."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        symbol = (body.get("symbol") or "").strip().upper()
        active = body.get("active")
        if not symbol or active not in (0, 1):
            self._send_json({"error": "symbol and active (0 or 1) are required"})
            return
        rows = _tp_read_json(SYMBOLS_FILE)
        if not isinstance(rows, list):
            self._send_json({"error": f"{SYMBOLS_FILE} is missing or not a list -- refusing to overwrite"})
            return
        entry = next((r for r in rows if (r.get("symbol") or "").strip().upper() == symbol), None)
        if entry is None:
            self._send_json({"error": f"{symbol} not found in {SYMBOLS_FILE}"})
            return
        entry["active"] = active
        if active == 1:
            entry.pop("inactiveReason", None)
        else:
            reason = (body.get("inactiveReason") or "").strip()
            if reason:
                entry["inactiveReason"] = reason
        _tp_write_json(SYMBOLS_FILE, rows)
        self._send_json({"symbol": symbol, "active": active, "inactiveReason": entry.get("inactiveReason")})

    def _handle_add_symbol(self):
        """POST /api/admin/add-symbol -- {"symbol": "ABCD", "type"?,
        "currency"?, "market"?, "country"?} appends a brand-new row to
        SYMBOLS_FILE for the Assets tab's "Add asset" form (explicit
        instruction, 2026-11-03), the write-side twin of _handle_symbols'
        GET and _handle_toggle_symbol's existing active/inactive switch --
        same atomic tmp+os.replace write (_tp_write_json), same "re-read
        from disk, don't trust an in-memory copy" discipline as every
        other SYMBOLS_FILE handler here.

        type/currency/market/country default to the SAME values every
        existing US-equity row in symbols.json already has (STOCK/USD/
        SMART/US) -- this form is for adding an ordinary US stock to the
        universe, not a general IB contract editor; a row needing
        anything else (a different currency, an options/futures contract
        type) can still be hand-edited afterward, same as any other
        symbols.json field this project doesn't have a dedicated UI for
        (sector, inactiveReason's own wording, etc.).

        New row starts active=1 and with no `sector` -- that field is
        only ever filled in by main.py's own derive.reconcile_sector pass
        (from yfinance's `industry`) the next time this ticker is
        downloaded, same as every other symbols.json row; faking one here
        would just be wrong until a real recalc overwrites it anyway.
        Refuses a symbol that's already in the file (case-insensitive) --
        toggle it active instead of adding a duplicate row."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        symbol = (body.get("symbol") or "").strip().upper()
        if not symbol:
            self._send_json({"error": "symbol is required"})
            return
        rows = _tp_read_json(SYMBOLS_FILE)
        if not isinstance(rows, list):
            self._send_json({"error": f"{SYMBOLS_FILE} is missing or not a list -- refusing to overwrite"})
            return
        if any((r.get("symbol") or "").strip().upper() == symbol for r in rows):
            self._send_json({"error": f"{symbol} is already in {SYMBOLS_FILE} -- toggle it active instead of adding a duplicate"})
            return
        entry = {
            "symbol": symbol,
            "type": (body.get("type") or "STOCK").strip().upper(),
            "currency": (body.get("currency") or "USD").strip().upper(),
            "market": (body.get("market") or "SMART").strip().upper(),
            "country": (body.get("country") or "US").strip().upper(),
            "active": 1,
        }
        rows.append(entry)
        _tp_write_json(SYMBOLS_FILE, rows)
        self._send_json({"added": entry})

    def _handle_run_dataset(self):
        """POST /api/admin/run-dataset -- {"id": <a DATASETS entry's own
        "id">} starts that row's single Run button action (see DATASETS'
        own "run" field and _start_job) as a background job and returns
        immediately with {"started": true}, or {"error": str} if the id
        doesn't match a runnable row or a job is already running (see
        _current_job's own comment: one job at a time, globally). Poll
        GET /api/admin/run-status for progress -- this endpoint doesn't
        block on the job itself, unlike /api/admin/refresh-ib-daily/
        -hourly above."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        row_id = body.get("id")
        entry = next((e for e in DATASETS if e["id"] == row_id), None)
        if entry is None or entry["run"] is None:
            self._send_json({"error": "This dataset has no runnable command"})
            return
        started = _start_job(entry["id"], entry["label"], entry["run"])
        if not started:
            with _job_lock:
                running_label = _current_job["label"] if _current_job else None
            self._send_json({"error": f"Already running: {running_label}"})
            return
        self._send_json({"started": True})

    def _handle_run_status(self):
        """GET /api/admin/run-status -> the current (or most recently
        finished) job's {"id", "label", "status": "idle"|"running"|
        "done"|"error", "log": [str, ...], "returncode", "startedAt",
        "endedAt"} -- polled by the Dataset tab's Run button every
        second or so while a job is running (see DatasetView.tsx).
        "idle" (every other field null/empty) if nothing has been run
        yet this session."""
        with _job_lock:
            if _current_job is None:
                self._send_json(
                    {
                        "id": None,
                        "label": None,
                        "status": "idle",
                        "log": [],
                        "returncode": None,
                        "startedAt": None,
                        "endedAt": None,
                    }
                )
                return
            snapshot = dict(_current_job)
        self._send_json(snapshot)

    def _handle_refresh_ib_daily(self):
        """POST /api/admin/refresh-ib-daily -- see
        refresh_daily_history_on_demand. Optional JSON body {"tickers":
        [...], "overwrite": bool, "duration": str, "force": bool} requests
        a specific scope instead of the default ranked/rated/held one,
        and/or bypasses the 3h cooldown an explicit-scope request is
        otherwise gated by (see _ib_refresh_recently_completed) --
        main.py's download_all now sends the WHOLE active universe here
        (and "overwrite": true only for `python main.py all overwrite`).
        duration (default "3 M")/force (default false), explicit
        instruction 2026-10-19: main.py's own `backfill-daily` mode sends
        duration="2 Y"/force=true for a one-off deeper pull -- see
        refresh_daily_history_on_demand's own comment on force. Needs the
        long 7200s
        (2hr) timeout below (the same one export_daily_history_on_demand's
        own multi-year backtest export uses): paced by IB's rate limit,
        ~2340 tickers at ~200 requests/6min is on the order of an hour
        or more. Blocks this request thread (ThreadingHTTPServer, so
        only this one request thread, same as _handle_news_article's
        blocking IB call above) until the fetch finishes; main.py's own
        caller uses a matching timeout.

        Claims the same global _current_job slot _run_in_process_job's
        "daily" target uses (refusing with {"error": ...} if another job
        is already running, same "one job at a time, globally" rule),
        and passes log_fn=_job_log through to
        refresh_daily_history_on_demand -- explicit fix: this path used
        to call that function with no log_fn at all, so a caller routed
        here (main.py's download_all, when ib_server.py is already up)
        had zero visibility into progress until this whole blocking
        request finally returned. Now GET /api/admin/run-status reflects
        live progress the same way it does for a Dataset-tab-triggered
        run, and main.py's own _refresh_ib_daily_via_server polls it."""
        length = int(self.headers.get("Content-Length", 0))
        tickers = None
        overwrite = False
        duration = "3 M"
        force = False
        if length:
            try:
                body = json.loads(self.rfile.read(length))
                tickers = body.get("tickers")
                overwrite = bool(body.get("overwrite"))
                duration = body.get("duration") or "3 M"
                force = bool(body.get("force"))
            except (ValueError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return
        if ib_loop is None or not app.is_connected:
            self._send_json({"error": "IB Gateway not connected"})
            return
        global _current_job
        with _job_lock:
            if _current_job is not None and _current_job["status"] == "running":
                self._send_json({"error": "A job is already running -- check /api/admin/run-status"})
                return
            _current_job = {
                "id": "ib_daily_refresh_direct",
                "label": "IB daily history refresh",
                "status": "running",
                "log": [],
                "returncode": None,
                "startedAt": datetime.now(timezone.utc).isoformat(),
                "endedAt": None,
            }
        try:
            future = asyncio.run_coroutine_threadsafe(
                refresh_daily_history_on_demand(
                    tickers=tickers, overwrite=overwrite, duration=duration, force=force, log_fn=_job_log
                ),
                ib_loop,
            )
            result = future.result(timeout=7200)
        except Exception as e:
            _job_finish("error")
            self._send_json({"error": str(e)})
            return
        if result.get("error"):
            _job_finish("error")
        else:
            _job_finish("done", 0)
        self._send_json(result)

    def _handle_refresh_ib_hourly(self):
        """POST /api/admin/refresh-ib-hourly -- the hourly twin of
        _handle_refresh_ib_daily (same optional {"tickers": [...],
        "overwrite": bool} body, same 2hr timeout for a full-universe
        fetch, same _current_job/log_fn wiring for the same reason -- see
        _handle_refresh_ib_daily's own docstring); see
        refresh_hourly_history_on_demand."""
        length = int(self.headers.get("Content-Length", 0))
        tickers = None
        overwrite = False
        if length:
            try:
                body = json.loads(self.rfile.read(length))
                tickers = body.get("tickers")
                overwrite = bool(body.get("overwrite"))
            except (ValueError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return
        if ib_loop is None or not app.is_connected:
            self._send_json({"error": "IB Gateway not connected"})
            return
        global _current_job
        with _job_lock:
            if _current_job is not None and _current_job["status"] == "running":
                self._send_json({"error": "A job is already running -- check /api/admin/run-status"})
                return
            _current_job = {
                "id": "ib_hourly_refresh_direct",
                "label": "IB hourly history refresh",
                "status": "running",
                "log": [],
                "returncode": None,
                "startedAt": datetime.now(timezone.utc).isoformat(),
                "endedAt": None,
            }
        try:
            future = asyncio.run_coroutine_threadsafe(
                refresh_hourly_history_on_demand(tickers=tickers, overwrite=overwrite, log_fn=_job_log), ib_loop
            )
            result = future.result(timeout=7200)
        except Exception as e:
            _job_finish("error")
            self._send_json({"error": str(e)})
            return
        if result.get("error"):
            _job_finish("error")
        else:
            _job_finish("done", 0)
        self._send_json(result)

    def _handle_dedupe_news(self):
        """POST /api/admin/dedupe-news -- optional JSON body {"tickers":
        [...]} narrows the pass to just those tickers instead of the whole
        cache; omit for everything. See _dedupe_news's own docstring: a
        one-time cleanup for the SAME headline republished under a fresh
        articleId (an ongoing "Live Coverage" story IBD/Dow Jones updates
        every ~20-90 minutes) that predates _find_recent_duplicate's own
        addition to news_loop's merge step -- that only stops NEW
        duplicates from being added, it doesn't touch anything already in
        the cache. Pure local processing, no IB Gateway or FinBERT
        involved, fast enough to block this request thread directly and
        return the result rather than needing the Dataset tab's rescore
        job's fire-and-forget pattern. Returns {"scanned": int, "removed": int}."""
        length = int(self.headers.get("Content-Length", 0))
        tickers = None
        if length:
            try:
                body = json.loads(self.rfile.read(length))
                tickers = body.get("tickers")
            except (ValueError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return
        result = _dedupe_news(tickers)
        self._send_json(result)

    def _handle_refresh_news_now(self):
        """POST /api/admin/refresh-news-now -- {"tickers": [...]}
        (required, a small explicit list -- unlike rescore/dedupe there's
        no "omit for everything" default here, that would just be a
        full news_loop-scale fetch through this one request). See
        refresh_news_now's own docstring: the on-demand counterpart to
        news_loop's own rotation, for when a specific ticker needs IB's
        current news feed reflected right now instead of waiting for its
        own turn in that rotation. Blocks this request thread on IB
        Gateway (schedules onto ib_loop via run_coroutine_threadsafe,
        same pattern _handle_refresh_ib_daily uses) -- fine for a small
        ticker list; a genuinely large one should just wait for
        news_loop's own rotation instead. Returns
        {"newOrUpdated": int} or {"error": str}."""
        length = int(self.headers.get("Content-Length", 0))
        tickers = None
        if length:
            try:
                body = json.loads(self.rfile.read(length))
                tickers = body.get("tickers")
            except (ValueError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return
        if not tickers:
            self._send_json({"error": "tickers is required (a small explicit list)"})
            return
        if ib_loop is None or not app.is_connected:
            self._send_json({"error": "IB Gateway not connected"})
            return
        try:
            future = asyncio.run_coroutine_threadsafe(refresh_news_now(tickers), ib_loop)
            result = future.result(timeout=60)
        except Exception as e:
            self._send_json({"error": str(e)})
            return
        self._send_json(result)

    def _handle_export_daily_history(self):
        """POST /api/admin/export-daily-history -- {"duration": "2 Y"}
        (duration optional, defaults to "2 Y") -- see
        export_daily_history_on_demand. Blocks this request thread
        until the whole fetch finishes; unlike /api/admin/refresh-ib-
        daily above, this always fetches every ticker in scope (no
        staleness gate), so it routinely takes much longer -- a 2-hour
        timeout, not 1, to comfortably cover a multi-hundred-ticker
        pull at IB's paced rate limit."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        duration = body.get("duration") or "2 Y"
        if ib_loop is None or not app.is_connected:
            self._send_json({"error": "IB Gateway not connected"})
            return
        try:
            future = asyncio.run_coroutine_threadsafe(export_daily_history_on_demand(duration), ib_loop)
            result = future.result(timeout=7200)
        except Exception as e:
            self._send_json({"error": str(e)})
            return
        self._send_json(result)

    def _handle_chat(self):
        """POST /api/chat -- {"question": str, "history": [{"role",
        "content"}, ...]} -> {"answer": str} (or {"error": str}). Lazily
        imports chatbot (langchain + langchain-ollama, only needed here) so
        a machine without those installed, or without Ollama running,
        still gets a normal price-streaming server -- only this one
        endpoint fails, with a plain-language error, until they're set up.
        Snapshots positions/prices/account under `lock` the same instant
        every other GET endpoint already reads them from, so the chatbot's
        live-data tools (see chatbot._make_live_tools) see one consistent
        moment, not values changing mid-request. A local LLM tool-calling
        loop can take real time, but that's fine to block on here --
        Handler runs under ThreadingHTTPServer (see Server below), so this
        only ties up its own request thread, same as
        _handle_news_article's blocking IB call above never stalling live
        price streaming."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        question = (body.get("question") or "").strip()
        if not question:
            self.send_response(400)
            self.end_headers()
            return
        history = body.get("history") or []

        with lock:
            live_state = {
                "positions": dict(positions_by_ticker),
                "prices": dict(last_price_by_ticker),
                "account": dict(account_status),
            }
        try:
            import chatbot

            answer = chatbot.answer_question(question, history, live_state)
        except Exception as e:
            self._send_json({"error": str(e)})
            return
        self._send_json({"answer": answer})

    def _handle_gemini_positions_analysis(self):
        """POST /api/gemini-positions-analysis (empty body) -> {"analysis":
        str} or {"error": str}. Same lazy-import/plain-error convention as
        _handle_chat above -- a machine without GEMINI_API_KEY set still
        runs as a normal price-streaming server, only this one endpoint
        fails. Snapshots positions/prices under `lock` same as _handle_chat."""
        with lock:
            live_state = {
                "positions": dict(positions_by_ticker),
                "prices": dict(last_price_by_ticker),
            }
        try:
            from modules import gemini_positions

            analysis = gemini_positions.analyze_positions(live_state)
        except Exception as e:
            self._send_json({"error": str(e)})
            return
        self._send_json({"analysis": analysis})

    def _handle_news_article(self, query):
        """Article body for display -- ?ticker=...&articleId=... identifies
        the article. Checks news_bodies_by_id (see NEWS_BODIES_FILE's own
        comment) first -- body_fetch_loop already fills this in for
        anything from the last BODY_FETCH_WINDOW_HOURS, so a user viewing
        a recent headline gets an instant response, no IB round-trip at
        all. Falls back to a live fetch (IBApp.get_news_article_async,
        providerCode looked up server-side from the already-cached
        headline rather than trusting a client-supplied value) only on a
        genuine cache miss -- an older article outside that window, or one
        body_fetch_loop hasn't reached yet this cycle.

        Either way a body is obtained, it's cached (if freshly fetched)
        and this one article is re-scored headline+body
        (news_sentiment.score_articles), unconditionally preferring that
        over whatever score it already had -- same policy body_fetch_loop
        itself uses, see that function's own docstring for the tradeoff."""
        ticker = (query.get("ticker") or [None])[0]
        article_id = (query.get("articleId") or [None])[0]
        if not ticker or not article_id:
            self.send_response(400)
            self.end_headers()
            return
        with lock:
            article = news_by_ticker.get(ticker, {}).get(article_id)
            cached_body = news_bodies_by_id.get(article_id)
        if cached_body is not None:
            self._send_json({"text": cached_body})
            return
        provider = article.get("provider") if article else None
        if not provider:
            self.send_response(404)
            self.end_headers()
            return
        if ib_loop is None or not app.is_connected:
            self._send_json({"error": "IB Gateway not connected"})
            return
        try:
            future = asyncio.run_coroutine_threadsafe(
                app.get_news_article_async(provider, article_id), ib_loop
            )
            text = future.result(timeout=20)
        except Exception as e:
            self._send_json({"error": str(e)})
            return
        if text:
            text = strip_boilerplate(text)
            score = score_articles([article.get("headline")], [text])[0]
            with lock:
                news_bodies_by_id[article_id] = text
                cached = news_by_ticker.get(ticker, {}).get(article_id)
                if cached is not None:
                    cached["sentiment"] = score
            _prune_and_write_news()
        self._send_json({"text": text})

    def _handle_pid(self):
        """GET /api/admin/pid -> {"pid": int} -- this process's own OS
        PID. Exists so a caller that already knows a second ib_server.py
        would refuse a second IB Gateway connection (see main.py's
        _ib_server_running/refresh_ib_daily_history/refresh_ib_hourly_
        history) can say WHICH already-running process it's deferring to
        in its own log line, not just that one exists."""
        self._send_json({"pid": os.getpid()})

    def _send_json(self, data):
        with lock:
            body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        # Local-only tool hit straight from the Vite dev server / a
        # file:// build; no auth or sensitive data in the response, so a
        # wildcard origin is fine here.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_dataset_status(self):
        """GET /api/dataset-status -> {"files": [{id, path, label,
        command, notes, network, exists, mtime (ISO 8601 UTC, None if
        missing), sizeBytes, latestBarDate, expectedBarDate, stale,
        canRun}, ...]} -- one entry per DATASETS descriptor, in that
        list's order (the web app's Dataset tab renders it as-is, no
        client-side sort). id is that row's own stable identity (see
        DATASETS' own comment on why it's separate from path); canRun is
        just entry["run"] is not None -- the Dataset tab's Run button
        (see _handle_run_dataset) reads it to decide whether to show a
        button for that row at all, and sends `id` back to say which
        row's command to run; the actual run config (kind/argv/target)
        stays server-side, never sent to the client. Reads mtime/size
        straight off disk on every request rather than caching -- this
        endpoint is a diagnostic the user opens occasionally, not
        something polled, so there's no reason to trade staleness for
        speed here the way /api/stream's own snapshot does.

        latestBarDate/expectedBarDate/stale (see _price_history_staleness)
        are only populated for the two price-history time-series files --
        None for everything else. This is a genuinely different freshness
        signal than mtime: mtime just says the file was WRITTEN recently,
        which turned out to be true even during a real incident where a
        partial yfinance fetch failure left ~99% of tickers' actual last
        bar days behind (the file still gets rewritten -- and its mtime
        still updates -- from the tickers that DID succeed plus everything
        carried over unchanged)."""
        files = []
        for entry in DATASETS:
            path = entry["path"]
            try:
                st = os.stat(path)
                exists = True
                mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
                size_bytes = st.st_size
            except FileNotFoundError:
                exists = False
                mtime = None
                size_bytes = None
            staleness = _price_history_staleness(path) if exists and path in _PRICE_HISTORY_STALENESS_PATHS else None
            files.append(
                {
                    "id": entry["id"],
                    "path": path,
                    "label": entry["label"],
                    "command": entry["command"],
                    "notes": entry["notes"],
                    "network": entry["network"],
                    "exists": exists,
                    "mtime": mtime,
                    "sizeBytes": size_bytes,
                    "latestBarDate": staleness["latestBarDate"] if staleness else None,
                    "expectedBarDate": staleness["expectedBarDate"] if staleness else None,
                    "stale": staleness["stale"] if staleness else None,
                    "canRun": entry["run"] is not None,
                }
            )
        self._send_json({"files": files})

    def _handle_static_file(self, path):
        """Serves one of STATIC_FILES fresh from disk on every request --
        see that dict's own comment for why (the web app used to read a
        one-time-copied snapshot in web/public/ instead, which went
        stale the moment the real file was rewritten without a dev-
        server restart). 404 if the file doesn't exist yet (e.g. a
        download that's never actually been run) -- same as a missing
        static file would 404 under Vite's own public/ serving, so
        every caller's existing `r.ok ? ... : ...`/`.catch()` fallback
        handling doesn't need to change at all."""
        try:
            with open(path, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/csv" if path.endswith(".csv") else "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _read_backtest_factor_ic():
        """BACKTEST_FILE's own "factorIC" (modules.backtest.factor_rank_ic),
        or {} if the backtest hasn't been run yet / the file is missing --
        same best-effort convention as every other file-backed endpoint
        here, never a 500 just because `python main.py backtest` hasn't
        been run since this feature was added."""
        try:
            with open(BACKTEST_FILE) as f:
                return json.load(f).get("factorIC") or {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _read_backtest_factor_ic_monthly():
        """BACKTEST_FILE's own "factorICMonthly" (modules.backtest.
        factor_rank_ic_monthly) -- the same factors at a ~1-month forward
        hold instead of 1 week, via the within-week-averaged + t-test
        method (see that function's own docstring for why it's not
        comparable to _read_backtest_factor_ic's own pooled 1-week
        numbers). Same best-effort {} convention as _read_backtest_factor_ic."""
        try:
            with open(BACKTEST_FILE) as f:
                return json.load(f).get("factorICMonthly") or {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _read_backtest_factor_correlation():
        """BACKTEST_FILE's own "factorCorrelation" (modules.backtest.
        factor_rank_correlation), or None if missing -- same best-effort
        convention as _read_backtest_factor_ic."""
        try:
            with open(BACKTEST_FILE) as f:
                return json.load(f).get("factorCorrelation")
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _read_backtest_composite_ic():
        """BACKTEST_FILE's own "compositeIC" (modules.backtest.
        composite_score_ic) -- the IC of the backtest's own COMBINED
        ranking, not any one factor. {} (best-effort) if missing, same
        convention as _read_backtest_factor_ic."""
        try:
            with open(BACKTEST_FILE) as f:
                return json.load(f).get("compositeIC") or {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _read_backtest_composite_ic_monthly():
        """BACKTEST_FILE's own "compositeICMonthly" (modules.backtest.
        composite_score_ic_monthly) -- same best-effort convention."""
        try:
            with open(BACKTEST_FILE) as f:
                return json.load(f).get("compositeICMonthly") or {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _handle_scoring_formula(self):
        """GET /api/scoring-formula -> {"factors": [{"key", "label",
        "standardWeight", "financialsWeight", "utilitiesWeight",
        "growthWeight", "biotechWeight", "ic", "icObservations",
        "icByModel": {"Standard"/"Financials"/"Utilities"/"Growth"/
        "Biotech": {"ic", "icObservations"}}}, ...]} -- one row per
        scoring.FACTOR_WEIGHTS entry, sorted alphabetically by label
        (explicit instruction, 2026-12-13 -- FACTOR_WEIGHTS' own dict
        order stays as-is, since its comments narrate a long history of
        "funded by X's own +Npp above/below" moves between adjacent rows
        that would become nonsensical if the dict itself were reordered;
        sorting here, in the one place that reads it out for display,
        gets the alphabetical Scoring tab without disturbing that). Weight columns
        read straight from scoring.FACTOR_WEIGHTS -- the exact dict
        score_rows itself sums over -- rather than hand-copying the
        numbers into this file or the frontend, so the formula columns
        the Scoring tab shows can never drift from what actually gets
        computed into sorted_screen.csv's score column.

        ic/icObservations is the TOTAL column: the Spearman rank IC
        between that factor's rank and the ticker's ACTUAL forward
        return, pooled across every archived weekly backtest snapshot
        AND every one of the five scoring models. icByModel breaks that
        same pooled set down per model instead (see
        modules.backtest._scoring_model) -- a factor can read fine
        overall while actually being dead (or much stronger) inside just
        one sector's own weight column, which the total alone hides.
        Both come from BACKTEST_FILE's own "factorIC" (see
        modules.backtest.factor_rank_ic); None (rendered as "--" by the
        frontend) when the backtest hasn't accumulated enough
        observations yet, e.g. a factor/model combo added after every
        snapshot on disk was already archived, or too thin a sector.

        Also carries "icMonthly": {"ic", "t", "icObservations"} per factor
        -- the SAME factors at a ~1-month forward hold instead of 1 week,
        via modules.backtest.factor_rank_ic_monthly's within-week-
        averaged + t-test method (not pooled across weeks like "ic"
        above -- the two aren't directly comparable, see that function's
        own docstring). "t" is a one-sample t-test on the per-week IC
        values; roughly |t| >= 2 is the usual bar for "probably not
        noise." icObservations here is weeks with enough data, not
        tickers -- it shrinks for the most recent weeks (no full month
        of subsequent trading yet) and grows as more weeks accumulate.

        Also carries "correlation": {"factors", "labels", "matrix"} --
        BACKTEST_FILE's own "factorCorrelation" (modules.backtest.
        factor_rank_correlation), the pairwise Spearman correlation
        between every two factors' own ranks (not vs. forward return --
        factor vs. factor). None if the backtest hasn't been run since
        this was added."""
        factor_ic = self._read_backtest_factor_ic()
        factor_ic_monthly = self._read_backtest_factor_ic_monthly()
        factors = [
            {
                "key": key,
                "label": label,
                "standardWeight": standard,
                "financialsWeight": financials,
                "utilitiesWeight": utilities,
                "growthWeight": growth,
                "biotechWeight": biotech,
                "ic": (factor_ic.get(key) or {}).get("ic"),
                "icT": (factor_ic.get(key) or {}).get("t"),
                "icObservations": (factor_ic.get(key) or {}).get("n"),
                "icByModel": {
                    model: {
                        "ic": model_entry.get("ic"),
                        "icObservations": model_entry.get("n"),
                    }
                    for model, model_entry in ((factor_ic.get(key) or {}).get("byModel") or {}).items()
                },
                "icMonthly": {
                    "ic": (factor_ic_monthly.get(key) or {}).get("ic"),
                    "t": (factor_ic_monthly.get(key) or {}).get("t"),
                    "icObservations": (factor_ic_monthly.get(key) or {}).get("n"),
                },
            }
            for key, (label, standard, financials, utilities, growth, biotech) in FACTOR_WEIGHTS.items()
        ]
        factors.sort(key=lambda f: f["label"].lower())
        correlation = self._read_backtest_factor_correlation()
        if correlation:
            correlation = {
                "factors": correlation["factors"],
                "labels": [FACTOR_WEIGHTS[k][0] if k in FACTOR_WEIGHTS else k for k in correlation["factors"]],
                "matrix": correlation["matrix"],
            }
        composite_ic = self._read_backtest_composite_ic()
        composite_ic_monthly = self._read_backtest_composite_ic_monthly()
        composite = {
            "ic": composite_ic.get("ic"),
            "icT": composite_ic.get("t"),
            "icObservations": composite_ic.get("n"),
            "icByModel": {
                model: {"ic": entry.get("ic"), "icObservations": entry.get("n")}
                for model, entry in (composite_ic.get("byModel") or {}).items()
            },
            "icMonthly": {
                "ic": composite_ic_monthly.get("ic"),
                "t": composite_ic_monthly.get("t"),
                "icObservations": composite_ic_monthly.get("n"),
            },
        }
        self._send_json({"factors": factors, "correlation": correlation, "composite": composite})

    @staticmethod
    def _read_score_history(ticker):
        """[{"date": "YYYY-MM-DD", "scorePercentile"}, ...] for one ticker,
        oldest first -- one entry per dated snapshot in HISTORY_DIR
        (data/output/history/recommendations <YYYYMMDD>.json, see
        main.snapshot_screen_history), reading each file's "candidates"
        array for this ticker's own scorePercentile. A date where the
        ticker isn't in that week's candidates (inactive, or not scored
        that week) is just skipped, not a gap/null entry -- same
        best-effort convention as every other per-ticker series on the
        Asset page. Filenames carry a literal space (recommendations
        <date>.json) except for one early snapshot that used an
        underscore instead -- the digit-run regex handles both, but that
        means filename sort order ISN'T date order (space 0x20 sorts
        before underscore 0x5F, so that one early file would otherwise
        land last) -- sort by the extracted date string itself instead."""
        import re
        dated = []
        if not os.path.isdir(HISTORY_DIR):
            return []
        for name in os.listdir(HISTORY_DIR):
            m = re.match(r"^recommendations[ _](\d{4})(\d{2})(\d{2})\.json$", name)
            if not m:
                continue
            date_iso = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            try:
                with open(os.path.join(HISTORY_DIR, name)) as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            row = next((c for c in data.get("candidates", []) if c.get("ticker") == ticker), None)
            if row is not None and row.get("scorePercentile") is not None:
                dated.append((date_iso, row["scorePercentile"]))
        dated.sort(key=lambda t: t[0])
        return [{"date": d, "scorePercentile": p} for d, p in dated]

    def _handle_score_history(self, query):
        ticker = (query.get("ticker") or [""])[0].strip().upper()
        if not ticker:
            self._send_json({"error": "missing ticker"})
            return
        self._send_json(self._read_score_history(ticker))

    def _handle_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        q = queue.Queue(maxsize=1)
        with lock:
            q.put_nowait(json.dumps({
                "prices": last_price_by_ticker,
                "positions": positions_by_ticker,
                "account": account_status,
                "trades": trades_by_ticker,
                "pnl": pnl_by_ticker,
                "openOrders": open_orders,
            }))
        with subscribers_lock:
            subscribers.append(q)
        try:
            while True:
                try:
                    payload = q.get(timeout=HEARTBEAT_SECONDS)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")  # keeps the connection alive and surfaces a dead one fast
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with subscribers_lock:
                if q in subscribers:
                    subscribers.remove(q)


def main():
    # `no_news` is a bare flag, not a positional value -- pull it out
    # first so it can sit in either position (`no_news 8765` or
    # `8765 no_news`) without disturbing the performance/port parsing below.
    args = [a for a in sys.argv[1:] if a != "no_news"]
    no_news = len(args) != len(sys.argv[1:])

    # One-shot mode, not the streaming server — fetches, writes, exits.
    # `python ib_server.py performance [YYYY-MM-DD]`
    if args and args[0] == "performance":
        start_date = args[1] if len(args) > 1 else None
        fetch_account_performance(start_date)
        return

    # `python ib_server.py trades [YYYY-MM-DD]`
    if args and args[0] == "trades":
        start_date = args[1] if len(args) > 1 else None
        fetch_trades_report(start_date)
        return

    port = int(args[0]) if args else 8765

    # A candidate pool, not a guarantee — stream_prices_and_positions trims this to
    # whatever's left of MAX_STREAMED_SYMBOLS after held positions (which
    # always get a slot) claim theirs. Restricted to RATED_FOR_EXTRAS
    # (Strong Buy/Buy/Sell/Strong Sell, same rating-based scope main.py's
    # SEC/social-sentiment downloads already use) rather than a flat
    # top-N-by-rank cutoff, so the scarce MAX_STREAMED_SYMBOLS IB Gateway
    # budget goes to names worth acting on instead of Hold-rated middle-of-the-pack
    # ones -- whatever's actually rendering as a Long/Short card on the
    # Recommendations tab goes first within that filtered set (see
    # _priority_tickers), just truncated to the budget here.
    tickers = _priority_tickers()[:MAX_STREAMED_SYMBOLS]
    if not tickers:
        sys.exit(f"No tickers found in {SORTED_SCREEN_CSV}; run main.py first")
    # Seed every candidate up front so the response shape is stable from
    # the first push, even before any ticks have arrived.
    last_price_by_ticker.update({t: {"last": None, "bid": None, "ask": None, "timestamp": None} for t in tickers})

    if no_news:
        print("no_news: skipping news_loop for this run")
    threading.Thread(target=run_ib_client, args=(tickers, no_news), daemon=True).start()

    server = Server(("localhost", port), Handler)
    print(f"Serving /api/stream on http://localhost:{port}")
    server.serve_forever()


def run_ib_client(tickers, no_news=False):
    """Owns the single IB Gateway connection (clientId 0) for the life of
    the process — live price/position streaming (stream_prices_and_
    positions), candlestick history (fetch_candlestick_history), snapshot
    polling (snapshot_loop), today's-fills polling (trades_loop), and
    news headlines (news_loop, unless no_news) all share this one
    connection as concurrent asyncio tasks on one event loop, instead of
    each opening its own clientId. IB Gateway/TWS shows exactly one
    connected API client for this whole process. Runs forever in its own
    thread — the HTTP server (see main()) runs on the main thread instead
    and never touches IB Gateway, so it doesn't add a second client."""
    global ib_loop
    ib_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(ib_loop)
    app.connect()
    if not app.is_connected:
        print("Could not connect to IB Gateway; /api/stream will keep serving empty snapshots.")
        return
    asyncio.ensure_future(stream_prices_and_positions(tickers))
    asyncio.ensure_future(broadcast_loop())
    asyncio.ensure_future(snapshot_loop())
    asyncio.ensure_future(trades_loop())
    asyncio.ensure_future(open_orders_loop())
    asyncio.ensure_future(take_profit_loop())
    asyncio.ensure_future(index_futures_loop())
    asyncio.ensure_future(performance_loop())
    # Seeds news_by_ticker from news.json either way, so GET /api/news
    # still serves the existing rolling window even when no_news skips
    # starting the loop that fetches new headlines. _backfill_news_sentiment
    # (also scheduled regardless of no_news) then scores whatever's cached
    # but unscored and writes news.json/news_sentiment.json from it --
    # no_news only means "don't spend IB's news-headline pacing budget
    # re-downloading this run", not "stop producing those files": without
    # this, a no_news run against a cache that predates FinBERT scoring
    # would leave news_sentiment.json permanently empty, since no_news
    # skips the only other thing (news_loop) that would ever score them.
    # body_fetch_loop is also scheduled regardless of no_news, same
    # reasoning -- it spends a separate IB pacing budget (reqNewsArticle,
    # not reqHistoricalNews), so no_news skipping the headline download
    # doesn't need to skip fetching bodies for whatever's already cached.
    _load_news_file()
    _load_news_bodies_file()
    asyncio.ensure_future(_backfill_news_sentiment())
    asyncio.ensure_future(body_fetch_loop())
    if not no_news:
        asyncio.ensure_future(news_loop())
    app.ib.run()


if __name__ == "__main__":
    main()

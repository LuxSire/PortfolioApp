"""
l2_depth.py -- IB Level II (aggregated market-depth) snapshot collector,
for every stock currently held in the IB Gateway account.

Same "its own module, callable from main.py" shape as modules/options.py
(moved out of ib_server.py, 2026-10-28) -- this is a new collector, not a
move, but follows that same convention: a standalone module main.py calls
directly, taking an already-connected IBApp rather than owning its own
connection (except for the one direct-connect wrapper in main.py, same
pattern as download_options' _download_options_async).

reqMktDepth gives SMART-aggregated Level II (isSmartDepth=True): the top
N price levels on each side, summed across whatever venues the account's
depth subscriptions cover (NASDAQ TotalView, ARCA Book, etc.) -- NOT
Level III (no per-order/participant IDs; that's exchange-member-only,
not available through IB at all). Depth data needs its own per-exchange
market-data subscriptions in the account; a ticker with none just comes
back with empty bids/asks here (no error raised).

Collects for every STK position in the account (reqPositions, same filter
main.py's own _get_held_tickers uses: secType == "STK", position != 0) --
"all assets in portfolio" means the account's actual holdings, not the
model's target_portfolio.json (a held position is the one place a tight,
live bid/ask stack actually matters -- for the model's full ~1700-ticker
screen this would mean one reqMktDepth call per ticker, most of which
aren't traded).

Data collection only: nothing reads L2_DEPTH_FILE yet (same shape as
options.py's own OPTION_CHAIN_ACTIVITY_FILE before a factor existed to
read it).
"""

import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

DATA_DIR = "data"
IB_DIR = os.path.join(DATA_DIR, "IB")

# Keyed by date, then ticker -- see collect_market_depth. Re-running the
# same day overwrites just that day's entry, same convention as
# OPTION_CHAIN_ACTIVITY_FILE.
L2_DEPTH_FILE = os.path.join(IB_DIR, "l2_depth.json")

_TZ = ZoneInfo("America/New_York")

L2_DEPTH_NUM_ROWS = 10  # price levels per side -- IB caps this per-exchange; 10 is comfortably under NASDAQ/ARCA's own limits

# IB caps SIMULTANEOUS reqMktDepth streams account-wide (confirmed live:
# error 309, "Max number (3) of market depth requests has been reached" --
# firing one per held ticker all at once blew straight through it).
# Collected in batches of this size instead, one batch fully resolved
# (streamed + read + cancelled) before the next starts.
L2_DEPTH_MAX_CONCURRENT = 3


def _safe_float(v):
    try:
        f = float(v)
        return f if f == f else None  # filter NaN
    except (TypeError, ValueError):
        return None


async def _held_tickers(app):
    """Every STK ticker currently held in the account this `app` is
    connected to -- same filter as main.py's own _get_held_tickers, kept
    as a local copy so this module doesn't need to import main.py (which
    would invert the dependency direction every other modules/*.py file
    in this project follows). Uses reqPositionsAsync, NOT the sync
    reqPositions wrapper main.py's own _get_held_tickers calls -- that
    wrapper does util.run()'s own loop.run_until_complete() internally,
    which raises "This event loop is already running" when called (as
    here) from inside a coroutine already running on asyncio.run()'s own
    loop; confirmed live. main.py's _get_held_tickers gets away with the
    sync call because it's invoked from plain sync code, never from
    inside another coroutine."""
    positions = await app.ib.reqPositionsAsync()
    return sorted({p.contract.symbol for p in positions if p.contract.secType == "STK" and p.position != 0})


def _levels(dom_rows):
    return [
        {"price": _safe_float(getattr(lvl, "price", None)), "size": _safe_float(getattr(lvl, "size", None)),
         "marketMaker": getattr(lvl, "marketMaker", None)}
        for lvl in (dom_rows or [])
    ]


async def collect_market_depth(app, tickers=None, num_rows=L2_DEPTH_NUM_ROWS, log_fn=None):
    """Snapshots aggregated Level II depth (top num_rows levels per side)
    for `tickers` (every currently-held STK position if not given).
    Batches L2_DEPTH_MAX_CONCURRENT tickers at a time -- one batch fully
    streamed, read, and cancelled before the next starts -- NOT one
    reqMktDepth fired per ticker up front the way
    collect_option_chain_activity batches its own market-data calls:
    confirmed live that firing one per ticker blows straight through IB
    error 309, "Max number (3) of market depth requests has been
    reached" (an account-wide cap on SIMULTANEOUS depth streams, unlike
    the plain streaming-tick quota that option-chain collection stays
    under).

    Appends under today's date in L2_DEPTH_FILE. log_fn, if given, gets
    progress lines. Returns the coverage dict that got written."""
    import asyncio

    if tickers is None:
        tickers = await _held_tickers(app)
    today = datetime.now(_TZ).date().isoformat()

    contracts = {}
    for ticker in tickers:
        contract = app.make_contract(ticker)
        if contract is None:
            continue
        qualified = await app.ib.qualifyContractsAsync(contract)
        if qualified:
            contracts[ticker] = qualified[0]

    by_ticker = {}
    now_iso = datetime.now(_TZ).isoformat()
    items = list(contracts.items())
    for i in range(0, len(items), L2_DEPTH_MAX_CONCURRENT):
        batch = items[i:i + L2_DEPTH_MAX_CONCURRENT]
        depth_tickers = {}
        for ticker, contract in batch:
            try:
                depth_tickers[ticker] = app.ib.reqMktDepth(contract, numRows=num_rows, isSmartDepth=True)
            except Exception as exc:
                print(f"l2-depth: {ticker} reqMktDepth failed: {exc!r}")
        if depth_tickers:
            if log_fn:
                log_fn(f"Streaming market depth for {', '.join(depth_tickers)}...")
            await asyncio.sleep(10)  # streamed DOM rows resolve async; give them a beat to fill in
        for ticker, t in depth_tickers.items():
            bids, asks = _levels(getattr(t, "domBids", None)), _levels(getattr(t, "domAsks", None))
            app.ib.cancelMktDepth(contracts[ticker], isSmartDepth=True)
            if not bids and not asks:
                continue
            by_ticker[ticker] = {"timestamp": now_iso, "bids": bids, "asks": asks}

    try:
        with open(L2_DEPTH_FILE) as f:
            store = json.load(f)
    except (OSError, json.JSONDecodeError):
        store = {}
    store[today] = {
        "tickers": by_ticker,
        "coverage": {"universe": len(tickers), "tickersWithData": len(by_ticker)},
    }
    os.makedirs(IB_DIR, exist_ok=True)
    with open(L2_DEPTH_FILE, "w") as f:
        json.dump(store, f)
    msg = f"l2-depth: {len(by_ticker)}/{len(tickers)} ticker(s) snapshotted -- wrote {L2_DEPTH_FILE}"
    print(msg)
    if log_fn:
        log_fn(msg)
    return store[today]["coverage"]

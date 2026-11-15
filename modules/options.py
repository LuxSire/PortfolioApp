"""
options.py — IB option-chain volume/open-interest collector.

Moved out of ib_server.py (explicit instruction, 2026-10-28) into its own
module, callable from main.py as `python main.py options`, the same way
download_short_interest/download_form4/etc. each live in their own
modules/*.py and get called from main.py rather than from ib_server.py.

Collects daily option put/call volume and open interest by contract/
expiry, with coverage metadata, for large-cap tickers only -- feeds a
planned options-sentiment factor:

    S = 0.30*Z(relative call activity) - 0.30*Z(relative put activity)
      - 0.20*Z(delta put/call ratio) - 0.20*Z(delta IV skew)

None of that scoring math lives here -- this just lands the raw daily
numbers (per contract: strike, right, expiry, volume, open interest, IB's
own model IV) so a later pass can compute the Z-scored deltas from
several days of history. Data collection only for now: nothing reads
OPTION_CHAIN_ACTIVITY_FILE yet.

Takes an already-constructed IBApp as `app` (connected by the caller,
same convention as main.py's refresh_ib_daily_history/
refresh_ib_hourly_history) rather than owning a connection itself.
"""

import csv
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

DATA_DIR = "data"
IB_DIR = os.path.join(DATA_DIR, "IB")
SORTED_SCREEN_CSV = os.path.join(DATA_DIR, "output", "sorted_screen.csv")

# Daily option put/call volume + open interest by contract/expiry -- see
# collect_option_chain_activity. Keyed by date so a day's collection never
# overwrites a prior one.
OPTION_CHAIN_ACTIVITY_FILE = os.path.join(IB_DIR, "option_chain_activity.json")

# NYSE hours, not local server time -- see ib_server.py's own _TP_TZ for
# why (DST mismatch between the US and whatever zone this runs in).
_TZ = ZoneInfo("America/New_York")

OPTION_CHAIN_MARKET_CAP_MIN = 50_000_000_000  # explicit instruction: large caps only
OPTION_CHAIN_MAX_EXPIRIES = 2  # nearest N expiries per ticker, to keep the IB request count sane
OPTION_CHAIN_STRIKES_PER_SIDE = 10  # nearest N strikes above AND below spot, per expiry


def _safe_float(v):
    try:
        f = float(v)
        return f if f == f else None  # filter NaN
    except (TypeError, ValueError):
        return None


def _large_cap_tickers(min_market_cap=OPTION_CHAIN_MARKET_CAP_MIN):
    """Tickers from sorted_screen.csv with sharesOutstanding * price >=
    min_market_cap -- sorted_screen.csv has no marketCap column of its own,
    but carries both factors already (see modules/derive.py's own
    marketCap-less priceToFCF for the same reason). [] if the file doesn't
    exist yet."""
    out = []
    try:
        with open(SORTED_SCREEN_CSV, newline="") as f:
            for row in csv.DictReader(f):
                shares = _safe_float(row.get("sharesOutstanding"))
                price = _safe_float(row.get("price"))
                if shares and price and shares * price >= min_market_cap:
                    out.append(row["ticker"])
    except FileNotFoundError:
        pass
    return out


async def _prepare_ticker_contracts(app, ticker, max_expiries=OPTION_CHAIN_MAX_EXPIRIES,
                                     strikes_per_side=OPTION_CHAIN_STRIKES_PER_SIDE):
    """Discovery half of one ticker's work, with no market-data wait of its
    own: qualifies the underlying, pulls its option-chain definition
    (strikes/expiries) via reqSecDefOptParamsAsync, and returns the
    nearest max_expiries expirations x nearest strikes_per_side strikes
    above/below spot as unqualified Option contracts (or [] if the ticker
    has no chain). Split out from the old _collect_option_chain_for_ticker
    so collect_option_chain_activity can run this step -- and the spot-
    price snapshot below -- for every ticker first, then qualify + stream
    market data for the whole universe's contracts in one batched wait
    instead of once per ticker (that per-ticker 11s streaming sleep, times
    ~120 large-cap tickers, is what made this run 3.5 hours; see
    feedback_never_run_unsupervised_ib_processes memory).

    strikes_per_side exists because a full chain's strike list is huge --
    confirmed live: AAPL alone had 130 strikes, and most combinations of
    strike x near expiry don't even exist as real contracts (IB error 200,
    "No security definition"), so requesting the whole list means mostly
    wasted round-trips. The sentiment factor this feeds (relative call/put
    activity, Δput/call ratio, ΔIV skew) only needs strikes near the money
    anyway -- that's where listed volume/OI actually concentrate."""
    contract = app.make_contract(ticker)
    if contract is None:
        return [], None
    qualified = await app.ib.qualifyContractsAsync(contract)
    if not qualified:
        return [], None
    underlying = qualified[0]
    chains = await app.ib.reqSecDefOptParamsAsync(underlying.symbol, "", underlying.secType, underlying.conId)
    chains = [c for c in chains if c.exchange == "SMART"] or chains
    if not chains:
        return [], underlying
    chain = chains[0]  # SMART-routed chain; same one the Options tab of TWS defaults to
    expiries = sorted(chain.expirations)[:max_expiries]
    if not expiries:
        return [], underlying

    return None, (underlying, chain, expiries, strikes_per_side)


def _spot_centered_contracts(ticker, underlying_data, spot):
    chain, expiries, strikes_per_side = underlying_data
    strikes = sorted(chain.strikes)
    if spot:
        below = sorted([s for s in strikes if s <= spot], reverse=True)[:strikes_per_side]
        above = sorted([s for s in strikes if s > spot])[:strikes_per_side]
        strikes = sorted(below + above)
    else:
        strikes = strikes[:strikes_per_side * 2]  # no live price -- just take the lower half of the chain

    from ib_insync import Option
    return [
        Option(ticker, expiry, strike, right, "SMART", tradingClass=chain.tradingClass)
        for expiry in expiries for strike in strikes for right in ("C", "P")
    ]


async def collect_option_chain_activity(app, tickers=None, log_fn=None):
    """Daily option put/call volume + open interest by contract/expiry,
    with coverage metadata, for large-cap tickers only. tickers defaults
    to every ticker on sorted_screen.csv with sharesOutstanding*price >=
    OPTION_CHAIN_MARKET_CAP_MIN (see _large_cap_tickers) -- explicit
    instruction: only mega-caps, where listed option volume is liquid
    enough for this signal to mean anything.

    Batched across the whole universe in two waits total (one for spot
    prices, one for option volume/OI/IV) instead of per-ticker waits --
    the earlier per-ticker version's fixed ~11s streaming sleep x ~120
    tickers is what produced a 3.5-hour unsupervised run (see
    feedback_never_run_unsupervised_ib_processes memory); this version's
    wall-clock cost no longer scales with ticker count.

    Appends under today's date in OPTION_CHAIN_ACTIVITY_FILE (keyed by
    date, so re-running the same day overwrites just that day). log_fn, if
    given, gets progress lines."""
    import asyncio

    if tickers is None:
        tickers = _large_cap_tickers()
    today = datetime.now(_TZ).date().isoformat()

    # Phase 1: discover each ticker's underlying + chain (sequential, but
    # cheap -- no market-data wait here, just contract qualification).
    underlyings = {}  # ticker -> (underlying, chain, expiries, strikes_per_side)
    for ticker in tickers:
        if log_fn:
            log_fn(f"Resolving option chain for {ticker}...")
        try:
            _, info = await _prepare_ticker_contracts(app, ticker)
        except Exception as exc:
            print(f"option-chain: {ticker} chain lookup failed: {exc!r}")
            continue
        if info is None:
            continue
        underlying, chain, expiries, strikes_per_side = info
        underlyings[ticker] = (underlying, chain, expiries, strikes_per_side)

    # Phase 2: one batched spot-price snapshot for every underlying, to
    # center each ticker's strike window, instead of one wait per ticker.
    price_tickers = {t: app.ib.reqMktData(data[0], "", snapshot=True) for t, data in underlyings.items()}
    if price_tickers:
        await asyncio.sleep(5)
    spots = {}
    for ticker, pt in price_tickers.items():
        spots[ticker] = _safe_float(getattr(pt, "last", None)) or _safe_float(getattr(pt, "close", None))
        app.ib.cancelMktData(underlyings[ticker][0])

    # Build every ticker's spot-centered contract list, qualify them all,
    # and keep a flat (ticker, contract) list for the batched streaming wait.
    attempted_by_ticker, flat_contracts = {}, []
    for ticker, (underlying, chain, expiries, strikes_per_side) in underlyings.items():
        option_contracts = _spot_centered_contracts(ticker, (chain, expiries, strikes_per_side), spots.get(ticker))
        attempted_by_ticker[ticker] = len(option_contracts)
        try:
            qualified_options = await app.ib.qualifyContractsAsync(*option_contracts)
        except Exception as exc:
            print(f"option-chain: {ticker} contract qualification failed: {exc!r}")
            continue
        for c in qualified_options:
            if c.conId:
                flat_contracts.append((ticker, c))

    # Phase 3: one batched streaming market-data wait for every contract in
    # the whole universe (genericTickList "100,101,106": option volume
    # (tick 29/30) and open interest (tick 27/28) -- see IB's tick-type
    # reference). NOT snapshot=True (confirmed live: IB error 321,
    # "Snapshot market data subscription is not applicable to generic
    # ticks") -- has to be a brief streaming subscription, explicitly
    # cancelled once read below. Works fine on delayed data (no live OPRA
    # subscription needed, confirmed live: marketDataType=3 still
    # populated callOpenInterest/modelGreeks).
    tickers_live = [app.ib.reqMktData(c, "100,101,106", snapshot=False) for _, c in flat_contracts]
    if tickers_live:
        if log_fn:
            log_fn(f"Streaming option data for {len(flat_contracts)} contracts across {len(underlyings)} tickers...")
        await asyncio.sleep(15)  # streamed ticks resolve async; give them a beat to fill in

    by_ticker, snapshotted_by_ticker = {}, {}
    for (ticker, c), t in zip(flat_contracts, tickers_live):
        volume = _safe_float(getattr(t, "volume", None))
        # Confirmed live: open interest is callOpenInterest/putOpenInterest on
        # the Ticker, picked by this contract's own right -- there's no single
        # "openInterest" field for options (that one's futures-only).
        open_interest = _safe_float(getattr(t, "callOpenInterest" if c.right == "C" else "putOpenInterest", None))
        # Confirmed live: the top-level impliedVolatility tick stays nan; the
        # real number comes back under modelGreeks.impliedVol instead.
        model_greeks = getattr(t, "modelGreeks", None)
        implied_vol = _safe_float(getattr(model_greeks, "impliedVol", None)) if model_greeks else None
        app.ib.cancelMktData(c)
        if volume is None and open_interest is None and implied_vol is None:
            continue
        snapshotted_by_ticker[ticker] = snapshotted_by_ticker.get(ticker, 0) + 1
        by_ticker.setdefault(ticker, []).append({
            "expiry": c.lastTradeDateOrContractMonth,
            "strike": c.strike,
            "right": c.right,
            "volume": volume,
            "openInterest": open_interest,
            "impliedVol": implied_vol,
        })

    attempted_total = sum(attempted_by_ticker.values())
    snapshotted_total = sum(snapshotted_by_ticker.values())
    try:
        with open(OPTION_CHAIN_ACTIVITY_FILE) as f:
            store = json.load(f)
    except FileNotFoundError:
        store = {}
    store[today] = {
        "tickers": by_ticker,
        "coverage": {
            "universe": len(tickers),
            "tickersWithData": len(by_ticker),
            "contractsAttempted": attempted_total,
            "contractsSnapshotted": snapshotted_total,
        },
    }
    with open(OPTION_CHAIN_ACTIVITY_FILE, "w") as f:
        json.dump(store, f)
    msg = (f"option-chain: {len(by_ticker)}/{len(tickers)} tickers, "
           f"{snapshotted_total}/{attempted_total} contracts snapshotted -- wrote {OPTION_CHAIN_ACTIVITY_FILE}")
    print(msg)
    if log_fn:
        log_fn(msg)
    return store[today]["coverage"]

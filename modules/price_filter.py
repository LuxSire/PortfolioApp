"""price_filter.py -- deactivate tickers trading below a minimum price --
explicit instruction: a sub-$5 name is penny-stock territory (wide
spreads, exchange-delisting risk, data quality problems across every
provider this project uses), so it must leave the universe the same way
an acquisition target does.

Deactivation = "active": 0 in symbols.json plus an "inactiveReason"
carrying the price and date, same convention modules/acquisitions.py
uses. Never re-activates anything on its own: if a ticker's price
recovers above the threshold, set "active" back to 1 by hand.

Reads data/yfinance/raw_data.json directly (currentPrice or
regularMarketPrice -- the SAME two fields modules.derive.build_screen_row
falls back through for screen_data.csv's own "price" column) rather than
screen_data.csv, so this can run BEFORE build_screen_rows() in recalc(),
exactly where deactivate_acquisition_targets() already runs -- a ticker
dropped here never even enters screen_data.csv for this run, instead of
being built once more and filtered out downstream.
"""

import json
import os
from datetime import date

SYMBOLS_FILE = "symbols.json"
RAW_DATA_FILE = os.path.join("data", "yfinance", "raw_data.json")

MIN_PRICE = 5.0


def deactivate_low_price_tickers(threshold=MIN_PRICE, dry_run=False):
    """Sets active=0 for every active ticker whose raw_data.json price is
    below `threshold`. Returns the newly deactivated {ticker: price}."""
    try:
        with open(RAW_DATA_FILE) as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"price_filter: skipped ({exc!r})")
        return {}
    with open(SYMBOLS_FILE) as f:
        symbols = json.load(f)
    today = date.today().isoformat()
    newly = {}
    for s in symbols:
        t = (s.get("symbol") or "").strip().upper()
        if s.get("active") != 1:
            continue
        info = raw.get(t) or {}
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        if price is None or price >= threshold:
            continue
        newly[t] = price
        if not dry_run:
            s["active"] = 0
            s["inactiveReason"] = f"price {today}: ${price:.2f} below ${threshold:.2f} minimum"
    for t, price in newly.items():
        print(f"price_filter: {'would deactivate' if dry_run else 'deactivated'} {t} -- ${price:.2f}")
    if newly and not dry_run:
        with open(SYMBOLS_FILE, "w") as f:
            json.dump(symbols, f, indent=2)
            f.write("\n")
    return newly

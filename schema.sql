-- luxsire database schema.
-- Run as: psql -d luxsire -f schema.sql  (create the database first if it
-- doesn't exist yet: createdb luxsire)

CREATE TABLE IF NOT EXISTS assets (
    symbol TEXT PRIMARY KEY,
    data   JSONB NOT NULL
);

-- One row per (symbol, provider, date) daily bar. `ohlcv` holds whatever
-- that provider actually has for the day as a single JSON payload --
-- IB's is a full {open, high, low, close, volume}; yfinance's own daily
-- series (price_history.json) is close-only, {close} -- rather than a
-- fixed set of nullable OHLCV columns that would be mostly empty for one
-- provider or the other. `provider` is e.g. 'ib' or 'yfinance'.
CREATE TABLE IF NOT EXISTS prices_daily (
    symbol   TEXT NOT NULL,
    provider TEXT NOT NULL,
    date     DATE NOT NULL,
    ohlcv    JSONB NOT NULL,
    PRIMARY KEY (symbol, provider, date)
);

-- Same shape as prices_daily, its own table (explicit instruction) since
-- it's a different grain (intraday bars, TIMESTAMP not DATE) -- IB only
-- today (price_history_hourly.json), but `provider` is kept for symmetry/
-- future sources rather than hardcoding a single-provider assumption.
CREATE TABLE IF NOT EXISTS prices_hourly (
    symbol   TEXT NOT NULL,
    provider TEXT NOT NULL,
    ts       TIMESTAMP NOT NULL,
    ohlcv    JSONB NOT NULL,
    PRIMARY KEY (symbol, provider, ts)
);

-- One row per (date, symbol) from each archived weekly data/output/history/
-- sorted_screen <date>.csv snapshot -- `data` is that ticker's whole row
-- (score, rating, sector, every scored factor) as JSON, not a fixed
-- column per field: new scored factors get added periodically (twice this
-- session alone), and a JSONB blob means that never needs an ALTER TABLE.
CREATE TABLE IF NOT EXISTS sorted_screen_history (
    date   DATE NOT NULL,
    symbol TEXT NOT NULL,
    data   JSONB NOT NULL,
    PRIMARY KEY (date, symbol)
);

-- Same shape, one row per (date, symbol) from each archived weekly
-- data/output/history/recommendations <date>.json snapshot's own
-- `candidates` array -- `data` is that candidate's whole entry.
CREATE TABLE IF NOT EXISTS recommendations_history (
    date   DATE NOT NULL,
    symbol TEXT NOT NULL,
    data   JSONB NOT NULL,
    PRIMARY KEY (date, symbol)
);

-- One row per (date, symbol, model) from data/output/backtest.json's own
-- per-week ticker breakdown -- `model` is 'actual' (week.tickers, the
-- archived model's real rating that week) or 'current' (week.currentModel.
-- tickers, today's scoring.py rescored over that same week's data) --
-- kept as its own dimension rather than two JSON columns on one row,
-- since actual/current can genuinely disagree and querying "where did
-- they disagree" is a self-join on one consistent shape this way. `data`
-- is that ticker's own record (rating, group, blockedBy, sector, return,
-- pct).
CREATE TABLE IF NOT EXISTS backtest_history (
    date   DATE NOT NULL,
    symbol TEXT NOT NULL,
    model  TEXT NOT NULL,
    data   JSONB NOT NULL,
    PRIMARY KEY (date, symbol, model)
);

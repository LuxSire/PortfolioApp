"""portfolio_optimizer.py — Sharpe-maximising long/short portfolio selector.

OVERVIEW
--------
Selects a 30-long + 30-short equity portfolio from the universe of rated
candidates, maximising the portfolio Sharpe ratio while explicitly penalising
sector concentration. The optimizer runs fully in Python (no network calls)
and writes data/output/target_portfolio.json, which TargetView.tsx simply
loads and displays.

INPUTS (both must be fresh before running this module)
------------------------------------------------------
  data/output/recommendations.json   ratings, screener scores, analyst data
  data/output/simulations.json       confidence-weighted EPS-DCF forecast
                                     returns, beta, sector, simulation
                                     probabilities

ALGORITHM
---------
1. PRE-FILTER
   Longs  : Strong Buy  AND simReturn > 0
   Shorts : Strong Sell OR Sell  (Sell added so the short pool is
            deep enough to satisfy the net sector/industry limits, step 4b; the
            rating-strength signal below still ranks Strong Sell first)
            No simReturn gate on shorts -- removed, explicit instruction
            2026-11-09 (it shouldn't be there; the long side keeps its own).
   (simReturn = modules/simulations.py's risk-premium-haircut simulated-
   path price-vs-current return -- the same signal scoring.forecast_return_
   rank and RecommendationsView's own long/short gate use. Replaced
   forecastReturn, the confidence-shrunk point estimate, here too.)

2. COMPOSITE CANDIDATE SCORE  (4 equally-weighted rank-percentile signals)
   For each candidate compute a quality score independent of correlation:
     a. Individual Sharpe  = (positionReturn − rf) / vol
     b. Screener rank      = − scorePercentile  (lower pct = better screener rank)
     c. Rating strength    = Strong Buy/Sell → 1.0, Buy/Sell → 0.5  (already
                             filtered to rated candidates; this promotes conviction)
     d. Short interest     = shortInterest for a long, −shortInterest for a short
                             -- high short interest favors a long (squeeze/contrarian
                             upside against an already-crowded short) and penalizes a
                             short (piling onto a crowded trade is squeeze risk, not
                             thesis confirmation)
   Each signal is rank-percentile-normalised within the pool (0=worst, 1=best),
   then the four percentiles are averaged.

   Pre-screen: keep top CANDIDATE_POOL (default 160) per side by composite
   score before entering the optimiser.

3. COVARIANCE MATRIX  (factor model — no historical return data required)
   Total vol    : σ_i = clamp(|β_i|, 0.75, 2.0) × MARKET_VOL  → [15%, 40%]
   Market covar : cov_market(i,j) = β_i × β_j × MARKET_VOL²  (using clamped β)
   Sector floor : if sector_i == sector_j:
                      corr(i,j) = max(market_corr(i,j), SECTOR_CORR)
   Final covar  : cov(i,j) = corr(i,j) × σ_i × σ_j

   SECTOR_CORR = 0.65 ensures that two stocks in the same sector are treated
   as at least 65 % correlated, strongly discouraging cluster selection
   (4 semiconductors or 5 REITs in the same leg).

4. GREEDY MAX-SHARPE SELECTION
   Forward-selection: at each step add the candidate whose inclusion most
   increases the equal-weight portfolio Sharpe (expected return / portfolio
   vol). Runs in O(POOL × N²) — ≈ 400 000 evaluations for pool=160, N=50;
   completes in well under a second. The 2nd/3rd-best candidate
   evaluated at that same step (i.e. what would have been added instead,
   had the winner not been available — typically a correlated name from
   the same sector, crowded out by SECTOR_CORR) is kept as that position's
   "alternates" for the frontend.

4b. NET SECTOR / INDUSTRY LIMITS (same limits as the trading robot's new entries)
   The two legs are optimised independently, so afterwards no broad sector group
   may exceed +/-SECTOR_NET_LIMIT (5 %) in NET weight (long legs positive, short legs
   negative, each leg 100 % gross). Industry is ASYMMETRIC (explicit instruction,
   2026-10-15): +/-INDUSTRY_NET_LIMIT (5 %) on the long side, +/-INDUSTRY_NET_LIMIT_SHORT
   (3 %, tighter) on the short side -- a cluster of correlated shorts in one industry
   is capped more strictly than the same concentration on the long side.
   _enforce_net_limits repeatedly applies the swap -- one held name out, the best
   unselected candidate of the same side in -- that cuts the total excess most
   (smallest composite-score loss on ties) until both limits hold or no swap helps;
   anything left is reported in stats.netLimits.violations (thin pools: the short
   pool is often only ~30-35 names). Swapped-in names carry netLimitSwap = true.

5. PORTFOLIO STATS
   Equal-weight 1/50 per position within each leg (each leg 100% gross,
   200% gross total, dollar-neutral). Combined portfolio stats use the
   full 100-position covariance matrix (long-short correlation included):
     portReturn = meanLong + mean(−shortReturn)   (1.0 weight per leg)
     portVol    = sqrt(w^T Σ w)  where Σ is the 100×100 covariance matrix
     Sharpe     = (portReturn − rf) / portVol
     Sortino    ≈ Sharpe × √2  (half-normal downside vol approximation)

CONSTANTS
---------
  MARKET_VOL   = 0.20   S&P 500 annualised vol proxy
  RF           = 0.0    no risk-free rate (explicit instruction: the book holds a
                        treasury / cash-equivalent allocation, so Sharpe/Sortino are
                        plain return / risk); kept as a constant so the formulas keep their shape
  SECTOR_CORR  = 0.65   same-sector correlation floor
  CANDIDATE_POOL = 160  pre-screen pool size per side
  POSITIONS    = 50     final positions selected per side
  IDIO_VOL     = 0.25   idiosyncratic-vol fallback ONLY for a candidate
                        simulations.py has no simReturnVol for -- every
                        other candidate uses its own Monte Carlo return-
                        path dispersion instead (see _make_candidate /
                        _build_cov's own docstrings)
  SHRINKAGE    = 0.10   toward-diagonal shrinkage applied to sample covariance
  MIN_HIST_BARS = 20    minimum daily bars required to use a ticker's history
  HIST_WINDOW  = 60     use last N daily bars per ticker
  ANNUALIZE    = 252    trading days per year
"""

import csv
import json
import math
import os
import datetime

import numpy as np

from modules.sector_groups import sector_weights
from modules.scoring import is_biotech_sector, is_growth_cohort

# ── constants ────────────────────────────────────────────────────────────────
MARKET_VOL = 0.20
RF = 0.0  # no risk-free rate -- see the module docstring
BETA_FLOOR = 0.75   # clamp low-beta stocks: prevents artificial Sharpe inflation
BETA_CAP   = 2.0    # clamp high-beta stocks: prevents extreme vol estimates
# vol(i) = clamp(|beta_i|, BETA_FLOOR, BETA_CAP) × MARKET_VOL  → range [15%, 40%]
SECTOR_CORR = 0.65     # same-sector correlation floor (anti-concentration)
# Net concentration limits -- the SAME limits the trading robot applies to new entries
# (ib_server.py ENTRY_SECTOR_NET_LIMIT / ENTRY_INDUSTRY_NET_LIMIT_LONG/_SHORT,
# backtest.py): the net weight (long legs positive, short legs negative, each leg 100%
# gross) of one broad sector group may not exceed +/-5%. Industry is ASYMMETRIC
# (explicit instruction, 2026-10-15): +/-5% on the long side, +/-3% (tighter) on the
# short side -- a cluster of correlated shorts in one industry is capped more
# strictly than the same concentration on the long side.
SECTOR_NET_LIMIT = 0.05
INDUSTRY_NET_LIMIT = 0.05        # long side
INDUSTRY_NET_LIMIT_SHORT = 0.03  # short side
# Growth cohort (scoring.is_growth_cohort: trailing revenueGrowth > 20% AND
# negative current EV/EBITDA) gets the SAME net-weight treatment as a
# sector group -- explicit instruction, 2026-12-12: unlike a real sector,
# nothing previously capped how much of the book could pile into Growth
# names at once (exclude_growth_cohort only gave an all-or-nothing switch,
# not a concentration limit), even though it cuts across many different
# sectors and so wasn't caught by SECTOR_NET_LIMIT either. Same
# symmetric +/-5% limit as SECTOR_NET_LIMIT, not industry's asymmetric
# split -- Growth isn't inherently riskier shorted than longed the way a
# crowded-industry short is.
GROWTH_NET_LIMIT = 0.05
_NET_EPS = 1e-9
_MAX_REPAIR_STEPS = 400
CANDIDATE_POOL = 160   # top N pre-screened per side before the greedy pass
POSITIONS = 30         # final portfolio size per side
IDIO_VOL = 0.25        # idiosyncratic vol added to diagonal in CAPM fallback
SHRINKAGE = 0.10       # toward-diagonal shrinkage applied to sample covariance
MIN_HIST_BARS = 20     # minimum daily bars required to use historical returns
HIST_WINDOW = 60       # use last N daily bars per ticker
ANNUALIZE = 252        # trading days per year

_HIST_IB_FILE = os.path.join("data", "IB", "price_history_daily_3mo.json")
_HIST_YF_FILE = os.path.join("data", "yfinance", "price_history.json")

# Hard ST-MSI gate on the Long/Short pools, matching
# RecommendationsView.tsx's own MEAN_REVERSION_* thresholds ("mr" here,
# raw [0, 100]). The Trend ("mom") gate was REMOVED everywhere --
# explicit instruction (2026-10-01): its effect on 2-5 day forward returns isn't established. Missing mr does NOT exclude a candidate. Keep in sync with
# RecommendationsView.tsx and ib_server.py by hand.
DAILY_MOVE_GATE_SD = 1.0
MEAN_REVERSION_OVERBOUGHT = 80
MEAN_REVERSION_OVERSOLD = 20

# Blocks a NEW entry (either side) with earnings due within this many
# calendar days -- explicit instruction after BBW (-23% Strong Buy) and
# CRWD (-13.8% Strong Sell) both turned out to be clean earnings-day gaps
# with no visible pre-earnings setup: neither the momentum/mean-reversion
# gates nor a price-run-up check could have caught either one, so the only
# generalizable defense is not holding a binary event at all. Matches
# RecommendationsView.tsx's/ib_server.py's own EARNINGS_BLOCK_DAYS/
# EARNINGS_BLOCK_DAYS_BACK.
#
# EARNINGS_BLOCK_DAYS_BACK added, explicit instruction 2026-11-12 (CDNL:
# -60% the session after reporting, while the cached screen row -- not
# yet refreshed past the report -- still showed pre-earnings fundamentals
# and a Strong Buy): earningsTimestampStart is yfinance's NEXT scheduled
# report date, which only advances once the provider refreshes it, so for
# a window after the report actually happens but before that refresh,
# the field reads as a date now in the PAST (days_away < 0) rather than
# disappearing -- exactly the gap this backward check closes. 5/2 days --
# explicit instruction, narrowed from the old forward-only 7 ("exclude all
# the stocks reporting during the week in object").
EARNINGS_BLOCK_DAYS = 5
EARNINGS_BLOCK_DAYS_BACK = 2


def _earnings_blocks_entry(earnings_ts):
    if earnings_ts is None:
        return False
    days_away = (earnings_ts - datetime.datetime.now(datetime.timezone.utc).timestamp()) / 86400.0
    return -EARNINGS_BLOCK_DAYS_BACK <= days_away <= EARNINGS_BLOCK_DAYS


# Reliable-beater-into-earnings guard, short side only -- same rule as
# modules/backtest.py's _reliable_beater_blocks / ib_server.py's
# _rec_reliable_beater_blocks / RecommendationsView.tsx's
# reliableBeaterBlocksEntry. Explicit instruction, 2026-10-29, after this
# week's worst short losers (VSAT, TXG, AEHR, AOSL, MRCY, PTCT among
# others) mostly shared a strong earnings-beat track record with a report
# due soon -- a binary risk gate, not a score nudge, since a strong
# bearish signal elsewhere can (and did) drown out a small weight penalty.
RELIABLE_BEATER_SURPRISE_MIN = 0.05
RELIABLE_BEATER_WINDOW_BDAYS = 10


def _reliable_beater_blocks_entry(earnings_surprise_avg, earnings_ts):
    if earnings_surprise_avg is None or earnings_ts is None or earnings_surprise_avg <= RELIABLE_BEATER_SURPRISE_MIN:
        return False
    days_away = (earnings_ts - datetime.datetime.now(datetime.timezone.utc).timestamp()) / 86400.0
    # ~10 business days ~= 14 calendar days (same calendar approximation
    # EARNINGS_BLOCK_DAYS' own 7 uses for "the week in object").
    return 0 <= days_away <= RELIABLE_BEATER_WINDOW_BDAYS * 7 / 5

# The crowded-short hard gate (a name already shorted by more than 10% of
# float excluded from the Short pool) was removed -- backtesting showed it
# was consistently counterproductive, the excluded names would have made
# good shorts in both measured weeks. shortInterest still feeds the
# composite score below (a squeeze-risk/contrarian signal, penalizing a
# crowded short's rank rather than excluding it outright).

# Longs: Strong Buy only. Shorts: Strong Sell AND Sell (explicit instruction): the
# Strong Sell pool alone was only ~34 names for 30 slots, too thin to satisfy the net
# sector/industry limits, so Sell is let in too. Rating strength (signal c below)
# scores Strong Sell 1.0 and Sell 0.5, so Strong Sells still rank ahead of Sells.
LONG_RATINGS = {"Strong Buy"}
SHORT_RATINGS = {"Strong Sell", "Sell"}


# ── helpers ──────────────────────────────────────────────────────────────────

def _rank_percentile(values):
    """Rank-normalise a list of floats to [0, 1]. None → 0 (worst)."""
    vals = [v if v is not None else -math.inf for v in values]
    n = len(vals)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: vals[i])
    result = [0.0] * n
    for rank, idx in enumerate(order):
        result[idx] = rank / max(n - 1, 1)
    return result


def _rank_to_100(values):
    """Rank-rescale a list to [-100, 100]. Replicates screenerFactors.js rankTo100.
    Ties receive the average rank. None values stay None."""
    n = len(values)
    valid = [(v, i) for i, v in enumerate(values) if v is not None]
    valid.sort(key=lambda x: x[0])
    m = len(valid)
    result = [None] * n
    i = 0
    while i < m:
        j = i
        while j + 1 < m and valid[j + 1][0] == valid[i][0]:
            j += 1
        avg_rank = (i + j) / 2
        scaled = (avg_rank / (m - 1)) * 200 - 100 if m > 1 else 0.0
        for k in range(i, j + 1):
            result[valid[k][1]] = round(scaled, 4)
        i = j + 1
    return result


def _avg_news_sentiment(articles):
    """Replicate screenerFactors.js avgNewsSentiment.
    Returns avg_score − 3 (centered: 3 = neutral → 0), or None."""
    if not articles:
        return None
    scores = [s for s in articles.values() if s != 3]
    if not scores:
        return None
    return sum(scores) / len(scores) - 3.0


def _avg_insider_score(filings):
    """Replicate screenerFactors.js avgInsiderScore.
    Returns (buys−sells)/(buys+sells) × 100, or None."""
    if not filings:
        return None
    buys = sells = 0
    for filing in filings:
        for tx in filing.get("transactions", []):
            code = tx.get("code")
            if code == "P":
                buys += 1
            elif code == "S":
                sells += 1
    total = buys + sells
    return round((buys - sells) / total * 100, 4) if total else None


_SCREENER_CSV   = os.path.join("data", "output", "sorted_screen.csv")
_SOCIAL_SENT    = os.path.join("data", "social_sentiment.json")
_NEWS_SENT      = os.path.join("data", "output", "news_sentiment.json")
_INST_HOLDINGS  = os.path.join("data", "sec", "13f", "institutional_holdings.json")
_INSIDER_TXNS   = os.path.join("data", "sec", "form4", "insider_transactions.json")


def _load_screener_signals():
    """Load MSI/ST-MSI/Sentiment/News/InstChange/Insiders for every screened ticker.

    * mom / mr   — raw [0, 100] momentum / mean-reversion index (no rescaling).
    * sent / newsSent / instChange — rank-rescaled to [-100, 100] against the
      full screener population, exactly as ScreenerView.tsx does on the frontend.
    * insiders — raw (buys−sells)/(buys+sells) × 100, bounded [-100, 100].

    Returns {ticker: {mom, mr, sent, newsSent, instChange, insiders}} or {}.
    """
    # ── 1. Load raw values from each source ──────────────────────────────────
    screen_mom: dict[str, float | None] = {}
    screen_mr:  dict[str, float | None] = {}
    screen_earn: dict[str, float | None] = {}
    screen_move_z: dict[str, float | None] = {}
    screen_growth: dict[str, tuple[float | None, float | None]] = {}
    screen_ev_ebitda: dict[str, float | None] = {}
    screen_trend: dict[str, float | None] = {}
    screen_trend_r10: dict[str, float | None] = {}
    screen_surprise: dict[str, float | None] = {}
    if os.path.exists(_SCREENER_CSV):
        with open(_SCREENER_CSV, newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                t = row.get("ticker", "").strip()
                if not t:
                    continue
                def _fn(k):
                    try: return float(row[k]) if row.get(k) not in (None, "", "nan") else None
                    except (ValueError, KeyError): return None
                screen_mom[t] = _fn("momentum")
                screen_mr[t]  = _fn("meanReversion")
                screen_earn[t] = _fn("earningsTimestampStart")
                screen_move_z[t] = _fn("dailyMoveZ")
                screen_growth[t] = (_fn("revenueGrowth"), _fn("eulerRevGrowth1y"))
                screen_ev_ebitda[t] = _fn("enterpriseToEbitda")
                screen_trend[t] = _fn("trend")
                screen_trend_r10[t] = _fn("trendR10")
                screen_surprise[t] = _fn("earningsSurpriseAvg")
    tickers = list(screen_mom.keys())

    social: dict[str, float | None] = {}
    if os.path.exists(_SOCIAL_SENT):
        with open(_SOCIAL_SENT) as f:
            ss = json.load(f)
        for t, v in ss.items():
            s = v.get("score")
            social[t] = (s * 100 - 50) if s is not None else None  # [0,1]→[-50,+50]

    news_raw: dict[str, float | None] = {}
    if os.path.exists(_NEWS_SENT):
        with open(_NEWS_SENT) as f:
            ns = json.load(f)
        for t, articles in ns.items():
            news_raw[t] = _avg_news_sentiment(articles)

    inst_raw: dict[str, float | None] = {}
    if os.path.exists(_INST_HOLDINGS):
        with open(_INST_HOLDINGS) as f:
            ih = json.load(f)
        for t, v in ih.items():
            inst_raw[t] = v.get("pctShareChangeQoQ")

    insider_scores: dict[str, float | None] = {}
    if os.path.exists(_INSIDER_TXNS):
        with open(_INSIDER_TXNS) as f:
            it = json.load(f)
        for t, filings in it.items():
            insider_scores[t] = _avg_insider_score(filings)

    # ── 2. Rank-rescale sent/newsSent/instChange across screener population ──
    sent_vals   = [social.get(t)   for t in tickers]
    news_vals   = [news_raw.get(t) for t in tickers]
    inst_vals   = [inst_raw.get(t) for t in tickers]
    sent_scaled   = _rank_to_100(sent_vals)
    news_scaled   = _rank_to_100(news_vals)
    inst_scaled   = _rank_to_100(inst_vals)

    # ── 3. Build per-ticker dict ──────────────────────────────────────────────
    signals: dict[str, dict] = {}
    for i, t in enumerate(tickers):
        signals[t] = {
            "mom":        screen_mom.get(t),
            "mr":         screen_mr.get(t),
            "earningsTs": screen_earn.get(t),
            "dailyMoveZ": screen_move_z.get(t),
            "trend": screen_trend.get(t),
            "trendR10": screen_trend_r10.get(t),
            "earningsSurpriseAvg": screen_surprise.get(t),
            "revenueGrowth": screen_growth.get(t, (None, None))[0],
            "eulerRevGrowth1y": screen_growth.get(t, (None, None))[1],
            "enterpriseToEbitda": screen_ev_ebitda.get(t),
            "sent":       sent_scaled[i],
            "newsSent":   news_scaled[i],
            "instChange": inst_scaled[i],
            "insiders":   insider_scores.get(t),
        }
    return signals


def _composite_score(candidates, side):
    """Compute composite quality score for each candidate (list of dicts).

    Four equally-weighted rank-percentile signals:
      a. Individual Sharpe  — risk-adjusted forecast return
      b. Screener rank      — scorePercentile (lower = better for longs)
      c. Rating strength    — Strong Buy/Sell = 1.0, Buy/Sell = 0.5
      d. Short interest     — favors high short interest for a long
         (squeeze/contrarian upside against an already-crowded short)
         and penalizes it for a short (piling onto a crowded trade is
         squeeze risk, not confirmation of the thesis)
    """
    # Signal a: individual Sharpe
    sharpe_pct = _rank_percentile([c["indivSharpe"] for c in candidates])

    # Signal b: screener rank (lower percentile = better for longs)
    if side == "Long":
        screen_raw = [-(c["scorePercentile"] or 100) for c in candidates]
    else:
        screen_raw = [(c["scorePercentile"] or 0) for c in candidates]
    screen_pct = _rank_percentile(screen_raw)

    # Signal c: rating strength — Strong Buy/Sell scores higher than Buy/Sell
    strong = {"Strong Buy", "Strong Sell"}
    rating_raw = [1.0 if c.get("rating") in strong else 0.5 for c in candidates]
    rating_pct = _rank_percentile(rating_raw)

    # Signal d: short interest — high short interest ranks BEST for a long
    # (raw = shortInterest itself) and WORST for a short (raw =
    # -shortInterest, so low short interest ranks best instead). Missing
    # data ranks worst on either side via _rank_percentile's own None
    # handling, same "no data, ranks worst" convention scorePercentile's
    # own missing-value default above already follows.
    if side == "Long":
        short_int_raw = [c.get("shortInterest") for c in candidates]
    else:
        short_int_raw = [-c["shortInterest"] if c.get("shortInterest") is not None else None for c in candidates]
    short_int_pct = _rank_percentile(short_int_raw)

    scores = []
    for i in range(len(candidates)):
        scores.append((sharpe_pct[i] + screen_pct[i] + rating_pct[i] + short_int_pct[i]) / 4)
    return scores


# ── historical returns ───────────────────────────────────────────────────────

def _load_daily_returns():
    """Load the most recent HIST_WINDOW daily log-returns per ticker.

    Prefers IB 3-month daily bars (price_history_daily_3mo.json, ~62 bars)
    and falls back to yfinance weekly closes (price_history.json) for tickers
    not covered by IB. Returns {ticker: [log_return, ...]} for tickers with
    at least MIN_HIST_BARS observations.
    """
    try:
        with open(_HIST_IB_FILE) as f:
            ib = json.load(f)
    except FileNotFoundError:
        ib = {}
    try:
        with open(_HIST_YF_FILE) as f:
            yf = json.load(f)
    except FileNotFoundError:
        yf = {}

    # IB overrides yfinance for tickers present in both
    merged = {**yf, **ib}
    result = {}
    for ticker, bars in merged.items():
        closes = [b["close"] for b in bars[-HIST_WINDOW:] if b.get("close") is not None]
        if len(closes) < MIN_HIST_BARS:
            continue
        result[ticker] = [math.log(closes[i] / closes[i - 1])
                          for i in range(1, len(closes))]
    return result


# ── covariance ────────────────────────────────────────────────────────────────

def _build_cov(pool, hist_returns=None):
    """Build annualised covariance matrix.

    When hist_returns is provided and covers ≥ 50 % of the pool, uses the
    sample covariance of daily log-returns (ANNUALIZE × sample cov) with
    toward-diagonal shrinkage (SHRINKAGE) for numerical stability.  A small
    positive ridge is added if any eigenvalue is non-positive.

    Tickers without history are handled by CAPM cross-covariance:
      cov_ij = beta_i × beta_j × MARKET_VOL²
    and CAPM + idiosyncratic variance on the diagonal:
      cov_ii = (beta_i × MARKET_VOL)² + idioVol_i²
    where idioVol_i is THIS ticker's own modules.simulations Monte Carlo
    return-path dispersion (simReturnVol, see _make_candidate's own
    comment) when available, falling back to the flat IDIO_VOL constant
    only for a candidate simulations.py couldn't compute one for -- a
    name the simulation itself is uncertain about (wide EPS/PE spread,
    thin analyst coverage) gets a wider diagonal here too, rather than
    every name sharing one generic idiosyncratic-vol assumption.

    Same-sector correlation floor (SECTOR_CORR) is applied for all off-
    diagonal pairs when no history is used for that pair.
    """
    n = len(pool)
    tickers = [c["ticker"] for c in pool]
    betas = np.array([c["beta"] for c in pool])   # already clamped
    idio_vols = np.array([c.get("idioVol") or IDIO_VOL for c in pool])
    sectors = [c.get("sector") or "" for c in pool]

    available = {t: hist_returns[t] for t in tickers
                 if hist_returns and t in hist_returns}
    coverage = len(available) / n

    if coverage >= 0.5:
        # ── sample covariance path ───────────────────────────────────────────
        min_len = min(len(v) for v in available.values())
        ret_matrix = np.array([
            available[t][-min_len:] if t in available else [0.0] * min_len
            for t in tickers
        ])
        cov = np.cov(ret_matrix, ddof=1) * ANNUALIZE

        # Replace rows/cols for tickers without history with CAPM estimates
        for i in range(n):
            if tickers[i] not in available:
                vi = betas[i] * MARKET_VOL
                cov[i, i] = vi ** 2 + idio_vols[i] ** 2
                for j in range(n):
                    if j != i:
                        c_ij = betas[i] * betas[j] * MARKET_VOL ** 2
                        if sectors[i] and sectors[i] == sectors[j]:
                            vj = math.sqrt(max(float(cov[j, j]), 1e-8))
                            c_ij = max(c_ij, SECTOR_CORR * vi * vj)
                        cov[i, j] = c_ij
                        cov[j, i] = c_ij

        # Toward-diagonal shrinkage
        diag = np.diag(np.diag(cov))
        cov = (1.0 - SHRINKAGE) * cov + SHRINKAGE * diag

        # Ridge to guarantee positive-definiteness
        min_eig = float(np.min(np.linalg.eigvalsh(cov)))
        if min_eig < 1e-8:
            cov += (-min_eig + 1e-6) * np.eye(n)

        return cov

    else:
        # ── CAPM + idiosyncratic fallback ────────────────────────────────────
        vols = betas * MARKET_VOL
        sys_cov = np.outer(betas, betas) * MARKET_VOL ** 2
        cov = sys_cov.copy()
        np.fill_diagonal(cov, vols ** 2 + idio_vols ** 2)

        total_vols = np.sqrt(np.diag(cov))
        for i in range(n):
            for j in range(i + 1, n):
                if sectors[i] and sectors[i] == sectors[j]:
                    floor = SECTOR_CORR * total_vols[i] * total_vols[j]
                    if cov[i, j] < floor:
                        cov[i, j] = floor
                        cov[j, i] = floor
        return cov


# ── local-search optimiser ────────────────────────────────────────────────────

def _portfolio_sharpe(cov, rets, idx):
    """Equal-weight portfolio Sharpe over the position indices in idx (a
    list or set) -- shared by _local_search_max_sharpe's initial score,
    its swap evaluation, and its post-convergence alternates pass, so all
    three use the exact same math."""
    idx = list(idx)
    m = len(idx)
    w = np.full(m, 1.0 / m)
    sub_rets = rets[idx]
    sub_cov = cov[np.ix_(idx, idx)]
    port_var = float(w @ sub_cov @ w)
    port_ret = float(w @ sub_rets)
    return (port_ret - RF) / math.sqrt(port_var) if port_var > 1e-12 else -math.inf


# Hard cap on local-search passes -- pure safety net, not expected to bind:
# each accepted swap strictly increases Sharpe (only a swap that improves
# on the current best is ever taken), and there are finitely many n_select-
# subsets of a pool this size, so the loop is mathematically guaranteed to
# terminate on its own; this just guards against a pathological floating-
# point oscillation at the convergence boundary rather than a real
# non-termination risk.
_LOCAL_SEARCH_MAX_PASSES = 50


def _local_search_max_sharpe(cov, position_returns, n_select):
    """Pairwise-exchange local search maximising equal-weight portfolio
    Sharpe -- explicit instruction, replacing an earlier forward-greedy
    version: start from the top n_select candidates by composite score
    (pool is already sorted that way by the caller, so this is just
    range(n_select)), then repeatedly swap a held position out for a
    benched one whenever it improves the WHOLE portfolio's Sharpe, until
    no swap improves it anymore.

    Each pass evaluates every (held, benched) pair -- up to n_select ×
    (n_total − n_select) swaps -- and applies only the single
    best-improving one before starting a new pass (explicit instruction:
    best-improvement per pass, not first-improvement), so the result
    doesn't depend on scan order the way first-improvement would.
    Fixes forward-greedy's real structural weakness: once greedy picked
    something, it could never reconsider that pick once more of the
    portfolio was built around it; this can undo an early pick once a
    later swap makes it look worse relative to the set it's now part of.

    Returns (selected indices, final Sharpe, alternates) where
    alternates[i] is the up-to-2 benched candidates that would have come
    closest to displacing selected[i] specifically, evaluated once at
    convergence (not during the swap search itself, which only tracks the
    single best swap each pass) -- the natural analog of forward-greedy's
    old "runner-up at the step this was picked" for an algorithm that
    doesn't select sequentially."""
    n_total = len(position_returns)
    rets = np.array(position_returns)
    selected = set(range(min(n_select, n_total)))
    bench = set(range(n_total)) - selected

    current_sharpe = _portfolio_sharpe(cov, rets, selected)
    for _ in range(_LOCAL_SEARCH_MAX_PASSES):
        best_swap = None
        best_sharpe = current_sharpe
        for out_idx in selected:
            trial_base = selected - {out_idx}
            for in_idx in bench:
                s = _portfolio_sharpe(cov, rets, trial_base | {in_idx})
                if s > best_sharpe:
                    best_sharpe = s
                    best_swap = (out_idx, in_idx)
        if best_swap is None:
            break
        out_idx, in_idx = best_swap
        selected.discard(out_idx)
        selected.add(in_idx)
        bench.discard(in_idx)
        bench.add(out_idx)
        current_sharpe = best_sharpe

    selected_list = sorted(selected)
    # Alternates: for each held position, which benched candidates would
    # have produced the highest Sharpe if swapped in for THAT specific
    # position (not the single best swap overall) -- "who almost took
    # your spot," evaluated fresh at the final, converged portfolio.
    alternates = []
    for out_idx in selected_list:
        trial_base = selected - {out_idx}
        trial_scores = sorted(
            ((_portfolio_sharpe(cov, rets, trial_base | {in_idx}), in_idx) for in_idx in bench),
            reverse=True,
        )
        alternates.append([k for _, k in trial_scores[:2]])

    return selected_list, current_sharpe, alternates


# ── net sector / industry limits ──────────────────────────────────────────────

def _net_by_group(longs, shorts):
    """({industry: net weight}, {sector group: net weight}, growth cohort net
    weight) -- each leg 100% gross equal-weight (+1/n per long, -1/m per
    short), the SAME definition the trading robot uses. `sector` on a
    candidate is the industry name; get_sector_group maps it to the broad
    sector. Growth (is_growth_cohort) is a single float, not a dict keyed
    by name like industry/sector -- it's one cohort, not a group of many,
    same "its own thing, not one more sector" treatment sectorRows/
    availableSectors give it on BacktestingView.tsx."""
    ind, sec = {}, {}
    growth = 0.0
    for leg, sgn in ((longs, 1.0), (shorts, -1.0)):
        if not leg:
            continue
        w = sgn / len(leg)
        for c in leg:
            name = c.get("sector") or ""
            ind[name] = ind.get(name, 0.0) + w
            # A curated multi-industry split (sector_weights) contributes
            # fractionally to each group it straddles instead of being
            # assigned wholly to one -- see backtest.py's own matching
            # comment on _entry_rule_overlay's sector_net.
            for grp, grp_w in sector_weights(c).items():
                sec[grp] = sec.get(grp, 0.0) + w * grp_w
            if is_growth_cohort(c):
                growth += w
    return ind, sec, growth


_STYLES = None


def _style_tilt(longs, shorts):
    """Defensive vs Growth tilt of the two equal-weight legs (modules/styles.py)."""
    global _STYLES
    from modules.styles import leg_tilt, load_ticker_styles
    if _STYLES is None:
        _STYLES = load_ticker_styles()
    return leg_tilt([c.get("ticker") for c in longs], [c.get("ticker") for c in shorts], _STYLES)


def _industry_limit(v):
    """The long-side limit for a net-long industry (v >= 0), the tighter short-side
    limit for a net-short one -- see INDUSTRY_NET_LIMIT/_SHORT's own comment."""
    return INDUSTRY_NET_LIMIT if v >= 0 else INDUSTRY_NET_LIMIT_SHORT


def _net_excess(longs, shorts):
    """Total amount by which any industry / sector group's |net weight| exceeds its
    limit (industry's own limit is asymmetric, see _industry_limit), the Growth
    cohort's own net weight beyond GROWTH_NET_LIMIT, plus the Defensive vs Growth
    STYLE tilt beyond STYLE_TILT_LIMIT (0 when the portfolio respects every limit).
    Growth cohort and Defensive/Growth STYLE tilt are two different things despite
    the shared word -- cohort is scoring.is_growth_cohort (fundamentals: high
    revenue growth, negative EV/EBITDA), style is modules.styles' own momentum/
    valuation-driven classification; a name can be one, the other, both, or
    neither."""
    from modules.styles import STYLE_TILT_LIMIT
    ind, sec, growth = _net_by_group(longs, shorts)
    return (
        sum(max(0.0, abs(v) - _industry_limit(v) - _NET_EPS) for v in ind.values())
        + sum(max(0.0, abs(v) - SECTOR_NET_LIMIT - _NET_EPS) for v in sec.values())
        + max(0.0, abs(growth) - GROWTH_NET_LIMIT - _NET_EPS)
        + max(0.0, abs(_style_tilt(longs, shorts)) - STYLE_TILT_LIMIT - _NET_EPS)
    )


def _enforce_net_limits(longs, shorts, long_pool, short_pool):
    """Repairs the two independently optimised legs so that no industry exceeds its
    (asymmetric -- see _industry_limit) limit and no sector group +/-SECTOR_NET_LIMIT
    in net weight. Repeatedly applies the single swap -- drop one held name, bring in the best
    unselected candidate of the SAME side from that side's pool -- that reduces the
    total excess most, breaking ties by the smallest loss of composite score. A
    swapped-in name has no alternates (it was not chosen by the Sharpe search).
    Returns (longs, shorts, remaining violations as [{level, name, net}]); the
    violations list is non-empty only when the pools are too thin to fix them."""
    sel = {"Long": list(longs), "Short": list(shorts)}
    bench = {
        "Long": [c for c in long_pool if c not in longs],
        "Short": [c for c in short_pool if c not in shorts],
    }
    swaps = 0
    for _ in range(_MAX_REPAIR_STEPS):
        cur = _net_excess(sel["Long"], sel["Short"])
        if cur <= _NET_EPS:
            break
        best = None
        for side in ("Long", "Short"):
            for out in sel[side]:
                rest = [c for c in sel[side] if c is not out]
                for inn in bench[side]:
                    trial = rest + [inn]
                    e = _net_excess(trial, sel["Short"]) if side == "Long" else _net_excess(sel["Long"], trial)
                    if e < cur - _NET_EPS:
                        key = (round(cur - e, 9), -max(0.0, out.get("compositeScore", 0) - inn.get("compositeScore", 0)))
                        if best is None or key > best[0]:
                            best = (key, side, out, inn)
        if best is None:
            break
        _, side, out, inn = best
        sel[side] = [c for c in sel[side] if c is not out] + [inn]
        bench[side] = [c for c in bench[side] if c is not inn] + [out]
        inn["alternates"] = []
        inn["netLimitSwap"] = True  # brought in to respect the net sector/industry limits
        swaps += 1
    ind, sec, growth = _net_by_group(sel["Long"], sel["Short"])
    violations = [{"level": "industry", "name": k, "net": round(v, 4)} for k, v in ind.items() if abs(v) > _industry_limit(v) + _NET_EPS]
    violations += [{"level": "sector", "name": k, "net": round(v, 4)} for k, v in sec.items() if abs(v) > SECTOR_NET_LIMIT + _NET_EPS]
    if abs(growth) > GROWTH_NET_LIMIT + _NET_EPS:
        violations.append({"level": "growth", "name": "Growth cohort", "net": round(growth, 4)})
    from modules.styles import STYLE_TILT_LIMIT
    tilt = _style_tilt(sel["Long"], sel["Short"])
    if abs(tilt) > STYLE_TILT_LIMIT + _NET_EPS:
        violations.append({"level": "style", "name": "growth - defensive", "net": round(tilt, 4)})
    return sel["Long"], sel["Short"], violations, swaps


# ── main entry point ──────────────────────────────────────────────────────────

def build_target_portfolio(rec_file, sim_file, exclude_groups=None, exclude_growth_cohort=False):
    """Read recommendations + simulations, run the optimiser, return result dict.

    exclude_groups: optional iterable of broad sector-group names (see
    modules.sector_groups.get_sector_group -- e.g. "Financial Services",
    "Healthcare") to drop from BOTH candidate pools before optimising, so
    the caller can build a variant portfolio that never touches those
    sectors. None (default) keeps the full universe.

    exclude_growth_cohort: when True, also drops any candidate that
    scoring.is_growth_cohort flags (trailing revenueGrowth > 20% AND
    negative EV/EBITDA -- the same cohort that gets scored on
    GROWTH_WEIGHTS instead of STANDARD_WEIGHTS). This is a fundamentals-
    driven cohort, not a sector, so it's a separate flag from
    exclude_groups rather than another sector-group name.

    Returns a dict ready to be JSON-serialised with keys:
      longs, shorts, longPool, shortPool, stats, generatedAt
    """
    exclude_groups = set(exclude_groups) if exclude_groups else set()
    with open(rec_file) as f:
        rec_data = json.load(f)
    with open(sim_file) as f:
        sim_list = json.load(f)

    rec_by_ticker = {c["ticker"]: c for c in rec_data.get("candidates", [])}
    sim_by_ticker = {r["ticker"]: r for r in sim_list
                     if "ticker" in r and not r.get("error")}

    hist_returns = _load_daily_returns()
    screener_signals = _load_screener_signals()

    def _make_candidate(ticker, side):
        rec = rec_by_ticker.get(ticker)
        sim = sim_by_ticker.get(ticker)
        if not rec or not sim:
            return None
        fr = sim.get("simReturn")
        if fr is None:
            return None
        beta_raw = sim.get("inputs", {}).get("beta")
        raw_beta = abs(beta_raw) if beta_raw is not None else 1.0
        beta = max(BETA_FLOOR, min(raw_beta, BETA_CAP))
        # simReturnVol -- modules.simulations' own Monte Carlo dispersion
        # (std of the simulated return paths, driven by THIS ticker's
        # epsVolatility + analyst-target/peer-P/E spread, confidence-
        # weighted -- see that module's own docstring) used in place of
        # the flat IDIO_VOL constant wherever available: a name the
        # simulation itself is uncertain about (wide EPS/PE spread, thin
        # analyst coverage) gets a wider vol here too, instead of every
        # name being assigned the same generic 25% idiosyncratic vol
        # regardless of how confident its own forecast actually is. See
        # _build_cov's own docstring for where this flows into the
        # covariance diagonal.
        try:
            sim_return_vol = float(sim.get("inputs", {}).get("simReturnVol"))
        except (TypeError, ValueError):
            sim_return_vol = None
        if sim_return_vol is not None and sim_return_vol > 0:
            idio_vol = sim_return_vol
        else:
            idio_vol = IDIO_VOL
        vol = math.sqrt((beta * MARKET_VOL) ** 2 + idio_vol ** 2)
        position_return = fr if side == "Long" else -fr
        indiv_sharpe = (position_return - RF) / vol
        prob_above = (sim.get("priceAtIndustryMultiple") or {}).get("probAboveCurrentPrice")
        # FINRA's fresher biweekly-settlement figure preferred over
        # yfinance's staler month-end one -- same preference order as
        # RecommendationsView.tsx's own effectiveShortPctOfFloat (see
        # recommendations.py's own shortPctOfFloatFinra comment).
        short_interest = rec.get("shortPctOfFloatFinra")
        if short_interest is None:
            short_interest = rec.get("shortPercentOfFloat")
        return {
            "ticker": ticker,
            "name": sim.get("name") or rec.get("name"),
            "sector": sim.get("sector") or rec.get("sector"),
            "sectors": sim.get("sectors") or rec.get("sectors"),
            "price": sim.get("currentPrice") or rec.get("price"),
            "side": side,
            "rating": rec.get("rating"),
            "score": rec.get("score"),
            "scorePercentile": rec.get("scorePercentile"),
            "simReturn": fr,
            "positionReturn": position_return,
            "vol": vol,
            "idioVol": idio_vol,
            "beta": beta,
            "indivSharpe": indiv_sharpe,
            "analysts": rec.get("numberOfAnalystOpinions"),
            "targetUpside": rec.get("targetUpside"),
            "probAbove": prob_above,
            "shortInterest": short_interest,
            **screener_signals.get(ticker, {}),
        }

    def _build_pool(side):
        ratings = LONG_RATINGS if side == "Long" else SHORT_RATINGS
        # Explicit instruction, 2026-11-09: no simReturn gate on shorts --
        # removed (fr < 0) entirely. Long side keeps its own gate below.
        raw = []
        for ticker, rec in rec_by_ticker.items():
            if rec.get("rating") not in ratings:
                continue
            sim = sim_by_ticker.get(ticker)
            if not sim:
                continue
            fr = sim.get("simReturn")
            if fr is None:
                continue
            if side == "Long" and not fr > 0:
                continue
            c = _make_candidate(ticker, side)
            if not c:
                continue
            if exclude_groups and set(sector_weights(c)) & exclude_groups:
                continue
            if exclude_growth_cohort and is_growth_cohort(c):
                continue
            if _earnings_blocks_entry(c.get("earningsTs")):
                continue
            # Daily-move gate -- same rule as RecommendationsView.tsx's
            # dailyMoveBlocks / ib_server.py's _rec_daily_move_blocks: no new
            # long above +1 sd, no new short below -1 sd (prior ~3 months'
            # daily returns, derive.reconcile_daily_move). Live-only -- NOT
            # applied in modules/backtest.py (removed there, user request
            # 2026-10-21).
            mz = c.get("dailyMoveZ")
            if mz is not None and (mz > DAILY_MOVE_GATE_SD if side == "Long" else mz < -DAILY_MOVE_GATE_SD):
                continue
            # Trend entry filter REMOVED, explicit instruction 2026-11-13 --
            # same removal as RecommendationsView.tsx's trendBlocks (see its
            # own comment for the backtest numbers: the blocked population
            # returned as well or better than what was actually traded).
            # Absolute short-side run-up guard REMOVED, explicit
            # instruction 2026-11-14 -- added 2026-10-29 after SGRY/VSAT
            # both ran up hard in absolute terms while `trend`'s own
            # cross-sectional percentile stayed mid-pack, but subsequent
            # backtesting (n=36 blocked) showed no real edge over actually
            # taking the short. Same removal in RecommendationsView.tsx's
            # shortRunUpBlocksEntry, modules/backtest.py's
            # _short_run_up_blocks, and ib_server.py's
            # _rec_short_run_up_blocks.
            if side == "Short" and _reliable_beater_blocks_entry(c.get("earningsSurpriseAvg"), c.get("earningsTs")):
                continue
            # Never short Biotechnology -- explicit instruction, 2026-12-12,
            # after the backtest's ACTUAL model showed Healthcare shorts a
            # consistent ~20pp drag vs. the rest of the short book, and the
            # RECALCULATED model showed Biotech specifically losing -11%
            # compounded on its own short leg -- see modules/scoring.py's
            # own FACTOR_WEIGHTS comment. Long side untouched (Biotech
            # stays fully scored/longable). Same gate added in
            # RecommendationsView.tsx's biotechBlocksEntry, modules/
            # backtest.py's _biotech_short_blocks, and ib_server.py's
            # _rec_biotech_short_blocks.
            if side == "Short" and is_biotech_sector(c.get("sector")):
                continue
            # Never-short-high-growth gate REMOVED, explicit instruction
            # 2026-11-14 -- same removal as RecommendationsView.tsx's
            # shortGrowthBlocksEntry (modules/backtest.py already dropped
            # this gate from the backtest itself on 2026-11-04 after
            # testing showed the blocked population had a POSITIVE forward
            # return).
            mr = c.get("mr")
            if side == "Long":
                if mr is not None and mr >= MEAN_REVERSION_OVERBOUGHT:
                    continue
            else:
                if mr is not None and mr <= MEAN_REVERSION_OVERSOLD:
                    continue
            raw.append(c)
        return raw

    results = {}
    candidate_pools = {}
    full_pools = {}
    for side in ("Long", "Short"):
        pool = _build_pool(side)
        if not pool:
            results[side] = []
            candidate_pools[side] = []
            continue

        # Composite pre-screening: keep top CANDIDATE_POOL
        scores = _composite_score(pool, side)
        for c, s in zip(pool, scores):
            c["compositeScore"] = round(s, 4)
        pool.sort(key=lambda c: c["compositeScore"], reverse=True)
        pool_size = len(pool)
        for rank, c in enumerate(pool, start=1):
            c["poolRank"] = rank
            c["poolSize"] = pool_size
        candidate_pools[side] = [
            {
                "ticker": c["ticker"],
                "poolRank": c["poolRank"],
                "poolSize": c["poolSize"],
                "compositeScore": c["compositeScore"],
            }
            for c in pool
        ]
        pool = pool[:CANDIDATE_POOL]
        full_pools[side] = pool

        # Build covariance and run the local-search optimiser
        cov = _build_cov(pool, hist_returns)
        position_returns = [c["positionReturn"] for c in pool]
        selected_idx, _, runners_up_idx = _local_search_max_sharpe(cov, position_returns, POSITIONS)

        selected = [pool[i] for i in selected_idx]
        # 2nd/3rd choice for each slot -- see _local_search_max_sharpe's
        # own docstring for why this is "who almost displaced this
        # specific holding" at the converged portfolio, not just
        # "next-best composite score somewhere in the pool" (explicit
        # instruction: what would have taken this exact spot, not a
        # generic runner-up).
        for c, ru_idx in zip(selected, runners_up_idx):
            c["alternates"] = [
                {
                    "ticker": pool[i]["ticker"],
                    "name": pool[i]["name"],
                    "rating": pool[i]["rating"],
                    "simReturn": pool[i]["simReturn"],
                    "compositeScore": pool[i]["compositeScore"],
                    "poolRank": pool[i]["poolRank"],
                }
                for i in ru_idx
            ]

        results[side] = selected

    longs = results.get("Long", [])
    shorts = results.get("Short", [])
    # Net sector / industry limits (same as the trading robot's new-entry limits)
    longs, shorts, limit_violations, limit_swaps = _enforce_net_limits(
        longs, shorts, full_pools.get("Long", []), full_pools.get("Short", [])
    )

    # Per-leg statistics -- each leg on its own, 1/POSITIONS equal weight (100%
    # gross), so the long book and the short book can be compared
    # side by side. The short leg's return is the profit from prices
    # FALLING (sign -1 on simReturn); vol is sign-invariant. Sharpe
    # uses the same (leg return - RF) / leg vol convention as the combined
    # stat below.
    def _leg_stats(positions, sign):
        if not positions:
            return {"return": None, "vol": None, "sharpe": None}
        m = len(positions)
        w_leg = np.full(m, 1.0 / m)
        cov_leg = _build_cov(positions, hist_returns)
        rets_leg = np.array([c["simReturn"] for c in positions])
        leg_ret = sign * float(w_leg @ rets_leg)
        leg_var = float(w_leg @ cov_leg @ w_leg)
        leg_vol = math.sqrt(leg_var) if leg_var > 0 else 0.0
        return {
            "return": round(leg_ret, 6),
            "vol": round(leg_vol, 6),
            "sharpe": round((leg_ret - RF) / leg_vol, 4) if leg_vol > 0 else None,
        }

    # Combined portfolio statistics (100-position covariance)
    all_pos = longs + shorts
    stats = {
        "portfolioReturn": None, "portfolioVol": None, "sharpe": None, "sortino": None,
        "long": _leg_stats(longs, 1.0), "short": _leg_stats(shorts, -1.0),
        "netLimits": {
            "sector": SECTOR_NET_LIMIT,
            "industry": INDUSTRY_NET_LIMIT,
            "industryShort": INDUSTRY_NET_LIMIT_SHORT,
            "growth": GROWTH_NET_LIMIT,
            "swaps": limit_swaps,
            "violations": limit_violations,
        },
    }
    if all_pos:
        n = len(all_pos)
        # Signed weights: +1/n_longs for each long, -1/n_shorts for each
        # short -- i.e. 1/50 per position, each leg 100% gross (200% gross
        # total, dollar-neutral), NOT 1/100 (which would be a half-gross
        # 50/50 book). The signed form still lets a long and a short with
        # positive stock-return correlation reduce portfolio variance (they
        # partially hedge) rather than add to it.
        n_longs = len(longs)
        n_shorts = n - n_longs
        per_long = 1.0 / n_longs if n_longs else 0.0
        per_short = 1.0 / n_shorts if n_shorts else 0.0
        w = np.array([per_long] * n_longs + [-per_short] * n_shorts)
        cov_all = _build_cov(all_pos, hist_returns)
        # Use raw simReturn (not positionReturn) since sign is in weights
        raw_returns = np.array([c["simReturn"] for c in all_pos])
        port_ret = float(w @ raw_returns)
        port_var = float(w @ cov_all @ w)
        port_vol = math.sqrt(port_var) if port_var > 0 else 0.0
        excess = port_ret - RF
        stats["portfolioReturn"] = round(port_ret, 6)
        stats["portfolioVol"] = round(port_vol, 6)
        stats["sharpe"] = round(excess / port_vol, 4) if port_vol > 0 else None
        stats["sortino"] = round(excess / (port_vol / math.sqrt(2)), 4) if port_vol > 0 else None

    return {
        "longs": longs,
        "shorts": shorts,
        "longPool": candidate_pools.get("Long", []),
        "shortPool": candidate_pools.get("Short", []),
        "stats": stats,
        "generatedAt": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }

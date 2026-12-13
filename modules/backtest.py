"""backtest.py -- forward weekly performance of each historical screen's
RECOMMENDATION groups.

For every ``data/output/history/sorted_screen <YYYYMMDD>.csv`` snapshot,
every rated candidate (Strong Buy / Buy / Sell / Strong Sell -- the same
set the Recommendations page draws from -- plus Hold, as an unrated
baseline) is put into one of seven groups by the same entry gates
RecommendationsView.tsx applies:

  long_strong_buy   Strong Buy that clears the long gates
  long_buy          Buy that clears the long gates
  long_blocked      Buy/Strong Buy that fails one (weak momentum, a
                    simulation saying it should fall, earnings within
                    the week, frozen/acquisition-capped volatility)
  short_strong_sell Strong Sell that clears the short gates
  short_sell        Sell that clears the short gates
  short_blocked     Sell/Strong Sell that fails one (strong momentum, a
                    simulation saying it should rise, strong revenue
                    growth, earnings within the week, frozen/
                    acquisition-capped volatility)
  hold              The broad Hold middle, held long, no gates -- a
                    "not rated at all" baseline for the six above

Each candidate's forward return is taken from IB's daily bars
(``data/IB/price_history_daily_3mo.json``), held exactly HOLDING_TRADING_DAYS
(5) TRADING days -- Monday (the first trading day after the Friday screen)
through Friday of that same calendar week, not a flat 7 CALENDAR days
(which used to drift between 3 and 5 actual trading days depending on
where a weekend or holiday fell):

  entry = _session_avg_price (first ~2h average) on the FIRST trading day
          AFTER the screen date -- not that day's own close (explicit
          instruction, 2026-10-16: the screen date's rating isn't known
          until that bar closes, so the earliest realistic fill is the
          next session, not a look-ahead fill on the triggering bar
          itself)
  exit  = that same week's Friday close (explicit instruction, 2026-10-21:
          the week's own performance must be Monday through Friday, all 5
          weekdays -- not Tuesday through the FOLLOWING Monday, which an
          earlier version of this shifted to by repricing the exit bar to
          the next session's own avg price). A continuously-held ticker's
          legs are no longer literally chained price-for-price week to
          week (there's a real, if small, Friday-close-to-Monday-avg gap
          at the seam) -- see _window_series/_build_week.

then per group, equal-weight:

  return : mean POSITION P&L -- +stock return for longs, -stock return
           for shorts, so a positive number always means the pick worked

The point of the long_blocked / short_blocked groups is to check whether
the gates actually help: a working gate makes blocked picks worse than
un-blocked ones. Each week also carries a ``portfolio`` -- the gated
Strong Buy long leg + gated Strong Sell short leg summed (dollar-neutral,
each leg equal-weight 100% gross).

Every blocked row also carries ``blockedBy`` -- the specific gate name(s)
it failed (momentum / mean_reversion; a row can fail more
than one), and each week carries a ``blockedBreakdown`` --
per side, per reason, the same {return, count} shape as ``groups`` but
restricted to rows that failed THAT one reason.
This is what actually isolates which single rule is behind a
long_blocked/short_blocked group's overall number, rather than only
knowing the group underperformed for some unspecified mix of reasons.
Reasons aren't mutually exclusive, so a breakdown's counts don't sum back
to the group's own count.

Every week ALSO carries a ``currentModel`` sibling -- the exact same
{groups, portfolio, blockedBreakdown, tickers} shape, but built from a
counterfactual rating: TODAY's modules.scoring.score_rows() re-run on that
SAME week's already-archived factor columns, instead of trusting the
`rating` column the snapshot was actually written with (assigned by
whatever scoring.py was live that week). This answers "what would the
CURRENT model have recommended at the start of that week," scored forward
against the same real price bars -- not just "did the OLD recommendations
survive the new gates" (the top-level fields), which is all a plain gate
re-sync tests. See _rescore_current_model for exactly what can and can't
be reconstructed this way (short version: anything a later derive.py fix
changed the underlying NUMBER of, and simReturn/sentiment/insiders/short-
interest, aren't reconstructable and are left out rather than faked).

Output: ``{generatedAt, weeks: [{week, entryDate, exitDate, groups,
portfolio, blockedBreakdown, tickers, currentModel}]}``, oldest week
first. Recomputed in full every run -- new weeks appear by dropping
another dated snapshot into the history folder. IB daily history only
reaches ~3 months back, so older weeks lose coverage; each group carries
its own ``count``.
"""

import csv
import glob
import json
import math
import os
import re
import statistics
from datetime import date, datetime, timedelta, timezone

from modules import derive
from modules.scoring import (
    BIOTECH_WEIGHTS,
    FACTOR_WEIGHTS,
    FINANCIALS_WEIGHTS,
    GROWTH_WEIGHTS,
    STANDARD_WEIGHTS,
    UTILITIES_WEIGHTS,
    compute_factor_ranks,
    consensus_score_from_events,
    is_biotech_sector,
    is_financials_sector,
    is_growth_cohort,
    is_utilities_sector,
    rating_for_percentile,
    score_rows,
)

GROUPS = [
    "long_strong_buy",
    "long_buy",
    "long_blocked",
    "short_strong_sell",
    "short_sell",
    "short_blocked",
    "hold",
]

_LONG_RATINGS = {"Strong Buy", "Buy"}
_SHORT_RATINGS = {"Strong Sell", "Sell"}

# Kept in lockstep with ib_server._REC_* / RecommendationsView.tsx. An
# OLDER crowded-short gate (_MAX_SHORT_INTEREST, a lower/broader
# threshold) was removed entirely, from all three -- this backtest's own
# blockedBreakdown showed it was consistently counterproductive: every
# short blocked for crowding would have made a good short in both
# measured weeks. A DIFFERENT, narrower short-interest gate (30% of
# float) was added back later after VITL's 32%-of-float short lost 23.1%
# in one week -- then retired AGAIN still later, once a full 5 backtested
# weeks showed it excluded names that compounded +16.95%, almost double
# short_strong_sell's own +9.29% -- costing real return for a squeeze
# risk that's real but rare. Folded into scoring.short_interest_rank's
# weight instead, as continuous linear scoring rather than a gate -- see
# that factor's own FACTOR_WEIGHTS comment.
# Two stale rules just caught by inspection (both applied to the Actual
# AND Current columns alike, since _long/_short_gate_reasons classify
# both -- see _build_week): momentum was still the old one-sided 30/70
# block, and revenue_growth was a gate the live app dropped a while ago
# (replaced by the sim-return gate) but this module never stopped
# checking. Momentum synced to the current no-buy/no-sell zones;
# revenue_growth removed outright rather than re-thresholded, since it no
# longer exists as a gate to sync TO. UPDATE: sim_return now checked (see
# _long_gate_reasons/_short_gate_reasons' own paragraphs) -- main.py
# started writing simReturn into sorted_screen <date>.csv, so this is
# reconstructable GOING FORWARD; every week archived before that column
# existed still has nothing to check (fails open, same as any other
# missing-data case).
# Trend (momentum) gate REMOVED (was _MOMENTUM_NO_BUY=35/_NO_SELL=65) --
# explicit instruction (2026-10-01): its effect on 2-5 day forward returns isn't established. Kept in sync with RecommendationsView.tsx/ib_server.py/
# portfolio_optimizer.py; `momentum` (now the next-day Reversal Score) is
# still a scored factor.
# meanReversion gate REMOVED (was _MEAN_REVERSION_OVERBOUGHT=80/OVERSOLD=20)
# -- kept in sync with RecommendationsView.tsx's own removal of
# meanReversionOkForLong/meanReversionOkForShort: the factor-performance
# check found meanReversion backwards on both books (long rho=+0.071 when
# this gate's "overbought predicts a pullback" premise needs it negative;
# short rho=-0.106, same problem mirrored), so blocking an entry on it had
# no empirical support.
#
# An entry_timing gate (90/10 on derive.reconcile_entry_timing's 35h
# signal) briefly replaced it here, then was REMOVED too -- explicit
# instruction: this module is meant to backtest what the live app
# actually does, and entry_timing was never a live gate on
# RecommendationsView.tsx (deliberately informational-only there, since a
# human reading the card can choose to wait a day -- a fixed weekly
# backtest snapshot can't model that choice, so hard-excluding on it here
# was testing a rule the live app doesn't enforce). See
# derive.reconcile_entry_timing/RecommendationsView.tsx's entryTimingLine
# for what the signal itself still does (unweighted, informational card
# line + still recomputed in this module for no-lookahead correlation
# checks elsewhere, just no longer a gate).

# A short-only growth gate, added here to catch up with
# RecommendationsView.tsx's own growthBlocksShortEntry -- this module had
# drifted out of sync with it (confirmed live: S/PANW at 20.6%/24.8%
# trailing revenue growth showed up as clean short_strong_sell weeks with
# an ugly loss when the live app would already refuse to short either
# today). Exact same thresholds/fields as the live gate, so this module's
# blocked/unblocked split actually matches what the live app would do,
# not just what it used to do.
#
# The short-interest gate that used to sit alongside this one
# (_short_interest_blocks/_effective_short_pct, mirroring
# RecommendationsView.tsx's own shortInterestBlocksEntry) is RETIRED --
# explicit instruction, after confirming live over 5 backtested weeks
# that names it excluded compounded +16.95%, almost double
# short_strong_sell's own +9.29% -- the gate was costing real return, not
# just avoiding squeeze risk. Folded into scoring.short_interest_rank's
# weight instead (see modules/scoring.py's own FACTOR_WEIGHTS comment) --
# a continuous, linear scoring effect, not a gate, so there is nothing
# left for this module to mirror here.
# Short-side revenue-growth gate -- explicit instruction: never short a
# stock whose trailing AND expected (Eulerpool) revenue growth are BOTH above
# 10% (corrected from "either": one figure alone no longer blocks).
# ENFORCED here and in modules/portfolio_optimizer.py, matching the
# Recommendations page's shortGrowthBlocksEntry.
_SHORT_GROWTH_CEILING = 0.10


def _growth_blocks_short(row):
    trailing = _f(row.get("revenueGrowth"))
    expected = _f(row.get("eulerRevGrowth1y"))
    return (trailing is not None and expected is not None
            and trailing > _SHORT_GROWTH_CEILING and expected > _SHORT_GROWTH_CEILING)


# Mirrors RecommendationsView.tsx's VOL_GATE_MIN_ANNUALIZED / lowVolBlocksEntry
# -- see derive.reconcile_price_volatility's own comment for the motivation
# (acquisition-capped/frozen tickers). Side-agnostic: blocks BOTH long and
# short, unlike every other gate here. Same forward-only caveat as
# sim_return above: priceVolAnnualized was never archived into
# sorted_screen <date>.csv until main.py started writing it, so this
# fails open (not blocked) for every already-archived week.
_VOL_GATE_MIN_ANNUALIZED = 0.05


def _low_vol_blocks(row):
    vol = _f(row.get("priceVolAnnualized"))
    return vol is not None and vol < _VOL_GATE_MIN_ANNUALIZED


# Daily-move gate -- REMOVED (user request, 2026-10-21; mirrors the same
# removal in RecommendationsView.tsx/PositionsView.tsx/ib_server.py/
# portfolio_optimizer.py). dailyMoveZ is still computed (derive.
# reconcile_daily_move, recomputed as of each week's own date in
# _recompute_momentum_asof) for display/the entry-rule overlay's own live
# move test, it just no longer blocks a long/short gate here.
# Trend entry filter REMOVED as a gate, explicit instruction 2026-11-13 --
# the pooled 12-week blockedBreakdown showed this gate's blocked population
# returning as well or better than what was actually traded instead (long:
# blocked +0.27% vs long_buy taken -0.06%; short: blocked +0.98% vs
# short_sell/short_strong_sell taken +0.60%/+0.71%) -- same shape of finding
# that already got EPS-trend and sim_return removed from the short gate.
# Same removal in RecommendationsView.tsx/ib_server.py/portfolio_optimizer.py.
# Kept as a function (always False) so _long_gate_reasons/_short_gate_reasons
# below stay unchanged, same pattern as this module's other retired gates.
def _trend_blocks(row, side):
    return False


# Absolute short-side run-up guard -- REMOVED, explicit instruction
# 2026-11-14: was added 2026-10-29 after SGRY/VSAT both ran up hard in
# absolute terms while `trend`'s own cross-sectional percentile stayed
# mid-pack, but backtesting since then showed n=36 blocked and no real
# edge over actually shorting instead. Same removal in
# RecommendationsView.tsx's shortRunUpBlocksEntry, ib_server.py's
# _rec_short_run_up_blocks, and modules/portfolio_optimizer.py's own copy.
# Kept as a function (always False) so _short_gate_reasons below stays
# unchanged, same pattern as this module's other retired gates.
def _short_run_up_blocks(row):
    return False


def _biotech_short_blocks(row):
    """Never short Biotechnology -- explicit instruction, 2026-12-12, after
    this backtest's ACTUAL (live-rating) model showed Healthcare shorts a
    consistent ~20pp drag vs. the rest of the short book, and the
    RECALCULATED (today's-weights) model showed Biotech specifically
    losing -11% compounded on its own short leg -- see FACTOR_WEIGHTS' own
    comment. Long side is untouched (Biotech stays fully scored/longable,
    see is_biotech_sector/BIOTECH_WEIGHTS); this only blocks a NEW short.
    Same gate added in RecommendationsView.tsx's biotechBlocksEntry and
    ib_server.py's _rec_biotech_short_blocks/modules/portfolio_optimizer.py's
    own copy."""
    return is_biotech_sector(row.get("sector"))


_HISTORY_RE = re.compile(r"sorted_screen[ _](\d{4})(\d{2})(\d{2})\.csv$")


def _f(x):
    try:
        v = float(x)
        return v if v == v else None  # drop NaN
    except (TypeError, ValueError):
        return None


def _earnings_blocks(row, entry_cutoff, exit_cutoff):
    """True when this row's earningsTimestampStart falls anywhere in the
    SAME entry->exit week (entry_cutoff/exit_cutoff, both 'YYYY-MM-DD')
    this week's own forward return is measured over -- explicit
    instruction: exclude every stock reporting DURING the week in
    question, not just within a fixed short window from the screen date.
    Motivated by BBW (-23% Strong Buy) and CRWD (-13.8% Strong Sell), both
    clean earnings-day gaps with no visible pre-earnings setup (BBW
    reported 5 days after its screen date, CRWD 4 days -- a narrow 2-day
    window would have missed both; this full-week window catches either).
    Missing earningsTimestampStart does NOT block (fail-open, same
    convention every other optional factor here uses)."""
    ts = _f(row.get("earningsTimestampStart"))
    if ts is None:
        return False
    earnings_date = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    return entry_cutoff <= earnings_date <= exit_cutoff


def _long_gate_reasons(row, entry_cutoff, exit_cutoff):
    """Every RecommendationsView.tsx long-gate check this row fails, by
    name -- empty list means it clears eligibleToBuy. A row can fail more
    than one at once; each is recorded independently (not mutually
    exclusive) so blockedBreakdown below can isolate which single rule is
    actually costing return, instead of only knowing the row was blocked
    for SOME reason.

    No momentum check -- the Trend gate is removed (see the comment
    where _MOMENTUM_* used to live). No EPS-trend check
    -- removed from the live gate: backtesting showed it was consistently
    counterproductive on the short side (the largest short_blocked
    population every week, and consistently positive -- i.e. a bad short
    -- in every week/model measured), the same shape of finding that got
    crowded_short removed. No entry_timing check either (that gate was
    tried and then removed -- see this module's own top-of-file comment
    for why: it was never a live gate, so it didn't belong in a backtest
    of the live app's own behavior).

    sim_return gate removed from this backtest, explicit instruction
    2026-11-11 (same removal as the short side's own, 2026-11-04/09 --
    see _short_gate_reasons' own comment)."""
    reasons = []
    if _trend_blocks(row, "long"):
        reasons.append("trend")
    if _earnings_blocks(row, entry_cutoff, exit_cutoff):
        reasons.append("earnings")
    if _low_vol_blocks(row):
        reasons.append("low_vol")
    return reasons


def _short_gate_reasons(row, entry_cutoff, exit_cutoff):
    """Short-side twin of _long_gate_reasons -- RecommendationsView.tsx's
    eligibleToSell, each named independently. No EPS-trend check (removed
    from the live gate, see _long_gate_reasons' own comment).

    No momentum check -- removed, same as _long_gate_reasons.

    No entry_timing check -- same removal as _long_gate_reasons' own.

    growth: never short trailing OR expected revenue growth > 10% -- see
    _growth_blocks_short's own comment. No short_interest check -- that
    gate is retired, see this module's own top-of-file comment.

    sim_return: mirrors RecommendationsView.tsx's simReturnOkForShort --
    blocked when the Monte Carlo simulation says the price should RISE
    (simReturn > 0). Same forward-only caveat as _long_gate_reasons' own
    sim_return paragraph -- fails open for any week archived before
    simReturn started being written to sorted_screen <date>.csv.

    biotech: never short Biotechnology (see _biotech_short_blocks' own
    comment) -- added 2026-12-12, the one gate here that's sector-based
    rather than factor-based."""
    # sim_return/growth gates removed from this backtest experimentally,
    # 2026-11-04 (explicit instruction) -- both showed a positive forward
    # return on the blocked population (sim_return: wrong-direction MC
    # draw; growth: >10% rev growth), i.e. they were costing return rather
    # than protecting it. sim_return's removal was then carried over to the
    # live gates too (RecommendationsView.tsx's eligibleToSell,
    # modules/portfolio_optimizer.py's short pre-filter), explicit
    # instruction 2026-11-09 -- "it should not be there." growth stays live
    # (not removed there).
    reasons = []
    if _trend_blocks(row, "short"):
        reasons.append("trend")
    if _short_run_up_blocks(row):
        reasons.append("run_up")
    if _earnings_blocks(row, entry_cutoff, exit_cutoff):
        reasons.append("earnings")
    if _low_vol_blocks(row):
        reasons.append("low_vol")
    if _biotech_short_blocks(row):
        reasons.append("biotech")
    return reasons


def _group_for(rating, row, entry_cutoff, exit_cutoff):
    """(group, blockedBy) -- blockedBy is always [] for a non-blocked
    group (nothing to name), populated only for *_blocked. `rating` is
    passed in separately from `row` (rather than read off row['rating'])
    so the SAME row's factor columns (momentum/growth/etc, which the gate
    functions still read off `row`) can be classified under either the
    rating the snapshot actually shipped with or a re-scored counterfactual
    one -- see _rescore_current_model. entry_cutoff/exit_cutoff (this
    week's own forward-return window) are passed straight through to the
    earnings gate -- see _earnings_blocks."""
    if rating in _LONG_RATINGS:
        reasons = _long_gate_reasons(row, entry_cutoff, exit_cutoff)
        if reasons:
            return "long_blocked", reasons
        return ("long_strong_buy" if rating == "Strong Buy" else "long_buy"), []
    if rating in _SHORT_RATINGS:
        reasons = _short_gate_reasons(row, entry_cutoff, exit_cutoff)
        if reasons:
            return "short_blocked", reasons
        return ("short_strong_sell" if rating == "Strong Sell" else "short_sell"), []
    if rating in ("Hold", "Neutral"):  # "Hold" is the pre-rename label an archived week may still carry
        return "hold", []  # no gates -- see module docstring's "hold" line
    return None, []


def _history_files(history_dir):
    """[(week_iso, path), ...], one per date, oldest first."""
    by_week = {}
    for path in glob.glob(os.path.join(history_dir, "sorted_screen *.csv")) + glob.glob(
        os.path.join(history_dir, "sorted_screen_*.csv")
    ):
        m = _HISTORY_RE.search(os.path.basename(path))
        if not m:
            continue
        by_week.setdefault(f"{m.group(1)}-{m.group(2)}-{m.group(3)}", path)
    return sorted(by_week.items())


def _with_inactive(history, history_file):
    """history plus every ticker only present in <history_file>_inactive.json (live data wins)."""
    archive = _load_json_or_empty(history_file[:-5] + "_inactive.json")
    merged = dict(history)
    for ticker, bars in archive.items():
        if ticker not in merged and bars:
            merged[ticker] = bars
    return merged


def _closes_from_raw(raw):
    closes = {}
    for ticker, bars in raw.items():
        series = sorted(
            ((b["date"][:10], float(b["close"])) for b in bars or [] if b.get("date") and b.get("close") is not None)
        )
        if series:
            closes[ticker] = series
    return closes


def _window_series(series, entry_cutoff, exit_cutoff, hourly_by_day=None, continuation=None):
    """Close path for one ticker's weekly return: the FIRST TRADING DAY
    AFTER entry_cutoff (not entry_cutoff's own close -- explicit
    instruction, 2026-10-16: entry_cutoff is the Friday screen date, and
    its rating isn't known until that bar closes, so the earliest a
    position can actually be opened is the next session -- priced via
    _session_avg_price rather than that day's own close, which would be
    look-ahead bias), THEN THAT SAME DAY'S OWN CLOSE (explicit instruction,
    2026-10-21: the week's performance must cover Monday through Friday,
    all 5 weekdays, not Tuesday through the following Monday -- a new
    position is ADDED Monday morning at the session-average price, but
    still owes the rest of Monday's own move, so Monday's close is the
    first real return in the path, not skipped), then every later bar up
    to exit_cutoff. None when there's no such entry bar or nothing after
    it in the window.

    continuation (date, close), when given, REPLACES the fresh Monday-
    morning-average entry bar with that -- explicit instruction, 2026-10-21:
    a position that was ALREADY held going into this week (same gated side
    last week too, see _build_week's prev_holdings) was never actually
    closed and re-opened at Monday's session average; it was sitting at
    last week's own Friday close the whole weekend, so that's the real
    baseline this week's return should be measured from, not a fresh
    Monday-morning fill. Monday's own close is still the first bar AFTER
    the baseline either way (see above) -- continuation only changes what
    the baseline price/date IS, not which bars follow it."""
    if not series:
        return None
    entry_idx = None
    for i, (d, _) in enumerate(series):
        if d <= entry_cutoff:
            entry_idx = i
        else:
            break
    if entry_idx is None or entry_idx + 1 >= len(series):
        return None
    entry_day, entry_close = series[entry_idx + 1]
    path = [continuation] if continuation is not None else [(entry_day, _session_avg_price(hourly_by_day, entry_day, entry_close))]
    for d, c in series[entry_idx + 1:]:
        if d <= exit_cutoff:
            path.append((d, c))
        else:
            break
    return path if len(path) >= 2 else None


def _group_stats(members):
    """{return, count} for one group. members carry `pnl` (signed weekly
    P&L). return is the equal-weight mean of the members' weekly P&L."""
    if not members:
        return {"return": None, "count": 0}
    return {
        "return": round(statistics.fmean(m["pnl"] for m in members), 6),
        "count": len(members),
    }


_GATE_REASONS = ("trend", "run_up", "growth", "earnings", "low_vol")

# Two stricter, nested cuts of Strong Buy/Strong Sell (2.5% ⊂ 5% ⊂ the
# rating's own 10% -- scoring.RATING_THRESHOLDS) -- reported as extra
# reference stats in _summarize, not real gates: missing a cut still
# fully counts toward long_strong_buy/short_strong_sell, just not the
# tighter subset. The RESTRICTED_PCT_4/_2 NAMES are legacy (were 4%/2%
# before scoring.RATING_THRESHOLDS itself widened from 6% to 7.5%, same
# proportional widening applied here) -- left as-is rather than renaming
# these plus every "_4"/"_2"-suffixed group key/label that reads off
# them, which would be a much larger, purely cosmetic rename touching the
# frontend's own GroupKey/RestrictedGroupKey types too.
RESTRICTED_PCT_4 = 0.05
RESTRICTED_PCT_2 = 0.025


def _percentile_ranks(pairs):
    """{ticker: i/n} for (ticker, score) pairs, ascending by score -- 0 is
    the best score that week, approaching 1 the worst. Same convention
    main.py used to write the archived `rating` column."""
    ordered = sorted(pairs, key=lambda p: p[1])
    n = len(ordered)
    if n == 0:
        return {}
    return {ticker: i / n for i, (ticker, _) in enumerate(ordered)}


def _blocked_breakdown(long_blocked, short_blocked):
    """{"long": {reason: {return, count}}, "short": {...}} for every gate
    reason that fired at least once this week, isolating which SPECIFIC
    rule is behind a *_blocked group's overall number -- a row blocked by
    two reasons at once counts toward both (reasons aren't mutually
    exclusive, see _long_gate_reasons/_short_gate_reasons), so this can't
    be summed back into the *_blocked group total, only compared against
    it per reason. Only non-empty reasons are included, so e.g. a week
    with no crowded shorts just omits that key rather than showing a
    zero."""
    out = {}
    for side, members in (("long", long_blocked), ("short", short_blocked)):
        by_reason = {}
        for reason in _GATE_REASONS:
            hit = [m for m in members if reason in m["blockedBy"]]
            if hit:
                by_reason[reason] = _group_stats(hit)
        if by_reason:
            out[side] = by_reason
    return out


def _rescore_current_model(csv_rows):
    """({ticker: rating}, {ticker: pct}) using TODAY's modules.scoring.
    score_rows, re-run on THIS SAME week's already-archived factor
    columns -- pct is the 0 (best)..1 (worst) percentile position
    rating_for_percentile was called with, exposed separately for the
    RESTRICTED_PCT_4/_2 cuts. "what would the
    CURRENT model have rated this ticker, given only the data that was
    actually on file that week" (a counterfactual against the rating the
    snapshot actually shipped with, from whatever scoring.py was live
    then). Restricted to rows that were part of the real scored universe
    that week (a non-empty `score` column) -- the same price/forwardPE-
    sign exclusion main.py's own MIN_PRICE gate applies before scoring,
    replicated here via "was it scored at all" rather than importing
    main.py's own constant (main.py already imports this module, so the
    reverse would be circular).

    Two things this can NOT reconstruct, both deliberately left out rather
    than faked:
      1. Any later derive.py fix to a factor's own COMPUTATION -- e.g. the
         revenueGrowth corrupted-quarterly-blend fix, the two-margin
         earningsMarginDelta, the earnings-growth floor/estimate-fallback.
         Those need that week's raw provider dumps (yfinance/SEC), which
         aren't archived -- only the derived CSV is. So this rescore runs
         TODAY'S scoring/gate LOGIC over LAST WEEK'S factor VALUES, not a
         full re-derivation.
      2. simReturn/forecastReturn (not archived per-week -- only the
         current simulations.json exists) and sentiment/insiders (same
         problem, and using TODAY's snapshot as a stand-in would be
         lookahead bias -- built from data that didn't exist yet at the
         snapshot date). These are passed as empty/missing to score_rows.
         This is harmless to relative ranking, not a silent corruption: a
         factor with the IDENTICAL rank for every ticker (missing) just
         adds the same constant to every score, changing no comparison
         between tickers.

         short_interest/short_volume_ratio are NOT in this list -- three
         of their four underlying columns (shortPctOfFloatFinra/
         shortDaysToCover/shortChangePercent/shortVolumeRatio) ARE
         archived per-week, just under different key names than
         scoring.load_short_interest_scores' own pctOfFloat/daysToCover/
         changePercent/shortVolumeRatio (see _week_factor_observations'
         own short_interest_scores remap for the same fix on the IC-check
         side) -- remapped below instead of left missing."""
    # An equity REIT whose archived forwardPE was meaningless (blank score, "NA") is rankable
    # again once it is on FFO (see _apply_reit_ffo_asof): include it like main's own gate would.
    def scored(r):
        if _f(r.get("score")) is not None:
            return True
        return r.get("earningsBasis") == "FFO" and (_f(r.get("forwardPE")) or 0) > 0 and (_f(r.get("price")) or 0) >= _MIN_PRICE

    rows = [(r["ticker"], r) for r in csv_rows if r.get("ticker") and scored(r)]
    if not rows:
        return {}, {}
    short_interest_scores = {
        t: {
            "pctOfFloat": _f(r.get("shortPctOfFloatFinra")),
            "daysToCover": _f(r.get("shortDaysToCover")),
            "changePercent": _f(r.get("shortChangePercent")),
            "shortVolumeRatio": _f(r.get("shortVolumeRatio")),
        }
        for t, r in rows
    }
    scored = sorted(score_rows(rows, short_interest_scores=short_interest_scores), key=lambda item: item[2])
    n = len(scored)
    ratings = {symbol: rating_for_percentile(i / n) for i, (symbol, _, _) in enumerate(scored)}
    pcts = {symbol: i / n for i, (symbol, _, _) in enumerate(scored)}
    return ratings, pcts


def _daily_series(members, records):
    """{"dates": [...], "series": {key: [daily return, ...]}} for one week's
    holding period. Each series is built from the equal-weight mean of its
    members' CUMULATIVE signed P&L from entry (buy-and-hold, frozen after a
    take-profit fill), differenced day by day, and then expressed as a return
    on the PREVIOUS day's value, d / (1 + cum_prev) -- so compounding a week's
    daily values reproduces that group's weekly return exactly (and compounding
    across weeks reproduces the weekly page's Compounded). The three
    portfolios are the long leg + the short leg, each leg 100% equal-weight
    (the leg-balanced rule): their P&L increments are summed first, then
    rebased the same way. A date a position has no bar for carries its
    previous cumulative value. None when the week has no positions with a
    price path.

    A mid-week market holiday (Thanksgiving, Good Friday, ...) has no price
    bar at all, so it would otherwise be silently skipped from `dates` --
    not shown as a 0 day, just absent, which reads as a gap rather than
    "the market was closed" (explicit instruction, 2026-12-02: always a 0,
    never skipped). `axis` below is widened to every weekday between the
    first and last trading day actually observed; a weekday missing from
    the real trading-day axis gets 0.0 spliced into every series (true
    weekends are never introduced, since the widening is weekday-only)."""
    axis = max((list(r["cumByDate"]) for r in records if r.get("cumByDate")), key=len, default=[])
    if not axis:
        return None
    full_axis = []
    d = date.fromisoformat(axis[0])
    end = date.fromisoformat(axis[-1])
    while d <= end:
        if d.weekday() < 5:
            full_axis.append(d.isoformat())
        d += timedelta(days=1)
    axis = full_axis

    def cum_at(rec, day):
        value = 0.0
        for d, v in rec["cumByDate"].items():  # insertion order = date order
            if d > day:
                break
            value = v
        return value

    increments = {}
    for key, group_members in members.items():
        if not group_members:
            increments[key] = None
            continue
        cum = [sum(cum_at(m, d) for m in group_members) / len(group_members) for d in axis]
        increments[key] = [c - (cum[i - 1] if i else 0.0) for i, c in enumerate(cum)]

    def leg_sum(a, b):
        if increments.get(a) is None or increments.get(b) is None:
            return None
        return [x + y for x, y in zip(increments[a], increments[b])]

    increments["portfolio"] = leg_sum("long_strong_buy", "short_strong_sell")
    increments["portfolioRestricted4"] = leg_sum("long_strong_buy_restricted_4", "short_strong_sell_restricted_4")
    increments["portfolioRestricted2"] = leg_sum("long_strong_buy_restricted_2", "short_strong_sell_restricted_2")
    increments["allRatedLongShort"] = leg_sum("all_rated_long", "all_rated_short")

    series = {}
    for key, inc in increments.items():
        if inc is None:
            series[key] = None
            continue
        out, cum = [], 0.0
        for d in inc:
            out.append(round(d / (1.0 + cum), 6))  # return on the previous day's value
            cum += d
        series[key] = out
    return {"dates": axis, "series": series}


def _summarize(records):
    """{groups, portfolio, blockedBreakdown, tickers} from one already-
    classified record list -- shared by both the actual-rating model and
    the currentModel counterfactual in _build_week below, so the two stay
    byte-for-byte the same shape."""
    by_group = {g: [r for r in records if r["group"] == g] for g in GROUPS}
    groups = {g: _group_stats(by_group[g]) for g in GROUPS}
    daily_members = {
        "long_strong_buy": by_group["long_strong_buy"],
        "short_strong_sell": by_group["short_strong_sell"],
        "long_strong_buy_restricted_4": [r for r in by_group["long_strong_buy"] if r["pct"] is not None and r["pct"] < RESTRICTED_PCT_4],
        "long_strong_buy_restricted_2": [r for r in by_group["long_strong_buy"] if r["pct"] is not None and r["pct"] < RESTRICTED_PCT_2],
        "short_strong_sell_restricted_4": [r for r in by_group["short_strong_sell"] if r["pct"] is not None and r["pct"] >= 1 - RESTRICTED_PCT_4],
        "short_strong_sell_restricted_2": [r for r in by_group["short_strong_sell"] if r["pct"] is not None and r["pct"] >= 1 - RESTRICTED_PCT_2],
    }
    # Baselines shown next to the portfolios on the Daily tab (same definitions
    # as the Weekly tab's "All long" / "All rated long" / "All rated short"):
    # all_long = every rated name, treated as a long (a short-grouped name's
    # position P&L is un-flipped back to the stock's own return); all_rated_*
    # = the names actually rated for that side, position P&L as is.
    daily_members["all_long"] = [
        r if not r["group"].startswith("short") else {**r, "cumByDate": {d: -v for d, v in r["cumByDate"].items()}}
        for r in records
    ]
    daily_members["all_rated_long"] = [r for r in records if r["group"].startswith("long")]
    daily_members["all_rated_short"] = [r for r in records if r["group"].startswith("short")]
    daily = _daily_series(daily_members, records)

    # Nested restricted subsets (see RESTRICTED_PCT_4/_2 above) -- not a
    # partition, so missing a cut doesn't remove a name from
    # long_strong_buy/short_strong_sell. `pct` is None when _records_for
    # had no `score` column to reconstruct a percentile from that week --
    # excluded rather than guessed.
    groups["long_strong_buy_restricted_4"] = _group_stats(
        [r for r in by_group["long_strong_buy"] if r["pct"] is not None and r["pct"] < RESTRICTED_PCT_4]
    )
    groups["long_strong_buy_restricted_2"] = _group_stats(
        [r for r in by_group["long_strong_buy"] if r["pct"] is not None and r["pct"] < RESTRICTED_PCT_2]
    )
    groups["short_strong_sell_restricted_4"] = _group_stats(
        [r for r in by_group["short_strong_sell"] if r["pct"] is not None and r["pct"] >= 1 - RESTRICTED_PCT_4]
    )
    groups["short_strong_sell_restricted_2"] = _group_stats(
        [r for r in by_group["short_strong_sell"] if r["pct"] is not None and r["pct"] >= 1 - RESTRICTED_PCT_2]
    )

    # Dollar-neutral book: gated Strong Buy longs + gated Strong Sell
    # shorts, each leg equal-weight & 100% gross, P&L summed (already
    # position-signed); None if either leg is empty. Same combination one
    # nesting level down each time, using the 5%/2.5% legs instead of 10%.
    def _portfolio(long_key, short_key):
        sb, ss = groups[long_key], groups[short_key]
        return {
            "return": round(sb["return"] + ss["return"], 6) if sb["return"] is not None and ss["return"] is not None else None,
            "count": sb["count"] + ss["count"],
        }

    portfolio = _portfolio("long_strong_buy", "short_strong_sell")
    portfolio_restricted_4 = _portfolio("long_strong_buy_restricted_4", "short_strong_sell_restricted_4")
    portfolio_restricted_2 = _portfolio("long_strong_buy_restricted_2", "short_strong_sell_restricted_2")

    order = {g: i for i, g in enumerate(GROUPS)}
    tickers = sorted(
        (
            {
                "ticker": r["ticker"],
                "rating": r["rating"],
                "group": r["group"],
                "blockedBy": r["blockedBy"],
                "sector": r.get("sector"),
                "sectors": r.get("sectors"),
                "isGrowthCohort": r.get("isGrowthCohort", False),
                "return": round(r["pnl"], 6),
                "pct": r["pct"],
            }
            for r in records
        ),
        key=lambda t: (order[t["group"]], -t["return"]),
    )

    return {
        "groups": groups,
        "portfolio": portfolio,
        "portfolioRestricted4": portfolio_restricted_4,
        "portfolioRestricted2": portfolio_restricted_2,
        "blockedBreakdown": _blocked_breakdown(by_group["long_blocked"], by_group["short_blocked"]),
        "daily": daily,
        "tickers": tickers,
    }


def _recompute_momentum_asof(rows, week_iso, daily_history, hourly_history):
    """Mutates `rows` (this week's already-loaded CSV rows) in place:
    overwrites momentum/entryTiming with what modules.derive.
    reconcile_momentum/reconcile_entry_timing would ACTUALLY have computed
    as of week_iso, using only price/volume bars dated on or before that
    day -- no lookahead. Explicit instruction, after confirming live that
    _rescore_current_model's own documented limitation (re-running
    today's ranking LOGIC over that week's already-archived, still-stale
    factor VALUES) was hiding the Trend Score's real effect entirely for
    already-backtested weeks: applying new logic to old numbers left most
    weeks' Strong Buy/Strong Sell group membership byte-for-byte
    unchanged. This closes that specific gap for momentum/entryTiming
    (still not for any OTHER factor's own computation change -- see
    _rescore_current_model's own docstring, point 1 -- those still need
    that week's raw provider dumps, which aren't archived).

    daily_history/hourly_history are the FULL (untruncated, current-day)
    loaded DAILY_3MO_HISTORY_FILE/HOURLY_HISTORY_FILE dicts -- truncated
    to <= week_iso HERE, per call, rather than the caller doing it once,
    so build_backtest can load each raw file exactly once and share it
    across every week's own cutoff. momentum is now the next-day Reversal
    Score, computed from daily bars only (hourly_trunc is passed to
    reconcile_momentum but unused) -- meanReversion/reconcile_mean_reversion
    is gone entirely (see derive.py's own retirement comment).

    Coverage caveat, confirmed live: HOURLY_HISTORY_FILE only carries
    ~3-4 weeks of history at any given time, so a week_iso older than
    that has almost no hourly bars to truncate down to (confirmed live:
    2026-08-22 had usable hourly data for only 8 of 1,770 tickers) --
    reconcile_entry_timing's own graceful-degrade (keep whatever was
    already on the row -- entryTiming simply stays unset if there's
    nothing to fall back to, since it's a new field, not a stale-value
    carryover) means entryTiming silently misses out for a week that old,
    while momentum (daily-only, backed by the 3-month-deep daily file) is
    reliably recomputed much further back.

    Also recomputes entryTiming here (same truncated hourly_trunc, 35h
    formation -- see derive.reconcile_entry_timing) -- no longer a gate
    (see this module's own top-of-file comment on its removal), but still
    recomputed no-lookahead so any correlation check run against this
    module's tickers still reflects what the signal would ACTUALLY have
    read at week_iso, not today's live value -- same reasoning momentum
    gets above."""
    data = {r["ticker"]: r for r in rows if r.get("ticker")}
    daily_trunc = {t: [b for b in bars if (b.get("date") or "")[:10] <= week_iso] for t, bars in daily_history.items()}
    hourly_trunc = {t: [b for b in bars if (b.get("date") or "")[:10] <= week_iso] for t, bars in hourly_history.items()}
    derive.reconcile_momentum(data, daily_trunc, hourly_trunc)
    derive.reconcile_trend(data, daily_trunc, hourly_trunc)
    derive.reconcile_daily_move(data, daily_trunc)
    derive.reconcile_entry_timing(data, hourly_trunc)
    # sectorRelStrength (explicit instruction, 2026-10-24): a BRAND NEW field,
    # never archived at all before this factor existed -- every week older
    # than today needs it computed here, the same no-lookahead way momentum
    # above does, or factor_rank_ic below would see nothing but "missing"
    # for every week except the very latest.
    derive.reconcile_sector_relative_strength(data, daily_trunc)


HOLDING_TRADING_DAYS = 5

# Take-profit -- explicit instruction (2026-10-01), mirroring the AUTOMATIC
# live orders ib_server.py places (see its take_profit_loop): once a held
# position is up TAKE_PROFIT_TRIGGER_SD sd on the day (vs. the previous
# close), a closing LIMIT is placed at previous close x (1 +/-
# TAKE_PROFIT_LIMIT_SD sd). With daily bars that limit fills iff the day's
# HIGH (long) / LOW (short) reaches it -- reaching 1.6 sd implies 1.5 sd
# was crossed first, so the trigger never changes whether it fills -- at
# the limit, or at the OPEN if the stock gapped through it. A day order
# that doesn't fill expires and is re-armed the next day; otherwise the
# position is held the full HOLDING_TRADING_DAYS. sd = sample stdev of the
# up-to-derive.DAILY_MOVE_SD_DAYS daily returns ending at the entry bar
# (known at entry, no lookahead). On the 6 archived weeks: filled on ~16%
# of Strong Buy/Strong Sell positions (+0.87% each vs holding), portfolio
# +1.05% (hold) / +1.21% (old exit-at-close-on-a-1.5sd-day) -> +1.29%/wk.
TAKE_PROFIT_TRIGGER_SD = 1.4
TAKE_PROFIT_LIMIT_SD = 1.6


def _entry_sigma(series, entry_date):
    """Sample stdev of the daily returns over the up-to-DAILY_MOVE_SD_DAYS
    bars ending at entry_date, or None with fewer than DAILY_MOVE_MIN_DAYS
    returns (then the take-profit rule simply doesn't apply)."""
    if not series:
        return None
    idx = next((i for i, (d, _) in enumerate(series) if d == entry_date), None)
    if idx is None:
        return None
    hist = [c for _, c in series[max(0, idx - derive.DAILY_MOVE_SD_DAYS): idx + 1]]
    rets = [b / a - 1 for a, b in zip(hist, hist[1:]) if a]
    if len(rets) < derive.DAILY_MOVE_MIN_DAYS:
        return None
    sd = statistics.stdev(rets)
    return sd if sd > 0 else None


# ---- Intraday (hourly-bar) execution of the take-profit / entry rules -------
# Explicit instruction (2026-10-03): the rules are tested on HOURLY bars, not just
# daily highs/lows, mirroring the Trading robot (ib_server.py, which checks every
# 10 minutes): at each hourly bar CLOSE, if the price is >= TAKE_PROFIT_TRIGGER_SD
# sigma away from the previous daily close IN THE RULE'S DIRECTION and it moved no
# more than TAKE_PROFIT_MAX_STEP_SD sigma FURTHER in that direction since the previous
# bar's close (the one-sided stability test, 1 hour, same as the live robot's lookback; not applied on the day's last hourly bar), an order is placed
# -- ONE per ticker per day (like the robot). If the bar's close is already
# beyond the TAKE_PROFIT_LIMIT_SD sigma level the order rests on the passive
# quote, modelled as filled at that bar's CLOSE; otherwise it is a resting limit at
# previous close x (1 +/- LIMIT sigma) that fills at the first LATER bar of the
# day whose high/low reaches it (at that bar's open if it gapped through), and
# expires unfilled at the close. A day with no hourly bars falls back to the
# daily-bar approximation (limit fills iff the day's high/low reaches it).
TAKE_PROFIT_MAX_STEP_SD = 0.5  # over 1 hour, here and in ib_server.py


def _hourly_by_day(bars):
    """{day: [(open, high, low, close), ...]} in time order from a ticker's
    hourly bars."""
    out = {}
    for b in sorted(bars or [], key=lambda x: x.get("date") or ""):
        d = (b.get("date") or "")[:10]
        o, h, l, c = _f(b.get("open")), _f(b.get("high")), _f(b.get("low")), _f(b.get("close"))
        if d and None not in (o, h, l, c):
            out.setdefault(d, []).append((o, h, l, c))
    return out


# Realistic entry/exit fill (explicit instruction, 2026-10-16): a position
# can't actually be opened or closed at the Friday close that TRIGGERS it --
# the rating/drop isn't known until that bar closes, so the earliest fill is
# the next session, approximated as the average close of its first 3 hourly
# bars (9:30/10:00/11:00 in this data -- see _hourly_by_day -- the closest
# bar-aligned approximation to "the first ~2 hours"). Both _window_series'
# entry and _build_week's own exit repricing (see its own comment) call
# this on "the first trading day after the triggering Friday," whatever
# weekday that actually is (a Monday holiday just makes it Tuesday -- the
# ticker's own daily-bar series decides, not the calendar).
def _session_avg_price(hourly_by_day, day, fallback):
    bars = (hourly_by_day or {}).get(day)
    if bars:
        sample = [c for (_, _, _, c) in bars[:3] if c is not None]
        if sample:
            return sum(sample) / len(sample)
    return fallback  # no hourly bars that day (coverage gap, not a holiday): use the daily close


def _intraday_fill(day_bars, prev_close, sigma, direction, entry=False):
    """Fill price of the rule's order on one day, or None. direction = +1 when
    the rule needs the price to RISE vs the previous close (take-profit on a
    long, entry of a short), -1 when it needs it to FALL (take-profit on a
    short, entry of a long). See the block comment above.
    entry=True (the entry rule, explicit instruction 2026-10-15): a BAND, not
    the take-profit rule's open-ended threshold+limit -- at the first bar
    that is inside [ENTRY_TRIGGER_SD_MIN, ENTRY_TRIGGER_SD_MAX]σ and is not
    still running (stability test), the entry fills at that bar's own close.
    No resting limit: ENTRY_TRIGGER_SD_MAX (0.8σ) sits well inside
    TAKE_PROFIT_LIMIT_SD (1.6σ), so the old "fill at the limit level, or
    wait for a later bar to reach it" mechanics (built for a trigger ABOVE
    the limit level) don't apply here -- a band this tight is itself the
    fill condition. A bar beyond ENTRY_TRIGGER_SD_MAX no longer qualifies
    (already run too far to be a fresh setup) and the scan moves to the
    next bar, which may already be back in band or past it for good."""
    if entry:
        last_close = day_bars[0][0]
        for k, (_, _, _, close) in enumerate(day_bars):
            moved = direction * (close / prev_close - 1)
            stable = k == len(day_bars) - 1 or direction * (close / last_close - 1) < TAKE_PROFIT_MAX_STEP_SD * sigma
            last_close = close
            if ENTRY_TRIGGER_SD_MIN * sigma <= moved <= ENTRY_TRIGGER_SD_MAX * sigma and stable:
                return close
        return None
    level = prev_close * (1 + direction * TAKE_PROFIT_LIMIT_SD * sigma)
    last_close = day_bars[0][0]  # the first bar's "previous hour" price is its own open
    for k, (_, _, _, close) in enumerate(day_bars):
        moved = direction * (close / prev_close - 1)
        # One-sided stability: the price must not have run a further
        # TAKE_PROFIT_MAX_STEP_SD sigma IN THE RULE'S DIRECTION over the last hour
        # (a long entry: not -0.5σ vs the previous hour; a short entry: not +0.5σ).
        # Skipped on the day's last bar (15:00 NY = 21:00 Rome, the final hour).
        stable = k == len(day_bars) - 1 or direction * (close / last_close - 1) < TAKE_PROFIT_MAX_STEP_SD * sigma
        last_close = close
        if moved < TAKE_PROFIT_TRIGGER_SD * sigma or not stable:
            continue
        if direction * (close - level) >= 0:
            return close  # already beyond the limit level: passive quote ~ this bar's close
        for o, h, l, _ in day_bars[k + 1:]:  # resting limit: first later bar that reaches it
            reach = h if direction > 0 else l
            if direction * (reach - level) >= 0:
                return o if direction * (o - level) > 0 else level
        return None  # one order per day: unfilled, expires at the close
    return None


def _position_cum(path, sigma, sign, bars=None, with_exit=False, intraday=None):
    """Cumulative signed P&L from entry at each later bar of `path` [(date,
    close), ...] -- one value per bar after the entry bar -- with the take-
    profit limit applied (see TAKE_PROFIT_LIMIT_SD): each day, a limit at
    the previous close x (1 + sign x TAKE_PROFIT_LIMIT_SD x sigma) fills when
    that day's high (long) / low (short) reaches it -- at the open if it
    gapped through. `bars` = {date: (open, high, low)} for this ticker; a
    day without them falls back to its close reaching the limit. After a fill
    the cumulative P&L stays frozen at the fill; otherwise the position is
    carried to the last bar. with_exit=True returns (cum, exit_index) where
    exit_index is the path index of the take-profit fill day (None if held)."""
    c0 = path[0][1]
    cum = []
    exited = None
    exit_i = None
    for i in range(1, len(path)):
        if exited is not None:
            cum.append(exited)
            continue
        day, close = path[i]
        if sigma:
            if intraday and day in intraday:
                fill = _intraday_fill(intraday[day], path[i - 1][1], sigma, sign)
            else:  # no hourly bars for this day: daily-bar approximation
                limit = path[i - 1][1] * (1 + sign * TAKE_PROFIT_LIMIT_SD * sigma)
                o, h, l = (bars or {}).get(day, (None, None, None))
                reach = (h if sign > 0 else l) if (h is not None and l is not None) else close
                fill = None
                if sign * (reach - limit) >= 0:
                    fill = limit
                    if o is not None and sign * (o - limit) > 0:
                        fill = o
            if fill is not None:
                exited = sign * (fill / c0 - 1)
                exit_i = i
                cum.append(exited)
                continue
        cum.append(sign * (close / c0 - 1))
    return (cum, exit_i) if with_exit else cum


def _position_pnl(path, sigma, sign, bars=None, intraday=None):
    """Signed P&L of one position over its whole hold (the last value of
    _position_cum)."""
    return _position_cum(path, sigma, sign, bars, intraday=intraday)[-1]


# ---- Entry rule overlay (the Trading robot's log-only entry rule) ----------
# Explicit instruction (2026-10-03): positions NOT in the weekly portfolio get
# the robot's entry rule applied in the backtest. Candidates are Strong Buy /
# Strong Sell names that (a) were left out of the portfolio only because the
# file-based daily-move gate fired (the robot replaces that gate by the live
# move test below) -- every other gate must pass -- or (b) were in the portfolio
# but already CLOSED by the take-profit limit (no longer held, so re-enterable
# after the exit day). Rules, approximated with daily bars: portfolio beta
# (week-start portfolio, Positions-page definition) must allow the side (buy
# needs beta < +ENTRY_BETA_BAND, sell needs beta > -band); the net sector /
# industry weight of the week-start portfolio (each leg 100% equal-weight)
# must not exceed +/-ENTRY_SECTOR_NET_LIMIT against the side; industry is
# ASYMMETRIC, +/-ENTRY_INDUSTRY_NET_LIMIT on the long side, +/-ENTRY_INDUSTRY_NET_LIMIT_SHORT
# (tighter) on the short side (mirrors ib_server.py); Growth cohort
# (is_growth_cohort) gets the same symmetric +/-ENTRY_GROWTH_NET_LIMIT
# treatment as sector, checked only for a candidate that's ITSELF in the
# cohort (added 2026-12-12, modules/portfolio_optimizer.py's own
# GROWTH_NET_LIMIT); the trigger / stability / fill
# logic runs on HOURLY bars (see _intraday_fill: a Strong Buy needs the price between
# ENTRY_TRIGGER_SD_MIN and ENTRY_TRIGGER_SD_MAX sigma BELOW the previous close at an
# hourly close, stable vs the previous hour, and fills at that bar's own close; a
# Strong Sell mirrors it upward -- explicit instruction, 2026-10-15, replacing the old
# open-ended TAKE_PROFIT_TRIGGER_SD/_LIMIT_SD threshold+limit for entries specifically;
# take-profit EXITS are unaffected). `cut` (see this function's own docstring) also
# restricts the candidate universe to the top/bottom RESTRICTED_PCT_4/_2 percentile --
# the live robot now always uses the RESTRICTED_PCT_4 ("5% portfolio") cut, widened
# from RESTRICTED_PCT_2 the same day (explicit instruction, 2026-10-15). One entry
# per ticker per week; held to the week's last close (no take-profit on the entered
# position). Sized ENTRY_SIZE_PCT of NAV, added on top of the portfolio.
# NOT modelled: the 3%-of-NAV price cap, integer share rounding, take-profit
# on the entered position, bid/ask spreads.
ENTRY_BETA_BAND = 0.25  # mirrors ib_server.py
ENTRY_SECTOR_NET_LIMIT = 0.05
ENTRY_INDUSTRY_NET_LIMIT = 0.05
ENTRY_INDUSTRY_NET_LIMIT_SHORT = 0.03
# Growth cohort (is_growth_cohort) gets the SAME net-weight treatment as a
# sector group here too -- explicit instruction, 2026-12-12, same move as
# modules/portfolio_optimizer.py's own GROWTH_NET_LIMIT (see its comment):
# nothing previously capped how much of the week-start portfolio could be
# Growth names before letting a new entry in, even though Growth cuts
# across sectors and so wasn't caught by ENTRY_SECTOR_NET_LIMIT either.
# Symmetric, like ENTRY_SECTOR_NET_LIMIT, not industry's asymmetric split.
ENTRY_GROWTH_NET_LIMIT = 0.05
ENTRY_SIZE_PCT = 0.02
ENTRY_TRIGGER_GATES = {"daily_move"}  # reasons the entry rule overrides (replaced by the live move test)
# Entry trigger band (explicit instruction, 2026-10-15), mirrors ib_server.py's
# own ENTRY_TRIGGER_SD_MIN/MAX -- replaces the old open-ended
# TAKE_PROFIT_TRIGGER_SD threshold for entries specifically; take-profit
# EXITS (_position_cum/_intraday_fill's entry=False path) still use
# TAKE_PROFIT_TRIGGER_SD/TAKE_PROFIT_LIMIT_SD unchanged. See
# _intraday_fill's own docstring for the entry=True fill mechanics this
# band drives.
ENTRY_TRIGGER_SD_MIN = 0.2
ENTRY_TRIGGER_SD_MAX = 0.8
ENTRY_THEME_NET_LIMIT = 0.05
_TICKER_THEMES_FILE = os.path.join("data", "ticker_themes.json")


def _load_ticker_themes():
    try:
        with open(_TICKER_THEMES_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


_SYMBOLS_FILE = "symbols.json"


def _load_ticker_sectors():
    """{ticker: [{"industry", "weight"}, ...]} for every active symbol
    with a curated multi-industry split (e.g. SPOT's Communication
    Services / Technology blend) -- same data main.load_sectors reads,
    duplicated here (no shared layer for this app's own
    Python-module/script boundary, same reasoning as every other
    "kept in sync by hand" duplication in this codebase). Applied to
    EVERY archived weekly snapshot, including past ones -- this only
    relabels which broad sector group(s) a ticker's OWN unchanged price
    history/pnl rolls up into, not the pnl itself, so using today's
    curated split retroactively is a label correction, not a rewrite of
    history."""
    try:
        with open(_SYMBOLS_FILE) as f:
            symbols = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        s["symbol"].strip().upper(): s["sectors"]
        for s in symbols
        if s.get("active") == 1 and s.get("symbol") and s.get("sectors")
    }


def _entry_rule_overlay(current_records, rows_by_ticker, paths, ohlc, sigmas, intra=None, cut=None):
    """{"trades": [...], "count", "buys", "sells", "contribution", "daily":
    {date: increment}} for one week, or None when nothing triggered. See the
    block comment above for the rules. `cut` (None = the 10% portfolio, or
    RESTRICTED_PCT_4/_2) restricts the portfolio AND the entry candidates to
    that percentile cut, so the 5% / 2.5% portfolios get their own entries."""
    from modules.sector_groups import sector_weights

    def in_cut(r):
        if cut is None:
            return True
        pct = r.get("pct")
        if pct is None:
            return False
        return pct < cut if r["rating"] in ("Strong Buy", "Buy") or r["group"].startswith("long") else pct >= 1 - cut

    current_records = [r for r in current_records if in_cut(r)]
    members = [r for r in current_records if r["group"] in ("long_strong_buy", "short_strong_sell")]
    longs = [r for r in members if r["group"] == "long_strong_buy"]
    shorts = [r for r in members if r["group"] == "short_strong_sell"]
    if not longs or not shorts:
        return None

    def beta_of(t):
        b = _f(rows_by_ticker.get(t, {}).get("beta"))
        return 1.0 if b is None else b

    beta = (sum(beta_of(r["ticker"]) for r in longs) / len(longs) - sum(beta_of(r["ticker"]) for r in shorts) / len(shorts)) / 2
    buy_ok = beta < ENTRY_BETA_BAND
    sell_ok = beta > -ENTRY_BETA_BAND
    from modules.styles import STYLE_TILT_LIMIT, leg_tilt, load_ticker_styles, style_sign
    styles = load_ticker_styles()
    style_tilt = leg_tilt([r["ticker"] for r in longs], [r["ticker"] for r in shorts], styles)
    themes = _load_ticker_themes()
    sector_net, industry_net, theme_net = {}, {}, {}
    growth_net = 0.0
    for leg, sgn in ((longs, 1.0), (shorts, -1.0)):
        for r in leg:
            row = rows_by_ticker.get(r["ticker"], {})
            ind = row.get("sector") or ""
            w = sgn / len(leg)
            for th in themes.get(r["ticker"], []):
                theme_net[th] = theme_net.get(th, 0.0) + w
            industry_net[ind] = industry_net.get(ind, 0.0) + w
            # A ticker with a curated multi-industry split (e.g. SPOT's
            # Communication Services / Technology blend -- see
            # sector_groups.sector_weights) contributes its net weight
            # fractionally to EACH group it straddles, rather than being
            # assigned wholly to one; weights sum to 1.0 per ticker so
            # this doesn't change total gross exposure.
            for sg, sw in sector_weights(row).items():
                sector_net[sg] = sector_net.get(sg, 0.0) + w * sw
            if is_growth_cohort(row):
                growth_net += w

    trades = []
    for r in current_records:
        if r["rating"] not in ("Strong Buy", "Strong Sell"):
            continue
        is_long = r["rating"] == "Strong Buy"
        path = paths.get(r["ticker"])
        sigma = sigmas.get(r["ticker"])
        if not path or not sigma or len(path) < 2:
            continue
        if r["group"] in ("long_blocked", "short_blocked"):
            if not r["blockedBy"] or not set(r["blockedBy"]) <= ENTRY_TRIGGER_GATES:
                continue
            first_day = 1
        elif r["group"] in ("long_strong_buy", "short_strong_sell") and r.get("exitDate"):
            first_day = next(i for i, (d, _) in enumerate(path) if d == r["exitDate"]) + 1
        else:
            continue
        if (is_long and not buy_ok) or (not is_long and not sell_ok):
            continue
        row = rows_by_ticker.get(r["ticker"], {})
        ind = row.get("sector") or ""
        ind_w = industry_net.get(ind, 0.0)
        sec_w = sum(sw * sector_net.get(sg, 0.0) for sg, sw in sector_weights(row).items())
        if is_long and (sec_w > ENTRY_SECTOR_NET_LIMIT or ind_w > ENTRY_INDUSTRY_NET_LIMIT):
            continue
        if not is_long and (sec_w < -ENTRY_SECTOR_NET_LIMIT or ind_w < -ENTRY_INDUSTRY_NET_LIMIT_SHORT):
            continue
        if is_growth_cohort(row):
            if is_long and growth_net > ENTRY_GROWTH_NET_LIMIT:
                continue
            if not is_long and growth_net < -ENTRY_GROWTH_NET_LIMIT:
                continue
        th_w = [theme_net.get(th, 0.0) for th in themes.get(r["ticker"], [])]
        if (is_long and any(w > ENTRY_THEME_NET_LIMIT for w in th_w)) or (not is_long and any(w < -ENTRY_THEME_NET_LIMIT for w in th_w)):
            continue
        push = style_sign(styles.get(r["ticker"])) * (1 if is_long else -1)  # how this entry moves the tilt
        if push * style_tilt > STYLE_TILT_LIMIT:
            continue
        side = 1 if is_long else -1
        for i in range(first_day, len(path)):
            day, close = path[i]
            prev_close = path[i - 1][1]
            day_bars = (intra(r["ticker"]) or {}).get(day) if intra else None
            if day_bars:
                fill = _intraday_fill(day_bars, prev_close, sigma, -side, entry=True)  # an entry needs the OPPOSITE move
                if fill is None:
                    continue
            else:
                # No hourly bars that day: daily-bar approximation. The band
                # (ENTRY_TRIGGER_SD_MIN/MAX) has no high/low-reach equivalent
                # without an intraday path -- a daily high/low can't say
                # whether the move was still inside the band when it got
                # there or had already blown through it -- so this uses the
                # day's own CLOSE directly, same as _intraday_fill's entry
                # path uses a bar's close (explicit instruction, 2026-10-15,
                # replacing the old trigger/limit-level open/high/low logic,
                # built for a threshold ABOVE the limit level, which the
                # tighter band is not).
                moved = -side * (close / prev_close - 1) / sigma
                if not (ENTRY_TRIGGER_SD_MIN <= moved <= ENTRY_TRIGGER_SD_MAX):
                    continue
                fill = close
            pnl = side * (path[-1][1] / fill - 1)
            increments = {day: ENTRY_SIZE_PCT * side * (close / fill - 1)}
            for j in range(i + 1, len(path)):
                increments[path[j][0]] = ENTRY_SIZE_PCT * side * (path[j][1] / path[j - 1][1] - 1)
            trades.append({"ticker": r["ticker"], "side": "BUY" if is_long else "SELL", "date": day,
                           "fill": round(fill, 4), "pnl": round(pnl, 6), "increments": increments,
                           "source": "daily-move gate" if r["group"].endswith("blocked") else "after take-profit exit"})
            break
    if not trades:
        return None
    daily = {}
    for t in trades:
        for d, v in t["increments"].items():
            daily[d] = daily.get(d, 0.0) + v
    return {
        "trades": [{k: v for k, v in t.items() if k != "increments"} for t in trades],
        "count": len(trades),
        "buys": sum(t["side"] == "BUY" for t in trades),
        "sells": sum(t["side"] == "SELL" for t in trades),
        "contribution": round(sum(ENTRY_SIZE_PCT * t["pnl"] for t in trades), 6),
        "portfolioBeta": round(beta, 3),
        "daily": {d: round(v, 6) for d, v in daily.items()},
    }


def _add_entry_overlay_to_daily(daily, overlay, key="portfolio"):
    """Replaces series[key] (portfolio / portfolioRestricted4 / ...) with its
    daily returns plus the entry-rule trades' P&L on top (same rebase-to-
    previous-day as the other series). `daily` = this week's {"dates",
    "series"} (mutated)."""
    base = daily["series"].get(key)
    if not base:
        return
    increments, cum = [], 0.0
    for r in base:  # recover the additive increments from the rebased returns
        d = r * (1.0 + cum)
        increments.append(d)
        cum += d
    out, cum = [], 0.0
    for date_, d in zip(daily["dates"], increments):
        d += overlay["daily"].get(date_, 0.0)
        out.append(round(d / (1.0 + cum), 6))
        cum += d
    daily["series"][key] = out


_BENCHMARK_SHORT_TICKER = "SPY"


def _benchmark_short_increments(path, dates):
    """Daily P&L increments for a passive SHORT position in `path` (the
    benchmark's own close path, same shape as a ticker's trimmed window --
    see _window_series), aligned to `dates` (the week's already-widened
    business-day axis, see _daily_series). A date with no bar (the
    benchmark's own path doesn't cover it, or it's a holiday already
    zero-filled upstream) carries the last known cumulative value forward,
    same convention as _daily_series' own cum_at, so this leg lines up
    with the other legs without reopening a holiday gap. None when there's
    no usable path (e.g. the benchmark's own price history doesn't reach
    back this far)."""
    if not path or len(path) < 2:
        return None
    baseline = path[0][1]
    if not baseline:
        return None
    by_date = {d: c for d, c in path[1:]}
    increments = {}
    prev_cum = 0.0
    for d in dates:
        close = by_date.get(d)
        cum = -(close / baseline - 1.0) if close is not None else prev_cum
        increments[d] = cum - prev_cum
        prev_cum = cum
    return increments


def _apply_long_short_spy(target, closes, entry_cutoff, exit_cutoff):
    """Adds the `portfolioLongShortSPY` daily series + its weekly {return,
    count} to `target` (either the actual-rating `result` or its
    `currentModel` counterfactual -- both the Weekly tab's accessors and
    BacktestDailyTable read off currentModel specifically, so this is
    called for both, same as the entry-rule overlay just below). No-op
    if `target` has no daily series yet (e.g. no price coverage this
    week) or the benchmark has no usable path."""
    if not target.get("daily"):
        return
    spy_path = _window_series(closes.get(_BENCHMARK_SHORT_TICKER), entry_cutoff, exit_cutoff)
    spy_trimmed = spy_path[: HOLDING_TRADING_DAYS + 1] if spy_path else None
    spy_increments = _benchmark_short_increments(spy_trimmed, target["daily"]["dates"])
    _add_long_short_benchmark_to_daily(target["daily"], "long_strong_buy", spy_increments, "portfolioLongShortSPY")
    # Weekly tab's own return for this portfolio: compounding the daily
    # series just built reproduces the week's return exactly, same
    # convention as the entry-rule overlay below (see that loop's own
    # comment) -- not a second, independent calculation.
    series = target["daily"]["series"].get("portfolioLongShortSPY")
    if series:
        total = 1.0
        for x in series:
            total *= 1.0 + x
        target["portfolioLongShortSPY"] = {
            "return": round(total - 1.0, 6),
            "count": target["groups"]["long_strong_buy"]["count"],
        }


def _add_long_short_benchmark_to_daily(daily, long_key, benchmark_increments, out_key):
    """New series `out_key` = `long_key`'s own leg (equal-weight 100%) plus
    a 100% SHORT position in the benchmark (`benchmark_increments`, from
    _benchmark_short_increments) -- "go long the stock-picked book, short
    the index" (explicit instruction, 2026-12-03), same equal-weight/
    leg-balanced convention as portfolio's own long+short combination.
    `daily` = this week's {"dates", "series"} (mutated)."""
    base = daily["series"].get(long_key)
    if not base or benchmark_increments is None:
        return
    increments, cum = [], 0.0
    for r in base:  # recover the additive increments from the rebased returns
        d = r * (1.0 + cum)
        increments.append(d)
        cum += d
    out, cum = [], 0.0
    for date_, d in zip(daily["dates"], increments):
        d += benchmark_increments.get(date_, 0.0)
        out.append(round(d / (1.0 + cum), 6))
        cum += d
    daily["series"][out_key] = out


_REIT_FFO_FILE = os.path.join("data", "eulerpool", "reit_ffo.json")
_FFO_FILING_LAG_DAYS = 90  # an annual report is assumed public this long after its fiscal year end
_MIN_PRICE = 8  # main.MIN_PRICE (not imported: main imports this module)
_reit_ffo_cache = {}


def _apply_reit_ffo_asof(rows, as_of):
    if "ffo" not in _reit_ffo_cache:
        _reit_ffo_cache["ffo"] = _load_json_or_empty(_REIT_FFO_FILE)
    cutoff = (as_of - timedelta(days=_FFO_FILING_LAG_DAYS)).isoformat()
    hist = {t: [h for h in v if h["period"] <= cutoff] for t, v in _reit_ffo_cache["ffo"].items()}
    derive.reconcile_reit_ffo({r["ticker"]: r for r in rows if r.get("ticker")}, hist, only_existing=True)


_XBRL_FACTS_FILE = os.path.join("data", "sec", "xbrl", "company_facts.json")
# Same assumption _FFO_FILING_LAG_DAYS already makes for REIT FFO -- company_facts.json's
# own _annual_facts (modules.sec_edgar) only keeps {end, val, fy} per point, discarding the
# real `filed` date, so there's no exact filing date to truncate on here either. A 10-K is
# assumed public this long after its own fiscal year end.
_XBRL_FILING_LAG_DAYS = 90
_xbrl_cache = {}


def _apply_sec_fundamentals_asof(rows, as_of):
    """roe/roa/priceToBook's SEC-XBRL blend leg (derive.reconcile_sec_fundamentals),
    using only the fiscal years that were public by this week -- same no-lookahead
    shape as _apply_reit_ffo_asof right above. roa/priceToBook themselves don't exist
    at all in any archived week's own CSV (brand new, added 2026-12-06) -- the yfinance
    half of the blend starts out missing for every week older than today, so this only
    has an effect, for those two, from the day they were actually added forward; roe's
    own yfinance leg DOES exist in every archived week, so this is the one of the three
    that genuinely changes for already-backtested history."""
    if "facts" not in _xbrl_cache:
        _xbrl_cache["facts"] = _load_json_or_empty(_XBRL_FACTS_FILE)
    cutoff = (as_of - timedelta(days=_XBRL_FILING_LAG_DAYS)).isoformat()
    trunc = {
        ticker: {series: [p for p in points if (p.get("end") or "") <= cutoff] for series, points in entry.items()}
        for ticker, entry in _xbrl_cache["facts"].items()
    }
    derive.reconcile_sec_fundamentals({r["ticker"]: r for r in rows if r.get("ticker")}, trunc)




def _build_week(week_iso, csv_path, closes, daily_history=None, hourly_history=None, prev_holdings=None):
    """prev_holdings (explicit instruction, 2026-10-21): {ticker: ('long' |
    'short', date, close)} -- the ACTUAL model's gated long_strong_buy/
    short_strong_sell members as of the END of the PREVIOUS week (that
    week's own last priced bar, normally its Friday close) -- see
    build_backtest's loop, which threads this week to week. A ticker
    that's STILL on the same gated side this week (checked below, before
    its price path is built) was never really closed out and re-opened at
    Monday's session average -- it continues from last week's own Friday
    close instead, see _window_series' own continuation param. A side
    FLIP (long last week, short this week, or vice versa) or dropping out
    of the gated book entirely still gets a fresh Monday-morning entry,
    same as a brand new name -- that's a real close-and-reopen, not a
    continuation. This is intentionally based on the ACTUAL (archived)
    model only, not each of actual/currentModel independently -- the two
    models share one price path per ticker (see the comment below), and
    "was this really held going into the weekend" is a fact about the
    real portfolio, not the rescored counterfactual."""
    screen_date = date.fromisoformat(week_iso)
    entry_cutoff = week_iso
    # Generous calendar buffer (holidays + weekends can eat up to ~4 extra
    # calendar days out of 5 trading days) -- _window_series just needs an
    # outer bound to stop scanning at; the actual holding length is
    # enforced exactly below by trimming to HOLDING_TRADING_DAYS bars,
    # not by this cutoff. Explicit instruction: hold exactly 5 TRADING
    # days (not the old "7 calendar days," which drifted between 3 and 5
    # trading days depending on where the weekend/a holiday fell).
    exit_cutoff = (screen_date + timedelta(days=12)).isoformat()
    # Bug fix, 2026-10-29: _earnings_blocks (and the other exit_cutoff-
    # dependent gates) must NOT be checked against the 12-day scan buffer
    # above -- that's a loose outer bound for _window_series only, not the
    # real ~5-trading-day holding window, and using it let an earnings
    # date up to 12 calendar days out wrongly block a position that would
    # already be closed (confirmed live: DEC blocked for its Nov-4
    # earnings on a week whose actual 5-trading-day exit was Oct-30,
    # because exit_cutoff reached all the way to Nov-4). gate_exit_cutoff
    # approximates the real exit before any ticker's price path exists
    # yet (used only for the pre-pass continuation check below); each
    # ticker's own _records_for gate check instead uses its OWN trimmed
    # path's real last bar (see "gate_exit = path[-1][0]" below), which is
    # exact rather than an approximation.
    gate_exit_cutoff = (screen_date + timedelta(days=7)).isoformat()

    with open(csv_path, newline="") as f:
        rows = list(csv.DictReader(f))

    ticker_sectors = _load_ticker_sectors()
    for row in rows:
        sectors = ticker_sectors.get((row.get("ticker") or "").strip().upper())
        if sectors:
            row["sectors"] = sectors

    # Equity REITs on FFO per share (derive.reconcile_reit_ffo), using only the fiscal years
    # that were public by this week -- the snapshots themselves still carry GAAP EPS.
    _apply_reit_ffo_asof(rows, screen_date)
    # roe/roa/priceToBook's SEC-XBRL blend leg, same no-lookahead treatment.
    _apply_sec_fundamentals_asof(rows, screen_date)

    if daily_history is not None and hourly_history is not None:
        _recompute_momentum_asof(rows, week_iso, daily_history, hourly_history)

    # Each ticker's price path is computed ONCE and shared by both models
    # below -- it depends only on the ticker/dates, not on which rating
    # classifies it (long vs short, which flips the pnl sign, is applied
    # per-model in _records_for).
    paths = {}
    sigmas = {}
    hourly_cache = {}

    def intra(ticker):
        """{day: hourly bars} for a ticker (built once), or None without hourly data."""
        if hourly_history is None:
            return None
        if ticker not in hourly_cache:
            hourly_cache[ticker] = _hourly_by_day(hourly_history.get(ticker))
        return hourly_cache[ticker] or None
    # {ticker: {date: (open, high, low)}} for the take-profit limit fill check
    ohlc = {}
    if daily_history:
        for t, bars in daily_history.items():
            ohlc[t] = {
                (b.get("date") or "")[:10]: (_f(b.get("open")), _f(b.get("high")), _f(b.get("low")))
                for b in bars or []
            }
    # Pre-pass: this week's ACTUAL-rating group, decided from `row` alone
    # (the same gate functions _records_for calls later, just run early --
    # cheap, and none of them need a price path) -- purely so the
    # continuation check below can tell "still gated the same side" BEFORE
    # the price path (whose own baseline that answer decides) gets built.
    actual_group_now = {}
    for row in rows:
        ticker = row.get("ticker")
        if ticker:
            actual_group_now[ticker], _ = _group_for(row.get("rating"), row, entry_cutoff, gate_exit_cutoff)

    for row in rows:
        ticker = row.get("ticker")
        if not ticker:
            continue
        continuation = None
        prev = (prev_holdings or {}).get(ticker)
        if prev:
            prev_side, prev_date, prev_close = prev
            now_group = actual_group_now.get(ticker)
            if (prev_side == "long" and now_group == "long_strong_buy") or (
                prev_side == "short" and now_group == "short_strong_sell"
            ):
                continuation = (prev_date, prev_close)
        path = _window_series(closes.get(ticker), entry_cutoff, exit_cutoff, intra(ticker), continuation=continuation)
        if path:
            # Entry bar (Monday morning, session-avg price) + up to
            # HOLDING_TRADING_DAYS (5) bars after it -- Monday's own close,
            # then Tue/Wed/Thu/Fri's -- i.e. Monday through Friday's closing
            # prices, the calendar week the screen's own Friday leads into.
            # If fewer are actually available (short data at the edge of
            # the cache), use what's there rather than dropping the ticker.
            # No exit repricing (explicit instruction, 2026-10-21: reverses
            # the 2026-10-16 change that repriced the exit bar to the
            # FOLLOWING Monday's own session-avg, which shifted the whole
            # week's measured performance a day late -- Tuesday through the
            # next Monday instead of Monday through Friday -- and only
            # looked right because an unbroken hold's legs still chained
            # seamlessly week to week. The week's performance is just
            # Friday's own closing price now, same look-ahead risk the
            # entry fix still avoids on the OPEN side (a position is never
            # assumed fillable at its own trigger bar's close), but on the
            # exit side the position is already open and already rated, so
            # there's no rating-not-known-yet to protect against.
            trimmed = path[: HOLDING_TRADING_DAYS + 1]
            paths[ticker] = trimmed
            sigmas[ticker] = _entry_sigma(closes.get(ticker), path[0][0])

    def _records_for(rating_of, pct_of):
        records = []
        for row in rows:
            path = paths.get(row.get("ticker"))
            if not path:
                continue
            # Exact real exit for THIS ticker's gates (earnings etc.) --
            # path's own last bar, already trimmed to HOLDING_TRADING_DAYS
            # -- not the loose 12-day scan buffer (see gate_exit_cutoff's
            # own comment above for why that was wrong).
            gate_exit = path[-1][0]
            group, reasons = _group_for(rating_of(row), row, entry_cutoff, gate_exit)
            if group is None:
                continue
            sign = -1.0 if group.startswith("short") else 1.0  # long_* and hold both held long
            cum, exit_i = _position_cum(path, sigmas.get(row["ticker"]), sign, ohlc.get(row["ticker"]), with_exit=True,
                                        intraday=intra(row["ticker"]))
            records.append({
                "exitDate": path[exit_i][0] if exit_i is not None else None,
                "ticker": row["ticker"],
                "rating": rating_of(row),
                "group": group,
                "blockedBy": reasons,
                "sector": row.get("sector") or None,
                "sectors": row.get("sectors"),
                # Growth cohort (is_growth_cohort: revenueGrowth > 20% AND
                # negative current EV/EBITDA) cuts ACROSS the broad sector
                # groups above -- a ticker can be e.g. Technology AND
                # Growth at once -- so this is a separate flag, not a
                # replacement for sector/sectors, and the By-sector
                # breakdown adds it as its own extra row rather than
                # folding it into one bucket (explicit instruction,
                # 2026-12-12).
                "isGrowthCohort": is_growth_cohort(row),
                "pnl": cum[-1],
                # cumByDate is keyed off path[1:] only (not path[0], the
                # baseline bar) -- for a fresh entry, path[1] is Monday's own
                # close (same calendar date as path[0]'s Monday-morning
                # average), so Monday still gets a real row here, just via
                # path[1] rather than an explicit path[0] placeholder (that
                # placeholder was removed, 2026-10-21: for a CONTINUATION
                # entry path[0] is last week's own Friday, a date that must
                # NOT leak into this week's own date axis).
                "cumByDate": {d: v for (d, _), v in zip(path[1:], cum)},
                "pct": pct_of(row),
            })
        return records

    # Actual model's percentile isn't archived, but is reconstructable
    # from the archived `score` column directly -- no rescoring needed,
    # unlike the rating itself.
    actual_pct = _percentile_ranks(
        [(r["ticker"], _f(r.get("score"))) for r in rows if r.get("ticker") and _f(r.get("score")) is not None]
    )
    actual_records = _records_for(lambda row: row.get("rating"), lambda row: actual_pct.get(row.get("ticker")))
    rescored, current_pct = _rescore_current_model(rows)
    current_records = _records_for(lambda row: rescored.get(row.get("ticker")), lambda row: current_pct.get(row.get("ticker")))

    result = {
        "week": week_iso,
        # p[1] (not p[0]) -- p[0] is the path's BASELINE bar, which for a
        # continuation entry is last week's own Friday, not this week's
        # Monday (see _window_series' continuation param). p[1] is always
        # this week's Monday close regardless, continuation or not.
        "entryDate": min((p[1][0] for p in paths.values() if len(p) > 1), default=None),
        "exitDate": max((p[-1][0] for p in paths.values()), default=None),
    }
    result.update(_summarize(actual_records))
    _apply_long_short_spy(result, closes, entry_cutoff, exit_cutoff)
    result["currentModel"] = _summarize(current_records)
    _apply_long_short_spy(result["currentModel"], closes, entry_cutoff, exit_cutoff)
    by_ticker = {r["ticker"]: r for r in rows if r.get("ticker")}
    for key, cut, field in (("portfolio", None, "entryRule"), ("portfolioRestricted4", RESTRICTED_PCT_4, "entryRuleRestricted4"),
                            ("portfolioRestricted2", RESTRICTED_PCT_2, "entryRuleRestricted2")):
        overlay = _entry_rule_overlay(current_records, by_ticker, paths, ohlc, sigmas, intra, cut)
        if overlay:
            result["currentModel"][field] = overlay
            if result["currentModel"].get("daily"):
                _add_entry_overlay_to_daily(result["currentModel"]["daily"], overlay, key)
            # The Weekly tab shows the same portfolio WITH its entries: the week's
            # return = the compounded daily series just rebuilt (equal to the old
            # figure when no entry trades fired).
            series = (result["currentModel"].get("daily") or {}).get("series", {}).get(key)
            if series and result["currentModel"].get(key):
                total = 1.0
                for x in series:
                    total *= 1.0 + x
                result["currentModel"][key]["returnWithoutEntries"] = result["currentModel"][key]["return"]
                result["currentModel"][key]["return"] = round(total - 1.0, 6)
    # Carry-forward state for NEXT week's own continuation check (see this
    # function's own prev_holdings docstring) -- the ACTUAL model's gated
    # members only, keyed by ticker, each with the side and that ticker's
    # own last priced bar (normally this week's Friday close, but whatever
    # `paths` actually ended on if data ran short).
    next_holdings = {}
    for r in actual_records:
        if r["group"] in ("long_strong_buy", "short_strong_sell"):
            p = paths.get(r["ticker"])
            if p:
                side = "long" if r["group"] == "long_strong_buy" else "short"
                next_holdings[r["ticker"]] = (side, p[-1][0], p[-1][1])
    return result, next_holdings


def _load_json_or_empty(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _scoring_model(row):
    """Which of score_rows' five weight columns this archived row would
    have picked, same predicates/order score_rows itself uses -- so the
    per-model IC breakdown (factor_rank_ic) buckets each observation
    exactly the way that ticker was actually scored that week."""
    sector = row.get("sector")
    if is_financials_sector(sector):
        return "Financials"
    if is_utilities_sector(sector):
        return "Utilities"
    if is_biotech_sector(sector):
        return "Biotech"
    if is_growth_cohort(row):
        return "Growth"
    return "Standard"


def _week_factor_ranks(week_iso, csv_path, daily_history, yf_grade_events=None):
    """{factor_key: {ticker: rank}} for every scored ticker in this one
    archived week -- shared reconstruction used by both factor_rank_ic
    (paired against forward return) and factor_rank_correlation (paired
    factor vs. factor), so neither duplicates it. factor_rank is
    modules.scoring.compute_factor_ranks' own 0 (best)..1 (worst) scale.
    Most factors read straight off the archived columns (no re-derivation,
    same caveats _rescore_current_model's own docstring already
    documents: simReturn/forecastReturn/sentiment/insiders/short-interest
    aren't archived per-week and come back as a constant "missing" rank
    for every ticker that week, which can only wash a real factor's IC/
    correlation toward zero, never manufacture one) -- EXCEPT
    sectorRelStrength, which never existed in any archived snapshot before
    this factor was added, so it's recomputed here from daily_history
    truncated to <= week_iso (same no-lookahead technique
    _recompute_momentum_asof uses), the only way it can be checked
    against weeks that predate it at all.

    analyst_yf is a SECOND such exception (2026-12-13): unlike Eulerpool's
    own grade history (only ever fetched as a present-day snapshot, so a
    past week's analystConsensus column is the only record of what it
    looked like back then), yfinance's own upgrades_downgrades carries
    REAL per-event dates going back years -- the same raw history fetched
    today already covers every past backtest week. So rather than reading
    the archived analystConsensusYf column (which doesn't exist before
    the week this factor was added, same gap as every other newly-added
    archived field), this factor is recomputed AS OF week_iso whenever
    `yf_grade_events` is passed in: each ticker's events are first
    truncated to date <= week_iso (no-lookahead -- a grade issued after
    this week isn't known yet) before scoring.consensus_score_from_events
    is called with today=week_iso's own cutoff, giving a real factor_rank
    for every archived week this history already reaches back to, not
    just weeks going forward. Falls back to the archived column when
    `yf_grade_events` isn't supplied (callers that don't have the raw
    statements file handy)."""
    screen_date = date.fromisoformat(week_iso)
    with open(csv_path, newline="") as f:
        rows = list(csv.DictReader(f))
    _apply_reit_ffo_asof(rows, screen_date)
    _apply_sec_fundamentals_asof(rows, screen_date)
    daily_trunc = {t: [b for b in bars if (b.get("date") or "")[:10] <= week_iso] for t, bars in daily_history.items()}
    derive.reconcile_sector_relative_strength({r["ticker"]: r for r in rows if r.get("ticker")}, daily_trunc)

    def scored(r):
        if _f(r.get("score")) is not None:
            return True
        return r.get("earningsBasis") == "FFO" and (_f(r.get("forwardPE")) or 0) > 0 and (_f(r.get("price")) or 0) >= _MIN_PRICE

    scorable = [(r["ticker"], r) for r in rows if r.get("ticker") and scored(r)]
    if not scorable:
        return {}, []
    # analystConsensus/sentimentScore/institutionalScore/fairValueUpside/
    # guidanceDirection are all archived now (main.py's _with_short_interest
    # writes each straight from the same score dict score_rows was handed,
    # see that function's own comment) -- reconstructed here the same way,
    # so a week archived AFTER each column was added gets a real factor_rank
    # instead of "missing" for every ticker. A week archived BEFORE still
    # comes back empty for whichever of these it predates -- nothing to
    # reconstruct from a column that didn't exist yet.
    def _scores(field, cast=_f):
        return {t: cast(r.get(field)) for t, r in scorable if r.get(field) not in (None, "")}

    # short_interest_rank/short_volume_ratio_rank read {ticker: {pctOfFloat,
    # daysToCover, changePercent, shortVolumeRatio}} -- scoring.
    # load_short_interest_scores' own key names, which DON'T match the
    # archived CSV's "short"-prefixed column names
    # (shortPctOfFloatFinra/shortDaysToCover/shortChangePercent/
    # shortVolumeRatio -- see SCREEN_ONLY_FIELDNAMES in main.py). Every
    # historical week was coming back with a constant "missing" rank for
    # those two factors even though three of the four columns were
    # archived all along -- just under the wrong keys for this lookup.
    # Remapped here (explicit instruction, 2026-10-31) the same way
    # analystConsensus/etc. above are reconstructed, so both factors get
    # a real factor_rank from every week that has these columns instead
    # of silently washing out to a null IC.
    short_interest_scores = {
        t: {
            "pctOfFloat": _f(r.get("shortPctOfFloatFinra")),
            "daysToCover": _f(r.get("shortDaysToCover")),
            "changePercent": _f(r.get("shortChangePercent")),
            "shortVolumeRatio": _f(r.get("shortVolumeRatio")),
        }
        for t, r in scorable
    }

    if yf_grade_events:
        truncated = {
            t: [e for e in (events or []) if (e.get("date") or "") <= week_iso]
            for t, events in yf_grade_events.items()
        }
        consensus_scores_yf = consensus_score_from_events(truncated, today=screen_date)
    else:
        consensus_scores_yf = _scores("analystConsensusYf")

    ranks_by_factor = compute_factor_ranks(
        scorable,
        consensus_scores=_scores("analystConsensus"),
        consensus_scores_yf=consensus_scores_yf,
        sentiment_scores=_scores("sentimentScore"),
        institutional_scores=_scores("institutionalScore"),
        fair_value_scores=_scores("fairValueUpside"),
        guidance_scores=_scores("guidanceDirection", cast=lambda v: v),
        short_interest_scores=short_interest_scores,
        option_scores=_scores("optionScore"),
    )
    return ranks_by_factor, scorable


def _week_factor_observations(
    week_iso, csv_path, closes, daily_history, hold_days=None, exit_window_days=12, require_full_hold=False,
    yf_grade_events=None,
):
    """[(factor_rank_0_to_1, forward_return, model), ...] for every (scored
    ticker, factor) pair in this one week's archived snapshot, reusing the
    same price path (_window_series, a hold_days-trading-day hold starting
    the first session after the screen date) the rest of the backtest
    prices every position with -- so "forward return" here means exactly
    what it means everywhere else in this file, not a separate
    close-to-close shortcut. Ranks come from _week_factor_ranks (see its
    own docstring for the reconstruction/caveats).

    hold_days/exit_window_days default to HOLDING_TRADING_DAYS/12 (the
    backtest's own 5-trading-day weekly hold, require_full_hold=False --
    a short/partial path, e.g. the most recent week with only a few
    sessions elapsed so far, still counts on whatever's available) --
    factor_rank_ic_monthly passes a wider pair (21 trading days / 40
    calendar days) AND require_full_hold=True instead, to measure the same
    factors over a ~1-month horizon rather than 1 week: a month-long hold
    that got cut short by the data not having caught up yet would be a
    PARTIAL return mislabeled as a full month's, not a like-for-like
    comparison across weeks the way a slightly-short weekly hold already
    tolerates, so those get dropped outright rather than counted short.
    exit_window_days just needs to be wide enough in CALENDAR days to
    contain hold_days TRADING days, with some slack for weekends/
    holidays."""
    hold_days = HOLDING_TRADING_DAYS if hold_days is None else hold_days
    screen_date = date.fromisoformat(week_iso)
    entry_cutoff = week_iso
    exit_cutoff = (screen_date + timedelta(days=exit_window_days)).isoformat()
    ranks_by_factor, scorable = _week_factor_ranks(week_iso, csv_path, daily_history, yf_grade_events)
    if not scorable:
        return []
    min_len = (hold_days + 1) if require_full_hold else 2
    out = []
    for ticker, _row in scorable:
        path = _window_series(closes.get(ticker), entry_cutoff, exit_cutoff)
        if not path:
            continue
        trimmed = path[: hold_days + 1]
        if len(trimmed) < min_len or not trimmed[0][1]:
            continue
        forward_return = trimmed[-1][1] / trimmed[0][1] - 1.0
        model = _scoring_model(_row)
        for factor, ranks in ranks_by_factor.items():
            rank = ranks.get(ticker)
            if rank is not None:
                out.append((factor, rank, forward_return, model))
    return out


def _spearman(xs, ys):
    """Spearman rank correlation (Pearson on each side's own ranks, ties
    averaged) between two equal-length lists, or None if either side has
    no variance to correlate."""
    def pct_ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            avg_rank = (i + j) / 2.0
            for k in range(i, j + 1):
                ranks[order[k]] = avg_rank
            i = j + 1
        return ranks

    rx, ry = pct_ranks(xs), pct_ranks(ys)
    n = len(rx)
    mx, my = sum(rx) / n, sum(ry) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy) ** 0.5


def _weighted_spearman(xs, ys, weights):
    """Like _spearman (Pearson on each side's own percentile ranks, ties
    averaged), but a WEIGHTED Pearson correlation instead of a plain one
    -- see factor_rank_ic's own docstring for why. None if the weighted
    variance on either side is zero (same degenerate case _spearman
    itself guards against)."""
    def pct_ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            avg_rank = (i + j) / 2.0
            for k in range(i, j + 1):
                ranks[order[k]] = avg_rank
            i = j + 1
        return ranks

    rx, ry = pct_ranks(xs), pct_ranks(ys)
    total_w = sum(weights)
    if total_w <= 0:
        return None
    mx = sum(w * x for w, x in zip(weights, rx)) / total_w
    my = sum(w * y for w, y in zip(weights, ry)) / total_w
    sxy = sum(w * (x - mx) * (y - my) for w, x, y in zip(weights, rx, ry))
    sxx = sum(w * (x - mx) ** 2 for w, x in zip(weights, rx))
    syy = sum(w * (y - my) ** 2 for w, y in zip(weights, ry))
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy) ** 0.5


FACTOR_IC_MIN_OBS = 20  # below this, one factor's IC is too noisy on this sample to show -- lowered
# from 50 (explicit instruction, 2026-11-22) so the Growth model's own weekly
# IC can populate at all: its scored-ticker count (after the forward-PE gate
# excludes most of the cohort -- see is_growth_cohort's own docstring) runs
# 27-38/week, never clearing 50, so byModel.Growth read None/n=0 for every
# factor regardless of the underlying signal. 20 still screens out a single-
# digit-ticker week, just not this whole model.


SCORING_MODELS = ("Standard", "Financials", "Utilities", "Growth", "Biotech")


FACTOR_IC_MIN_WEEKS = 1  # below this many weeks, even the mean IC itself is hidden
# A t-stat needs >=2 weeks (stdev of one value is undefined) -- lowered
# from 3, explicit instruction 2026-12-12, so a brand-new factor (e.g.
# optionScore, archived for the first time this week) shows its single-
# week IC right away instead of waiting for 3 weeks to accumulate. The
# mean IC at n=1 is real (just one week's worth, noisy, no significance
# test yet) rather than withheld entirely.
FACTOR_IC_T_STAT_MIN_WEEKS = 2


def _ic_entry(label, weekly_ics):
    """{"label", "ic", "t", "n"} for one factor's (or factor/model's) list
    of PER-WEEK tail-weighted IC values -- mean and a one-sample t-test on
    that list (n = weeks, not tickers). ic is None below
    FACTOR_IC_MIN_WEEKS weeks with enough observations that week to even
    compute one; t stays None below FACTOR_IC_T_STAT_MIN_WEEKS (a stdev,
    and so a t-stat, needs at least 2 data points)."""
    n = len(weekly_ics)
    if n < FACTOR_IC_MIN_WEEKS:
        return {"label": label, "ic": None, "t": None, "n": n}
    mean = statistics.mean(weekly_ics)
    t = None
    if n >= FACTOR_IC_T_STAT_MIN_WEEKS:
        sd = statistics.stdev(weekly_ics)
        se = sd / math.sqrt(n) if sd else None
        t = (mean / se) if se else None
    return {"label": label, "ic": round(mean, 4), "t": round(t, 2) if t is not None else None, "n": n}


def factor_rank_ic(history_dir, closes, daily_history, yf_grade_events=None):
    """{factor_key: {"label", "ic", "t", "n", "byModel": {model: {"ic",
    "t", "n"}}}} -- per-factor IC at the backtest's own 5-trading-day
    hold, using a WEIGHTED Spearman rank correlation (_weighted_spearman)
    computed WITHIN each archived week separately and then averaged
    across weeks (plus a one-sample t-test on that per-week list), NOT a
    plain Spearman pooled raw across weeks -- explicit instruction,
    2026-11-16, REPLACING this function's own earlier method (plain,
    unweighted, pooled-across-weeks) for two independent reasons found
    live in this project's own investigation:

    1. Pooling raw (rank, forward_return) pairs across weeks before
       correlating can get contaminated by a week-level common factor (a
       sector-wide swing some weeks weren't others), inflating or
       deflating the pooled number in a way that has nothing to do with
       real within-week ranking skill -- confirmed live: Technology's own
       pooled IC read -0.054 (a seemingly real, backwards signal), but
       computed correctly within each week first and only THEN averaged,
       it was -0.022 with a t-stat of -0.67 -- statistically
       indistinguishable from noise, not backwards at all. Computing
       within each week first and averaging afterward is the same fix.
    2. A PLAIN (equally-weighted) correlation treats a factor's weakest,
       most indifferent reading (near its own median -- nowhere close to
       a Strong Buy/Strong Sell call) exactly as heavily as its most
       confident, highest-conviction one. Weighting each observation by
       how extreme that factor's OWN rank is (weight = |rank - 0.5| * 2 --
       0 at the median, 1 at either tail) tests "does the factor work
       well specifically when it's making a strong call" instead -- confirmed
       live: sim_sharpe_ratio's own overall IC went from a t-stat of 1.67
       (plain, within-week-averaged) to 2.28 (tail-weighted) on the same
       weeks, crossing the usual "probably not noise" bar for the first
       time.

    Sign is flipped so POSITIVE means "ranked better -> actually did
    better" (rank 0 = best but low rank should pair with a HIGH forward
    return, i.e. a good factor's raw weighted Spearman(rank,
    forward_return) is NEGATIVE; this returns -that, so the number reads
    the same direction as every other "IC" figure this project's comments
    already cite).

    The top-level "ic"/"t"/"n" pool every scoring model together (what
    FACTOR_WEIGHTS calls Standard/Financials/Utilities/RealEstate/Growth
    -- see score_rows); "byModel" breaks the same per-week computation out
    per model instead (via _scoring_model, the same sector/cohort
    predicates score_rows itself uses to pick a ticker's weight column
    that week) -- the total can mix in a sector-specific effect that
    doesn't hold (or holds even harder) in just one model's own column,
    which the total alone can't show. A week contributes to a factor/
    model's own per-week IC only when it clears FACTOR_IC_MIN_OBS
    observations that week; "n" here counts WEEKS with enough data, not
    tickers (see _ic_entry's own FACTOR_IC_MIN_WEEKS floor for why too few
    weeks means ic/t come back None instead of a number built on too
    little to mean anything).

    `closes`/`daily_history` are build_backtest's own already-loaded (and
    inactive-ticker-merged) dicts, passed in rather than reloaded here --
    same "load each raw file exactly once" reasoning build_backtest's own
    docstring gives for threading them through _build_week."""
    weekly_ic_by_factor = {}
    weekly_ic_by_factor_model = {}
    for week_iso, path in _history_files(history_dir):
        obs_by_factor = {}
        obs_by_factor_model = {}
        for factor, rank, forward_return, model in _week_factor_observations(week_iso, path, closes, daily_history, yf_grade_events=yf_grade_events):
            obs_by_factor.setdefault(factor, []).append((rank, forward_return))
            obs_by_factor_model.setdefault(factor, {}).setdefault(model, []).append((rank, forward_return))

        def weighted_ic_this_week(pairs):
            if len(pairs) < FACTOR_IC_MIN_OBS:
                return None
            weights = [abs(rank - 0.5) * 2.0 for rank, _fr in pairs]
            rho = _weighted_spearman([p[0] for p in pairs], [p[1] for p in pairs], weights)
            return None if rho is None else -rho

        for factor, pairs in obs_by_factor.items():
            ic = weighted_ic_this_week(pairs)
            if ic is not None:
                weekly_ic_by_factor.setdefault(factor, []).append(ic)
        for factor, by_model in obs_by_factor_model.items():
            for model, pairs in by_model.items():
                ic = weighted_ic_this_week(pairs)
                if ic is not None:
                    weekly_ic_by_factor_model.setdefault(factor, {}).setdefault(model, []).append(ic)

    result = {}
    for factor, (label, *_weights) in FACTOR_WEIGHTS.items():
        entry = _ic_entry(label, weekly_ic_by_factor.get(factor, []))
        by_model = weekly_ic_by_factor_model.get(factor, {})
        entry["byModel"] = {model: _ic_entry(label, by_model.get(model, [])) for model in SCORING_MODELS}
        result[factor] = entry
    return result


_MODEL_WEIGHTS = {
    "Standard": STANDARD_WEIGHTS,
    "Financials": FINANCIALS_WEIGHTS,
    "Utilities": UTILITIES_WEIGHTS,
    "Growth": GROWTH_WEIGHTS,
    "Biotech": BIOTECH_WEIGHTS,
}


def _week_composite_observations(
    week_iso, csv_path, closes, daily_history, hold_days=None, exit_window_days=12, require_full_hold=False,
    yf_grade_events=None,
):
    """[(composite_score, forward_return, model), ...] for every scored
    ticker in this one archived week -- same price path/forward-return
    convention as _week_factor_observations (hold_days-trading-day hold;
    require_full_hold=False, the default, tolerates a short/partial path
    the way factor_rank_ic's own 1-week column does, True drops it the
    way factor_rank_ic_monthly does), but pairs each ticker's ACTUAL
    composite score -- score_rows' own weighted sum of that week's
    factor ranks, using the weight column its own sector/cohort picks
    that week (_scoring_model/_MODEL_WEIGHTS) -- against forward return,
    instead of one factor's rank at a time. A ticker missing even one of
    its own model's nonzero-weighted factor ranks that week is skipped
    (same "never manufacture a signal from a gap" rule
    _week_factor_ranks' own docstring already documents for individual
    factors), not scored on a partial sum that would silently read
    higher or lower than the real composite ever could. The composite is
    itself on the same [0 best .. 1 worst] scale factor ranks are (a
    weighted average of several such ranks whose weights sum to 1), so
    composite_score_ic can tail-weight it the exact same way
    weighted_ic_this_week does for one factor."""
    hold_days = HOLDING_TRADING_DAYS if hold_days is None else hold_days
    screen_date = date.fromisoformat(week_iso)
    entry_cutoff = week_iso
    exit_cutoff = (screen_date + timedelta(days=exit_window_days)).isoformat()
    ranks_by_factor, scorable = _week_factor_ranks(week_iso, csv_path, daily_history, yf_grade_events)
    if not scorable:
        return []
    min_len = (hold_days + 1) if require_full_hold else 2
    out = []
    for ticker, row in scorable:
        path = _window_series(closes.get(ticker), entry_cutoff, exit_cutoff)
        if not path:
            continue
        trimmed = path[: hold_days + 1]
        if len(trimmed) < min_len or not trimmed[0][1]:
            continue
        forward_return = trimmed[-1][1] / trimmed[0][1] - 1.0
        model = _scoring_model(row)
        weights = _MODEL_WEIGHTS[model]
        composite = 0.0
        complete = True
        for factor, weight in weights.items():
            if weight == 0:
                continue
            rank = ranks_by_factor.get(factor, {}).get(ticker)
            if rank is None:
                complete = False
                break
            composite += rank * weight
        if not complete:
            continue
        out.append((composite, forward_return, model))
    return out


def composite_score_ic(history_dir, closes, daily_history, yf_grade_events=None):
    """{"ic", "t", "n", "byModel": {model: {"ic", "t", "n"}}} -- the IC of
    the backtest's own COMBINED ranking (score_rows' weighted sum of a
    week's factor ranks, same weight column a ticker's sector/cohort
    picks that week) against actual forward return, as opposed to
    factor_rank_ic's per-factor breakdown. Explicit instruction,
    2026-11-28: "an IC of the backtest" -- summing each factor's own IC
    (ScoringFormulaTable's "total IC" stat) ignores both the weights AND
    the ranking's own internal diversification (two correlated factors'
    errors don't cancel the way the composite's spread-across-30-factors
    construction is supposed to), neither of which this function's
    actual re-combination of that week's ranks has to assume away.

    Same weighted-Spearman-per-week-then-average method as factor_rank_ic
    (see that function's own docstring for why: computing within each
    week first and averaging after avoids a week-level common factor
    contaminating a pooled number, and weighting each week's observations
    by how extreme the COMPOSITE's own rank is -- 0 at the median, 1 at
    either tail -- tests "does the full ranking work best on its highest-
    conviction calls," exactly how it's actually deployed: Strong Buy/
    Strong Sell, not a coin-flip Hold). Sign-flipped the same way: a LOW
    composite score is supposed to mean a BETTER pick, so a good
    ranking's raw weighted Spearman(composite, forward_return) is
    negative; this returns -that, so positive means "ranked better ->
    actually did better," same direction as every other IC figure here."""
    weekly_ic = []
    weekly_ic_by_model = {}
    for week_iso, path in _history_files(history_dir):
        obs = _week_composite_observations(week_iso, path, closes, daily_history, yf_grade_events=yf_grade_events)
        by_model = {}
        for composite, forward_return, model in obs:
            by_model.setdefault(model, []).append((composite, forward_return))

        def weighted_ic_this_week(pairs):
            if len(pairs) < FACTOR_IC_MIN_OBS:
                return None
            weights = [abs(c - 0.5) * 2.0 for c, _fr in pairs]
            rho = _weighted_spearman([p[0] for p in pairs], [p[1] for p in pairs], weights)
            return None if rho is None else -rho

        ic = weighted_ic_this_week([(c, fr) for c, fr, _m in obs])
        if ic is not None:
            weekly_ic.append(ic)
        for model, pairs in by_model.items():
            model_ic = weighted_ic_this_week(pairs)
            if model_ic is not None:
                weekly_ic_by_model.setdefault(model, []).append(model_ic)

    entry = _ic_entry("Composite score", weekly_ic)
    entry["byModel"] = {model: _ic_entry("Composite score", weekly_ic_by_model.get(model, [])) for model in SCORING_MODELS}
    return entry


MONTHLY_HOLD_TRADING_DAYS = 21  # ~1 trading month
MONTHLY_EXIT_WINDOW_DAYS = 40  # calendar days wide enough to contain 21 trading days + weekends/holidays
FACTOR_IC_MONTHLY_MIN_WEEKS = 3  # below this many weeks, a t-stat is meaningless


def factor_rank_ic_monthly(history_dir, closes, daily_history, yf_grade_events=None):
    """{factor_key: {"label", "ic", "t", "n"}} -- per-factor IC at a
    ~1-month (MONTHLY_HOLD_TRADING_DAYS) forward hold instead of the
    backtest's own 5-trading-day one. Same within-week-averaged + t-test
    method as factor_rank_ic now uses for its own 1-week column (both
    were moved off the OLD pooled-across-weeks approach together, see
    factor_rank_ic's own docstring for why) -- the two differ ONLY in
    hold length and weighting: this one stays PLAIN (unweighted, every
    observation counted equally) and uses a ~1-month hold; factor_rank_ic
    uses the tail-weighted scheme (weight = |rank-0.5|*2) at the
    backtest's own 1-week hold. Not directly comparable to factor_rank_ic
    for either reason, which is why this stays its own column rather than
    folding into it.

    "t" is a one-sample t-test on the per-week IC values (mean / standard
    error) -- roughly |t| >= 2 is the usual bar for "probably not noise"
    at this sample size. None (not a literal 0) when there's fewer than
    FACTOR_IC_MONTHLY_MIN_WEEKS weeks with enough observations that week
    to compute an IC at all, same "don't show a number built on too
    little to mean anything" philosophy as factor_rank_ic's own
    FACTOR_IC_MIN_OBS.

    Most of the most recent weeks won't have a full month of subsequent
    trading data yet as of whenever this runs (require_full_hold=True on
    the underlying _window_series call drops any week that hasn't fully
    played out rather than counting a truncated partial-month return) --
    "n" is how many weeks actually had enough data, which naturally
    shrinks over time as this runs closer to the present, and grows again
    as more weeks accumulate in the archive."""
    weekly_ic_by_factor = {}
    for week_iso, path in _history_files(history_dir):
        screen_date = date.fromisoformat(week_iso)
        entry_cutoff = week_iso
        exit_cutoff = (screen_date + timedelta(days=MONTHLY_EXIT_WINDOW_DAYS)).isoformat()
        ranks_by_factor, scorable = _week_factor_ranks(week_iso, path, daily_history, yf_grade_events)
        if not scorable:
            continue
        forward_return_by_ticker = {}
        for ticker, _row in scorable:
            series = _window_series(closes.get(ticker), entry_cutoff, exit_cutoff)
            if not series:
                continue
            trimmed = series[: MONTHLY_HOLD_TRADING_DAYS + 1]
            if len(trimmed) < MONTHLY_HOLD_TRADING_DAYS + 1 or not trimmed[0][1]:
                continue
            forward_return_by_ticker[ticker] = trimmed[-1][1] / trimmed[0][1] - 1.0
        if len(forward_return_by_ticker) < FACTOR_IC_MIN_OBS:
            continue
        for factor, ranks in ranks_by_factor.items():
            pairs = [(ranks[t], fr) for t, fr in forward_return_by_ticker.items() if t in ranks]
            if len(pairs) < FACTOR_IC_MIN_OBS:
                continue
            rho = _spearman([p[0] for p in pairs], [p[1] for p in pairs])
            if rho is not None:
                weekly_ic_by_factor.setdefault(factor, []).append(-rho)
    result = {}
    for factor, (label, *_weights) in FACTOR_WEIGHTS.items():
        weekly_ics = weekly_ic_by_factor.get(factor, [])
        n = len(weekly_ics)
        if n < FACTOR_IC_MONTHLY_MIN_WEEKS:
            result[factor] = {"label": label, "ic": None, "t": None, "n": n}
            continue
        mean = statistics.mean(weekly_ics)
        sd = statistics.stdev(weekly_ics)
        se = sd / math.sqrt(n) if sd else None
        t = (mean / se) if se else None
        result[factor] = {
            "label": label,
            "ic": round(mean, 4),
            "t": round(t, 2) if t is not None else None,
            "n": n,
        }
    return result


def composite_score_ic_monthly(history_dir, closes, daily_history, yf_grade_events=None):
    """{"ic", "t", "n", "byModel": {model: {"ic", "t", "n"}}} -- the same
    composite-score IC as composite_score_ic, but at a ~1-month forward
    hold instead of 1 week, via factor_rank_ic_monthly's own within-week-
    averaged + t-test method (plain, unweighted Spearman, require_full_hold
    -- see that function's own docstring for why this differs from the
    1-week column in BOTH hold length and weighting, not just the former).
    Explicit instruction, 2026-11-28 ("like we do for single factors"):
    composite_score_ic on its own only mirrored factor_rank_ic's 1-week
    column; this is factor_rank_ic_monthly's counterpart for the combined
    ranking, same "n shrinks for the most recent weeks, grows as more
    weeks accumulate" caveat."""
    weekly_ic = []
    weekly_ic_by_model = {}
    for week_iso, path in _history_files(history_dir):
        obs = _week_composite_observations(
            week_iso,
            path,
            closes,
            daily_history,
            hold_days=MONTHLY_HOLD_TRADING_DAYS,
            exit_window_days=MONTHLY_EXIT_WINDOW_DAYS,
            require_full_hold=True,
            yf_grade_events=yf_grade_events,
        )
        if len(obs) < FACTOR_IC_MIN_OBS:
            continue
        by_model = {}
        for composite, forward_return, model in obs:
            by_model.setdefault(model, []).append((composite, forward_return))

        rho = _spearman([c for c, _fr, _m in obs], [fr for _c, fr, _m in obs])
        if rho is not None:
            weekly_ic.append(-rho)
        for model, pairs in by_model.items():
            if len(pairs) < FACTOR_IC_MIN_OBS:
                continue
            model_rho = _spearman([p[0] for p in pairs], [p[1] for p in pairs])
            if model_rho is not None:
                weekly_ic_by_model.setdefault(model, []).append(-model_rho)

    def entry_from(weekly_ics):
        n = len(weekly_ics)
        if n < FACTOR_IC_MONTHLY_MIN_WEEKS:
            return {"label": "Composite score", "ic": None, "t": None, "n": n}
        mean = statistics.mean(weekly_ics)
        sd = statistics.stdev(weekly_ics)
        se = sd / math.sqrt(n) if sd else None
        t = (mean / se) if se else None
        return {"label": "Composite score", "ic": round(mean, 4), "t": round(t, 2) if t is not None else None, "n": n}

    result = entry_from(weekly_ic)
    result["byModel"] = {model: entry_from(weekly_ic_by_model.get(model, [])) for model in SCORING_MODELS}
    return result


def factor_rank_correlation(history_dir, daily_history, yf_grade_events=None):
    """{"factors": [key, ...], "matrix": [[corr_or_None, ...], ...]} --
    pairwise Spearman rank correlation between every two FACTOR_WEIGHTS
    factors' own ranks (NOT vs. forward return like factor_rank_ic --
    factor vs. factor). Each archived week contributes one (rankA, rankB)
    observation per ticker scored on both factors that week, pooled
    across every archived week exactly the way factor_rank_ic pools
    (rank, forward_return) pairs. Lets the Scoring tab show which two
    factors are measuring nearly the same thing (|corr| close to 1) vs.
    genuinely independent signals (close to 0) -- e.g. confirming
    fair_value's own near-zero empirical correlation with sector_pe/
    analyst_conviction cited in scoring.load_fair_value_scores' docstring,
    without having to take that docstring's word for it. Same order both
    ways; diagonal is always 1.0; a cell stays None below
    FACTOR_IC_MIN_OBS paired observations."""
    factor_keys = list(FACTOR_WEIGHTS.keys())
    index = {key: i for i, key in enumerate(factor_keys)}
    pair_obs = {}
    for week_iso, path in _history_files(history_dir):
        ranks_by_factor, scorable = _week_factor_ranks(week_iso, path, daily_history, yf_grade_events)
        if not scorable:
            continue
        present = [fa for fa in factor_keys if ranks_by_factor.get(fa)]
        for i, fa in enumerate(present):
            ra = ranks_by_factor[fa]
            for fb in present[i + 1 :]:
                rb = ranks_by_factor[fb]
                common = ra.keys() & rb.keys()
                if common:
                    pair_obs.setdefault((fa, fb), []).extend((ra[t], rb[t]) for t in common)
    n = len(factor_keys)
    matrix = [[None] * n for _ in range(n)]
    for i in range(n):
        matrix[i][i] = 1.0
    for (fa, fb), obs in pair_obs.items():
        if len(obs) < FACTOR_IC_MIN_OBS:
            continue
        rho = _spearman([o[0] for o in obs], [o[1] for o in obs])
        if rho is not None:
            rho = round(rho, 4)
        i, j = index[fa], index[fb]
        matrix[i][j] = rho
        matrix[j][i] = rho
    return {"factors": factor_keys, "matrix": matrix}


def build_backtest(history_dir, daily_file, hourly_file=None, yf_grade_events=None):
    """See module docstring. Returns the JSON-ready result dict. Weeks with
    no price coverage yet -- the newest snapshot whose forward week hasn't
    finished, or any week older than IB's ~3-month daily history -- are
    dropped rather than rendered as an all-blank column.

    `yf_grade_events` ({ticker: [events]}, from RAW_STATEMENTS_FILE's own
    "upgradesDowngrades" -- see main.recalc's own consensus_scores_yf
    build), when given, lets analyst_yf's own IC/correlation be
    reconstructed for every archived week this real, dated grade history
    already reaches back to, not just weeks going forward -- see
    _week_factor_ranks' own docstring for why this factor is a second
    exception to the "most factors only get an IC from the week they
    were added onward" rule. Omit (None, the default) to fall back to
    the archived analystConsensusYf column, which is empty/missing for
    every week before this factor existed.

    `hourly_file` (HOURLY_HISTORY_FILE), when given, additionally
    recomputes momentum/meanReversion for EVERY week as of that week's
    own date (see _recompute_momentum_asof) instead of trusting whatever
    was archived in that week's own CSV snapshot -- the raw daily/hourly
    dumps are each loaded ONCE here and truncated per-week inside
    _build_week, not reloaded per week. Omit (None, the default) to fall
    back to the old archived-value behavior for callers that don't have
    these files handy."""
    # Always loaded now: the take-profit limit needs each day's open/high/low
    # (_position_pnl), not just closes. Momentum is still only recomputed
    # as-of each week when hourly_history is also given (see _build_week).
    # Deactivated tickers' bars live in <file>_inactive.json (main._archive_inactive_bars):
    # merged in here so a stock that was live in a past week is still traded in it.
    daily_history = _with_inactive(_load_json_or_empty(daily_file), daily_file)
    closes = _closes_from_raw(daily_history)
    hourly_history = (
        _with_inactive(_load_json_or_empty(hourly_file), hourly_file) if hourly_file is not None else None
    )
    # Explicit loop (not a list comprehension) -- each week's own
    # next_holdings return value (see _build_week) has to feed into the
    # NEXT iteration's prev_holdings argument, so a continuously-held
    # position's weekly legs chain price-for-price (last week's Friday
    # close -> this week's Monday close) instead of each week re-entering
    # fresh at Monday's session average (2026-10-21).
    weeks = []
    prev_holdings = None
    for week_iso, path in _history_files(history_dir):
        w, prev_holdings = _build_week(week_iso, path, closes, daily_history, hourly_history, prev_holdings)
        if w["tickers"]:
            weeks.append(w)
    return {
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "weeks": weeks,
        # Per-factor Spearman rank IC vs. actual forward return, pooled
        # across every archived week, tail-weighted (see factor_rank_ic's
        # own docstring) -- surfaced on the Scoring tab next to each
        # factor's weight.
        "factorIC": factor_rank_ic(history_dir, closes, daily_history, yf_grade_events),
        # Per-factor IC at a ~1-month forward hold instead of 1 week, via
        # the within-week-averaged + t-test method (see
        # factor_rank_ic_monthly's own docstring for why this one uses a
        # different method than factorIC above, not just a different
        # hold length) -- surfaced on the Scoring tab next to factorIC.
        "factorICMonthly": factor_rank_ic_monthly(history_dir, closes, daily_history, yf_grade_events),
        # Factor-vs-factor Spearman correlation matrix (see
        # factor_rank_correlation's own docstring) -- surfaced on the
        # Scoring tab next to factorIC, same "pooled across every
        # archived week" convention.
        "factorCorrelation": factor_rank_correlation(history_dir, daily_history, yf_grade_events),
        # IC of the backtest's own COMBINED ranking (score_rows' weighted sum
        # of factor ranks) against actual forward return, as opposed to any
        # one factor in isolation -- see composite_score_ic's own docstring.
        # Explicit instruction, 2026-11-28.
        "compositeIC": composite_score_ic(history_dir, closes, daily_history, yf_grade_events),
        # Same composite-score IC, at a ~1-month forward hold instead of 1
        # week -- see composite_score_ic_monthly's own docstring. Surfaced
        # next to compositeIC the same way factorICMonthly sits next to
        # factorIC.
        "compositeICMonthly": composite_score_ic_monthly(history_dir, closes, daily_history, yf_grade_events),
    }

"""scoring.py — every function that goes into sorted_screen.csv's composite
score: the shared ranking primitives, the enrichment steps that compute a
couple of indicators in the first place (targetUpside, LiqRatio), the
individual indicator/factor calculations, and score_rows itself, which
combines all of them with the weights below into one number per ticker.
Pulled out of main.py (which still owns the download pipeline and file I/O)
so the scoring logic has one home instead of being buried in a 230-line
function.

Weights live in FACTOR_WEIGHTS below (each of STANDARD_WEIGHTS/
FINANCIALS_WEIGHTS must sum to 1.00 -- score_rows's own weighted sum is
the only place that's enforced, there's no runtime assertion) -- also
the source GET /api/scoring-formula (ib_server.py) reads for the web
app's Scoring tab, so the two formulas shown there can never drift from
what score_rows actually computes. See each factor function's own
docstring for what "better" means for it, is_financials_sector's own
docstring for why Financials gets a second formula, and score_rows's
docstring for the full picture.
"""

import json
import math
import statistics
from datetime import date, timedelta

from modules.sector_groups import get_sector_group

# Same peer-count floors modules.simulations uses for its own industryPe
# anchor (MIN_INDUSTRY_PEERS/MIN_PEERS there) -- kept in lockstep here so
# industry_pe_rank/sector_pe_rank converge on the SAME peer groups the
# simulation prices against, not separately-tuned thresholds that happen
# to agree today.
MIN_INDUSTRY_PEERS = 10
MIN_PEERS = 5


# ---------------------------------------------------------------------- #
#  Shared date/freshness utility -- not a ranking primitive, just kept   #
#  here since this is the one dependency-light module both main.py and  #
#  ib_server.py already import from without risking a circular    #
#  import (ib_server.py imports FROM main.py, so main.py can't    #
#  import back from it).                                                #
# ---------------------------------------------------------------------- #
def most_recent_completed_trading_day():
    """Yesterday, rolled back over the weekend -- a plain weekday
    heuristic, not a real market-holiday calendar (same "good enough,
    don't over-engineer the calendar" spirit finra.py's own settlement-
    date probing already uses). Whatever this resolves to should have a
    settled close available from any real data source by now -- used by
    ib_server.py's own dataset-staleness check (is the price-
    history data actually current, not just recently-written) and by
    main.py's download_ib_daily_history (is a ticker's existing IB daily
    bar recent enough to skip re-fetching it)."""
    d = date.today() - timedelta(days=1)
    while d.weekday() >= 5:  # Saturday=5, Sunday=6
        d -= timedelta(days=1)
    return d.isoformat()


def most_recent_expected_ib_bar_date():
    """Today, rolled back over the weekend -- the IB-daily/hourly-history
    staleness gate's own cutoff (main.py's download_ib_daily_history/
    download_ib_hourly_history, ib_server.py's refresh_daily_history_on_demand/
    refresh_hourly_history_on_demand), kept distinct from
    most_recent_completed_trading_day() above. That function's "yesterday"
    answer is right for _price_history_staleness's yfinance check, which
    deliberately excludes a ticker's own same-day bar (yfinance's same-day
    "close" is often just the latest trade price, not a settled one -- see
    that function's docstring). IB's daily/hourly bars are different: IB
    only returns a day's bar once it's actually settled, so a bar dated
    today IS a real close, not an estimate, and treating "yesterday" as the
    expected cutoff left every IB staleness check a day behind all day --
    confirmed live (2026-10-20): with today's close already in from IB for
    many tickers, 1,113/1,943 tickers were still sitting on Monday's bar
    and silently skipped as "fresh enough" since most_recent_completed_
    trading_day() still returned Monday on a Tuesday run, so Tuesday's own
    bar was simply never fetched until the following day aged "yesterday"
    into Tuesday. Comparing against today's date instead fetches a
    ticker's current-day bar as soon as it's actually available, with the
    existing paced/rate-limited request loop and per-ticker merge already
    handling an IB Gateway that hasn't published today's bar yet (that
    ticker just stays correctly "stale" and gets retried next run)."""
    d = date.today()
    while d.weekday() >= 5:  # Saturday=5, Sunday=6
        d -= timedelta(days=1)
    return d.isoformat()


# ---------------------------------------------------------------------- #
#  Shared ranking primitives                                              #
# ---------------------------------------------------------------------- #
def to_float(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


# EPS estimate revisions are ratios against the estimate from 30 days ago.
# When that prior estimate is near zero, the raw percentage can explode into
# multi-thousand-percent values that are denominator artifacts, not a useful
# trend signal. +/-100% is already the strongest signal this factor needs.
EPS_REVISION_CAP = 1.0


def clamp_eps_revision(value):
    revision = to_float(value)
    if revision is None:
        return None
    return max(-EPS_REVISION_CAP, min(EPS_REVISION_CAP, revision))


def rank_ascending(rows, value_fn, missing=1.0):
    """Percentile rank (0 = best/lowest, 1 = worst) of rows by value_fn(d);
    rows where value_fn returns None get `missing` (default the worst
    rank, 1.0 -- the right default almost everywhere else in this file,
    where "no data" plausibly correlates with something real about the
    company). mean_reversion_rank, eps_trend_rank and sentiment_rank pass
    missing=0.5 (neutral) instead -- for all three, "missing"
    overwhelmingly means a thinly-covered small-cap (no hourly bars / no
    analyst estimate-revision history / no news+social coverage), a
    data-coverage artifact rather than a bearish signal about the ticker,
    so scoring it worst systematically buried those names regardless of
    fundamentals. Confirmed live for mean_reversion_rank under the
    worst-default: its own average percentile was 0.7-0.8 in EVERY sector
    group checked, none near neutral -- not sector bias, a universal one.
    peg_rank/eps_volatility_rank/earnings_growth_rank pass missing=0.5 for
    the same reason."""
    valid = [(symbol, value_fn(d)) for symbol, d in rows if value_fn(d) is not None]
    valid.sort(key=lambda item: item[1])
    n = len(valid)
    ranks = {symbol: i / (n - 1) if n > 1 else 0 for i, (symbol, _) in enumerate(valid)}
    return {symbol: ranks.get(symbol, missing) for symbol, _ in rows}


def neg_perf(field):
    def key(d):
        perf = to_float(d.get(field))
        return -perf if perf is not None else None
    return key


def neg_if_positive(field):
    """Like neg_perf, but zero/negative values are excluded from the
    normal magnitude-based ranking and fall back to the worst rank
    instead — the same treatment peg_rank gives negative pegRatio.
    Used for factors where "negative" is a qualitatively different,
    much worse signal than "low positive", not just more of the same."""
    def key(d):
        value = to_float(d.get(field))
        return -value if value is not None and value > 0 else None
    return key


def neg_eps_revision(field):
    def key(d):
        revision = clamp_eps_revision(d.get(field))
        return -revision if revision is not None else None
    return key


def high_is_better_key(field):
    """Simple negation, for fields that are never meaningfully negative
    (a ratio, a percentage of float) where "high is better" and
    missing just means missing -- unlike neg_if_positive, there's no
    qualitatively-worse-than-missing negative case to special-case."""
    def key(d):
        value = to_float(d.get(field))
        return -value if value is not None else None
    return key


def forward_ev_ebitda(d):
    """Estimate EV/EBITDA from forward EPS when current EBITDA is negative.
    This is a fallback valuation multiple for growth-stage companies where
    the trailing EBITDA denominator is not useful, not a replacement for a
    valid positive enterpriseToEbitda value."""
    enterprise_value = to_float(d.get("enterpriseValue"))
    forward_eps = to_float(d.get("forwardEps"))
    shares = to_float(d.get("sharesOutstanding")) or to_float(d.get("impliedSharesOutstanding"))
    if enterprise_value is None or enterprise_value <= 0 or forward_eps is None or forward_eps <= 0 or not shares:
        return None
    return enterprise_value / (forward_eps * shares)


# ---------------------------------------------------------------------- #
#  Enrichment -- computes a raw field that a factor below then ranks     #
# ---------------------------------------------------------------------- #
def add_target_upside(data):
    """Adds targetUpside (sell-side mean target price vs. current price) to
    each entry in data, in place. Feeds analyst_conviction_rank."""
    for d in data.values():
        price = to_float(d.get("price"))
        target = to_float(d.get("targetMeanPrice"))
        d["targetUpside"] = target / price - 1 if price and target else None


def add_avg_liquidity_ratio(data):
    """Adds LiqRatio (mean of quickRatio and currentRatio) to each entry in
    data, in place. Left blank when either ratio is missing, rather than
    averaging just the one present value. Feeds liquidity_rank."""
    for d in data.values():
        quick = to_float(d.get("quickRatio"))
        current = to_float(d.get("currentRatio"))
        d["LiqRatio"] = (quick + current) / 2 if quick is not None and current is not None else None


# ---------------------------------------------------------------------- #
#  Sentiment -- loading + blending StockTwits/FinBERT scores              #
# ---------------------------------------------------------------------- #
# A single-quarter swing this large in aggregate institutional shares held
# is already an extreme, rare signal (see fetch_13f_holdings' own real
# numbers for context: mega-caps like AAPL/MSFT/NVDA move a few percent a
# quarter, not tens) -- beyond this shouldn't count for proportionally
# more in the sentiment blend below, same reasoning growth_rank's own
# GROWTH_CAP and IBApp.py's MARGIN_CAP already use for revenueGrowth/
# operatingMargins.
INST_CHANGE_CLIP = 0.5


def load_sentiment_scores(social_sentiment_file, news_sentiment_file):
    """{ticker: score in [-1, 1]}, blending StockTwits social sentiment
    (social_sentiment_file, already -1..1 -- see social_sentiment.py) and
    FinBERT news sentiment (news_sentiment_file, {ticker: {articleId:
    score}} with each score 1 (very bearish) - 5 (very bullish) --
    written by ib_server.py's news_loop) into the news/social sentiment
    factor sentiment_rank uses. Neutral (score 3) articles are dropped
    before averaging -- a ticker whose headlines are all routine filings/
    dividend notices shouldn't average out to "neutral" in a way that's
    indistinguishable from "no signal", it should just contribute no news
    opinion at all (same as having no news). Remaining news scores are
    averaged per ticker then recentered/rescaled to -1..1 as
    (avg - 3) / 2, so both sources share the same scale before blending.
    A ticker with only one of the two sources uses whichever it has. A
    missing file (e.g. that background process/script has never run), or
    a ticker whose news was entirely neutral, just means that ticker
    falls back to whatever subset it has, or (if neither applies) an
    empty map -- sentiment_rank ranks a missing score NEUTRAL (0.5), so
    this never blocks scoring and a thinly-covered name isn't buried for
    the coverage gap. Takes both file paths as arguments (rather than
    importing them from main.py) so main.py can import from this module
    without a circular import back the other way.

    UPDATE: institutional 13F quarter-over-quarter change USED to be
    blended in here too, as a third leg -- split out into its own
    load_institutional_scores/institutional_rank/"institutional" factor
    instead, explicit instruction after the factor-performance check
    found the two behave differently (institutional mildly WORKING for
    longs, rho=+0.056; news backwards on both books, rho=-0.07 to -0.09)
    -- one blended weight was hiding that a real signal and a broken one
    were sharing it."""
    try:
        with open(social_sentiment_file) as f:
            social = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        social = {}
    try:
        with open(news_sentiment_file) as f:
            news = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        news = {}

    scores = {}
    for ticker in set(social) | set(news):
        parts = []
        social_score = social.get(ticker, {}).get("score")
        if social_score is not None:
            parts.append(social_score)
        non_neutral = [s for s in news.get(ticker, {}).values() if s != 3]
        if non_neutral:
            parts.append((sum(non_neutral) / len(non_neutral) - 3) / 2)
        if parts:
            scores[ticker] = sum(parts) / len(parts)
    return scores


def sentiment_rank(rows, sentiment_scores):
    """High combined news+social sentiment (see load_sentiment_scores)
    ranks better; missing ranked NEUTRAL (0.5), not worst. rank_ascending's
    value_fn only ever sees a row's own dict, not its symbol, so
    sentiment_scores (keyed by symbol) is injected into a copy of each
    row's dict first rather than looked up by symbol inside the key
    function. Missing = neutral (same reasoning as mean_reversion_rank/
    eps_trend_rank): no news/social coverage overwhelmingly means a
    thinly-followed small-cap, not a bearish signal -- ranking it worst
    systematically buried those names under a heavy factor weight
    regardless of fundamentals."""
    augmented = [(symbol, {**d, "_sentimentScore": sentiment_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_sentimentScore"] if d.get("_sentimentScore") is not None else None,
        missing=0.5,
    )


def load_institutional_scores(institutional_holdings_file):
    """{ticker: score in [-1, 1]} from institutional quarter-over-quarter
    share-count change (institutional_holdings_file, {ticker:
    {pctShareChangeQoQ, ...}} -- see sec_edgar.fetch_13f_holdings;
    institutions net-buying vs. net-selling). pctShareChangeQoQ is
    clipped to +/-INST_CHANGE_CLIP then divided by it, same rescale
    load_sentiment_scores' news leg used to share this factor with before
    the split (see that function's own UPDATE paragraph). A missing file
    or a ticker with no institutional-holdings match returns an empty/
    partial map -- institutional_rank ranks a missing score NEUTRAL
    (0.5), same convention as everywhere else a coverage gap shows up in
    this file."""
    try:
        with open(institutional_holdings_file) as f:
            institutional = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    scores = {}
    for ticker, entry in institutional.items():
        inst_change = entry.get("pctShareChangeQoQ")
        if inst_change is not None:
            clipped = max(-INST_CHANGE_CLIP, min(INST_CHANGE_CLIP, inst_change))
            scores[ticker] = clipped / INST_CHANGE_CLIP
    return scores


def institutional_rank(rows, institutional_scores):
    """High institutional QoQ share-count change (institutions net-
    buying) ranks better; missing ranked NEUTRAL (0.5) -- same structure
    as sentiment_rank, split into its own factor (see
    load_institutional_scores' own docstring for why)."""
    augmented = [(symbol, {**d, "_institutionalScore": institutional_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_institutionalScore"] if d.get("_institutionalScore") is not None else None,
        missing=0.5,
    )


# ---------------------------------------------------------------------- #
#  Insiders -- SEC Form 4 open-market buy/sell activity                   #
# ---------------------------------------------------------------------- #
def load_insider_scores(form4_file):
    """{ticker: score in [-1, 1]} from SEC EDGAR Form 4 filings (see
    sec_edgar.py's fetch_form4) -- (buyValue - sellValue) / (buyValue +
    sellValue), counting only open-market transactions (transactionCode
    'P' = purchase, 'S' = sale). Every other code (M = option exercise,
    F = tax withholding, A = grant/award, G = gift, ...) is routine
    compensation mechanics, not a discretionary bet, and is excluded the
    same way load_sentiment_scores drops neutral news headlines above --
    it shouldn't pull the score toward anything, it just shouldn't count.

    DOLLAR-WEIGHTED (shares * pricePerShare), not a plain buy/sell COUNT
    -- explicit instruction, after the factor-performance check found the
    count-based version backwards on both books (rho=-0.134 long,
    n=472). A single-transaction count treats a $50k token purchase and a
    $5M cluster buy identically; weighting by value lets a large,
    genuinely discretionary bet actually outweigh a routine small one,
    which the count-only version couldn't distinguish at all.

    A ticker with no P/S transactions in the file (no Form 4 coverage at
    all, or only non-open-market activity, or a transaction missing
    shares/pricePerShare) is left out of the returned map entirely;
    insiders_rank already ranks a missing score worst, same treatment as
    every other factor's missing data. Takes the file path as an argument
    rather than importing it from main.py, same reasoning as
    load_sentiment_scores."""
    try:
        with open(form4_file) as f:
            filings_by_ticker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    scores = {}
    for ticker, filings in filings_by_ticker.items():
        buy_value = sell_value = 0.0
        for filing in filings:
            for tx in filing.get("transactions", []):
                code = tx.get("code")
                if code not in ("P", "S"):
                    continue
                shares = to_float(tx.get("shares"))
                price = to_float(tx.get("pricePerShare"))
                if shares is None or price is None or shares <= 0 or price <= 0:
                    continue
                value = shares * price
                if code == "P":
                    buy_value += value
                else:
                    sell_value += value
        total = buy_value + sell_value
        if total:
            scores[ticker] = (buy_value - sell_value) / total
    return scores


def insiders_rank(rows, insider_scores):
    """Equally-weighted average of two DIFFERENT insider signals: recent
    open-market TRANSACTION activity (buys vs. sells) and current
    OWNERSHIP level (heldPercentInsiders, what fraction of shares
    insiders hold right now) -- one is "what have insiders been doing
    lately," the other is "how much skin do they have in the game,"
    distinct enough that a name can score well on one and poorly on the
    other (e.g. a founder-heavy small-cap with high ownership but no
    recent trading either way).

    Transaction-activity component: [0, 1] score (0=best/all-buys,
    1=worst/all-sells) directly from each ticker's raw open-market
    buy/sell ratio (see load_insider_scores -- (buys-sells)/(buys+sells),
    already bounded [-1, 1]), linearly rescaled via (1 - score) / 2;
    missing ranked worst. Deliberately NOT a population-relative
    percentile rank the way every other *_rank function here uses
    rank_ascending: insider open-market PURCHASES are rare industry-wide
    (confirmed on this universe's own Form4 data: ~78% of tickers with
    any open-market P/S activity have a raw ratio of exactly -1.0, i.e.
    literally zero buys), so a percentile rank ties that entire zero-buy
    majority to the worst rank and then lets a SINGLE stray buy against
    dozens of sells vault a ticker dramatically up the scale just for not
    being tied to that block -- confirmed live: LQDA (1 buy, 79 sells,
    raw ratio -0.976) ranked at the 78th percentile under the old
    rank_ascending treatment, reading as strongly bullish despite being
    98.8% sells. The raw ratio is already a bounded, comparable value --
    unlike momentum or the other unbounded factors rank_ascending exists
    to protect against one outlier crushing, it needs no percentile
    treatment at all, just a direct linear rescale into the same [0, 1]
    rank-space every other factor here reports.

    Ownership component: high heldPercentInsiders ranks better via the
    ordinary rank_ascending/high_is_better_key treatment every other
    percentage-shaped factor here uses -- unlike the transaction ratio,
    ownership levels ARE smoothly distributed across the universe (no
    single dominant value most tickers pile onto), so the population-
    relative percentile this file's other factors already lean on is the
    right tool here, not the transaction score's own special-cased linear
    rescale."""
    transaction_ranks = {symbol: (1 - insider_scores[symbol]) / 2 if symbol in insider_scores else 1.0 for symbol, _ in rows}
    ownership_ranks = rank_ascending(rows, high_is_better_key("heldPercentInsiders"))
    raw = {symbol: (transaction_ranks[symbol] + ownership_ranks[symbol]) / 2 for symbol, _ in rows}
    # Flipped (1 - raw) -- explicit instruction, 2026-12-06: this factor's
    # own live rank-IC reads backwards on this universe (count-based rho
    # -0.134, dollar-weighted -0.193 -- see this function's own docstring
    # and load_insider_scores' own comment), i.e. heavy insider BUYING
    # actually leads WORSE forward returns here and heavy SELLING leads
    # better ones -- a genuine contrarian signal, not noise to zero out.
    # Inverting it here (rather than just negating FACTOR_WEIGHTS' own
    # weight) keeps every rank in this file's shared 0=best/1=worst
    # convention, so backtest.py's IC sign-flip convention and the
    # Scoring page's display both stay consistent with every other
    # factor.
    return {symbol: 1 - raw[symbol] for symbol in raw}


# ---------------------------------------------------------------------- #
#  Analyst rating changes -- Eulerpool upgrade/downgrade history          #
# ---------------------------------------------------------------------- #
# Explicit instruction: 3 months. Real upgrade/downgrade events are sparse
# (confirmed live on AAPL: 21 across ~19 months on file, vs. "maintain"
# reaffirmations dominating the raw feed 9-to-1), so a 90-day window will
# leave plenty of tickers with zero events -- that's fine, missing is
# ranked NEUTRAL (0.5) below, not worst, same as everywhere else a thin-
# coverage gap shows up in this file.
ANALYST_GRADE_LOOKBACK_DAYS = 90

# Each grading firm uses its own house scale (confirmed live: 20 distinct
# labels across a 10-ticker sample -- Buy/Outperform/Overweight/Strong
# Buy/Positive/Sector Outperform/Market Outperform all mean roughly the
# same "buy" thing from different firms, Neutral/Hold/Equal
# Weight/Market Perform/Sector Perform/Perform/In Line/Sector Weight/Peer
# Perform all mean "neutral", Underweight/Reduce/Sell/Underperform all
# mean "sell"), so a raw label isn't comparable across firms without
# normalizing to one shared tier scale first. 5 tiers, evenly spaced on
# [-1, 1] the same way this file's other -1..1 factors (sentiment,
# insiders) are scaled. An unrecognized label (Eulerpool adds a new one,
# or a firm uses idiosyncratic wording this map hasn't seen) maps to None
# rather than guessing -- both consumers below already treat a None grade
# as "can't score this one," not as neutral 0.0 (a real Hold/Neutral
# grade already covers that case; None should stay distinguishable).
_GRADE_TIER_SCORE = {
    "Strong Buy": 1.0,
    "Buy": 0.5, "Outperform": 0.5, "Overweight": 0.5, "Market Outperform": 0.5,
    "Sector Outperform": 0.5, "Positive": 0.5,
    "Neutral": 0.0, "Hold": 0.0, "Equal Weight": 0.0, "Market Perform": 0.0,
    "Sector Perform": 0.0, "Perform": 0.0, "In Line": 0.0, "Sector Weight": 0.0,
    "Peer Perform": 0.0,
    "Underweight": -0.5, "Reduce": -0.5,
    "Sell": -1.0, "Underperform": -1.0,
    # yfinance-specific spellings/tiers, added for analyst_rank_yf
    # (2026-12-13) -- yfinance's own upgrades_downgrades ToGrade column
    # uses a handful of wordings Eulerpool's own grade vocabulary never
    # produced, confirmed live against AAPL/JPM's own history. A couple
    # (Equal-Weight/In-Line) are just a hyphenated respelling of a tier
    # already above; normalized to those exact keys at fetch time
    # (modules.IBApp.get_yf_statements) rather than duplicated here.
    # Accumulate/Add/Top Pick/Strong Sell/Negative/Sector Underperform/
    # Market Underperform are genuinely new tiers this dict never needed
    # for Eulerpool's own vocabulary.
    "Strong Sell": -1.0,
    "Top Pick": 1.0,
    "Accumulate": 0.5, "Add": 0.5,
    "Negative": -0.5, "Sector Underperform": -0.5, "Market Underperform": -0.5,
}


def _grade_move_score(ev):
    """(new_tier - previous_tier) / 2, clipped to [-1, 1] -- the MAGNITUDE
    of one rating action, not just its direction. Dividing by 2 rather
    than leaving the raw (-2..+2) tier difference is what keeps this on
    the same -1..1 scale every other factor here uses: a Strong Buy (1.0)
    -> Sell (-1.0) downgrade is the biggest possible move and lands
    exactly on -1.0, while a Hold (0.0) -> Buy (0.5) upgrade is a much
    milder +0.25, not the same +1 a flat upgrade/downgrade count would
    have given it (see load_analyst_grade_scores' own docstring for why
    that distinction is the point: "understand the percentage" led to
    analyst_grade_mix, this is the matching fix for "understand the
    percentage" 'strong buy vs. sell or anything else' -- i.e. how far
    the move actually went, not just which direction). None when either
    grade label isn't in _GRADE_TIER_SCORE (unrecognized wording) or the
    row isn't an upgrade/downgrade at all (maintain/init -- previous_grade
    and new_grade are either identical or there's nothing to diff)."""
    if ev.get("action") not in ("upgrade", "downgrade"):
        return None
    new_tier = _GRADE_TIER_SCORE.get(ev.get("new_grade"))
    prev_tier = _GRADE_TIER_SCORE.get(ev.get("previous_grade"))
    if new_tier is None or prev_tier is None:
        return None
    return max(-1.0, min(1.0, (new_tier - prev_tier) / 2))


def load_analyst_grade_scores(grades_file, today=None):
    """{ticker: score in [-1, 1]} from Eulerpool's dated analyst rating
    history (modules.eulerpool.fetch_analyst_grades -- the FULL history,
    "maintain" included; see that module's own docstring for why it's
    cached unfiltered) -- the MEAN _grade_move_score (magnitude of each
    upgrade/downgrade, not just its direction -- see that function's own
    docstring) across every upgrade/downgrade in the trailing
    ANALYST_GRADE_LOOKBACK_DAYS. A Strong-Buy-to-Sell downgrade now pulls
    this much harder toward -1 than a Hold-to-Buy upgrade pulls toward
    +1, unlike the flat (upgrades - downgrades) / (upgrades + downgrades)
    count this replaced. "maintain"/"init" rows, and any row whose grade
    label _grade_move_score doesn't recognize, simply don't contribute
    (same "excluded, not counted toward either side" treatment
    load_insider_scores gives non-open-market Form 4 codes). A ticker
    with zero SCORABLE events in the window (thin sell-side coverage, a
    quiet stretch, or every recent move using an unrecognized grade
    label) is left out of the returned map entirely -- analyst_grade_rank
    ranks a missing score NEUTRAL (0.5), not worst, same reasoning as
    sentiment_rank/eps_trend_rank: no rating activity isn't a bearish
    signal, it usually just means a small-cap few firms actively cover.
    See analyst_grade_mix for the raw counts/percentages (including
    maintain's own share) this collapses into one number, and
    analyst_consensus_score for a DIFFERENT question -- not "how has
    sentiment been MOVING lately" (this function) but "where does
    coverage stand RIGHT NOW, in aggregate."
    `today` overrides "now" for testing; defaults to date.today()."""
    try:
        with open(grades_file) as f:
            grades_by_ticker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    cutoff = ((today or date.today()) - timedelta(days=ANALYST_GRADE_LOOKBACK_DAYS)).isoformat()
    scores = {}
    for ticker, events in grades_by_ticker.items():
        moves = []
        for ev in events:
            if (ev.get("date") or "")[:10] < cutoff:
                continue
            move = _grade_move_score(ev)
            if move is not None:
                moves.append(move)
        if moves:
            scores[ticker] = statistics.fmean(moves)
    return scores


def analyst_grade_mix(grades_file, today=None):
    """{ticker: {upgrades, downgrades, maintains, total, pctUpgrade,
    pctDowngrade, pctMaintain}} over the same trailing
    ANALYST_GRADE_LOOKBACK_DAYS window load_analyst_grade_scores uses --
    explicit instruction: "useful to understand the percentage of
    upgrades and downgrades," which the net [-1, 1] score alone can't
    show (a ticker with 1 upgrade/0 downgrades and one with 10
    upgrades/0 downgrades both score +1.0). `total` and the pct* fields
    all include maintain in the denominator -- "percentage of upgrades"
    means "share of this ticker's recent sell-side attention," not
    "share of the (rare) actual rating changes." A ticker with NO grade
    actions of any kind in the window is left out of the returned map
    (pct* would be 0/0); this is context/display data, not itself a rank
    -- see load_analyst_grade_scores/analyst_grade_rank for the scored
    factor."""
    try:
        with open(grades_file) as f:
            grades_by_ticker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    cutoff = ((today or date.today()) - timedelta(days=ANALYST_GRADE_LOOKBACK_DAYS)).isoformat()
    mix = {}
    for ticker, events in grades_by_ticker.items():
        upgrades = downgrades = maintains = 0
        for ev in events:
            if (ev.get("date") or "")[:10] < cutoff:
                continue
            action = ev.get("action")
            if action == "upgrade":
                upgrades += 1
            elif action == "downgrade":
                downgrades += 1
            elif action == "maintain":
                maintains += 1
        total = upgrades + downgrades + maintains
        if total:
            mix[ticker] = {
                "upgrades": upgrades,
                "downgrades": downgrades,
                "maintains": maintains,
                "total": total,
                "pctUpgrade": upgrades / total,
                "pctDowngrade": downgrades / total,
                "pctMaintain": maintains / total,
            }
    return mix


def analyst_grade_rank(rows, grade_scores):
    """High net upgrade activity (see load_analyst_grade_scores) ranks
    better; missing ranked NEUTRAL (0.5), same convention sentiment_rank
    uses. Explicit instruction: a STANDALONE factor, not blended into
    sentiment_rank the way institutional QoQ share change is folded in
    there -- sell-side rating-change conviction is a different question
    from sentiment_rank's news/social/institutional-flow blend, and gets
    its own weight rather than being averaged into that one. Not yet
    wired into FACTOR_WEIGHTS/STANDARD_WEIGHTS -- see this function's own
    call site (or lack of one) before assuming it affects live ratings."""
    augmented = [(symbol, {**d, "_gradeScore": grade_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_gradeScore"] if d.get("_gradeScore") is not None else None,
        missing=0.5,
    )


# A firm's rating stays "current" until they change it again -- unlike
# ANALYST_GRADE_LOOKBACK_DAYS (a MOVEMENT window: only recent up/downgrades
# count), this is a coverage-staleness cutoff: a firm that hasn't touched
# its rating in this long is assumed to have dropped/stopped covering the
# name rather than still meaning it, so its last-known grade is excluded
# from the current snapshot instead of counting forever. Generous on
# purpose -- most firms revisit a rating at least once a year around
# earnings, so 2 years is well past "just hasn't reiterated it yet."
ANALYST_CONSENSUS_MAX_AGE_DAYS = 730


def consensus_score_from_events(grades_by_ticker, today=None):
    """{ticker: score in [-1, 1]} -- the shared core both
    analyst_consensus_score (Eulerpool, from a file on disk) and
    analyst_rank_yf's own yfinance leg (from upgrades_downgrades events
    already in memory via raw_yf_statements.json, no separate file) call
    with their own {ticker: [events]} dict, same event shape either way
    ({"date", "grading_company", "new_grade"}) -- split out
    (2026-12-13) so the two independently-sourced analyst-conviction
    factors (`analyst`/`analyst_yf`) share one "most recent grade per
    firm, averaged" implementation rather than two copies that could
    silently drift apart. See analyst_consensus_score's own docstring for
    the full "most recent grade per firm" / staleness-window reasoning,
    unchanged here."""
    cutoff = ((today or date.today()) - timedelta(days=ANALYST_CONSENSUS_MAX_AGE_DAYS)).isoformat()
    scores = {}
    for ticker, events in grades_by_ticker.items():
        latest_by_firm = {}  # grading_company -> (date, new_grade)
        for ev in events:
            ev_date = ev.get("date") or ""
            firm = ev.get("grading_company")
            if not firm or not ev_date:
                continue
            current = latest_by_firm.get(firm)
            if current is None or ev_date > current[0]:
                latest_by_firm[firm] = (ev_date, ev.get("new_grade"))
        tiers = [
            _GRADE_TIER_SCORE[grade]
            for ev_date, grade in latest_by_firm.values()
            if ev_date[:10] >= cutoff and grade in _GRADE_TIER_SCORE
        ]
        if tiers:
            scores[ticker] = statistics.fmean(tiers)
    return scores


def _blend_consensus_scores(a, b):
    """{ticker: score} -- per-ticker average of two {ticker: score in
    [-1, 1]} maps (Eulerpool's analyst_consensus_score and yfinance's own
    consensus_score_from_events leg), whichever side(s) have an entry for
    that ticker. Split out (2026-12-13) when analyst_yf was merged back
    into `analyst` -- see analyst_conviction_rank's own call site and
    FACTOR_WEIGHTS' analyst row for why: the two vendors' scores turned
    out too correlated (0.79 pairwise rank correlation in the backtest)
    to justify two separate weighted factors, so this averages them into
    one signal instead of ranking them as two."""
    out = {}
    for t in set(a) | set(b):
        vals = [v for v in (a.get(t), b.get(t)) if v is not None]
        if vals:
            out[t] = statistics.fmean(vals)
    return out


def analyst_consensus_score(grades_file, today=None):
    """{ticker: score in [-1, 1]} -- where sell-side coverage stands RIGHT
    NOW, in aggregate, as opposed to load_analyst_grade_scores' "how has
    it been MOVING lately." For each ticker, takes every grading firm's
    MOST RECENT grade (new_grade off whichever of that firm's own rows is
    newest -- covers maintain/init rows too, not just upgrade/downgrade,
    since a firm's current stance is still current even if they haven't
    changed it), maps each to _GRADE_TIER_SCORE, and averages across
    firms. A firm whose last-seen row is older than
    ANALYST_CONSENSUS_MAX_AGE_DAYS, or whose grade label isn't in
    _GRADE_TIER_SCORE, doesn't contribute. A ticker where no firm's
    current grade is scorable (no coverage on file, or all of it stale/
    unrecognized) is left out of the returned map -- see
    analyst_consensus_rank for the missing=neutral treatment.
    `today` overrides "now" for testing; defaults to date.today()."""
    try:
        with open(grades_file) as f:
            grades_by_ticker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return consensus_score_from_events(grades_by_ticker, today=today)


def analyst_consensus_rank(rows, consensus_scores):
    """High current aggregate sell-side standing (see
    analyst_consensus_score) ranks better; missing ranked NEUTRAL (0.5).
    A STANDALONE factor from analyst_grade_rank -- one is a snapshot
    (where coverage stands now), the other a momentum read (which way
    it's been moving); a stock can score well on one and poorly on the
    other (e.g. universally Buy-rated but just took its first downgrade
    in years), and that divergence is itself informative, so they're
    deliberately not merged into one number here. NOT wired into
    FACTOR_WEIGHTS/STANDARD_WEIGHTS as its own factor, and not expected to
    be -- analyst_conviction_rank now consumes analyst_consensus_score
    (the raw {ticker: score} map, not this function) directly, blended
    with targetUpside into that factor's own sentiment leg (see
    analyst_conviction_rank's own docstring). This function remains for
    anyone who wants Eulerpool's consensus read in isolation (a script,
    a diagnostic), not as a second copy of the same information already
    live in the composite score."""
    augmented = [(symbol, {**d, "_consensusScore": consensus_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_consensusScore"] if d.get("_consensusScore") is not None else None,
        missing=0.5,
    )


# ---------------------------------------------------------------------- #
#  Valuation                                                              #
# ---------------------------------------------------------------------- #
# Below this operatingMargins-minus-profitMargins gap, the forward-PE
# estimate is trusted as-is -- a normal spread from interest/tax drag,
# not a sign the trailing base (or the forward consensus itself) is
# distorted by one-off items. Above it, effective_forward_pe below
# substitutes a margin-based normalized P/E whenever that normalized
# P/E runs meaningfully (RATIO_THRESHOLD) above the raw forwardPE --
# i.e. only when the forward estimate itself looks too optimistic
# relative to what current operating margin actually supports, not
# just whenever trailing earnings happen to be noisy. Confirmed live
# against STRA (gap 14.9%, normPE 7.5 vs fwdPE 9.2 -- ratio 0.81, left
# alone) vs. names like NOG/STX/APO (ratio 2.7-4x, forward substituted).
MARGIN_GAP_THRESHOLD = 0.10
MARGIN_GAP_RATIO_THRESHOLD = 1.3
# Blended effective-tax-rate assumption behind the normalized EPS
# estimate below -- not each ticker's own real rate (not reliably
# available here), just a standard corporate-rate midpoint good enough
# to flag "forward estimate way ahead of what operating margin
# supports" without pretending to model each company's actual tax
# situation.
NORMALIZED_TAX_RATE = 0.23


def normalized_pe(d):
    """price / (revenuePerShare * operatingMargins * (1 - NORMALIZED_TAX_RATE)):
    a margin-based P/E that ignores trailing/forward EPS entirely and
    instead asks "what would this trade at if net margin were simply
    operating margin after a standard tax haircut, with no other
    below-the-line noise." None if price/revenuePerShare/operatingMargins
    aren't all usable and positive. See effective_forward_pe for how
    this is actually used (a cross-check/override, not a standalone
    factor)."""
    price = to_float(d.get("price"))
    rps = to_float(d.get("revenuePerShare"))
    om = to_float(d.get("operatingMargins"))
    if price is None or rps is None or om is None or rps <= 0 or om <= 0:
        return None
    norm_eps = rps * om * (1 - NORMALIZED_TAX_RATE)
    if norm_eps <= 0:
        return None
    return price / norm_eps


def effective_forward_pe(d):
    """forwardPE, unless the operatingMargins/profitMargins gap exceeds
    MARGIN_GAP_THRESHOLD AND normalized_pe runs MARGIN_GAP_RATIO_THRESHOLD+
    above it -- i.e. only when the forward estimate itself looks priced
    for a margin recovery well beyond what current operating margin
    supports, not merely whenever trailing earnings are noisy (that noise
    alone doesn't make the forward number wrong -- see STRA in
    MARGIN_GAP_THRESHOLD's docstring). Falls back to the raw forwardPE
    whenever normalized_pe can't be computed."""
    fwd_pe = to_float(d.get("forwardPE"))
    if fwd_pe is None or fwd_pe <= 0:
        return fwd_pe
    om = to_float(d.get("operatingMargins"))
    pm = to_float(d.get("profitMargins"))
    if om is None or pm is None or (om - pm) < MARGIN_GAP_THRESHOLD:
        return fwd_pe
    norm_pe = normalized_pe(d)
    if norm_pe is None or norm_pe / fwd_pe < MARGIN_GAP_RATIO_THRESHOLD:
        return fwd_pe
    return norm_pe


def pe_rank(rows):
    """Low forwardPE ranks better; missing ranked worst. Uses
    effective_forward_pe rather than the raw forwardPE field directly --
    see its docstring."""
    return rank_ascending(rows, lambda d: effective_forward_pe(d))


def _peer_pe_medians(rows):
    """{industry: (median forwardPE, n)} AND {sector_group: (median
    forwardPE, n)}, across rows that have both an industry and a
    positive forwardPE -- the ticker's own granular Yahoo industry label
    (~130 labels, not broad GICS sectors -- see derive.reconcile_sector)
    and modules.sector_groups.get_sector_group's broader bucket (e.g.
    "Technology", "Financial Services"), the SAME two levels
    modules.simulations pools for its own peer-median P/E (_peer_median).
    MEDIAN, not mean, at both levels: an arithmetic mean is badly
    distorted by outliers in a thin, right-skewed group -- confirmed live
    for Biotechnology (only 41 of 204 tickers even reach scoring, the
    rest excluded as unranked for non-positive forwardPE -- see
    screen_rows), where three barely-profitable names with forwardPE in
    the hundreds/thousands pulled the mean to 99.8 while the median was
    17.4. Shared by industry_pe_rank and sector_pe_rank below -- each
    reads only the level it needs, computed once here rather than twice."""
    by_industry = {}
    by_group = {}
    for _, d in rows:
        industry = d.get("sector")
        fwd_pe = effective_forward_pe(d)
        if not industry or fwd_pe is None or fwd_pe <= 0:
            continue
        by_industry.setdefault(industry, []).append(fwd_pe)
        by_group.setdefault(get_sector_group(industry), []).append(fwd_pe)
    industry_median = {industry: (statistics.median(vals), len(vals)) for industry, vals in by_industry.items()}
    group_median = {group: (statistics.median(vals), len(vals)) for group, vals in by_group.items()}
    return industry_median, group_median


def industry_pe_rank(rows):
    """Low forwardPE relative to its OWN granular industry's peer-median
    forwardPE ranks better -- no sector-group fallback (that's
    sector_pe_rank below, its own separately-weighted factor now rather
    than a fallback folded into this one). Missing industry/forwardPE,
    or an industry with fewer than MIN_INDUSTRY_PEERS peers with a usable
    forwardPE, ranked worst -- same peer-count floor modules.simulations.
    _peer_median uses for its own industryPe anchor, so this factor and
    the simulation's valuation view converge on the same peer group
    instead of disagreeing (confirmed live for INSM: the predecessor
    combined sector_relative_pe_rank compared against a whole-sector
    average and ranked it favorably while the simulation's industry-
    median peer pool showed it at ~5x peer). Split into two factors
    (explicit instruction, 2026-10-30) from the single industry_relative_
    pe_rank this replaces, which folded the sector-group fallback into
    the same factor instead of weighting the two levels independently --
    see sector_pe_rank's own docstring and FACTOR_WEIGHTS' sector_pe/
    industry_pe comment for the weight split."""
    industry_median, _ = _peer_pe_medians(rows)

    def key(d):
        industry = d.get("sector")
        fwd_pe = effective_forward_pe(d)
        if not industry or fwd_pe is None or fwd_pe <= 0:
            return None
        median, n = industry_median.get(industry, (None, 0))
        if n < MIN_INDUSTRY_PEERS:
            return None
        return fwd_pe / median

    return rank_ascending(rows, key)


def sector_pe_rank(rows):
    """Low forwardPE relative to the ticker's BROAD sector group's
    peer-median forwardPE ranks better -- modules.sector_groups.
    get_sector_group's ~11-ish buckets (e.g. "Technology", "Financial
    Services", "Healthcare"), not the granular industry industry_pe_rank
    above uses. This pool is large enough across nearly every group that
    it rarely needs a further fallback of its own; missing sector or
    forwardPE, or a group that somehow still doesn't clear MIN_PEERS,
    ranked worst. See industry_pe_rank's own docstring for why this is a
    separate, independently-weighted factor rather than folded into one
    combined industry-then-sector rank."""
    _, group_median = _peer_pe_medians(rows)

    def key(d):
        industry = d.get("sector")
        fwd_pe = effective_forward_pe(d)
        if not industry or fwd_pe is None or fwd_pe <= 0:
            return None
        median, n = group_median.get(get_sector_group(industry), (None, 0))
        if n < MIN_PEERS:
            return None
        return fwd_pe / median

    return rank_ascending(rows, key)


def fcf_rank(rows):
    """Low priceToFCF ranks better. Negative or missing priceToFCF
    (negative or unavailable free cash flow) carries no real cash-flow
    signal; treated as a fixed 200 instead of excluded, the same
    treatment pe_vs_trailing_rank gives negative/infinite trailingPE.
    Its own independent factor, alongside ev_ebitda_rank below -- both
    measure valuation relative to cash-generating ability, but from
    different angles (priceToFCF's market-cap numerator ignores debt,
    ev_ebitda_rank's enterprise-value numerator folds it in), so kept as
    two separately-weighted factors rather than averaged into one."""
    def effective_price_to_fcf(d):
        fcf = to_float(d.get("priceToFCF"))
        return 200 if fcf is None or fcf < 0 else fcf

    return rank_ascending(rows, effective_price_to_fcf)


def ev_ebitda_rank(rows):
    """Low enterpriseToEbitda ranks better. Positive current EV/EBITDA is
    used directly. When the current multiple is non-positive because EBITDA
    is negative, but forward EPS is positive and enterprise value/share
    count are available, rank an estimated forward EV/EBITDA instead:
    enterpriseValue / (forwardEps * sharesOutstanding). If that forward
    multiple cannot be computed, the row remains ranked worst. This keeps
    genuinely unprofitable or missing-data companies penalized while giving
    growth-stage names with expected earnings a real forward valuation
    measure instead of treating negative trailing EBITDA as the whole story."""
    def effective_ev_ebitda(d):
        current = to_float(d.get("enterpriseToEbitda"))
        if current is not None and current > 0:
            return current
        return forward_ev_ebitda(d)

    return rank_ascending(rows, effective_ev_ebitda)


def pe_vs_trailing_rank(rows):
    """More negative forwardPE - trailingPE ranks better (forward earnings
    cheap relative to trailing). Infinite or negative trailingPE means the
    company lost money over the trailing twelve months and carries no real
    earnings signal; ranked worst instead of substituted with a
    placeholder, since fwd_pe - placeholder would otherwise look like the
    best possible diff for cheap stocks (the opposite of what negative
    earnings should signal)."""
    def key(d):
        trailing_pe = to_float(d.get("trailingPE"))
        fwd_pe = to_float(d.get("forwardPE"))
        if trailing_pe is None or fwd_pe is None or not math.isfinite(trailing_pe) or trailing_pe < 0:
            return None
        return fwd_pe - trailing_pe

    return rank_ascending(rows, key)


def trailing_ps_rank(rows):
    """Low trailingPS (price / trailing-twelve-month revenue) ranks
    better; missing ranked worst. A separate valuation lens from
    pe_rank/fcf_rank/ev_ebitda_rank, not blended with any of them (same
    "independent factors, not averaged" call this project already made
    for fcf_rank vs. ev_ebitda_rank) -- revenue, unlike earnings, free
    cash flow, or EBITDA, is essentially never negative, so this stays
    meaningful for exactly the unprofitable/negative-FCF names where
    those other multiples break down and get ranked worst by
    substitution or exclusion. No special negative-value handling needed
    here the way fcf_rank/ev_ebitda_rank need -- there's no realistic
    negative-revenue case to guard against, and screen_rows already
    pre-filters to positive-forwardPE tickers before scoring starts
    anyway, same as pe_rank."""
    return rank_ascending(rows, lambda d: to_float(d.get("trailingPS")))


# Larger than any real pegRatio in the universe (observed max ~644), so a
# non-positive PEG sorts to the worst end of the valid-value ranking.
PEG_NONPOSITIVE_SENTINEL = 1e6


def peg_rank(rows):
    """HIGH PEG ranks better -- CONTRARIAN (explicit instruction,
    2026-11-22, after rebuilding PEG on corroborated inputs -- see below
    -- made the backtest's backwards reading even more pronounced:
    weekly IC -0.054/t=-1.34, monthly IC -0.096/t=-5.46, both worse than
    the original raw-pegRatio version's -0.007/-0.050). A low PEG means
    the market is pricing in large, hard-to-replicate growth; when that
    growth merely meets consensus (the typical case) there's nothing
    left to re-rate the stock higher on, and any wobble gets punished
    hard -- "priced for perfection," the same shape and reasoning as
    exp_revenue_growth_rank's own contrarian flip (2026-11-13).

    PEG here is OUR OWN effective_forward_pe(d) / reconciled_growth_rate
    (d), not IB's raw pegRatio -- effective_forward_pe (see that
    function) substitutes a margin-based normalized PE when the raw
    forwardPE runs well ahead of what current operating margin supports;
    reconciled_growth_rate (see that function, factored out of
    growth_rank) caps revenueGrowth at trailing earningsGrowth, catching
    inorganic/low-quality top-line growth (DKS-style). This was meant to
    fix PEG's disregard for growth quality -- it does, but the backtest
    shows a more coherent "cheap relative to real, durable growth"
    reading is if anything a stronger contrarian signal here, not a
    weaker one.

    A non-positive PEG (pe<=0, a data artifact -- forwardPE is already
    filtered positive upstream) is not a real priced-for-perfection case
    either way, so it's forced to the worst end regardless of direction
    via a sentinel on the pre-negation side. A missing
    reconciled_growth_rate (no revenueGrowth on file, or growth <= 0) is
    different again: that's data absence/a non-growth case rather than a
    mispriced signal, so it gets a neutral 0.5 (missing=0.5) instead of
    the worst rank -- same reasoning mean_reversion_rank uses for its own
    structurally-different missing case."""
    def key(d):
        growth = reconciled_growth_rate(d)
        if growth is None:
            return None
        pe = effective_forward_pe(d)
        if pe is None:
            return None
        peg = pe / growth
        return -peg if peg > 0 else -PEG_NONPOSITIVE_SENTINEL

    return rank_ascending(rows, key, missing=0.5)


# ---------------------------------------------------------------------- #
#  Quality                                                                 #
# ---------------------------------------------------------------------- #
def _sector_avg_debt_to_equity(rows):
    """MEDIAN non-negative debtToEquity per sector, across rows that have
    both a sector and a non-negative debtToEquity (negative debtToEquity,
    i.e. negative shareholder equity, is excluded so one distressed company
    doesn't skew its sector's baseline). Median, not mean -- same
    outlier-robustness reasoning as _peer_pe_medians above: a single
    heavily-levered name in a thin sector can pull a mean far higher than
    what's typical, the same way it does for forwardPE."""
    values = {}
    for _, d in rows:
        sector = d.get("sector")
        de = to_float(d.get("debtToEquity"))
        if sector and de is not None and de >= 0:
            values.setdefault(sector, []).append(de)
    return {sector: statistics.median(vals) for sector, vals in values.items()}


def debt_rank(rows):
    """Low debtToEquity relative to its sector's average ranks better.
    Negative debtToEquity comes from negative shareholder equity
    (financial distress), not "low debt"; ranked worst, same treatment as
    negative pegRatio."""
    debt_sector_avg = _sector_avg_debt_to_equity(rows)

    def key(d):
        sector = d.get("sector")
        de = to_float(d.get("debtToEquity"))
        avg = debt_sector_avg.get(sector)
        if de is None or de < 0 or not sector or avg is None:
            return None
        return de - avg

    return rank_ascending(rows, key)


# A genuine 5x quick/current ratio is already exceptional liquidity --
# comfortably above the universe's own p95 (~10-11, confirmed live) sits
# too high to matter for a real reading, this is meant to catch the
# near-zero-current-liabilities artifact tier above that (NG 112.6x, BXMT
# 98.6x, CSWC 73.2x, all confirmed live -- though CSWC/BXMT are Financials/
# Real-Estate-classified and already carry 0 weight on this factor
# regardless; NG and similar ordinary operating companies under
# STANDARD_WEIGHTS/GROWTH_WEIGHTS are the names this cap actually
# protects). Same "an outlier can't claim the best rank ahead of a
# genuinely exceptional real number" discipline as ROE_CAP/GROWTH_CAP.
LIQUIDITY_RATIO_CAP = 5.0


def liquidity_rank(rows):
    """Average of high quickRatio and high currentRatio ranks, each capped
    at LIQUIDITY_RATIO_CAP first (see that constant's own comment) so a
    near-zero-current-liabilities artifact can't claim the best rank;
    missing ranked worst."""
    def capped(field):
        def key(d):
            value = to_float(d.get(field))
            return -min(value, LIQUIDITY_RATIO_CAP) if value is not None else None
        return key

    quick_ranks = rank_ascending(rows, capped("quickRatio"))
    current_ranks = rank_ascending(rows, capped("currentRatio"))
    return {symbol: (quick_ranks[symbol] + current_ranks[symbol]) / 2 for symbol, _ in rows}


# Larger than all but the most extreme ~1% of positive returnOnEquity in
# the universe (p99 ~2.0, confirmed live) -- a genuine, exceptional ROE
# lives well under this. Above it is almost always a near-zero (or
# recently-negative) equity-base artifact, not real per-dollar-of-equity
# performance -- confirmed live, NTNX read 374.6 (37,460%!) from years of
# negative shareholder equity turning barely positive, which would
# otherwise claim the single best ROE in the entire universe under a
# plain ascending sort. Same "an outlier can't claim the best rank ahead
# of a genuinely exceptional real number" discipline GROWTH_CAP already
# gives revenueGrowth.
ROE_CAP = 2.0


def roe_rank(rows):
    """High returnOnEquity ranks better, capped at ROE_CAP first (see that
    constant's own comment) so a near-zero-equity artifact can't claim the
    best rank. Negative ROE means negative net income relative to equity —
    a qualitatively worse signal than "low positive" ROE, same treatment
    growth_rank gives negative revenueGrowth."""
    def key(d):
        value = to_float(d.get("returnOnEquity"))
        return -min(value, ROE_CAP) if value is not None and value > 0 else None
    return rank_ascending(rows, key)


# Same "an outlier can't claim the best rank ahead of a genuinely
# exceptional real number" discipline as ROE_CAP -- p99 returnOnAssets
# across the universe is ~0.26 (confirmed live), so 0.5 sits comfortably
# above any real sustained ROA while still catching a near-zero-asset-
# base artifact the same way ROE_CAP catches near-zero-equity ones.
ROA_CAP = 0.5


def roa_rank(rows):
    """High returnOnAssets ranks better, capped at ROA_CAP first (same
    reasoning as roe_rank's own ROE_CAP). Negative ROA means negative net
    income relative to assets -- a qualitatively worse signal than "low
    positive" ROA, same treatment roe_rank gives negative returnOnEquity.
    Deliberately independent of roe_rank rather than folded into it: ROA
    strips out leverage (net income / TOTAL assets, not just equity), so
    a name can look excellent on ROE purely from debt while ROA stays
    ordinary -- see debt_rank for the leverage side of that same
    distinction. New factor (explicit instruction, 2026-12-06), funded by
    -1pp each on fair_value/earnings_pead -- see FACTOR_WEIGHTS' own
    comment."""
    def key(d):
        value = to_float(d.get("returnOnAssets"))
        return -min(value, ROA_CAP) if value is not None and value > 0 else None
    return rank_ascending(rows, key)


def price_to_book_rank(rows):
    """Low priceToBook ranks better; missing or non-positive (negative
    book value -- shareholder-equity distress, not "cheap") ranked worst,
    same neg_if_positive-style treatment pe_rank/peg_rank give their own
    non-positive case. Plain universe-wide ascending rank, same shape as
    pe_rank itself -- NOT sector/industry-peer-adjusted the way
    industry_pe_rank/sector_pe_rank are, since this is meant as that same
    simple global reading for book value specifically (most natural for
    Financials, where P/B is often the more standard multiple than P/E,
    but kept universal rather than Financials-only). New factor (explicit
    instruction, 2026-12-06), funded by -1pp each on fair_value/
    earnings_pead -- see FACTOR_WEIGHTS' own comment."""
    def key(d):
        value = to_float(d.get("priceToBook"))
        return value if value is not None and value > 0 else None
    return rank_ascending(rows, key)


def price_to_tangible_book_rank(rows):
    """Low priceToTangibleBook ranks better; non-positive is the same
    distress carve-out price_to_book_rank gives its own non-positive case.
    Financials-only in practice -- derive.reconcile_price_to_tangible_book
    only ever populates priceToTangibleBook for that sector (see its own
    docstring), so priceToTangibleBook is always missing everywhere else,
    and this factor's own FACTOR_WEIGHTS weight is 0 everywhere but
    Financials, meaning the universal missing=0.5 default below never
    actually matters outside that column. Within Financials, a missing
    value (no filed goodwill/equity data this period) gets the neutral
    0.5 rather than the worst-case default -- a data-coverage gap, not a
    bearish signal about the company, same reasoning peg_rank/
    eps_volatility_rank/earnings_growth_rank already apply via
    rank_ascending's own missing= parameter. New factor (explicit
    instruction, 2026-12-13), replacing fcf_rank's own Financials weight:
    priceToFCF isn't a meaningful valuation multiple for a bank at all
    (see fcf_rank's own docstring and FACTOR_WEIGHTS' comment) -- not a
    data gap to patch with a better source, a conceptual mismatch, so
    this is a genuinely different measure rather than a substitute data
    source for the same ratio."""
    def key(d):
        value = to_float(d.get("priceToTangibleBook"))
        return value if value is not None and value > 0 else None
    return rank_ascending(rows, key, missing=0.5)


def margin_rank(rows):
    """Equally-weighted average of high profitMargins, high
    operatingMargins, high grossMargins, and high ebitdaMargins ranks.
    Negative margins mean the company is losing money on an operating or
    net basis -- a qualitatively worse signal than "low positive"
    margins, same neg_if_positive treatment as revenueGrowth/ROE.
    profitMargins is the all-costs-in bottom line; operatingMargins
    isolates the core business from financing/tax noise; grossMargins
    isolates it further still, before operating expenses (SG&A, R&D);
    ebitdaMargins sits between operating and gross, but D&A-NEUTRAL --
    unlike operatingMargins, it doesn't swing for capital-intensive
    businesses whose D&A is large relative to revenue for reasons
    unrelated to core profitability (explicit instruction, 2026-12-12).
    Four different points along the income statement, so a name can look
    fine on one and weak on another (e.g. strong gross margin eaten up
    by heavy opex spend shows up as a gap between grossMargins and
    operatingMargins specifically; heavy D&A on top of healthy EBITDA
    shows up as a gap between ebitdaMargins and operatingMargins)."""
    profit_margin_ranks = rank_ascending(rows, neg_if_positive("profitMargins"))
    operating_margin_ranks = rank_ascending(rows, neg_if_positive("operatingMargins"))
    gross_margin_ranks = rank_ascending(rows, neg_if_positive("grossMargins"))
    ebitda_margin_ranks = rank_ascending(rows, neg_if_positive("ebitdaMargins"))
    return {
        symbol: (
            profit_margin_ranks[symbol]
            + operating_margin_ranks[symbol]
            + gross_margin_ranks[symbol]
            + ebitda_margin_ranks[symbol]
        ) / 4
        for symbol, _ in rows
    }


def eps_volatility_rank(rows):
    """Low epsVolatility ranks better. epsVolatility (see
    IBApp._eps_volatility) is stdev/mean(|value|) of the last (up to) 5
    years' annual Diluted EPS -- always >= 0, so no negative-value
    special case is needed the way margin_rank/roe_rank/growth_rank each
    need one; same plain "low is better, never negative" shape as
    trailing_ps_rank. A distinct quality/predictability signal from
    eps_trend_rank (which reads consensus ESTIMATE revisions, forward-
    looking) -- this instead reads how much a company's own REPORTED
    earnings have actually swung year to year, backward-looking. A
    missing reading means the company doesn't have the >= 3 annual
    Diluted EPS prints _eps_volatility needs (a recent listing) -- a
    handful of names, and data absence rather than "most erratic earnings
    in the universe" -- so it gets a neutral 0.5 (missing=0.5) rather
    than the worst rank, same reasoning mean_reversion_rank uses for its
    own structurally-different missing case."""
    return rank_ascending(rows, lambda d: to_float(d.get("epsVolatility")), missing=0.5)


# ---------------------------------------------------------------------- #
#  Growth & momentum                                                      #
# ---------------------------------------------------------------------- #
# +300%; triple-digit YoY growth is already exceptional -- see IBApp.py's
# comment above MARGIN_FLOOR/MARGIN_CAP for why a near-zero-revenue name's
# growth ratio needs capping at all (same base-effect problem, JOBY-style).
# Clamped here, for ranking only -- IBApp.py stores revenueGrowth raw and
# uncapped, so the screener still shows the actual number; only the value
# rank_ascending sees below is capped.
GROWTH_CAP = 3.0


def reconciled_growth_rate(d):
    """revenueGrowth corroborated against trailing earningsGrowth: when
    earnings grew slower than revenue (or shrank), revenue growth is
    credited only up to max(earningsGrowth, 0). That catches inorganic /
    low-quality top-line growth -- an all-cash acquisition (DKS: +53%
    revenueGrowth / -26% earningsGrowth from the Foot Locker deal, then
    -27% the next week), a low-margin roll-up, unprofitable expansion, or
    an all-stock deal where issuance inflates the total-company figure.
    Missing earningsGrowth just means no corroboration cap. Capped at
    GROWTH_CAP (both legs, for symmetry) so a near-zero-revenue base-
    effect artifact can't dominate -- see GROWTH_CAP's own comment.

    Both revenueGrowth and earningsGrowth are the RECONCILED figures by
    the time they reach here (see modules.derive) -- a recency-weighted
    trailing-quarter blend for revenue, a 0.5 Q + 0.5 filed-FY blend for
    earnings, each with a Tier-A corruption override -- not Yahoo's raw
    single-quarter ratios. The raw quarterly figures stay visible as
    earningsGrowthQ / the R_ columns.

    Factored out of growth_rank so peg_rank can build its own PEG on this
    corroborated figure instead of IB's raw pegRatio (see peg_rank)."""
    value = to_float(d.get("revenueGrowth"))
    if value is None or value <= 0:
        return None
    value = min(value, GROWTH_CAP)
    earnings = to_float(d.get("earningsGrowth"))
    if earnings is not None:
        earnings = min(earnings, GROWTH_CAP)
        if earnings < value:
            value = min(value, max(earnings, 0.0))
    return value if value > 0 else None


def growth_rank(rows):
    """High revenueGrowth ranks better; negative growth ranked worst, not
    just low. See reconciled_growth_rate for the corroboration-against-
    earnings and capping logic applied before ranking."""
    def key(d):
        value = reconciled_growth_rate(d)
        return -value if value is not None else None
    return rank_ascending(rows, key)


def earnings_growth_rank(rows):
    """Scores on earningsMarginDelta -- the year-over-year change in
    profit margin: the average of a net-margin delta (EPS / revenue-per-
    share YoY) and an operating-margin delta (operating income / revenue
    YoY) where both are available, else whichever one is (see
    modules.derive.earnings_margin_delta). Higher = margin expanding =
    better. Chosen over a raw EPS growth RATE because a rate blows up off a
    tiny/negative prior-year EPS (MU $0.70 -> $7.59 is +984% but only +0.30
    here; a loss -> profit swing is just a positive difference, no
    artifact). Already clamped to +/-EARN_MARGIN_DELTA_CAP at source. A
    MISSING value is ranked NEUTRAL (missing=0.5), not worst: data absence
    isn't a bearish signal, same as peg_rank/eps_volatility_rank.

    Its own factor alongside growth_rank (revenue growth) -- top-line and
    bottom-line trend are distinct signals. growth_rank separately uses
    the reconciled earningsGrowth RATE as a one-way cap on revenue growth
    (a different question -- did earnings keep pace), never as a reward."""
    def key(d):
        value = to_float(d.get("earningsMarginDelta"))
        return -value if value is not None else None
    return rank_ascending(rows, key, missing=0.5)


def earnings_surprise_rank(rows):
    """High earningsSurpriseAvg (see derive.earnings_surprise_from_statements
    -- trailing average reported-vs-estimate EPS surprise %, capped and
    averaged over the last several actually-reported quarters) ranks
    better; missing ranked NEUTRAL (0.5), same convention as
    earnings_growth_rank/eps_volatility_rank -- no track record on file
    (thin coverage, recent IPO) isn't itself a bearish signal. A
    DIFFERENT signal from eps_trend_rank (analyst ESTIMATES moving before
    the print) and epsVolatility (dispersion of reported EPS itself) --
    this is the historical beat/miss track record -- the surprise-
    PERSISTENCE half of what this data can capture. See
    earnings_pead_rank below for the other half (post-earnings-
    announcement drift, a different, recency-weighted read on the same
    underlying data). 2% everywhere -- explicit instruction, funded by
    trimming short_interest_rank (see FACTOR_WEIGHTS' own comment for
    why)."""
    def key(d):
        value = to_float(d.get("earningsSurpriseAvg"))
        return -value if value is not None else None
    return rank_ascending(rows, key, missing=0.5)


def earnings_pead_rank(rows):
    """High earningsPead (see derive.earnings_pead_from_statements --
    the most recent quarter's surprise alone, decayed to 0 over
    derive.PEAD_DECAY_DAYS) ranks better; missing ranked NEUTRAL (0.5) --
    covers both "no reported quarter on file" and "the last one has fully
    decayed," neither of which is bearish (see that function's own
    docstring for why both resolve the same way here). The post-earnings-
    announcement-DRIFT half of what earningsDates can capture -- a fast-
    moving, event-driven read on the MOST RECENT print specifically,
    unlike earnings_surprise_rank's slow-moving multi-quarter average
    just above. 2% everywhere -- same funding as earnings_surprise_rank,
    see FACTOR_WEIGHTS' own comment."""
    def key(d):
        value = to_float(d.get("earningsPead"))
        return -value if value is not None else None
    return rank_ascending(rows, key, missing=0.5)


def eulerpool_peg_rank(rows):
    """HIGH Eulerpool-based PEG ranks better -- CONTRARIAN, same "priced
    for perfection" reasoning as peg_rank (see that function's own
    docstring). A genuinely Eulerpool-anchored PEG variant, not just a
    second read on the same yfinance-anchored inputs peg_rank already
    uses:
    - Numerator: price / fwdEps1y -- Eulerpool's own next-FY consensus
      EPS (blended 50/50 with yfinance, see derive.reconcile_forward_eps
      -- same anchor modules.simulations' own EPS-path already reads),
      divided fresh here rather than reusing yfinance's own forwardPE
      field.
    - Denominator: eulerRevGrowth1y -- Eulerpool's own forward (this-FY
      -> next-FY) consensus REVENUE growth. Explicitly NOT a blend (see
      reconcile_forward_eps' own docstring) and forward-looking, unlike
      peg_rank's reconciled_growth_rate (trailing revenueGrowth capped by
      trailing earningsGrowth). exp_revenue_growth_rank already trades
      eulerRevGrowth1y alone, contrarian, on the same "priced for
      perfection" logic; this factor asks the PEG-style question
      instead -- is the current PRICE, not just the growth rate itself,
      already baking that forward growth in.

    Weighted 0% everywhere (explicit instruction, 2026-12-12): brand new,
    no backtest confirmation yet that this combination is predictive on
    this universe -- same "exists, contributes nothing yet" treatment
    insiders_rank/options_rank each got before their own validation.

    Non-positive PEG sorts to the worst end via PEG_NONPOSITIVE_SENTINEL,
    same as peg_rank. Missing eulerRevGrowth1y/fwdEps1y/price gets a
    neutral 0.5 instead -- no Eulerpool coverage isn't itself a bearish
    signal."""
    def key(d):
        growth = to_float(d.get("eulerRevGrowth1y"))
        if growth is None or growth <= 0:
            return None
        price = to_float(d.get("price"))
        fwd_eps = to_float(d.get("fwdEps1y"))
        if price is None or fwd_eps is None or fwd_eps <= 0:
            return None
        pe = price / fwd_eps
        peg = pe / growth
        return -peg if peg > 0 else -PEG_NONPOSITIVE_SENTINEL

    return rank_ascending(rows, key, missing=0.5)


def exp_revenue_growth_rank(rows):
    """LOW eulerRevGrowth1y ranks better -- CONTRARIAN (explicit
    instruction, 2026-11-13, after the backtest rank-IC check found this
    factor at -0.0756 pooled, consistently negative in every model
    column, at its old "high growth ranks better" polarity -- i.e. the
    Street's own forward revenue-growth consensus predicts WORSE forward
    returns the higher it is, not better. Same shape as
    sector_rel_strength/short_interest/short_volume_ratio's own
    deliberately-contrarian direction: a stock priced for big expected
    top-line growth has nothing left to re-rate it higher on if growth
    merely meets consensus, and gets punished hard on any wobble --
    "priced for perfection"). Missing ranked NEUTRAL (0.5), same
    convention as earnings_growth_rank/fair_value_rank -- no Eulerpool
    coverage isn't itself a signal either way. eulerRevGrowth1y (see
    modules.derive.reconcile_forward_eps) is Eulerpool's own forward
    consensus revenue growth for the year ahead
    (fwdRevenue1y/fwdRevenue0y - 1), a genuinely different signal from
    growth_rank's own revenueGrowth: that one is TRAILING (yfinance,
    reconciled against SEC filings) and earnings-corroborated; this one is
    the Street's own forward-looking number, no earnings-quality cap
    applied (a forward consensus is already the analysts' best guess at
    what will show up in earnings, not a raw top-line figure that could
    diverge from it the way a trailing actual can). Same GROWTH_CAP
    ceiling as growth_rank, for the same reason -- keeps a tiny-revenue-
    base artifact from claiming the single most extreme rank (now worst,
    not best) ahead of a real, still-exceptional growth number."""
    def key(d):
        value = to_float(d.get("eulerRevGrowth1y"))
        if value is None:
            return None
        return min(value, GROWTH_CAP)
    return rank_ascending(rows, key, missing=0.5)


# momentum_rank used to run the daily Money Flow Index/RSI (see
# IBApp._money_flow_index/_relative_strength_index) through a fixed
# "sweet spot" curve that penalized extreme-HIGH readings (near 100)
# almost as hard as extreme-low ones -- because a raw MSI near 100 meant
# "chasing an already-overbought, reversal-prone stock," a real risk on
# THAT indicator's own ~1-3 week timeframe.
#
# REPLACED (explicit instruction) along with `momentum` itself -- first by
# a 10-20 day Trend Score, now (2026-10-01) by the next-day Reversal Score
# (see modules.derive.reconcile_momentum for the evidence). The field is
# already a 0-100 score with "100 = best for a long" baked in, so this
# stays a plain linear read -- no extra curve on top.
def momentum_rank(rows):
    """Reversal (see modules.derive.reconcile_momentum) -- the next-day
    Reversal Score, 0-100, 100 = weak close / oversold / recent loser,
    i.e. most bullish for tomorrow -- scored as a direct linear read
    (rank = 1 - value/100), NOT a population-relative rank_ascending call:
    the field is ALREADY a cross-sectional percentile blend, so re-deriving
    "good" from this file's own ranking machinery would repeat the same
    step twice. Missing ranked worst, same convention as most other
    factors here."""
    result = {}
    for symbol, d in rows:
        value = to_float(d.get("momentum"))
        result[symbol] = 1.0 if value is None else 1.0 - value / 100.0
    return result


# Sector relative strength vs. market, 60 trading days trailing (see
# modules.derive.reconcile_sector_relative_strength for the evidence and the
# field's own sign convention). CONTRARIAN: a sector that has outperformed
# the market over the trailing window tends to underperform it afterward, so
# a LOWER sectorRelStrength (the sector lagged the market) ranks BETTER for
# a long -- rank_ascending's default direction, no sign flip needed. Missing
# ranked worst (1.0), same default as most factors here -- a ticker whose
# sector couldn't be computed (too few priced members) is the exception
# case, not the common one.
def sector_relative_strength_rank(rows):
    return rank_ascending(rows, lambda d: to_float(d.get("sectorRelStrength")))


def eps_trend_rank(rows):
    """Average of high epsRevision0y and high epsRevision1y ranks;
    missing ranked NEUTRAL (0.5), not worst. Each is the consensus EPS
    estimate's 30-day revision trend -- the capped (current estimate -
    the estimate 30 days ago) / abs(30-days-ago estimate), for the
    current ("0y") and next ("+1y") fiscal year respectively (see
    IBApp.get_forward_pe / IBApp._eps_revision, from yfinance's
    get_eps_trend()). Positive means analysts have been raising the
    estimate over the last month (a bullish signal distinct from
    analyst_conviction_rank's point-in-time target-price/recommendation
    snapshot -- this one's a trend), negative means cuts. Averages the
    two periods' ranks, same "independently-meaningful sub-metrics on
    incompatible scales" pattern as margin_rank/liquidity_rank/
    short_interest_rank. Missing = neutral (same reasoning as
    mean_reversion_rank): a thinly-covered small-cap with no
    estimate-revision history isn't sending a bearish signal, it's a
    coverage gap -- scoring it worst systematically penalised exactly
    those names (e.g. small-cap shipping) regardless of fundamentals.

    Also blends in eulerEpsRevision0y/1y -- the SAME idea (consensus EPS
    estimate revision trend) from a second, independent source
    (Eulerpool's get_estimates instead of yfinance's get_eps_trend(), see
    derive.reconcile_eulerpool_eps_revision), a 25-day lookback instead of
    yfinance's fixed 30 (explicit instruction, 2026-12-10). Guarded on
    whether ANY row actually has a value yet: this leg starts out
    universally None (derive.eulerpool_eps_revisions_from_history has
    nothing to diff against until ~25 days of archived snapshots exist --
    see modules.eulerpool.archive_forward_eps_snapshot), and blending in a
    rank that's neutral (0.5) for EVERY row would just dilute the real
    yfinance signal by half in the meantime, not add information. Once
    real values start showing up, it's averaged in on equal footing with
    the two yfinance legs (four sub-ranks total, missing=0.5 each) rather
    than collapsed into one combined "best available" per period --
    simpler, and each source can disagree without one hiding the other."""
    rev_0y_ranks = rank_ascending(rows, neg_eps_revision("epsRevision0y"), missing=0.5)
    rev_1y_ranks = rank_ascending(rows, neg_eps_revision("epsRevision1y"), missing=0.5)
    has_euler_data = any(d.get("eulerEpsRevision0y") is not None or d.get("eulerEpsRevision1y") is not None for _, d in rows)
    if not has_euler_data:
        return {symbol: (rev_0y_ranks[symbol] + rev_1y_ranks[symbol]) / 2 for symbol, _ in rows}
    euler_0y_ranks = rank_ascending(rows, neg_eps_revision("eulerEpsRevision0y"), missing=0.5)
    euler_1y_ranks = rank_ascending(rows, neg_eps_revision("eulerEpsRevision1y"), missing=0.5)
    return {
        symbol: (rev_0y_ranks[symbol] + rev_1y_ranks[symbol] + euler_0y_ranks[symbol] + euler_1y_ranks[symbol]) / 4
        for symbol, _ in rows
    }


def forecast_return_rank(rows):
    """Ranks on simReturn = (simPrice / currentPrice) - 1 from
    modules/simulations.py's EPS-driven Monte Carlo (see that module's own
    docstring). simPrice is the p5/p95-winsorized MEAN of the simulated-
    path price distribution, scaled by the risk-premium multiple haircut
    (a more uncertain earnings stream priced at a lower multiple). Higher
    simReturn ranks better.

    Injected into each row dict by write_sorted_screen_csv (main.py) from
    data/output/simulations.json before scoring. A ticker with no
    simulations entry is ranked worst, same treatment as every other
    factor's missing data.

    forecastReturn was an equal-weight second leg until it was dropped:
    its confidence shrink toward current price and the risk-premium
    haircut on simPrice serve overlapping purposes, and simReturn is the
    one that carries the uncertainty markdown. forecastReturn / simSharpe
    are still injected for reference but no longer scored here."""
    return rank_ascending(rows, neg_perf("simReturn"))


def sim_sharpe_ratio_rank(rows):
    """Ranks on simReturn / simReturnVol -- the PLAIN risk-adjusted-return
    ratio, deliberately NOT modules.simulations' own simSharpe field
    (the Modified/Israelsen Sharpe: divides by vol when excess_return>=0,
    MULTIPLIES by vol when excess_return<0). That asymmetric treatment
    fixes a real problem for ranking LONG candidates against each other
    (two bad longs with the same negative return: the lower-vol one should
    rank better, and multiplying achieves that) -- but it isn't
    odd-symmetric in simReturn (simSharpe(-x) != -simSharpe(x)), so
    reading the SAME ranked list from its other end (as this factor's
    score does for short candidates, by construction of the shared
    "lower composite score is better" ranking) silently inverts which
    side of a vol tradeoff looks attractive. Confirmed live: a stock at
    simReturn=-5%/vol=10% and another at simReturn=-5%/vol=20% get
    simSharpe -0.005 and -0.010 respectively -- reading bottom-up (as a
    short signal) picks the HIGHER-vol one as the "better short," exactly
    backwards, since a short wants the lower-vol version of the same
    expected move, same as a long does. The plain ratio IS odd-symmetric
    (x/v = -(-x/v)), so the top and bottom of ITS ranking are exact
    mirror images -- mathematically identical to sign-flipping simReturn
    and recomputing from scratch (the same convention
    modules.portfolio_optimizer._leg_stats already uses for the realized
    short leg's own Sharpe), with no separate short-side formula needed.
    Missing/non-positive simReturnVol (no simulation entry, or a
    degenerate zero-vol read) ranks worst, same treatment as every other
    factor's missing data."""
    def key(d):
        sim_return = to_float(d.get("simReturn"))
        sim_return_vol = to_float(d.get("simReturnVol"))
        if sim_return is None or sim_return_vol is None or sim_return_vol <= 0:
            return None
        return -(sim_return / sim_return_vol)
    return rank_ascending(rows, key)


def sim_prob_above_rank(rows):
    """Ranks on probAboveCurrentPrice, the share of Monte Carlo paths in
    simPriceDistribution that end above today's price. A separate
    dimension from simReturn (the winsorized mean/quantile of that same
    distribution): two tickers can share a similar simReturn while one
    has a much fatter share of paths clearing today's price -- a
    downside-skewed distribution with a long left tail can still show a
    middling simReturn even though most individual paths are up. Higher
    probAboveCurrentPrice ranks better.

    Injected into each row dict by write_sorted_screen_csv (main.py) from
    simulations.json's simPriceDistribution.probAboveCurrentPrice. A
    ticker with no simulations entry is ranked worst, same treatment as
    every other factor's missing data."""
    return rank_ascending(rows, neg_perf("probAboveCurrentPrice"))


# ---------------------------------------------------------------------- #
#  Analyst conviction                                                     #
# ---------------------------------------------------------------------- #
def analyst_conviction_rank(rows, consensus_scores=None):
    """Now consensus_scores alone (see UPDATE 2 below) -- originally an
    average of three legs -- sentiment (targetUpside blended with
    Eulerpool's analyst_consensus_score, see below), recommendationMean,
    and target-price dispersion -- each still a "low ranked worst" ranks
    the way it always has, only the first leg changed.

    sentiment leg: targetUpside alone says "yfinance's analysts expect it
    to rise"; consensus_scores (modules.scoring.analyst_consensus_score,
    Eulerpool's OWN per-firm rating history mapped to a -1..1 tier scale
    and averaged) is an INDEPENDENTLY-SOURCED second read on the exact
    same question. Explicit instruction after confirming the two agree
    substantially in practice (r = +0.38 at n=1802, by far the strongest
    relationship in a universe-wide correlation check against every other
    factor here) -- Option 2 of three considered: blend them into one
    leg (this), rather than adding consensus as an independent 4th vote
    (Option 1, which would have silently let "is the Street bullish"
    carry ~2/4 of the whole factor instead of 1/3, since upside and
    consensus already measure closely related things) or a
    disagreement-penalizing nonlinear blend (Option 3, not chosen --
    more defensible in principle but a bigger behavioral change than
    what two correlated vendors landing on similar numbers calls for).
    Averaging the two ranks here is confirmatory noise-reduction, not
    double-counting: two independent vendors agreeing is a MORE reliable
    "Street is bullish" read than either alone, and the leg still counts
    for exactly 1/3 of analyst_conviction_rank either way.

    A ticker missing Eulerpool coverage (consensus_scores has no entry --
    confirmed live, ~2.4% of the universe) falls back to targetUpside
    ALONE for the sentiment leg rather than being penalized for a
    third-party vendor's coverage gap -- same "missing isn't itself
    bearish" principle this file applies everywhere else, deliberately
    NOT the same treatment targetUpside itself gets when IT'S missing
    (ranked worst, unchanged from before) since that's this ticker's OWN
    analyst coverage being thin, a real signal, not a vendor gap.

    recommendationMean asks whether analysts are also confident enough to
    call it a buy, since a mean target can look high just from a stale or
    thinly-covered outlier; dispersion -- (targetHighPrice -
    targetLowPrice) / targetMeanPrice -- penalizes real disagreement
    about the outlook that the mean alone hides (e.g. a $83-$225 target
    range around a $110 stock). Negative upside, a 0 or missing
    recommendationMean, and a missing/inconsistent target triple are all
    ranked worst, same as before this change.

    UPDATE: targetUpside dropped from the sentiment leg entirely --
    explicit instruction, after a 4-week backtest cross-section showed it
    correlated NEGATIVELY with next-week Long return (rho=-0.091 overall,
    negative in 3 of 4 weeks) -- backwards from what the factor is meant
    to predict. Read as stale-target lag: a sell-side target gets revised
    UP after a stock has already rallied and DOWN after it's already
    fallen, so a big targetUpside gap often just flags recent weakness
    the Street hasn't caught up to yet, not genuine unpriced upside --
    over a one-week horizon that continues (momentum), it doesn't close.
    consensus_scores (Eulerpool's independently-sourced per-firm rating
    history, r=+0.38 with targetUpside per this function's own docstring
    above) was already confirmed to measure closely the same "is the
    Street bullish" question without that reactive-lag issue, so the
    sentiment leg is now consensus_scores alone (missing=0.5, same
    fallback this leg already used). ~1/6 of analyst_conviction_rank's
    overall weight (roughly half of one of its three legs) moved to
    forecast_return instead -- see FACTOR_WEIGHTS' own "analyst"/
    "forecast_return" rows.

    UPDATE 2: the other two legs dropped too, explicit instruction, after
    the factor-ranking table this session showed both backwards on the
    same 4-week cross-section: recommendationMean rho=+0.060 (wrong sign
    -- low mean/strong-buy should predict higher return, not lower) and
    targetDispersion rho=-0.012 (indistinguishable from no signal).
    analyst_conviction_rank is now consensus_ranks alone. Their share of
    the "analyst" weight (1/3 each, 0.01 out of 0.03, uniform across all
    five sector profiles) moved out of this factor entirely --
    recommendationMean's 0.01 to "mean_reversion" (Reversal Score, the
    single strongest validated predictor this session), targetDispersion's
    0.01 to "momentum" (Trend Score, also strongly validated once tuned to
    the right horizon) -- see FACTOR_WEIGHTS' own rows.

    UPDATE 3 (explicit instruction, 2026-11-18): revived as a CONTRARIAN
    factor at 2% weight (funded by short_interest_rank's own -2pp, see
    FACTOR_WEIGHTS' own comment), on the same logic already applied to
    that factor and to sector_relative_strength_rank -- a consensus
    already heavily bullish is a crowded trade with the easy upside
    priced in, not a genuine edge, the same "fade what's already loved"
    read targetUpside's own removal above was ABOUT TO be read as (stale-
    target lag) but didn't actually apply to: consensus_scores doesn't
    share that lag mechanism, so a flat reversal of its sign is a fresh
    hypothesis, not a retry of the same discredited leg. Sign simply
    flipped from the old (bullish-is-good) ranking -- high consensus now
    ranks WORST, not best."""
    consensus_scores = consensus_scores or {}
    consensus_augmented = [(symbol, {**d, "_consensusScore": consensus_scores.get(symbol)}) for symbol, d in rows]
    consensus_ranks = rank_ascending(
        consensus_augmented,
        lambda d: d["_consensusScore"] if d.get("_consensusScore") is not None else None,
        missing=0.5,
    )

    return {symbol: consensus_ranks[symbol] for symbol, _ in rows}


# ---------------------------------------------------------------------- #
#  Short interest (contrarian)                                            #
# ---------------------------------------------------------------------- #
def load_short_interest_scores(short_interest_file, raw_data_file, short_volume_file=None):
    """{ticker: {pctOfFloat, daysToCover, changePercent, shortVolumeRatio}},
    blending FINRA's own biweekly settlement file (finra.fetch_short_interest
    -- currentShortPositionQuantity/daysToCoverQuantity/changePercent) with
    raw_data.json's own floatShares (already on disk from the normal
    yfinance pass -- no separate fetch needed here) to turn FINRA's raw
    share count into the same percent-of-float scale short_interest_rank
    always ranked on. changePercent -- FINRA's own period-over-period %
    change in short interest -- has no yfinance equivalent at all; it's a
    genuinely new signal (whether the short build is accelerating or
    unwinding), not a fresher version of an existing one.

    For a ticker NOT in FINRA's file (only Buy/Sell-rated tickers get
    fetched -- see main.download_short_interest -- so ~a third of the
    universe is missing on any given run), pctOfFloat falls back to
    raw_data.json's own sharesShort / floatShares. That's still a CURRENT
    figure, unlike yfinance's PRE-COMPUTED shortPercentOfFloat ratio,
    which is not: for a recent IPO (NAVN) it still divides by the tiny
    immediate-post-IPO float and reads 32.7% where sharesShort/floatShares
    -- and FINRA -- both say ~6.5%. daysToCover/changePercent stay None
    for these (no yfinance equivalent worth trusting), so their
    short_interest_rank still leans mostly on whichever FINRA legs it has;
    only pctOfFloat is filled. A ticker with neither a FINRA row nor
    usable sharesShort/floatShares is left out entirely --
    short_interest_rank ranks a missing score worst, same as every other
    factor's missing data.

    shortVolumeRatio comes from a THIRD, independent source when
    `short_volume_file` is given (modules.eulerpool.fetch_short_volume's
    cached SHORT_VOLUME_FILE) -- a trailing 10-trading-day average of
    FINRA's own DAILY short-sale volume ratio (what fraction of a day's
    trading is short-sold), not a fresher copy of pctOfFloat/daysToCover/
    changePercent (all three are point-in-time SNAPSHOTS of an
    outstanding short POSITION, updated biweekly): this is a rolling read
    on short-side trading ACTIVITY, updated daily. Merged in independently
    of whether a ticker has a FINRA settlement row at all -- a ticker
    missing from `finra` but present in short_volume gets an entry here
    with only shortVolumeRatio set, same graceful-degrade spirit as the
    yfinance-components fallback below."""
    try:
        with open(short_interest_file) as f:
            finra = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        finra = {}
    try:
        with open(raw_data_file) as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        raw = {}
    try:
        with open(short_volume_file) as f:
            short_volume = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        short_volume = {}

    scores = {}
    for ticker, row in finra.items():
        float_shares = to_float(raw.get(ticker, {}).get("floatShares"))
        current = to_float(row.get("currentShortPositionQuantity"))
        pct_of_float = current / float_shares if current is not None and float_shares else None
        scores[ticker] = {
            # Rounded to 4 dp (0.01% granularity) so the value that flows
            # through to sorted_screen.csv / recommendations.json / the UI
            # is a clean figure, not a full-precision quotient like
            # 0.06299876351196883. daysToCover/changePercent already come
            # from FINRA at 2 dp. Ranking is on ordering only, so this has
            # no meaningful effect on short_interest_rank.
            "pctOfFloat": round(pct_of_float, 4) if pct_of_float is not None else None,
            "daysToCover": to_float(row.get("daysToCoverQuantity")),
            "changePercent": to_float(row.get("changePercent")),
        }

    # yfinance-components fallback for every raw_data ticker FINRA didn't cover.
    for ticker, d in raw.items():
        if ticker in scores:
            continue
        shares_short = to_float(d.get("sharesShort"))
        float_shares = to_float(d.get("floatShares"))
        if shares_short is None or not float_shares:
            continue
        scores[ticker] = {
            "pctOfFloat": round(shares_short / float_shares, 4),
            "daysToCover": None,
            "changePercent": None,
        }

    for ticker, entry in short_volume.items():
        ratio = to_float((entry or {}).get("shortVolumeRatio"))
        if ratio is None:
            continue
        scores.setdefault(ticker, {"pctOfFloat": None, "daysToCover": None, "changePercent": None})
        scores[ticker]["shortVolumeRatio"] = round(ratio, 4)

    return scores


def short_interest_rank(rows, short_interest_scores):
    """Average of low pct-of-float and low change-percent ranks (see
    load_short_interest_scores for where both come from); missing ranked
    worst. UPDATE (reverted to a plain quality signal, explicit
    instruction 2026-11-20): this used to be run contrarian/squeeze-
    potential (high short interest, and a position still BUILDING,
    scored BETTER) -- flipped back to the standard direction (low short
    interest, and a position shrinking, scores better) after checking
    its live rank-IC under the contrarian framing: overall -0.027 (t
    -1.08), and backwards (negative) in Standard/Financials/Utilities
    alike, only barely positive in Real Estate -- not significant either
    way (|t| < 2), but directionally the squeeze thesis wasn't showing up
    in this data, while flipping the sign (exactly negating IC/t, since
    Spearman correlation flips sign under a monotonic rank reversal)
    lands positive in those same three models. Neither direction clears
    the usual significance bar, so this is a priors call, not a proven
    one: picked the direction that's at least pointing the ordinary
    "heavily/increasingly shorted names tend to lag" way rather than the
    one measured backwards against this project's own data.

    pctOfFloat (short interest normalized to tradable float) is the
    standard, cross-company-comparable short-interest metric;
    changePercent adds a momentum read pctOfFloat doesn't have on its own
    -- a position still shrinking (negative changePercent) is now the
    better side, same as a lower absolute level. Averaging ranks (not raw
    values, which are on incompatible scales) blends both dimensions
    equally.

    daysToCover was a third leg here -- pulled out into its own standalone
    days_to_cover_rank/FACTOR_WEIGHTS["days_to_cover"] instead (explicit
    instruction, 2026-11-13, after confirming its own rank-IC in isolation
    was ~0 (-0.003) -- essentially no predictive power on its own, just
    diluting this blend's average down from what pctOfFloat alone tested
    at (+0.040) -- the same shape of finding that got shortVolumeRatio
    split out earlier). Same reasoning as shortVolumeRatio (USED to be a
    fourth leg here -- see short_volume_ratio_rank's own docstring) for
    WHY it's split rather than dropped outright: days-to-cover still
    captures a real, different dimension (how much actual squeeze
    pressure a given short position carries, not just its size), it just
    needs its own independently-checkable weight rather than diluting
    this one. NOTE: days_to_cover_rank/short_volume_ratio_rank are STILL
    run contrarian (high ranks better) -- this reversal is scoped to this
    function's own two legs only, not re-checked for the other two."""
    augmented = [(symbol, {**d, **(short_interest_scores.get(symbol) or {})}) for symbol, d in rows]
    pct_float_ranks = rank_ascending(augmented, lambda d: to_float(d.get("pctOfFloat")))
    change_pct_ranks = rank_ascending(augmented, lambda d: to_float(d.get("changePercent")))
    return {
        symbol: (pct_float_ranks[symbol] + change_pct_ranks[symbol]) / 2
        for symbol, _ in rows
    }


def days_to_cover_rank(rows, short_interest_scores):
    """High daysToCover (FINRA's shares-short / average daily volume --
    see load_short_interest_scores) ranks better; missing ranked worst.
    Same contrarian direction as short_interest_rank/short_volume_ratio_
    rank (squeeze-potential bet, not a quality signal) -- split out of
    short_interest_rank's own blend (see that function's own docstring)
    so its rank-IC can be checked independently rather than being diluted
    into a single number."""
    augmented = [(symbol, {**d, **(short_interest_scores.get(symbol) or {})}) for symbol, d in rows]
    return rank_ascending(augmented, high_is_better_key("daysToCover"))


def short_volume_ratio_rank(rows, short_interest_scores):
    """High shortVolumeRatio (Eulerpool's own daily FINRA short-sale-
    volume tape, 10-trading-day trailing average -- see
    modules.eulerpool.fetch_short_volume) ranks better; missing ranked
    worst. Same contrarian direction as short_interest_rank (more of a
    name's DAILY trading being short-side activity is a squeeze-potential
    bullish tell, not a quality signal) but a genuinely independent,
    faster-moving dimension from that factor's three FINRA-settlement-
    file legs: this is updated daily rather than biweekly, so a name
    where short-side trading is intensifying between settlement dates
    shows up here before it would in the next pctOfFloat/daysToCover/
    changePercent reading. Split out into its own standalone,
    independently-weighted factor (explicit instruction, 2026-10-31) from
    what used to be a 1-of-4 leg folded into short_interest_rank, so its
    own rank-IC can be checked on its own rather than averaged away
    inside that blend."""
    augmented = [(symbol, {**d, **(short_interest_scores.get(symbol) or {})}) for symbol, d in rows]
    return rank_ascending(augmented, high_is_better_key("shortVolumeRatio"))


# ---------------------------------------------------------------------- #
#  Options sentiment -- IB option-chain volume/OI (modules.options)       #
# ---------------------------------------------------------------------- #
def load_option_sentiment_scores(option_chain_activity_file):
    """{ticker: raw bullish-minus-bearish score} from
    OPTION_CHAIN_ACTIVITY_FILE's most recent collected date (see
    modules.options.collect_option_chain_activity). First-pass version of
    the Z-scored formula sketched in that module's own docstring (0.30*Z
    (relative call activity) - 0.30*Z(relative put activity) - 0.20*Z
    (delta put/call ratio) - 0.20*Z(delta IV skew)): the DELTA terms need
    at least two collected days to compute a day-over-day change, and this
    factor is brand new (one collection run so far), so for now this is
    just that one day's own put/call volume ratio and OTM IV skew (call
    IV minus put IV at the nearest strikes either side of spot -- not yet
    cross-sectionally Z-scored, options_rank below does that via
    rank_ascending the same way every other factor here is turned into a
    0-1 rank).

    Weighted 0.0 everywhere in FACTOR_WEIGHTS (explicit instruction,
    2026-12-06): collection only started recently and there's no forward-
    return check yet confirming either leg is predictive on this universe
    -- same "exists, contributes nothing yet" treatment insiders_rank got
    before its own factor-performance check. Revisit the delta terms once
    OPTION_CHAIN_ACTIVITY_FILE has several days on file.

    {} if the file doesn't exist yet or has no collected dates."""
    try:
        with open(option_chain_activity_file) as f:
            store = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not store:
        return {}
    latest = store[max(store.keys())]
    scores = {}
    for ticker, contracts in (latest.get("tickers") or {}).items():
        call_volume = sum(to_float(c.get("volume")) or 0 for c in contracts if c.get("right") == "C")
        put_volume = sum(to_float(c.get("volume")) or 0 for c in contracts if c.get("right") == "P")
        total_volume = call_volume + put_volume
        if not total_volume:
            continue
        # +1 all-calls, -1 all-puts, 0 evenly split -- bullish-minus-
        # bearish, same sign convention as load_insider_scores'
        # (buyValue-sellValue)/total.
        pc_skew = (call_volume - put_volume) / total_volume
        call_ivs = [to_float(c.get("impliedVol")) for c in contracts if c.get("right") == "C" and to_float(c.get("impliedVol")) is not None]
        put_ivs = [to_float(c.get("impliedVol")) for c in contracts if c.get("right") == "P" and to_float(c.get("impliedVol")) is not None]
        iv_skew = None
        if call_ivs and put_ivs:
            # Lower put IV relative to call IV = less downside-crash
            # premium priced in = more bullish, hence put-minus-call here
            # (positive = bullish), matching pc_skew's own sign convention.
            iv_skew = (sum(put_ivs) / len(put_ivs)) - (sum(call_ivs) / len(call_ivs))
        scores[ticker] = pc_skew if iv_skew is None else (pc_skew + iv_skew) / 2
    return scores


def options_rank(rows, option_scores):
    """High (bullish) options_scores ranks better; missing ranked NEUTRAL
    (0.5) -- same reasoning as sentiment_rank/fair_value_rank: the large-
    cap-only, options-liquid-enough universe this factor can even cover
    (see modules.options.OPTION_CHAIN_MARKET_CAP_MIN) is a small fraction
    of the full screen, so "no data" overwhelmingly means "not a mega-
    cap with a liquid chain," not a bearish tell."""
    augmented = [(symbol, {**d, "_optionScore": option_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_optionScore"] if d.get("_optionScore") is not None else None,
        missing=0.5,
    )


# ---------------------------------------------------------------------- #
#  Fair value (independent DCF-style valuation) -- Eulerpool              #
# ---------------------------------------------------------------------- #
def load_fair_value_scores(fair_value_file):
    """{ticker: upside} from modules.eulerpool.fetch_fair_values --
    upside already computed by Eulerpool as fairValue/lastPrice - 1 (see
    modules.eulerpool.get_fair_value's own docstring), just rescaled from
    their percentage-point convention (upside=3.79 meaning +3.79%) to a
    plain fraction (0.0379), matching every other upside-shaped field
    this file reads (targetUpside, earningsGrowth, etc.). A ticker with no
    fair-value entry on file (fetch failed, or fetch_fair_values hasn't
    been run yet) is simply absent from the returned map --
    fair_value_rank ranks a missing score NEUTRAL (0.5), not worst, same
    convention as sentiment_rank/analyst_grade_rank: no Eulerpool coverage
    isn't itself a bearish signal. Confirmed empirically (see the
    universe-wide correlation check that motivated adding this factor):
    Eulerpool's `upside` shows essentially NO correlation (|r| < 0.05 at
    n=1830) with trailing price action, momentum, this file's own
    composite score, OR even targetUpside (yfinance's own analyst-target
    upside) -- it is measuring something genuinely independent of every
    other factor here, for better or worse; there's no forward-return
    test yet confirming it's predictive (see fetch_fair_values' own
    docstring on why Eulerpool provides no historical series to test
    against retroactively)."""
    try:
        with open(fair_value_file) as f:
            fair_value_by_ticker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    scores = {}
    for ticker, entry in fair_value_by_ticker.items():
        upside = to_float((entry or {}).get("upside"))
        if upside is not None:
            scores[ticker] = upside / 100
    return scores


def fair_value_rank(rows, fair_value_scores):
    """High Eulerpool fair-value upside (see load_fair_value_scores) ranks
    better; missing ranked NEUTRAL (0.5). NOT a contrarian signal --
    unlike short_interest (which scores WELL against the prevailing
    bearish crowd), high fair-value upside doesn't bet against anything;
    it's a plain valuation read, same shape as targetUpside inside
    analyst_conviction_rank, but from an independent DCF-style source
    (confirmed near-zero correlation with targetUpside and with sell-side
    consensus, see load_fair_value_scores' own docstring) rather than
    sell-side price targets."""
    augmented = [(symbol, {**d, "_fairValueUpside": fair_value_scores.get(symbol)}) for symbol, d in rows]
    return rank_ascending(
        augmented,
        lambda d: -d["_fairValueUpside"] if d.get("_fairValueUpside") is not None else None,
        missing=0.5,
    )


# ---------------------------------------------------------------------- #
#  Management guidance (SEC 8-K, raise/lower/affirm)                      #
# ---------------------------------------------------------------------- #
def load_guidance_scores(guidance_signal_file):
    """{ticker: direction} from modules.sec_edgar.summarize_guidance's own
    GUIDANCE_SIGNAL_FILE -- direction is one of "raised"/"lowered"/
    "affirmed"/"mixed", or missing/None when the ticker has no 8-K/2.02
    filing on file, or filings but no guidance language detected in them
    (see that function's own docstring for the classifier). A ticker
    absent from the file entirely, or present with a None direction, is
    handled identically by guidance_rank below -- both mean "nothing
    usable to read," not "bearish."""
    try:
        with open(guidance_signal_file) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return {ticker: entry.get("direction") for ticker, entry in data.items() if entry.get("direction")}


# 0% everywhere -- explicit instruction: wire this up as a genuinely new,
# independently-sourced factor (built earlier from SEC 8-K press-release
# guidance language, see modules.sec_edgar's own GUIDANCE_* section) but
# leave it unweighted for now so it shows up on the Scoring tab/backtest
# and can be correlation-checked like every other factor here before it's
# trusted with any real weight -- the same "measure before you weight it"
# approach this file's whole FACTOR_WEIGHTS table has been rebuilt around
# this session (see e.g. earnings_growth_rank's own recent reweight).
GUIDANCE_RANK_BY_DIRECTION = {
    "raised": 0.0,
    "affirmed": 0.5,
    "mixed": 0.5,
    "lowered": 1.0,
}


def guidance_rank(rows, guidance_scores):
    """Direction of the most recent 8-K earnings-release guidance
    language (see load_guidance_scores) mapped straight to a rank --
    "raised" best, "lowered" worst, "affirmed"/"mixed"/no-filing/no-
    guidance-language all NEUTRAL (0.5, same missing-isn't-bearish
    convention fair_value_rank/sentiment_rank use). Small, sparse-event
    input (see summarize_guidance's own tally -- raised/lowered/affirmed/
    mixed together cover under half the universe), so a plain direct
    mapping rather than a population-relative percentile rank, same
    reasoning insiders_rank's own transaction-ratio leg gives for
    skipping rank_ascending: there's no smooth distribution here to rank
    against, just a handful of discrete outcomes."""
    return {symbol: GUIDANCE_RANK_BY_DIRECTION.get(guidance_scores.get(symbol), 0.5) for symbol, _ in rows}


# ---------------------------------------------------------------------- #
#  Composite score                                                         #
# ---------------------------------------------------------------------- #
# Which curated `sector` values (see main.py's load_sectors/symbols.json)
# get the Financials formula below instead of the standard one --
# exactly the set web/src/sectorGroups.js's own EXACT map sends to
# "Financial Services" (that file's own comment: a display/filter
# grouping, kept separate from the granular value scoring/sector-
# relative P/E stay keyed on) -- duplicated here rather than shared
# since one's JS and one's Python; keep in sync by hand if that file's
# own Financial Services entries change. _FINANCIALS_KEYWORDS mirrors
# that same file's KEYWORD_FALLBACKS entries that resolve to Financial
# Services, as a substring fallback for a curated industry not in the
# set below (e.g. one symbols.json hasn't been given the exact string
# for yet).
FINANCIALS_SECTORS = {
    "Asset Management",
    "Banks - Diversified",
    "Banks - Regional",
    "Capital Markets",
    "Credit Services",
    "Financial Conglomerates",
    "Financial Data & Stock Exchanges",
    "Insurance - Diversified",
    "Insurance - Life",
    "Insurance - Property & Casualty",
    "Insurance - Reinsurance",
    "Insurance - Specialty",
    "Insurance Brokers",
    "Mortgage Finance",
}
_FINANCIALS_KEYWORDS = ("bank", "insurance", "financial", "asset")


def is_financials_sector(sector):
    """True for a curated `sector` (really an industry -- see this
    module's own docstring) that belongs to the broad Financial Services
    group -- what score_rows uses to pick FINANCIALS_WEIGHTS over
    STANDARD_WEIGHTS. Exists because Yahoo Finance simply doesn't
    populate debtToEquity/quickRatio/currentRatio/enterpriseToEbitda/
    freeCashflow for this sector (confirmed live: even JPM/WFC show None
    for all five) -- a bank's balance sheet doesn't map onto the
    "current assets vs. liabilities"/EBITDA framework those fields
    assume, it's not a data-quality gap specific to smaller/obscure
    names. Since rank_ascending treats a missing value as the WORST
    rank, not neutral, every Financials ticker was structurally taking
    the worst score on debt_rank/liquidity_rank/ev_ebitda_rank/fcf_rank
    (17% of the composite) for a reason that has nothing to do with its
    actual fundamentals -- confirmed live via sorted_screen.csv: Banks -
    Regional was 11.4% of the universe but 16.8% of Strong Sell."""
    if not sector:
        return False
    if sector in FINANCIALS_SECTORS:
        return True
    lower = sector.lower()
    return any(k in lower for k in _FINANCIALS_KEYWORDS)


# Same idea as FINANCIALS_SECTORS above, for the broad Utilities group
# (sectorGroups.js's own EXACT map entries that resolve to "Utilities").
UTILITIES_SECTORS = {
    "Utilities - Diversified",
    "Utilities - Independent Power Producers",
    "Utilities - Regulated Electric",
    "Utilities - Regulated Gas",
    "Utilities - Regulated Water",
    "Utilities - Renewable",
}
_UTILITIES_KEYWORDS = ("utilit",)


def is_utilities_sector(sector):
    """True for a curated `sector` in the broad Utilities group -- what
    score_rows uses to pick UTILITIES_WEIGHTS over STANDARD_WEIGHTS.
    Unlike is_financials_sector, this isn't a missing-data problem --
    Yahoo reports quickRatio/currentRatio for utilities fine (confirmed
    live: 59/59 populated) -- it's that liquidity_rank compares the raw
    ratio against the WHOLE universe, not the ticker's own sector, the
    one thing debt_rank already does right for exactly this reason.
    Utilities structurally run quick/current ratios well under 1 (median
    ~0.4/0.8 vs. a ~1.2/1.8 universe median) because a regulated
    monopoly's cash flow is about as predictable as it gets -- there's
    no need to hoard working capital the way a business with uncertain
    revenue would, so a low ratio here isn't the distress signal it
    would be almost anywhere else. Confirmed live: liquidity_rank's own
    average percentile for utilities was 0.840 (0=best, 1=worst,
    0.5=neutral) -- the single worst-skewed factor of any checked,
    worse even than fcf_rank's 0.861 despite fcf_rank being a much
    murkier case (utilities' negative FCF is real heavy regulated capex,
    not obviously mis-scored the way a flat universe-wide liquidity
    comparison is) -- while every ticker still had real quickRatio/
    currentRatio data, just structurally sector-low ones."""
    if not sector:
        return False
    if sector in UTILITIES_SECTORS:
        return True
    lower = sector.lower()
    return any(k in lower for k in _UTILITIES_KEYWORDS)


# Deliberately narrow -- just this one industry, not the broader
# "healthcare" group (Medical Devices, Diagnostics & Research, Medical
# Care Facilities, Drug Manufacturers - Specialty & Generic all have
# perfectly normal positive margins/ROE/FCF, confirmed live by sorted_
# screen.csv medians -- see is_biotech_sector's own docstring).
BIOTECH_SECTORS = {"Biotechnology"}
_BIOTECH_KEYWORDS = ("biotech",)


def is_biotech_sector(sector):
    """True only for Biotechnology itself -- what score_rows uses to pick
    BIOTECH_WEIGHTS over STANDARD_WEIGHTS. Explicit instruction, 2026-
    12-06, after the user noticed Strong Sell skewing biotech-heavy.
    Confirmed two ways before building this:

    1. Fundamentals (sorted_screen.csv medians): Biotechnology sits at
       0% profitMargins/operatingMargins, -34.5% returnOnEquity, and
       -14.8x priceToFCF -- a pre-revenue, clinical-stage business model,
       not real distress. Every other healthcare-adjacent industry
       checked (Medical Devices, Diagnostics & Research, Medical Care
       Facilities, Drug Manufacturers - Specialty & Generic, Medical
       Instruments & Supplies) has normal POSITIVE medians on all three --
       margin_rank/roe_rank/fcf_rank/roa_rank are measuring something real
       for those, so they correctly stay on STANDARD_WEIGHTS.
    2. Backtest performance (backtest.json, all 15 weeks pooled): the
       short_strong_sell group's mean weekly position return was +1.20%
       for the rest of the book but only -0.35% for Biotechnology
       specifically (vs. +0.09% for that same broader healthcare-adjacent
       cohort) -- confirming the structural margin/ROE/FCF/ROA zero-out
       was putting names into the short book that mostly don't actually
       go down, diluting the book's real edge, not capturing extra alpha
       on names that deserved to be there."""
    if not sector:
        return False
    if sector in BIOTECH_SECTORS:
        return True
    lower = sector.lower()
    return any(k in lower for k in _BIOTECH_KEYWORDS)


# Minimum trailing revenue growth for the Growth column (see
# is_growth_cohort / GROWTH_WEIGHTS). >20% YoY is already well into
# hyper-growth territory -- the median revenueGrowth across the scored
# universe is ~13%.
GROWTH_COHORT_MIN_REVENUE_GROWTH = 0.20


def is_growth_cohort(d):
    """True for a high-growth, pre-profitability company -- trailing
    revenueGrowth above GROWTH_COHORT_MIN_REVENUE_GROWTH AND a negative
    current EV/EBITDA (enterpriseToEbitda < 0, i.e. trailing EBITDA is
    negative). This is what score_rows uses to pick GROWTH_WEIGHTS over
    STANDARD_WEIGHTS, and it is checked AFTER the three sector predicates
    (a Financials/Utilities/Real-Estate name that happens to match still
    gets its sector column -- a regulated utility with negative EBITDA is
    a distressed utility, not a growth story). A missing revenueGrowth or
    a missing/blank enterpriseToEbitda fails the test -- the negative
    EBITDA has to be confirmed, not assumed -- so those names stay on the
    standard column. Unlike the sector predicates this one reads
    fundamentals that move quarter to quarter, so a name can enter or
    leave the cohort as its margins cross zero; that's intended (once
    EBITDA turns positive it should be scored on normal terms again)."""
    growth = to_float(d.get("revenueGrowth"))
    ev_ebitda = to_float(d.get("enterpriseToEbitda"))
    return (
        growth is not None
        and growth > GROWTH_COHORT_MIN_REVENUE_GROWTH
        and ev_ebitda is not None
        and ev_ebitda < 0
    )


# {factor key: (label, standard weight, Financials weight, Utilities
# weight, Growth weight, Biotech weight)} -- single source of truth
# for score_rows' weighted sums below
# AND for ib_server.py's GET /api/scoring-formula (the Scoring tab's own
# table), so the page displaying "what the formula is" can never drift
# from what score_rows actually computes. Every weight column must sum
# to 1.00 -- there's no runtime assertion, same as this module's own
# original docstring note on the single-formula weights it replaces.
#
# NOTE (2026-12-13): the "22% zeroed -> eps_trend/growth, pe/short_interest
# trimmed -> sector_pe/peg" redistribution this comment block used to
# describe does NOT match the table below as of this date -- checked
# live, pe/sector_pe/eps_trend/peg/short_interest/debt/liquidity/
# ev_ebitda/margin are all at (or within 1pp of) their Standard-column
# value for Financials, not the boosted/trimmed figures this paragraph
# and the next one describe. Rather than guess which was the stale side
# (table reverted, or this comment describing a change that was never
# actually applied), the table is being treated as the intentional one
# going forward (explicit instruction) -- the paragraphs below are kept
# as history of what was EXPLORED, not a description of the current
# column, until each one is individually re-verified against the table.
#
# fcf IS still zeroed for Financials (6% -> 0%, 2026-12-13, explicit
# instruction) -- priceToFCF isn't a meaningful valuation multiple for a
# bank (its "operating cash flow" is dominated by loan origination/
# deposit swings, not product profitability -- confirmed live, JPM's own
# Eulerpool OCF came back -$84B TTM) -- moved onto pe's own +6pp in this
# column instead of a separate "Price/Net Income" factor, since that
# would have been mathematically identical to pe (marketCap/netIncome IS
# trailing P/E) rather than a genuinely new signal.
#
# margin is NOT currently zeroed/adjusted for Financials despite the
# paragraph below describing that as the design -- still an open
# question (not yet resolved as of 2026-12-13): a bank's "revenue" in the
# profitMargins/operatingMargins ratio is net interest income + fees, a
# structurally much smaller denominator than a retailer's gross revenue,
# so every bank looks like a margin outlier against the whole universe
# (confirmed live: bank median profitMargins ~30%/operatingMargins ~43%
# vs. the rest of the universe's ~4%/~9%, not a real profitability edge).
#
# Revisited again after confirming live that forecast_return (the
# Monte Carlo simulation's own forecastReturn, see modules/simulations.py)
# was the single largest driver of Financials' Buy-side rating skew --
# median forecastReturn for Financials names was 4.7% vs. 2.7% market-
# wide, and this factor already carried the largest weight in the whole
# column (15%, standard 10%). Traced the elevation to the same
# operatingMargin distortion described above leaking into the
# simulation's OWN growth-rate math (marginAdjustedRevenueGrowth =
# revenueGrowth * operatingMargin, feeding the projected EPS path) for
# Banks/Insurance/REIT - Mortgage specifically -- fixed at the source in
# modules/simulations.py (see _MARGIN_DISTORTED_SECTORS there), not by
# discounting this factor's weight here, since forecast_return itself is
# a genuinely valuable signal once its own input isn't distorted.
# Explicit instruction on top of that source fix: also trim
# forecast_return's own weight back to the 10% standard (from 15%) and
# move that 5% onto eps_trend (10% -> 15%) -- a second, independent
# rebalancing toward a signal Financials names report cleanly (see the
# original 22%-zeroing rationale above for why eps_trend was already
# favored for this sector) and away from over-concentrating the column
# in the one factor that had just needed a source-level correction.
#
# The Utilities column zeroes out liquidity (2% -- see
# is_utilities_sector's own docstring for why just this one) and fcf
# entirely (standard 5% -> 0%, same not-comparable-for-this-sector
# reasoning as Financials' fcf zeroing -- a capital-intensive, heavily-
# regulated-capex sector's negative free cash flow isn't a real quality
# signal).
#
# Revisited after confirming live that Utilities' Buy-side ratings had
# collapsed to ~0% under the forced-distribution rating (RATING_THRESHOLDS
# below is a GLOBAL percentile ladder, not sector-relative -- any sector
# whose typical score sits worse than the market median gets mechanically
# under-represented in Buy no matter how fair its own internal ranking
# is). Checked each factor's own median reading for Utilities names
# specifically against the rest of the universe (sorted_screen.csv, same
# methodology as the Financials pe_rank/sector_pe investigation above) and
# found three factors an EARLIER version of this column had pushed the
# WRONG direction -- amplifying exactly the sector's structural
# weaknesses instead of correcting for them:
#   short_interest (contrarian -- high short interest scores WELL): an
#     earlier version boosted this to 10% (standard 8%) on the theory
#     Utilities' short-interest data was reliable, but confirmed median
#     short interest for Utilities is 5.4% of float vs. 8.0% market-wide
#     -- a defensive, low-volatility sector structurally attracts less
#     shorting, so boosting this factor's weight was punishing Utilities
#     for being Utilities. Cut to 6%, below standard.
#   eps_trend: an earlier version boosted this to 8% (standard 5%) on
#     the same "Yahoo reports this cleanly" reasoning Financials' own
#     eps_trend boost uses, but confirmed median analyst-revision trend
#     for Utilities sits at ~0.000 (flat) vs. ~0.01 for the rest of the
#     universe -- regulated utilities don't get meaningful revision
#     momentum either way, so this isn't a quality signal here, just
#     sector noise weighted above standard. Cut to 4%, below standard.
#   growth: already at the standard 4% (never boosted for this sector,
#     unlike Financials/Real Estate's 6%), but confirmed median revenue
#     growth for Utilities is 2.1% vs. 13.1% market-wide -- roughly a 6x
#     gap driven by rate-capped, regulated revenue, not a quality
#     differentiator between one utility and another. Cut to 2%.
# That freed 8% (short_interest+eps_trend) plus 2% (growth) = 10% lands
# on sector_pe (7% -> 14%, close to Financials' own 15% -- a utility CAN
# meaningfully differ from other utilities on relative valuation, unlike
# the three factors just cut) and roe (3% -> 6% -- return on equity is a
# genuine profitability differentiator for a sector whose ALLOWED return
# is what regulators actually negotiate over, so it's one of the few
# quality signals this sector can meaningfully spread on).
#
# The Real Estate column is otherwise IDENTICAL to the ORIGINAL
# Financials treatment (same debt/liquidity/ev_ebitda/margin zeroing,
# same sector_pe/eps_trend/growth boosts) except pe and fcf are both
# left at their standard 5% instead of being touched at all -- explicit
# call: mortgage REITs share Financials' missing-EBITDA/FCF-data problem
# (see is_real_estate_sector's own docstring), but equity REITs don't
# share its P/E-vs-market or FCF-coverage story, so neither gets pushed
# to a Financials-specific extreme here. Real Estate was NOT revisited
# when Financials' pe/sector_pe/peg/short_interest were rebalanced above
# -- it never had pe/short_interest boosted or trimmed in the first
# place, so that specific distortion doesn't apply to it the same way.
#
# eps_volatility (see IBApp._eps_volatility/eps_volatility_rank) is a
# flat 5% in EVERY column, sector_pe trimmed 5% to fund it in every
# column too -- unlike the sector-specific reweights above, this one's
# universal: explicit call that low earnings volatility is a quality
# signal worth crediting everywhere, not just certain sectors. The
# three special columns' own sector_pe boosts (see their own comments
# just above, still described as relative deltas over the standard
# column) land on top of this trim, e.g. Financials' sector_pe is
# STANDARD_WEIGHTS["sector_pe"] (0.05) + 0.05 = 0.10, not the old 0.15.
# News/social/institutional sentiment raised from 5% to 8% in EVERY
# column, per explicit instruction after this session's news-
# classification work (the fast_path_score regex system, headline-
# importance stars, etc.) meaningfully improved what that factor actually
# measures -- worth weighting more now that the underlying signal is more
# trustworthy. Funded two different ways per column, both explicit:
#   Financials/Utilities/Real Estate: the full 3% comes from sector_pe
#     alone (Financials 15% -> 12%, Utilities 14% -> 11%, Real Estate
#     10% -> 7%) -- all three still sit well above the 5% standard
#     sector_pe weight even after the cut, so this doesn't undo the
#     earlier Financials/Utilities rebalances above, just trims their
#     margin.
#   Standard: the 3% is split three ways, 1% each, from peg (5% -> 4%),
#     ev_ebitda (5% -> 4%), and insiders (5% -> 4%) -- deliberately NOT
#     from sector_pe here (Standard's own sector_pe is already at the
#     baseline 5%, no room to trim without a disproportionate cut).
#
# The Growth column (see is_growth_cohort -- revenueGrowth > 20% AND a
# negative current EV/EBITDA) is a fundamentals-selected column rather
# than a sector one, for a cohort the standard column structurally
# buries: several factors independently fall back to the WORST rank off
# the same one fact (no trailing GAAP profit yet), stacking a ~15%
# penalty that revenue growth (4%) and eps_trend (5%) can't offset. It
# starts from Standard and:
#   - zeroes roe (3% -> 0): negative ROE just re-expresses the negative
#     margins margin_rank already reads.
#   - zeroes ev_ebitda (4% -> 0): its forward-EPS fallback (see
#     forward_ev_ebitda) collapses to forward P/E when EV ~= market cap,
#     so it was triple-counting pe/sector_pe for exactly these names.
#   - zeroes pe_vs_trailing (3% -> 0): negative trailingPE worst-pins it,
#     and it's redundant with pe once trailing earnings are negative.
#   - zeroes eps_volatility (5% -> 0): a company transitioning through
#     zero earnings has a mechanically huge year-to-year EPS swing that
#     isn't the quality signal this factor is meant to catch.
# That frees 15%, redistributed onto the cohort's real signal and away
# from the factors that can't discriminate within it:
#   sentiment 8% -> 12% and short_interest 8% -> 10% (both per explicit
#   instruction -- lean the column on news/social/institutional flow and
#   on the contrarian squeeze signal, both of which move a lot for
#   heavily-shorted premium-growth names), growth 4% -> 7%, eps_trend
#   5% -> 7%, sector_pe 5% -> 6% (peer-relative valuation kept as the
#   discipline that stops the column becoming "pay any price for
#   growth" -- fcf/trailing_ps/peg/margin are all deliberately left at
#   standard).
#
# forecast_return raised 10% -> 13% in EVERY column, alongside blending
# the simulated-path return into the factor itself (see
# forecast_return_rank -- an equal-weight average of the forecastReturn
# rank and the simReturn rank; an earlier version paired forecastReturn
# with the simulated-path Modified-Sharpe rank instead, since replaced by
# simReturn per explicit instruction -- score the raw simulated price,
# not its risk ratio). The +3% was funded per column:
#   Standard: 1% each from peg (4% -> 3%), short_interest (8% -> 7%),
#     eps_trend (5% -> 4%).
#   Financials: 3% from eps_trend (15% -> 12%).
#   Utilities: 3% from sector_pe (11% -> 8%).
#   Real Estate: 3% from eps_trend (10% -> 7%).
#   Growth: 3% from short_interest (13% -> 10%).
#
# earnings_growth (trailing YoY EPS growth -- see earnings_growth_rank)
# added as its own 3% factor, funded by trimming forecast_return 13% ->
# 10% (net effect on forecast_return vs. its pre-Sharpe-blend weight is
# zero). Standard/Financials/Utilities/Real Estate only -- the GROWTH
# column keeps earnings_growth at 0% and forecast_return at 13%, since a
# pre-profitability cohort has no or negative earnings growth by
# definition (of ~40 scored cohort names only 3 even have the figure),
# exactly the reason that column already zeroes roe/ev_ebitda/
# pe_vs_trailing/eps_volatility. Distinct from growth_rank's revenue
# growth: bottom-line growth is its own signal, and growth_rank only uses
# earningsGrowth as a one-way cap.
#
# momentum cut 11% -> 5% in EVERY column, the 6pp moved to forecast_return
# (10% -> 16%, Growth 13% -> 19%) -- explicit instruction, after a 2-year
# per-date cross-section (99 formation dates, ~840 tickers) found the
# Trend Score's rank IC indistinguishable from zero (-0.001 at 5d, no
# weight combination of r10/r5/vol_accel/r20 beat a shuffled-returns
# benchmark or held up out of sample), and the backtest showed the
# whole-model IC essentially unchanged with momentum at 0%/11%/22%.
# Then 5% -> 3% (explicit instruction, 2026-10-01), +1pp each to growth
# and eps_trend in EVERY column -- the two factors with the most
# consistent per-week skill on the archived snapshots (rank IC +0.030 and
# +0.042, positive in 4 of 5 weeks each); the backtest showed every 2pp
# move out of momentum within noise (about -0.05..-0.10%/wk). The Trend
# entry gates were removed separately the same day. Later that day the
# factor itself (same key, same 3%) became the next-day Reversal Score --
# explicit instruction, the user trades a next-day horizon (see
# modules.derive.reconcile_momentum).
#
# fair_value (Eulerpool's DCF-style upside, load_fair_value_scores) added
# as its own 5% factor in EVERY column, explicit instruction, funded by
# trimming short_interest 2% and sentiment 3% everywhere (e.g. Standard:
# short_interest 7%->5%, sentiment 8%->5%; Growth: short_interest
# 10%->8%, sentiment 12%->9% -- the same 2%/3% cut applied uniformly,
# rather than each column's own pre-existing weight setting the cut
# size). Universe-wide correlation check (n=1830, confirmed live) showed
# Eulerpool's upside has essentially NO relationship with short interest,
# sentiment, or anything else already scored here -- genuinely
# orthogonal, for better or worse, not yet confirmed predictive (no
# forward-return test exists yet, see load_fair_value_scores' own
# docstring) -- which is exactly why funding it by trimming two
# UNRELATED factors rather than a correlated one was the safer choice.
#
# exp_revenue_growth (Eulerpool's own forward revenue-growth consensus,
# see exp_revenue_growth_rank) added as its own 4% factor in EVERY
# column, explicit instruction, funded by trimming growth 1%, earnings_
# growth 1%, and fair_value 2% everywhere (e.g. Standard: growth 4%->3%,
# earnings_growth 3%->2%, fair_value 5%->3%). Growth column exception:
# earnings_growth is already 0% there (pre-profitability cohort, see that
# factor's own comment above) -- explicit instruction, the 1% that would
# have come from earnings_growth is taken from fair_value instead (5%->2%
# there, a 3% cut, vs. 2% everywhere else), so the column still nets to
# zero without earnings_growth going negative. Distinct from growth_rank's
# own revenueGrowth: that one is a TRAILING, earnings-corroborated figure
# (yfinance, SEC-reconciled); this one is the Street's forward-looking
# estimate for the year ahead, with no yfinance forward counterpart to
# blend against at all (see modules.derive.reconcile_forward_eps and
# modules.eulerpool.get_forward_estimates' own docstrings) -- a genuinely
# new signal, not a second measurement of growth already scored here.
FACTOR_WEIGHTS = {
    # 2%->3% everywhere (explicit instruction, 2026-10-25, backed by the
    # backtest rank-IC check -- modules.backtest.factor_rank_ic -- showing
    # pe at +0.040, one of the stronger single-factor readings at one of
    # the thinnest weights). Funded by exp_revenue_growth's -1pp below.
    # -1pp everywhere (explicit instruction, 2026-12-12), funding
    # euler_peg's own +3pp everywhere below (2pp from peg's own -2pp,
    # 1pp from here) -- euler_peg's backtest IC came back strong, see
    # that factor's own comment.
    #
    # Financials +6pp (2026-12-13, explicit instruction), funded entirely
    # by fcf's own -6pp below: priceToFCF isn't a meaningful valuation
    # multiple for a bank (its "operating cash flow" is dominated by loan
    # origination/deposit swings, not product profitability -- confirmed
    # live, JPM's own Eulerpool OCF came back -$84B TTM), and a straight
    # "Price/Net Income" substitute would have been mathematically
    # identical to this factor already (marketCap/netIncome IS trailing
    # P/E, not a new signal) rather than worth adding as its own row, so
    # the freed weight lands on the P/E factor that substitute would have
    # duplicated instead. Financials -3pp (2026-12-13, explicit
    # instruction) moved back onto fcf's own +3pp below, net Financials
    # +3pp here instead of +6pp. Financials -3pp again (2026-12-13,
    # explicit instruction), this time moved onto price_to_tangible_
    # book's own +3pp (its Financials weight 3%->6%) instead of back onto
    # fcf: fcf's own Financials weight is 0 now (see that row's own
    # comment -- priceToFCF was dropped for the sector entirely, not
    # patched), so there's nowhere left on fcf to move this back to; net
    # Financials 2% here again, same as before any of this started.
    "pe": ("Forward P/E", 0.02, 0.02, 0.02, 0.02, 0.02),
    # Split into two independently-weighted factors (explicit instruction,
    # 2026-10-30) from the single combined industry-then-sector-fallback
    # sector_pe this replaces -- industry_pe_rank/sector_pe_rank no longer
    # fall back into each other (see their own docstrings). Weight split
    # 40% industry_pe / 60% sector_pe of the OLD sector_pe column, rounded
    # to the nearest whole percent per column (keeping each column's total
    # unchanged): Standard 5->2/3, Financials 12->5/7, Utilities 8->3/5,
    # Real Estate 7->3/4, Growth 6->2/4. Then +1pp industry_pe/-1pp
    # sector_pe everywhere (explicit instruction, 2026-10-31).
    # Growth 3%->4% (explicit instruction, 2026-12-06), funded by
    # earnings_growth's own Growth -3pp above (split with peg/options).
    # Utilities 4%->3% (explicit instruction, 2026-12-12), funding peg's
    # own Utilities +2pp below alongside sector_pe's own -1pp there.
    # Growth 4%->3% (explicit instruction, 2026-12-12), same move as
    # Utilities -- funding peg's own Growth +2pp below alongside
    # sector_pe's own -1pp there.
    # Financials 4%->3% (explicit instruction, 2026-12-12), funding
    # liquidity's own Financials +1pp below.
    "industry_pe": ("Forward P/E vs. granular industry peer-median", 0.03, 0.03, 0.03, 0.03, 0.03),
    # Standard/Biotech 2%->3% (explicit instruction, 2026-12-08), funded by
    # growth's own Standard/Biotech -1pp each below.
    # Financials 4%->3% (explicit instruction, 2026-12-11), funding
    # margin's own Financials +1pp below -- the long side of the
    # Financials cohort has underperformed badly in the backtest (Banks-
    # Regional alone: -1.4% avg weekly return across 363 position-weeks)
    # despite this factor's heavier-than-standard weight there.
    # Utilities 4%->3% (explicit instruction, 2026-12-12), funding peg's
    # own Utilities +2pp below alongside industry_pe's own -1pp there.
    # Growth 3%->2% (explicit instruction, 2026-12-12), same move as
    # Utilities -- Growth was already at 3% here (not 4% like Utilities
    # was), so matching the "-1pp from each P/E factor" move means this
    # one drops to 2%, not 3%. Funds peg's own Growth +2pp below
    # alongside industry_pe's own -1pp there.
    "sector_pe": ("Forward P/E vs. broad sector-group peer-median", 0.03, 0.03, 0.03, 0.02, 0.03),
    # RealEstate 5%->2% (explicit instruction, 2026-10-25), funding
    # ev_ebitda's own +3pp in RealEstate below.
    # Growth 2%->6% (explicit instruction, 2026-12-12), funded by roa's
    # own Growth -4pp below, moved out in full.
    "eps_volatility": ("Yearly EPS volatility", 0.05, 0.05, 0.05, 0.06, 0.05),
    # Financials 0%->1%, RealEstate 5%->6%, Growth 5%->7% (explicit
    # instruction, 2026-10-25) -- the exact weight trimmed off growth's
    # own cut above in each of those three columns.
    # RealEstate 6%->25% (explicit instruction, 2026-11-15) -- absorbs the
    # entire 19pp zeroed out of forecast_return/sim_sharpe_ratio in THIS
    # column (see both factors' own RealEstate comments): the simulation's
    # IC is backwards for RealEstate (confirmed live, both factors
    # negative every week pooled), so rather than spread that weight thin
    # across several factors, it all goes to the single factor already
    # shown to work well for this sector's own capital-intensive, debt-
    # heavy structure. RealEstate 25%->15% (explicit instruction,
    # 2026-11-16) -- funds exp_revenue_growth's own +10pp in that same
    # column below.
    # Financials 1%->5% (explicit instruction, 2026-11-18), funded by
    # eps_trend's own -4pp in that same column below.
    # +1pp everywhere (explicit instruction, 2026-12-10), funded by
    # eps_trend's own -1pp in every column below -- eps_trend just picked
    # up a second (Eulerpool) revision leg the same instruction added, so
    # this 1pp move isn't shrinking its signal, just its weight.
    # Financials 6%->0% (explicit instruction, 2026-12-13) -- moved onto
    # pe's own +6pp in this column above, see that row's comment. Then
    # 0%->3% (explicit instruction, same date) moved back from pe's own
    # -3pp there, net Financials 3% here instead of 0%. Then 3%->0%
    # again (explicit instruction, same date), this time moved onto the
    # new price_to_tangible_book factor's own +3pp above instead of back
    # onto pe: priceToFCF isn't just missing a good data source for
    # Financials, it's not a meaningful valuation multiple for a bank at
    # all (its "operating cash flow" is dominated by loan origination/
    # deposit swings, not profitability -- confirmed live, JPM's own
    # Eulerpool OCF came back -$84B TTM) -- a conceptual mismatch, not a
    # sourcing gap, so the fix is a different measure entirely rather
    # than patching this one. See price_to_tangible_book_rank's own
    # docstring.
    "fcf": ("Price/FCF", 0.06, 0.00, 0.01, 0.06, 0.03),
    # RealEstate 0%->3% (explicit instruction, 2026-10-25), funded by
    # eps_volatility's own cut above. Growth 0%->3%, funded by
    # forecast_return's own -3pp below.
    # Financials 0%->2% (explicit instruction, 2026-10-25) -- IC +0.106
    # there, the strongest reading of any Financials factor, previously
    # weighted at zero. Funded 1pp each from pe_vs_trailing and debt
    # below (both negative IC in Financials).
    "ev_ebitda": ("EV/EBITDA", 0.04, 0.04, 0.05, 0.03, 0.04),
    # 3%->2% everywhere (explicit instruction, 2026-10-24), funding half of
    # sector_rel_strength's new 2% weight below -- see that factor's own
    # comment for the other half (earnings_growth 6%->5%).
    "momentum": ("Reversal (next-day: close location, RSI(2), 3-day return)", 0.02, 0.02, 0.02, 0.02, 0.02),
    # Utilities 8%->10% (explicit instruction, 2026-10-25), funded by
    # roe's own cut below.
    # Financials 16%->12% (explicit instruction, 2026-11-18), funding
    # fcf's own +4pp in that same column above.
    # -1pp everywhere (explicit instruction, 2026-12-10), funding fcf's
    # own +1pp in every column above -- this factor now blends in a
    # second, Eulerpool-sourced revision leg (see its own docstring and
    # derive.reconcile_eulerpool_eps_revision), a 25-day lookback rather
    # than yfinance's fixed 30.
    # -1pp everywhere (explicit instruction, 2026-12-13), funding a new
    # analyst_yf factor's own +1pp (split with analyst's own -1pp). That
    # factor was merged back into analyst the same day (see analyst's own
    # comment for the backtest numbers behind the merge) -- this -1pp is
    # NOT reverted: analyst's own weight absorbed analyst_yf's full
    # weight instead, so eps_trend stays at its reduced level rather than
    # the merge undoing this row's own cut too.
    "eps_trend": ("EPS-estimate revision trend", 0.05, 0.05, 0.05, 0.07, 0.07),
    # 1%->0% everywhere (explicit instruction, 2026-10-29): this factor is
    # now just a static 2-year Eulerpool consensus-rating average (its
    # other two legs, targetUpside and recommendationMean/dispersion, were
    # already dropped earlier this session for backwards/null IC -- see
    # analyst_conviction_rank's own docstring) and wasn't worth keeping at
    # even 1%. Moved to earnings_pead's own +1pp below.
    # 0%->2% everywhere (explicit instruction, 2026-11-18): revived as a
    # CONTRARIAN factor (analyst_conviction_rank's own sign flipped, see
    # that function's UPDATE 3) -- funded by short_interest's own -2pp
    # below, the two now sharing the same "fade the crowded consensus"
    # logic.
    # 2%->3% everywhere (explicit instruction, 2026-12-01), funded by
    # earnings_surprise's own -1pp below.
    # -1pp everywhere (explicit instruction, 2026-12-13), funding a new
    # analyst_yf factor's own +1pp (split with eps_trend's own -1pp
    # above) -- yfinance's own upgrades_downgrades grade history,
    # through the same CONTRARIAN consensus-rating logic as this one.
    # MERGED BACK (explicit instruction, same date) after the backtest
    # showed the two were never worth separating: overall IC 0.018
    # (analyst) vs. 0.014 (analyst_yf), both far short of significant
    # (|t| < 0.5 either way, n=12-16 weeks), and a 0.79 pairwise rank
    # correlation between them -- confirming they measure essentially
    # the same thing from two vendors, not two independent signals. +1pp
    # back here (0.03->0.04, eps_trend's own -1pp from above is NOT
    # reverted -- see that row's own comment) folds analyst_yf's full
    # weight into this single factor instead: analyst_conviction_rank now
    # reads a per-ticker average of Eulerpool's and yfinance's own
    # consensus scores (whichever is/are present) rather than ranking
    # two separate, highly-correlated columns.
    "analyst": ("Analyst conviction (contrarian)", 0.04, 0.04, 0.04, 0.04, 0.04),
    # Growth 19%->16% (explicit instruction, 2026-10-25), funding
    # ev_ebitda's own +3pp in Growth above.
    # +2pp everywhere (explicit instruction, 2026-11-07), funded by
    # sim_prob_above's own -2pp below -- both are modules/simulations.py
    # Monte Carlo outputs, just shifting weight from the weaker-signal leg
    # (probAboveCurrentPrice) to the stronger one (forecastReturn). Then
    # +1pp more everywhere (explicit instruction, 2026-11-08), taking
    # sim_prob_above's remaining 1pp floor down to 0%: the backtest rank-IC
    # check (modules.backtest.factor_rank_ic) now reads sim_prob_above at
    # -0.105, the single worst factor in the whole table (backwards, not
    # just weak) -- no reason left to keep any floor weight on it. IC is
    # still computed and shown for this factor despite the 0% weight (see
    # factor_rank_ic/the Scoring tab's IC column -- neither filters by
    # weight), so a sign flip can still be caught here later.
    # Trimmed 1pp everywhere (explicit instruction, 2026-11-15) to fund
    # sim_sharpe_ratio's new weight below -- both read the SAME
    # modules.simulations Monte Carlo output, just risk-adjusted vs. not.
    # Trimmed ANOTHER 1pp everywhere (explicit instruction, 2026-11-15) to
    # fund exp_revenue_growth's own +1pp below. Trimmed a FURTHER 2pp
    # everywhere (explicit instruction, 2026-11-15, same day) to fund
    # sim_sharpe_ratio's own +2pp below -- the risk-adjusted leg keeps
    # outperforming the raw-return leg's own backtest IC (0.0284 vs 0.0165
    # on the same 13-week pooled sample at the time), and still-visible
    # extreme simReturn outliers (CDNL/SNDK-style) needed more weight
    # shifted toward the leg that organically discounts them (dividing by
    # simReturnVol -- see that factor's own docstring) rather than relying
    # solely on the target-PE blend's own soft (scale=4.0) correction.
    # RealEstate 15%->0% (explicit instruction, 2026-11-15) -- the
    # simulation's IC reads consistently backwards for RealEstate (both
    # this factor and sim_sharpe_ratio, every week pooled); moved entirely
    # to fcf's own +19pp in that column instead of spreading it thin.
    # Growth 15%->0% (explicit instruction, 2026-11-15, same day) -- same
    # backwards-IC reasoning extends to Growth; see sim_sharpe_ratio's own
    # Growth comment below for where this column's combined 19pp went.
    # Standard/Financials/Utilities 15%->13% (explicit instruction,
    # 2026-11-15) -- funds exp_revenue_growth's own +2pp in those same
    # three columns below (RealEstate/Growth already at 0% here, so left
    # unchanged rather than going negative). Then 13%->10% (explicit
    # instruction, 2026-11-16, same reasoning -- RealEstate/Growth left
    # unchanged again) -- funds sim_sharpe_ratio's own +3pp in those same
    # three columns below.
    "forecast_return": ("Simulations (sim return)", 0.07, 0.07, 0.07, 0.00, 0.05),
    # PLAIN simReturn/simReturnVol (NOT simSharpe's own Modified/Israelsen
    # version) -- see sim_sharpe_ratio_rank's own docstring for why the
    # plain ratio, not the Modified one, is the correct choice for a
    # factor read from both ends of one ranked list (longs from the top,
    # shorts from the bottom). 1%->2% everywhere (explicit instruction,
    # 2026-11-15) -- funded by removing the standalone operating_margin
    # factor (a duplicate of margin_rank's existing blended profit/
    # operating/gross average, see that function's own comment) and
    # handing its 1pp here instead. 2%->4% everywhere (explicit
    # instruction, 2026-11-15, same day) -- funded by trimming
    # forecast_return's own -2pp above.
    # RealEstate 4%->0% (explicit instruction, 2026-11-15) -- same reason
    # as forecast_return's own RealEstate cut above, same destination.
    # Growth 4%->0% (explicit instruction, 2026-11-15, same day) -- same
    # backwards-IC reasoning as RealEstate. Combined with forecast_return's
    # own -15pp above, this column's freed 19pp is split 3pp each onto
    # earnings_surprise/earnings_pead/exp_revenue_growth/fair_value (12pp)
    # and the remaining 7pp onto trailing_ps -- see each of those factors'
    # own Growth comment. Standard/Financials/Utilities 4%->7% (explicit
    # instruction, 2026-11-16) -- funded by trimming forecast_return's own
    # -3pp in those same three columns above (RealEstate/Growth left
    # unchanged, already at 0% there).
    # Standard/Financials/Utilities/Biotech -2pp each (explicit
    # instruction, 2026-12-12), funding peg's own +2pp in those same four
    # columns below. Growth left unchanged -- already 0% here.
    "sim_sharpe_ratio": ("Simulations (risk-adjusted)", 0.08, 0.08, 0.08, 0.00, 0.06),
    "sim_prob_above": ("Simulations (% paths above price)", 0.00, 0.00, 0.00, 0.00, 0.00),
    # Trimmed in Standard only (3%->2%) to help fund earnings_surprise/
    # earnings_pead, alongside short_interest -- explicit instruction to
    # keep short_interest at a 2% floor rather than cutting it to 0% in
    # Financials/Utilities. Financials/Utilities keep pe_vs_trailing at a
    # 2% floor too (explicit instruction) -- their share of that funding
    # comes out of roe instead (see that factor's own comment), not this
    # one.
    # Financials 2%->1% (explicit instruction, 2026-10-25, IC -0.089 there)
    # -- half of ev_ebitda's funding above.
    "pe_vs_trailing": ("Forward P/E vs. Trailing P/E", 0.02, 0.02, 0.02, 0.0, 0.02),
    # Standard 0%->1% (explicit instruction, 2026-10-25), funded by
    # liquidity's own cut below (2%->1%). Then Standard/Utilities/Growth
    # +2pp each (explicit instruction, 2026-10-25), funded by debt's own
    # cut below (7%->5% in those three columns) -- debt carried one of the
    # largest weights in the table (7%) against a dead/backwards IC
    # (-0.009), peg tested positive (+0.005).
    # All five columns -1pp (explicit instruction, 2026-11-22), funding
    # guidance's own +1pp below -- after peg_rank's contrarian flip (see
    # that function's own comment) its weight is still live, just no
    # longer trusted at its old size for a factor confirmed backwards on
    # two separate internal signal designs.
    # All four columns moved to a flat 3% (explicit instruction,
    # 2026-12-05): Standard/Growth +1pp each, Financials -1pp, Utilities
    # unchanged. debt's own weight below moves the opposite way in each of
    # those same three columns, acting as this change's parallel funding
    # source/sink so every column's total stays unchanged.
    # Growth 3%->4% (explicit instruction, 2026-12-06), funded by
    # earnings_growth's own Growth -3pp above (split with industry_pe/
    # options).
    # Standard/Financials/Utilities/Biotech +2pp each (explicit
    # instruction, 2026-12-12), funded by sim_sharpe_ratio's own -2pp in
    # those same four columns above. Growth left unchanged.
    # Utilities 5%->7% (explicit instruction, 2026-12-12), funded by
    # industry_pe/sector_pe's own Utilities -1pp each above.
    # Growth 4%->6% (explicit instruction, 2026-12-12), same move as
    # Utilities -- funded by industry_pe/sector_pe's own Growth -1pp
    # each above.
    # -2pp everywhere (explicit instruction, 2026-12-12), funding
    # euler_peg's own +3pp below alongside pe's own -1pp above --
    # euler_peg's backtest IC came back strong.
    "peg": ("PEG ratio", 0.03, 0.03, 0.05, 0.04, 0.03),
    # 0%->3% everywhere (explicit instruction, 2026-12-12): the backtest
    # confirmed a strong IC for this factor (see eulerpool_peg_rank's own
    # docstring for the formula), so it moves off the "exists,
    # contributes nothing yet" floor. Funded by peg's own -2pp and pe's
    # own -1pp, both above.
    "euler_peg": ("PEG ratio (Eulerpool forward estimates)", 0.03, 0.03, 0.03, 0.03, 0.03),
    # Growth 1%->4% (explicit instruction, 2026-10-25, IC +0.119 there --
    # one of the strongest readings in that column, previously thin).
    # Funded by growth's own -3pp below. Then 4%->11% (explicit
    # instruction, 2026-11-15) -- the remainder of forecast_return/
    # sim_sharpe_ratio's combined -19pp in Growth (see those two factors'
    # own comments) after 3pp apiece went to earnings_surprise/
    # earnings_pead/exp_revenue_growth/fair_value.
    # Growth 11%->8% (explicit instruction, 2026-12-06), funding
    # earnings_growth's own Growth 2%->5% below.
    "trailing_ps": ("Trailing P/S", 0.01, 0.01, 0.01, 0.08, 0.01),
    # Financials/RealEstate/Growth down to 5% (explicit instruction,
    # 2026-10-25: Financials 6%->5%, RealEstate 6%->5%, Growth 7%->5%),
    # funding fcf's own matching gains below.
    # Growth 5%->2% (explicit instruction, 2026-10-25, IC -0.191 there --
    # the worst weight/IC combination in the per-model table). Funds
    # trailing_ps's own +3pp in Growth above.
    # Then -2pp everywhere except Utilities, which only gives up -1pp
    # (explicit instruction, 2026-10-31) to fund short_volume_ratio's new
    # standalone weight below: Standard 4->2, Financials 5->3, Utilities
    # 2->1, RealEstate 5->3, Growth 2->0.
    # Standard/Biotech 2%->1% (explicit instruction, 2026-12-08), funding
    # sector_pe's own Standard/Biotech +1pp each above.
    "growth": ("Revenue growth", 0.01, 0.02, 0.01, 0.00, 0.01),
    # 6%->5% everywhere (explicit instruction, 2026-10-24) -- the other half
    # of sector_rel_strength's funding, see momentum's own comment above.
    # 5%->3% everywhere (explicit instruction, 2026-11-13) -- funds
    # exp_revenue_growth's own flip-to-contrarian +2pp above.
    # 3%->2% everywhere (explicit instruction, 2026-11-15).
    # Growth 2%->5% (explicit instruction, 2026-12-06), funded by
    # trailing_ps's own -3pp above.
    # Growth 5%->2% (explicit instruction, 2026-12-06, reverting the
    # earlier 2%->5% move after confirming live Growth IC is flat here
    # (-0.006, t=-0.11) while trailing_ps -- the factor it was funded
    # from -- carries a real positive Growth IC; this 3pp instead split
    # 1pp each to peg/industry_pe/options' own Growth columns below).
    "earnings_growth": ("Earnings growth", 0.02, 0.02, 0.02, 0.02, 0.02),
    # New factor (explicit instruction, 2026-10-24): sector relative
    # strength vs. market, 60bd trailing, contrarian (see
    # modules.derive.reconcile_sector_relative_strength for the evidence).
    # 2% in every column, funded by trimming momentum 3%->2% and
    # earnings_growth 6%->5% everywhere (1pp each).
    "sector_rel_strength": ("Sector relative strength vs. market (60bd, contrarian)", 0.02, 0.02, 0.02, 0.02, 0.06),
    # Growth 2%->5% (explicit instruction, 2026-11-15) -- one of the four
    # +3pp destinations for forecast_return/sim_sharpe_ratio's combined
    # -19pp cut in Growth (see those two factors' own comments).
    # -1pp everywhere (explicit instruction, 2026-12-01), funding analyst's
    # own +1pp above.
    # Growth 4%->3% (explicit instruction, 2026-12-04), funding roe's own
    # Growth +1pp below.
    "earnings_surprise": ("Earnings surprise track record (beat/miss history)", 0.01, 0.01, 0.01, 0.03, 0.01),
    # 2%->3% everywhere (explicit instruction, 2026-10-29, after the short
    # book's worst performers that week clustered around names with a
    # recent positive surprise AND a strongly positive PEAD reading --
    # AAL/DOW/IRDM among them -- that this factor was only weakly
    # discouraging at 2%. Funded by exp_revenue_growth's own -1pp below.
    # Then 3%->4% everywhere (explicit instruction, 2026-10-29), funded by
    # analyst's own -1pp above (a largely spent factor, see its comment).
    # Growth 4%->7% (explicit instruction, 2026-11-15) -- same destination
    # set as earnings_surprise's own +3pp above.
    # -1pp everywhere (explicit instruction, 2026-12-04), funding roe's
    # own +1pp below.
    "earnings_pead": ("Post-earnings-announcement drift (most recent surprise)", 0.02, 0.02, 0.02, 0.05, 0.02),
    # 4%->3% (2026-10-24, funded short_interest's +1pp) then 3%->2%
    # everywhere (explicit instruction, 2026-10-25, backed by the backtest
    # rank-IC check showing this as the single worst factor at -0.092 --
    # consistently backwards, same trim direction as before) -- funds
    # pe's +1pp above. Then 2%->1% everywhere (explicit instruction,
    # 2026-10-29) to fund earnings_pead's own +1pp above -- a natural
    # source given this factor's own already-documented backwards IC.
    # 1%->0% everywhere (explicit instruction, 2026-11-13), funding
    # days_to_cover's new standalone +1pp below. Then 0%->2% everywhere
    # (explicit instruction, 2026-11-13, same day), flipped to CONTRARIAN
    # (see exp_revenue_growth_rank's own docstring -- backtest rank-IC
    # -0.0756 at the old polarity, one of the larger-magnitude readings in
    # the whole table) -- funded by trimming earnings_growth's own -2pp
    # below. 2%->3% everywhere (explicit instruction, 2026-11-15), funded
    # by trimming forecast_return's own -1pp above. Growth 3%->6%
    # (explicit instruction, 2026-11-15, same day) -- same destination
    # set as earnings_surprise/earnings_pead's own +3pp above. Then
    # Standard/Financials/Utilities 3%->5% (explicit instruction,
    # 2026-11-15, same day) -- funded by forecast_return's own -2pp in
    # those same three columns above (RealEstate/Growth left unchanged,
    # since forecast_return there is already 0%). RealEstate 3%->13%
    # (explicit instruction, 2026-11-16) -- funded by trimming fcf's own
    # -10pp in that same column above.
    # Financials/Utilities 5%->6% each (explicit instruction, 2026-11-28),
    # funded by insiders' own -1pp/-1pp below (zeroed out entirely --
    # see that factor's own comment for why).
    "exp_revenue_growth": ("Eulerpool expected revenue growth (forward consensus, contrarian)", 0.06, 0.06, 0.06, 0.06, 0.06),
    # Standard/Utilities/Growth 7%->5% (explicit instruction, 2026-10-25),
    # funding peg's +2pp above -- see peg's own comment.
    # Financials 2%->1% (explicit instruction, 2026-10-25, IC -0.047
    # there) -- the other half of ev_ebitda's funding above.
    # Standard/Growth 5%->4%, Financials 1%->2% (explicit instruction,
    # 2026-12-05) -- the parallel opposite-direction move funding peg's
    # own move to a flat 3% above (Utilities untouched on both sides,
    # since peg didn't move there either).
    "debt": ("Debt/equity vs. sector average", 0.04, 0.03, 0.05, 0.04, 0.04),
    # Growth only, trimmed 2%->1% -- covers the last 1pp of insiders' cut
    # below that its own weight couldn't absorb (Growth's insiders was
    # only 1% to begin with). Weak but tested (+0.014 to +0.06), had room.
    # Standard also trimmed 2%->1% (explicit instruction, 2026-10-25),
    # funding peg's new 1% above.
    # Financials 0%->1% (explicit instruction, 2026-12-12), funded by
    # industry_pe's own Financials -1pp above.
    "liquidity": ("Quick/current ratio", 0.01, 0.01, 0.0, 0.01, 0.01),
    # Financials/Utilities trimmed (3%->1%, 6%->5%) -- explicit
    # instruction: pe_vs_trailing keeps a 2% floor in both rather than
    # being cut to fund earnings_surprise/earnings_pead, so roe pays that
    # share instead (weak but tested this session, +0.024 to +0.050).
    # Standard/Real-Estate/Growth untouched.
    # Growth 0%->2% (explicit instruction, 2026-10-25), funded by
    # short_interest's own cut below.
    # Utilities 5%->3% (explicit instruction, 2026-10-25), funding
    # eps_trend's own +2pp above.
    # +1pp everywhere (explicit instruction, 2026-12-04), funded by
    # earnings_pead's own -1pp above.
    # Growth 3%->4% (explicit instruction, 2026-12-04), funded by
    # earnings_surprise's own Growth -1pp above.
    "roe": ("Return on equity", 0.04, 0.04, 0.04, 0.04, 0.02),
    # Cut to help fund earnings_surprise/earnings_pead -- explicit
    # instruction, after confirming live that this factor's own main leg
    # (pctOfFloat) is dead for longs (rho=0.0008, the flattest reading
    # found all session) and backwards from its own "contrarian squeeze"
    # premise for shorts (rho=+0.089 -- high short interest predicts a
    # BETTER short, i.e. confirmation, not squeeze risk). Kept at a 2%
    # floor everywhere rather than cut to 0% in Financials/Utilities --
    # explicit instruction -- with the remainder funded from
    # pe_vs_trailing instead (see that factor's own comment).
    # +2pp everywhere -- explicit instruction, absorbing
    # RecommendationsView.tsx's old shortInterestBlocksEntry hard gate
    # (30% of float) directly into this factor instead of a binary cutoff.
    # Confirmed live over 5 backtested weeks: names the hard gate excluded
    # compounded +16.95%, almost double short_strong_sell's own +9.29% --
    # the gate was costing real return, not just protecting against
    # squeeze risk (which is real -- see VITL, -23.1% in one week -- but a
    # 30%-of-float cliff-edge exclusion was too blunt an instrument for
    # it). Folding it into the existing contrarian rank lets a very
    # crowded short still get picked, just increasingly counted AGAINST a
    # short thesis as crowding rises (this factor's whole "high short
    # interest = bullish squeeze setup" direction), rather than an
    # all-or-nothing cliff at one threshold.
    # +1pp everywhere (explicit instruction, 2026-10-24), funded by
    # trimming exp_revenue_growth 4%->3% above.
    # Growth 7%->5% (explicit instruction, 2026-10-25), funding roe's own
    # +2pp above.
    # 5%->3% everywhere (explicit instruction, 2026-11-18), funding
    # "analyst"'s own +2pp above. Then 3%->2% everywhere (explicit
    # instruction, 2026-11-18, same day), funding short_volume_ratio's
    # own +1pp below.
    "short_interest": ("Short interest", 0.02, 0.02, 0.02, 0.02, 0.06),
    # New standalone factor (explicit instruction, 2026-11-13), split out
    # of short_interest_rank's own blend (used to be a 1-of-3 leg there --
    # see that function's own docstring) so its rank-IC can be checked
    # independently -- same move already made for short_volume_ratio
    # below. Funded entirely by trimming exp_revenue_growth's own -1pp
    # above (that factor's own backwards/dead IC history, see its
    # comment -- an unrelated factor, deliberately not funded by trimming
    # short_interest itself).
    "days_to_cover": ("Days to cover short position (contrarian)", 0.01, 0.01, 0.01, 0.01, 0.01),
    # New standalone factor (explicit instruction, 2026-10-31), split out
    # of short_interest_rank's own blend (used to be a 1-of-4 leg there --
    # see that function's own docstring) so its rank-IC can be checked
    # independently. Funded entirely from growth's own cut above (-2pp
    # everywhere except Utilities, which only gives up -1pp -- hence this
    # factor is 1% there instead of 2%).
    # 2%->3% everywhere except Utilities (1%->2%) (explicit instruction,
    # 2026-11-18), funded by short_interest's own -1pp above.
    "short_volume_ratio": ("Short-sale volume ratio (Eulerpool daily tape, contrarian)", 0.03, 0.03, 0.03, 0.03, 0.03),
    # +1pp everywhere (explicit instruction, 2026-12-05), funded by
    # fair_value's own -1pp below.
    # Biotech 5%->4% (explicit instruction, 2026-12-06), funding roa's own
    # Biotech 0%->1% below.
    "sentiment": ("News/social sentiment", 0.02, 0.02, 0.04, 0.04, 0.04),
    # All five columns -1pp (explicit instruction, 2026-12-06), funding
    # insiders' own 0%->1% below.
    "institutional": ("Institutional 13F ownership change (QoQ)", 0.01, 0.01, 0.01, 0.04, 0.01),
    # Cut 2pp everywhere (1pp in Growth, which only had 1% to begin with --
    # the last 1pp of ITS cut comes from liquidity instead, see that
    # factor's own comment) to fund short_interest's +2pp above --
    # explicit instruction, after confirming dollar-weighting (see
    # load_insider_scores' own comment) did NOT fix this factor's
    # backwards long-side reading -- if anything made it worse (rho -0.134
    # count-based -> -0.193 dollar-weighted) -- the clearest "give weight
    # away" candidate found this session.
    # Zeroed out everywhere (explicit instruction, 2026-11-28, after
    # confirming -- see insiders_rank/load_insider_scores' own comments --
    # this factor reads BACKWARDS on this universe (count-based rho
    # -0.134, dollar-weighted -0.193 -- worse, not better) and the
    # Financials/Utilities 1pp it still carried wasn't funding anything
    # better than that. Moved to exp_revenue_growth's own Financials/
    # Utilities columns instead (+1pp each, see that factor's own comment).
    #
    # 0%->1% everywhere (explicit instruction, 2026-12-06), funded by
    # institutional's own -1pp each above: insiders_rank itself now
    # inverts its raw reading (see that function's own comment) to trade
    # it as the contrarian signal the backwards IC above actually showed,
    # instead of leaving it zeroed out.
    "insiders": ("Insider open-market buy/sell activity (contrarian)", 0.01, 0.01, 0.01, 0.01, 0.01),
    # Financials 4%->5% (explicit instruction, 2026-12-11), funded by
    # sector_pe's own Financials -1pp above.
    "margin": ("Profit/operating margins", 0.05, 0.05, 0.05, 0.05, 0.02),
    # Growth 2%->5% (explicit instruction, 2026-11-15) -- same destination
    # set as earnings_surprise/earnings_pead/exp_revenue_growth's own +3pp
    # above.
    # -1pp everywhere (explicit instruction, 2026-12-05), funding
    # sentiment's own +1pp above.
    # Growth 3%->1% (explicit instruction, 2026-12-06), funding roa's and
    # price_to_book's own Growth +1pp each below.
    "fair_value": ("Eulerpool fair-value upside (independent valuation)", 0.01, 0.01, 0.01, 0.01, 0.01),
    # All five columns 0%->1% (explicit instruction, 2026-11-22), funded
    # by peg's own -1pp above -- first live weight for this factor.
    "guidance": ("SEC 8-K management guidance (raise/lower/affirm)", 0.01, 0.01, 0.01, 0.01, 0.01),
    # 0% everywhere (new factor, 2026-12-06): modules.options.
    # collect_option_chain_activity started collecting daily put/call
    # volume + OI + IV for large-caps a while back, but nothing scored
    # off it yet. Added here, weighted 0.0, so it shows up on the Scoring
    # page and its rank-IC can be tracked before any real weight is ever
    # put behind it -- same "exists, contributes nothing" path insiders
    # went through first.
    # Growth 0%->1% (explicit instruction, 2026-12-06), funded by
    # earnings_growth's own Growth -3pp above (split with peg/
    # industry_pe) -- first live weight for this factor, in Growth only;
    # still 0% everywhere else, its rank-IC still being tracked there
    # (see this entry's own comment above).
    "options": ("Options sentiment (put/call volume + IV skew, large-cap only)", 0.0, 0.0, 0.0, 0.01, 0.00),
    # 0%->1% everywhere (new factor, explicit instruction, 2026-12-06),
    # funded by -1pp each on fair_value/earnings_pead above. See
    # roa_rank's own docstring for why this is independent of roe_rank.
    # Biotech additionally moved 0%->1% (explicit instruction, 2026-12-06),
    # funded by sentiment's own -1pp above -- unlike the other four
    # columns, Biotech wasn't funded off fair_value/earnings_pead.
    # Growth additionally moved 1%->2% (explicit instruction, 2026-12-06),
    # funded by fair_value's own Growth -2pp above (split evenly with
    # price_to_book's own Growth +1pp just below).
    # 1%->2% everywhere, 2%->4% Growth (explicit instruction, 2026-12-12),
    # funded by price_to_book's own full weight moving here below -- a
    # straight transfer, not a net change to the table's total.
    # Growth 4%->0% (explicit instruction, 2026-12-12), moved out in full
    # to eps_volatility's own Growth +4pp above.
    "roa": ("Return on assets", 0.02, 0.02, 0.02, 0.0, 0.02),
    # 1%->0% everywhere (explicit instruction, 2026-12-12), moved in full
    # to roa's own +1pp (Growth +2pp) just above.
    "price_to_book": ("Price/Book", 0.0, 0.0, 0.0, 0.0, 0.0),
    # New factor (explicit instruction, 2026-12-13), Financials-only,
    # funded entirely by fcf's own Financials -3pp below (that column's
    # full 3% weight, moved here in full, not split) -- see this factor's
    # own price_to_tangible_book_rank docstring and fcf's own comment for
    # why priceToFCF was dropped for the sector rather than patched with
    # a different data source. Financials 3%->6% (2026-12-13, explicit
    # instruction), funded by pe's own Financials -3pp above -- the same
    # 3pp that had moved onto fcf, then back onto pe, now lands here
    # instead, since fcf's own Financials weight is 0 and staying there.
    "price_to_tangible_book": ("Price/Tangible Book (Financials only)", 0.0, 0.06, 0.0, 0.0, 0.0),
}
# analyst_yf: added as its own factor (2026-12-13, funded 1pp from
# analyst and 1pp from eps_trend) -- yfinance's own upgrades_downgrades
# per-firm grade history through the same analyst_conviction_rank
# CONTRARIAN logic as `analyst`, reading Eulerpool's own
# fetch_analyst_grades. Merged back into `analyst` the SAME DAY once the
# backtest showed the two weren't worth separating: 0.79 pairwise rank
# correlation, both IC readings far short of significant (see analyst's
# own FACTOR_WEIGHTS comment for the numbers) -- analyst_conviction_rank
# now blends both vendors' consensus scores per ticker instead of
# ranking them as two separate columns.
STANDARD_WEIGHTS = {factor: v[1] for factor, v in FACTOR_WEIGHTS.items()}
FINANCIALS_WEIGHTS = {factor: v[2] for factor, v in FACTOR_WEIGHTS.items()}
UTILITIES_WEIGHTS = {factor: v[3] for factor, v in FACTOR_WEIGHTS.items()}
GROWTH_WEIGHTS = {factor: v[4] for factor, v in FACTOR_WEIGHTS.items()}
BIOTECH_WEIGHTS = {factor: v[5] for factor, v in FACTOR_WEIGHTS.items()}


def compute_factor_ranks(
    rows,
    sentiment_scores=None,
    insider_scores=None,
    short_interest_scores=None,
    fair_value_scores=None,
    consensus_scores=None,
    guidance_scores=None,
    institutional_scores=None,
    option_scores=None,
    consensus_scores_yf=None,
):
    """{factor_key: {symbol: rank}} for every FACTOR_WEIGHTS entry -- the
    exact per-factor ranks score_rows sums into its composite score,
    extracted into its own function so something other than score_rows
    (modules.backtest's rank-IC check, in particular) can read a single
    factor's ranks without recomputing/duplicating this list."""
    sentiment_scores = sentiment_scores or {}
    insider_scores = insider_scores or {}
    short_interest_scores = short_interest_scores or {}
    fair_value_scores = fair_value_scores or {}
    consensus_scores = consensus_scores or {}
    guidance_scores = guidance_scores or {}
    institutional_scores = institutional_scores or {}
    option_scores = option_scores or {}
    consensus_scores_yf = consensus_scores_yf or {}

    return {
        "pe": pe_rank(rows),
        "industry_pe": industry_pe_rank(rows),
        "sector_pe": sector_pe_rank(rows),
        "eps_volatility": eps_volatility_rank(rows),
        "fcf": fcf_rank(rows),
        "ev_ebitda": ev_ebitda_rank(rows),
        "momentum": momentum_rank(rows),
        "sector_rel_strength": sector_relative_strength_rank(rows),
        "eps_trend": eps_trend_rank(rows),
        "analyst": analyst_conviction_rank(rows, _blend_consensus_scores(consensus_scores, consensus_scores_yf)),
        "forecast_return": forecast_return_rank(rows),
        "sim_sharpe_ratio": sim_sharpe_ratio_rank(rows),
        "sim_prob_above": sim_prob_above_rank(rows),
        "pe_vs_trailing": pe_vs_trailing_rank(rows),
        "peg": peg_rank(rows),
        "euler_peg": eulerpool_peg_rank(rows),
        "trailing_ps": trailing_ps_rank(rows),
        "growth": growth_rank(rows),
        "earnings_growth": earnings_growth_rank(rows),
        "earnings_surprise": earnings_surprise_rank(rows),
        "earnings_pead": earnings_pead_rank(rows),
        "exp_revenue_growth": exp_revenue_growth_rank(rows),
        "debt": debt_rank(rows),
        "liquidity": liquidity_rank(rows),
        "roe": roe_rank(rows),
        "short_interest": short_interest_rank(rows, short_interest_scores),
        "days_to_cover": days_to_cover_rank(rows, short_interest_scores),
        "short_volume_ratio": short_volume_ratio_rank(rows, short_interest_scores),
        "sentiment": sentiment_rank(rows, sentiment_scores),
        "institutional": institutional_rank(rows, institutional_scores),
        "insiders": insiders_rank(rows, insider_scores),
        "margin": margin_rank(rows),
        "fair_value": fair_value_rank(rows, fair_value_scores),
        "guidance": guidance_rank(rows, guidance_scores),
        "options": options_rank(rows, option_scores),
        "roa": roa_rank(rows),
        "price_to_book": price_to_book_rank(rows),
        "price_to_tangible_book": price_to_tangible_book_rank(rows),
    }


def score_rows(
    rows,
    sentiment_scores=None,
    insider_scores=None,
    short_interest_scores=None,
    fair_value_scores=None,
    consensus_scores=None,
    guidance_scores=None,
    institutional_scores=None,
    option_scores=None,
    consensus_scores_yf=None,
):
    """Composite score per (symbol, d) -- lower is better. Every ticker's
    rank on each factor is computed once, across the WHOLE universe in
    `rows` (see each factor function's own docstring for its ranking
    rule), then combined into one weighted sum using STANDARD_WEIGHTS.
    STANDARD_WEIGHTS includes eps_volatility_rank (5%, funded by trimming
    sector_relative_pe_rank 5% -- applies in every column below too, not
    just this one, see FACTOR_WEIGHTS' own comment) -- unlike the three
    sector-specific reweights that follow, this one's universal: low
    earnings volatility is a quality signal everywhere, not a Financials/
    Utilities/Real-Estate-specific concern. On top of that, a Financials-
    sector ticker (see is_financials_sector) uses FINANCIALS_WEIGHTS
    instead (debt_rank/liquidity_rank/ev_ebitda_rank/fcf_rank/margin_rank
    zeroed out, 22% redistributed onto eps_trend_rank/growth_rank --
    eps_trend_rank getting the lion's share, 15% vs. the standard 5%;
    separately, pe_rank is trimmed back to its standard 5% -- not sector-
    relative on its own, it was overstating how cheap Financials looks --
    with that weight plus a short_interest_rank trim landing on
    sector_relative_pe_rank and peg_rank instead, both properly
    comparable across sectors); a Utilities-
    sector ticker (see is_utilities_sector), which uses UTILITIES_WEIGHTS
    instead (liquidity_rank zeroed out with that 2% redistributed onto
    sector_relative_pe_rank, and fcf_rank zeroed out entirely with that
    5% split onto short_interest_rank and eps_trend_rank); or a Real-
    Estate-sector ticker (see is_real_estate_sector), which uses
    REAL_ESTATE_WEIGHTS instead -- identical to the ORIGINAL Financials
    treatment (debt/liquidity/ev_ebitda/margin zeroed, eps_trend/growth
    boosted) except pe_rank/fcf_rank are both left at their standard 5%,
    and this column was never revisited for Financials' later
    pe/sector_pe/peg/short_interest rebalance above. Finally, a ticker
    outside all three of those sectors that is in the high-growth,
    pre-profitability cohort (see is_growth_cohort -- revenueGrowth > 20%
    AND negative current EV/EBITDA) uses GROWTH_WEIGHTS instead
    (roe/ev_ebitda/pe_vs_trailing/eps_volatility zeroed, that 15% moved
    onto short_interest/sentiment/growth/eps_trend/sector_pe -- see
    FACTOR_WEIGHTS' own comment). The sector checks take precedence: a
    Financials/Utilities/Real-Estate name that also matches
    is_growth_cohort still gets its sector column. See FACTOR_WEIGHTS'
    own comment for the full reasoning on all four. The underlying rank
    computations
    themselves are identical in every case -- only which weight gets
    applied to which ticker differs, so e.g. a Real-Estate ticker's
    sector_pe percentile still reflects the whole market, not just
    other Real Estate names."""
    ranks_by_factor = compute_factor_ranks(
        rows,
        sentiment_scores=sentiment_scores,
        insider_scores=insider_scores,
        short_interest_scores=short_interest_scores,
        fair_value_scores=fair_value_scores,
        consensus_scores=consensus_scores,
        guidance_scores=guidance_scores,
        institutional_scores=institutional_scores,
        option_scores=option_scores,
        consensus_scores_yf=consensus_scores_yf,
    )
    scored = []
    for symbol, d in rows:
        sector = d.get("sector")
        if is_financials_sector(sector):
            weights = FINANCIALS_WEIGHTS
        elif is_utilities_sector(sector):
            weights = UTILITIES_WEIGHTS
        elif is_biotech_sector(sector):
            weights = BIOTECH_WEIGHTS
        elif is_growth_cohort(d):
            weights = GROWTH_WEIGHTS
        else:
            weights = STANDARD_WEIGHTS
        score = sum(ranks_by_factor[factor][symbol] * weight for factor, weight in weights.items())
        scored.append((symbol, d, score))
    return scored


# ---------------------------------------------------------------------- #
#  Rating -- what to do with the score once it's computed                 #
# ---------------------------------------------------------------------- #
# Zacks Rank's actual bucket shape (roughly 7.5/12.5/60/12.5/7.5), not
# equal quintiles -- a top-10% "Strong Buy" is a meaningfully selective
# badge, unlike a generic top-20% one. Thresholds are on percentile
# position (0 = best score, approaching 1 = worst); symmetric around the
# middle so Strong Buy and Strong Sell always come out to the same count
# (up to rounding by however many rows don't divide evenly). Widened from
# 6% (roughly 6/14/60/14/6) -- explicit instruction, Strong Buy/Strong
# Sell raised to 7.5%, then to 10% (explicit instruction, 2026-10-04) with
# Buy/Sell's own 0.20/0.80 boundaries left in place (so the Buy/Sell tiers
# shrink to 10pp each: 10 / 10 / 60 / 10 / 10).
RATING_THRESHOLDS = [
    (0.10, "Strong Buy"),
    (0.20, "Buy"),
    (0.80, "Neutral"),
    (0.90, "Sell"),
]
RATING_WORST = "Strong Sell"
# Not a percentile bucket at all -- for the negative/non-positive-forwardPE
# tickers write_sorted_screen_csv appends without a score (see that
# function's own docstring for why they're excluded from scoring
# entirely). "NA" makes that explicit and filterable, rather than an
# empty string a filter UI would have to special-case separately from
# "no rating data at all".
RATING_NA = "NA"


def rating_for_percentile(pct):
    for threshold, label in RATING_THRESHOLDS:
        if pct < threshold:
            return label
    return RATING_WORST

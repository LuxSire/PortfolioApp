import { memo, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { AlertTriangle, CircleDot, Flag, Info, Search, ThumbsDown, ThumbsUp, X } from 'lucide-react'
import { parseCSV } from '../csv'
import { fmtEarningsDate } from '../earnings'
import { mostRecentCompletedTradingDay } from '../ibFreshness'
import { IB_SCORING_FORMULA_URL, IB_STREAM_URL } from '../ibStream'
import { useCashEquivalents } from '../nonEquityHoldings'
import { useL2Depth, type L2TickerDepth } from '../l2Depth'
import type { ScoringFactor } from '../interfaces/IScoringView'
import {
  computeShortInterestRanks,
  fmtPct,
  fmtPrice,
  ratingClass,
} from '../screenerFactors'
import { getSectorGroup, sectorGroupLabel } from '../sectorGroups'
import RecommendationsChatbot from '../components/RecommendationsChatbot'
import SectorFilter from '../components/SectorFilter'
import FilterDropdown from '../components/FilterDropdown'
import type {
  Candidate,
  CloseRow,
  HistoryByTicker,
  LivePricesByTicker,
  LiveTick,
  OppositeMatch,
  PositionsByTicker,
  RankedCandidate,
  Reason,
  RecommendationsData,
  RejectedRow,
  ScreenerByTicker,
} from '../interfaces/IRecommendationsView'

// Same click-outside-closes-the-popover hook as PeTable.jsx's Score Formula
// toggle -- duplicated locally rather than shared, this project's existing
// convention for small single-use hooks (see previousClose below).
function useOutsideClick(ref: RefObject<HTMLElement | null>, onOutside: () => void) {
  useEffect(() => {
    function handler(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) onOutside()
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [ref, onOutside])
}

const BUY_RATINGS = new Set(['Strong Buy', 'Buy'])
const SELL_RATINGS = new Set(['Sell', 'Strong Sell'])
// Long/Short idea lists are Strong-only now; BUY_RATINGS/SELL_RATINGS
// above stay as-is for held-position review (buildCloseReasons), which
// still cares about the plain Buy/Sell boundary.
const STRONG_BUY_RATINGS = new Set(['Strong Buy'])
const STRONG_SELL_RATINGS = new Set(['Strong Sell'])

// The last close strictly before today, comparing BOTH bar series --
// price_history_daily_3mo.json (IB Gateway's own history, fetched once
// at ib_server.py STARTUP only, so it silently goes stale the
// longer the server runs without a restart) and price_history.json
// (yfinance, refreshed daily via main.py) -- and using whichever one's
// own most recent pre-today entry is actually the NEWER of the two, not
// just "the first one that has any prior-day close at all." Explicit
// bug fix: a plain `previousClose(dailyHistory3mo[t]) ??
// previousClose(monthlyHistory[t])` fallback chain got this wrong in
// practice -- confirmed live on TSLA, price_history_daily_3mo.json
// hadn't been refreshed since Aug 12 (2 trading days stale) while
// price_history.json already had Aug 13's real close, but the ??  never
// fell through to it because the stale IB file still returned a valid
// (just outdated) close, not null. Same helper, same reasoning, as
// PeTable.jsx/PositionsView.jsx's own previousClose (duplicated locally
// there too, not shared -- this project's convention for this
// particular helper).
// {date, close} of the bar previousClose() below actually resolves to --
// pulled out on its own so PreviousCloseFlag can check the DATE without
// duplicating this lookup a third time in this file.
function previousCloseInfo(
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined
): { date: string; close: number } | null {
  const lastBarBeforeToday = (series: { date: string; close: number }[] | undefined) => {
    if (!series || series.length === 0) return null
    const today = new Date().toISOString().slice(0, 10)
    for (let i = series.length - 1; i >= 0; i--) {
      const date = series[i].date.slice(0, 10)
      if (date < today) return { date, close: series[i].close }
    }
    return null
  }
  // IB Gateway's own daily bars are the primary source; yfinance's
  // monthly series is only a fallback for a ticker IB doesn't cover at
  // all -- explicit instruction: the two stay genuinely separate series,
  // IB always used when it has anything, never picked against just
  // because yfinance happens to have a fresher date.
  return lastBarBeforeToday(dailyHistory3mo) ?? lastBarBeforeToday(monthlyHistory)
}

function previousClose(
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined
): number | null {
  return previousCloseInfo(dailyHistory3mo, monthlyHistory)?.close ?? null
}

// mostRecentCompletedTradingDay now lives in ../ibFreshness -- shared
// with IbFreshnessBadge.tsx's app-wide top-bar flag so the two can never
// silently disagree about what "current" means. See PreviousCloseFlag
// below for what this drives on this page.

function fmtPctAbs(v: number): string {
  return (Math.abs(v) * 100).toFixed(1) + '%'
}

function fmtShares(shares: number): string {
  return `${Math.abs(shares).toLocaleString()} sh (${shares > 0 ? 'long' : 'short'})`
}

// live.timestamp (ib_server.py's SSE tick, see PriceStat below) is a
// naive local-time ISO string (datetime.now().isoformat()) -- how long ago
// that snapshot was taken is more useful in a hover tooltip than the raw
// clock time, since what actually matters here is "how stale is this
// price," not what time it happened to be.
function fmtMinutesAgo(timestamp: string | undefined): string {
  if (!timestamp) return 'unknown time'
  const diffMin = Math.round((Date.now() - new Date(timestamp).getTime()) / 60000)
  if (diffMin <= 0) return 'just now'
  if (diffMin === 1) return '1 min ago'
  return `${diffMin} min ago`
}

// scorePercentile is the ticker's true rank position in sorted_screen.csv
// (0 = best, 100 = worst) -- see recommendations.py's build_recommendations
// and this file's own tickerScreener effect for why that's NOT the same as
// score * 100 (score itself clusters non-uniformly around the middle; only
// rank position is uniform). Phrased relative to the direction that
// matters for this row's own rating rather than a raw number, since "62nd
// percentile" reads as meaningless without knowing which end is good.
function percentileLabel(c: Candidate): string | null {
  if (c.scorePercentile === null || c.scorePercentile === undefined) return null
  // Which half of the distribution it's actually in, not which half its
  // rating implies -- a Hold-rated Close card (see closes below) isn't on
  // either extreme, so phrasing off SELL_RATINGS membership (as this used
  // to) would call a 50th-percentile Hold "Top 50%" every time.
  return c.scorePercentile <= 50
    ? `Top ${c.scorePercentile.toFixed(1)}% of the ranked universe`
    : `Bottom ${(100 - c.scorePercentile).toFixed(1)}% of the ranked universe`
}

// Bottom row of every card (RecommendationCard/CloseCard/RejectedCard) --
// sector/industry stacked on the LEFT, percentile badge on the right
// (explicit instruction: the industry used to sit in
// .recommendation-card-stats next to Price, crowding that line; moved down
// here instead, stacked directly below the broad sector, bottom left).
// c.sector is actually the GRANULAR industry (e.g. "Banks -
// Regional" -- Yahoo's own "industry" field, confusingly named "sector"
// throughout this app's data -- see scoring.py's own module docstring on
// that naming); getSectorGroup maps it up to the 11 broad GICS-style sectors
// (e.g. "Financial Services", shown short as "Financials" via
// sectorGroupLabel), same mapping the Rating Breakdown table's own sector
// rows use. The screener percentile used to only show up buried as the
// first line of the rationale bullet list (RecommendationCard/CloseCard
// only, not RejectedCard at all, which has no rationale list), so it took
// reading past the header to see where a ticker actually sits in
// sorted_screen.csv. title carries the same full "Top/Bottom X% of the
// ranked universe" sentence percentileLabel already writes; the badge
// itself just shows the bare number, compact enough for a corner. Renders
// nothing only when BOTH sector and percentile are missing -- either alone
// is still worth a footer.
// inTargetPortfolio (see recommendation-card-target-portfolio's own CSS
// comment) stacks a "2.5% portfolio" label directly above the percentile
// badge -- explicit instruction: bottom right, above the percentile, rather
// than another header badge alongside "In portfolio." Label text updated
// (was "Target portfolio") when the underlying flag switched from
// target_portfolio.json's optimizer picks to in25RestrictedPortfolio.
function CardFooter({ c, inTargetPortfolio }: { c: Candidate; inTargetPortfolio?: boolean }) {
  const hasPercentile = c.scorePercentile !== null && c.scorePercentile !== undefined
  if (!hasPercentile && !c.sector && !inTargetPortfolio) return null
  const label = percentileLabel(c)
  const sectorGroup = c.sector ? sectorGroupLabel(getSectorGroup(c.sector)) : null
  return (
    <div className="recommendation-card-footer">
      {(sectorGroup || c.sector) && (
        <span className="recommendation-sector-industry">
          <span className="recommendation-sector-label">{sectorGroup || '—'}</span>
          {c.sector && <span className="recommendation-industry-label">{c.sector}</span>}
        </span>
      )}
      <span className="recommendation-footer-right">
        {inTargetPortfolio && <span className="recommendation-target-portfolio-label">2.5% portfolio</span>}
        {hasPercentile && (
          <span className="recommendation-percentile-badge" title={label ?? undefined}>
            {(c.scorePercentile as number).toFixed(1)}%
          </span>
        )}
      </span>
    </div>
  )
}

// Good/bad highlighting for each rationale line -- explicit instruction:
// a small green thumbs-up when a factor favors the position, red
// thumbs-down when it works against it, no icon when the reading is
// genuinely neutral (not just "small"). The polarity mirrors by side for
// every factor here: a reading that's bullish for the stock is good news
// for a Long and bad news for a Short, and vice versa -- same mirroring
// RecommendationsView's own eligibleToBuy/eligibleToSell and
// meanReversionOkForLong/OkForShort gates already use, just turned into a
// per-line signal instead of a pass/fail gate.
type Signal = 'good' | 'bad' | null

// A stable per-factor key, one per distinct rationale line rationaleLines
// below can produce -- lets the thumb-factor filter (see
// selectedThumbFilters/filterByThumbs) match "Trend: thumbs up" against the
// right line without parsing its display text. Not every line has a
// factor with a real name in scoring.py (oppositeMatchLine has none, so
// it's the one line below with no `factor` field at all -- excluded from
// the filter catalog for that reason).
type RationaleFactor =
  | 'revenueGrowth'
  | 'earningsGrowth'
  | 'momentum'
  | 'entryTiming'
  | 'earningsSurprise'
  | 'epsTrend'
  | 'shortInterest'
  | 'news'
  | 'insiders'
  | 'institutions'
  | 'targetUpside'
  | 'simulationForecast'
  | 'simPerf'
  | 'sectorRelStrength'
type RationaleLine = { text: string; signal: Signal; factor?: RationaleFactor }

// Catalog for the thumb-factor filter's own dropdown (see
// selectedThumbFilters next to SectorFilter in .controls) -- explicit
// instruction: "a way to make filters based on thumb factors... only see
// thumbs up in Trend, or thumbs down in Revenue growth." One entry per
// RationaleFactor; label is what the dropdown/filter chip shows.
const THUMB_FACTORS: { key: RationaleFactor; label: string }[] = [
  { key: 'momentum', label: 'Reversal' },
  { key: 'revenueGrowth', label: 'Rev growth' },
  { key: 'earningsGrowth', label: 'Earn growth' },
  { key: 'epsTrend', label: 'EPS trend' },
  { key: 'shortInterest', label: 'Short interest' },
  { key: 'news', label: 'News' },
  { key: 'insiders', label: 'Insiders' },
  { key: 'institutions', label: 'Institutions (13F)' },
  { key: 'targetUpside', label: 'Target upside' },
  { key: 'simulationForecast', label: 'Simulation forecast' },
  { key: 'sectorRelStrength', label: 'Sector relative strength' },
]

// Flattened good/bad pair per factor -- `name` doubles as both
// FilterDropdown's item label and the selection key (see that
// component's own items prop, which uses the same string for both), so
// it has to be human-readable on its own; filterByThumbs looks a
// selected name back up in this list to recover factor/signal.
const THUMB_FILTER_ITEMS: { name: string; factor: RationaleFactor; signal: 'good' | 'bad' }[] = THUMB_FACTORS.flatMap(
  (f) => [
    { name: `${f.label} — up`, factor: f.key, signal: 'good' as const },
    { name: `${f.label} — down`, factor: f.key, signal: 'bad' as const },
  ]
)

// Maps a card rationale line's RationaleFactor to the scoring.py
// FACTOR_WEIGHTS key it actually draws its weight from -- lets a rationale
// bullet show "how much this actually counts right now" instead of the
// reader having to cross-reference the Scoring tab by hand. Two lines
// (targetUpside, simulationForecast) map to null: targetUpside was dropped
// from analyst_conviction_rank entirely (backwards, rho=-0.091) and
// forecastReturn (the confidence-shrunk point estimate, this card's
// "Simulation forecast" line) was dropped in favor of simReturn ("Sim
// Perf") as an equal-weight second leg -- see ScoringFormulaTable's own
// comment. news/institutions both fold into the single "sentiment" factor
// (see modules/sec_edgar.py -- inst-change is blended into Sentiment, not
// its own weighted factor).
const RATIONALE_FACTOR_TO_SCORING_KEY: Record<RationaleFactor, string | null> = {
  revenueGrowth: 'growth',
  earningsGrowth: 'earnings_growth',
  momentum: 'momentum',
  entryTiming: null,
  // Maps to earnings_surprise's own weight -- earnings_pead shares this
  // display line but has its own separate FACTOR_WEIGHTS weight not
  // reflected in this tag, a simplification given the two are shown
  // together as one line (see earningsSurpriseLine below).
  earningsSurprise: 'earnings_surprise',
  epsTrend: 'eps_trend',
  shortInterest: 'short_interest',
  news: 'sentiment',
  insiders: 'insiders',
  institutions: 'sentiment',
  targetUpside: null,
  simulationForecast: null,
  simPerf: 'forecast_return',
  sectorRelStrength: 'sector_rel_strength',
}

// One-shot, module-level cache of GET /api/scoring-formula -- every card on
// the page calls this hook independently, but only the first ever fires
// the fetch; the rest just read the resolved value straight from cache
// (or ride the same in-flight promise). Avoids threading a factors prop
// through every RecommendationCard/CloseCard/RejectedCard call site.
let cachedScoringFactors: ScoringFactor[] | null = null
let cachedScoringFactorsPromise: Promise<ScoringFactor[]> | null = null

function useScoringFactors(): ScoringFactor[] | null {
  const [factors, setFactors] = useState<ScoringFactor[] | null>(cachedScoringFactors)
  useEffect(() => {
    if (cachedScoringFactors) {
      setFactors(cachedScoringFactors)
      return
    }
    if (!cachedScoringFactorsPromise) {
      cachedScoringFactorsPromise = fetch(IB_SCORING_FORMULA_URL)
        .then((r) => (r.ok ? r.json() : Promise.reject()))
        .then((d) => {
          cachedScoringFactors = d.factors || []
          return cachedScoringFactors
        })
        .catch(() => {
          cachedScoringFactors = []
          return cachedScoringFactors
        })
    }
    cachedScoringFactorsPromise.then(setFactors)
  }, [])
  return factors
}

// Picks the weight column matching a candidate's own sector the same way
// scoring.py's score_rows does for its Financials/Utilities special
// cases (see is_financials_sector/is_utilities_sector) -- everything
// else, including the Growth cohort (revenueGrowth > 20% AND negative
// EV/EBITDA, not reproduced here since enterpriseToEbitda isn't sent to
// the frontend candidate objects), falls back to the Standard column. An
// approximation for that one cohort, not a bug: Growth-cohort weights
// are close to Standard's for most factors.
function factorWeightPct(factors: ScoringFactor[] | null, factor: RationaleFactor | undefined, sector: string | undefined): number | null {
  if (!factors || !factor) return null
  const key = RATIONALE_FACTOR_TO_SCORING_KEY[factor]
  if (!key) return null
  const row = factors.find((f) => f.key === key)
  if (!row) return null
  const group = getSectorGroup(sector)
  const weight =
    group === 'Financial Services'
      ? row.financialsWeight
      : group === 'Utilities'
        ? row.utilitiesWeight
        : row.standardWeight
  return Math.round(weight * 1000) / 10
}

// Small, faded percentage at the end of a rationale bullet -- how much
// this specific factor actually counts toward the composite score right
// now, so "Reversal 62 (uptrend)" reads very differently once you can see
// "(0%)" sitting right after it. Renders nothing (not even "0%") for a
// line with no RationaleFactor at all (oppositeMatchLine, earnings-review
// lines, etc.) or while the fetch is still in flight.
function FactorWeightTag({ factors, factor, sector }: { factors: ScoringFactor[] | null; factor: RationaleFactor | undefined; sector: string | undefined }) {
  const pct = factorWeightPct(factors, factor, sector)
  if (pct === null) return null
  return <span className="rationale-factor-weight"> ({pct}%)</span>
}

// Generic sign mirror for a factor with no dead zone of its own (momentum,
// EPS trend, institutional change, target upside): positive is good for a
// Long/bad for a Short, negative is the reverse, exactly zero is neutral.
function sidedSignal(value: number, side: 'Long' | 'Short'): Signal {
  if (value > 0) return side === 'Long' ? 'good' : 'bad'
  if (value < 0) return side === 'Long' ? 'bad' : 'good'
  return null
}

// Eulerpool's own analystConsensus (see the Candidate interface's own
// comment) is a continuous [-1, 1] average across firms' most-recent
// grades, not a discrete rating -- these breakpoints mirror this
// project's own five-way Strong Buy/Buy/Hold/Sell/Strong Sell vocabulary
// (same rating labels shown elsewhere on this card) so the consensus
// reads as a familiar word, not a bare decimal.
function consensusLabel(score: number): string {
  if (score >= 0.5) return 'Strong Buy'
  if (score > 0.15) return 'Buy'
  if (score >= -0.15) return 'Neutral'
  if (score > -0.5) return 'Sell'
  return 'Strong Sell'
}

// Informational rationale line only -- revenue growth doesn't GATE the
// idea lists (the sim-return gate replaced it), but the figure is shown as
// context with a thumb. revenueGrowth / eulerRevGrowth1y live on
// tickerScreener; the pool builders copy them onto each RankedCandidate.
// Thumb rule -- explicit instruction, BOTH trailing (revenueGrowth) and
// expected (eulerRevGrowth1y, Eulerpool forward consensus) must agree:
//   Long:  both > 10% -> up;   both < 10% -> down;  otherwise none
//   Short: both > 10% -> down; both < 0%  -> up;    otherwise none
// Either figure missing -> no thumb (the rule needs both).
const REVENUE_GROWTH_THUMB = 0.1
function revenueGrowthSignal(trailing: number, expected: number | null | undefined, side: 'Long' | 'Short'): Signal {
  if (expected === null || expected === undefined) return null
  const bothAbove = trailing > REVENUE_GROWTH_THUMB && expected > REVENUE_GROWTH_THUMB
  if (side === 'Long') {
    if (bothAbove) return 'good'
    if (trailing < REVENUE_GROWTH_THUMB && expected < REVENUE_GROWTH_THUMB) return 'bad'
    return null
  }
  if (bothAbove) return 'bad'
  if (trailing < 0 && expected < 0) return 'good'
  return null
}

function revenueGrowthLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  if (c.revenueGrowth === null || c.revenueGrowth === undefined) return null
  const expSuffix =
    c.eulerRevGrowth1y !== null && c.eulerRevGrowth1y !== undefined ? ` (exp ${fmtPct(c.eulerRevGrowth1y)})` : ''
  // Folded in, short-only (explicit instruction, 2026-10-24: was its own
  // long sentence, shortGrowthWarningLine -- now just a quick "⚠ >10%"
  // tag on this same line): trailing OR expected growth above
  // SHORT_GROWTH_CEILING is a warning-only flag. Used to ALSO be a hard
  // block when both legs were above it (shortGrowthBlocksEntry) -- that
  // block is removed now (2026-11-14, see shortGrowthBlocksEntry's own
  // comment), so this warning is the only treatment left either way.
  const warning = side === 'Short' && [c.revenueGrowth, c.eulerRevGrowth1y].some((g) => typeof g === 'number' && g > SHORT_GROWTH_CEILING)
  return {
    text: `Rev growth ${fmtPct(c.revenueGrowth)}${expSuffix}${warning ? ' ⚠ >10%' : ''}`,
    signal: warning ? 'bad' : revenueGrowthSignal(c.revenueGrowth, c.eulerRevGrowth1y, side),
    factor: 'revenueGrowth',
  }
}

// Same trailing + "(exp X%)" format as revenueGrowthLine above, mirrored for
// earnings growth -- see this function's own comment for why both legs are
// the exact fields modules.simulations.py itself consumes.
function earningsGrowthLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  // Both legs here are the EXACT fields modules.simulations.py itself
  // consumes, not just same-shaped lookalikes: c.earningsGrowth feeds
  // convergence_growth_rate (the long-run reversion target, clamped to
  // GROWTH_CAP there -- see that file's own comment), and fwdEps1y/
  // fwdEps0y - 1 is the same ratio the sim's direct-chain year-1 EPS draw
  // applies (fwd_eps / current_year_eps -- epsCurrentYear IS fwdEps0y, see
  // modules.derive's reconcile_forward_eps). Both are 50/50 Yahoo/
  // Eulerpool-blended, so this stays populated even when Yahoo's own
  // "+1y" growth figure (estimateGrowth1y, which the simulation does NOT
  // use anywhere) is empty -- e.g. LPG, thin analyst coverage. Guarded on
  // a positive base, same as every other YoY calc in this project (see
  // modules.derive._yoy) -- a negative/zero fwdEps0y makes the ratio
  // meaningless.
  const expected =
    c.fwdEps0y !== null && c.fwdEps0y !== undefined && c.fwdEps0y > 0 &&
    c.fwdEps1y !== null && c.fwdEps1y !== undefined
      ? c.fwdEps1y / c.fwdEps0y - 1
      : null
  if (c.earningsGrowth === null || c.earningsGrowth === undefined) {
    // c.earningsGrowth is deliberately left blank for a loss -> profit
    // turnaround (modules.derive.fy_diluted_eps_growth/
    // reconcile_earnings_growth, earningsGrowthSource="eg-turnaround") --
    // a trailing % off a <=0 prior year is meaningless. earningsGrowth's
    // ONLY role in the simulation is a 10% leg in convergence_growth_rate
    // (the years-3-4 concave-reversion TARGET, 0.9*industryGrowthRate +
    // 0.1*earningsGrowth) -- when it's None that just drops to pure
    // industryGrowthRate, losing that one leg. Years 1-2 are UNAFFECTED
    // either way: they're a 50/50 level-blend of ownGrowthRate (which
    // never reads earningsGrowth to begin with -- see that var's own
    // comment) and a direct consensus figure, forwardEps (fwdEps0y/
    // fwdEps1y) for year 1 and eulerFwdEps2y for year 2 (see
    // REAL_BASE_BLEND_WEIGHT's own comment). So the forward figure below
    // is real sim input regardless of the turnaround flag, same as any
    // other ticker -- shown labeled as a turnaround instead of omitting
    // the whole bullet (explicit instruction, 2026-11-15, e.g. ANIP: FY
    // -$1.04 -> $3.32).
    if (c.earningsGrowthSource !== 'eg-turnaround' || expected === null) return null
    return {
      text: `Earn growth: turnaround (exp ${fmtPct(expected)})`,
      signal: side === 'Long' ? 'good' : 'bad',
      factor: 'earningsGrowth',
    }
  }
  const expSuffix = expected !== null ? ` (exp ${fmtPct(expected)})` : ''
  return {
    text: `Earn growth ${fmtPct(c.earningsGrowth)}${expSuffix}`,
    signal: revenueGrowthSignal(c.earningsGrowth, expected, side),
    factor: 'earningsGrowth',
  }
}

// Informational only -- no thumb/factor, operating margin quality isn't
// side-flipped the way revenue/earnings growth are (a fat margin isn't
// "bad" for a short the way strong growth is).
function operatingMarginLine(c: Candidate): RationaleLine | null {
  if (c.operatingMargins === null || c.operatingMargins === undefined) return null
  return { text: `Op margin ${fmtPct(c.operatingMargins)}`, signal: null }
}

// Fwd PE alongside yearly EPS volatility, shown together in one line --
// explicit instruction. forwardPE is yfinance's own raw ratio.
// Informational only (no thumb icon, no `factor`, same as
// oppositeMatchLine's plain-text case) -- there's no established absolute
// forward-PE threshold anywhere else in this file the way there is for
// short interest or insider ownership, so no signal is invented here.
function fwdPeExpLine(c: Candidate): RationaleLine | null {
  if (c.forwardPE === null || c.forwardPE === undefined) return null
  if (typeof c.price !== 'number' || typeof c.forwardEps !== 'number') return null
  // Equity REITs: forwardEps is forward FFO per share (modules/derive.reconcile_reit_ffo), so the
  // multiple is P/FFO, not P/E.
  const label = c.earningsBasis === 'FFO' ? 'Fwd P/FFO' : 'Fwd PE'
  // The parenthetical used to show price/forwardEps's own implied multiple
  // -- c.forwardPE is yfinance's stale, unreconciled .info field while
  // forwardEps gets overwritten by the blended fwdEps1y (see
  // modules.derive.reconcile_forward_eps), so the two CAN disagree, but in
  // practice usually round to the same 1-decimal figure, making the
  // parenthetical redundant-looking rather than informative. Shows yearly
  // EPS volatility instead (explicit instruction, 2026-11-15) -- a
  // genuinely different number, not a near-duplicate of the one just shown.
  const epsVolText =
    c.epsVolatility !== null && c.epsVolatility !== undefined ? fmtPct(c.epsVolatility) : 'n/a'
  return { text: `${label} ${c.forwardPE.toFixed(1)} (EPS vol ${epsVolText})`, signal: null }
}

// momentum is now the next-day Reversal Score (modules.derive.
// reconcile_momentum), shown as "Reversal" -- explicit instruction, it
// replaced the 10d Trend Score. 0-100, a blend of where today's close sits
// in the day's range, RSI(2) and the 3-day return: 100 = closed at the
// low, deeply oversold, biggest recent loser -> most likely to bounce
// TOMORROW (most bullish for a Long); 0 = the opposite. NOTE the score is
// inverted vs. the stock: a LOW score means the stock is overbought, so
// the MOMENTUM_OVERSOLD (20) / MOMENTUM_OVERBOUGHT (80) constants below
// are just score cut-offs here, not stock states. Informational line +
// thumb only, no gate.
function momentumZone(value: number): string {
  if (value >= MOMENTUM_OVERBOUGHT) return 'deeply oversold'
  if (value >= MOMENTUM_NO_SELL) return 'oversold'
  if (value <= MOMENTUM_OVERSOLD) return 'deeply overbought'
  if (value <= MOMENTUM_NO_BUY) return 'overbought'
  return 'neutral'
}

// True when Reversal leans AGAINST this side: an overbought stock (low
// score) for a Long, an oversold one (high score) for a Short. Drives the
// card's thumb only -- no entry gate anywhere.
function momentumAgainst(value: number, side: 'Long' | 'Short'): boolean {
  return side === 'Long' ? value <= MOMENTUM_NO_BUY : value >= MOMENTUM_NO_SELL
}

// Thumb: oversold (>= NO_SELL) is good for a Long / bad for a Short,
// overbought (<= NO_BUY) the reverse, the middle carries no signal.
function momentumSignal(value: number, side: 'Long' | 'Short'): Signal {
  if (momentumAgainst(value, side)) return 'bad'
  return side === 'Long' ? (value >= MOMENTUM_NO_SELL ? 'good' : null) : value <= MOMENTUM_NO_BUY ? 'good' : null
}

// Trend entry filter -- REMOVED as a gate, explicit instruction 2026-11-13:
// the 12-week backtest showed the population this gate blocked (trend <
// TREND_NO_BUY for a long, > TREND_NO_SELL for a short) returned AS WELL OR
// BETTER than the population actually traded instead (long: blocked +0.27%
// vs long_buy taken -0.06%; short: blocked +0.98% vs short_sell/strong_sell
// taken +0.60%/+0.71%) -- the same shape of finding that already got
// EPS-trend and sim_return removed from the short gate. Same removal in
// modules/backtest.py, ib_server.py and portfolio_optimizer.py. TREND_NO_BUY/
// TREND_NO_SELL and trendLine/trendZone below stay -- the Trend Score is
// still shown on every card as an informational line, just not gating.
// Kept as a function (always false) so every call site below stays
// unchanged, same pattern as simReturnOkForShort's own removal.
const TREND_NO_BUY = 20
const TREND_NO_SELL = 80

function trendBlocks(_trend: number | null | undefined, _side: 'Long' | 'Short'): boolean {
  return false
}

function trendZone(trend: number): string {
  if (trend >= 80) return 'strong uptrend'
  if (trend > TREND_NO_SELL) return 'uptrend'
  if (trend <= 20) return 'strong downtrend'
  if (trend < TREND_NO_BUY) return 'downtrend'
  return 'neutral'
}

function trendLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  const t = c.trend
  if (typeof t !== 'number' || !Number.isFinite(t)) return null
  const blocks = trendBlocks(t, side)
  const favours = side === 'Long' ? t > TREND_NO_SELL : t < TREND_NO_BUY
  return {
    text: `Trend ${t.toFixed(0)} (${trendZone(t)}${blocks ? ` — no ${side === 'Long' ? 'buy' : 'short'}` : ''})`,
    signal: blocks ? 'bad' : favours ? 'good' : null,
  }
}

// Absolute short-side run-up guard REMOVED, explicit instruction
// 2026-11-14 -- added 2026-10-29 after SGRY/VSAT both ran up hard in
// absolute terms while trend's own cross-sectional percentile stayed
// mid-pack, but subsequent backtesting (n=36 blocked) showed no real edge
// over actually taking the short. Same removal in modules/backtest.py's
// _short_run_up_blocks, modules/portfolio_optimizer.py's and ib_server.py's
// own copies. Kept as a function (always false) so every call site below
// stays unchanged, same pattern as trendBlocks' own removal.
function shortRunUpBlocksEntry(_trendR10: number | null | undefined): boolean {
  return false
}

function momentumLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  if (c.momentum === null || c.momentum === undefined) return null
  return {
    text: `Reversal ${c.momentum.toFixed(0)} (${momentumZone(c.momentum)})`,
    signal: momentumSignal(c.momentum, side),
    factor: 'momentum',
  }
}

// Sector relative strength vs. market, 60 trading days trailing (modules/
// derive.py's reconcile_sector_relative_strength) -- the sector's own
// trailing return minus the equal-weighted market's, shared by every
// ticker in that sector. CONTRARIAN (explicit instruction, 2026-10-24,
// after a HAC-corrected/split-sample-robust backtest check: a sector that
// outperformed the market over the trailing ~3 months tends to
// underperform it over the following weeks, and vice versa) -- so a
// sector that LAGGED the market (negative value) is bullish for a Long,
// the opposite of a plain momentum read. Informational line + thumb only,
// same as Reversal/Trend above -- no entry gate.
function sectorRelStrengthLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  const v = c.sectorRelStrength
  if (typeof v !== 'number' || !Number.isFinite(v)) return null
  // Contrarian: a Long wants a NEGATIVE value (good), a Short wants a POSITIVE one.
  const signal: Signal = v === 0 ? null : side === 'Long' ? (v < 0 ? 'good' : 'bad') : v > 0 ? 'good' : 'bad'
  return {
    text: `Sector rel. strength ${fmtPct(v)}`,
    signal,
    factor: 'sectorRelStrength',
  }
}

// meanReversionZone/meanReversionLine (the hourly Reversal Score display)
// are RETIRED -- modules/derive.py's reconcile_mean_reversion is gone
// entirely (backwards on both books, see that function's own retirement
// comment); its hourly measurement now feeds reconcile_momentum's
// trend_health term directly (gated on an existing 20-day trend), not a
// standalone card line anymore.

// A DIFFERENT hourly read from the old meanReversion -- 35h formation
// (~5 trading days), found via a dedicated scan fixed at a 1-TRADING-DAY
// holding period: rho against next-day return peaks cleanly at 35h
// (rho=-0.104), with 14h (meanReversion's own window) sitting near the
// WEAKEST point of that curve -- a different window for a different
// question, not a duplicate. Deliberately informational only, same as
// meanReversion's own display line: NOT in FACTOR_WEIGHTS (its edge
// decays past ~1-2 days, so it has no business influencing which stocks
// get picked for this app's multi-day hold) and not gated on the live
// Recommendations page either -- a human reading this can choose to wait
// a day, which a fixed weekly snapshot can't model. modules/backtest.py
// DOES hard-exclude on it though (a backtest has no "wait a day" option,
// so a bad-timing entry that week is just dropped) -- see its own
// _long_gate_reasons/_short_gate_reasons entry_timing comment.
// 90/10, not meanReversion's old 80/20 -- explicit instruction, after a
// decile check on the same 35h/1-day-ahead study: next-day return is flat
// across 30-70% and still not meaningfully worse than that flat middle at
// 80-90% -- the real cliff is 90-100% (nearly double the next decile
// down). Bottom end mirrors it: only 0-10% is actually different from the
// flat middle. See modules/backtest.py's own _ENTRY_TIMING_OVERBOUGHT/
// OVERSOLD comment for the exact numbers.
const ENTRY_TIMING_OVERBOUGHT = 90
const ENTRY_TIMING_OVERSOLD = 10

function entryTimingLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  if (c.entryTiming === null || c.entryTiming === undefined) return null
  let signal: Signal = null
  let zone = 'Neutral'
  if (c.entryTiming >= ENTRY_TIMING_OVERBOUGHT) {
    signal = side === 'Long' ? 'bad' : 'good'
    zone = 'Overbought'
  } else if (c.entryTiming <= ENTRY_TIMING_OVERSOLD) {
    signal = side === 'Long' ? 'good' : 'bad'
    zone = 'Oversold'
  }
  return {
    text: `Entry timing ${c.entryTiming.toFixed(0)} (${zone})`,
    signal,
    factor: 'entryTiming',
  }
}

// One combined line for both earnings-surprise reads -- explicit
// instruction, kept short: the trailing track record (earningsSurpriseAvg,
// slow-moving quality tilt) and, when still live, the recency-weighted
// PEAD read on the most recent print alone (earningsPead, decays to null
// a couple months after the print -- see derive.py's own comments on
// both for why they're different signals sharing one line here). Signal
// driven by the average (the more stable of the two); PEAD is shown as
// extra context, not a second thumb.
function earningsSurpriseLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  if (c.earningsSurpriseAvg === null || c.earningsSurpriseAvg === undefined) return null
  const pead =
    c.earningsPead !== null && c.earningsPead !== undefined ? `, ${fmtPct(c.earningsPead)} last print` : ''
  return {
    text: `Earn. Sur. ${fmtPct(c.earningsSurpriseAvg)} avg${pead}`,
    signal: sidedSignal(c.earningsSurpriseAvg, side),
    factor: 'earningsSurprise',
  }
}

// Same "always shown, not just when a gate/reason fires" treatment as
// meanReversionLine above -- informational only now (the entry-side
// EPS-trend gate was removed, see that removal's own comment), but the
// reading is still worth showing on every card. Reuses epsTrendValue
// (below) rather than a separate field -- see that function's own
// comment for the epsRevision0y/1y averaging it does.
function epsTrendLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  const epsTrend = epsTrendValue(c)
  if (epsTrend === null) return null
  return {
    text: `EPS est trend ${fmtPct(epsTrend)} (${epsTrend > 0 ? 'raised' : epsTrend < 0 ? 'cut' : 'flat'})`,
    signal: sidedSignal(epsTrend, side),
    factor: 'epsTrend',
  }
}

// effectiveShortPctOfFloat (defined below) prefers FINRA's fresher
// biweekly figure over yfinance's stale month-end one -- shown on every
// card with data, not just when it crosses MAX_SHORT_INTEREST, since it's
// a contrarian scoring input either way (see short_interest_rank), not
// only a risk flag on the Short side. Signal: explicit instruction -- more
// than MAX_SHORT_INTEREST of float already short is a GOOD sign for a
// Long (squeeze potential, upside risk) and a BAD one for a Short (squeeze
// risk against the position -- no longer an idea-list BLOCK, see
// MAX_SHORT_INTEREST's own comment, but still real risk on an open
// position) -- at or under that bar, short interest isn't a discriminating
// signal either way, no icon.
function shortInterestLine(c: Candidate, side: 'Long' | 'Short'): RationaleLine | null {
  const pct = effectiveShortPctOfFloat(c)
  if (pct === null || pct === undefined) return null
  const signal: Signal = pct > MAX_SHORT_INTEREST ? (side === 'Long' ? 'good' : 'bad') : null
  // shortIntRank -- the same 2-leg blended rank (pctOfFloat/changePercent
  // -- shortVolumeRatio was split out into its own standalone factor,
  // 2026-10-31, and daysToCover the same way, 2026-11-13) AssetView.tsx's
  // "Short Interest (blend)" stat and ScreenerView.tsx's own Subrank
  // show -- appended
  // alongside the raw pct-of-float figure rather than replacing it, same
  // "both numbers together" treatment as the Fwd PE line above.
  const rankSuffix = c.shortIntRank !== null && c.shortIntRank !== undefined ? ` (rank #${c.shortIntRank})` : ''
  return { text: `Short interest ${fmtPctAbs(pct)}${rankSuffix}`, signal, factor: 'shortInterest' }
}

// Builds a matcher for the industry/sector hedge preference: given the
// tickers held on the OPPOSITE side from the list being ranked (short
// positions when ranking Long ideas, long positions when ranking Short
// ideas), returns a function that, for a candidate, finds a held ticker on
// that opposite side sharing its granular industry (c.sector -- yfinance's
// "industry" field, confusingly named "sector" throughout this app's data,
// see CardFooter's own comment) or, failing that, its broad GICS-style
// sector group (getSectorGroup(c.sector), e.g. "Technology") -- an
// opposite-side position in the same industry or sector as an existing
// position is a pairs-style hedge (reduces industry/sector-level risk
// while keeping stock-specific views), which the user explicitly wants
// preferred over an unrelated idea of otherwise similar rank. Industry
// match is checked first (the more specific, more meaningful overlap);
// broad sector-group match is the fallback. Explicitly does NOT fall back
// to the AI-classified theme tags (ticker_themes.json) the way an earlier
// version did -- that zero-shot classifier is best-effort and known to
// mis-tag (see theme_classifier.py's own docstring), and it was actually
// pairing up unrelated names on a shared bad tag in practice (e.g. MAC, a
// mall REIT, "hedging" SNDK, a semiconductor/storage maker, and PARR, an
// oil refiner -- all three wrongly carrying a "consumer_retail" theme tag
// with no real business relationship to justify it).
function buildOppositeMatcher(
  oppositeTickers: string[],
  tickerSector: Record<string, string | null>
): (c: Candidate) => OppositeMatch | null {
  const byIndustry = new Map<string, string[]>()
  const bySectorGroup = new Map<string, string[]>()
  for (const t of oppositeTickers) {
    const industry = tickerSector[t]
    if (!industry) continue
    if (!byIndustry.has(industry)) byIndustry.set(industry, [])
    ;(byIndustry.get(industry) as string[]).push(t)
    const group = getSectorGroup(industry)
    if (!bySectorGroup.has(group)) bySectorGroup.set(group, [])
    ;(bySectorGroup.get(group) as string[]).push(t)
  }
  return function match(c: Candidate): OppositeMatch | null {
    if (!c.sector) return null
    if (byIndustry.has(c.sector)) {
      return { type: 'industry', value: c.sector, tickers: byIndustry.get(c.sector) as string[] }
    }
    const group = getSectorGroup(c.sector)
    if (bySectorGroup.has(group)) {
      return { type: 'sector', value: group, tickers: bySectorGroup.get(group) as string[] }
    }
    return null
  }
}

// Industry match gets the thumbs-up in rationaleLines (see there) -- the
// more specific, more meaningful overlap of the two. Broad sector-group
// match is still shown (still a real, if looser, hedge) but stays neutral.
function oppositeMatchLine(match: OppositeMatch | null): string | null {
  if (!match) return null
  const tickers = match.tickers.join(', ')
  const label = match.type === 'industry' ? 'Same industry' : 'Same sector'
  return `${label} ${tickers} - (${match.value})`
}

// The mirror-image, SAME-side check (explicit instruction): given the
// tickers already held on the SAME side as the list being ranked, finds a
// held ticker sharing the candidate's granular industry -- not a hedge,
// concentration. Doubling up on the same industry in the same direction
// stacks stock-specific risk instead of spreading it, so this gets flagged
// with a thumb-down (see rationaleLines) rather than the hedge matcher's
// thumb-up. Industry-only, deliberately no broad sector-group fallback the
// way buildOppositeMatcher has -- flagging "you also hold something else in
// Technology" would be noisy at that breadth; concentration only matters
// once it's the same specific business line.
function buildSameIndustryMatcher(
  sameSideTickers: string[],
  tickerSector: Record<string, string | null>
): (c: Candidate) => { value: string; tickers: string[] } | null {
  const byIndustry = new Map<string, string[]>()
  for (const t of sameSideTickers) {
    const industry = tickerSector[t]
    if (!industry) continue
    if (!byIndustry.has(industry)) byIndustry.set(industry, [])
    ;(byIndustry.get(industry) as string[]).push(t)
  }
  return function match(c: Candidate) {
    if (!c.sector || !byIndustry.has(c.sector)) return null
    return { value: c.sector, tickers: byIndustry.get(c.sector) as string[] }
  }
}

function concentrationLine(match: { value: string; tickers: string[] } | null): string | null {
  if (!match) return null
  const tickers = match.tickers.join(', ')
  return `Same industry ${tickers} - (${match.value})`
}

// Every line here reads straight off one field of a recommendations.json
// candidate (see recommendations.py) -- no extra computation, just turning
// numbers into a sentence. A line is omitted rather than shown as "—" when
// its underlying data source has nothing to say (e.g. no 13F match for that
// company name), so a card's rationale only ever lists real signal. Each
// line also carries a good/bad/neutral `signal` -- see the Signal type's
// own comment -- rendered as a small thumbs-up/down by ThumbIcon at each
// call site.
function rationaleLines(
  c: Candidate & {
    oppositeMatchLine?: string | null
    oppositeMatchType?: 'industry' | 'sector' | null
    concentrationLine?: string | null
  },
  side: 'Long' | 'Short'
): RationaleLine[] {
  const lines: RationaleLine[] = []
  // percentileLabel is shown in the card's own CardFooter (bottom-right)
  // instead of buried as a bullet here -- see that
  // component's own comment.

  const revenueGrowth = revenueGrowthLine(c, side)
  if (revenueGrowth) lines.push(revenueGrowth)

  const earningsGrowth = earningsGrowthLine(c, side)
  if (earningsGrowth) lines.push(earningsGrowth)

  const operatingMargin = operatingMarginLine(c)
  if (operatingMargin) lines.push(operatingMargin)

  const fwdPeExp = fwdPeExpLine(c)
  if (fwdPeExp) lines.push(fwdPeExp)

  const momentum = momentumLine(c, side)
  if (momentum) lines.push(momentum)
  const trend = trendLine(c, side)
  if (trend) lines.push(trend)
  const sectorRelStrength = sectorRelStrengthLine(c, side)
  if (sectorRelStrength) lines.push(sectorRelStrength)

  // meanReversionLine dropped from the card rationale -- Reversal Score is
  // 0%-weighted in scoring.py (backwards on both long and short books per
  // the factor-performance check, pending investigation), so showing it
  // here as if it still informed the rating would be misleading.

  const entryTiming = entryTimingLine(c, side)
  if (entryTiming) lines.push(entryTiming)

  const earningsSurprise = earningsSurpriseLine(c, side)
  if (earningsSurprise) lines.push(earningsSurprise)

  const epsTrend = epsTrendLine(c, side)
  if (epsTrend) lines.push(epsTrend)

  const shortInterest = shortInterestLine(c, side)
  if (shortInterest) lines.push(shortInterest)

  // Industry-level hedge match is an unambiguous good sign (explicit
  // instruction) regardless of side -- reducing risk in the same specific
  // business is favorable whether the new idea is a Long or a Short.
  // Broad sector-group match is looser and stays neutral (no thumb).
  if (c.oppositeMatchLine) lines.push({ text: c.oppositeMatchLine, signal: c.oppositeMatchType === 'industry' ? 'good' : null })

  const news = c.news7d
  if (news && news.total > 0) {
    lines.push({
      text: `News: ${news.bullish} bulls/${news.bearish} bears last 7d`,
      signal: news.bullish > news.bearish ? (side === 'Long' ? 'good' : 'bad') : news.bearish > news.bullish ? (side === 'Long' ? 'bad' : 'good') : null,
      factor: 'news',
    })
  } else {
    lines.push({ text: 'No news coverage in the last 7 days', signal: null })
  }

  // Insider SELLS are a notoriously noisy signal (10b5-1 pre-scheduled
  // plans, tax, diversification -- mostly routine, not conviction), so a
  // plain buys-vs-sells comparison flagged even a token 2-buy/9-sell
  // quarter as outright bad -- explicit instruction/confirmed impression:
  // that's the wrong read. Any buys at all (even a minority of the
  // period's activity) is the meaningful signal here -- an insider
  // voluntarily putting their own money in despite whatever routine
  // selling is also happening. Only flip bad/good when there's PURE
  // selling (zero buys) -- no insider stepped in to buy at all.
  const insiders = c.insiders90d
  if (insiders && insiders.buys + insiders.sells > 0) {
    lines.push({
      text: `Insiders: ${insiders.buys} buys, ${insiders.sells} sells in last 90d`,
      signal:
        insiders.buys > 0
          ? side === 'Long'
            ? 'good'
            : 'bad'
          : insiders.sells > 0
            ? side === 'Long'
              ? 'bad'
              : 'good'
            : null,
      factor: 'insiders',
    })
  }

  if (c.instChangeQoQ !== null && c.instChangeQoQ !== undefined) {
    lines.push({
      text: `Institutions ${c.instChangeQoQ >= 0 ? 'added' : 'trimmed'} ${fmtPctAbs(c.instChangeQoQ)} (13F)`,
      signal: sidedSignal(c.instChangeQoQ, side),
      factor: 'institutions',
    })
  }

  if (c.targetUpside !== null && c.targetUpside !== undefined) {
    // consensus -- Eulerpool's own analystConsensus (see consensusLabel's
    // own comment) -- kept short (explicit instruction): just the label,
    // analyst count dropped rather than spelled out ("13 analysts").
    const consensus =
      c.analystConsensus !== null && c.analystConsensus !== undefined ? consensusLabel(c.analystConsensus) : null
    lines.push({
      text: `Target upside ${fmtPct(c.targetUpside)}${consensus ? ` (${consensus})` : ''}`,
      signal: sidedSignal(c.targetUpside, side),
      factor: 'targetUpside',
    })
  }

  // data/output/simulations.json's own forecastReturn (see
  // modules/simulations.py) -- forecast price vs. current price from the
  // EPS-driven Monte Carlo simulation, a genuinely independent read from
  // everything else on this card (own multiple/industry-median multiple/
  // beta-discounted multi-year EPS projection, not this app's composite
  // score). Missing for a ticker the simulation had no data for -- same
  // "no data, no line" convention every other optional factor here
  // follows.
  if (c.forecastReturn !== null && c.forecastReturn !== undefined) {
    lines.push({
      text: `Simulation forecast ${fmtPct(c.forecastReturn)}`,
      signal: sidedSignal(c.forecastReturn, side),
      factor: 'simulationForecast',
    })
  }

  // data/output/simulations.json's own simReturn/simSharpe -- the
  // simulated-path Monte Carlo's own mean return and Modified (Israelsen)
  // Sharpe ratio (see modules/simulations.py's "SIMULATED-PATH FORMULA"
  // section), a DIFFERENT number from forecastReturn above (that one is
  // confidence-pulled toward currentPrice; this is the un-pulled
  // simulated distribution's own stats). Shown next to the forecast line
  // above rather than replacing it.
  if (c.simReturn !== null && c.simReturn !== undefined) {
    const sharpeText = c.simSharpe !== null && c.simSharpe !== undefined ? ` - Sharpe ${c.simSharpe.toFixed(1)}` : ''
    lines.push({
      text: `Sim Perf ${fmtPct(c.simReturn)}${sharpeText}`,
      signal: sidedSignal(c.simReturn, side),
      factor: 'simPerf',
    })
  }

  // data/output/target_portfolio.json's optimiser pool rank (see
  // modules/portfolio_optimizer.py) -- more useful than just knowing
  // whether the final Sharpe pass selected a ticker, because it shows
  // where the idea stood in the full long/short candidate pool before
  // covariance effects narrowed it to the target portfolio. Labeled
  // "Optimizer pool" rather than "Long/Short-pool" -- portfolio_optimizer.py's
  // own pool (rating + forecastReturn direction only) is a DIFFERENT,
  // broader population than this page's own Long/Short tabs (which
  // additionally gate on Trend/growth/mean-reversion/EPS-trend/crowded-
  // short), so this rank is NOT "position among what's shown on this
  // page" -- confirmed live: LQDA ranks #1 in the 318-ticker optimizer
  // pool while failing this page's own Long tab gates entirely.
  if (c.targetPoolSide && c.targetPoolRank && c.targetPoolSize) {
    lines.push({ text: `Optimizer pool (${c.targetPoolSide}): ${c.targetPoolRank} / ${c.targetPoolSize}`, signal: null })
  }

  return lines
}

// Small thumbs-up/down next to a rationale line -- see rationaleLines'
// own Signal-typed lines above. Deliberately tiny (13px, vs. SignalIcon's
// 17px header glyph) and inline with the text rather than the card
// header, since this is a per-factor read, not an overall
// portfolio-impact one the way SignalIcon's price-move glyph is. Renders
// nothing for a neutral/null signal -- explicit instruction: no icon
// clutter on a line that isn't actually discriminating.
function ThumbIcon({ signal }: { signal: Signal }) {
  if (signal === 'good') {
    return <ThumbsUp className="recommendation-thumb-icon recommendation-thumb-good" size={13} aria-label="Favorable" />
  }
  if (signal === 'bad') {
    return <ThumbsDown className="recommendation-thumb-icon recommendation-thumb-bad" size={13} aria-label="Unfavorable" />
  }
  return null
}

// The momentum+meanReversion adjacent-pair grouping this used to do is
// gone along with meanReversionLine itself -- every line renders as its
// own singleton group now. Kept as a pass-through (rather than inlined at
// every call site) since filterByThumbs/thumbFilterItems callers still
// expect groupRationaleLines' own return shape.
function groupRationaleLines(lines: RationaleLine[]): RationaleLine[][] {
  return lines.map((line) => [line])
}

// Single-light traffic-signal glyph -- explicit instruction, 2026-10-29:
// a green light when the card cleared every entry gate, a yellow light
// when a gate (run_up, reliable_beater, earnings, trend, ...) blocked it
// -- sitting right of the thumbs-down count in ThumbCounts below, so the
// gate status reads at a glance alongside the per-factor thumb tally.
// Lucide has no literal traffic-light icon; CircleDot (a lit dot inside a
// ring, the library's standard status-indicator glyph) is the closest
// fit. An inline SVG was tried first and its yellow state didn't render
// visibly distinct from green -- CircleDot picks up color the same way
// ThumbsUp/ThumbsDown already do correctly on this same card, via plain
// CSS color on the className, not an SVG fill attribute. `blocked`
// undefined (CloseCard's held-position cards, which aren't an entry-gate
// pass/fail at all) renders nothing, same "no clutter" rule ThumbIcon's
// own null case follows.
function SemaphoreIcon({ blocked }: { blocked: boolean }) {
  const label = blocked
    ? 'Blocked -- failed at least one entry gate (trend, run-up, earnings, reliable beater, low vol, ...), see the reasons below'
    : 'Not blocked -- cleared every entry gate'
  return (
    <CircleDot
      className={`recommendation-semaphore-icon ${blocked ? 'recommendation-semaphore-yellow' : 'recommendation-semaphore-green'}`}
      size={13}
      aria-label={label}
      title={label}
    />
  )
}

// Right-aligned tally sitting above the rationale bullets -- explicit
// instruction: a quick up/down count before scanning the individual
// factor lines below. Renders nothing when neither count is nonzero
// (same "no clutter on a non-discriminating card" reasoning ThumbIcon's
// own null case follows). `blocked` (optional) renders the gate-status
// SemaphoreIcon next to the thumbs-down count -- see that component.
function ThumbCounts({ lines, blocked }: { lines: RationaleLine[]; blocked?: boolean }) {
  const up = lines.filter((l) => l.signal === 'good').length
  const down = lines.filter((l) => l.signal === 'bad').length
  if (!up && !down) return null
  return (
    <div className="recommendation-thumb-counts">
      <span className="recommendation-thumb-count recommendation-thumb-good">
        <ThumbsUp size={13} aria-label="Favorable count" />
        {up}
      </span>
      <span className="recommendation-thumb-count recommendation-thumb-bad">
        <ThumbsDown size={13} aria-label="Unfavorable count" />
        {down}
        {blocked !== undefined && <SemaphoreIcon blocked={blocked} />}
      </span>
    </div>
  )
}

// Live price (ib_server.py's SSE stream, same as every other tab)
// with a same-shape daily-%-change badge as PeTable.jsx's Price column --
// current price vs. previousClose(dailyHistory3mo, monthlyHistory) (see
// that function for how it picks the fresher of the two history
// sources), falling back to recommendations.json's own (scoring-time)
// price if neither history source covers this ticker yet. `live` can be
// undefined (ib_server.py not running, or hasn't
// snapshotted this ticker yet) -- price/badge both degrade gracefully to
// the static price with no badge at all.
// How far today's move has to run in the position's own favor before
// PriceStat's thumbs-up shows -- a directional hit, not just "not
// adverse" (that's the warning triangle's own, much looser bar).
const FAVORABLE_MOVE_THRESHOLD = 0.05

// Shared by PriceStat (today's price/%-change badge) and SignalIcon (the
// warning-triangle/thumbs-up glyph next to the ticker) so both read off the
// exact same adverse/favorable determination rather than risking the two
// drifting apart.
function computeMoveSignal(
  c: Candidate,
  live: LiveTick | undefined,
  dailyHistory3mo: HistoryByTicker,
  monthlyHistory: HistoryByTicker,
  side: 'Long' | 'Short' | undefined,
  held: boolean | undefined
) {
  const referencePrice = previousClose(dailyHistory3mo[c.ticker], monthlyHistory[c.ticker]) ?? c.price ?? null
  const currentPrice = live?.last ?? c.price ?? null
  const changeRatio = live?.last != null && referencePrice ? live.last / referencePrice - 1 : null
  const adverse = side !== undefined && changeRatio !== null && (side === 'Long' ? changeRatio < 0 : changeRatio > 0)
  // Same FAVORABLE_MOVE_THRESHOLD magnitude as `favorable` below, mirrored
  // onto the adverse side -- explicit instruction: the warning icon turns
  // --orange (a step up from the plain --warn every adverse move already
  // gets) once today's move against the position passes 5%, not merely
  // negative-at-all for a long / positive-at-all for a short.
  const severelyAdverse =
    side !== undefined &&
    changeRatio !== null &&
    (side === 'Long' ? changeRatio < -FAVORABLE_MOVE_THRESHOLD : changeRatio > FAVORABLE_MOVE_THRESHOLD)
  const favorable =
    held &&
    side !== undefined &&
    changeRatio !== null &&
    (side === 'Long' ? changeRatio > FAVORABLE_MOVE_THRESHOLD : changeRatio < -FAVORABLE_MOVE_THRESHOLD)
  return { referencePrice, currentPrice, changeRatio, adverse, severelyAdverse, favorable }
}

// Placed right after the ticker symbol in each card's header (not inline
// with the price -- explicit instruction), sized up from the price-cell's
// own 13px so it reads at a glance next to the bolded ticker. Reuses
// computeMoveSignal so it's always in sync with PriceStat's own price/%
// badge just below.
function SignalIcon({
  c,
  live,
  dailyHistory3mo,
  monthlyHistory,
  side,
  held,
}: {
  c: Candidate
  live?: LiveTick
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  // Which direction this card actually is (Long/Short) -- not derivable
  // from `c` itself (Candidate carries no side field; direction comes from
  // which section/rating pool the card was rendered into, so every call
  // site passes it in). Drives the warning triangle: a Long card is
  // working against the position when today's move is negative, a Short
  // one when it's positive -- the exact opposite comparison.
  side?: 'Long' | 'Short'
  // Gates the thumbs-up to actual portfolio positions (CloseCard's rows,
  // always true there since To close is exclusively held positions; or a
  // RecommendationCard/RejectedCard already flagged `held`) -- a live
  // candidate idea not yet opened doesn't have a "performance" of its own
  // to celebrate yet, just a signal.
  held?: boolean
}) {
  const { adverse, severelyAdverse, favorable } = computeMoveSignal(c, live, dailyHistory3mo, monthlyHistory, side, held)
  if (adverse) {
    return (
      <AlertTriangle
        className={`recommendation-signal-icon ${severelyAdverse ? 'price-severe-warn-icon' : 'price-warn-icon'}`}
        size={17}
        aria-label="Warning"
        title={
          severelyAdverse
            ? `Moving against this ${side === 'Long' ? 'long' : 'short'} by more than ${fmtPct(FAVORABLE_MOVE_THRESHOLD)} today`
            : `Moving against this ${side === 'Long' ? 'long' : 'short'} today`
        }
      />
    )
  }
  if (favorable) {
    return (
      <ThumbsUp
        className="recommendation-signal-icon price-good-icon"
        size={17}
        aria-label="Strong move in your favor"
        title={`${side === 'Long' ? 'Up' : 'Down'} more than ${fmtPct(FAVORABLE_MOVE_THRESHOLD)} today, working in this ${side === 'Long' ? 'long' : 'short'}'s favor`}
      />
    )
  }
  return null
}

function PriceStat({
  c,
  live,
  dailyHistory3mo,
  monthlyHistory,
  hideLabel,
  side,
  held,
}: {
  c: Candidate
  live?: LiveTick
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  hideLabel?: boolean
  // Which direction this card actually is (Long/Short) -- not derivable
  // from `c` itself (Candidate carries no side field; direction comes
  // from which section/rating pool the card was rendered into, so every
  // call site passes it in). Fed straight into computeMoveSignal, same as
  // SignalIcon's own copy of this prop -- see that component for what it
  // drives.
  side?: 'Long' | 'Short'
  // See SignalIcon's own `held` doc -- passed through to computeMoveSignal
  // here for the exact same reason, so this component's %-change badge and
  // that one's icon are always reading off one shared determination.
  held?: boolean
}) {
  const { referencePrice, currentPrice, changeRatio } = computeMoveSignal(c, live, dailyHistory3mo, monthlyHistory, side, held)
  const changeClass = changeRatio === null ? '' : Math.abs(changeRatio) <= 0.005 ? 'perf-neutral' : changeRatio >= 0 ? 'perf-pos' : 'perf-neg'
  // Flags whether referencePrice above is genuinely yesterday's close, or
  // a fallback to something older -- explicit instruction, after PUMP
  // showed a positive daily move while actually down: yfinance/IB can
  // both be missing the most recent trading day's bar (confirmed live:
  // yfinance skipped an entire Monday for every ticker checked), which
  // silently turns "today vs. yesterday" into "today vs. several days
  // ago" without anything on the card saying so.
  // Today's (live) or last session's move in sd of its 3-month daily moves, shown
  // small in parentheses right after the % change -- explicit instruction, it
  // replaced the separate daily-move line at the bottom of the card. Red when
  // it blocks this side's entry (> +1σ for a Long, < -1σ for a Short).
  const move = dailyMoveOf(dailyHistory3mo[c.ticker], live, c.dailyMove, c.dailyMoveZ)
  const moveBlocks = side ? dailyMoveBlocks(move, side) : false
  const previousCloseDate = previousCloseInfo(dailyHistory3mo[c.ticker], monthlyHistory[c.ticker])?.date ?? null
  const previousCloseFresh = previousCloseDate !== null && previousCloseDate >= mostRecentCompletedTradingDay()
  // 5-session and 30-session (trading days, not calendar days -- same
  // convention fiveSessionReturn's own callers already use) close-to-close
  // return, shown as two small badges right after today's daily move --
  // explicit instruction, next to the existing daily %/sigma figures
  // rather than a separate stat block.
  const ret5 = nSessionReturn(dailyHistory3mo[c.ticker], monthlyHistory[c.ticker], 5)
  const ret30 = nSessionReturn(dailyHistory3mo[c.ticker], monthlyHistory[c.ticker], 30)
  return (
    <div className="stat">
      <span className="n num price-cell">
        <span className="price-value">{fmtPrice(currentPrice)}</span>
        {changeRatio !== null && live && (
          <span
            className={`live-price ${changeClass}`}
            title={`${fmtPrice(live.last ?? null)} ${fmtMinutesAgo(live.timestamp)} vs. yesterday's close ${fmtPrice(referencePrice)}`}
          >
            {fmtPct(changeRatio)}
          </span>
        )}
        {move && (
          <span
            className={`move-sigma${moveBlocks ? ' perf-neg' : ''}`}
            title={`${move.live ? 'Today' : 'Last session'} ${fmtPct(move.move)} = ${fmtSigma(move.z)} of this stock's daily moves over the last 3 months${
              moveBlocks && side ? ` — beyond ${side === 'Long' ? '+' : '-'}1σ, no new ${side === 'Long' ? 'long' : 'short'}` : ''
            }`}
          >
            {/* Explicit instruction, 2026-11-25: the %-move itself was only ever
                shown as text via .live-price above, which only renders when this
                ticker has an active live tick -- off-hours or outside the
                live-priced top-N, a card showed just "(+1.2σ)" with the actual
                day's % buried in this span's title tooltip. Now the % is always
                shown here too, color-coded same as .live-price, so every card
                has a visible % regardless of live-tick availability. */}
            {!live && (
              <span className={`move-period ${Math.abs(move.move) <= 0.005 ? 'perf-neutral' : move.move >= 0 ? 'perf-pos' : 'perf-neg'}`}>
                {fmtPct(move.move)}{' '}
              </span>
            )}
            ({fmtSigma(move.z)})
          </span>
        )}
        {ret5 !== null && (
          <span
            className={`move-period ${Math.abs(ret5) <= 0.005 ? 'perf-neutral' : ret5 >= 0 ? 'perf-pos' : 'perf-neg'}`}
            title="Close-to-close return over the last 5 trading sessions"
          >
            5d {fmtPct(ret5)}
          </span>
        )}
        {ret30 !== null && (
          <span
            className={`move-period ${Math.abs(ret30) <= 0.005 ? 'perf-neutral' : ret30 >= 0 ? 'perf-pos' : 'perf-neg'}`}
            title="Close-to-close return over the last 30 trading sessions"
          >
            30d {fmtPct(ret30)}
          </span>
        )}
        <Flag
          className={`recommendation-signal-icon ${previousCloseFresh ? 'price-fresh-flag' : 'price-stale-flag'}`}
          size={13}
          aria-label={previousCloseFresh ? 'Previous close is current' : 'Previous close is stale'}
          title={
            previousCloseDate === null
              ? "No previous close available at all for this ticker -- today's daily move can't be computed."
              : previousCloseFresh
                ? `Yesterday's close (${previousCloseDate}) is available -- today's daily move is computed against it.`
                : `Most recent close on file is from ${previousCloseDate}, expected ${mostRecentCompletedTradingDay()} or newer -- today's daily move may be stale, comparing against an older close than yesterday's.`
          }
        />
      </span>
      {!hideLabel && <span className="l">Price</span>}
    </div>
  )
}

// `held` (already a nonzero position in this ticker, long or short — see
// RecommendationsView's heldTickers) gets a light-blue card background
// (recommendation-card-held-portfolio) plus a small text badge, since
// color alone shouldn't be the only signal. Explicit instruction, scoped
// to the Long/Short idea-list cards specifically -- CloseCard (always
// held by construction) and RejectedCard (the blocked sections) keep the
// established dark-brown recommendation-card-held treatment; this is a
// separate class, not a recolor of that one.
// Memoized (explicit instruction, 2026-10-19, after the frontend
// performance review): the parent still re-renders every ~5s off the SSE
// throttle even though the underlying data arrays are now memo-stable
// between ticks (see heldLongTickers/heldMerged's own comments), and
// Long/Short can mount 100-150+ of these -- without memo every one of
// them would re-render on every tick regardless of whether its own props
// actually changed. Default shallow-prop comparison is enough: `c` is a
// stable reference unless its own data actually changed, and `live` only
// gets a new object when that ticker's own price tick changed.
const RecommendationCard = memo(function RecommendationCard({
  c,
  held,
  live,
  dailyHistory3mo,
  monthlyHistory,
  side,
  now,
  onOpenSizer,
}: {
  c: RankedCandidate
  held: boolean
  live?: LiveTick
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  side: 'Long' | 'Short'
  now: number
  // Explicit instruction, 2026-10-20: clicking a card opens the position-
  // sizer modal (current vs. with-this-position Expected Return/Vol/Sharpe).
  // Always the SAME function reference (RecommendationsView passes its own
  // setSizerCandidate state setter straight through, not a fresh closure per
  // render) so this new prop can't defeat this card's own memo() the way a
  // freshly-allocated inline arrow function would.
  onOpenSizer: (candidate: SizerCandidate) => void
}) {
  const lines = rationaleLines(c, side)
  const factors = useScoringFactors()
  const earningsLine = earningsReviewLine(c, held, now)
  if (earningsLine) lines.push(earningsLine)
  const earningsMomLine = earningsMomentumLine(c, side, dailyHistory3mo[c.ticker], monthlyHistory[c.ticker], now)
  if (earningsMomLine) lines.push(earningsMomLine)
  const squeezeLine = squeezeRiskLine(c, side, dailyHistory3mo[c.ticker], monthlyHistory[c.ticker])
  if (squeezeLine) lines.push(squeezeLine)
  // In the "2.5% portfolio" -- modules/backtest.py's RESTRICTED_PCT_2 cut,
  // see in25RestrictedPortfolio's own comment -- not the optimizer's
  // target_portfolio.json 30/30 picks this used to key off (explicit
  // instruction: switched to the same logic the Backtesting page uses).
  // Reuses the same decisive dark green recommendation-card-goodsign
  // already uses for a held Short-overbought/Long-oversold "good sign"
  // card. Standalone class (not compounded with -held like -goodsign is)
  // since this need not already be an open position -- see its own CSS
  // comment for why it still wins over the plain -held brown when a card
  // happens to be both.
  const inTargetPortfolio = !!c.in25Portfolio
  // c.blocked (explicit instruction, 2026-10-17, widened to every blocked
  // Strong Buy/Strong Sell -- not just the top/bottom 5% -- 2026-10-28):
  // a Strong Buy/Strong Sell (longBlockedMerged/shortBlockedMerged below)
  // that failed an opening gate, merged into Long/Short itself instead of
  // only showing in the separate Long blocked/Short blocked tab. NOT held:
  // dark grey (recommendation-card-blocked-top5), a decisive "this would
  // be a pick but isn't live" read, distinct from the plain-navy blocked
  // tab. HELD: the opposite -- explicit instruction, a position you
  // already own should look like every other held position (the same
  // light blue), not be greyed out, so the color stays
  // recommendation-card-held-portfolio instead. Either way the small
  // corner mark (recommendation-card-blocked-mark below) also shows --
  // explicit instruction, 2026-10-17: not held-only any more, every
  // blocked card gets it, grey background or not.
  const blockedNotHeld = !!c.blocked && !held
  return (
    <div
      className={`asset-card recommendation-card${held ? ' recommendation-card-held-portfolio' : ''}${blockedNotHeld ? ' recommendation-card-blocked-top5' : ''}${inTargetPortfolio ? ' recommendation-card-target-portfolio' : ''}`}
      role="button"
      tabIndex={0}
      onClick={() => onOpenSizer({ ticker: c.ticker, name: c.name, side })}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') onOpenSizer({ ticker: c.ticker, name: c.name, side })
      }}
    >
      {c.blocked && (
        <span className="recommendation-card-blocked-mark" title="Blocked for a new entry -- see the reason below">
          Blocked
        </span>
      )}
      <div className="recommendation-card-header">
        <div>
          <a
            href={`#/asset/${encodeURIComponent(c.ticker)}`}
            target="_blank"
            rel="noopener noreferrer"
            className="ticker-link recommendation-ticker"
            onClick={(e) => e.stopPropagation()}
          >
            {c.ticker}
          </a>
          <SignalIcon c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} side={side} held={held} />
          <span className="recommendation-name">{c.name}</span>
        </div>
        <div className="recommendation-badges">
          {held && <span className="recommendation-held-badge">In portfolio</span>}
          <span className={`rec-badge ${ratingClass(c.rating)}`}>{c.rating}</span>
        </div>
      </div>

      <div className="recommendation-card-stats">
        <PriceStat c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} hideLabel side={side} held={held} />
      </div>

      {c.blocked && c.blockReasons && c.blockReasons.length > 0 && (
        <ul className="recommendation-close-reasons">
          {c.blockReasons.map((r, i) => (
            <li key={i}>{r.text}</li>
          ))}
        </ul>
      )}

      <ThumbCounts lines={lines} blocked={false} />
      <ul className="recommendation-rationale">
        {groupRationaleLines(lines).map((group, i) => (
          <li key={i}>
            {group.map((line, j) => (
              <span key={j}>
                {j > 0 && ' · '}
                {line.text}
                <FactorWeightTag factors={factors} factor={line.factor} sector={c.sector} />
                <ThumbIcon signal={line.signal} />
              </span>
            ))}
          </li>
        ))}
      </ul>
      <CardFooter c={c} inTargetPortfolio={inTargetPortfolio} />
    </div>
  )
})

// Always shown as "held" (grey background) -- every row here is, by
// construction, an existing position (see the closes filter below) -- plus
// a "Close long"/"Close short" action tag and an explicit reason sentence
// ahead of the same recent-signal rationale bullets RecommendationCard
// uses, so the "why" isn't just the rating badge.
// Memoized -- same reasoning as RecommendationCard above (this is the
// default "To close" tab's own card, mounted for every held position).
const CloseCard = memo(function CloseCard({
  c,
  live,
  dailyHistory3mo,
  monthlyHistory,
  goodSign,
  badSign,
  onOpenSizer,
}: {
  c: CloseRow
  live?: LiveTick
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  goodSign?: boolean
  badSign?: boolean
  // Stable reference -- see RecommendationCard's own comment on this prop.
  onOpenSizer: (candidate: SizerCandidate) => void
}) {
  const lines = rationaleLines(c, c.closeSide)
  const factors = useScoringFactors()
  // Same "2.5% portfolio" dark-green treatment RecommendationCard applies --
  // see in25RestrictedPortfolio's own comment for the logic and
  // recommendation-card-target-portfolio's own CSS comment for why it's a
  // standalone class that outranks the plain -held brown (and, tied on
  // specificity but defined later in source, -goodsign/-badsign too: a
  // top-2.5%-and-ungated pick is a stronger, more actionable read than a
  // held position's Trend-extreme condition alone).
  const inTargetPortfolio = !!c.in25Portfolio
  return (
    <div
      className={`asset-card recommendation-card recommendation-card-held${goodSign ? ' recommendation-card-goodsign' : ''}${badSign ? ' recommendation-card-badsign' : ''}${inTargetPortfolio ? ' recommendation-card-target-portfolio' : ''}`}
      role="button"
      tabIndex={0}
      onClick={() => onOpenSizer({ ticker: c.ticker, name: c.name, side: c.closeSide })}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') onOpenSizer({ ticker: c.ticker, name: c.name, side: c.closeSide })
      }}
    >
      <div className="recommendation-card-header">
        <div>
          <a
            href={`#/asset/${encodeURIComponent(c.ticker)}`}
            target="_blank"
            rel="noopener noreferrer"
            className="ticker-link recommendation-ticker"
            onClick={(e) => e.stopPropagation()}
          >
            {c.ticker}
          </a>
          <SignalIcon c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} side={c.closeSide} held />
          <span className="recommendation-name">{c.name}</span>
        </div>
        <div className="recommendation-badges">
          <span
            className={`recommendation-action ${
              c.hasRatingReason
                ? 'recommendation-action-close'
                : c.reasons.length > 0
                  ? 'recommendation-action-review'
                  : 'recommendation-action-stay'
            }`}
          >
            {c.hasRatingReason
              ? c.closeSide === 'Long'
                ? 'Close long'
                : 'Close short'
              : c.reasons.length > 0
                ? c.closeSide === 'Long'
                  ? 'Review long'
                  : 'Review short'
                : 'Stay'}
          </span>
          <span className={`rec-badge ${ratingClass(c.rating)}`}>{c.rating || 'Unrated'}</span>
        </div>
      </div>

      <div className="recommendation-card-stats">
        <div className="stat">
          <span className="n num">{fmtShares(c.shares)}</span>
        </div>
        <PriceStat c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} hideLabel side={c.closeSide} held />
      </div>

      <ul className="recommendation-close-reasons">
        {c.reasons.map((r, i) => (
          <li key={i}>{r.text}</li>
        ))}
      </ul>

      <ThumbCounts lines={lines} />
      <ul className="recommendation-rationale">
        {groupRationaleLines(lines).map((group, i) => (
          <li key={i}>
            {group.map((line, j) => (
              <span key={j}>
                {j > 0 && ' · '}
                {line.text}
                <FactorWeightTag factors={factors} factor={line.factor} sector={c.sector} />
                <ThumbIcon signal={line.signal} />
              </span>
            ))}
          </li>
        ))}
      </ul>
      <CardFooter c={c} inTargetPortfolio={inTargetPortfolio} />
    </div>
  )
})

// A Strong Buy/Strong Sell candidate that failed one of the Long/Short
// idea-list gates -- see buildRejectionReasons. recommendation-card-blocked
// (explicit instruction: light grey, not this app's dark-mode near-black
// default surface) is its own modifier, independent of recommendation-
// card-held's --surface-2 banding -- most of these aren't held positions
// at all, just candidates that scored a top rating but didn't clear an
// opening gate, so reusing "held" styling here would be the wrong signal.
// Memoized -- same reasoning as RecommendationCard above.
const RejectedCard = memo(function RejectedCard({
  c,
  held,
  live,
  dailyHistory3mo,
  monthlyHistory,
  side,
  now,
  onOpenSizer,
}: {
  c: RejectedRow
  held: boolean
  live?: LiveTick
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  side: 'Long' | 'Short'
  now: number
  // Stable reference -- see RecommendationCard's own comment on this prop.
  onOpenSizer: (candidate: SizerCandidate) => void
}) {
  const lines = rationaleLines(c, side)
  const factors = useScoringFactors()
  const earningsLine = earningsReviewLine(c, held, now)
  if (earningsLine) lines.push(earningsLine)
  const earningsMomLine = earningsMomentumLine(c, side, dailyHistory3mo[c.ticker], monthlyHistory[c.ticker], now)
  if (earningsMomLine) lines.push(earningsMomLine)
  const squeezeLine = squeezeRiskLine(c, side, dailyHistory3mo[c.ticker], monthlyHistory[c.ticker])
  if (squeezeLine) lines.push(squeezeLine)
  return (
    <div
      className={`asset-card recommendation-card recommendation-card-blocked${held ? ' recommendation-card-held' : ''}`}
      role="button"
      tabIndex={0}
      onClick={() => onOpenSizer({ ticker: c.ticker, name: c.name, side })}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') onOpenSizer({ ticker: c.ticker, name: c.name, side })
      }}
    >
      <div className="recommendation-card-header">
        <div>
          <a
            href={`#/asset/${encodeURIComponent(c.ticker)}`}
            target="_blank"
            rel="noopener noreferrer"
            className="ticker-link recommendation-ticker"
            onClick={(e) => e.stopPropagation()}
          >
            {c.ticker}
          </a>
          <SignalIcon c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} side={side} held={held} />
          <span className="recommendation-name">{c.name}</span>
        </div>
        <div className="recommendation-badges">
          {held && <span className="recommendation-held-badge">In portfolio</span>}
          <span className={`rec-badge ${ratingClass(c.rating)}`}>{c.rating}</span>
        </div>
      </div>

      <div className="recommendation-card-stats">
        <PriceStat c={c} live={live} dailyHistory3mo={dailyHistory3mo} monthlyHistory={monthlyHistory} hideLabel side={side} held={held} />
      </div>

      <ul className="recommendation-close-reasons">
        {c.reasons.map((r, i) => (
          <li key={i}>{r.text}</li>
        ))}
      </ul>

      <ThumbCounts lines={lines} blocked={true} />
      <ul className="recommendation-rationale">
        {groupRationaleLines(lines).map((group, i) => (
          <li key={i}>
            {group.map((line, j) => (
              <span key={j}>
                {j > 0 && ' · '}
                {line.text}
                <FactorWeightTag factors={factors} factor={line.factor} sector={c.sector} />
                <ThumbIcon signal={line.signal} />
              </span>
            ))}
          </li>
        ))}
      </ul>
      <CardFooter c={c} />
    </div>
  )
})

function RecommendationSection<T>({
  title,
  titleInfo,
  subtitle,
  rows,
  renderCard,
  emptyMessage,
}: {
  title: string
  titleInfo?: ReactNode
  subtitle: string
  rows: T[]
  renderCard: (c: T) => ReactNode
  emptyMessage: string
}) {
  return (
    <section className="recommendation-section">
      <h2 className="recommendation-section-title">
        {title}
        {titleInfo}
        <span className="recommendation-section-subtitle">{subtitle}</span>
      </h2>
      {rows.length === 0 ? (
        <div className="asset-card">{emptyMessage}</div>
      ) : (
        <div className="recommendation-grid">{rows.map((c) => renderCard(c))}</div>
      )}
    </section>
  )
}

// Combines the pre-computed candidate pool in data/recommendations.json
// (see recommendations.py -- every Strong Buy/Buy/Sell/Strong Sell ticker's
// composite score, momentum, and recent news/insider/13F signals) with live
// positions/prices from ib_server.py's SSE stream (same pattern
// Positions/Sectors/Themes/News already use).
//
// Long = every Strong Buy/Buy candidate that clears the opening gates below,
// sorted best score first; Short = every Strong Sell/Sell candidate that
// clears them, sorted worst score first -- explicit instruction: no top-N
// cutoff, show everything that qualifies rather than an arbitrary top 30.
// Neither side excludes held tickers -- a current long can appear in Long, a
// current short can appear in Short. Held status (side-specific --
// heldLongTickers/heldShortTickers below) drives the "In portfolio" grey
// highlight on whichever side actually holds it.
//
// A hard momentum-direction rule (eligible() below) gates ALL THREE groups
// before ranking, per explicit instruction: never recommend buying (Long,
// or covering/closing a Short) an asset with non-positive momentum, and
// never recommend selling (Short, or closing a Long) an asset with
// non-negative momentum. A candidate with unknown momentum is excluded
// rather than assumed compliant, since the rule is absolute. Confirmed by
// an actual backtest against 2 years of daily bars (regression-momentum,
// same formula/window as production, Fama-MacBeth cross-sectional test):
// momentum is a CONTINUATION signal at every horizon tested (5 to 63
// trading days) -- high momentum predicts higher forward returns, not a
// reversal -- so the short side stays keyed off NEGATIVE momentum
// (shorting the weaker performer), the mirror of the long side, not an
// inverted "short the overextension" rule.
//
// Within each side, a non-held candidate that hedges an existing position
// on the OPPOSITE side (same industry or sector -- see the longs/shorts memos'
// own buildOppositeMatcher usage) is FLAGGED with a rationale line on its card but
// no longer re-ranked: the old HEDGE_BONUS score nudge was removed (explicit
// instruction) so the cards follow pure score (= percentile) order.
//
// The third group, To close, is a direct read of the live portfolio rather
// than a ranked idea list -- see buildCloseReasons for the full set of
// independent checks (a position can trip more than one at once): a rating
// no longer on its own side (long drifted to Hold/Sell/Strong Sell, short
// drifted to Hold/Buy/Strong Buy -- not just the fully-opposite rating,
// explicit instruction "opposite side or HOLD"), momentum alone no longer
// supporting the side even if the rating hasn't caught up yet (explicit
// instruction, "particularly if momentum is no longer supportive"), a
// still-Buy/Sell score sitting close enough to the Hold boundary that it's
// likely to cross soon (explicit instruction: score-based reasons, not
// beta -- an earlier high-beta check here turned out not to be a useful
// signal in practice), fundamentals rolling over (a long whose EPS estimate
// trend or revenue growth has turned negative, or a short whose EPS
// estimate trend has turned positive), and a short that's become crowded
// (explicit instruction: flag a position "not adequate for the portfolio
// because of too high risk or other reasons"). Position-size concentration
// used to be flagged here too; dropped per explicit instruction -- not a
// useful closing signal on its own.
// Trend (daily Money Flow Index/RSI, bounded [0, 100] -- see
// IBApp.get_momentum) is used here as a mean-reversion overbought/
// oversold read, NOT the continuation treatment scoring.py's own
// momentum_rank sweet-spot curve uses for the composite score -- these
// are two independent, deliberately different treatments of the same
// raw number (see that curve's own comment for why the composite score
// wants "healthy middle-strength" as a quality factor; this page wants
// "is this a genuinely overbought/oversold extreme worth acting on").
// Reversal score cut-offs for the card line's zone word and thumb
// (momentumZone / momentumSignal above) -- see momentumZone's comment for
// why OVERSOLD/OVERBOUGHT read inverted on this score. They gate NOTHING
// (the old Trend entry gate was removed here and in ib_server.py,
// modules/backtest.py and modules/portfolio_optimizer.py).
const MOMENTUM_OVERSOLD = 20
const MOMENTUM_NO_BUY = 35
const MOMENTUM_NO_SELL = 65
const MOMENTUM_OVERBOUGHT = 80
// Blocks a NEW entry (either side) with earnings due within
// EARNINGS_BLOCK_DAYS calendar days, OR already reported within the last
// EARNINGS_BLOCK_DAYS_BACK days -- explicit instruction after BBW (-23%
// Strong Buy) and CRWD (-13.8% Strong Sell) both turned out to be clean
// earnings-day gaps with no visible pre-earnings setup: neither the
// momentum/mean-reversion gates nor a price-run-up check (see
// earningsMomentumCheck) could have caught either one, so the only
// generalizable defense is not holding a binary event at all. Not the
// 48-business-hour review window or the 3-day "Reporting soon" window,
// both close-review/informational only. Missing earningsTimestampStart
// does NOT block (fail-open, same convention every other optional factor
// here uses).
//
// The backward leg (EARNINGS_BLOCK_DAYS_BACK) added, explicit instruction
// 2026-11-12 (CDNL: -60% the session after reporting, while the cached
// screener row -- not yet refreshed past the report -- still showed
// pre-earnings fundamentals and a Strong Buy): earningsTimestampStart is
// yfinance's NEXT scheduled report date, which only advances once the
// provider refreshes it, so right after the report actually happens but
// before that refresh, the raw timestamp just reads as a date now in the
// PAST rather than disappearing -- daysUntilEarnings' own "null if
// already past" convention was swallowing exactly that case. 5/2 days --
// explicit instruction, narrowed from the old forward-only 7 ("exclude
// all the stocks reporting during the week in object").
const EARNINGS_BLOCK_DAYS = 5
const EARNINGS_BLOCK_DAYS_BACK = 2
function daysSinceEarnings(earningsTimestampStart: number | null | undefined, now: number): number | null {
  if (earningsTimestampStart === null || earningsTimestampStart === undefined) return null
  const earningsMs = earningsTimestampStart * 1000
  if (earningsMs > now) return null
  return (now - earningsMs) / 86400000
}
function earningsBlocksEntry(earningsTimestampStart: number | null | undefined, now: number): boolean {
  const daysAway = daysUntilEarnings(earningsTimestampStart, now)
  if (daysAway !== null && daysAway <= EARNINGS_BLOCK_DAYS) return true
  const daysSince = daysSinceEarnings(earningsTimestampStart, now)
  return daysSince !== null && daysSince <= EARNINGS_BLOCK_DAYS_BACK
}
// Shared by both earningsSoon rationale lines below -- distinguishes an
// upcoming report (still fmtEarningsDate-able) from one that already
// happened but the screener row hasn't caught up to yet (CDNL's own
// shape: the cached earningsTimestampStart still reads as a past date,
// not yet advanced to the NEXT one by a provider refresh).
function earningsBlockText(earningsTimestampStart: number | null | undefined, now: number): string {
  const daysSince = daysSinceEarnings(earningsTimestampStart, now)
  if (daysSince !== null && daysSince <= EARNINGS_BLOCK_DAYS_BACK) {
    return `Reported earnings ${daysSince.toFixed(1)}d ago — within ${EARNINGS_BLOCK_DAYS_BACK} days, figures may not reflect it yet, no new entry.`
  }
  return `Reports earnings ${fmtEarningsDate(earningsTimestampStart as number)} — within ${EARNINGS_BLOCK_DAYS} days, no new entry.`
}

// Reliable-beater-into-earnings guard, short side only -- explicit
// instruction, 2026-10-29, after this week's worst Strong-Sell losers
// (VSAT, TXG, AEHR, AOSL, MRCY, PTCT among others) mostly shared a strong
// earnings-beat track record (earningsSurpriseAvg) with a report due
// soon. A binary risk gate rather than a score nudge -- earnings_surprise
// is only a 2% scoring weight, easily outweighed by a strong bearish
// signal elsewhere, which is exactly what happened this week. Long side
// has no equivalent: a reliable beater reporting soon is a reason to
// like a long, not avoid it. Missing earningsSurpriseAvg/
// earningsTimestampStart never blocks. Same rule as modules/backtest.py's
// _reliable_beater_blocks / modules/portfolio_optimizer.py's
// _reliable_beater_blocks_entry / ib_server.py's
// _rec_reliable_beater_blocks -- keep in sync.
const RELIABLE_BEATER_SURPRISE_MIN = 0.05
const RELIABLE_BEATER_WINDOW_BDAYS = 10
function reliableBeaterBlocksEntry(
  earningsSurpriseAvg: number | null | undefined,
  earningsTimestampStart: number | null | undefined,
  now: number
): boolean {
  if (typeof earningsSurpriseAvg !== 'number' || !Number.isFinite(earningsSurpriseAvg)) return false
  if (earningsSurpriseAvg <= RELIABLE_BEATER_SURPRISE_MIN) return false
  const daysAway = daysUntilEarnings(earningsTimestampStart, now)
  return daysAway !== null && daysAway <= (RELIABLE_BEATER_WINDOW_BDAYS * 7) / 5
}
// No candidate-level gate is left on either side (Trend gate and the short
// revenue-growth gate both removed) -- earningsBlocksEntry/lowVolBlocksEntry/
// dailyMoveBlocks/simReturnOkFor* are checked as their own clauses in the
// pool builders, so there's no eligibleToBuy/eligibleToSell any more.

// FINRA's biweekly-settlement pct-of-float (shortPctOfFloatFinra) is
// fresher than yfinance's shortPercentOfFloat -- the latter only ever
// reflects the month-end settlement, silently skipping FINRA's mid-month
// one (see scoring.load_short_interest_scores). Preferred here; falls back
// to shortPercentOfFloat only for a ticker FINRA doesn't report (thinly
// shorted, or delisted/renamed since).
function effectiveShortPctOfFloat(c: Candidate): number | null | undefined {
  return c.shortPctOfFloatFinra ?? c.shortPercentOfFloat
}

// MAX_SHORT_INTEREST is no longer an idea-list gate (removed: backtesting
// showed the crowded-short block was consistently counterproductive --
// every blocked-for-crowding name would have made a good short in both
// measured weeks) -- kept only as the threshold the informational
// short-interest rationale line (below) and buildCloseReasons' "short has
// become crowded since entry" flag on an already-open position still use.
// 20% -- explicit instruction (raised from 10%, which was flagging
// routine short interest as "crowded" too eagerly).
const MAX_SHORT_INTEREST = 0.2

// The hard SHORT_INTEREST_ENTRY_CAP gate (30% of float) is RETIRED --
// explicit instruction, after confirming live over 5 backtested weeks
// that names it excluded compounded +16.95%, almost double
// short_strong_sell's own +9.29% -- the gate was costing real return, not
// just avoiding squeeze risk (which is real, see VITL's -23.1% one-week
// loss, but a 30%-of-float cliff-edge was too blunt an instrument for
// it). Folded into scoring.short_interest_rank's weight instead (+2pp,
// see modules/scoring.py's own FACTOR_WEIGHTS comment) -- a very crowded
// short can still be picked, just increasingly counted against the short
// thesis as crowding rises, rather than an all-or-nothing exclusion at
// one threshold.

// Never-short-high-growth gate REMOVED, explicit instruction 2026-11-14 --
// modules/backtest.py already dropped this gate from the backtest itself
// on 2026-11-04 after testing showed the blocked population had a
// POSITIVE forward return (costing return, not protecting it -- same
// shape of finding as sim_return's removal), but left it live here at the
// time. Now removed here too, and from modules/portfolio_optimizer.py/
// ib_server.py's own copies. The warning-only "⚠ >10%" tag folded into
// revenueGrowthLine (see that function's own comment) is UNCHANGED --
// still fires on one OR both legs above SHORT_GROWTH_CEILING, just never
// blocks the entry anymore. Kept as a function (always false) so every
// call site below stays unchanged, same pattern as this file's other
// retired gates.
const SHORT_GROWTH_CEILING = 0.1
function shortGrowthBlocksEntry(_c: Candidate): boolean {
  return false
}

function to_float_or_null(v: number | null | undefined): number | null {
  return v === null || v === undefined || Number.isNaN(v) ? null : v
}

// Explicit instruction, after CZR and a batch of similar names turned up
// with suspiciously flat 1-month price action -- a stock whose trailing
// annualized volatility is under VOL_GATE_MIN_ANNUALIZED gets blocked on
// BOTH Long and Short (unlike every other gate here, which is
// side-specific): a name frozen at/near an announced acquisition price
// has nowhere left to move for either thesis to play out. Takes the raw
// value rather than a Candidate -- priceVolAnnualized lives on
// tickerScreener like earningsTimestampStart, and isn't reliably present
// on every shape of `c` this gate is checked against (see eligibleToBuy's
// own comment on earningsBlocksEntry for why that one is a separate
// clause too, not folded into eligibleToBuy/ForSell). Fail-open like
// every other data-dependent gate here: a ticker this couldn't be
// computed for (thin daily-bar coverage) is NOT treated as frozen, so
// missing data never masquerades as an acquisition cap.
const VOL_GATE_MIN_ANNUALIZED = 0.05

function lowVolBlocksEntry(priceVolAnnualized: number | null | undefined): boolean {
  const vol = to_float_or_null(priceVolAnnualized)
  return vol !== null && vol < VOL_GATE_MIN_ANNUALIZED
}

// Never short Biotechnology -- explicit instruction, 2026-12-12, after the
// backtest's ACTUAL (live-rating) model showed Healthcare shorts a
// consistent ~20pp drag vs. the rest of the short book, and the
// RECALCULATED (today's-weights) model showed Biotech specifically losing
// -11% compounded on its own short leg -- see modules/scoring.py's own
// FACTOR_WEIGHTS comment for the fuller writeup. Long side is untouched
// (Biotech stays fully scored/longable); this only blocks a NEW short.
// c.sector is the granular yfinance industry, not the broad sector group
// (see the comment above sectorRelStrengthLine's own c.sector use) --
// "Biotechnology" is the exact industry string, same as
// scoring.is_biotech_sector's own BIOTECH_SECTORS set.
function biotechBlocksEntry(sector: string | null | undefined): boolean {
  return sector === 'Biotechnology'
}

// Daily-move gate -- explicit instruction: no NEW long when today's move is
// above +1 sd of the stock's own daily returns, no NEW short below -1 sd
// (next-day reversal: a big up day tends to give some back, a big down day
// to bounce). sd = sample stdev of the daily returns over the prior ~3
// months of price_history_daily_3mo.json (explicit instruction), today
// excluded. LIVE when an IB tick from today is available (live price vs.
// the last close before today), otherwise the last completed session from
// the daily file, falling back to sorted_screen.csv's dailyMove/dailyMoveZ.
// Same rule as modules/backtest.py's _daily_move_blocks, ib_server.py's
// _rec_daily_move_blocks and portfolio_optimizer.py (file-based there).
// Fail-open: no value -> never blocks.
const DAILY_MOVE_GATE_SD = 1
// Take-profit for HELD positions -- explicit instruction: a held position
// whose move today is >= TAKE_PROFIT_SD sd IN ITS FAVOUR (up for a long,
// down for a short) is flagged in the "Take profit" section. Same
// threshold as modules/backtest.py's TAKE_PROFIT_SD, where closing at that
// day's close beat holding to day 5 (~+0.75% per closed position on the
// archived weeks).
const TAKE_PROFIT_SD = 1.5
const DAILY_MOVE_SD_DAYS = 63
const DAILY_MOVE_MIN_DAYS = 40

interface DailyMove {
  move: number
  z: number
  live: boolean
}

function dailyMoveOf(
  bars: { date: string; close: number }[] | undefined,
  live: LiveTick | undefined,
  fileMove?: number | null,
  fileZ?: number | null
): DailyMove | null {
  const fallback =
    typeof fileMove === 'number' && typeof fileZ === 'number' && Number.isFinite(fileZ) ? { move: fileMove, z: fileZ, live: false } : null
  if (!bars || bars.length < DAILY_MOVE_MIN_DAYS + 2) return fallback
  const today = new Date().toISOString().slice(0, 10)
  const liveDate = live?.timestamp?.slice(0, 10)
  const isLive = typeof live?.last === 'number' && live.last > 0 && liveDate === today
  const hist = isLive ? bars.filter((b) => b.date.slice(0, 10) < today) : bars
  const closes = hist.slice(-(DAILY_MOVE_SD_DAYS + 2)).map((b) => b.close)
  if (closes.length < DAILY_MOVE_MIN_DAYS + 2 || closes.some((c) => !(c > 0))) return fallback
  const rets = closes.slice(1).map((c, i) => c / closes[i] - 1)
  const move = isLive ? (live!.last as number) / closes[closes.length - 1] - 1 : rets[rets.length - 1]
  const prior = isLive ? rets.slice(-DAILY_MOVE_SD_DAYS) : rets.slice(0, -1).slice(-DAILY_MOVE_SD_DAYS)
  if (prior.length < DAILY_MOVE_MIN_DAYS) return fallback
  const mean = prior.reduce((a, b) => a + b, 0) / prior.length
  const sd = Math.sqrt(prior.reduce((a, r) => a + (r - mean) ** 2, 0) / (prior.length - 1))
  if (!(sd > 0)) return fallback
  return { move, z: move / sd, live: isLive }
}

function dailyMoveBlocks(m: DailyMove | null | undefined, side: 'Long' | 'Short'): boolean {
  if (!m) return false
  return side === 'Long' ? m.z > DAILY_MOVE_GATE_SD : m.z < -DAILY_MOVE_GATE_SD
}

function fmtSigma(z: number): string {
  return `${z >= 0 ? '+' : ''}${z.toFixed(1)}σ`
}

// Sim-return gate on the idea lists themselves (separate from the To close
// fundamentals check above, which flags a HELD position after the fact) --
// explicit instruction: never recommend a long whose simulation says the
// price should FALL (simReturn < 0), and never recommend a short whose
// simulation says it should RISE (simReturn > 0). simReturn is
// modules/simulations.py's risk-premium-haircut simulated-path
// price-vs-current return -- the same signal scoring.forecast_return_rank
// scores on. Replaced the old revenueGrowth >= / <= 10% gate. Same
// fail-open treatment as every other data-dependent gate here (not the
// momentum gate's fail-closed one): a candidate with no simulation entry
// isn't assumed to violate either side, so it still passes. simReturn
// lives on tickerSimPerf (from simulations.json), looked up by ticker in
// the longs/shorts pools below rather than expected on `c`.
function simReturnOkForLong(simReturn: number | null | undefined): boolean {
  return simReturn === null || simReturn === undefined || simReturn >= 0
}
// Explicit instruction, 2026-11-09: no sim-return gate on shorts -- removed
// the simReturn <= 0 block entirely. Kept as a function (always true) so
// every call site below stays unchanged.
function simReturnOkForShort(_simReturn: number | null | undefined): boolean {
  return true
}

// The live mirror of modules/backtest.py's RESTRICTED_PCT_2 (0.025) --
// "2.5% portfolio" membership: a Strong Buy/Strong Sell candidate that
// both clears the same opening gates as the Long/Short idea lists
// (dailyMoveBlocks/trendBlocks/earningsBlocksEntry/lowVolBlocksEntry/
// simReturnOkFor*, plus the short-only growth gate) AND sits in the best/
// worst 2.5% of the scored universe (scorePercentile, 0=best..100=worst,
// same units backtest.py's pct uses *100). No daily-move gate (removed,
// user request 2026-10-21) -- the live equivalent of
// backtest.py's long_strong_buy_restricted_2/short_strong_sell_restricted_2
// groups, neither of which apply the sector/theme/style portfolio-limit
// overlay either (that overlay only trims the simulated weekly return, not
// group membership -- see backtest.py's by_group construction). Drives
// in25Portfolio on the candidate object, which replaced
// targetPortfolioSide (data/output/target_portfolio.json's 30/30 optimizer
// picks) as the dark-green "decisive" card treatment -- explicit
// instruction.
const RESTRICTED_PCT_2 = 2.5
function in25RestrictedPortfolio(
  side: 'Long' | 'Short',
  rating: string | null | undefined,
  scorePercentile: number | null | undefined,
  screener:
    | {
        trend?: number | null
        trendR10?: number | null
        earningsTimestampStart?: number | null
        earningsSurpriseAvg?: number | null
        priceVolAnnualized?: number | null
        revenueGrowth?: number | null
        eulerRevGrowth1y?: number | null
        sector?: string | null
      }
    | undefined,
  dailyMove: DailyMove | null | undefined,
  simReturn: number | null | undefined,
  now: number
): boolean {
  if (scorePercentile === null || scorePercentile === undefined) return false
  if (side === 'Long') {
    if (rating !== 'Strong Buy' || scorePercentile >= RESTRICTED_PCT_2) return false
  } else {
    if (rating !== 'Strong Sell' || scorePercentile < 100 - RESTRICTED_PCT_2) return false
  }
  if (dailyMoveBlocks(dailyMove, side)) return false
  if (trendBlocks(screener?.trend, side)) return false
  if (side === 'Short' && shortRunUpBlocksEntry(screener?.trendR10)) return false
  if (side === 'Short' && reliableBeaterBlocksEntry(screener?.earningsSurpriseAvg, screener?.earningsTimestampStart, now)) return false
  if (earningsBlocksEntry(screener?.earningsTimestampStart, now)) return false
  if (lowVolBlocksEntry(screener?.priceVolAnnualized)) return false
  if (side === 'Short' && shortGrowthBlocksEntry({ revenueGrowth: screener?.revenueGrowth, eulerRevGrowth1y: screener?.eulerRevGrowth1y } as Candidate)) return false
  if (side === 'Short' && biotechBlocksEntry(screener?.sector)) return false
  if (side === 'Long' ? !simReturnOkForLong(simReturn) : !simReturnOkForShort(simReturn)) return false
  return true
}

// Short-term mean-reversion gate on the idea lists (mirrors the growth gate
// above) -- meanReversion is now IBApp's hourly Money Flow Index (see
// meanReversion (the hourly Reversal Score, its entry/close gates, its
// card display line, and MEAN_REVERSION_OVERBOUGHT/OVERSOLD themselves)
// is retired entirely -- see modules/derive.py's own retirement comment
// on reconcile_mean_reversion. Its hourly measurement now feeds
// reconcile_momentum's trend_health term directly, gated on an existing
// 20-day trend rather than surfaced as its own standalone signal.

// The entry-side EPS-estimate-trend gate (epsTrendOkForLong/ForShort) was
// removed -- backtesting showed it was consistently counterproductive on
// the short side (the largest blocked population every week, and
// consistently positive -- i.e. a bad short -- across every week/model
// measured), the same shape of finding that got crowded_short removed.
// epsTrendValue/epsTrendLine below stay as informational context on the
// card, and buildCloseReasons no longer flags an EPS-estimate reversal on held
// positions (replaced by the Trend blocker) -- only informational now.

// To close only (not an opening gate) -- explicit instruction, "review"
// tier: a held position reporting earnings within EARNINGS_BLOCK_DAYS
// (the SAME window the entry gate refuses a fresh position over -- see
// earningsBlocksEntry) is flagged for a look regardless of side, rating,
// or any other signal -- an earnings call is a binary, thesis-agnostic
// volatility event, not something the momentum/growth/mean-reversion
// story says anything about either way. Used to be its own narrower
// EARNINGS_REVIEW_HOURS (48 BUSINESS hours, ~2 business days via
// businessMillisBetween) -- a real gap, confirmed live: a held position
// reporting in 5 calendar days cleared the entry gate's own same-week
// "don't open a new position into this" bar yet sailed through days 3-5
// with no review flag at all, only picking one up in the last ~2
// business days. Matching the two windows exactly (plain calendar days,
// via daysUntilEarnings, not business hours) closes that gap: a position
// is now flagged for review for exactly as long as a fresh entry into it
// would be blocked.

// The same earnings-proximity review flag buildCloseReasons raises for a
// held position (within EARNINGS_BLOCK_DAYS calendar days), surfaced as
// a rationale line on the recommendation/blocked card too -- but ONLY when
// the name is already in the book. A binary, thesis-agnostic volatility
// event is worth seeing on the card of a position you actually hold,
// whichever way the card is pointing; on a name you don't hold it's just
// noise. No thumb (signal: null) -- it isn't a bull/bear vote.
// When a 3-day pre-earnings MSI is available (earningsMsi -- MFI over just
// the last 3 trading days of hourly bars, see modules/IBApp.py
// _money_flow_index_last_days), it's appended so the reader can see how hot
// or cold money flow is running INTO the print: a conventional overbought/
// oversold word plus the value, same [0,100] scale and ~80/~20 reference
// lines as Trend/Reversal elsewhere.
function earningsReviewLine(
  c: { earningsTimestampStart?: number | null; earningsMsi?: number | null },
  held: boolean,
  now: number,
): RationaleLine | null {
  if (!held) return null
  const daysAway = daysUntilEarnings(c.earningsTimestampStart, now)
  if (daysAway === null || daysAway > EARNINGS_BLOCK_DAYS) return null
  const emsi = c.earningsMsi
  const emsiText =
    emsi === null || emsi === undefined
      ? ''
      : ` 3-day MSI into the print is ${emsi.toFixed(0)} (${
          emsi >= MOMENTUM_OVERBOUGHT ? 'overbought' : emsi <= MOMENTUM_OVERSOLD ? 'oversold' : 'neutral'
        }).`
  return {
    text: `Reports earnings ${fmtEarningsDate(
      c.earningsTimestampStart as number,
    )} — a volatility event coming up either way, worth a look regardless of thesis.${emsiText}`,
    signal: null,
  }
}

// The FEIM check (explicit instruction, Sept 2026): FEIM was a Strong
// Sell that rallied +7.3% over its last 5 sessions with earnings 1.8 days
// out, reported, and gapped +20%+ the next day -- a squeeze on a short
// that was already fighting the tape into a binary event. The 3-day
// hourly MSI (earningsMsi above) read a bland 55 "neutral" on that exact
// setup -- a late give-back day netted out the prior run in the MFI's
// bar-to-bar flow math -- so this is a plain RAW PRICE RETURN check
// instead, not another MFI variant: cumulative close-to-close return over
// the last 5 trading sessions, compared against which way the position
// is thought to go. "Soon" is calendar days (EARNINGS_SOON_DAYS), a
// NARROWER window than the EARNINGS_BLOCK_DAYS close-review line -- this
// check and the "Reporting soon" section below both think about it on
// their own, tighter timescale.
const EARNINGS_SOON_DAYS = 3
// +/-5%: comfortably past ordinary week-to-week noise (see the whole-
// universe scan this check is based on -- most Strong Sell/Sell names
// with imminent earnings show single-digit-or-smaller 5-day moves).
const EARNINGS_ADVERSE_MOVE_PCT = 0.05

function daysUntilEarnings(earningsTimestampStart: number | null | undefined, now: number): number | null {
  if (earningsTimestampStart === null || earningsTimestampStart === undefined) return null
  const earningsMs = earningsTimestampStart * 1000
  if (earningsMs <= now) return null
  return (earningsMs - now) / 86400000
}

// Close-to-close return from `n` trading sessions ago to the latest bar,
// using IB's daily 3-month history (falling back to the monthly series
// the same way previousClose/computeMoveSignal already do elsewhere in
// this file) -- deliberately NOT the hourly file: a plain multi-day price
// change is exactly the number the MFI-based earningsMsi washes out (see
// fiveSessionReturn's own caller), so this reads the daily closes directly
// instead of re-deriving another flow indicator.
function nSessionReturn(
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined,
  n: number
): number | null {
  const series = dailyHistory3mo && dailyHistory3mo.length ? dailyHistory3mo : monthlyHistory
  if (!series || series.length < n + 1) return null
  const sorted = [...series].sort((a, b) => a.date.localeCompare(b.date))
  const last = sorted[sorted.length - 1]
  const prior = sorted[sorted.length - 1 - n]
  if (!last || !prior || !prior.close) return null
  return last.close / prior.close - 1
}

function fiveSessionReturn(
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined
): number | null {
  return nSessionReturn(dailyHistory3mo, monthlyHistory, 5)
}

// {daysAway, ret5, adverse, favorable} or null when earnings isn't within
// EARNINGS_SOON_DAYS or there's no 5-session return to compare. `adverse`
// -- the FEIM shape -- means the tape has already moved against this
// side's thesis by more than EARNINGS_ADVERSE_MOVE_PCT heading into the
// print (rallying against a Short, selling off against a Long); `favorable`
// is the mirror (already moving WITH the thesis). Shared by
// earningsMomentumLine (the card rationale line) and the "Reporting soon"
// section builder so the two can never drift out of sync on what counts.
function earningsMomentumCheck(
  c: { earningsTimestampStart?: number | null },
  side: 'Long' | 'Short',
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined,
  now: number
): { daysAway: number; ret5: number; adverse: boolean; favorable: boolean } | null {
  const daysAway = daysUntilEarnings(c.earningsTimestampStart, now)
  if (daysAway === null || daysAway > EARNINGS_SOON_DAYS) return null
  const ret5 = fiveSessionReturn(dailyHistory3mo, monthlyHistory)
  if (ret5 === null) return null
  const adverse = side === 'Short' ? ret5 > EARNINGS_ADVERSE_MOVE_PCT : ret5 < -EARNINGS_ADVERSE_MOVE_PCT
  const favorable = side === 'Short' ? ret5 < -EARNINGS_ADVERSE_MOVE_PCT : ret5 > EARNINGS_ADVERSE_MOVE_PCT
  return { daysAway, ret5, adverse, favorable }
}

// Informational only (no gate change, shown on a candidate OR a held
// position) -- see earningsMomentumCheck's own comment for what this is
// and why it's a raw-return check rather than another Trend reading.
function earningsMomentumLine(
  c: { earningsTimestampStart?: number | null },
  side: 'Long' | 'Short',
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined,
  now: number
): RationaleLine | null {
  const check = earningsMomentumCheck(c, side, dailyHistory3mo, monthlyHistory, now)
  if (!check) return null
  const { daysAway, ret5, adverse } = check
  return {
    text: `Reports earnings in ${daysAway.toFixed(1)}d — ${fmtPct(ret5)} over the last 5 sessions${
      adverse ? ', already moving against the thesis (squeeze/gap risk)' : ''
    }.`,
    signal: check.adverse ? 'bad' : check.favorable ? 'good' : null,
  }
}

// Informational warning only, Long side only (explicit instruction,
// 2026-11-13) -- "avoid buying on a short squeeze". Backtested against
// the 12 weeks since 2026-08-22 before building this: a heavily-shorted
// name that just popped hard is a materially higher-variance population
// (it caught ZVRA, URGN, BCRX, CRGY, NUTX, BFH, ALB among others) but its
// AVERAGE return wasn't negative -- when the move is real it keeps
// running, when it's pure short covering it round-trips. That's a reason
// to flag it for a second look, not to gate it outright the way
// reliable_beater (genuinely negative-EV on backtest) is gated -- see
// this file's own earningsBlocksEntry-area comments for that distinction.
// SQUEEZE_SHORT_PCT_MIN/SQUEEZE_DAYS_TO_COVER_MIN/SQUEEZE_POP_MIN mirror
// the thresholds that backtest check used (spf>=8%, dtc>=4, a >=8% pop
// over the last 5 sessions as the live, continuously-updating analog of
// the backtest's week-over-week entryTiming swing, which isn't available
// live since this page has no stored history of its own prior-week
// screener values).
const SQUEEZE_SHORT_PCT_MIN = 0.08
const SQUEEZE_DAYS_TO_COVER_MIN = 4
const SQUEEZE_POP_MIN = 0.08
function squeezeRiskLine(
  c: Candidate,
  side: 'Long' | 'Short',
  dailyHistory3mo: { date: string; close: number }[] | undefined,
  monthlyHistory: { date: string; close: number }[] | undefined
): RationaleLine | null {
  if (side !== 'Long') return null
  const spf = effectiveShortPctOfFloat(c)
  const dtc = c.shortDaysToCover
  if (spf === null || spf === undefined || spf < SQUEEZE_SHORT_PCT_MIN) return null
  if (dtc === null || dtc === undefined || dtc < SQUEEZE_DAYS_TO_COVER_MIN) return null
  const ret5 = fiveSessionReturn(dailyHistory3mo, monthlyHistory)
  if (ret5 === null || ret5 < SQUEEZE_POP_MIN) return null
  return {
    text: `Up ${fmtPct(ret5)} over the last 5 sessions with ${fmtPct(spf)} of float short and ${dtc.toFixed(1)}d to cover — this move may be short covering, not demand. Squeeze risk.`,
    signal: 'bad',
  }
}

// Fundamentals rolling over, independent of rating/momentum/score: a long
// whose analyst EPS estimates have been cut over the last 30 days
// (epsRevision0y/1y -- see IBApp._eps_revision/scoring.eps_trend_rank) or
// whose trailing revenue growth has gone negative is losing the
// fundamental support for the position even if the composite score/rating
// hasn't caught up yet; a short whose EPS estimates have been raised is
// the mirror case (estimates going up is bearish for a short thesis).
// Averages epsRevision0y/1y the same way eps_trend_rank does when both are
// present, but (unlike that rank) only uses whichever is actually present
// rather than penalizing a missing period -- this is a raw sign check, not
// a ranked score.
function epsTrendValue(c: Candidate | null | undefined): number | null {
  const rev0 = c?.epsRevision0y
  const rev1 = c?.epsRevision1y
  const has0 = rev0 !== null && rev0 !== undefined
  const has1 = rev1 !== null && rev1 !== undefined
  if (has0 && has1) return ((rev0 as number) + (rev1 as number)) / 2
  if (has0) return rev0 as number
  if (has1) return rev1 as number
  return null
}

// scoring.py's own rating_for_percentile buckets (RATING_THRESHOLDS: 0.05,
// 0.20, 0.80, 0.95) -- duplicated here as percentile points (score * 100,
// the same units scorePercentile already uses) since the frontend has no
// access to that Python constant directly. Only the Buy|Hold (20) and
// Sell|Hold (80) boundaries matter below -- those are the ones that flip a
// position into the rating-based close trigger above; Strong Buy/Strong
// Sell have much more room before their own boundary matters.
const HOLD_BOUNDARY_LONG_PCT = 20
const HOLD_BOUNDARY_SHORT_PCT = 80
// How close (in percentile points) counts as "near" a boundary -- an early
// warning before the rating itself has actually crossed, not a hard
// prediction.
const SCORE_BOUNDARY_MARGIN = 3

// Everything that can put a held position in the To close group -- a
// rating contradiction (see the existing closes logic) is the most
// decisive single reason, but explicit instruction was to also flag "too
// high risk or other reasons" even when the rating hasn't (yet) turned:
// momentum alone no longer supporting the side ("particularly if momentum
// is no longer supportive" -- the exact NVDA/MU situation surfaced earlier:
// still Strong Buy rated, but momentum had already gone flat/negative),
// oversized position concentration, a short that's become crowded since it
// was opened, or a still-Buy/Sell-rated score sitting close enough to the
// Hold boundary that it's likely to cross soon (a high-beta check used to
// sit here instead -- dropped as not a useful signal on its own; every
// other check here is either momentum- or score-based instead, per
// explicit instruction). A position can trip more than one of these at
// once -- returns every reason that applies, not just the first match, so
// the card shows the full picture rather than picking one arbitrarily.
function buildCloseReasons({ shares, c, now }: { shares: number; c: Candidate; now: number }): Reason[] {
  const reasons: Reason[] = []
  const isLong = shares > 0
  const rating = c?.rating

  // Not gated on momentum (unlike the Long/Short idea lists' eligibleToBuy/
  // eligibleToSell) -- the rating itself is the decisive signal for an
  // existing position: a held short that's drifted to Hold is done being a
  // short idea regardless of whether momentum has caught up yet. Momentum
  // is tracked as its own independent reason right below, so a position
  // whose rating flips but whose momentum still (for now) agrees shows
  // both the rating reason and, correctly, no momentum reason.
  if (rating) {
    if (isLong && !BUY_RATINGS.has(rating)) {
      reasons.push({ type: 'rating', text: `No longer Buy (${rating}) — reconsider.` })
    } else if (!isLong && !SELL_RATINGS.has(rating)) {
      reasons.push({ type: 'rating', text: `No longer Sell (${rating}) — reconsider.` })
    }
  }

  // REMOVED (explicit instruction) -- this used to flag a held Long
  // entered on a low Trend reading once Trend reached the opposite
  // extreme (>MOMENTUM_OVERBOUGHT), framed as "the reversion target was
  // hit, take-profit/reversal risk," mirrored for a held Short. That
  // framing was valid for the old MSI (which genuinely mean-reverted at
  // its own extremes) but does NOT hold for the new daily Trend Score:
  // confirmed live, forward returns rise MONOTONICALLY with the score
  // all the way to the 99th percentile, no reversal hump anywhere in the
  // range -- so ">MOMENTUM_OVERBOUGHT" is this score's single BEST
  // continuation zone, not a reversal warning, and suggesting a close
  // there would be exactly backwards. The mirror hourly check (meanReversion)
  // was removed too, later -- see this function's own further-down comment;
  // meanReversion is retired entirely now, folded into the Trend Score
  // itself as a gated trend_health term (see modules/derive.py).

  // The EPS-estimate-trend review flag ("EPS est raised/cut (trend ...) --
  // reconsider") was REMOVED here (explicit instruction): replaced by the SAME
  // Trend blocker the Long/Short idea lists show for a blocked candidate, now also
  // on held positions -- a long in the weakest Trend zone, a short in the
  // strongest. (The informational EPS trend line on the card is unchanged.)
  if (trendBlocks(c?.trend, isLong ? 'Long' : 'Short')) {
    reasons.push(
      isLong
        ? { type: 'trend', text: `Trend is ${(c.trend as number).toFixed(0)}, in the weakest ${TREND_NO_BUY}% (< ${TREND_NO_BUY}) — don't buy weak stocks.` }
        : { type: 'trend', text: `Trend is ${(c.trend as number).toFixed(0)}, in the strongest ${100 - TREND_NO_SELL}% (> ${TREND_NO_SELL}) — don't sell strong stocks.` },
    )
  }

  if (isLong && c?.revenueGrowth !== null && c?.revenueGrowth !== undefined && c.revenueGrowth < 0) {
    reasons.push({
      type: 'revenue-growth',
      text: `Rev growth has turned negative (${fmtPct(c.revenueGrowth)}) — consider closing.`,
    })
  }

  // meanReversion-based close-reason removed -- explicit instruction,
  // after confirming this rested on the same backwards premise as the
  // meanReversionOkForLong/meanReversionOkForShort entry gates already
  // removed (rho=+0.071 long / -0.106 short, both the wrong sign for
  // "overbought predicts a pullback"/"oversold predicts a bounce").
  // Flagging a held position for review off a signal that's backwards on
  // both books isn't a defensible reason to close it.

  const shortPct = c ? effectiveShortPctOfFloat(c) : null
  if (!isLong && shortPct !== null && shortPct !== undefined && shortPct > MAX_SHORT_INTEREST) {
    reasons.push({
      type: 'crowded-short',
      text: `${fmtPctAbs(shortPct)} of float is already short — this short has become crowded, squeeze risk.`,
    })
  }

  const earningsDaysAway = daysUntilEarnings(c?.earningsTimestampStart, now)
  if (earningsDaysAway !== null && earningsDaysAway <= EARNINGS_BLOCK_DAYS) {
    reasons.push({
      type: 'earnings',
      text: `Reports earnings ${fmtEarningsDate(c.earningsTimestampStart as number)} — a volatility event coming up either way, worth a look regardless of thesis.`,
    })
  }

  // Still rated Buy/Sell (not yet Hold, so the rating check above hasn't
  // fired), but close enough to the Hold boundary that conviction is
  // visibly fading -- an earlier warning than waiting for the rating
  // label itself to actually change.
  if (c && c.scorePercentile !== null && c.scorePercentile !== undefined) {
    if (isLong && rating === 'Buy' && c.scorePercentile >= HOLD_BOUNDARY_LONG_PCT - SCORE_BOUNDARY_MARGIN) {
      reasons.push({
        type: 'score-boundary',
        text: `Score is only ${(HOLD_BOUNDARY_LONG_PCT - c.scorePercentile).toFixed(1)} points above the Hold boundary — still rated Buy, but conviction is fading.`,
      })
    } else if (!isLong && rating === 'Sell' && c.scorePercentile <= HOLD_BOUNDARY_SHORT_PCT + SCORE_BOUNDARY_MARGIN) {
      reasons.push({
        type: 'score-boundary',
        text: `Score is only ${(c.scorePercentile - HOLD_BOUNDARY_SHORT_PCT).toFixed(1)} points below the Hold boundary — still rated Sell, but conviction is fading.`,
      })
    }
  }

  return reasons
}

// Why a Strong Buy/Strong Sell candidate -- the two ratings with the most
// conviction behind them -- did NOT make the Long/Short idea list, even
// though it cleared the highest ratings bar. Runs the exact same gates the
// longs/shorts pools filter on (eligibleToBuy/eligibleToSell,
// simReturnOkForLong/simReturnOkForShort,
// meanReversionOkForLong/meanReversionOkForShort) rather than a second
// copy of the thresholds, so this can never drift out of sync with what actually
// gates the pools. Long/Short have no ranking cutoff of their own (every
// qualifying candidate is shown), so a nonempty result here always means
// a real gate failure, never "just didn't rank high enough."
function buildRejectionReasons({
  c,
  tickerScreener,
  now,
  dailyMove,
  held,
}: {
  c: Candidate
  tickerScreener: ScreenerByTicker
  now: number
  dailyMove?: DailyMove | null
  // Explicit instruction, 2026-10-20: a position already held shouldn't carry
  // the daily-move gate's Blocked tag at all -- see the matching exemption in
  // the longs/shorts filters below (this just keeps the separate Long
  // blocked/Short blocked tab and longBlockedMerged merge-in from re-adding it
  // back via their own independent gate re-check).
  held?: boolean
}): Reason[] {
  const reasons: Reason[] = []
  const screenerRow = tickerScreener[c.ticker]
  const meanReversion = screenerRow?.meanReversion
  const earningsTs = screenerRow?.earningsTimestampStart ?? c.earningsTimestampStart
  const earningsSoon = earningsBlocksEntry(earningsTs, now)

  if (c.rating === 'Strong Buy') {
    if (trendBlocks(c.trend, 'Long')) {
      reasons.push({
        type: 'trend',
        text: `Trend is ${(c.trend as number).toFixed(0)}, in the weakest ${TREND_NO_BUY}% (< ${TREND_NO_BUY}) — don't buy weak stocks.`,
      })
    }
    if (!held && dailyMove && dailyMoveBlocks(dailyMove, 'Long')) {
      reasons.push({
        type: 'daily-move',
        text: `${dailyMove.live ? 'Today' : 'Last session'} ${fmtPct(dailyMove.move)} (${fmtSigma(dailyMove.z)}) — above +1σ of its 3-month daily moves, next-day pullback risk, no new long.`,
      })
    }
    if (earningsSoon) {
      reasons.push({
        type: 'earnings',
        text: earningsBlockText(earningsTs, now),
      })
    }
    if (!simReturnOkForLong(c.simReturn)) {
      reasons.push({
        type: 'sim-return',
        text: `Sim return is ${fmtPct(c.simReturn as number)} — simulation says the price should fall.`,
      })
    }
    if (lowVolBlocksEntry(c.priceVolAnnualized)) {
      reasons.push({
        type: 'low-vol',
        text: `Trailing 1-month volatility is only ${fmtPct(c.priceVolAnnualized as number)} annualized — likely frozen at an acquisition price, no room for either thesis.`,
      })
    }
    // meanReversionOkForLong gate removed -- explicit instruction, after
    // the factor-performance check found meanReversion backwards for the
    // long book (rho=+0.071, when this gate's own "overbought predicts a
    // pullback" premise requires it to be negative). Blocking a Long for
    // being "already spiked" wasn't supported by the data.
  } else if (c.rating === 'Strong Sell') {
    if (trendBlocks(c.trend, 'Short')) {
      reasons.push({
        type: 'trend',
        text: `Trend is ${(c.trend as number).toFixed(0)}, in the strongest ${100 - TREND_NO_SELL}% (> ${TREND_NO_SELL}) — don't sell strong stocks.`,
      })
    }
    if (shortRunUpBlocksEntry(c.trendR10)) {
      reasons.push({
        type: 'run-up',
        text: `Up ${fmtPct(c.trendR10 as number)} over the last 10 trading days in absolute terms — too strong to short, regardless of its cross-sectional Trend rank.`,
      })
    }
    if (reliableBeaterBlocksEntry(c.earningsSurpriseAvg, earningsTs, now)) {
      reasons.push({
        type: 'reliable-beater',
        text: `Beats earnings by ${fmtPct(c.earningsSurpriseAvg as number)} avg, reporting ${fmtEarningsDate(earningsTs as number)} — too close to a likely beat to hold a new short.`,
      })
    }
    if (!held && dailyMove && dailyMoveBlocks(dailyMove, 'Short')) {
      reasons.push({
        type: 'daily-move',
        text: `${dailyMove.live ? 'Today' : 'Last session'} ${fmtPct(dailyMove.move)} (${fmtSigma(dailyMove.z)}) — below -1σ of its 3-month daily moves, next-day bounce risk, no new short.`,
      })
    }
    if (earningsSoon) {
      reasons.push({
        type: 'earnings',
        text: earningsBlockText(earningsTs, now),
      })
    }
    if (!simReturnOkForShort(c.simReturn)) {
      reasons.push({
        type: 'sim-return',
        text: `Sim return is ${fmtPct(c.simReturn as number)} — simulation says the price should rise.`,
      })
    }
    if (lowVolBlocksEntry(c.priceVolAnnualized)) {
      reasons.push({
        type: 'low-vol',
        text: `Trailing 1-month volatility is only ${fmtPct(c.priceVolAnnualized as number)} annualized — likely frozen at an acquisition price, no room for either thesis.`,
      })
    }
    // meanReversionOkForShort gate removed too -- same backwards finding
    // (meanReversion rho=-0.106 for the short book, the wrong side of
    // zero for this gate's "oversold predicts a bounce" premise to hold).
    if (shortGrowthBlocksEntry(c)) {
      reasons.push({
        type: 'growth',
        text: `Rev growth ${fmtPct(c.revenueGrowth)} and expected ${fmtPct(c.eulerRevGrowth1y)} — both above ${fmtPct(SHORT_GROWTH_CEILING)}, too strong to short.`,
      })
    }
    if (biotechBlocksEntry(c.sector)) {
      reasons.push({
        type: 'biotech',
        text: `Biotechnology — never shorted (backtest showed Healthcare shorts a consistent drag, Biotech's own short leg losing on today's model).`,
      })
    }
    // shortInterestBlocksEntry gate removed -- explicit instruction, see
    // this file's own removal comment near effectiveShortPctOfFloat/the
    // old SHORT_INTEREST_ENTRY_CAP declaration.
  }

  return reasons
}

// Plain-English mirrors of eligibleToBuy/eligibleToSell/
// simReturnOkForLong/simReturnOkForShort/meanReversionOkForLong/
// meanReversionOkForShort (Long/Short) and buildCloseReasons (To close)
// above -- kept as their own lists (rather
// than generated from the functions) the same way PeTable.jsx's
// SCORE_FACTORS mirrors scoring.py's weights: there's no live endpoint
// serving the rule sets themselves, only the resulting candidates/reason
// strings, so these have to be kept in sync by hand whenever the
// corresponding filter/reason function changes.
const LONG_RULES = [
  { label: 'Rating', note: 'Strong Buy.' },
  // Trend (trendBlocks) removed as a gate -- explicit instruction
  // 2026-11-13, backtest showed the blocked population returned as well
  // or better than what was actually traded (see trendBlocks' own
  // comment). Still shown informationally on every card (trendLine).
  {
    label: 'Daily move',
    note: `Blocked when today's move is above +${DAILY_MOVE_GATE_SD}σ of the stock's own daily moves over the last 3 months — a big up day tends to give some back the next day. Live during the session (IB price vs. yesterday's close), otherwise the last completed session. Unknown not excluded. Exempt for a position you already hold -- this is a fresh-entry gate, not a reason to flag an existing one. Live-only (RecommendationsView.tsx/ib_server.py/portfolio_optimizer.py) -- not applied in the backtest.`,
  },
  {
    label: 'Earnings',
    note: `Blocked when earnings are due within ${EARNINGS_BLOCK_DAYS} days, or already reported within the last ${EARNINGS_BLOCK_DAYS_BACK} days (figures may not reflect it yet) — no new entry into a binary event, regardless of thesis. Unknown earnings date not excluded.`,
  },
  {
    label: 'Sim return',
    note: `Simulated-path return not negative — the simulation must not say the price should fall; unknown sim return not excluded.`,
  },
  // Reversal (meanReversionOkForLong) removed -- backwards on the long
  // book (rho=+0.071, wrong sign for this gate's own premise). Nothing
  // replaced it on the long side -- unlike Short, growth/short-interest
  // don't apply to a Long entry.
  {
    label: 'Volatility',
    note: `Blocked when trailing 1-month annualized volatility is under ${fmtPct(VOL_GATE_MIN_ANNUALIZED)} — likely frozen at an acquisition price, nowhere for either a long or short thesis to play out. Unknown volatility not excluded.`,
  },
  {
    label: 'Ranking',
    note: 'Best composite score first. A non-held candidate that hedges an existing short position (same industry/sector) gets a small score bonus.',
  },
]

const SHORT_RULES = [
  { label: 'Rating', note: 'Strong Sell.' },
  // Trend (trendBlocks) removed as a gate -- see LONG_RULES' own comment.
  {
    label: 'Daily move',
    note: `Blocked when today's move is below -${DAILY_MOVE_GATE_SD}σ of the stock's own daily moves over the last 3 months — a big down day tends to bounce the next day. Live during the session (IB price vs. yesterday's close), otherwise the last completed session. Unknown not excluded. Exempt for a position you already hold -- this is a fresh-entry gate, not a reason to flag an existing one. Live-only (RecommendationsView.tsx/ib_server.py/portfolio_optimizer.py) -- not applied in the backtest.`,
  },
  // Revenue growth (shortGrowthBlocksEntry) removed as a gate -- explicit
  // instruction 2026-11-14, after modules/backtest.py's own removal
  // (2026-11-04) found the blocked population had a POSITIVE forward
  // return. A warning-only "⚠ >10%" tag still shows on the Revenue growth
  // line for one OR both legs above SHORT_GROWTH_CEILING (see
  // revenueGrowthLine's own comment); it just never blocks the entry.
  {
    label: 'Earnings',
    note: `Blocked when earnings are due within ${EARNINGS_BLOCK_DAYS} days, or already reported within the last ${EARNINGS_BLOCK_DAYS_BACK} days (figures may not reflect it yet) — no new entry into a binary event, regardless of thesis. Unknown earnings date not excluded.`,
  },
  {
    label: 'Sim return',
    note: `Simulated-path return not positive — the simulation must not say the price should rise; unknown sim return not excluded.`,
  },
  // Reversal (meanReversionOkForShort) removed -- backwards on the short
  // book too (rho=-0.106, wrong sign for this gate's own premise).
  // Replaced below by two DIFFERENT gates, not a revival of this one.
  // Short interest (SHORT_INTEREST_ENTRY_CAP, a hard 30%-of-float cliff)
  // removed entirely -- explicit instruction, no flat threshold at all
  // now: folded into scoring.short_interest_rank as pure LINEAR,
  // continuous scoring instead (crowding counts increasingly against the
  // short thesis as it rises, no cutoff anywhere) -- see
  // modules/scoring.py's own FACTOR_WEIGHTS comment for the backtest
  // numbers that motivated dropping the cliff.
  {
    label: 'Volatility',
    note: `Blocked when trailing 1-month annualized volatility is under ${fmtPct(VOL_GATE_MIN_ANNUALIZED)} — likely frozen at an acquisition price, nowhere for either a long or short thesis to play out. Unknown volatility not excluded.`,
  },
  {
    label: 'Ranking',
    note: 'Worst composite score first. A non-held candidate that hedges an existing long position (same industry/sector) gets a small score bonus.',
  },
]

const CLOSE_RULES = [
  {
    label: 'Rating contradiction',
    note: 'Held long no longer rated Buy/Strong Buy, or held short no longer rated Sell/Strong Sell — fires regardless of the Reversal score.',
  },
  {
    label: 'Score near Hold boundary',
    note: `Still rated Buy/Sell, but the composite score is within ${SCORE_BOUNDARY_MARGIN} points of the Hold boundary — conviction fading before the rating itself flips.`,
  },
  {
    label: 'Rev growth negative',
    note: 'Long only — trailing revenue growth has turned negative.',
  },
  {
    label: 'Crowded short',
    note: `Short only — more than ${fmtPctAbs(MAX_SHORT_INTEREST)} of float is already sold short (squeeze risk).`,
  },
  {
    label: 'Earnings coming up',
    note: `Reports within ${EARNINGS_BLOCK_DAYS} days — either side, regardless of rating; an earnings call is a volatility event the rating/growth/Reversal story doesn't speak to. Same window the entry gate itself refuses a fresh position over.`,
  },
]

// Toggle popover next to a section title, same interaction pattern as
// PeTable.jsx's Score Formula toggle (click to open, click outside to
// close) -- shared by Long/Short (their selection/ranking rules) and To
// close (the reasons a held position can be flagged) below.
function RulesInfo({
  label,
  header,
  rules,
  footer,
}: {
  label: string
  header: string
  rules: { label: string; note: string }[]
  footer?: string
}) {
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  useOutsideClick(wrapRef, () => setOpen(false))

  return (
    <div className="score-formula" ref={wrapRef}>
      <button
        type="button"
        className="score-formula-toggle"
        aria-haspopup="true"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
      >
        <Info size={14} />
        <span>{label}</span>
      </button>
      {open && (
        <div className="score-formula-panel">
          <div className="score-formula-header">{header}</div>
          <ul className="score-formula-list">
            {rules.map((r) => (
              <li key={r.label}>
                <span className="score-formula-body">
                  <span className="score-formula-label">{r.label}</span>
                  <span className="score-formula-note">{r.note}</span>
                </span>
              </li>
            ))}
          </ul>
          {footer && <div className="score-formula-footer">{footer}</div>}
        </div>
      )}
    </div>
  )
}

// Position-sizer modal (explicit instruction, 2026-10-20): click any card in
// Long/Short/Portfolio/blocked to see the account's current Expected
// Return/Volatility/Sharpe, plus what those three become with a hypothetical
// quantity of this ticker added on the card's own side (long card -> added
// long shares, short card -> added short shares). Same three-stat formula
// PositionsView.tsx's own "Expected Portfolio Performance" masthead uses
// (Σ simReturn × signed $ value / NetLiquidation for the return -- see
// tickerSimReturn's own comment for why this reads simReturn and not
// tickerForecast's deterministic forecastReturn, despite the parameter
// below still being named tickerForecast; the
// $-P&L-variance decomposition portfolioVolatilityDecomposition uses for
// vol, annualized × √252; Sharpe = (return - RF) / vol) -- duplicated here
// rather than imported, this project's existing convention for logic shared
// across pages (see previousClose's own comment on this file's duplication
// convention) since PositionsView's version is entangled with that page's
// own richer PositionRow/TickerFactors shape this page has no use for.
const SIZER_RF = 0
const TRADING_DAYS_PER_YEAR = 252

interface SizerCandidate {
  ticker: string
  name?: string | null
  side: 'Long' | 'Short'
}

function fmtMoney(v: number | null): string {
  if (v === null) return '—'
  return '$' + v.toLocaleString(undefined, { maximumFractionDigits: 0 })
}

// Same "no normal-distribution shortcut" magnitude-only formatter
// PositionsView.tsx's own fmtVol uses.
function fmtVol(v: number | null): string {
  if (v === null) return '—'
  return (v * 100).toFixed(2) + '%'
}

// Live price if the SSE stream has ticked this ticker, else the most recent
// historical close (IB's own 3-month daily bars preferred, yfinance's
// monthly series as the fallback) -- same precedence previousClose/PriceStat
// already use elsewhere on this page, just without the "yesterday only"
// restriction (today's own close/live tick is exactly what a NEW position
// would actually fill at).
function sizerPrice(
  ticker: string,
  livePrices: LivePricesByTicker,
  dailyHistory3mo: HistoryByTicker,
  monthlyHistory: HistoryByTicker
): number | null {
  const live = livePrices[ticker]?.last
  if (typeof live === 'number' && live > 0) return live
  const daily = dailyHistory3mo[ticker]
  if (daily && daily.length) return daily[daily.length - 1].close
  const monthly = monthlyHistory[ticker]
  if (monthly && monthly.length) return monthly[monthly.length - 1].close
  return null
}

// Portfolio $ volatility of a hypothetical book -- the SAME "price today's
// exact share counts against each ticker's historical daily closes, then
// take the stdev of the resulting day-to-day $ change" method
// portfolioVolatilityDecomposition (PositionsView.tsx) uses, trimmed down to
// just the volDollar result (no per-position cvol/VaR breakdown -- this
// modal only shows the headline three stats). A ticker missing price
// history entirely is left out of the simulation rather than treated as
// flat, same "no data, no line" convention.
function sizerVolDollar(
  rows: { ticker: string; shares: number }[],
  dailyHistory3mo: HistoryByTicker,
  monthlyHistory: HistoryByTicker
): number | null {
  const priced: { shares: number; byDate: Map<string, number> }[] = []
  for (const r of rows) {
    if (!r.shares) continue
    const series = dailyHistory3mo[r.ticker] || monthlyHistory[r.ticker]
    if (!series || series.length < 6) continue
    priced.push({ shares: r.shares, byDate: new Map(series.map((p) => [p.date.slice(0, 10), p.close])) })
  }
  if (priced.length === 0) return null
  let commonDates = new Set(priced[0].byDate.keys())
  for (const p of priced.slice(1)) {
    commonDates = new Set([...commonDates].filter((d) => p.byDate.has(d)))
  }
  const sortedDates = [...commonDates].sort()
  if (sortedDates.length < 6) return null
  const portfolioValues = sortedDates.map((date) =>
    priced.reduce((sum, p) => sum + p.shares * (p.byDate.get(date) as number), 0)
  )
  const dPortfolio: number[] = []
  for (let i = 1; i < portfolioValues.length; i++) dPortfolio.push(portfolioValues[i] - portfolioValues[i - 1])
  if (dPortfolio.length < 5) return null
  const mean = dPortfolio.reduce((a, b) => a + b, 0) / dPortfolio.length
  const variance = dPortfolio.reduce((a, b) => a + (b - mean) ** 2, 0) / (dPortfolio.length - 1)
  return Math.sqrt(variance)
}

interface SizerStats {
  expectedReturn: number | null
  annualizedVolPct: number | null
  sharpe: number | null
  coveredValue: number
}

function sizerStats(
  rows: { ticker: string; shares: number }[],
  tickerForecast: Record<string, number | null>,
  livePrices: LivePricesByTicker,
  dailyHistory3mo: HistoryByTicker,
  monthlyHistory: HistoryByTicker,
  netLiq: number | null
): SizerStats {
  let weightedReturn = 0
  let covered = 0
  for (const r of rows) {
    if (!r.shares) continue
    const price = sizerPrice(r.ticker, livePrices, dailyHistory3mo, monthlyHistory)
    if (price === null) continue
    const value = r.shares * price // already signed: shares>=0 -> long $, <0 -> short $
    const fr = tickerForecast[r.ticker]
    if (fr === null || fr === undefined) continue
    weightedReturn += fr * value
    covered += Math.abs(value)
  }
  const expectedReturn = netLiq ? weightedReturn / netLiq : null
  const volDollar = sizerVolDollar(rows, dailyHistory3mo, monthlyHistory)
  const annualizedVolPct = volDollar !== null && netLiq ? (volDollar / netLiq) * Math.sqrt(TRADING_DAYS_PER_YEAR) : null
  const sharpe = expectedReturn !== null && annualizedVolPct ? (expectedReturn - SIZER_RF) / annualizedVolPct : null
  return { expectedReturn, annualizedVolPct, sharpe, coveredValue: covered }
}

// Compact top-of-book table for the position-sizer modal's own L2 panel
// (explicit instruction, 2026-12-06): modules/l2_depth.py's own
// aggregated depth (IB reqMktDepth, isSmartDepth=True), bids/asks already
// sorted best-first by the collector -- rendered as-is, best level on top
// for both sides. null price/size (shouldn't happen, but _safeFloat on
// the collector side can produce it) renders as '—' rather than "NaN".
function fmtL2Price(v: number | null): string {
  return v === null ? '—' : v.toFixed(2)
}
function fmtL2Size(v: number | null): string {
  return v === null ? '—' : v.toLocaleString()
}

function L2DepthPanel({ ticker, depth }: { ticker: string; depth: L2TickerDepth | undefined }) {
  if (!depth || (!depth.bids.length && !depth.asks.length)) return null
  const rows = Math.max(depth.bids.length, depth.asks.length)
  return (
    <div className="sizer-l2-panel">
      <h3 className="sizer-l2-heading">Level II depth — {ticker}</h3>
      <table className="sizer-l2-table">
        <thead>
          <tr>
            <th className="num">Bid size</th>
            <th className="num">Bid</th>
            <th className="num">Ask</th>
            <th className="num">Ask size</th>
          </tr>
        </thead>
        <tbody>
          {Array.from({ length: rows }, (_, i) => (
            <tr key={i}>
              <td className="num">{fmtL2Size(depth.bids[i]?.size ?? null)}</td>
              <td className="num sizer-l2-bid">{fmtL2Price(depth.bids[i]?.price ?? null)}</td>
              <td className="num sizer-l2-ask">{fmtL2Price(depth.asks[i]?.price ?? null)}</td>
              <td className="num">{fmtL2Size(depth.asks[i]?.size ?? null)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="sizer-l2-note">As of {new Date(depth.timestamp).toLocaleTimeString()} — SMART-aggregated, not per-exchange.</p>
    </div>
  )
}

function PositionSizerModal({
  candidate,
  onClose,
  positions,
  cashTickers,
  tickerForecast,
  livePrices,
  dailyHistory3mo,
  monthlyHistory,
  netLiq,
}: {
  candidate: SizerCandidate
  onClose: () => void
  positions: PositionsByTicker
  cashTickers: Set<string>
  tickerForecast: Record<string, number | null>
  livePrices: LivePricesByTicker
  dailyHistory3mo: HistoryByTicker
  monthlyHistory: HistoryByTicker
  netLiq: number | null
}) {
  const l2ByTicker = useL2Depth()
  const [qty, setQty] = useState('')

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const currentRows = useMemo(
    () =>
      Object.entries(positions)
        .filter(([t, p]) => !cashTickers.has(t) && (p?.shares ?? 0) !== 0)
        .map(([t, p]) => ({ ticker: t, shares: p?.shares ?? 0 })),
    [positions, cashTickers]
  )

  const current = useMemo(
    () => sizerStats(currentRows, tickerForecast, livePrices, dailyHistory3mo, monthlyHistory, netLiq),
    [currentRows, tickerForecast, livePrices, dailyHistory3mo, monthlyHistory, netLiq]
  )

  const price = sizerPrice(candidate.ticker, livePrices, dailyHistory3mo, monthlyHistory)
  const qtyNum = Number(qty)
  // Explicit fix: this used to require qtyNum > 0, so typing a NEGATIVE
  // quantity (to simulate trimming/reducing an existing position in this
  // direction, rather than adding to it) silently did nothing -- the input
  // also blocked it outright via min="0". Any nonzero quantity is valid now;
  // its sign flips what "Add long/short shares" actually does (negative =
  // reduce that side's exposure by this many shares instead of adding to
  // it), same convention IB order tickets use for a sell order.
  const hasQty = qty.trim() !== '' && Number.isFinite(qtyNum) && qtyNum !== 0
  const delta = hasQty ? (candidate.side === 'Long' ? qtyNum : -qtyNum) : 0

  const updated = useMemo(() => {
    if (!hasQty) return null
    const byTicker = new Map(currentRows.map((r) => [r.ticker, r.shares]))
    byTicker.set(candidate.ticker, (byTicker.get(candidate.ticker) ?? 0) + delta)
    const rows = [...byTicker.entries()].map(([ticker, shares]) => ({ ticker, shares }))
    return sizerStats(rows, tickerForecast, livePrices, dailyHistory3mo, monthlyHistory, netLiq)
  }, [hasQty, currentRows, candidate.ticker, delta, tickerForecast, livePrices, dailyHistory3mo, monthlyHistory, netLiq])

  const addedValue = hasQty && price !== null ? delta * price : null

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>
            {candidate.ticker} {candidate.name && <span className="modal-subtitle">{candidate.name}</span>}
          </h2>
          <button type="button" className="modal-close" onClick={onClose} aria-label="Close">
            <X size={18} />
          </button>
        </div>
        <div className="modal-body">
          <L2DepthPanel ticker={candidate.ticker} depth={l2ByTicker[candidate.ticker]} />
          {!netLiq && (
            <p className="sizer-note">
              No live account data yet (IB Gateway stream not connected) — these stats need NetLiquidation and current
              positions, so they can't be computed right now.
            </p>
          )}
          <table className="sizer-stats-table">
            <thead>
              <tr>
                <th />
                <th className="num">Current portfolio</th>
                <th className="num">With this position</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>Expected return</td>
                <td className="num">{fmtPct(current.expectedReturn)}</td>
                <td className="num">{updated ? fmtPct(updated.expectedReturn) : '—'}</td>
              </tr>
              <tr>
                <td>Volatility</td>
                <td className="num">{fmtVol(current.annualizedVolPct)}</td>
                <td className="num">{updated ? fmtVol(updated.annualizedVolPct) : '—'}</td>
              </tr>
              <tr>
                <td>Sharpe</td>
                <td className="num">{current.sharpe !== null ? current.sharpe.toFixed(2) : '—'}</td>
                <td className="num">{updated && updated.sharpe !== null ? updated.sharpe.toFixed(2) : '—'}</td>
              </tr>
            </tbody>
          </table>

          <div className="sizer-input-row">
            <label htmlFor="sizer-qty">
              {candidate.side === 'Long' ? 'Long' : 'Short'} shares of {candidate.ticker} to add (negative to reduce)
              {price !== null && <span className="sizer-price"> @ {fmtMoney(price)}</span>}
            </label>
            <input
              id="sizer-qty"
              type="number"
              inputMode="decimal"
              step="1"
              value={qty}
              onChange={(e) => setQty(e.target.value)}
              placeholder="Quantity"
              autoFocus
            />
          </div>
          {addedValue !== null && (
            <p className="sizer-added-value">
              {qtyNum > 0 ? 'Adds' : 'Reduces by'} {fmtMoney(Math.abs(addedValue))}{' '}
              {candidate.side === 'Long' ? 'long' : 'short'}
              {netLiq ? ` (${fmtPct(Math.abs(addedValue) / netLiq)} of NetLiq)` : ''}.
            </p>
          )}
          {price === null && <p className="sizer-note">No price available for {candidate.ticker} yet.</p>}
        </div>
      </div>
    </div>
  )
}

export default function RecommendationsView() {
  const [data, setData] = useState<RecommendationsData | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [positions, setPositions] = useState<PositionsByTicker>({})
  const [livePrices, setLivePrices] = useState<LivePricesByTicker>({})
  // Account snapshot (NetLiquidation) for the position-sizer modal's
  // Expected Return/Sharpe math -- same one-shot SSE snapshot as
  // positions/livePrices above (see that effect's own comment).
  const [account, setAccount] = useState<Record<string, number>>({})
  const [dailyHistory3mo, setDailyHistory3mo] = useState<HistoryByTicker>({})
  const [monthlyHistory, setMonthlyHistory] = useState<HistoryByTicker>({})
  const [tickerSector, setTickerSector] = useState<Record<string, string | null>>({})
  const [tickerScreener, setTickerScreener] = useState<ScreenerByTicker>({})
  // data/output/simulations.json's own forecastReturn (see
  // modules/simulations.py) per ticker -- a separate fetch/merge, same
  // modules/simulations.py) per ticker -- a separate fetch/merge, same
  // "own file, own state, spread into each Candidate at the same points
  // tickerScreener already is" pattern, not folded into tickerScreener
  // itself since it's a different source file with a different (much
  // narrower -- only successfully-simulated tickers) scope.
  const [tickerForecast, setTickerForecast] = useState<Record<string, number | null>>({})
  // data/output/simulations.json's own simReturn/simSharpe per ticker --
  // same fetch/merge pattern as tickerForecast above, a separate state
  // since it's a distinct pair of fields (the simulated-path Monte
  // Carlo's own mean return + Modified Sharpe, not the deterministic
  // forecastReturn tickerForecast carries).
  const [tickerSimPerf, setTickerSimPerf] = useState<Record<string, { simReturn: number | null; simSharpe: number | null }>>({})
  // Just the simReturn half of tickerSimPerf, keyed by ticker -- what the
  // position-sizer modal's Expected Return/Sharpe actually uses (explicit
  // instruction, 2026-11-24: the sizer used to read tickerForecast's
  // deterministic forecastReturn; switched to the Monte-Carlo simReturn
  // instead, to match ib_server.py's own Sharpe-improvement entry gate --
  // see that file's _tp_forecast_returns, which made the same switch).
  const tickerSimReturn = useMemo(
    () => Object.fromEntries(Object.entries(tickerSimPerf).map(([t, v]) => [t, v.simReturn])),
    [tickerSimPerf]
  )
  // data/output/target_portfolio.json's own longs/shorts membership (see
  // modules/portfolio_optimizer.py) per ticker -- same "own file, own
  // state, spread into each Candidate at the same points tickerForecast
  // already is" pattern as that state.
  const [tickerTargetSide, setTickerTargetSide] = useState<Record<string, 'Long' | 'Short'>>({})
  const [tickerTargetPool, setTickerTargetPool] = useState<Record<string, { side: 'Long' | 'Short'; rank: number; size: number }>>({})
  // Display-only filters, applied at render time to every section below
  // (Long, Short, both "blocked" lists, To close) via filterBySymbol/
  // filterBySector -- doesn't touch longs/shorts/rejectedStrong*/closes
  // themselves, so ranking, gates, and severity ordering are computed
  // exactly the same whether or not a filter is active; this just
  // narrows what's *shown*. selectedSectorGroups drives the same
  // SectorFilter component Screener uses (explicit instruction: one
  // shared component, not two separate implementations).
  const [symbolFilter, setSymbolFilter] = useState('')
  const [selectedSectorGroups, setSelectedSectorGroups] = useState<Set<string>>(new Set())
  // Thumb-factor filter -- explicit instruction: "a way to make filters
  // based on thumb factors... only see thumbs up in Trend, or thumbs down
  // in Revenue growth," next to the sector dropdown. Each entry is
  // `${RationaleFactor}:${'good'|'bad'}` (see THUMB_FACTORS). Applied
  // ONLY to Long/Short below (filterByThumbs), not the Portfolio/blocked
  // sections -- explicit instruction scoped this to "in long and short."
  // Selecting more than one chip is AND, not OR (same as
  // selectedSectorGroups/symbolFilter combining with each other): a row
  // must match every selected chip to stay visible.
  const [selectedThumbFilters, setSelectedThumbFilters] = useState<Set<string>>(new Set())
  // Which of the five sections below is actually mounted -- see
  // SECTION_TABS below. Only the active one's RecommendationSection (and
  // its full card grid) is rendered at all; the other four are skipped
  // entirely rather than just hidden with CSS, so switching sections
  // actually shrinks the mounted DOM instead of all five sections' cards
  // (Long/Short/both blocked pools/To close, each potentially 50-150+
  // cards) sitting in the tree simultaneously -- confirmed slow to mount
  // as one long page. The five lists themselves (longs/shorts/closes/
  // rejectedStrongBuy/rejectedStrongSell) are still all computed
  // regardless of which tab is active, since the stat-row/tab-bar counts
  // below need every count up front -- this only cuts the per-card
  // render/mount cost, not the list-building one.
  const [activeSection, setActiveSection] = useState<'toClose' | 'long' | 'short' | 'longBlocked' | 'shortBlocked' | 'industry'>(
    'toClose'
  )
  // Position-sizer modal state -- see PositionSizerModal's own comment.
  // null = closed. Passed down to every card as the STABLE setSizerCandidate
  // reference itself (never a fresh per-render closure), so adding this
  // doesn't defeat RecommendationCard/CloseCard/RejectedCard's own memo().
  const [sizerCandidate, setSizerCandidate] = useState<SizerCandidate | null>(null)
  // Explicit instruction: this page must stay fully STATIC while mounted --
  // no re-render from the clock or the live price stream while the user is
  // sitting on it, only a fresh read the next time the page itself mounts
  // (tab away and back). So, unlike every other ticking-clock consumer in
  // this app (PeTable.jsx/Asset.jsx's earningsUrgencyClass, which DO want
  // the live instant), `now` here is captured ONCE at mount, not
  // useNowTick()'s usual re-rendering interval.
  const [now] = useState(() => Date.now())
  // Live daily-move z per candidate. Explicit instruction (2026-10-20): this
  // page no longer ticks at all -- livePrices is now a ONE-SHOT snapshot
  // (seeded once from the first SSE message, then frozen; see the
  // EventSource effect below), not a value that updates several times a
  // second the way it used to, so depending on it directly (rather than the
  // old livePricesRef+`now`-gated indirection, which existed only to avoid
  // recomputing this on every SSE message) is correct again: it only
  // changes once, so this recomputes once after that snapshot arrives and
  // then stays put. The ref indirection, left in place after `now` was
  // frozen at mount, silently broke this -- it made the memo compute
  // exactly once, before the snapshot had even arrived, and then never
  // again.
  const moveByTicker: Record<string, DailyMove | null> = useMemo(() => {
    const out: Record<string, DailyMove | null> = {}
    for (const c of data?.candidates ?? []) {
      const sc = tickerScreener[c.ticker]
      out[c.ticker] = dailyMoveOf(dailyHistory3mo[c.ticker], livePrices[c.ticker], sc?.dailyMove, sc?.dailyMoveZ)
    }
    return out
  }, [data, dailyHistory3mo, tickerScreener, livePrices])

  useEffect(() => {
    // Explicit instruction: this page is STATIC while mounted -- no
    // re-renders from the live price stream while the user is sitting on
    // it, only a single snapshot taken at mount time. One EventSource
    // message (the FIRST) seeds livePrices/positions once; every message
    // after that is dropped on the floor rather than calling setState, so
    // the page never repaints itself out from under the user. Navigating
    // away and back remounts this effect and takes a fresh snapshot.
    let seeded = false
    const source = new EventSource(IB_STREAM_URL)
    source.onmessage = (e) => {
      if (seeded) return
      seeded = true
      const { prices, positions: pos, account: acc } = JSON.parse(e.data)
      setLivePrices(prices || {})
      setPositions(pos || {})
      setAccount(acc || {})
      source.close()
    }
    source.onerror = () => {}
    return () => source.close()
  }, [])

  useEffect(() => {
    let cancelled = false
    fetch('/recommendations.json')
      .then((r) => {
        if (!r.ok) throw new Error(`${r.status} ${r.statusText}`)
        return r.json()
      })
      .then((d) => {
        if (!cancelled) setData(d)
      })
      .catch((e) => {
        if (!cancelled) setError(e.message)
      })
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    fetch('/price_history_daily_3mo.json')
      .then((r) => (r.ok ? r.json() : {}))
      .then(setDailyHistory3mo)
      .catch(() => {})
    fetch('/price_history.json')
      .then((r) => (r.ok ? r.json() : {}))
      .then(setMonthlyHistory)
      .catch(() => {})
  }, [])

  // tickerSector/tickerScreener cover the WHOLE universe (sorted_screen.csv,
  // not just recommendations.json's RATED_FOR_EXTRAS candidates) -- a held
  // position rated Hold has no entry in recommendations.json at all (Form4/
  // 13F/social-sentiment downloads are scoped to RATED_FOR_EXTRAS too, so
  // it wouldn't have that signal data even if it did), but still needs its
  // sector (for the opposite-side hedge matcher below) and its rating/
  // score/momentum (for the closes fallback below -- see that memo) to be
  // visible somewhere.
  useEffect(() => {
    fetch('/sorted_screen.csv')
      .then((r) => (r.ok ? r.text() : ''))
      .then((text) => {
        const parsedRows = parseCSV(text)
        // Same 3-leg blended short-interest rank ScreenerView.tsx's own
        // Subrank / AssetView.tsx's "Short Interest (blend)" stat show --
        // see screenerFactors.computeShortInterestRanks' own docstring.
        // Computed once here over the full universe, not per-card.
        const shortIntRanks = computeShortInterestRanks(parsedRows)
        // sorted_screen.csv's own `rating` column comes from a row's
        // INDEX in this file's order (main.py's write_sorted_screen_csv:
        // rating_for_percentile(i / n), scored rows first in ascending-
        // score order, unranked/NA rows appended after) -- NOT from the
        // `score` column's own value. score is a weighted average of ~19
        // independent-ish factor percentile ranks, so its distribution
        // clusters tightly around the middle rather than being uniform;
        // `score * 100` (the original version of this) silently
        // mislabeled that clustered value as a percentile -- confirmed
        // wrong in practice: SSRM, genuinely Buy-rated (true rank
        // percentile 14.9, correctly inside the 5-20 Buy band), was
        // showing scorePercentile 46.9 under the old formula, nowhere
        // near that band. Recomputed here the same way
        // recommendations.py now does for its own candidates.
        const scoredCount = parsedRows.filter((row: any) => row.score).length
        const sectors: Record<string, string | null> = {}
        const screener: ScreenerByTicker = {}
        let scoredIndex = 0
        for (const row of parsedRows) {
          sectors[row.ticker] = row.sector || null
          const hasScore = Boolean(row.score)
          const score = hasScore ? Number(row.score) : null
          const scorePercentile = hasScore && scoredCount ? Math.round((scoredIndex / scoredCount) * 1000) / 10 : null
          if (hasScore) scoredIndex++
          screener[row.ticker] = {
            ticker: row.ticker,
            name: row.name || null,
            rating: row.rating || null,
            score,
            scorePercentile,
            momentum: row.momentum ? Number(row.momentum) : null,
            sector: row.sector || null,
            price: row.price ? Number(row.price) : null,
            beta: row.beta ? Number(row.beta) : null,
            shortPercentOfFloat: row.shortPercentOfFloat ? Number(row.shortPercentOfFloat) : null,
            // Same FINRA-or-recomputed current pct-of-float sorted_screen.csv
            // now carries (see main.SCREEN_ONLY_FIELDNAMES) -- effectiveShortPctOfFloat
            // prefers it, so an audit/held row sourced only from this screener
            // map no longer falls back to yfinance's stale shortPercentOfFloat
            // (which reads 32.7% for a recent IPO like NAVN vs. the real ~6.8%).
            shortPctOfFloatFinra: row.shortPctOfFloatFinra ? Number(row.shortPctOfFloatFinra) : null,
            shortDaysToCover: row.shortDaysToCover ? Number(row.shortDaysToCover) : null,
            revenueGrowth: row.revenueGrowth ? Number(row.revenueGrowth) : null,
            eulerRevGrowth1y: row.eulerRevGrowth1y ? Number(row.eulerRevGrowth1y) : null,
            earningsGrowth: row.earningsGrowth ? Number(row.earningsGrowth) : null,
            earningsGrowthSource: row.earningsGrowthSource || null,
            estimateGrowth1y: row.estimateGrowth1y ? Number(row.estimateGrowth1y) : null,
            fwdEps0y: row.fwdEps0y ? Number(row.fwdEps0y) : null,
            fwdEps1y: row.fwdEps1y ? Number(row.fwdEps1y) : null,
            operatingMargins: row.operatingMargins ? Number(row.operatingMargins) : null,
            epsVolatility: row.epsVolatility ? Number(row.epsVolatility) : null,
            heldPercentInsiders: row.heldPercentInsiders ? Number(row.heldPercentInsiders) : null,
            forwardPE: row.forwardPE ? Number(row.forwardPE) : null,
            forwardEps: row.forwardEps ? Number(row.forwardEps) : null,
            earningsBasis: row.earningsBasis || null,
            shortIntRank: shortIntRanks.get(row.ticker) ?? null,
            analystConsensus: row.analystConsensus ? Number(row.analystConsensus) : null,
            epsRevision0y: row.epsRevision0y ? Number(row.epsRevision0y) : null,
            epsRevision1y: row.epsRevision1y ? Number(row.epsRevision1y) : null,
            meanReversion: row.meanReversion ? Number(row.meanReversion) : null,
            entryTiming: row.entryTiming ? Number(row.entryTiming) : null,
            earningsSurpriseAvg: row.earningsSurpriseAvg ? Number(row.earningsSurpriseAvg) : null,
            earningsPead: row.earningsPead ? Number(row.earningsPead) : null,
            earningsMsi: row.earningsMsi ? Number(row.earningsMsi) : null,
            earningsTimestampStart: row.earningsTimestampStart ? Number(row.earningsTimestampStart) : null,
            priceVolAnnualized: row.priceVolAnnualized ? Number(row.priceVolAnnualized) : null,
            dailyMove: row.dailyMove ? Number(row.dailyMove) : null,
            dailyMoveZ: row.dailyMoveZ ? Number(row.dailyMoveZ) : null,
            trend: row.trend !== undefined && row.trend !== '' ? Number(row.trend) : null,
            trendR10: row.trendR10 !== undefined && row.trendR10 !== '' ? Number(row.trendR10) : null,
            sectorRelStrength:
              row.sectorRelStrength !== undefined && row.sectorRelStrength !== '' ? Number(row.sectorRelStrength) : null,
          }
        }
        setTickerSector(sectors)
        setTickerScreener(screener)
      })
      .catch(() => {})
    // data/output/simulations.json -- an array (not the {ticker: ...}
    // shape sorted_screen.csv's own per-ticker sources use), one entry
    // per attempted ticker, either a full simulate_ticker() result or
    // just {ticker, error} when required input data was missing (see
    // modules/simulations.py) -- those are skipped here, same "no data,
    // no line" convention rationaleLines' other optional factors follow.
    fetch('/simulations.json')
      .then((r) => (r.ok ? r.json() : []))
      .then(
        (
          rows: {
            ticker: string
            error?: string
            forecastReturn?: number | null
            simReturn?: number | null
            simSharpe?: number | null
          }[]
        ) => {
          const forecast: Record<string, number | null> = {}
          const simPerf: Record<string, { simReturn: number | null; simSharpe: number | null }> = {}
          for (const row of rows) {
            if (row.error) continue
            forecast[row.ticker] = row.forecastReturn ?? null
            simPerf[row.ticker] = { simReturn: row.simReturn ?? null, simSharpe: row.simSharpe ?? null }
          }
          setTickerForecast(forecast)
          setTickerSimPerf(simPerf)
        }
      )
      .catch(() => {})
    // data/output/target_portfolio.json (see modules/portfolio_optimizer.py)
    // -- {longs, shorts, longPool, shortPool, stats, generatedAt}. The
    // selected longs/shorts still feed targetPortfolioSide for any future
    // selected-only UI, while longPool/shortPool power the card's pool-rank
    // line for every optimizer-eligible candidate.
    fetch('/target_portfolio.json')
      .then((r) => (r.ok ? r.json() : null))
      .then((portfolio: {
        longs?: { ticker: string }[]
        shorts?: { ticker: string }[]
        longPool?: { ticker: string; poolRank?: number; poolSize?: number }[]
        shortPool?: { ticker: string; poolRank?: number; poolSize?: number }[]
      } | null) => {
        if (!portfolio) return
        const side: Record<string, 'Long' | 'Short'> = {}
        for (const c of portfolio.longs || []) side[c.ticker] = 'Long'
        for (const c of portfolio.shorts || []) side[c.ticker] = 'Short'
        setTickerTargetSide(side)
        const pool: Record<string, { side: 'Long' | 'Short'; rank: number; size: number }> = {}
        for (const c of portfolio.longPool || []) {
          if (c.poolRank && c.poolSize) pool[c.ticker] = { side: 'Long', rank: c.poolRank, size: c.poolSize }
        }
        for (const c of portfolio.shortPool || []) {
          if (c.poolRank && c.poolSize) pool[c.ticker] = { side: 'Short', rank: c.poolRank, size: c.poolSize }
        }
        setTickerTargetPool(pool)
      })
      .catch(() => {})
  }, [])

  // Side-specific -- a short position must never count as "held" toward the
  // Long section (and vice versa): a ticker that's both a held short AND
  // Buy-rated is a contradiction the To close group flags below, not a
  // reason to highlight it as "In portfolio" on the Long grid. heldCount
  // (all nonzero positions, either side) is only for the masthead's stat.
  // Cash-equivalent lines (data/cash.json -- IB01, SGOV, ...) are held but
  // aren't directional equity bets -- keep them out of the held-long/short
  // sets so they don't drive hedge matching, concentration, or a "To
  // close" suggestion (see nonEquityHoldings).
  const cashTickers = useCashEquivalents()
  // For PositionSizerModal's Expected Return/Sharpe denominator -- same
  // one-shot `account` snapshot the SSE effect above seeds alongside
  // positions/livePrices.
  const netLiq = account.NetLiquidation ?? null
  // Explicit instruction (2026-10-20): this page no longer ticks at all --
  // `positions` itself is now a ONE-SHOT snapshot (seeded once from the first
  // SSE message, then frozen; see the EventSource effect above), not a value
  // that updates several times a second the way it used to, so the old
  // positionsRef+`now`-gated indirection (reading through a ref and only
  // recomputing on the since-removed minute tick, to avoid re-running this
  // over ~1,900 candidates on every SSE message) no longer serves any
  // purpose -- worse, with `now` now frozen at mount, that gate meant this
  // memo computed exactly ONCE, using whatever `positions` held at the very
  // first render (still {} -- the SSE snapshot hadn't arrived yet), and then
  // NEVER recomputed again, so `held` was permanently false and the
  // in-portfolio card color never showed. Depending on `positions` directly
  // is correct again now: it only changes once (that single seeded
  // snapshot), so this recomputes once after it arrives and then stays put,
  // matching the page's own static-while-mounted behavior.
  const heldLongTickers = useMemo(
    () =>
      new Set(
        Object.entries(positions)
          .filter(([t, p]) => (p?.shares ?? 0) > 0 && !cashTickers.has(t))
          .map(([t]) => t)
      ),
    [positions, cashTickers]
  )
  const heldShortTickers = useMemo(
    () =>
      new Set(
        Object.entries(positions)
          .filter(([t, p]) => (p?.shares ?? 0) < 0 && !cashTickers.has(t))
          .map(([t]) => t)
      ),
    [positions, cashTickers]
  )
  const heldCount = useMemo(
    () => Object.entries(positions).filter(([t, p]) => p?.shares && !cashTickers.has(t)).length,
    [positions, cashTickers]
  )

  // A non-held candidate that hedges an existing OPPOSITE-side position
  // (same industry or sector -- see buildOppositeMatcher) used to get a
  // HEDGE_BONUS (0.05) score nudge that pulled it up the list. REMOVED
  // (explicit instruction): the Long/Short cards are now in pure score
  // (= percentile) order. The hedge rationale line on the card is unchanged, so
  // an idea that offsets a held position is still flagged, just not re-ranked.

  const longs: RankedCandidate[] = useMemo(() => {
    if (!data) return []
    const matcher = buildOppositeMatcher([...heldShortTickers], tickerSector)
    const concentrationMatcher = buildSameIndustryMatcher([...heldLongTickers], tickerSector)
    const pool = data.candidates
      .filter(
        (c) =>
          STRONG_BUY_RATINGS.has(c.rating as string) &&
          // Explicit instruction, 2026-10-20: a position already held shouldn't
          // be blocked by the daily-move gate -- that gate exists to stop a
          // FRESH entry chasing a big recent move, which doesn't apply to a
          // position you already own. Concrete case: AMG, held, showing
          // Blocked purely off today's live move vs its 3-month daily moves.
          (heldLongTickers.has(c.ticker) || !dailyMoveBlocks(moveByTicker[c.ticker], 'Long')) &&
          !trendBlocks(tickerScreener[c.ticker]?.trend, 'Long') &&
          !earningsBlocksEntry(tickerScreener[c.ticker]?.earningsTimestampStart, now) &&
          !lowVolBlocksEntry(tickerScreener[c.ticker]?.priceVolAnnualized) &&
          simReturnOkForLong(tickerSimPerf[c.ticker]?.simReturn)
        // meanReversionOkForLong gate removed here too -- see its own
        // removal comment in buildRejectReasons above.
      )
      .map((c) => {
        const held = heldLongTickers.has(c.ticker)
        const match = held ? null : matcher(c)
        const concMatch = held ? null : concentrationMatcher(c)
        const sortScore = c.score ?? 1
        const targetPool = tickerTargetPool[c.ticker]
        return {
          ...c,
          meanReversion: tickerScreener[c.ticker]?.meanReversion,
          entryTiming: tickerScreener[c.ticker]?.entryTiming,
          earningsSurpriseAvg: tickerScreener[c.ticker]?.earningsSurpriseAvg,
          earningsPead: tickerScreener[c.ticker]?.earningsPead,
          earningsMsi: tickerScreener[c.ticker]?.earningsMsi,
          earningsTimestampStart: tickerScreener[c.ticker]?.earningsTimestampStart,
          epsRevision0y: tickerScreener[c.ticker]?.epsRevision0y,
          epsRevision1y: tickerScreener[c.ticker]?.epsRevision1y,
          revenueGrowth: tickerScreener[c.ticker]?.revenueGrowth,
          earningsGrowth: tickerScreener[c.ticker]?.earningsGrowth,
          earningsGrowthSource: tickerScreener[c.ticker]?.earningsGrowthSource,
          estimateGrowth1y: tickerScreener[c.ticker]?.estimateGrowth1y,
          fwdEps0y: tickerScreener[c.ticker]?.fwdEps0y,
          fwdEps1y: tickerScreener[c.ticker]?.fwdEps1y,
          operatingMargins: tickerScreener[c.ticker]?.operatingMargins,
          epsVolatility: tickerScreener[c.ticker]?.epsVolatility,
          trend: tickerScreener[c.ticker]?.trend,
          trendR10: tickerScreener[c.ticker]?.trendR10,
          sectorRelStrength: tickerScreener[c.ticker]?.sectorRelStrength,
          eulerRevGrowth1y: tickerScreener[c.ticker]?.eulerRevGrowth1y,
          heldPercentInsiders: tickerScreener[c.ticker]?.heldPercentInsiders,
          forwardPE: tickerScreener[c.ticker]?.forwardPE,
          forwardEps: tickerScreener[c.ticker]?.forwardEps,
          earningsBasis: tickerScreener[c.ticker]?.earningsBasis,
          shortIntRank: tickerScreener[c.ticker]?.shortIntRank,
          shortDaysToCover: tickerScreener[c.ticker]?.shortDaysToCover,
          analystConsensus: tickerScreener[c.ticker]?.analystConsensus,
          forecastReturn: tickerForecast[c.ticker] ?? null,
          simReturn: tickerSimPerf[c.ticker]?.simReturn ?? null,
          simSharpe: tickerSimPerf[c.ticker]?.simSharpe ?? null,
          targetPortfolioSide: tickerTargetSide[c.ticker] ?? null,
          in25Portfolio: in25RestrictedPortfolio(
            'Long',
            c.rating,
            c.scorePercentile,
            tickerScreener[c.ticker],
            moveByTicker[c.ticker],
            tickerSimPerf[c.ticker]?.simReturn,
            now
          ),
          targetPoolSide: targetPool?.side ?? null,
          targetPoolRank: targetPool?.rank ?? null,
          targetPoolSize: targetPool?.size ?? null,
          oppositeMatchLine: oppositeMatchLine(match),
          oppositeMatchType: match?.type ?? null,
          concentrationLine: concentrationLine(concMatch),
          _sortScore: sortScore,
        }
      })
    return pool.sort((a, b) => a._sortScore - b._sortScore)
  }, [data, heldShortTickers, heldLongTickers, tickerSector, tickerScreener, tickerForecast, tickerSimPerf, tickerTargetSide, tickerTargetPool, now, moveByTicker])

  const shorts: RankedCandidate[] = useMemo(() => {
    if (!data) return []
    const matcher = buildOppositeMatcher([...heldLongTickers], tickerSector)
    const concentrationMatcher = buildSameIndustryMatcher([...heldShortTickers], tickerSector)
    const pool = data.candidates
      .filter(
        (c) =>
          STRONG_SELL_RATINGS.has(c.rating as string) &&
          // Held exemption -- see the matching Long filter's own comment above.
          (heldShortTickers.has(c.ticker) || !dailyMoveBlocks(moveByTicker[c.ticker], 'Short')) &&
          !trendBlocks(tickerScreener[c.ticker]?.trend, 'Short') &&
          // Bug fix, 2026-10-29: shortRunUpBlocksEntry/reliableBeaterBlocksEntry
          // were wired into buildRejectionReasons (which feeds
          // shortBlockedMerged) and in25RestrictedPortfolio, but never into
          // THIS pool filter -- so a ticker failing only one of these two
          // gates passed into `shorts` AND got pushed into
          // shortBlockedMerged, then showed up twice once shortsWithBlocked
          // concatenated the two (confirmed live: TNDM, trendR10 +22.9%).
          !shortRunUpBlocksEntry(tickerScreener[c.ticker]?.trendR10) &&
          !reliableBeaterBlocksEntry(tickerScreener[c.ticker]?.earningsSurpriseAvg, tickerScreener[c.ticker]?.earningsTimestampStart, now) &&
          !shortGrowthBlocksEntry({ ...c, ...tickerScreener[c.ticker] }) &&
          !biotechBlocksEntry(c.sector ?? tickerScreener[c.ticker]?.sector) &&
          !earningsBlocksEntry(tickerScreener[c.ticker]?.earningsTimestampStart, now) &&
          !lowVolBlocksEntry(tickerScreener[c.ticker]?.priceVolAnnualized) &&
          simReturnOkForShort(tickerSimPerf[c.ticker]?.simReturn)
        // meanReversionOkForShort gate removed here too -- see its own
        // removal comment in buildRejectReasons above.
      )
      .map((c) => {
        const held = heldShortTickers.has(c.ticker)
        const match = held ? null : matcher(c)
        const concMatch = held ? null : concentrationMatcher(c)
        const sortScore = c.score ?? 0
        const targetPool = tickerTargetPool[c.ticker]
        return {
          ...c,
          meanReversion: tickerScreener[c.ticker]?.meanReversion,
          entryTiming: tickerScreener[c.ticker]?.entryTiming,
          earningsSurpriseAvg: tickerScreener[c.ticker]?.earningsSurpriseAvg,
          earningsPead: tickerScreener[c.ticker]?.earningsPead,
          earningsMsi: tickerScreener[c.ticker]?.earningsMsi,
          earningsTimestampStart: tickerScreener[c.ticker]?.earningsTimestampStart,
          epsRevision0y: tickerScreener[c.ticker]?.epsRevision0y,
          epsRevision1y: tickerScreener[c.ticker]?.epsRevision1y,
          revenueGrowth: tickerScreener[c.ticker]?.revenueGrowth,
          earningsGrowth: tickerScreener[c.ticker]?.earningsGrowth,
          earningsGrowthSource: tickerScreener[c.ticker]?.earningsGrowthSource,
          estimateGrowth1y: tickerScreener[c.ticker]?.estimateGrowth1y,
          fwdEps0y: tickerScreener[c.ticker]?.fwdEps0y,
          fwdEps1y: tickerScreener[c.ticker]?.fwdEps1y,
          operatingMargins: tickerScreener[c.ticker]?.operatingMargins,
          epsVolatility: tickerScreener[c.ticker]?.epsVolatility,
          trend: tickerScreener[c.ticker]?.trend,
          trendR10: tickerScreener[c.ticker]?.trendR10,
          sectorRelStrength: tickerScreener[c.ticker]?.sectorRelStrength,
          eulerRevGrowth1y: tickerScreener[c.ticker]?.eulerRevGrowth1y,
          heldPercentInsiders: tickerScreener[c.ticker]?.heldPercentInsiders,
          forwardPE: tickerScreener[c.ticker]?.forwardPE,
          forwardEps: tickerScreener[c.ticker]?.forwardEps,
          earningsBasis: tickerScreener[c.ticker]?.earningsBasis,
          shortIntRank: tickerScreener[c.ticker]?.shortIntRank,
          analystConsensus: tickerScreener[c.ticker]?.analystConsensus,
          forecastReturn: tickerForecast[c.ticker] ?? null,
          simReturn: tickerSimPerf[c.ticker]?.simReturn ?? null,
          simSharpe: tickerSimPerf[c.ticker]?.simSharpe ?? null,
          targetPortfolioSide: tickerTargetSide[c.ticker] ?? null,
          in25Portfolio: in25RestrictedPortfolio(
            'Short',
            c.rating,
            c.scorePercentile,
            tickerScreener[c.ticker],
            moveByTicker[c.ticker],
            tickerSimPerf[c.ticker]?.simReturn,
            now
          ),
          targetPoolSide: targetPool?.side ?? null,
          targetPoolRank: targetPool?.rank ?? null,
          targetPoolSize: targetPool?.size ?? null,
          oppositeMatchLine: oppositeMatchLine(match),
          oppositeMatchType: match?.type ?? null,
          concentrationLine: concentrationLine(concMatch),
          _sortScore: sortScore,
        }
      })
    return pool.sort((a, b) => b._sortScore - a._sortScore)
  }, [data, heldLongTickers, heldShortTickers, tickerSector, tickerScreener, tickerForecast, tickerSimPerf, tickerTargetSide, tickerTargetPool, now, moveByTicker])

  // Held positions whose own rating now contradicts the side they're held
  // on -- a long position that's drifted to Hold/Sell/Strong Sell, or a
  // short position that's drifted to Hold/Buy/Strong Buy -- fire
  // regardless of momentum (unlike Long/Short's eligibleToBuy/
  // eligibleToSell idea-list gate above): the rating itself is decisive
  // for an existing position, even before momentum has caught up. Like
  // Long/Short, uncapped -- this is a flag on the actual portfolio, not a
  // ranked idea list, so every contradiction shows, however many there
  // are. Sorted by how far the rating leans the
  // "wrong" way for that side, not by side, so the most urgent flags
  // surface first regardless of direction.
  // Built once and shared by closes/notStrongSections/stayPositions
  // below -- all of those used to separately rebuild this same
  // 675-candidate Map AND re-merge every held position from scratch,
  // redundant work on every data/positions/tickerScreener change
  // (confirmed as the actual cause of a slow Portfolio-tab mount after
  // Overbought/Oversold/Stay were added). One pass here instead.
  const byTicker = useMemo(() => new Map((data?.candidates ?? []).map((c) => [c.ticker, c])), [data])

  // tickerScreener (sorted_screen.csv) is the baseline -- it covers
  // every rated ticker, refreshed on every screen run -- with the
  // candidate's richer news/insiders/13F/analyst fields (news7d,
  // insiders90d, instChangeQoQ, targetUpside, recommendationMean,
  // numberOfAnalystOpinions -- fields tickerScreener never carries at
  // all) layered UNDER it, not over it: recommendations.json is only
  // rebuilt on its own separate cadence (`python main.py
  // recommendations`), so a ticker whose rating/momentum/score has
  // since moved in a fresher sorted_screen.csv can still have a stale
  // candidate entry sitting around with its OLD values for those same
  // fields -- confirmed in practice with FRPH: held short, drifted
  // from Sell to Hold in sorted_screen.csv, but recommendations.json
  // still had a same-ticker candidate from before that drift with
  // rating "Sell" -- candidate-wins spread order let that stale
  // "Sell" silently beat the fresh "Hold", so the rating-contradiction
  // check below never fired and the position vanished from this list
  // entirely instead of showing the Close flag it should have. Screener
  // fields applied SECOND (spread order matters -- later keys win) so
  // they always override a same-named but stale candidate field, while
  // candidate-only fields still come through untouched since
  // tickerScreener never defines those keys to begin with. Beta is the
  // one candidate-side field this flips back to needing a null check
  // for (tickerScreener doesn't carry it) -- see the high-beta-style
  // checks below, which already treat a missing beta as "doesn't
  // trip", not "worst".
  const heldMerged = useMemo(() => {
    const rows: { ticker: string; shares: number; c: Candidate }[] = []
    for (const [ticker, p] of Object.entries(positions)) {
      if (!p?.shares || cashTickers.has(ticker)) continue
      const side: 'Long' | 'Short' = p.shares > 0 ? 'Long' : 'Short'
      const merged: Candidate = {
        ...byTicker.get(ticker),
        ...tickerScreener[ticker],
        ticker,
        forecastReturn: tickerForecast[ticker] ?? null,
        simReturn: tickerSimPerf[ticker]?.simReturn ?? null,
        simSharpe: tickerSimPerf[ticker]?.simSharpe ?? null,
        targetPortfolioSide: tickerTargetSide[ticker] ?? null,
        targetPoolSide: tickerTargetPool[ticker]?.side ?? null,
        targetPoolRank: tickerTargetPool[ticker]?.rank ?? null,
        targetPoolSize: tickerTargetPool[ticker]?.size ?? null,
      }
      rows.push({
        ticker,
        shares: p.shares,
        c: {
          ...merged,
          in25Portfolio: in25RestrictedPortfolio(
            side,
            merged.rating,
            merged.scorePercentile,
            merged,
            moveByTicker[ticker],
            merged.simReturn,
            now
          ),
        },
      })
    }
    return rows
  }, [tickerScreener, byTicker, tickerForecast, tickerTargetSide, tickerTargetPool, cashTickers, moveByTicker, now, positions])

  const closes: CloseRow[] = useMemo(() => {
    const rows: CloseRow[] = []
    for (const { shares, c } of heldMerged) {
      const reasons = buildCloseReasons({ shares, c, now })
      if (reasons.length === 0) continue
      const hasRatingReason = reasons.some((r) => r.type === 'rating')
      const hasMomentumReason = reasons.some((r) => r.type === 'momentum')
      const hasScoreBoundaryReason = reasons.some((r) => r.type === 'score-boundary')
      // Rating contradictions rank highest (most decisive single signal),
      // then unsupportive momentum, then a score close enough to the Hold
      // boundary to likely cross soon, then however many pure risk/
      // fundamentals/risk flags (trend/revenue-growth/crowded-short) apply
      // -- so a position tripping several flags at once still outranks one
      // tripping only a single, milder one.
      const severity =
        (hasRatingReason ? 100 : 0) +
        (hasMomentumReason ? 50 : 0) +
        (hasScoreBoundaryReason ? 30 : 0) +
        reasons.filter((r) => !['rating', 'momentum', 'score-boundary'].includes(r.type)).length * 10
      rows.push({ ...c, closeSide: shares > 0 ? 'Long' : 'Short', shares, reasons, hasRatingReason, _severity: severity })
    }
    return rows.sort((a, b) => b._severity - a._severity)
  }, [heldMerged, now])

  // Held positions whose rating isn't the strongest one for their side --
  // explicit instruction, replacing the four Trend-tier review buckets
  // (strong downtrend .. strong uptrend), since Trend's effect on forward
  // returns isn't established. Longs not rated Strong Buy and shorts not
  // rated Strong Sell, each in its own section, worst rating for the side
  // first, then by score (worst first) within a rating. A position can
  // also appear in To review (e.g. a rating contradiction) -- these lists
  // are a complete view of the side, not a residual. reasons/
  // hasRatingReason/_severity are CloseRow-shaped so these reuse CloseCard.
  const notStrongSections = useMemo(() => {
    const LONG_ORDER: Record<string, number> = { 'Strong Sell': 4, Sell: 3, Neutral: 2, Hold: 2, Buy: 1 }
    const SHORT_ORDER: Record<string, number> = { 'Strong Buy': 4, Buy: 3, Neutral: 2, Hold: 2, Sell: 1 }
    const longs: CloseRow[] = []
    const shorts: CloseRow[] = []
    for (const { shares, c } of heldMerged) {
      const side: 'Long' | 'Short' = shares > 0 ? 'Long' : 'Short'
      const rating = (c.rating as string | undefined) ?? 'Unrated'
      if (side === 'Long' ? rating === 'Strong Buy' : rating === 'Strong Sell') continue
      const order = (side === 'Long' ? LONG_ORDER : SHORT_ORDER)[rating] ?? 5
      const score = typeof c.score === 'number' ? c.score : Number(c.score)
      const row: CloseRow = {
        ...c,
        closeSide: side,
        shares,
        reasons: [{ type: 'rating', text: `Held ${side.toLowerCase()}, rated ${rating}.` }],
        hasRatingReason: false,
        _severity: order * 10 + (Number.isFinite(score) ? (side === 'Long' ? score : 1 - score) : 0),
      }
      ;(side === 'Long' ? longs : shorts).push(row)
    }
    const bySeverity = (x: CloseRow, y: CloseRow) => y._severity - x._severity
    return { longs: longs.sort(bySeverity), shorts: shorts.sort(bySeverity) }
  }, [heldMerged])
  const { longs: longNotStrongBuyPositions, shorts: shortNotStrongSellPositions } = notStrongSections

  // Held positions reporting earnings within EARNINGS_SOON_DAYS -- the
  // FEIM check (see earningsMomentumCheck's own comment). Every held
  // position with imminent earnings is listed (not just the adverse
  // ones), same "audit every case, not just the flagged ones" shape
  // closes/notStrongSections use -- explicit instruction: "showing the
  // combination check as a red flag" means the check should be visible
  // here regardless of which way it comes out, red only when it actually
  // fires. Sorted adverse-first, then soonest-first within each group, so
  // the FEIM-shaped cards surface immediately.
  const reportingSoonPositions: CloseRow[] = useMemo(() => {
    const rows: CloseRow[] = []
    for (const { shares, c } of heldMerged) {
      const side: 'Long' | 'Short' = shares > 0 ? 'Long' : 'Short'
      const check = earningsMomentumCheck(c, side, dailyHistory3mo[c.ticker], monthlyHistory[c.ticker], now)
      if (!check) continue
      const { daysAway, ret5, adverse, favorable } = check
      rows.push({
        ...c,
        closeSide: side,
        shares,
        reasons: [
          {
            type: 'earnings',
            text: `Reports in ${daysAway.toFixed(1)}d — ${fmtPct(ret5)} over the last 5 sessions${
              adverse ? ', already moving against the thesis (squeeze/gap risk)' : favorable ? ', already moving with the thesis' : ''
            }.`,
          },
        ],
        hasRatingReason: false,
        _severity: (adverse ? 1000 : 0) - daysAway,
        _earningsMoveAdverse: adverse,
        _earningsMoveFavorable: favorable,
      })
    }
    return rows.sort((a, b) => b._severity - a._severity)
  }, [heldMerged, dailyHistory3mo, monthlyHistory, now])

  // Held positions up >= TAKE_PROFIT_SD sd in their favour today (see that
  // constant) -- live when an IB tick from today exists, otherwise the last
  // completed session. Biggest favourable move first. livePrices is a
  // one-shot snapshot now (see moveByTicker's own comment above), so this
  // reads it directly rather than through the old now-gated ref.
  const takeProfitPositions: CloseRow[] = useMemo(() => {
    const rows: CloseRow[] = []
    for (const { ticker, shares, c } of heldMerged) {
      const side: 'Long' | 'Short' = shares > 0 ? 'Long' : 'Short'
      const m = dailyMoveOf(dailyHistory3mo[ticker], livePrices[ticker], c.dailyMove, c.dailyMoveZ)
      if (!m) continue
      const favour = (side === 'Long' ? 1 : -1) * m.z
      if (favour < TAKE_PROFIT_SD) continue
      rows.push({
        ...c,
        closeSide: side,
        shares,
        reasons: [
          {
            type: 'take-profit',
            text: `${m.live ? 'Today' : 'Last session'} ${fmtPct(m.move)} (${fmtSigma(m.z)} vs its 3-month daily moves) in the ${side.toLowerCase()}'s favour — at least ${TAKE_PROFIT_SD}σ, take profit at the close (big favourable days tend to give some back).`,
          },
        ],
        hasRatingReason: false,
        _severity: favour,
      })
    }
    return rows.sort((a, b) => b._severity - a._severity)
  }, [heldMerged, dailyHistory3mo, livePrices])

  // Every held position NOT already in one of the lists above -- explicit
  // instruction: the "nothing to see here" bucket, so every held position
  // accounted for across the Portfolio containers, no ticker silently
  // missing from all of them. Alphabetical (this is a checklist, not a
  // ranked idea list, same reasoning rejectedStrong's own comment gives).
  const stayPositions: CloseRow[] = useMemo(() => {
    const flagged = new Set(
      [
        ...closes,
        ...takeProfitPositions,
        ...longNotStrongBuyPositions,
        ...shortNotStrongSellPositions,
        ...reportingSoonPositions,
      ].map((c) => c.ticker)
    )
    const rows: CloseRow[] = []
    for (const { ticker, shares, c } of heldMerged) {
      if (flagged.has(ticker)) continue
      rows.push({ ...c, closeSide: shares > 0 ? 'Long' : 'Short', shares, reasons: [], hasRatingReason: false, _severity: 0 })
    }
    return rows.sort((a, b) => a.ticker.localeCompare(b.ticker))
  }, [
    heldMerged,
    closes,
    takeProfitPositions,
    longNotStrongBuyPositions,
    shortNotStrongSellPositions,
    reportingSoonPositions,
  ])

  // Strong Buy/Strong Sell candidates -- the top-conviction rating on
  // either end -- that still didn't clear a Long/Short opening gate.
  // Uncapped, same as Long/Short (this is an audit of every top-rated
  // candidate that got blocked, not a ranked idea list), and independent
  // of longs/shorts above other than sharing the same gate functions -- see
  // buildRejectionReasons. The combined list is alphabetical by ticker; the two
  // per-side lists derived from it below (Blocked Long / Blocked Short) are in
  // percentile order (explicit instruction), same as the Long/Short idea lists.
  // Split into two so each can sit right after its own side's idea list
  // (Strong Buy after Long, Strong Sell after Short) rather than one
  // combined section -- explicit instruction.
  const rejectedStrong: RejectedRow[] = useMemo(() => {
    if (!data) return []
    const rows: RejectedRow[] = []
    for (const raw of data.candidates) {
      // Same tickerScreener-over-stale-candidate merge as heldMerged
      // above (see that memo's own comment for the FRPH precedent this
      // fixes) -- without it, eligibleToBuy/eligibleToSell inside
      // buildRejectionReasons, and the rationaleLines/ThumbIcon block
      // this card renders, were reading recommendations.json's own
      // possibly-stale momentum/meanReversion/rating instead of
      // sorted_screen.csv's current one, which could show a card that
      // LOOKS like it should pass (or already have a mismatched thumb
      // icon) relative to what's actually on screen elsewhere.
      const c: Candidate = {
        ...raw,
        ...tickerScreener[raw.ticker],
        ticker: raw.ticker,
        forecastReturn: tickerForecast[raw.ticker] ?? null,
        simReturn: tickerSimPerf[raw.ticker]?.simReturn ?? null,
        simSharpe: tickerSimPerf[raw.ticker]?.simSharpe ?? null,
        targetPortfolioSide: tickerTargetSide[raw.ticker] ?? null,
        targetPoolSide: tickerTargetPool[raw.ticker]?.side ?? null,
        targetPoolRank: tickerTargetPool[raw.ticker]?.rank ?? null,
        targetPoolSize: tickerTargetPool[raw.ticker]?.size ?? null,
      }
      if (c.rating !== 'Strong Buy' && c.rating !== 'Strong Sell') continue
      // Always false here by construction (every row below fails at least
      // one gate, see reasons.length check) -- computed anyway, via the
      // same helper longs/shorts/heldMerged use, rather than hardcoded, so
      // this can't silently drift out of sync with in25RestrictedPortfolio.
      c.in25Portfolio = in25RestrictedPortfolio(
        c.rating === 'Strong Buy' ? 'Long' : 'Short',
        c.rating,
        c.scorePercentile,
        tickerScreener[raw.ticker],
        moveByTicker[raw.ticker],
        c.simReturn,
        now
      )
      const held = c.rating === 'Strong Buy' ? heldLongTickers.has(raw.ticker) : heldShortTickers.has(raw.ticker)
      const reasons = buildRejectionReasons({ c, tickerScreener, now, dailyMove: moveByTicker[raw.ticker], held })
      if (reasons.length === 0) continue
      rows.push({ ...c, reasons })
    }
    return rows.sort((a, b) => a.ticker.localeCompare(b.ticker))
  }, [
    data,
    tickerScreener,
    tickerForecast,
    tickerSimPerf,
    tickerTargetSide,
    tickerTargetPool,
    now,
    moveByTicker,
    heldLongTickers,
    heldShortTickers,
  ])
  // Blocked Long / Blocked Short are in score (= percentile) order, like the Long and
  // Short idea lists (explicit instruction; they used to be alphabetical): Strong Buy
  // best percentile first (score ascending), Strong Sell worst percentile first (score
  // descending). No hedge or other adjustment, same pure order as longs/shorts.
  const rejectedStrongBuy = useMemo(
    () => rejectedStrong.filter((c) => c.rating === 'Strong Buy').sort((a, b) => (a.score ?? 1) - (b.score ?? 1)),
    [rejectedStrong]
  )
  const rejectedStrongSell = useMemo(
    () => rejectedStrong.filter((c) => c.rating === 'Strong Sell').sort((a, b) => (b.score ?? 0) - (a.score ?? 0)),
    [rejectedStrong]
  )

  // Every blocked Strong Buy/Strong Sell -- merged INTO Long/Short itself
  // (explicit instruction, 2026-10-17; widened to the WHOLE blocked
  // population, not just the top/bottom 5% by scorePercentile, explicit
  // instruction 2026-10-28 -- concrete case: CRDO at scorePercentile 5.8,
  // just outside the old <5 cutoff, was only visible in the separate Long
  // blocked tab even though it's a Strong Buy) rather than only showing in
  // the separate Long blocked/Short blocked tab, so a gated name doesn't
  // disappear from the list you actually scan. `blocked`/`blockReasons`
  // mark each row so RecommendationCard can tell these apart from a normal
  // pick (see its own comment on the resulting color rule).
  const longBlockedMerged: RankedCandidate[] = useMemo(
    () => rejectedStrongBuy.map((c) => ({ ...c, _sortScore: c.score ?? 1, blocked: true, blockReasons: c.reasons })),
    [rejectedStrongBuy]
  )
  const shortBlockedMerged: RankedCandidate[] = useMemo(
    () => rejectedStrongSell.map((c) => ({ ...c, _sortScore: c.score ?? 0, blocked: true, blockReasons: c.reasons })),
    [rejectedStrongSell]
  )
  // Long/Short themselves, with the top/bottom-5% blocked rows interleaved
  // in the same score order rather than appended -- so the merged list
  // still reads as one ranked pool, not "the real picks, then the blocked
  // ones tacked on."
  const longsWithBlocked: RankedCandidate[] = useMemo(
    () => [...longs, ...longBlockedMerged].sort((a, b) => a._sortScore - b._sortScore),
    [longs, longBlockedMerged]
  )
  const shortsWithBlocked: RankedCandidate[] = useMemo(
    () => [...shorts, ...shortBlockedMerged].sort((a, b) => b._sortScore - a._sortScore),
    [shorts, shortBlockedMerged]
  )

  // An industry-level roll-up of the same per-factor thumbs every single-
  // stock card already shows -- explicit instruction: sum thumbs-up/down
  // per industry across the four live recommendation pools (Long, Short,
  // Long blocked, Short blocked -- the same tabs this page already has),
  // divided by that industry's own total thumbs, so an industry with only
  // 2 names isn't drowned out or overweighted against one with 40 -- it's
  // a rate, not a raw count. Uses rationaleLines(c, side) directly (the
  // same per-factor good/bad signals ThumbCounts tallies on each card),
  // not the extra held-only lines (earnings review/momentum) those card
  // components layer on top, since those need held-position context that
  // doesn't apply to a blocked or not-yet-held candidate uniformly.
  // Granular industry (c.sector), not the broad sector group other tables
  // on this page use -- explicit instruction asked for "industry."
  const industryRows = useMemo(() => {
    const bySector = new Map<string, { up: number; down: number; tickers: Set<string> }>()
    const pools: { rows: RankedCandidate[]; side: 'Long' | 'Short' }[] = [
      { rows: longs, side: 'Long' },
      { rows: shorts, side: 'Short' },
      { rows: rejectedStrongBuy, side: 'Long' },
      { rows: rejectedStrongSell, side: 'Short' },
    ]
    for (const { rows, side } of pools) {
      for (const c of rows) {
        if (!c.sector) continue
        const entry = bySector.get(c.sector) ?? { up: 0, down: 0, tickers: new Set<string>() }
        for (const line of rationaleLines(c, side)) {
          if (line.signal === 'good') entry.up++
          else if (line.signal === 'bad') entry.down++
        }
        entry.tickers.add(c.ticker)
        bySector.set(c.sector, entry)
      }
    }
    return [...bySector.entries()]
      .map(([sector, { up, down, tickers }]) => ({
        sector,
        up,
        down,
        total: up + down,
        tickerCount: tickers.size,
        ratio: up + down > 0 ? up / (up + down) : null,
      }))
      .sort((a, b) => (b.ratio ?? -1) - (a.ratio ?? -1))
  }, [longs, shorts, rejectedStrongBuy, rejectedStrongSell])

  // Case-insensitive substring match, not exact-ticker-only -- "PG" also
  // surfaces PGY, matching PeTable.jsx's own search box convention.
  const symbolFilterQuery = symbolFilter.trim().toUpperCase()
  function filterBySymbol<T extends { ticker: string }>(rows: T[]): T[] {
    return symbolFilterQuery ? rows.filter((c) => c.ticker.toUpperCase().includes(symbolFilterQuery)) : rows
  }

  // c.sector here is the granular industry (see CardFooter's own comment
  // on that naming) -- getSectorGroup maps it up to the same broad
  // GICS-style group SectorFilter's own item list is built from.
  function filterBySector<T extends { sector?: string | null }>(rows: T[]): T[] {
    return selectedSectorGroups.size ? rows.filter((c) => selectedSectorGroups.has(getSectorGroup(c.sector))) : rows
  }

  // Explicit instruction: filter EVERY section by thumb-icon factors
  // (e.g. "only thumbs up in Trend"), not just Long/Short -- Trend/Reversal/
  // EPS-trend "down" can never appear inside Long/Short at all (the
  // entry gate excludes exactly the value range that would trigger
  // their own 'bad' signal -- e.g. eligibleToBuy already excludes
  // momentum > MOMENTUM_OVERBOUGHT, the same condition momentumSignal
  // calls 'bad' for a Long), so a filter scoped to only those two tabs
  // could never show those combinations no matter how many gate-failing
  // candidates actually have them -- confirmed against AII/MFIN/CPAY/ACR,
  // all four living in Portfolio/blocked sections, not Long/Short.
  // `side` is either a fixed side (Long/Short's own single-side lists)
  // or a per-row resolver (Portfolio's closeSide-carrying rows, which
  // mix both sides in one list). Recomputes rationaleLines per row --
  // same cost the card itself already pays to render its own rationale
  // list, so no new expense, just reused for a second purpose. A row
  // must match every selected chip (AND, see selectedThumbFilters' own
  // comment); a factor whose line doesn't fire at all for a given
  // candidate (e.g. no News in the last 7 days) never matches an
  // up/down chip for it either, same as the card itself showing no icon
  // there.
  function filterByThumbs<T extends Candidate & { oppositeMatchLine?: string | null }>(
    rows: T[],
    side: 'Long' | 'Short' | ((row: T) => 'Long' | 'Short')
  ): T[] {
    if (!selectedThumbFilters.size) return rows
    const selectedItems = THUMB_FILTER_ITEMS.filter((item) => selectedThumbFilters.has(item.name))
    return rows.filter((c) => {
      const lines = rationaleLines(c, typeof side === 'function' ? side(c) : side)
      return selectedItems.every((item) => lines.some((l) => l.factor === item.factor && l.signal === item.signal))
    })
  }

  // Item counts for the thumb-filter dropdown below -- over every
  // section's rows as they stand before the thumb filter itself narrows
  // them (so picking a second chip shows how many the FIRST one alone
  // left, not a count that's already collapsed to whatever's currently
  // selected), same scope as filterByThumbs' own "everywhere" reach.
  const thumbFilterItems: [string, number][] = useMemo(() => {
    const counts = new Map<string, number>()
    const tally = (c: Candidate & { oppositeMatchLine?: string | null }, side: 'Long' | 'Short') => {
      for (const line of rationaleLines(c, side)) {
        if (!line.factor) continue
        const key = `${line.factor}:${line.signal}`
        counts.set(key, (counts.get(key) ?? 0) + 1)
      }
    }
    for (const c of longs) tally(c, 'Long')
    for (const c of shorts) tally(c, 'Short')
    for (const c of rejectedStrongBuy) tally(c, 'Long')
    for (const c of rejectedStrongSell) tally(c, 'Short')
    for (const c of closes) tally(c, c.closeSide)
    for (const c of takeProfitPositions) tally(c, c.closeSide)
    for (const c of longNotStrongBuyPositions) tally(c, c.closeSide)
    for (const c of shortNotStrongSellPositions) tally(c, c.closeSide)
    for (const c of reportingSoonPositions) tally(c, c.closeSide)
    for (const c of stayPositions) tally(c, c.closeSide)
    return THUMB_FILTER_ITEMS.map((item) => [item.name, counts.get(`${item.factor}:${item.signal}`) ?? 0])
  }, [
    longs,
    shorts,
    rejectedStrongBuy,
    rejectedStrongSell,
    closes,
    takeProfitPositions,
    longNotStrongBuyPositions,
    shortNotStrongSellPositions,
    reportingSoonPositions,
    stayPositions,
  ])

  return (
    <div className="positions-page positions-unbounded">
      <header className="masthead">
        <div className="title-block">
          <h1>Recommendations</h1>
        </div>
        <div className="stat-row">
          <div className="stat">
            <span className="n num">{longs.length}</span>
            <span className="l">Long</span>
          </div>
          <div className="stat">
            <span className="n num">{shorts.length}</span>
            <span className="l">Short</span>
          </div>
          <div className="stat">
            <span className="n num">{closes.length}</span>
            <span className="l">To review</span>
          </div>
          <div className="stat">
            <span className="n num">{heldCount}</span>
            <span className="l">held positions</span>
          </div>
          <div className="stat">
            <span className="n num">{rejectedStrong.length}</span>
            <span className="l">Strong-rated, blocked</span>
          </div>
        </div>
      </header>

      <div className="controls">
        <div className="search-box">
          <Search />
          <input
            type="text"
            placeholder="Filter by symbol…"
            value={symbolFilter}
            onChange={(e) => setSymbolFilter(e.target.value)}
          />
        </div>
        {data && (
          <SectorFilter
            industries={data.candidates.map((c) => c.sector)}
            selected={selectedSectorGroups}
            onChange={setSelectedSectorGroups}
          />
        )}
        <FilterDropdown
          noun="thumb filter"
          plural="thumb filters"
          items={thumbFilterItems}
          selected={selectedThumbFilters}
          onToggle={(name) =>
            setSelectedThumbFilters((prev) => {
              const next = new Set(prev)
              if (next.has(name)) next.delete(name)
              else next.add(name)
              return next
            })
          }
          onClear={() => setSelectedThumbFilters(new Set())}
        />
      </div>

      <RecommendationsChatbot />

      {error && <div className="asset-card">Couldn't load recommendations: {error}</div>}
      {!error && !data && <div className="asset-card">Loading…</div>}
      {!error && data && data.candidates.length === 0 && (
        <div className="asset-card">
          No candidates yet — run <code>python main.py recommendations</code> after <code>python main.py all</code>
          (or <code>prices</code>) has produced a ranked <code>sorted_screen.csv</code>.
        </div>
      )}

      {!error && data && data.candidates.length > 0 && (
        <>
          <div className="recommendation-tabs">
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'toClose' ? ' active' : ''}`}
              onClick={() => setActiveSection('toClose')}
            >
              Portfolio <span className="recommendation-tab-count">{closes.length}</span>
            </button>
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'long' ? ' active' : ''}`}
              onClick={() => setActiveSection('long')}
            >
              Long <span className="recommendation-tab-count">{longsWithBlocked.length}</span>
            </button>
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'short' ? ' active' : ''}`}
              onClick={() => setActiveSection('short')}
            >
              Short <span className="recommendation-tab-count">{shortsWithBlocked.length}</span>
            </button>
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'longBlocked' ? ' active' : ''}`}
              onClick={() => setActiveSection('longBlocked')}
            >
              Long blocked <span className="recommendation-tab-count">{rejectedStrongBuy.length}</span>
            </button>
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'shortBlocked' ? ' active' : ''}`}
              onClick={() => setActiveSection('shortBlocked')}
            >
              Short blocked <span className="recommendation-tab-count">{rejectedStrongSell.length}</span>
            </button>
            <button
              type="button"
              className={`recommendation-tab-btn${activeSection === 'industry' ? ' active' : ''}`}
              onClick={() => setActiveSection('industry')}
            >
              Industry <span className="recommendation-tab-count">{industryRows.length}</span>
            </button>
          </div>

          {activeSection === 'toClose' && (
          <>
          <RecommendationSection
            title="To review"
            titleInfo={
              <RulesInfo
                label="Closing rules"
                header="Any one of these flags a held position for review"
                rules={CLOSE_RULES}
                footer="A position can trip more than one of these at once — the card below lists every reason that applies, ranked with rating contradictions first, then the rest."
              />
            }
            subtitle="Held positions tripping a rating/score-boundary contradiction, a fundamentals reversal, or a crowded-short flag"
            rows={filterByThumbs(filterBySector(filterBySymbol(closes)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="No held position currently has a rating contradiction or a risk flag."
          />
          <RecommendationSection
            title="Take profit"
            subtitle={`Held positions whose move today is at least ${TAKE_PROFIT_SD}σ in their favour (up for a long, down for a short; σ = the stock's 3-month daily volatility) — consider closing at the close: big favourable days tend to give some back the next day, and closing on them beat holding in the backtest. Live during the session, otherwise the last completed session.`}
            rows={filterByThumbs(filterBySector(filterBySymbol(takeProfitPositions)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                goodSign
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage={`No held position has moved ${TAKE_PROFIT_SD}σ or more in its favour today.`}
          />
          <RecommendationSection
            title="Reporting soon"
            subtitle={`Held positions reporting earnings within ${EARNINGS_SOON_DAYS} days, with the last-5-session price return compared against the position's thesis — red when the tape is already moving against it (squeeze/gap risk into the print, the FEIM check), green when it's already moving with it. Not a close signal, just what to watch for going into the report.`}
            rows={filterByThumbs(filterBySector(filterBySymbol(reportingSoonPositions)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                goodSign={c._earningsMoveFavorable}
                badSign={c._earningsMoveAdverse}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="No held position reports earnings in the next 3 days."
          />
          <RecommendationSection
            title="Long positions not Strong Buy"
            subtitle="Held longs whose current rating is anything but Strong Buy — worst rating first (a held long rated Sell/Strong Sell or Hold also shows in To review), then weakest score."
            rows={filterByThumbs(filterBySector(filterBySymbol(longNotStrongBuyPositions)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="Every held long is rated Strong Buy."
          />
          <RecommendationSection
            title="Short positions not Strong Sell"
            subtitle="Held shorts whose current rating is anything but Strong Sell — worst rating first (a held short rated Buy/Strong Buy or Hold also shows in To review), then weakest score."
            rows={filterByThumbs(filterBySector(filterBySymbol(shortNotStrongSellPositions)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="Every held short is rated Strong Sell."
          />
          <RecommendationSection
            title="Stay"
            subtitle="Held Strong Buy longs and Strong Sell shorts not flagged To review, Take profit or Reporting soon — nothing here needs attention right now"
            rows={filterByThumbs(filterBySector(filterBySymbol(stayPositions)), (c) => c.closeSide)}
            renderCard={(c) => (
              <CloseCard
                key={c.ticker}
                c={c}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="Every held position is flagged in one of the other containers."
          />
          </>
          )}
          {activeSection === 'long' && (
          <RecommendationSection
            title="Long"
            titleInfo={<RulesInfo label="Selection rules" header="Every candidate must clear all of these" rules={LONG_RULES} />}
            subtitle="Strong Buy with sim return not negative, best composite score first -- plus, greyed out (or in the usual held blue with a Blocked mark), any top-5% Strong Buy still failing a gate"
            rows={filterByThumbs(filterBySector(filterBySymbol(longsWithBlocked)), 'Long')}
            renderCard={(c) => (
              <RecommendationCard
                key={c.ticker}
                c={c}
                held={heldLongTickers.has(c.ticker)}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                side="Long"
                now={now}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="No Strong Buy candidates clearing the earnings/sim-return/volatility gates right now."
          />
          )}
          {activeSection === 'longBlocked' && (
          <RecommendationSection
            title="Strong Buy — blocked"
            subtitle="Strong Buy candidates that still failed an earnings, sim-return, or volatility gate — see Long's Selection rules for what each gate checks"
            rows={filterByThumbs(filterBySector(filterBySymbol(rejectedStrongBuy)), 'Long')}
            renderCard={(c) => (
              <RejectedCard
                key={c.ticker}
                c={c}
                held={heldLongTickers.has(c.ticker)}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                side="Long"
                now={now}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="Every current Strong Buy candidate clears the Long opening gates."
          />
          )}
          {activeSection === 'short' && (
          <RecommendationSection
            title="Short"
            titleInfo={<RulesInfo label="Selection rules" header="Every candidate must clear all of these" rules={SHORT_RULES} />}
            subtitle="Strong Sell with sim return not positive, worst composite score first -- plus, greyed out (or in the usual held blue with a Blocked mark), any top-5% Strong Sell still failing a gate"
            rows={filterByThumbs(filterBySector(filterBySymbol(shortsWithBlocked)), 'Short')}
            renderCard={(c) => (
              <RecommendationCard
                key={c.ticker}
                c={c}
                held={heldShortTickers.has(c.ticker)}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                side="Short"
                now={now}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="No Strong Sell candidates clearing the earnings/sim-return/growth/volatility gates right now."
          />
          )}
          {activeSection === 'shortBlocked' && (
          <RecommendationSection
            title="Strong Sell — blocked"
            subtitle="Strong Sell candidates that still failed an earnings, sim-return, growth, or volatility gate — see Short's Selection rules for what each gate checks"
            rows={filterByThumbs(filterBySector(filterBySymbol(rejectedStrongSell)), 'Short')}
            renderCard={(c) => (
              <RejectedCard
                key={c.ticker}
                c={c}
                held={heldShortTickers.has(c.ticker)}
                live={livePrices[c.ticker]}
                dailyHistory3mo={dailyHistory3mo}
                monthlyHistory={monthlyHistory}
                side="Short"
                now={now}
                onOpenSizer={setSizerCandidate}
              />
            )}
            emptyMessage="Every current Strong Sell candidate clears the Short opening gates."
          />
          )}
          {activeSection === 'industry' && (
          <section className="target-section">
            <h2 className="section-heading">Industry — thumbs up/down roll-up</h2>
            <p className="dataset-note">
              Every per-factor thumb (the same good/bad signals ThumbCounts tallies on each card below) from every
              candidate currently in Long, Short, Long blocked, and Short blocked, summed per industry and expressed
              as a rate (thumbs up ÷ total thumbs) rather than a raw count, so a thinly-covered industry isn't
              drowned out by one with many more names. Favorable/Unfavorable/Mixed is just that rate read against a
              65%/35% band — not a new gate or score, purely descriptive.
            </p>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th className="col-left">Industry</th>
                    <th className="num">Tickers</th>
                    <th className="num">Thumbs up</th>
                    <th className="num">Thumbs down</th>
                    <th className="num">Up rate</th>
                    <th className="col-left">Read</th>
                  </tr>
                </thead>
                <tbody>
                  {industryRows.map((r) => {
                    const read = r.ratio === null ? 'No signal' : r.ratio >= 0.65 ? 'Favorable' : r.ratio <= 0.35 ? 'Unfavorable' : 'Mixed'
                    const readClass = read === 'Favorable' ? 'good' : read === 'Unfavorable' ? 'bad' : ''
                    return (
                      <tr key={r.sector}>
                        <td className="col-left">{r.sector}</td>
                        <td className="num">{r.tickerCount}</td>
                        <td className="num">{r.up}</td>
                        <td className="num">{r.down}</td>
                        <td className={`num ${readClass}`}>{r.ratio === null ? '—' : `${Math.round(r.ratio * 100)}%`}</td>
                        <td className={`col-left ${readClass}`}>{read}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </section>
          )}
        </>
      )}
      {sizerCandidate && (
        <PositionSizerModal
          candidate={sizerCandidate}
          onClose={() => setSizerCandidate(null)}
          positions={positions}
          cashTickers={cashTickers}
          tickerForecast={tickerSimReturn}
          livePrices={livePrices}
          dailyHistory3mo={dailyHistory3mo}
          monthlyHistory={monthlyHistory}
          netLiq={netLiq}
        />
      )}
    </div>
  )
}

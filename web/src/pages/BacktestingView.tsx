import { Fragment, useEffect, useMemo, useState } from 'react'
import {
  GATE_REASON_LABEL,
  GROUPS,
  GROUP_LABEL,
  RESTRICTED_GROUP_LABEL,
  RESTRICTED_PCT_4,
  RESTRICTED_PCT_2,
  type Backtest,
  type BacktestModel,
  type BacktestWeek,
  type GateReason,
  type GroupKey,
  type GroupStats,
  type RestrictedGroupKey,
} from '../interfaces/IBacktestingView'
import { sectorGroupLabel, sectorWeights } from '../sectorGroups'
import BacktestDailyTable from '../components/BacktestDailyTable'

function fmtPct(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return (v >= 0 ? '+' : '') + (v * 100).toFixed(2) + '%'
}
function signClass(v: number | null | undefined): string {
  if (v === null || v === undefined) return ''
  return v > 0 ? 'good' : v < 0 ? 'bad' : ''
}
// Three-tier color for a figure being judged against up to two baselines
// at once (explicit instruction, Portfolio/Buy/Sell rows): dark green when
// it beats BOTH baselines, light green when it beats only one, red when it
// beats neither. Falls back to the plain sign-based good/bad (signClass)
// when neither baseline has a value to compare against that week/overall.
function tierClass(
  value: number | null | undefined,
  baselineA: number | null | undefined,
  baselineB: number | null | undefined
): string {
  if (value === null || value === undefined) return ''
  const comparisons: boolean[] = []
  if (baselineA !== null && baselineA !== undefined) comparisons.push(value > baselineA)
  if (baselineB !== null && baselineB !== undefined) comparisons.push(value > baselineB)
  if (comparisons.length === 0) return signClass(value)
  const beats = comparisons.filter(Boolean).length
  if (beats === comparisons.length) return 'cell-beats-both'
  if (beats === 0) return 'cell-worse-both'
  return 'cell-beats-one'
}
// Small-font "n=<count>" next to a row's label (Group column) -- the
// effective number of names behind that row, shown once per row rather
// than repeated in every weekly cell (still available there via `title`
// on hover).
function fmtN(n: number | null | undefined) {
  if (!n) return null
  return <span className="cell-n">n={n}</span>
}
// Per-week "(n)" shown right next to that week's own return, so the stock
// count behind a side's weekly performance doesn't require a hover --
// explicit instruction, 2026-10-21. Same count fmtN already averages across
// weeks for the row label; this is just that same number, week by week.
function fmtCellN(n: number | null | undefined) {
  if (!n) return null
  return <span className="cell-n"> ({Math.round(n * 100) / 100})</span>
}
// Average count across only the weeks compoundReturn would actually fold
// in (return !== null/undefined) -- matches compoundReturn's own
// filtering, so the one n shown per row reflects the same weeks its
// Compounded % does.
function avgCount(items: ({ return: number | null; count: number } | null | undefined)[]): number | null {
  const counts = items.filter((i): i is { return: number; count: number } => !!i && i.return !== null && i.return !== undefined).map((i) => i.count)
  if (!counts.length) return null
  return Math.round(counts.reduce((a, b) => a + b, 0) / counts.length)
}
// Product of (1+r) across every week that actually has a return, minus 1
// -- e.g. +2%, -1%, +3% compounds to +4.06%, not the +4% simple sum. A
// week with no return for this row (undefined/null -- candidate wasn't
// rated that week, a blocked-reason group had 0 names, etc.) is skipped
// rather than treated as a flat 0%, so a row's compounded figure only
// reflects weeks it actually had a position in.
function compoundReturn(returns: (number | null | undefined)[]): number | null {
  const valid = returns.filter((r): r is number => r !== null && r !== undefined)
  if (valid.length === 0) return null
  return valid.reduce((acc, r) => acc * (1 + r), 1) - 1
}
// Weekly volatility (population stdev of the row's own weekly returns,
// same weeks compoundReturn folds in) plus a Sharpe built on TOP of the
// row's compounded return rather than its mean weekly return -- explicit
// instruction: "sharpe ratio based on the compounded return using the
// weekly volatility of the backtesting." So compounded / weekly vol, not
// the standard annualized Sharpe -- no risk-free rate subtracted, since
// none was specified and the group's own edge over 0% is what's being
// sized here.
function weeklyStats(returns: (number | null | undefined)[]): { vol: number | null; sharpe: number | null } {
  const valid = returns.filter((r): r is number => r !== null && r !== undefined)
  const compounded = compoundReturn(valid)
  if (valid.length < 2 || compounded === null) return { vol: null, sharpe: null }
  const mean = valid.reduce((a, b) => a + b, 0) / valid.length
  const variance = valid.reduce((a, r) => a + (r - mean) ** 2, 0) / valid.length
  const vol = Math.sqrt(variance)
  return { vol, sharpe: vol > 0 ? compounded / vol : null }
}
// Simple (arithmetic) mean of the row's weekly returns, same weeks
// compoundReturn folds in -- a week with no return is skipped, not 0%.
function avgWeeklyReturn(returns: (number | null | undefined)[]): number | null {
  const valid = returns.filter((r): r is number => r !== null && r !== undefined)
  return valid.length ? valid.reduce((a, b) => a + b, 0) / valid.length : null
}
function fmtRatio(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return v.toFixed(2)
}
function fmtVol(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return (v * 100).toFixed(2) + '%'
}
// Annualized performance -- the row's own compounded return, scaled up
// from however many weeks it actually covers to a 52-week year:
// (1+compounded)^(52/n) - 1. Same "only weeks this row actually has a
// return for" set as compoundReturn/weeklyStats, so a row with fewer
// weeks on file (a newly-added rating bucket, a blocked-reason group that
// only just started appearing) still annualizes fairly rather than being
// compared on raw un-annualized compounded % against a row with a longer
// history.
function annualizedReturn(returns: (number | null | undefined)[]): number | null {
  const valid = returns.filter((r): r is number => r !== null && r !== undefined)
  const compounded = compoundReturn(valid)
  if (compounded === null || valid.length === 0) return null
  return (1 + compounded) ** (52 / valid.length) - 1
}
const TRADING_DAYS_PER_YEAR = 252

// Daily-return-based vol/Sharpe for a row that has a matching DAILY series
// in currentModel.daily.series (modules/backtest.py's _daily_series) --
// explicit instruction: use real daily volatility, annualized (sample
// stdev x sqrt(252)), instead of the un-annualized weekly-return stdev
// weeklyStats() below computes, for every row where daily data actually
// exists. Stitches that series across every archived week (a later week
// wins on an overlapping date, same convention PortfolioView.tsx's own
// backtestRows uses), same as riskStats' caller passes the WHOLE `weeks`
// array (not the paged subset) so this always summarizes the whole
// backtest. Sharpe = annualized compounded return / annualized vol (no
// risk-free rate, same no-risk-free convention weeklyStats uses -- none
// was specified for this page). null when fewer than 2 days are on file,
// or when this row has no daily series at all (an older/not-yet-rebuilt
// week, or a row -- a baseline, a blocked-reason bucket, a per-rating
// bucket -- that was never given one), so callers can fall back to
// weeklyStats below for that row.
function dailyStats(weeks: BacktestWeek[], seriesKey: string): { vol: number; sharpe: number | null; ann: number } | null {
  const byDate: Record<string, number> = {}
  for (const w of weeks) {
    const d = w.currentModel.daily
    const series = d?.series?.[seriesKey]
    if (!d || !series) continue
    d.dates.forEach((date, i) => {
      const v = series[i]
      if (v !== null && v !== undefined) byDate[date] = v
    })
  }
  const daily = Object.keys(byDate)
    .sort()
    .map((date) => byDate[date])
  const n = daily.length
  if (n < 2) return null
  const mean = daily.reduce((a, b) => a + b, 0) / n
  const variance = daily.reduce((a, b) => a + (b - mean) ** 2, 0) / (n - 1)
  const stdDev = Math.sqrt(variance)
  const vol = stdDev * Math.sqrt(TRADING_DAYS_PER_YEAR)
  const compounded = daily.reduce((acc, r) => acc * (1 + r), 1) - 1
  const ann = (1 + compounded) ** (TRADING_DAYS_PER_YEAR / n) - 1
  const sharpe = vol > 0 ? ann / vol : null
  return { vol, sharpe, ann }
}

// Small-font "avg wk · ann · vol · Sharpe" line, meant to sit right under
// a row's Compounded % (same cell) -- see avgWeeklyReturn/weeklyStats/
// annualizedReturn above. Avg/ann shown even when vol/Sharpe can't be (a
// single-week row has no variance to compute a vol from).
// daily (optional): this row's own dailyStats() result, when its series
// exists -- ann/vol/Sharpe then come from that (real daily vol,
// annualized) instead of the weekly-return-based figures, per-row,
// exactly as available. "avg wk" always stays the plain weekly mean --
// it's a weekly-return figure by name, not something daily data replaces.
function riskStats(returns: (number | null | undefined)[], daily?: { vol: number; sharpe: number | null; ann: number } | null) {
  const avg = avgWeeklyReturn(returns)
  if (daily) {
    return (
      <span className="cell-risk-stats">
        avg wk {fmtPct(avg)} · ann {fmtPct(daily.ann)} · vol {fmtVol(daily.vol)} · Sharpe {fmtRatio(daily.sharpe)}
      </span>
    )
  }
  const { vol, sharpe } = weeklyStats(returns)
  const ann = annualizedReturn(returns)
  if (ann === null && vol === null) return null
  return (
    <span className="cell-risk-stats">
      avg wk {fmtPct(avg)} · ann {fmtPct(ann)} · vol {fmtVol(vol)} · Sharpe {fmtRatio(sharpe)}
    </span>
  )
}
// Candidates table: a long_strong_buy/short_strong_sell ticker shows the
// TIGHTEST restricted cut its own pct actually clears (2.5% ⊂ 5% ⊂ 10%)
// instead of always the plain group label -- explicit instruction. Every
// other group is unaffected (long_buy/*_blocked/hold have no restricted
// tier to check).
function effectiveGroupLabel(group: GroupKey, pct: number | null): string {
  if (pct === null) return GROUP_LABEL[group]
  if (group === 'long_strong_buy') {
    if (pct < RESTRICTED_PCT_2) return RESTRICTED_GROUP_LABEL.long_strong_buy_restricted_2
    if (pct < RESTRICTED_PCT_4) return RESTRICTED_GROUP_LABEL.long_strong_buy_restricted_4
  }
  if (group === 'short_strong_sell') {
    if (pct >= 1 - RESTRICTED_PCT_2) return RESTRICTED_GROUP_LABEL.short_strong_sell_restricted_2
    if (pct >= 1 - RESTRICTED_PCT_4) return RESTRICTED_GROUP_LABEL.short_strong_sell_restricted_4
  }
  return GROUP_LABEL[group]
}
// "2026-08-22" -> "Aug 22 '26"
function fmtWeek(iso: string): string {
  const [y, m, d] = iso.split('-')
  const month = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][Number(m) - 1]
  return `${month} ${Number(d)} '${y.slice(2)}`
}

const GROUP_CLASS: Record<GroupKey, string> = {
  long_strong_buy: 'good',
  long_buy: 'good',
  long_blocked: '',
  short_strong_sell: 'bad',
  short_sell: 'bad',
  short_blocked: '',
  hold: '',
}
const RESTRICTED_GROUP_CLASS: Record<RestrictedGroupKey, string> = {
  long_strong_buy_restricted_4: 'good',
  long_strong_buy_restricted_2: 'good',
  short_strong_sell_restricted_4: 'bad',
  short_strong_sell_restricted_2: 'bad',
}
const GROUP_ORDER: Record<GroupKey, number> = GROUPS.reduce(
  (acc, g, i) => ({ ...acc, [g]: i }),
  {} as Record<GroupKey, number>,
)

// Every rated Recommendations candidate scored forward 5 trading days from
// each dated snapshot (see modules/backtest.py's HOLDING_TRADING_DAYS),
// split by the same entry gates
// the Recommendations page applies: Long / Short vs Long blocked / Short
// blocked. Returns are POSITION P&L (+ for a long that rose, + for a
// short that fell), so on every row a positive number = the call worked.
// One column per week, paginated WEEKS_PER_PAGE at a time, newest first
// (page 0 = most recent) -- Compounded/n/avg-ann-vol-Sharpe always
// summarize the FULL backtest regardless of the current page.
export default function BacktestingView() {
  const [data, setData] = useState<Backtest | null>(null)
  const [error, setError] = useState(false)
  const [groupFilter, setGroupFilter] = useState<GroupKey | 'all' | 'restricted_2'>('all')
  const [weekPage, setWeekPage] = useState(0)
  // Symbol filter for the Candidates table at the bottom of the page (see visibleRows below).
  const [tickerSearch, setTickerSearch] = useState('')
  // Weekly (the original tables) / Daily (day-by-day portfolio returns).
  const [view, setView] = useState<'weekly' | 'daily'>('weekly')
  // Broad sector-group filter (explicit instruction) -- 'all' (default) is
  // every ticker, same as today; any other value restricts every
  // group/ticker/portfolio-level stat on the page to that one
  // sectorWeights bucket(s) -- fractionally for a blended ticker.
  // portfolio/portfolioRestricted4/
  // portfolioRestricted2 get recomputed too (see the weeks useMemo below,
  // portfolioOf) -- "how did the Strong Buy/Strong Sell gate's OWN picks
  // in this sector do," a well-defined slice of the same gated-pick
  // combination modules/backtest.py's own _portfolio uses, NOT a sector
  // share of the separate, fixed target_portfolio.json book (that file
  // isn't touched by this filter at all -- a different, already-selected
  // list this page doesn't otherwise represent). blockedBreakdown/daily
  // are still left unfiltered -- a specific blocked-gate breakdown or the
  // day-by-day series doesn't have as clean a "restricted to sector X"
  // meaning.
  const [sectorFilter, setSectorFilter] = useState<string>('all')
  // "Actual" (the rating each week's own archived snapshot actually
  // shipped with, under whatever FACTOR_WEIGHTS were live back then) vs
  // "Recalculated" (the same archived factor columns, re-scored with
  // TODAY's FACTOR_WEIGHTS -- modules/backtest.py's currentModel). The
  // page used to read currentModel unconditionally everywhere with no
  // toggle and no label -- explicit instruction, 2026-12-12: make the
  // choice explicit and let either be viewed. Default stays
  // 'recalculated' to match the page's prior always-currentModel
  // behavior.
  const [variant, setVariant] = useState<'actual' | 'recalculated'>('recalculated')

  useEffect(() => {
    fetch('/backtest.json')
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => setData(d))
      .catch(() => setError(true))
  }, [])

  // Every broad sector group actually present in the data, sorted --
  // populates the filter dropdown without hardcoding (and risking drift
  // from) sectorGroups.js's own EXACT/KEYWORD_FALLBACKS list.
  const availableSectors = useMemo(() => {
    const set = new Set<string>()
    let hasGrowth = false
    for (const w of data?.weeks ?? []) {
      const model: BacktestModel = variant === 'recalculated' ? w.currentModel : w
      for (const t of model.tickers) {
        for (const g of Object.keys(sectorWeights(t))) set.add(g)
        if (t.isGrowthCohort) hasGrowth = true
      }
    }
    const sorted = [...set].sort()
    // Growth (scoring.is_growth_cohort) isn't one of sectorWeights' own
    // broad sector groups -- it cuts ACROSS them (see sectorRows' own
    // comment) -- so it's appended separately rather than folding into
    // the sort above, same "its own extra option" treatment the By-
    // sector table gives it. Pinned last rather than sorted alphabetically
    // in with the real sectors, so it reads as the odd one out.
    return hasGrowth ? [...sorted, 'Growth'] : sorted
  }, [data, variant])

  // Full history, oldest-first -- feeds every Compounded/n/avg-ann-vol-
  // Sharpe figure on the page, which always summarizes the WHOLE
  // backtest regardless of which week columns happen to be paged into
  // view below. Restricted to sectorFilter when set (see its own
  // comment) -- every downstream useMemo in this component reads `weeks`,
  // not `data.weeks` directly, so the filter applies everywhere at once
  // without touching the rendering logic below it.
  const weeks = useMemo(() => {
    const raw = data?.weeks ?? []
    // Whichever model the toggle picked, selected ONCE here so every
    // downstream read of `w.currentModel` elsewhere in this file (left
    // unchanged -- see the toggle's own comment above) actually gets
    // the chosen variant: this always writes the selection back into
    // the `currentModel` slot, sector-filtered or not.
    return raw.map((w): BacktestWeek => {
      const base: BacktestModel = variant === 'recalculated' ? w.currentModel : w
      if (sectorFilter === 'all') {
        return { ...w, currentModel: base }
      }
      // A ticker with a curated multi-industry split (e.g. SPOT's
      // Communication Services / Technology blend) contributes
      // FRACTIONALLY to this sector's stats -- weighted by its own
      // sectorWeights share -- rather than being wholly included or
      // excluded by a single hard getSectorGroup bucket (see
      // sectorGroups.js's own sectorWeights/Python twin
      // modules/sector_groups.sector_weights for why).
      // 'Growth' is the one sectorFilter value that isn't a real
      // sectorWeights key (see availableSectors' own comment) -- full
      // weight 1 when the ticker's own is_growth_cohort flag is set,
      // 0 otherwise, same boolean-not-fractional treatment sectorRows
      // gives it.
      const weightOf = (t: (typeof base.tickers)[number]) =>
        sectorFilter === 'Growth' ? (t.isGrowthCohort ? 1 : 0) : sectorWeights(t)[sectorFilter] ?? 0
      const tickers = base.tickers.filter((t) => weightOf(t) > 0)
      const meanReturn = (rows: typeof tickers): GroupStats => {
        const valid = rows.filter((t) => t.return !== null && t.return !== undefined)
        const totalWeight = valid.reduce((s, t) => s + weightOf(t), 0)
        return totalWeight > 0
          ? { return: valid.reduce((s, t) => s + t.return * weightOf(t), 0) / totalWeight, count: totalWeight }
          : { return: null, count: 0 }
      }
      const groups = GROUPS.reduce(
        (acc, g) => {
          acc[g] = meanReturn(tickers.filter((t) => t.group === g))
          return acc
        },
        {} as Record<GroupKey, GroupStats>
      ) as Record<GroupKey, GroupStats> & Partial<Record<RestrictedGroupKey, GroupStats>>
      // Same pct-threshold membership as isRestricted2/effectiveGroupLabel
      // below (modules/backtest.py's RESTRICTED_PCT_4/_2) -- the 5%/2.5%
      // cuts are strict SUBSETS of long_strong_buy/short_strong_sell, not
      // their own GroupKey, so they're derived from each ticker's own
      // `pct` rather than its `group`.
      groups.long_strong_buy_restricted_4 = meanReturn(
        tickers.filter((t) => t.group === 'long_strong_buy' && t.pct !== null && t.pct < RESTRICTED_PCT_4)
      )
      groups.long_strong_buy_restricted_2 = meanReturn(
        tickers.filter((t) => t.group === 'long_strong_buy' && t.pct !== null && t.pct < RESTRICTED_PCT_2)
      )
      groups.short_strong_sell_restricted_4 = meanReturn(
        tickers.filter((t) => t.group === 'short_strong_sell' && t.pct !== null && t.pct >= 1 - RESTRICTED_PCT_4)
      )
      groups.short_strong_sell_restricted_2 = meanReturn(
        tickers.filter((t) => t.group === 'short_strong_sell' && t.pct !== null && t.pct >= 1 - RESTRICTED_PCT_2)
      )
      // Same dollar-neutral combination modules/backtest.py's own
      // _portfolio uses (gated Strong Buy long leg + gated Strong Sell
      // short leg, each already equal-weight, P&L summed) -- restricted
      // to the optimizer's own picks that happen to fall in this sector,
      // a well-defined number (unlike a sector slice of the FULL fixed
      // 30L+30S book, which this intentionally is NOT -- it's "how did
      // the Strong Buy/Strong Sell gate's picks in this sector do,"
      // not "this sector's share of the actual target_portfolio.json").
      // A missing leg (a sector with Strong Buy picks but none that
      // cleared Strong Sell that week, or vice versa) contributes 0, not
      // null -- explicit instruction: nullifying the WHOLE combined
      // return just because one side happened to be empty for this
      // sector throws away the real P&L the other side DID have. Only
      // null when BOTH legs are missing (truly nothing to show).
      const portfolioOf = (longKey: GroupKey | RestrictedGroupKey, shortKey: GroupKey | RestrictedGroupKey): GroupStats => {
        const sb = groups[longKey]
        const ss = groups[shortKey]
        const sbReturn = sb?.return ?? null
        const ssReturn = ss?.return ?? null
        return {
          return: sbReturn === null && ssReturn === null ? null : (sbReturn ?? 0) + (ssReturn ?? 0),
          count: (sb?.count ?? 0) + (ss?.count ?? 0),
        }
      }
      const portfolio = portfolioOf('long_strong_buy', 'short_strong_sell')
      const portfolioRestricted4 = portfolioOf('long_strong_buy_restricted_4', 'short_strong_sell_restricted_4')
      const portfolioRestricted2 = portfolioOf('long_strong_buy_restricted_2', 'short_strong_sell_restricted_2')
      // SPY itself has no sector, so its own leg of base.portfolioLongShortSPY
      // doesn't change with the filter -- only the long_strong_buy leg
      // combined with it does. Back that leg's own return out of the
      // FULL-universe combined figure (same "spy leg = combined minus the
      // long leg that went into it" relationship _apply_long_short_spy's
      // own daily-sum-then-compound built), then recombine with THIS
      // sector's long_strong_buy return -- same additive approximation
      // portfolioOf above already uses for the other Portfolio rows,
      // rather than reopening the backend's own daily series here. Falls
      // back to null (not 0) when the base figure itself was null -- no
      // SPY price coverage that week means there's nothing to reattribute.
      const basePortfolioSpy = base.portfolioLongShortSPY ?? null
      const baseLongStrongBuy = base.groups.long_strong_buy?.return ?? null
      const spyLegReturn =
        basePortfolioSpy?.return != null && baseLongStrongBuy != null ? basePortfolioSpy.return - baseLongStrongBuy : null
      const sectorLongStrongBuy = groups.long_strong_buy?.return ?? null
      const portfolioLongShortSPY =
        basePortfolioSpy == null
          ? undefined
          : {
              return: spyLegReturn == null && sectorLongStrongBuy == null ? null : (sectorLongStrongBuy ?? 0) + (spyLegReturn ?? 0),
              count: groups.long_strong_buy?.count ?? 0,
            }
      return {
        ...w,
        currentModel: { ...base, tickers, groups, portfolio, portfolioRestricted4, portfolioRestricted2, portfolioLongShortSPY },
      }
    })
  }, [data, sectorFilter, variant])
  const WEEKS_PER_PAGE = 4
  // Newest first, paginated -- explicit instruction: the week columns
  // were only ever going to keep expanding rightward otherwise. Page 0 =
  // the most recent WEEKS_PER_PAGE weeks. Resets to page 0 whenever a
  // fresh backtest.json loads (a new week appearing shouldn't leave the
  // viewer stranded on a now-stale page further back).
  const weeksDesc = useMemo(() => [...weeks].reverse(), [weeks])
  const totalWeekPages = Math.max(1, Math.ceil(weeksDesc.length / WEEKS_PER_PAGE))
  useEffect(() => {
    setWeekPage(0)
  }, [data])
  const pagedWeeks = useMemo(
    () => weeksDesc.slice(weekPage * WEEKS_PER_PAGE, weekPage * WEEKS_PER_PAGE + WEEKS_PER_PAGE),
    [weeksDesc, weekPage]
  )

  // ticker -> { rating & group from its most recent week, P&L per week }.
  // byWeek keeps the raw (informational) return even for a week the
  // candidate was *_blocked, same as the Why-blocked table above -- a
  // FEIM-shaped -40.9% blocked week is exactly the kind of number worth
  // seeing. blockedWeeks tracks which of those weeks were blocked so the
  // Compounded column (below) can exclude them: no real position was
  // taken that week, so it shouldn't be multiplied into a compounded P&L
  // as if it were an actual trade.
  const tickerRows = useMemo(() => {
    const map = new Map<
      string,
      {
        ticker: string
        rating: string
        group: GroupKey
        pct: number | null
        blockedBy: GateReason[]
        byWeek: Record<string, number>
        blockedWeeks: Set<string>
      }
    >()
    for (const w of weeks) {
      for (const t of w.currentModel.tickers) {
        const row =
          map.get(t.ticker) ??
          { ticker: t.ticker, rating: t.rating, group: t.group, pct: t.pct, blockedBy: t.blockedBy, byWeek: {}, blockedWeeks: new Set<string>() }
        row.rating = t.rating
        row.group = t.group // weeks are oldest-first, so this ends on the latest
        row.pct = t.pct
        row.blockedBy = t.blockedBy
        row.byWeek[w.week] = t.return
        if (t.group.endsWith('_blocked')) row.blockedWeeks.add(w.week)
        map.set(t.ticker, row)
      }
    }
    const latest = weeks.length ? weeks[weeks.length - 1].week : null
    return [...map.values()].sort((a, b) => {
      if (GROUP_ORDER[a.group] !== GROUP_ORDER[b.group]) return GROUP_ORDER[a.group] - GROUP_ORDER[b.group]
      const ra = latest ? (a.byWeek[latest] ?? -Infinity) : 0
      const rb = latest ? (b.byWeek[latest] ?? -Infinity) : 0
      return rb - ra
    })
  }, [weeks])

  // The 2.5% tab is a tighter SUBSET of long_strong_buy/short_strong_sell
  // (same cut modules/backtest.py's RESTRICTED_PCT_2/portfolioRestricted2
  // use), not its own GroupKey -- a ticker's own `pct` decides whether it
  // actually clears the tighter cut this week, same logic
  // effectiveGroupLabel already uses to pick its displayed label.
  const isRestricted2 = (r: (typeof tickerRows)[number]) => {
    if (r.pct === null) return false
    if (r.group === 'long_strong_buy') return r.pct < RESTRICTED_PCT_2
    if (r.group === 'short_strong_sell') return r.pct >= 1 - RESTRICTED_PCT_2
    return false
  }
  const groupRows =
    groupFilter === 'all'
      ? tickerRows
      : groupFilter === 'restricted_2'
        ? tickerRows.filter(isRestricted2)
        : tickerRows.filter((r) => r.group === groupFilter)
  // Symbol filter for the Candidates table (explicit instruction) -- plain substring
  // match against the ticker, case-insensitive; applied on top of the group tab above.
  const tickerSearchTrimmed = tickerSearch.trim().toUpperCase()
  const visibleRows = tickerSearchTrimmed ? groupRows.filter((r) => r.ticker.includes(tickerSearchTrimmed)) : groupRows

  // "All long" -- explicit instruction, corrected: EVERY symbol in that
  // week's whole rated universe (all six groups, whichever side each was
  // actually rated for), treated as a LONG position -- a true buy-
  // everything-equally benchmark, not just the subset that happened to
  // get a Buy/Strong Buy rating. t.return is already POSITION P&L (sign
  // applied per the side it was actually rated/grouped for -- positive
  // for a short means the STOCK FELL), so recovering the raw stock return
  // for a short-grouped ticker means un-flipping it (negate) before
  // averaging everyone together as a long.
  const allLongByWeek = useMemo(() => {
    const out: Record<string, { return: number; count: number }> = {}
    for (const w of weeks) {
      const returns = w.currentModel.tickers
        .map((t) => (t.return === null || t.return === undefined ? null : t.group.startsWith('short') ? -t.return : t.return))
        .filter((r): r is number => r !== null)
      if (returns.length) {
        out[w.week] = { return: returns.reduce((a, b) => a + b, 0) / returns.length, count: returns.length }
      }
    }
    return out
  }, [weeks])
  // "All sell" -- the mirror-image benchmark of "All long" above: EVERY
  // symbol in that week's whole rated universe, treated as a SHORT
  // position instead. A long-rated ticker's position P&L gets un-flipped
  // (negated) to recover the raw stock return and then re-flipped the
  // other way (short convention); a short-rated ticker's P&L is already
  // short-signed, so it's used as-is. Used as one of the two baselines the
  // Sell portfolio/short_strong_sell rows are tiered against (explicit
  // instruction) -- shown as its own row at the bottom of the table too.
  const allSellByWeek = useMemo(() => {
    const out: Record<string, { return: number; count: number }> = {}
    for (const w of weeks) {
      const returns = w.currentModel.tickers
        .map((t) => (t.return === null || t.return === undefined ? null : t.group.startsWith('long') ? -t.return : t.return))
        .filter((r): r is number => r !== null)
      if (returns.length) {
        out[w.week] = { return: returns.reduce((a, b) => a + b, 0) / returns.length, count: returns.length }
      }
    }
    return out
  }, [weeks])
  // Plain labeled divider row, spanning the full table width, to visually
  // separate the Long / Short / Portfolio (and Other/baseline) blocks.
  const sectionHeaderRow = (label: string) => (
    <tr className="table-section-header" key={label}>
      <td colSpan={pagedWeeks.length + 2}>{label}</td>
    </tr>
  )
  // One row for a RestrictedGroupKey (5% or 2.5% subset of long_strong_buy/
  // short_strong_sell), tiered against the same two baselines (explicit
  // instruction) as its own parent group's row -- allLongByWeek/
  // allSellByWeek plus allRatedLongShortByWeek, passed in by the caller.
  const renderRestrictedRow = (
    key: RestrictedGroupKey,
    baselineAByWeek: Record<string, { return: number; count: number }>,
    baselineBByWeek: Record<string, { return: number; count: number }>
  ) => {
    const compounded = compoundReturn(weeks.map((w) => w.currentModel.groups[key]?.return))
    const baselineACompounded = compoundReturn(weeks.map((w) => baselineAByWeek[w.week]?.return))
    const baselineBCompounded = compoundReturn(weeks.map((w) => baselineBByWeek[w.week]?.return))
    const compoundedClass = tierClass(compounded, baselineACompounded, baselineBCompounded)
    return (
      <tr key={key}>
        <td className={`col-left ${RESTRICTED_GROUP_CLASS[key]}`}>
          {RESTRICTED_GROUP_LABEL[key]}
          {fmtN(avgCount(weeks.map((w) => w.currentModel.groups[key])))}
        </td>
        <td className={`num ${compoundedClass}`}>
          {fmtPct(compounded)}
          {riskStats(weeks.map((w) => w.currentModel.groups[key]?.return), dailyStats(weeks, key))}
        </td>
        {pagedWeeks.map((w) => {
          const c = w.currentModel.groups[key]
          const cellClass = tierClass(c?.return ?? null, baselineAByWeek[w.week]?.return ?? null, baselineBByWeek[w.week]?.return ?? null)
          return (
            <td key={w.week} className={`num ${cellClass}`} title={c?.count ? `${c.count} names` : undefined}>
              {fmtPct(c?.return ?? null)}
              {fmtCellN(c?.count)}
            </td>
          )
        })}
      </tr>
    )
  }
  // "All long - All short" -- explicit instruction: the naive "just
  // follow every Buy/Strong Buy (or Sell/Strong Sell) call, no gates, no
  // Strong-only filter" baseline PER RATED SIDE, combined into one
  // dollar-neutral book -- a DIFFERENT population from "All long" above
  // (only the tickers actually rated for that side, not the whole
  // universe long-only). Both legs' returns are already POSITION P&L,
  // same convention as every other number on this page, so the combined
  // figure is arithmetically a SUM of the two already-signed series, not
  // a subtraction of raw stock returns (see the table's own dataset-note).
  const allRatedLongByWeek = useMemo(() => {
    const out: Record<string, { return: number; count: number }> = {}
    for (const w of weeks) {
      const returns = w.currentModel.tickers
        .filter((t) => t.group.startsWith('long'))
        .map((t) => t.return)
        .filter((r): r is number => r !== null && r !== undefined)
      if (returns.length) {
        out[w.week] = { return: returns.reduce((a, b) => a + b, 0) / returns.length, count: returns.length }
      }
    }
    return out
  }, [weeks])
  const allRatedShortByWeek = useMemo(() => {
    const out: Record<string, { return: number; count: number }> = {}
    for (const w of weeks) {
      const returns = w.currentModel.tickers
        .filter((t) => t.group.startsWith('short'))
        .map((t) => t.return)
        .filter((r): r is number => r !== null && r !== undefined)
      if (returns.length) {
        out[w.week] = { return: returns.reduce((a, b) => a + b, 0) / returns.length, count: returns.length }
      }
    }
    return out
  }, [weeks])
  const allRatedLongShortByWeek = useMemo(() => {
    const out: Record<string, { return: number; count: number }> = {}
    for (const w of weeks) {
      const l = allRatedLongByWeek[w.week]
      const s = allRatedShortByWeek[w.week]
      if (l && s) out[w.week] = { return: l.return + s.return, count: l.count + s.count }
    }
    return out
  }, [allRatedLongByWeek, allRatedShortByWeek, weeks])

  // Same long_strong_buy/short_strong_sell population as the Portfolio
  // row above -- NOT every non-blocked group. long_buy/short_sell/hold
  // are deliberately excluded here even though they're real groups
  // elsewhere on this page: hold in particular is ~63% of the universe
  // by count (confirmed live) and is only EVER given a return at all as
  // a synthetic "held long anyway" benchmark figure (see _build_week's
  // own "long_* and hold both held long" comment) -- it was never an
  // actual position, so pooling it in here swamped the real Strong Buy/
  // Strong Sell signal with untraded noise and could even sign-flip a
  // sector's own number (explicit instruction, 2026-12-12, after a
  // sector check showed several sectors reading negative here with ZERO
  // actual Strong Buy/Strong Sell picks behind the number at all).
  // SPY itself never had a per-ticker row (its leg is a daily-series
  // overlay, see _apply_long_short_spy) so it was never in this table
  // and isn't affected by this filter either way -- it keeps reporting
  // through the Portfolio (Long Strong Buy − Short SPY) row above.
  // Bucketed by the broad Yahoo-style sector group (sectorWeights, the
  // same grouping SectorFilter/Positions use) instead of long/short.
  // Equal-weight mean of position P&L per sector per week, same sign
  // convention as everywhere else on this page (positive = the call
  // worked, long or short).
  const sectorRows = useMemo(() => {
    // A ticker with a curated multi-industry split contributes
    // fractionally to EACH sector it straddles (see sectorWeights),
    // rather than being wholly assigned to one -- same approach the
    // sector filter's own `weeks` useMemo above uses.
    const bySector = new Map<string, Map<string, [number, number][]>>()
    for (const w of weeks) {
      for (const t of w.currentModel.tickers) {
        if (t.group !== 'long_strong_buy' && t.group !== 'short_strong_sell') continue
        for (const [sector, weight] of Object.entries(sectorWeights(t))) {
          if (!weight) continue
          if (!bySector.has(sector)) bySector.set(sector, new Map())
          const byWeek = bySector.get(sector) as Map<string, [number, number][]>
          if (!byWeek.has(w.week)) byWeek.set(w.week, [])
          byWeek.get(w.week)!.push([t.return, weight])
        }
        // Growth cohort (scoring.is_growth_cohort) is its OWN extra row,
        // not one of the sector buckets above -- it cuts ACROSS sector
        // (a ticker can be e.g. Technology AND Growth at once), so it's
        // added with full weight 1.0 alongside whichever real sector(s)
        // this ticker already contributed to above, not instead of them
        // (explicit instruction, 2026-12-12).
        if (t.isGrowthCohort) {
          if (!bySector.has('Growth')) bySector.set('Growth', new Map())
          const byWeek = bySector.get('Growth') as Map<string, [number, number][]>
          if (!byWeek.has(w.week)) byWeek.set(w.week, [])
          byWeek.get(w.week)!.push([t.return, 1])
        }
      }
    }
    return [...bySector.entries()]
      .map(([sector, byWeek]) => {
        const stats: Record<string, { return: number; count: number }> = {}
        for (const [week, pairs] of byWeek) {
          const totalWeight = pairs.reduce((s, [, w]) => s + w, 0)
          stats[week] = {
            return: pairs.reduce((s, [r, w]) => s + r * w, 0) / totalWeight,
            count: totalWeight,
          }
        }
        return { sector, byWeek: stats }
      })
      .sort((a, b) => {
        const ca = compoundReturn(weeks.map((w) => a.byWeek[w.week]?.return)) ?? -Infinity
        const cb = compoundReturn(weeks.map((w) => b.byWeek[w.week]?.return)) ?? -Infinity
        return cb - ca
      })
  }, [weeks])

  // Every gate reason that fired at least once, for either side, in ANY
  // week -- so a reason that only shows up in one week still gets its own
  // row (with '—' elsewhere), rather than the row set changing week to week.
  const blockedReasons = useMemo(() => {
    const long = new Set<GateReason>()
    const short = new Set<GateReason>()
    for (const w of weeks) {
      const bb = w.currentModel.blockedBreakdown
      for (const r of Object.keys(bb.long ?? {})) long.add(r as GateReason)
      for (const r of Object.keys(bb.short ?? {})) short.add(r as GateReason)
    }
    return { long: [...long], short: [...short] }
  }, [weeks])

  const totalLatest = weeks.length ? GROUPS.reduce((s, g) => s + (weeks[weeks.length - 1].currentModel.groups[g]?.count ?? 0), 0) : 0

  return (
    <div className="positions-page dataset-page">
      <header className="masthead">
        <div className="title-block">
          <h1>Backtesting</h1>
        </div>
        {data && (
          <div className="stat-row">
            <div className="stat">
              <span className="n num">{weeks.length}</span>
              <span className="l">weeks</span>
            </div>
            <div className="stat">
              <span className="n num">{weeks.length ? fmtWeek(weeks[weeks.length - 1].week) : '—'}</span>
              <span className="l">latest</span>
            </div>
            <div className="stat">
              <span className="n num">{totalLatest}</span>
              <span className="l">candidates</span>
            </div>
          </div>
        )}
      </header>

      {!error && data && weeks.length > 0 && (
        <div className="recommendation-tabs">
          <button
            type="button"
            className={`recommendation-tab-btn${view === 'weekly' ? ' active' : ''}`}
            onClick={() => setView('weekly')}
          >
            Weekly
          </button>
          <button
            type="button"
            className={`recommendation-tab-btn${view === 'daily' ? ' active' : ''}`}
            onClick={() => setView('daily')}
          >
            Daily
          </button>
          <label
            className="sector-filter"
            title="Actual: the rating each week's own archived snapshot actually shipped with, under whatever factor weights were live back then -- frozen, never changes. Recalculated: the same archived factor columns re-scored with TODAY's factor weights (modules/backtest.py's currentModel) -- moves whenever weights change, even for weeks archived before that change."
          >
            Model:{' '}
            <select value={variant} onChange={(e) => setVariant(e.target.value as 'actual' | 'recalculated')}>
              <option value="recalculated">Recalculated</option>
              <option value="actual">Actual</option>
            </select>
          </label>
          {view === 'weekly' && (
            <label
              className="sector-filter"
              title="Restricts every group/ticker/portfolio row below to this one broad sector (a ticker with a curated multi-industry split contributes fractionally). Blocked-breakdown/Daily rows always show the full, unfiltered book."
            >
              Sector:{' '}
              <select value={sectorFilter} onChange={(e) => setSectorFilter(e.target.value)}>
                <option value="all">All</option>
                {availableSectors.map((s) => (
                  <option key={s} value={s}>
                    {sectorGroupLabel(s)}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>
      )}

      {view === 'daily' && !error && data && weeks.length > 0 && <BacktestDailyTable weeks={weeks} />}

      {view === 'weekly' && !error && data && weeks.length > 0 && (
        <div className="week-pagination">
          <button type="button" className="tab-btn" disabled={weekPage >= totalWeekPages - 1} onClick={() => setWeekPage((p) => p + 1)}>
            ← Older
          </button>
          <span className="week-pagination-label">
            {pagedWeeks.length > 0 ? `${fmtWeek(pagedWeeks[pagedWeeks.length - 1].week)} – ${fmtWeek(pagedWeeks[0].week)}` : '—'}
            {' '}(page {weekPage + 1}/{totalWeekPages}, newest first, {WEEKS_PER_PAGE}/page)
          </span>
          <button type="button" className="tab-btn" disabled={weekPage <= 0} onClick={() => setWeekPage((p) => p - 1)}>
            Newer →
          </button>
        </div>
      )}

      {error && (
        <div className="asset-card">
          Couldn't load backtest.json — run <code>python main.py backtest</code> (or the Backtesting row on the Dataset
          tab).
        </div>
      )}
      {!error && !data && <div className="asset-card">Loading…</div>}
      {!error && data && weeks.length === 0 && (
        <div className="asset-card">
          No dated snapshots found. Drop a <code>sorted_screen &lt;YYYYMMDD&gt;.csv</code> into{' '}
          <code>data/output/history/</code> and re-run the backtest.
        </div>
      )}

      {view === 'weekly' && !error && data && weeks.length > 0 && (
        <Fragment key={sectorFilter}>
          <section className="target-section">
            <h2 className="section-heading">Recommendation groups — forward 5-trading-day P&amp;L (equal weight)</h2>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th className="col-left">Group</th>
                    <th className="num" title="Compounded across the WHOLE backtest, every week ever scored -- product of (1+return), not the simple sum, and not limited to the page of weeks shown below">
                      Compounded
                    </th>
                    {pagedWeeks.map((w) => (
                      <th
                        key={w.week}
                        className="num"
                        title={w.entryDate && w.exitDate ? `${w.entryDate} → ${w.exitDate}` : undefined}
                      >
                        {fmtWeek(w.week)}
                      </th>
                    ))}
                  </tr>
                </thead>
                {/* Portfolio + its baselines first (explicit instruction:
                    Portfolio at the top, Long/Short/Hold at the bottom) --
                    a separate <tbody> rather than <tfoot>, since <tfoot>
                    always renders at the very bottom of a table regardless
                    of where it sits in the markup; sibling <tbody>s render
                    in document order like anything else. */}
                <tbody className="table-emphasis-body">
                  {sectionHeaderRow('Portfolio')}
                  {(
                    [
                      ['Portfolio (Strong Buy + Strong Sell) (2.5%)', (w: (typeof weeks)[number]) => w.currentModel.portfolioRestricted2, 'portfolioRestricted2'],
                      ['Portfolio (Strong Buy + Strong Sell) (5%)', (w: (typeof weeks)[number]) => w.currentModel.portfolioRestricted4, 'portfolioRestricted4'],
                      ['Portfolio (Strong Buy + Strong Sell) (10%)', (w: (typeof weeks)[number]) => w.currentModel.portfolio, 'portfolio'],
                      ['Portfolio (Long Strong Buy − Short SPY)', (w: (typeof weeks)[number]) => w.currentModel.portfolioLongShortSPY, 'portfolioLongShortSPY'],
                    ] as const
                  ).map(([label, accessor, dailyKey]) => (
                    <tr key={label}>
                      {(() => {
                        const compounded = compoundReturn(weeks.map((w) => accessor(w)?.return))
                        const baselineACompounded = compoundReturn(weeks.map((w) => allLongByWeek[w.week]?.return))
                        const baselineBCompounded = compoundReturn(weeks.map((w) => allRatedLongShortByWeek[w.week]?.return))
                        const compoundedClass = tierClass(compounded, baselineACompounded, baselineBCompounded)
                        return (
                          <>
                            <td className="col-left">
                              {label}
                              {fmtN(avgCount(weeks.map((w) => accessor(w))))}
                            </td>
                            <td className={`num ${compoundedClass}`}>
                              {fmtPct(compounded)}
                              {riskStats(weeks.map((w) => accessor(w)?.return), dailyStats(weeks, dailyKey))}
                            </td>
                          </>
                        )
                      })()}
                      {pagedWeeks.map((w) => {
                        const c = accessor(w)
                        const cellClass = tierClass(c?.return ?? null, allLongByWeek[w.week]?.return ?? null, allRatedLongShortByWeek[w.week]?.return ?? null)
                        return (
                          <td key={w.week} className={`num ${cellClass}`} title={c?.count ? `${c.count} names` : undefined}>
                            {fmtPct(c?.return ?? null)}
                            {fmtCellN(c?.count)}
                          </td>
                        )
                      })}
                    </tr>
                  ))}
                  {sectionHeaderRow('Baselines')}
                  <tr>
                    <td className="col-left">
                      All long (every symbol, held long regardless of rating)
                      {fmtN(avgCount(weeks.map((w) => allLongByWeek[w.week])))}
                    </td>
                    <td className={`num ${signClass(compoundReturn(weeks.map((w) => allLongByWeek[w.week]?.return)))}`}>
                      {fmtPct(compoundReturn(weeks.map((w) => allLongByWeek[w.week]?.return)))}
                      {riskStats(weeks.map((w) => allLongByWeek[w.week]?.return), dailyStats(weeks, 'all_long'))}
                    </td>
                    {pagedWeeks.map((w) => {
                      const c = allLongByWeek[w.week]
                      return (
                        <td key={w.week} className={`num ${signClass(c?.return ?? null)}`} title={c?.count ? `${c.count} names` : undefined}>
                          {fmtPct(c?.return ?? null)}
                          {fmtCellN(c?.count)}
                        </td>
                      )
                    })}
                  </tr>
                  <tr>
                    <td className="col-left">
                      All rated long − all rated short (equal-weighted, blocked included)
                      {fmtN(avgCount(weeks.map((w) => allRatedLongShortByWeek[w.week])))}
                    </td>
                    <td className={`num ${signClass(compoundReturn(weeks.map((w) => allRatedLongShortByWeek[w.week]?.return)))}`}>
                      {fmtPct(compoundReturn(weeks.map((w) => allRatedLongShortByWeek[w.week]?.return)))}
                      {riskStats(weeks.map((w) => allRatedLongShortByWeek[w.week]?.return), dailyStats(weeks, 'allRatedLongShort'))}
                    </td>
                    {pagedWeeks.map((w) => {
                      const c = allRatedLongShortByWeek[w.week]
                      return (
                        <td key={w.week} className={`num ${signClass(c?.return ?? null)}`} title={c?.count ? `${c.count} names` : undefined}>
                          {fmtPct(c?.return ?? null)}
                          {fmtCellN(c?.count)}
                        </td>
                      )
                    })}
                  </tr>
                </tbody>
                <tbody>
                  {sectionHeaderRow('Long')}
                  {renderRestrictedRow('long_strong_buy_restricted_2', allLongByWeek, allRatedLongShortByWeek)}
                  {renderRestrictedRow('long_strong_buy_restricted_4', allLongByWeek, allRatedLongShortByWeek)}
                  {GROUPS.map((g) => {
                    const compounded = compoundReturn(weeks.map((w) => w.currentModel.groups[g]?.return))
                    // long_strong_buy vs. [All long, All rated long-short];
                    // short_strong_sell vs. [All sell, All rated long-
                    // short] -- same two-baseline tiering as the Portfolio
                    // rows above (explicit instruction): dark green beats
                    // both, light green beats one, red beats neither. Every
                    // other group falls through to the plain sign color
                    // (tierClass's own fallback when both baselines are null).
                    const baselineAByWeek = g === 'long_strong_buy' ? allLongByWeek : g === 'short_strong_sell' ? allSellByWeek : null
                    const baselineACompounded = baselineAByWeek ? compoundReturn(weeks.map((w) => baselineAByWeek[w.week]?.return)) : null
                    const baselineBCompounded =
                      g === 'long_strong_buy' || g === 'short_strong_sell'
                        ? compoundReturn(weeks.map((w) => allRatedLongShortByWeek[w.week]?.return))
                        : null
                    const compoundedClass = tierClass(compounded, baselineACompounded, baselineBCompounded)
                    return (
                      <Fragment key={g}>
                        {g === 'short_strong_sell' && sectionHeaderRow('Short')}
                        {g === 'short_strong_sell' && renderRestrictedRow('short_strong_sell_restricted_2', allSellByWeek, allRatedLongShortByWeek)}
                        {g === 'short_strong_sell' && renderRestrictedRow('short_strong_sell_restricted_4', allSellByWeek, allRatedLongShortByWeek)}
                        {g === 'hold' && (
                          <tr>
                            <td className="col-left">
                              All sell (every symbol, held short regardless of rating)
                              {fmtN(avgCount(weeks.map((w) => allSellByWeek[w.week])))}
                            </td>
                            <td className={`num ${signClass(compoundReturn(weeks.map((w) => allSellByWeek[w.week]?.return)))}`}>
                              {fmtPct(compoundReturn(weeks.map((w) => allSellByWeek[w.week]?.return)))}
                              {riskStats(weeks.map((w) => allSellByWeek[w.week]?.return))}
                            </td>
                            {pagedWeeks.map((w) => {
                              const c = allSellByWeek[w.week]
                              return (
                                <td key={w.week} className={`num ${signClass(c?.return ?? null)}`} title={c?.count ? `${c.count} names` : undefined}>
                                  {fmtPct(c?.return ?? null)}
                                  {fmtCellN(c?.count)}
                                </td>
                              )
                            })}
                          </tr>
                        )}
                        {g === 'hold' && sectionHeaderRow('Other')}
                        <tr>
                          <td className={`col-left ${GROUP_CLASS[g]}`}>
                            {GROUP_LABEL[g]}
                            {fmtN(avgCount(weeks.map((w) => w.currentModel.groups[g])))}
                          </td>
                          <td className={`num ${compoundedClass}`}>
                            {fmtPct(compounded)}
                            {g !== 'long_blocked' && g !== 'short_blocked' && g !== 'hold'
                              ? riskStats(weeks.map((w) => w.currentModel.groups[g]?.return), dailyStats(weeks, g))
                              : null}
                          </td>
                          {pagedWeeks.map((w) => {
                            const c = w.currentModel.groups[g]
                            const baselineA = baselineAByWeek ? baselineAByWeek[w.week]?.return ?? null : null
                            const baselineB = g === 'long_strong_buy' || g === 'short_strong_sell' ? allRatedLongShortByWeek[w.week]?.return ?? null : null
                            const cellClass = tierClass(c?.return ?? null, baselineA, baselineB)
                            return (
                              <td key={w.week} className={`num ${cellClass}`} title={c?.count ? `${c.count} names` : undefined}>
                                {fmtPct(c?.return ?? null)}
                                {fmtCellN(c?.count)}
                              </td>
                            )
                          })}
                        </tr>
                      </Fragment>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <p className="dataset-note">
              Equal-weight mean position P&amp;L: +stock return for Long groups, −stock return for Short groups, so
              positive always means the pick worked. Each position is held 5 trading days, or closed earlier at the
              close of the first day that moves ≥ 1.5σ in its favour (σ = its 3-month daily volatility at entry) —
              take-profit. n (next to a row's label = that row's average across weeks; next to a weekly
              cell, in parens = that week's own count) = candidates with IB daily bars in the window. The small line under each Compounded figure is that row's own
              average weekly return (simple mean of its weeks), an annualized return, a volatility and a Sharpe. For a row
              with a real daily return series (Portfolio and its 5%/2.5% cuts, Long/Short Strong Buy/Sell and their own
              5%/2.5% cuts, All long, All rated long − all rated short) the latter three come from that daily series:
              annualized sample stdev of daily returns (x √252) for volatility, annualized compounded return ÷ that
              volatility for Sharpe — no risk-free rate subtracted, since none was specified. Every other row (baselines
              with no daily series, blocked-reason buckets, Buy/Sell/Hold) falls back to its own weekly-return stdev
              (population, un-annualized) with Sharpe built on the compounded return over that weekly volatility instead.
              Needs at least 2 observations (days or weeks, whichever that row uses) to compute; "—" otherwise.
              "blocked" = failed an entry gate (the Trend filter (weak stocks not bought, strong ones not sold), a simulation pointing the wrong way, too-strong revenue growth to short, or earnings within the week) — the daily-move gate is live-only (RecommendationsView.tsx), not applied here, so it's never a reason in this backtest. A working
              gate makes the blocked group worse than its un-blocked counterpart. Short interest is no longer one of
              these — it's a continuous scoring factor now (short_interest_rank), not a gate, after a working gate
              turned out to be excluding the best-performing shorts (see modules/scoring.py's own FACTOR_WEIGHTS
              comment).
              Portfolio = the gated Strong Buy long leg + gated Strong Sell short leg summed (dollar-neutral, each leg
              equal-weight 100% gross). The two rows below it are two DIFFERENT baselines, not variants of the same
              one. "All long" is the whole rated universe that week — every symbol, whichever side it was actually
              rated for, held LONG regardless (short-rated tickers have their position P&amp;L un-flipped back to a
              raw stock return first) — a plain buy-everything-equally benchmark, independent of the model's own
              side calls. "All rated long − all rated short" is narrower and model-aware: every Buy/Strong Buy (or
              Sell/Strong Sell) candidate that week on the side it was actually rated for, blocked rows included, no
              gates or Strong-only filter, combined into one dollar-neutral book the same way Portfolio is — so the
              gap versus Portfolio isolates what the gating/tiering itself is buying you, given the model's own long/
              short calls. Its "−" is the usual long-short trading sense (long this book, short that one), not a
              literal subtraction: short-side returns are already POSITION P&amp;L (sign flipped so a positive
              number means the short worked), so the combined figure is arithmetically a SUM of the two already-
              signed series. Every number here is the <strong>current model</strong> — that week's
              factor columns re-scored with today's scoring.py and gates (see modules/backtest.py's own
              _rescore_current_model for exactly what that can and can't reconstruct), not the rating the snapshot
              actually shipped with that week.
            </p>
          </section>

          <section className="target-section">
            <h2 className="section-heading">By sector — forward 5-trading-day P&amp;L (equal weight)</h2>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th className="col-left">Sector</th>
                    <th className="num" title="Compounded across the WHOLE backtest, every week ever scored -- not limited to the page of weeks shown below">
                      Compounded
                    </th>
                    {pagedWeeks.map((w) => (
                      <th key={w.week} className="num">
                        {fmtWeek(w.week)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {sectorRows.map((r) => {
                    const compounded = compoundReturn(weeks.map((w) => r.byWeek[w.week]?.return))
                    return (
                      <tr key={r.sector}>
                        <td className="col-left">
                          {r.sector}
                          {fmtN(avgCount(weeks.map((w) => r.byWeek[w.week])))}
                        </td>
                        <td className={`num ${signClass(compounded)}`}>{fmtPct(compounded)}</td>
                        {pagedWeeks.map((w) => {
                          const c = r.byWeek[w.week]
                          return (
                            <td key={w.week} className={`num ${signClass(c?.return ?? null)}`} title={c?.count ? `${Math.round(c.count * 100) / 100} names` : undefined}>
                              {fmtPct(c?.return ?? null)}
                              {fmtCellN(c?.count)}
                            </td>
                          )
                        })}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <p className="dataset-note">
              Same current-model, position-signed P&amp;L as the table above (positive always means the pick worked,
              long or short), pooled into the broad Yahoo-style sector groups (SectorFilter/Positions' own grouping)
              instead of long/short — restricted to the gated Strong Buy long leg + gated Strong Sell short leg only
              (the Portfolio row's own population), not every non-blocked group: long_buy/short_sell/hold are real
              ratings but were never actual positions here, and hold especially (~63% of the universe by count) would
              otherwise swamp the real signal with untraded noise. SPY's own short leg has no per-ticker/sector row
              (it's a daily-series overlay, not a ticker) and keeps reporting through the Portfolio (Long Strong Buy
              − Short SPY) row above, unaffected by this table. "Growth" is an extra row, not a real sector group —
              scoring.is_growth_cohort (revenueGrowth &gt; 20% AND negative current EV/EBITDA) cuts ACROSS the real
              sectors, so a ticker contributes to both its own sector row AND Growth, full weight on each, rather
              than splitting between them. Rows sorted by compounded return, best first.
            </p>
          </section>

          {(blockedReasons.long.length > 0 || blockedReasons.short.length > 0) && (
            <section className="target-section">
              <h2 className="section-heading">Why blocked — by gate reason</h2>
              <p className="dataset-note">
                Breaks each *_blocked group down by the SPECIFIC gate that fired, so an underperforming (or
                outperforming) blocked group can be traced to one rule instead of "some unspecified mix." A row can
                fail more than one gate at once, so counts here don't sum back to the Long/Short blocked group's own
                count above.
              </p>
              {(['long', 'short'] as const).map((side) =>
                blockedReasons[side].length > 0 ? (
                  <div className="table-wrap" key={side}>
                    <table>
                      <thead>
                        <tr>
                          <th className="col-left">{side === 'long' ? 'Long blocked' : 'Short blocked'} — reason</th>
                          <th className="num" title="Compounded across the WHOLE backtest, every week ever scored -- not limited to the page of weeks shown below">
                            Compounded
                          </th>
                          {pagedWeeks.map((w) => (
                            <th key={w.week} className="num">
                              {fmtWeek(w.week)}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {blockedReasons[side].map((reason) => {
                          const compounded = compoundReturn(
                            weeks.map((w) => w.currentModel.blockedBreakdown[side]?.[reason]?.return)
                          )
                          return (
                            <tr key={reason}>
                              <td className="col-left">
                                {GATE_REASON_LABEL[reason]}
                                {fmtN(avgCount(weeks.map((w) => w.currentModel.blockedBreakdown[side]?.[reason])))}
                              </td>
                              <td className={`num ${signClass(compounded)}`}>{fmtPct(compounded)}</td>
                              {pagedWeeks.map((w) => {
                                const c = w.currentModel.blockedBreakdown[side]?.[reason]
                                return (
                                  <td key={w.week} className={`num ${signClass(c?.return ?? null)}`} title={c?.count ? `${c.count} names` : undefined}>
                                    {fmtPct(c?.return ?? null)}
                                    {fmtCellN(c?.count)}
                                  </td>
                                )
                              })}
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </div>
                ) : null
              )}
            </section>
          )}

          <section className="target-section">
            <h2 className="section-heading">Candidates — weekly P&amp;L</h2>
            <div className="candidates-filters">
              <input
                type="search"
                className="candidates-ticker-search"
                placeholder="Filter by symbol…"
                value={tickerSearch}
                onChange={(e) => setTickerSearch(e.target.value)}
              />
            </div>
            <div className="tab-bar">
              {(['all', ...GROUPS, 'restricted_2'] as const).map((g) => (
                <button
                  key={g}
                  type="button"
                  className={`tab-btn${groupFilter === g ? ' active' : ''}`}
                  onClick={() => setGroupFilter(g)}
                >
                  {g === 'all'
                    ? `All (${tickerRows.length})`
                    : g === 'restricted_2'
                      ? `2.5% Portfolio (${tickerRows.filter(isRestricted2).length})`
                      : GROUP_LABEL[g]}
                </button>
              ))}
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th className="col-left">Ticker</th>
                    <th className="col-left">Group</th>
                    <th className="col-left">Blocked by</th>
                    <th className="col-left">Rating</th>
                    <th className="num" title="Compounded across every week this ticker has a return for -- product of (1+return), not the simple sum">
                      Compounded
                    </th>
                    {pagedWeeks.map((w) => (
                      <th key={w.week}>{fmtWeek(w.week)}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {visibleRows.map((r) => {
                    // Blocked weeks excluded from Compounded -- no real
                    // position was taken that week, so it shouldn't count
                    // as a realized leg of the trade sequence (see
                    // tickerRows' own blockedWeeks comment above).
                    const compounded = compoundReturn(weeks.map((w) => (r.blockedWeeks.has(w.week) ? undefined : r.byWeek[w.week])))
                    return (
                      <tr key={r.ticker}>
                        <td className="col-left">
                          <a
                            href={`#/asset/${encodeURIComponent(r.ticker)}`}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="ticker-link"
                          >
                            {r.ticker}
                          </a>
                        </td>
                        <td className={`col-left ${GROUP_CLASS[r.group]}`}>{effectiveGroupLabel(r.group, r.pct)}</td>
                        <td className="col-left">
                          {r.blockedBy.length ? r.blockedBy.map((g) => GATE_REASON_LABEL[g]).join(', ') : '—'}
                        </td>
                        <td className="col-left">{r.rating}</td>
                        <td className={`num ${signClass(compounded)}`}>{fmtPct(compounded)}</td>
                        {pagedWeeks.map((w) => {
                          const v = r.byWeek[w.week]
                          const blocked = r.blockedWeeks.has(w.week)
                          return (
                            <td
                              key={w.week}
                              className={`num ${blocked ? 'cell-blocked' : signClass(v)}`}
                              title={blocked ? 'Blocked that week -- not counted as a real position, excluded from Compounded' : undefined}
                            >
                              {v === undefined ? '—' : blocked ? `(${fmtPct(v)})` : fmtPct(v)}
                            </td>
                          )
                        })}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </section>
        </Fragment>
      )}
    </div>
  )
}


import { useEffect, useState, type ReactNode } from 'react'
import { belowOneClass, inversePctThresholdClass, meanReversionClass, momentumClass, rangeClass, targetClass } from '../colorRules'
import { parseCSV } from '../csv'
import { earningsUrgencyClass, fmtEarningsDate, useNowTick } from '../earnings'
import { IB_NEWS_ARTICLE_URL, IB_NEWS_URL, IB_SCORE_HISTORY_URL, IB_SECTORS_URL, IB_SET_SECTOR_URL, IB_SYMBOLS_URL } from '../ibStream'
import type { AssetInfo, CandlePoint, Holder, MonteCarloResult, NewsArticle, PricePoint, ScorePercentilePoint } from '../interfaces/IAssetView'
import { SENTIMENT_LABEL, fmtNewsTime, importanceStars, importanceTitle, sentimentClass } from '../news'
import { computeShortInterestRanks, computeShortVolumeRatioRank, IMPLIED_PE_MIN_EPS_FRACTION, ratingClass, toNum } from '../screenerFactors'
import { getSectorGroup } from '../sectorGroups'
import CandlestickChart from '../components/CandlestickChart'
import PriceChart from '../components/PriceChart'
import ScorePercentileChart from '../components/ScorePercentileChart'
import SimPriceRangeChart from '../components/SimPriceRangeChart'

// symbols.json's curated weighted industry split (main.load_sectors/
// apply_sector_overrides, ib_server.py's set-sector endpoint) -- weights
// sum to 1.0; a single-industry ticker is just a one-element list. Kept in
// sync with AssetsView.tsx's own identical interface (no shared types
// module between the two pages for a 2-field shape this small).
interface SectorEntry {
  industry: string
  weight: number
}

// Fields already surfaced in one of the curated cards above — kept out of
// the raw field dump at the bottom so nothing shows twice.
const USED_FIELDS = new Set([
  'ask',
  'averageAnalystRating',
  'bid',
  'currentPrice',
  'currentRatio',
  'debtToEquity',
  'dividendYield',
  'earningsTimestampStart',
  'earningsTimestampEnd',
  'isEarningsDateEstimate',
  'ebitdaMargins',
  'enterpriseToEbitda',
  'enterpriseToRevenue',
  'epsCurrentYear',
  'forwardEps',
  'forwardPE',
  'longBusinessSummary',
  'numberOfAnalystOpinions',
  'operatingMargins',
  'pegRatio',
  'priceEpsCurrentYear',
  'priceToBook',
  'profitMargins',
  'quickRatio',
  'regularMarketPrice',
  'returnOnAssets',
  'returnOnEquity',
  'revenueGrowth',
  'revenuePerShare',
  'sharesOutstanding',
  'shortPercentOfFloat',
  'shortRatio',
  'targetHighPrice',
  'targetLowPrice',
  'targetMeanPrice',
  'targetMedianPrice',
  'trailingEps',
  'trailingPE',
  'trailingPegRatio',
])

function fmtValue(v: unknown): string {
  if (v === null || v === undefined || v === '') return '—'
  if (typeof v === 'boolean') return v ? 'true' : 'false'
  if (typeof v === 'number') return Number.isInteger(v) ? v.toLocaleString() : v.toFixed(4)
  return String(v)
}

function fmtPrice(v: unknown): string {
  if (typeof v !== 'number') return '—'
  return '$' + v.toFixed(2)
}

function fmtPct(v: unknown): string {
  if (typeof v !== 'number') return '—'
  return (v * 100).toFixed(1) + '%'
}


function fmtNum(v: unknown): string {
  if (typeof v !== 'number') return '—'
  return v.toFixed(2)
}

// debtToEquity/dividendYield come from yfinance already in percentage units
// (e.g. 29.9 means 29.9%), unlike ebitdaMargins/revenueGrowth/etc which are
// fractions — no *100 here.
function fmtPctRaw(v: unknown): string {
  if (typeof v !== 'number') return '—'
  return v.toFixed(2) + '%'
}

function fmtMoney(v: number): string {
  return '$' + v.toLocaleString(undefined, { maximumFractionDigits: 0 })
}

// Compact $B/$M for the Eulerpool revenue table -- fmtMoney's full digit
// string (e.g. "$250,580,700,000") is fine for a 13F position value but
// unreadable for a company-wide revenue figure.
function fmtBig(v: number | null | undefined): string {
  if (typeof v !== 'number') return '—'
  const abs = Math.abs(v)
  if (abs >= 1e9) return '$' + (v / 1e9).toFixed(2) + 'B'
  if (abs >= 1e6) return '$' + (v / 1e6).toFixed(1) + 'M'
  return fmtMoney(v)
}

// YoY growth between two consecutive Eulerpool consensus figures (revenue
// or EPS) -- null if either side is missing/non-positive (a growth % off
// a zero or negative base isn't meaningful).
function fmtGrowth(from: number | null | undefined, to: number | null | undefined): string {
  if (typeof from !== 'number' || typeof to !== 'number' || from <= 0) return '—'
  return fmtPct(to / from - 1)
}

function fmtShares(v: number): string {
  return v.toLocaleString()
}

// 13F holdings are as of the prior quarter's report date, not today's
// actual share count -- a real, if slightly lagged, ownership estimate,
// not a live figure. sharesOutstanding comes from the same raw_data.json
// (yfinance) this whole page already loads, not a second fetch.
function fmtPctOwned(shares: number, sharesOutstanding: unknown): string {
  if (typeof sharesOutstanding !== 'number' || !sharesOutstanding) return '—'
  return ((shares / sharesOutstanding) * 100).toFixed(2) + '%'
}

function Stat({ label, value, valueClass }: { label: string; value: string; valueClass?: string }) {
  return (
    <div className="asset-stat">
      <span className={`n num${valueClass ? ` ${valueClass}` : ''}`}>{value}</span>
      <span className="l">{label}</span>
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="asset-card">
      <h2>{title}</h2>
      <div className="asset-stat-grid">{children}</div>
    </div>
  )
}

// Fetches url (a {ticker: T} JSON file) and returns this ticker's entry,
// or null while loading/missing/not covering this ticker. A missing file
// (e.g. ib_server.py hasn't finished its candlestick fetch yet, or
// the 13F holders fetch hasn't been run) is treated the same as "no data
// for this ticker" — best-effort, never blocks or errors out the rest of
// the page.
function useTickerSeries<T>(url: string, ticker: string): T | null {
  const [state, setState] = useState<{ ticker: string | null; series: T | null }>({ ticker: null, series: null })
  useEffect(() => {
    let cancelled = false
    fetch(url)
      .then((r) => {
        const isJson = (r.headers.get('content-type') || '').includes('json')
        if (!r.ok || !isJson) throw new Error('missing')
        return r.json()
      })
      .then((all) => {
        if (!cancelled) setState({ ticker, series: all[ticker] || null })
      })
      .catch(() => {
        if (!cancelled) setState({ ticker, series: null })
      })
    return () => {
      cancelled = true
    }
  }, [url, ticker])
  return state.ticker === ticker ? state.series : null
}

// data/eulerpool/forward_eps.json's per-ticker entry (see
// modules.eulerpool.fetch_forward_eps) -- Eulerpool's OWN raw consensus,
// not this app's blended forwardEps/eulerRevGrowth1y figures shown
// elsewhere on this page (modules.derive.reconcile_forward_eps blends
// fwdEps0y/1y 50/50 with yfinance's own before those land in
// sorted_screen.csv -- these are the pre-blend Eulerpool numbers).
interface ForwardEstimates {
  fwdEps0y: number | null
  fwdEps1y: number | null
  fwdEps2y: number | null
  fwdRevenue0y: number | null
  fwdRevenue1y: number | null
  fwdRevenue2y: number | null
}

// data/eulerpool/eps_estimates.json / revenue_estimates.json -- both
// {period (ISO fiscal-year-end date): value}, ONLY already-completed
// fiscal years (see modules.eulerpool.fetch_eps_estimates). Picks the
// most recent one as "last FY actual" -- ISO dates sort correctly as
// plain strings, so the max key is the latest completed year.
function latestPeriodValue(byPeriod: Record<string, number> | null): number | null {
  if (!byPeriod) return null
  const periods = Object.keys(byPeriod)
  if (!periods.length) return null
  const latest = periods.reduce((a, b) => (b > a ? b : a))
  return byPeriod[latest] ?? null
}

// Eulerpool's own revenue/EPS consensus -- last completed fiscal year
// (actual) through 2 years out (consensus), plus YoY growth computed
// between each consecutive pair -- explicit instruction, placed after the
// simulation chart. "Last FY" anchors the first growth number to a real
// completed year rather than starting the table mid-stream at "this FY."
// 1y/2y have no yfinance counterpart to blend against (see
// modules.eulerpool.fetch_forward_eps's own docstring), so unlike
// forwardEps/eulerRevGrowth1y elsewhere on this page, every number here
// is Eulerpool's alone.
function EulerpoolEstimatesPanel({
  est,
  lastFyEps,
  lastFyRevenue,
}: {
  est: ForwardEstimates
  lastFyEps: number | null
  lastFyRevenue: number | null
}) {
  return (
    <div className="asset-card">
      <h2>Estimates</h2>
      <table>
        <thead>
          <tr>
            <th className="col-left"> </th>
            <th>Last FY</th>
            <th>This FY</th>
            <th>Next FY</th>
            <th>FY+2</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td className="col-left">Revenue</td>
            <td className="num">{fmtBig(lastFyRevenue)}</td>
            <td className="num">{fmtBig(est.fwdRevenue0y)}</td>
            <td className="num">{fmtBig(est.fwdRevenue1y)}</td>
            <td className="num">{fmtBig(est.fwdRevenue2y)}</td>
          </tr>
          <tr>
            <td className="col-left">Revenue growth (YoY)</td>
            <td className="num">—</td>
            <td className="num">{fmtGrowth(lastFyRevenue, est.fwdRevenue0y)}</td>
            <td className="num">{fmtGrowth(est.fwdRevenue0y, est.fwdRevenue1y)}</td>
            <td className="num">{fmtGrowth(est.fwdRevenue1y, est.fwdRevenue2y)}</td>
          </tr>
          <tr>
            <td className="col-left">EPS</td>
            <td className="num">{fmtPrice(lastFyEps)}</td>
            <td className="num">{fmtPrice(est.fwdEps0y)}</td>
            <td className="num">{fmtPrice(est.fwdEps1y)}</td>
            <td className="num">{fmtPrice(est.fwdEps2y)}</td>
          </tr>
          <tr>
            <td className="col-left">EPS growth (YoY)</td>
            <td className="num">—</td>
            <td className="num">{fmtGrowth(lastFyEps, est.fwdEps0y)}</td>
            <td className="num">{fmtGrowth(est.fwdEps0y, est.fwdEps1y)}</td>
            <td className="num">{fmtGrowth(est.fwdEps1y, est.fwdEps2y)}</td>
          </tr>
        </tbody>
      </table>
    </div>
  )
}

// holders: data/sec/13f/institutional_holders.json's per-ticker array (see
// sec_edgar.py's fetch_13f_holdings) -- top MAX_HOLDERS_PER_TICKER
// institutions by common-stock position value, current 13F quarter only,
// sorted descending by valueUsd already. Put/Call columns are options
// exposure reported separately on the same 13F (never summed into Shares
// -- see sec_edgar.py's module docstring for why a Put/Call row can't be
// read as bullish/bearish, only "this filer disclosed exposure of this
// type"); a filer can show a Put or Call count with 0 Shares if its only
// position in this ticker is options.
function HoldersPanel({ holders, sharesOutstanding }: { holders: Holder[]; sharesOutstanding: unknown }) {
  return (
    <div className="asset-card">
      <h2>Institutional Holders</h2>
      <table>
        <thead>
          <tr>
            <th className="col-left">Institution</th>
            <th>Value</th>
            <th>Shares</th>
            <th>Put</th>
            <th>Call</th>
            <th>% Owned</th>
          </tr>
        </thead>
        <tbody>
          {holders.map((h) => (
            <tr key={h.name}>
              <td className="col-left col-name">{h.name}</td>
              <td className="num">{fmtMoney(h.valueUsd)}</td>
              <td className="num">{fmtShares(h.shares)}</td>
              <td className="num">{h.putShares ? fmtShares(h.putShares) : '—'}</td>
              <td className="num">{h.callShares ? fmtShares(h.callShares) : '—'}</td>
              <td className="num">{fmtPctOwned(h.shares, sharesOutstanding)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

const NEWS_PAGE_SIZE = 10

// One headline, lazily expandable to its full article body. Body text
// isn't fetched up front for every headline (IB's reqNewsArticle is a
// per-article request, subject to the same undocumented pacing budget as
// the headline fetch itself — see IBApp.get_news_article_async) — only
// when a user actually clicks a headline does GET /api/news/article go
// fetch and cache it, in state keyed by articleId so re-collapsing and
// re-expanding the same headline doesn't refetch.
function NewsItem({ ticker, article }: { ticker: string; article: NewsArticle }) {
  const [body, setBody] = useState<{ open: boolean; text: string | null; error: string | null; loading: boolean }>({
    open: false,
    text: null,
    error: null,
    loading: false,
  })

  function toggle() {
    if (!body.open) {
      if (body.text === null && !body.loading && !body.error) {
        setBody({ open: true, text: null, error: null, loading: true })
        fetch(`${IB_NEWS_ARTICLE_URL}?ticker=${encodeURIComponent(ticker)}&articleId=${encodeURIComponent(article.articleId)}`)
          .then((r) => {
            if (!r.ok) throw new Error(`${r.status} ${r.statusText}`)
            return r.json()
          })
          .then((data) => {
            if (data.error) throw new Error(data.error)
            setBody({ open: true, text: data.text || 'No article body available.', error: null, loading: false })
          })
          .catch((e) => setBody({ open: true, text: null, error: e.message, loading: false }))
      } else {
        setBody((b) => ({ ...b, open: true }))
      }
    } else {
      setBody((b) => ({ ...b, open: false }))
    }
  }

  return (
    <li className="news-item">
      <span className={`news-sentiment ${sentimentClass(article.sentiment)}`}>
        {(article.sentiment !== null && (SENTIMENT_LABEL as Record<number, string>)[article.sentiment]) || '—'}
      </span>
      <span className="news-headline news-headline-expandable" onClick={toggle}>
        {article.importance ? (
          <span className="news-importance-stars" title={importanceTitle(article.importance)}>
            {importanceStars(article.importance)}{' '}
          </span>
        ) : null}
        {article.headline}
      </span>
      <span className="news-meta">
        {article.provider} · {fmtNewsTime(article.time)}
      </span>
      {body.open && (
        <div className="news-body">
          {body.loading && 'Loading article…'}
          {body.error && `Couldn't load article — ${body.error}`}
          {body.text}
        </div>
      )}
    </li>
  )
}

// articles: [{articleId, time, provider, headline, sentiment}, ...] from
// GET /api/news (ib_server.py) — best-effort live overlay, same
// contract as useTickerSeries' other callers (missing server/no news for
// this ticker just means this card doesn't render, not a load error).
function NewsPanel({ ticker, articles }: { ticker: string; articles: NewsArticle[] }) {
  const [page, setPage] = useState(0)
  const pageCount = Math.max(1, Math.ceil(articles.length / NEWS_PAGE_SIZE))
  // Clamped rather than reset-on-change: a ticker switch remounts this
  // component fresh (Asset's key is the ticker), so there's no stale-page
  // case to guard against here — just a background refresh shrinking the
  // article count out from under the current page.
  const currentPage = Math.min(page, pageCount - 1)
  const paged = articles.slice(currentPage * NEWS_PAGE_SIZE, (currentPage + 1) * NEWS_PAGE_SIZE)

  return (
    <div className="asset-card">
      <h2>News</h2>
      <ul className="news-list">
        {paged.map((a) => (
          <NewsItem key={a.articleId} ticker={ticker} article={a} />
        ))}
      </ul>
      {articles.length > NEWS_PAGE_SIZE && (
        <div className="pagination">
          <button type="button" onClick={() => setPage(currentPage - 1)} disabled={currentPage === 0}>
            Prev
          </button>
          <span className="pagination-info">
            Page {currentPage + 1} of {pageCount}
          </span>
          <button type="button" onClick={() => setPage(currentPage + 1)} disabled={currentPage >= pageCount - 1}>
            Next
          </button>
        </div>
      )}
    </div>
  )
}

// fmtHourlyAxisDate/fmtDailyAxisDate: IBApp.get_ib_historical_bars formats
// every bar's date as "%Y-%m-%d %H:%M:%S" — daily bars just carry
// 00:00:00 (a bare datetime.date has no time component, see IBApp.py), so
// both series use the same parseable string shape and only the display
// formatting differs.
function fmtHourlyAxisDate(raw: string): string {
  const d = new Date(raw.replace(' ', 'T'))
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric' })
}

function fmtDailyAxisDate(raw: string): string {
  const d = new Date(raw.replace(' ', 'T'))
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

export default function AssetView({ ticker }: { ticker: string }) {
  // result.ticker tracks which ticker result.info/error belong to, so a
  // ticker change is treated as loading (rather than flashing the previous
  // ticker's data) without resetting state synchronously inside the effect.
  const [result, setResult] = useState<{ ticker: string | null; info: AssetInfo | 'notfound' | null; error: string | null }>({
    ticker: null,
    info: null,
    error: null,
  })
  // Live current instant — see useNowTick — so the earnings stat's
  // urgency color (earningsUrgencyClass) stays accurate as real time
  // passes, not just when raw_data.json happens to be refetched.
  const now = useNowTick()
  const [tab, setTab] = useState<'overview' | 'holders' | 'news' | 'properties'>('overview')

  // The fixed industry list for the sector-edit dropdown (GET /api/sectors,
  // ib_server.py -- modules.sector_groups.EXACT's own keys) -- fetched once,
  // not per-ticker.
  const [sectorOptions, setSectorOptions] = useState<string[]>([])
  useEffect(() => {
    let cancelled = false
    fetch(IB_SECTORS_URL)
      .then((r) => (r.ok ? r.json() : { sectors: [] }))
      .then((d) => {
        if (!cancelled) setSectorOptions(Array.isArray(d.sectors) ? d.sectors : [])
      })
      .catch(() => {
        if (!cancelled) setSectorOptions([])
      })
    return () => {
      cancelled = true
    }
  }, [])
  // This ticker's CURATED weighted industry split, straight from
  // symbols.json (GET /api/symbols -- main.load_sectors/apply_sector_
  // overrides' own "sectors" field) -- fetched per-ticker so the editor
  // can show/restore every existing entry, not just the single primary
  // industry sorted_screen.csv's `sector` column carries (see `sector`
  // below, from the momentum/CSV fetch).
  const [curatedSectors, setCuratedSectors] = useState<{ ticker: string | null; entries: SectorEntry[] | null }>({
    ticker: null,
    entries: null,
  })
  useEffect(() => {
    let cancelled = false
    fetch(IB_SYMBOLS_URL)
      .then((r) => (r.ok ? r.json() : { symbols: [] }))
      .then((d) => {
        if (cancelled) return
        const rows: { symbol?: string; sectors?: SectorEntry[] }[] = Array.isArray(d.symbols) ? d.symbols : []
        const row = rows.find((r) => (r.symbol || '').toUpperCase() === ticker.toUpperCase())
        setCuratedSectors({ ticker, entries: row?.sectors || null })
      })
      .catch(() => {
        if (!cancelled) setCuratedSectors({ ticker, entries: null })
      })
    return () => {
      cancelled = true
    }
  }, [ticker])

  const [sectorEditing, setSectorEditing] = useState(false)
  const [sectorSaving, setSectorSaving] = useState(false)
  const [sectorError, setSectorError] = useState<string | null>(null)
  // Draft rows while editing -- weight kept as a STRING (whole percent,
  // e.g. "60") since it's a live-typed input, parsed back to a 0-1
  // fraction only on save.
  const [sectorDraft, setSectorDraft] = useState<{ industry: string; weight: string }[]>([])
  // Local override of the curated entries once a save succeeds, so the
  // page reflects the change immediately rather than waiting on the next
  // main.py recalc (which rewrites sorted_screen.csv) or a re-fetch of
  // /api/symbols.
  const [sectorOverride, setSectorOverride] = useState<{ ticker: string | null; entries: SectorEntry[] | null }>({
    ticker: null,
    entries: null,
  })

  useEffect(() => {
    let cancelled = false
    fetch('/raw_data.json')
      .then((r) => {
        // A missing raw_data.json falls back to index.html (200, text/html)
        // under Vite's dev/preview servers rather than a real 404, so check
        // content-type instead of just r.ok.
        const isJson = (r.headers.get('content-type') || '').includes('json')
        if (!r.ok || !isJson) throw new Error('missing')
        return r.json()
      })
      .then((all) => {
        if (!cancelled) setResult({ ticker, info: all[ticker] || 'notfound', error: null })
      })
      .catch((e) => {
        if (cancelled) return
        setResult(
          e.message === 'missing'
            ? { ticker, info: 'notfound', error: null }
            : { ticker, info: null, error: e.message }
        )
      })
    return () => {
      cancelled = true
    }
  }, [ticker])

  // Four distinct, best-effort series — each may not exist yet (or not
  // cover this ticker) without blocking or erroring out the rest of the page.
  const priceHistory = useTickerSeries<PricePoint[]>('/price_history.json', ticker)
  const hourlyHistory = useTickerSeries<CandlePoint[]>('/price_history_hourly.json', ticker)
  const dailyHistory3mo = useTickerSeries<CandlePoint[]>('/price_history_daily_3mo.json', ticker)
  const holders = useTickerSeries<Holder[]>('/sec/13f/institutional_holders.json', ticker)
  const fwdEstimates = useTickerSeries<ForwardEstimates>('/forward_eps.json', ticker)
  const epsHistory = useTickerSeries<Record<string, number>>('/eps_estimates.json', ticker)
  const revenueHistory = useTickerSeries<Record<string, number>>('/revenue_estimates.json', ticker)
  // Live from ib_server.py (GET /api/news), not a static build
  // artifact — same best-effort contract as the series above, just a
  // different (absolute, cross-origin) URL.
  const news = useTickerSeries<NewsArticle[]>(IB_NEWS_URL, ticker)

  // GET /api/score-history?ticker=... (ib_server.py) -- one point per
  // dated snapshot in data/output/history/ this ticker was scored in (see
  // ib_server.py's _read_score_history). Not a {ticker: T} map like the
  // useTickerSeries callers above -- the ticker is a query param, not a
  // key -- so this gets its own small fetch effect instead.
  const [scoreHistory, setScoreHistory] = useState<{ ticker: string | null; series: ScorePercentilePoint[] | null }>({
    ticker: null,
    series: null,
  })
  useEffect(() => {
    let cancelled = false
    fetch(`${IB_SCORE_HISTORY_URL}?ticker=${encodeURIComponent(ticker)}`)
      .then((r) => (r.ok ? r.json() : []))
      .then((rows: ScorePercentilePoint[]) => {
        if (!cancelled) setScoreHistory({ ticker, series: Array.isArray(rows) ? rows : [] })
      })
      .catch(() => {
        if (!cancelled) setScoreHistory({ ticker, series: null })
      })
    return () => {
      cancelled = true
    }
  }, [ticker])
  const scorePercentileHistory = scoreHistory.ticker === ticker ? scoreHistory.series : null

  // momentum/meanReversion/rating (see scoring.py's momentum_rank/
  // mean_reversion_rank and score_rows' own rating bucketing) only live
  // in sorted_screen.csv, not raw_data.json's yfinance payload -- a
  // separate CSV fetch, same best-effort "missing just means missing"
  // contract as the JSON series above via useTickerSeries, just not that
  // hook since this file is CSV, not a {ticker: T} JSON map.
  const [momentum, setMomentum] = useState<{
    ticker: string | null
    momentum: number | null
    meanReversion: number | null
    rating: string | null
    eulerRevGrowth1y: number | null
    blendedForwardEps: number | null
    shortIntRank: number | null
    shortVolumeRatioRank: number | null
    sector: string | null
  }>({
    ticker: null,
    momentum: null,
    meanReversion: null,
    rating: null,
    eulerRevGrowth1y: null,
    blendedForwardEps: null,
    shortIntRank: null,
    shortVolumeRatioRank: null,
    sector: null,
  })
  useEffect(() => {
    let cancelled = false
    fetch('/sorted_screen.csv')
      .then((r) => (r.ok ? r.text() : ''))
      .then((text) => {
        if (cancelled) return
        const rows = parseCSV(text)
        const row = rows.find((r) => r.ticker === ticker)
        setMomentum({
          ticker,
          momentum: toNum(row?.momentum),
          meanReversion: toNum(row?.meanReversion),
          rating: row?.rating || null,
          // Eulerpool's own forward revenue-growth consensus (see
          // modules.derive.reconcile_forward_eps) -- CSV-only, not part of
          // raw_data.json's yfinance payload the rest of `info` comes
          // from, so it rides along on this same sorted_screen.csv fetch
          // rather than a fifth one just for one field.
          eulerRevGrowth1y: toNum(row?.eulerRevGrowth1y),
          // forwardEps here is the POST-BLEND figure (50/50 yfinance/
          // Eulerpool, see modules.derive.reconcile_forward_eps) --
          // info.forwardEps below is raw_data.json's unblended yfinance
          // value, so this rides along on the same CSV fetch rather than
          // overwriting that field, and is used only to derive the
          // implied "Fwd PE (blend)" stat below.
          blendedForwardEps: toNum(row?.forwardEps),
          // Same 2-leg blended short-interest rank (pctOfFloat/
          // changePercent) ScreenerView.tsx's own Subrank shows (see
          // screenerFactors.computeShortInterestRanks' own docstring) --
          // needs the FULL row set (a cross-sectional rank, not a
          // per-ticker value), which is why this fetch parses every row
          // rather than just this ticker's. shortVolumeRatioRank/
          // daysToCoverRank are the separate standalone factors split out
          // of this one.
          shortIntRank: computeShortInterestRanks(rows).get(ticker) ?? null,
          shortVolumeRatioRank: computeShortVolumeRatioRank(rows).get(ticker) ?? null,
          // The CURATED industry (main.apply_sector_overrides' own
          // symbols.json "sector" field when set, else yfinance's live
          // `industry`) -- what scoring/sector-relative-strength/the
          // Screener actually use, not info.industry below (raw_data.
          // json's unoverridden yfinance value).
          sector: row?.sector || null,
        })
      })
      .catch(() => {
        if (!cancelled) {
          setMomentum({
            ticker,
            momentum: null,
            meanReversion: null,
            rating: null,
            eulerRevGrowth1y: null,
            blendedForwardEps: null,
            shortIntRank: null,
            shortVolumeRatioRank: null,
            sector: null,
          })
        }
      })
    return () => {
      cancelled = true
    }
  }, [ticker])
  const {
    momentum: ltMomentum,
    meanReversion: stMomentum,
    rating,
    eulerRevGrowth1y,
    blendedForwardEps,
    shortIntRank,
    shortVolumeRatioRank,
    sector,
  } = momentum.ticker === ticker
    ? momentum
    : {
        momentum: null,
        meanReversion: null,
        rating: null,
        eulerRevGrowth1y: null,
        blendedForwardEps: null,
        shortIntRank: null,
        shortVolumeRatioRank: null,
        sector: null,
      }

  // Precedence: a just-saved override (this session) > symbols.json's own
  // curated "sectors" list (fetched above) > sorted_screen.csv's single
  // `sector` column (the live-yfinance fallback every ticker without a
  // curated entry still gets, wrapped as a one-element 100%-weight list
  // so the editor always has at least one row to show/start from).
  const displayedEntries: SectorEntry[] =
    sectorOverride.ticker === ticker && sectorOverride.entries
      ? sectorOverride.entries
      : curatedSectors.ticker === ticker && curatedSectors.entries
        ? curatedSectors.entries
        : sector
          ? [{ industry: sector, weight: 1 }]
          : []

  function startSectorEdit() {
    setSectorDraft(
      (displayedEntries.length ? displayedEntries : [{ industry: '', weight: 1 }]).map((e) => ({
        industry: e.industry,
        weight: String(Math.round(e.weight * 100)),
      }))
    )
    setSectorError(null)
    setSectorEditing(true)
  }

  function addSectorDraftRow() {
    setSectorDraft((rows) => [...rows, { industry: '', weight: '0' }])
  }

  function removeSectorDraftRow(i: number) {
    setSectorDraft((rows) => rows.filter((_, idx) => idx !== i))
  }

  function updateSectorDraftRow(i: number, patch: Partial<{ industry: string; weight: string }>) {
    setSectorDraft((rows) => rows.map((r, idx) => (idx === i ? { ...r, ...patch } : r)))
  }

  const sectorDraftWeightPct = sectorDraft.reduce((sum, r) => sum + (Number(r.weight) || 0), 0)

  function saveSector() {
    const entries = sectorDraft
      .filter((r) => r.industry)
      .map((r) => ({ industry: r.industry, weight: (Number(r.weight) || 0) / 100 }))
    if (!entries.length) {
      setSectorError('Pick at least one industry')
      return
    }
    const total = entries.reduce((sum, e) => sum + e.weight, 0)
    if (Math.abs(total - 1) > 0.005) {
      setSectorError(`Weights must sum to 100% (currently ${Math.round(total * 100)}%)`)
      return
    }
    setSectorSaving(true)
    setSectorError(null)
    fetch(IB_SET_SECTOR_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ symbol: ticker, sectors: entries }),
    })
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        if (d.error) {
          setSectorError(d.error)
          return
        }
        setSectorOverride({ ticker, entries: Array.isArray(d.sectors) ? d.sectors : null })
        setSectorEditing(false)
      })
      .catch(() => setSectorError('Failed to save sector'))
      .finally(() => setSectorSaving(false))
  }

  // data/output/simulations.json's own per-ticker simulation result (see
  // modules/simulations.py) -- an ARRAY (one entry per attempted ticker,
  // either a full result or just {ticker, error} when required input
  // data was missing), not the {ticker: T} shape useTickerSeries expects,
  // so a dedicated fetch + .find(), same pattern as the momentum/
  // sorted_screen.csv fetch above.
  const [simResult, setSimResult] = useState<{ ticker: string | null; sim: MonteCarloResult | null }>({
    ticker: null,
    sim: null,
  })
  useEffect(() => {
    let cancelled = false
    fetch('/simulations.json')
      .then((r) => (r.ok ? r.json() : []))
      .then((rows: MonteCarloResult[]) => {
        if (cancelled) return
        const row = rows.find((r) => r.ticker === ticker)
        setSimResult({ ticker, sim: row && !row.error ? row : null })
      })
      .catch(() => {
        if (!cancelled) setSimResult({ ticker, sim: null })
      })
    return () => {
      cancelled = true
    }
  }, [ticker])
  const sim = simResult.ticker === ticker ? simResult.sim : null

  const { info, error } = result.ticker === ticker ? result : { info: null, error: null }
  const loaded = !error && info && info !== 'notfound'
  const fields = loaded
    ? Object.entries(info)
        .filter(([k]) => !USED_FIELDS.has(k))
        .sort((a, b) => a[0].localeCompare(b[0]))
    : null
  const lastPrice = loaded ? (info.currentPrice ?? info.regularMarketPrice) : null
  // Implied Fwd PE off the BLENDED forward EPS (blendedForwardEps, see the
  // sorted_screen.csv fetch above) rather than yfinance's own unblended
  // forwardEps info.forwardPE is computed from -- this project's own
  // number, not a copy of a ratio yfinance already publishes.
  //
  // Negative/zero EPS -> 'N/M' (not meaningful), standard convention for
  // a P/E with no real earnings base -- confirmed live, CIFR blends
  // yfinance's own +0.217 fwdEps1y with Eulerpool's -0.270 into -0.027 (a
  // near-zero denominator from two sources disagreeing on SIGN, not a
  // data error), which without this guard divides out to price/-0.027 =
  // an absurd -630x. A P/E computed off an EPS this close to (or past)
  // zero isn't informative regardless of which side of zero it lands on,
  // so both a negative AND a near-zero-but-positive blend get the same
  // 'N/M' treatment (see IMPLIED_PE_MIN_EPS_FRACTION below) rather than
  // silently trusting the sign.
  const impliedFwdPEBlend =
    typeof lastPrice === 'number' && typeof blendedForwardEps === 'number'
      ? blendedForwardEps > lastPrice * IMPLIED_PE_MIN_EPS_FRACTION
        ? lastPrice / blendedForwardEps
        : 'N/M'
      : null

  return (
    <div className="app">
      <header className="masthead">
        <div className="title-block">
          <a href="#/" className="back-link">← Back to screen</a>
          <h1>{ticker}</h1>
        </div>
        {loaded && (
          <div className="stat-row">
            <div className="stat">
              <span className="n num">{fmtPrice(info.bid)}</span>
              <span className="l">Bid</span>
            </div>
            <div className="stat">
              <span className="n num">{fmtPrice(info.ask)}</span>
              <span className="l">Ask</span>
            </div>
            <div className="stat">
              <span className="n num">{fmtPrice(lastPrice)}</span>
              <span className="l">Last Price</span>
            </div>
            <div className="stat">
              <span className={`rec-badge ${ratingClass(rating)}`}>{rating || '—'}</span>
              <span className="l">Rating</span>
            </div>
          </div>
        )}
        <div className="sector-row">
          {sectorEditing ? (
            <div className="sector-editor">
              {sectorDraft.map((row, i) => (
                <div className="sector-editor-row" key={i}>
                  <select
                    className="sector-select"
                    value={row.industry}
                    onChange={(e) => updateSectorDraftRow(i, { industry: e.target.value })}
                    disabled={sectorSaving}
                  >
                    <option value="">— pick an industry —</option>
                    {sectorOptions.map((s) => (
                      <option key={s} value={s}>
                        {s}
                      </option>
                    ))}
                  </select>
                  <input
                    className="sector-weight-input"
                    type="number"
                    min={0}
                    max={100}
                    value={row.weight}
                    onChange={(e) => updateSectorDraftRow(i, { weight: e.target.value })}
                    disabled={sectorSaving}
                  />
                  <span className="sector-weight-pct">%</span>
                  {sectorDraft.length > 1 && (
                    <button
                      type="button"
                      className="sector-btn secondary"
                      onClick={() => removeSectorDraftRow(i)}
                      disabled={sectorSaving}
                    >
                      Remove
                    </button>
                  )}
                </div>
              ))}
              <div className="sector-editor-row">
                <button type="button" className="sector-btn secondary" onClick={addSectorDraftRow} disabled={sectorSaving}>
                  + Add industry
                </button>
                <span className={`sector-weight-total${Math.round(sectorDraftWeightPct) === 100 ? '' : ' sector-weight-off'}`}>
                  Total: {Math.round(sectorDraftWeightPct)}%
                </span>
              </div>
              <div className="sector-editor-row">
                <button type="button" className="sector-btn" onClick={saveSector} disabled={sectorSaving}>
                  {sectorSaving ? 'Saving…' : 'Save'}
                </button>
                <button
                  type="button"
                  className="sector-btn secondary"
                  onClick={() => setSectorEditing(false)}
                  disabled={sectorSaving}
                >
                  Cancel
                </button>
              </div>
              {sectorError && <span className="sector-error">{sectorError}</span>}
            </div>
          ) : (
            <>
              <span className="sector-label">
                {displayedEntries.length
                  ? [...displayedEntries]
                      .sort((a, b) => b.weight - a.weight)
                      .map((e) => (displayedEntries.length > 1 ? `${e.industry} ${Math.round(e.weight * 100)}%` : e.industry))
                      .join(' / ')
                  : 'Unclassified'}
                {displayedEntries.length === 1 && (
                  <span className="sector-group"> · {getSectorGroup(displayedEntries[0].industry)}</span>
                )}
              </span>
              <button type="button" className="sector-btn" onClick={startSectorEdit}>
                Edit
              </button>
            </>
          )}
        </div>
      </header>

      <div className="tab-bar">
        {(
          [
            { key: 'overview', label: 'Overview' },
            { key: 'holders', label: 'Holders' },
            { key: 'news', label: 'News' },
            { key: 'properties', label: 'Properties' },
          ] as const
        ).map((t) => (
          <button
            key={t.key}
            type="button"
            className={`tab-btn${tab === t.key ? ' active' : ''}`}
            onClick={() => setTab(t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>

      {error && <div className="asset-card">Couldn't load raw_data.json: {error}</div>}
      {!error && info === null && <div className="asset-card">Loading…</div>}
      {!error && info === 'notfound' && (
        <div className="asset-card">
          No raw data for {ticker}. Run <code>python main.py all</code> to (re)generate raw_data.json.
        </div>
      )}

      {loaded && tab === 'overview' && (
        <>
          {Boolean(info.longBusinessSummary) && (
            <div className="asset-card asset-summary asset-summary-full">
              <h2>Business Summary</h2>
              <p>{info.longBusinessSummary as string}</p>
            </div>
          )}

          {((priceHistory && priceHistory.length > 1) || (scorePercentileHistory && scorePercentileHistory.length > 1)) && (
            <div className="asset-two-col-row">
              {priceHistory && priceHistory.length > 1 && <PriceChart data={priceHistory} />}
              {scorePercentileHistory && scorePercentileHistory.length > 1 && (
                <ScorePercentileChart data={scorePercentileHistory} />
              )}
            </div>
          )}

          {sim && sim.priceAtIndustryMultiple && (
            <SimPriceRangeChart
              title="Simulated Price Distribution — Industry Multiple"
              currentPrice={sim.currentPrice ?? (lastPrice as number)}
              simPrice={sim.simPrice}
              simReturn={sim.simReturn}
              p20={sim.simPriceDistribution?.p20 ?? sim.priceAtIndustryMultiple.p20}
              median={sim.simPriceDistribution?.median ?? sim.priceAtIndustryMultiple.median}
              p80={sim.simPriceDistribution?.p80 ?? sim.priceAtIndustryMultiple.p80}
              probAboveCurrentPrice={
                sim.simPriceDistribution?.probAboveCurrentPrice ??
                sim.priceAtIndustryMultiple.probAboveCurrentPrice
              }
              analystLow={sim.analystTargets?.low}
              analystMean={sim.analystTargets?.mean}
              analystHigh={sim.analystTargets?.high}
            />
          )}

          {fwdEstimates && (
            <EulerpoolEstimatesPanel
              est={fwdEstimates}
              lastFyEps={latestPeriodValue(epsHistory)}
              lastFyRevenue={latestPeriodValue(revenueHistory)}
            />
          )}

          {hourlyHistory && hourlyHistory.length > 1 && (
            <CandlestickChart
              data={hourlyHistory}
              title="Hourly (1 Month)"
              dateFormatter={fmtHourlyAxisDate}
              barSize={3}
            />
          )}

          {dailyHistory3mo && dailyHistory3mo.length > 1 && (
            <CandlestickChart
              data={dailyHistory3mo}
              title="Daily (3 Months)"
              dateFormatter={fmtDailyAxisDate}
              barSize={6}
            />
          )}

          <Section title="Per Share Values">
            <Stat label="Last Price" value={fmtPrice(lastPrice)} />
            <Stat label="Fwd EPS" value={fmtPrice(info.forwardEps)} />
            <Stat label="Current Year EPS" value={fmtPrice(info.epsCurrentYear)} />
            <Stat label="Trailing EPS" value={fmtPrice(info.trailingEps)} />
            <Stat label="Revenue/Share" value={fmtPrice(info.revenuePerShare)} />
            <Stat
              label="Next Earnings"
              value={
                fmtEarningsDate(info.earningsTimestampStart as number) +
                (info.isEarningsDateEstimate ? ' (est.)' : '')
              }
              valueClass={earningsUrgencyClass(info.earningsTimestampStart as number, now)}
            />
          </Section>

          <Section title="PE">
            <Stat label="Fwd PE" value={fmtNum(info.forwardPE)} valueClass={rangeClass(info.forwardPE as number, 10, 30)} />
            <Stat
              label="Fwd PE (blend)"
              value={impliedFwdPEBlend === 'N/M' ? 'N/M' : fmtNum(impliedFwdPEBlend)}
              valueClass={
                typeof impliedFwdPEBlend === 'number' ? rangeClass(impliedFwdPEBlend, 10, 30) : undefined
              }
            />
            <Stat
              label="Trailing PE"
              value={fmtNum(info.trailingPE)}
              valueClass={rangeClass(info.trailingPE as number, 10, 30)}
            />
            <Stat
              label="Current Year PE"
              value={fmtNum(info.priceEpsCurrentYear)}
              valueClass={rangeClass(info.priceEpsCurrentYear as number, 10, 30)}
            />
          </Section>

          <Section title="Yield">
            <Stat
              label="Return on Assets"
              value={fmtPct(info.returnOnAssets)}
              valueClass={inversePctThresholdClass(info.returnOnAssets as number, 5, 10)}
            />
            <Stat
              label="Return on Equity"
              value={fmtPct(info.returnOnEquity)}
              valueClass={inversePctThresholdClass(info.returnOnEquity as number, 10, 20)}
            />
            <Stat label="Dividend Yield" value={fmtPctRaw(info.dividendYield)} />
          </Section>

          <Section title="Margins">
            <Stat label="EBITDA Margin" value={fmtPct(info.ebitdaMargins)} />
            <Stat label="Operating Margin" value={fmtPct(info.operatingMargins)} />
            <Stat label="Profit Margin" value={fmtPct(info.profitMargins)} />
          </Section>

          <Section title="Growth">
            <Stat label="PEG Ratio" value={fmtNum(info.pegRatio)} valueClass={rangeClass(info.pegRatio as number, 1, 1)} />
            <Stat
              label="Revenue Growth"
              value={fmtPct(info.revenueGrowth)}
              valueClass={inversePctThresholdClass(info.revenueGrowth as number, 0, 10)}
            />
            <Stat
              label="Rev Growth (exp)"
              value={typeof eulerRevGrowth1y === 'number' ? `(${fmtPct(eulerRevGrowth1y)})` : '—'}
              valueClass={inversePctThresholdClass(eulerRevGrowth1y as number, 0, 10)}
            />
            <Stat
              label="Trailing PEG Ratio"
              value={fmtNum(info.trailingPegRatio)}
              valueClass={rangeClass(info.trailingPegRatio as number, 1, 1)}
            />
          </Section>

          <Section title="Balance Sheet">
            <Stat label="Debt/Equity" value={fmtPctRaw(info.debtToEquity)} />
            <Stat
              label="Quick Ratio"
              value={fmtNum(info.quickRatio)}
              valueClass={belowOneClass(info.quickRatio as number)}
            />
            <Stat
              label="Current Ratio"
              value={fmtNum(info.currentRatio)}
              valueClass={belowOneClass(info.currentRatio as number)}
            />
            <Stat
              label="Price/Book"
              value={fmtNum(info.priceToBook)}
              valueClass={rangeClass(info.priceToBook as number, 1, 3)}
            />
            <Stat
              label="EV/EBITDA"
              value={fmtNum(info.enterpriseToEbitda)}
              valueClass={rangeClass(info.enterpriseToEbitda as number, 10, 15)}
            />
            <Stat
              label="EV/Revenue"
              value={fmtNum(info.enterpriseToRevenue)}
              valueClass={rangeClass(info.enterpriseToRevenue as number, 1, 10)}
            />
          </Section>

          <Section title="Short Interest">
            <Stat
              label="Short Ratio"
              value={fmtNum(info.shortRatio)}
              valueClass={rangeClass(info.shortRatio as number, 2, 10)}
            />
            <Stat label="Short % of Float" value={fmtPct(info.shortPercentOfFloat)} />
            <Stat label="Short Interest (blend)" value={shortIntRank !== null ? `#${shortIntRank}` : '—'} />
            <Stat label="Short Volume Ratio (rank)" value={shortVolumeRatioRank !== null ? `#${shortVolumeRatioRank}` : '—'} />
          </Section>

          <Section title="Price Targets">
            <Stat
              label="Target Mean"
              value={fmtPrice(info.targetMeanPrice)}
              valueClass={targetClass(info.targetMeanPrice as number, lastPrice as number)}
            />
            <Stat
              label="Target Median"
              value={fmtPrice(info.targetMedianPrice)}
              valueClass={targetClass(info.targetMedianPrice as number, lastPrice as number)}
            />
            <Stat
              label="Target Low"
              value={fmtPrice(info.targetLowPrice)}
              valueClass={targetClass(info.targetLowPrice as number, lastPrice as number)}
            />
            <Stat
              label="Target High"
              value={fmtPrice(info.targetHighPrice)}
              valueClass={targetClass(info.targetHighPrice as number, lastPrice as number)}
            />
            <Stat label="Analyst Opinions" value={fmtValue(info.numberOfAnalystOpinions)} />
            <Stat label="Avg Analyst Rating" value={(info.averageAnalystRating as string) || '—'} />
          </Section>

          <Section title="Momentum">
            <Stat label="Reversal (next day)" value={fmtNum(ltMomentum)} valueClass={momentumClass(ltMomentum)} />
            <Stat label="ST Overbought/Oversold (MFI)" value={fmtNum(stMomentum)} valueClass={meanReversionClass(stMomentum)} />
          </Section>
        </>
      )}

      {loaded && tab === 'holders' && (
        holders && holders.length > 0 ? (
          <HoldersPanel holders={holders} sharesOutstanding={info.sharesOutstanding} />
        ) : (
          <div className="asset-card">No institutional holder data for {ticker}.</div>
        )
      )}

      {loaded && tab === 'news' && (
        news && news.length > 0 ? (
          <NewsPanel ticker={ticker} articles={news} />
        ) : (
          <div className="asset-card">No cached news for {ticker}.</div>
        )
      )}

      {tab === 'properties' && fields && (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th className="col-left">Field</th>
                <th className="col-left">Value</th>
              </tr>
            </thead>
            <tbody>
              {fields.map(([k, v]) => (
                <tr key={k}>
                  <td className="col-left">{k}</td>
                  <td className="col-left">{fmtValue(v)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <footer className="note">Built from raw_data.json</footer>
    </div>
  )
}

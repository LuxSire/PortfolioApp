import { useEffect, useState } from 'react'
import type { CSSProperties } from 'react'
import { IB_SCORING_FORMULA_URL } from '../ibStream'
import type { CompositeIC, FactorCorrelation, ScoringFactor } from '../interfaces/IScoringView'

function fmtPct(weight: number): string {
  return `${Math.round(weight * 1000) / 10}%`
}

// Spearman rank IC (GET /api/scoring-formula's ic, see
// modules.backtest.factor_rank_ic) -- "--" when the backtest hasn't
// accumulated enough observations for this factor yet, not a true 0.
function fmtIc(ic: number | null | undefined): string {
  if (ic === null || ic === undefined) return '--'
  return `${ic >= 0 ? '+' : ''}${ic.toFixed(3)}`
}

// One-sample t-test on icMonthly's per-week IC values (see
// IScoringView.ts's own comment) -- |t| >= ~2 is the usual bar for
// "probably not noise" at this sample size.
function fmtT(t: number | null | undefined): string {
  if (t === null || t === undefined) return '--'
  return `${t >= 0 ? '+' : ''}${t.toFixed(2)}`
}

// Highlight bar for a t-stat cell -- explicit instruction, 2026-12-04:
// reduced from the textbook |t| >= 2 (~5% two-sided) to 1.5 (~87% one-
// sided confidence) at this sample size, after discussing that |t| >= 2
// reads as more confirmatory than the small, autocorrelated, multiple-
// comparison-heavy weekly sample here actually supports either way --
// this is a "worth a second look" bar, not a hard significance claim.
const IC_T_HIGHLIGHT = 1.5

const IC_MODEL_ORDER = ['Standard', 'Financials', 'Utilities', 'Growth', 'Biotech']
const IC_MODEL_LABEL: Record<string, string> = {
  Standard: 'Standard',
  Financials: 'Financials',
  Utilities: 'Utilities',
  Growth: 'Growth',
  Biotech: 'Biotech',
}

// Same Spearman formatting as fmtIc, for a factor-vs-factor correlation
// cell (GET /api/scoring-formula's correlation.matrix, see
// modules.backtest.factor_rank_correlation) rather than factor-vs-return.
function fmtCorr(c: number | null): string {
  if (c === null) return '--'
  return `${c >= 0 ? '+' : ''}${c.toFixed(2)}`
}

// Translucent red/green overlay scaled by |corr|, so the diagonal (1.0)
// and any pair that moves nearly in lockstep stand out at a glance without
// needing a separate legend; null (too few paired observations) gets no
// tint, matching fmtCorr's own "--".
function corrCellStyle(c: number | null): CSSProperties {
  if (c === null) return {}
  const alpha = Math.min(Math.abs(c), 1) * 0.55
  const color = c >= 0 ? '34, 197, 94' : '239, 68, 68'
  return { backgroundColor: `rgba(${color}, ${alpha})` }
}

// The composite-score formulas sorted_screen.csv's `score` column is built
// from (see scoring.py's score_rows/FACTOR_WEIGHTS) -- Standard for
// everything outside the special columns below, Financials for a
// Financials-sector ticker (banks, insurers, asset managers, capital
// markets -- see scoring.is_financials_sector), Utilities for a
// Utilities-sector ticker (see scoring.is_utilities_sector), and Growth
// Biotech for a Biotechnology-sector ticker (see scoring.is_biotech_sector
// -- deliberately narrow, just that one industry, not the broader
// healthcare group), and Growth for a ticker outside those three sectors
// that is high-growth but pre-profitability -- revenueGrowth > 20% AND a
// negative current EV/EBITDA (see scoring.is_growth_cohort). The sector
// columns take precedence over Growth when a ticker matches both.
//
// Each row is one scoring factor; a few blend more than one signal
// internally. "Simulations (sim return)" ranks on the Monte Carlo
// simReturn = simPrice / currentPrice - 1, where simPrice is the
// p5/p95-winsorized simulated-path price scaled by the risk-premium
// multiple haircut (see scoring.forecast_return_rank / modules/
// simulations.py). forecastReturn (the confidence-shrunk point estimate)
// was an equal-weight second leg until it was dropped.
// "Revenue growth" and "Earnings growth" are separate rows on purpose:
// top-line vs bottom-line growth are distinct signals, and revenue growth
// is only capped by (never rewarded for) earnings growth internally.
//
// Built after real incidents: Yahoo Finance doesn't populate
// debtToEquity/quickRatio/currentRatio/enterpriseToEbitda/freeCashflow for
// Financials at all (confirmed even for JPM/WFC) or for mortgage REITs
// specifically (confirmed 0/18); Utilities structurally run quick/current
// ratios well under 1 (a normal trait of a regulated monopoly's
// predictable cash flow, not distress) that liquidity_rank -- unlike
// debt_rank -- never compared against the ticker's own sector. Each case
// left rank_ascending treating a normal-for-the-sector (or simply
// unreported) value as the WORST rank, not neutral. This component is a
// thin render of GET /api/scoring-formula, no logic of its own beyond
// formatting -- the weights themselves live only in scoring.py's
// FACTOR_WEIGHTS, so this table can never drift from what score_rows
// actually computes.
//
// Self-contained (own fetch, no props) -- extracted out of ScoringView.tsx
// (the Scoring tab) so it could be dropped into another page too, not just
// this one.
export default function ScoringFormulaTable() {
  const [factors, setFactors] = useState<ScoringFactor[] | null>(null)
  const [correlation, setCorrelation] = useState<FactorCorrelation | null>(null)
  const [composite, setComposite] = useState<CompositeIC | null>(null)
  const [error, setError] = useState(false)

  useEffect(() => {
    fetch(IB_SCORING_FORMULA_URL)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        setFactors(d.factors || [])
        setCorrelation(d.correlation ?? null)
        setComposite(d.composite ?? null)
      })
      .catch(() => setError(true))
  }, [])

  const standardTotal = factors?.reduce((s, f) => s + f.standardWeight, 0) ?? 0
  const financialsTotal = factors?.reduce((s, f) => s + f.financialsWeight, 0) ?? 0
  const utilitiesTotal = factors?.reduce((s, f) => s + f.utilitiesWeight, 0) ?? 0
  const growthTotal = factors?.reduce((s, f) => s + f.growthWeight, 0) ?? 0
  const biotechTotal = factors?.reduce((s, f) => s + f.biotechWeight, 0) ?? 0
  // Sum, not average -- a quick eyeball of the table's overall signal
  // strength (null ICs, not yet backtested, don't count toward it).
  const totalIc = factors?.reduce((s, f) => s + (f.ic ?? 0), 0) ?? null
  // Same flat sum, for the IC (1mo) column -- see totalIc's own comment.
  const totalIcMonthly = factors?.reduce((s, f) => s + (f.icMonthly?.ic ?? 0), 0) ?? null
  // Standard model's weight * each factor's own IC, summed -- how much of
  // the Standard column's signal is actually backed by a tested factor,
  // as opposed to the flat factor-count sum above (totalIc) which ignores
  // weight entirely, or standardTotal above which ignores IC entirely.
  const standardWeightedIc = factors?.reduce((s, f) => s + f.standardWeight * (f.ic ?? 0), 0) ?? null
  // Per-model IC sums (same "flat sum of each factor's own IC" shape as
  // totalIc above, just read from icByModel instead of the pooled-across-
  // every-model f.ic) -- explicit instruction: the pooled total can hide a
  // factor (or a whole model) that's backwards in one sector while fine
  // everywhere else, exactly what surfaced forecast_return/sim_sharpe_ratio
  // reading negative in Growth despite a positive pooled total.
  const totalIcByModel: Record<string, number | null> = {}
  for (const model of IC_MODEL_ORDER) {
    totalIcByModel[model] = factors?.reduce((s, f) => s + (f.icByModel?.[model]?.ic ?? 0), 0) ?? null
  }

  return (
    <>
      <header className="masthead">
        <div className="title-block">
          <h1>Scoring</h1>
        </div>
        <div className="stat-row">
          <div className="stat">
            <span className="n num">{factors ? factors.length : '—'}</span>
            <span className="l">factors</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(standardTotal)}</span>
            <span className="l">standard total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(financialsTotal)}</span>
            <span className="l">financials score total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(utilitiesTotal)}</span>
            <span className="l">utilities score total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(growthTotal)}</span>
            <span className="l">growth score total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(biotechTotal)}</span>
            <span className="l">biotech score total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtIc(totalIc)}</span>
            <span className="l">total IC (sum)</span>
          </div>
        </div>
      </header>

      {error && <div className="asset-card">Couldn't reach ib_server.py's scoring-formula endpoint — is ib_server.py running?</div>}
      {!error && !factors && <div className="asset-card">Loading…</div>}

      {!error && factors && (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th className="col-left">Factor</th>
                <th>Standard</th>
                <th>Financials</th>
                <th>Utilities</th>
                <th>Growth</th>
                <th>Biotech</th>
                <th title="Information Coefficient: the Spearman rank correlation between this factor's rank and the ticker's actual forward return, pooled across every archived weekly backtest snapshot and every scoring model. Positive = ranked better actually did better.">
                  IC (total)
                </th>
                <th title="One-sample t-test on IC (total)'s own per-week tail-weighted values. Highlighted at |t| >= 1.5 -- 'worth a second look' at this sample size, not a hard significance claim (small, autocorrelated, multiple-comparison-heavy weekly sample).">
                  t (total)
                </th>
                <th title="Same factor, but IC at a ~1-month forward hold instead of 1 week, averaged within each week first rather than pooled across weeks (see IScoringView.ts's icMonthly comment) -- NOT directly comparable to IC (total).">
                  IC (1mo)
                </th>
                <th title="One-sample t-test on IC (1mo)'s own per-week values. Highlighted at |t| >= 1.5 -- 'worth a second look' at this sample size, not a hard significance claim.">
                  t (1mo)
                </th>
                {IC_MODEL_ORDER.map((model) => (
                  <th key={model} title={`${IC_MODEL_LABEL[model]}'s own IC -- same Spearman rank correlation, but only the observations where this ticker was scored under the ${IC_MODEL_LABEL[model]} weight column that week (see scoring.score_rows). Can read fine pooled (IC total) while being backwards inside just one model's own column.`}>
                    IC ({IC_MODEL_LABEL[model]})
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {factors.map((f) => {
                const financialsChanged = f.standardWeight !== f.financialsWeight
                const utilitiesChanged = f.standardWeight !== f.utilitiesWeight
                const growthChanged = f.standardWeight !== f.growthWeight
                const biotechChanged = f.standardWeight !== f.biotechWeight
                return (
                  <tr
                    key={f.key}
                    className={
                      financialsChanged || utilitiesChanged || growthChanged || biotechChanged
                        ? 'scoring-row-changed'
                        : undefined
                    }
                  >
                    <td className="col-left">{f.label}</td>
                    <td className="num">{fmtPct(f.standardWeight)}</td>
                    <td className={`num${financialsChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.financialsWeight)}</td>
                    <td className={`num${utilitiesChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.utilitiesWeight)}</td>
                    <td className={`num${growthChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.growthWeight)}</td>
                    <td className={`num${biotechChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.biotechWeight)}</td>
                    <td className={`num${f.ic !== null && f.ic < 0 ? ' bad' : f.ic !== null && f.ic > 0 ? ' good' : ''}`}>
                      {fmtIc(f.ic)}
                    </td>
                    <td
                      className={`num${f.icT != null && Math.abs(f.icT) >= IC_T_HIGHLIGHT ? (f.icT > 0 ? ' good' : ' bad') : ''}`}
                      title={f.icObservations != null ? `n=${f.icObservations} weeks` : undefined}
                    >
                      {fmtT(f.icT)}
                    </td>
                    <td className={`num${f.icMonthly?.ic != null && f.icMonthly.ic < 0 ? ' bad' : f.icMonthly?.ic != null && f.icMonthly.ic > 0 ? ' good' : ''}`}>
                      {fmtIc(f.icMonthly?.ic ?? null)}
                    </td>
                    <td
                      className={`num${f.icMonthly?.t != null && Math.abs(f.icMonthly.t) >= IC_T_HIGHLIGHT ? (f.icMonthly.t > 0 ? ' good' : ' bad') : ''}`}
                      title={f.icMonthly?.icObservations != null ? `n=${f.icMonthly.icObservations} weeks` : undefined}
                    >
                      {fmtT(f.icMonthly?.t ?? null)}
                    </td>
                    {IC_MODEL_ORDER.map((model) => {
                      const modelIc = f.icByModel?.[model]?.ic ?? null
                      return (
                        <td key={model} className={`num${modelIc !== null && modelIc < 0 ? ' bad' : modelIc !== null && modelIc > 0 ? ' good' : ''}`}>
                          {fmtIc(modelIc)}
                        </td>
                      )
                    })}
                  </tr>
                )
              })}
            </tbody>
            <tfoot>
              <tr>
                <td className="col-left">Total</td>
                <td className="num">{fmtPct(standardTotal)}</td>
                <td className="num">{fmtPct(financialsTotal)}</td>
                <td className="num">{fmtPct(utilitiesTotal)}</td>
                <td className="num">{fmtPct(growthTotal)}</td>
                <td className="num">{fmtPct(biotechTotal)}</td>
                <td className={`num${totalIc !== null && totalIc < 0 ? ' bad' : totalIc !== null && totalIc > 0 ? ' good' : ''}`}>
                  {fmtIc(totalIc)}
                </td>
                <td title="A t-stat isn't meaningful summed across factors (unlike IC, which is a flat sum by design) -- left blank, same as t (1mo) below.">--</td>
                <td className={`num${totalIcMonthly !== null && totalIcMonthly < 0 ? ' bad' : totalIcMonthly !== null && totalIcMonthly > 0 ? ' good' : ''}`}>
                  {fmtIc(totalIcMonthly)}
                </td>
                <td />
                {IC_MODEL_ORDER.map((model) => {
                  const modelTotal = totalIcByModel[model]
                  return (
                    <td key={model} className={`num${modelTotal !== null && modelTotal < 0 ? ' bad' : modelTotal !== null && modelTotal > 0 ? ' good' : ''}`}>
                      {fmtIc(modelTotal)}
                    </td>
                  )
                })}
              </tr>
              <tr>
                <td
                  className="col-left"
                  colSpan={6}
                  title="Each factor's Standard-column weight times its own IC, summed -- how much of the Standard model's score is actually backed by tested signal, as opposed to the row above (flat IC sum, ignores weight) or the weight-total row (ignores IC entirely)."
                >
                  Standard weighted IC (weight × IC, summed)
                </td>
                <td className={`num${standardWeightedIc !== null && standardWeightedIc < 0 ? ' bad' : standardWeightedIc !== null && standardWeightedIc > 0 ? ' good' : ''}`}>
                  {fmtIc(standardWeightedIc)}
                </td>
                <td colSpan={3 + IC_MODEL_ORDER.length} />
              </tr>
              {composite && (
                <tr
                  title="The backtest's own COMBINED ranking (score_rows' weighted sum of that week's factor ranks, same weight column a ticker's sector/cohort picks) re-paired against actual forward return, rather than any one factor in isolation -- what the flat per-factor IC sums above can't show, since they ignore both the weights and the ranking's own diversification across factors."
                >
                  <td className="col-left" colSpan={6}>
                    Composite score IC (weighted combination of factors, backtested)
                  </td>
                  <td className={`num${composite.ic !== null && composite.ic < 0 ? ' bad' : composite.ic !== null && composite.ic > 0 ? ' good' : ''}`}>
                    {fmtIc(composite.ic)}
                  </td>
                  <td
                    className={`num${composite.icT != null && Math.abs(composite.icT) >= IC_T_HIGHLIGHT ? (composite.icT > 0 ? ' good' : ' bad') : ''}`}
                    title={composite.icObservations != null ? `n=${composite.icObservations} weeks` : undefined}
                  >
                    {fmtT(composite.icT)}
                  </td>
                  <td
                    className={`num${composite.icMonthly.ic !== null && composite.icMonthly.ic < 0 ? ' bad' : composite.icMonthly.ic !== null && composite.icMonthly.ic > 0 ? ' good' : ''}`}
                  >
                    {fmtIc(composite.icMonthly.ic)}
                  </td>
                  <td
                    className={`num${composite.icMonthly.t !== null && Math.abs(composite.icMonthly.t) >= IC_T_HIGHLIGHT ? (composite.icMonthly.t > 0 ? ' good' : ' bad') : ''}`}
                    title={composite.icMonthly.icObservations != null ? `n=${composite.icMonthly.icObservations} weeks` : undefined}
                  >
                    {fmtT(composite.icMonthly.t)}
                  </td>
                  {IC_MODEL_ORDER.map((model) => {
                    const modelIc = composite.icByModel?.[model]?.ic ?? null
                    return (
                      <td key={model} className={`num${modelIc !== null && modelIc < 0 ? ' bad' : modelIc !== null && modelIc > 0 ? ' good' : ''}`}>
                        {fmtIc(modelIc)}
                      </td>
                    )
                  })}
                </tr>
              )}
            </tfoot>
          </table>
        </div>
      )}

      {!error && correlation && correlation.factors.length > 0 && (
        <div className="table-wrap" style={{ marginTop: '2rem', overflowX: 'auto' }}>
          <h2 style={{ padding: '1rem 1rem 0' }}>Factor correlation</h2>
          <p style={{ color: 'var(--muted)', padding: '0 1rem', margin: '0.25rem 0 1rem' }}>
            Pairwise Spearman rank correlation between every two factors' own ranks (not vs. forward return like the IC column
            above — factor vs. factor), pooled across every archived weekly backtest snapshot. Close to +1/-1 means two factors
            are largely measuring the same thing; close to 0 means they're genuinely independent signals. "--" below the
            backtest's own minimum-observations floor.
          </p>
          <table className="corr-matrix">
            <thead>
              <tr>
                <th className="col-left"></th>
                {correlation.labels.map((label, i) => (
                  <th key={correlation.factors[i]} title={label}>
                    {correlation.factors[i]}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {correlation.matrix.map((row, i) => (
                <tr key={correlation.factors[i]}>
                  <td className="col-left" title={correlation.labels[i]}>
                    {correlation.labels[i]}
                  </td>
                  {row.map((c, j) => (
                    <td
                      key={correlation.factors[j]}
                      className="num"
                      style={corrCellStyle(c)}
                      title={`${correlation.labels[i]} vs. ${correlation.labels[j]}: ${fmtCorr(c)}`}
                    >
                      {fmtCorr(c)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  )
}

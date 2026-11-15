import { useEffect, useState } from 'react'
import type { CSSProperties } from 'react'
import { IB_SCORING_FORMULA_URL } from '../ibStream'
import type { FactorCorrelation, ScoringFactor } from '../interfaces/IScoringView'

function fmtPct(weight: number): string {
  return `${Math.round(weight * 1000) / 10}%`
}

// Spearman rank IC (GET /api/scoring-formula's ic, see
// modules.backtest.factor_rank_ic) -- "--" when the backtest hasn't
// accumulated enough observations for this factor yet, not a true 0.
function fmtIc(ic: number | null): string {
  if (ic === null) return '--'
  return `${ic >= 0 ? '+' : ''}${ic.toFixed(3)}`
}

const IC_MODEL_ORDER = ['Standard', 'Financials', 'Utilities', 'RealEstate', 'Growth']
const IC_MODEL_LABEL: Record<string, string> = {
  Standard: 'Standard',
  Financials: 'Financials',
  Utilities: 'Utilities',
  RealEstate: 'Real Estate',
  Growth: 'Growth',
}

// Tooltip text for the Backtest IC cell: the same Spearman rank IC broken
// down per scoring model (see IScoringView.ts's icByModel) -- a factor can
// read fine pooled across all five models while being dead, or much
// stronger, inside just one sector's own weight column.
function icByModelTitle(f: ScoringFactor): string {
  const lines = IC_MODEL_ORDER.map((model) => {
    const entry = f.icByModel?.[model]
    return `${IC_MODEL_LABEL[model]}: ${fmtIc(entry?.ic ?? null)}`
  })
  return `Total: ${fmtIc(f.ic)}\n${lines.join('\n')}`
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
// Utilities-sector ticker (see scoring.is_utilities_sector), Real Estate
// for a Real-Estate-sector ticker (see scoring.is_real_estate_sector),
// and Growth for a ticker outside those three sectors that is
// high-growth but pre-profitability -- revenueGrowth > 20% AND a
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
  const [error, setError] = useState(false)

  useEffect(() => {
    fetch(IB_SCORING_FORMULA_URL)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        setFactors(d.factors || [])
        setCorrelation(d.correlation ?? null)
      })
      .catch(() => setError(true))
  }, [])

  const standardTotal = factors?.reduce((s, f) => s + f.standardWeight, 0) ?? 0
  const financialsTotal = factors?.reduce((s, f) => s + f.financialsWeight, 0) ?? 0
  const utilitiesTotal = factors?.reduce((s, f) => s + f.utilitiesWeight, 0) ?? 0
  const realEstateTotal = factors?.reduce((s, f) => s + f.realEstateWeight, 0) ?? 0
  const growthTotal = factors?.reduce((s, f) => s + f.growthWeight, 0) ?? 0
  // Sum, not average -- a quick eyeball of the table's overall signal
  // strength (null ICs, not yet backtested, don't count toward it).
  const totalIc = factors?.reduce((s, f) => s + (f.ic ?? 0), 0) ?? null
  // Standard model's weight * each factor's own IC, summed -- how much of
  // the Standard column's signal is actually backed by a tested factor,
  // as opposed to the flat factor-count sum above (totalIc) which ignores
  // weight entirely, or standardTotal above which ignores IC entirely.
  const standardWeightedIc = factors?.reduce((s, f) => s + f.standardWeight * (f.ic ?? 0), 0) ?? null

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
            <span className="n num">{fmtPct(realEstateTotal)}</span>
            <span className="l">real estate score total</span>
          </div>
          <div className="stat">
            <span className="n num">{fmtPct(growthTotal)}</span>
            <span className="l">growth score total</span>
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
                <th>Real Estate</th>
                <th>Growth</th>
                <th title="Information Coefficient: the Spearman rank correlation between this factor's rank and the ticker's actual forward return, pooled across every archived weekly backtest snapshot. Positive = ranked better actually did better. Hover a row's value for the per-model breakdown.">
                  IC
                </th>
              </tr>
            </thead>
            <tbody>
              {factors.map((f) => {
                const financialsChanged = f.standardWeight !== f.financialsWeight
                const utilitiesChanged = f.standardWeight !== f.utilitiesWeight
                const realEstateChanged = f.standardWeight !== f.realEstateWeight
                const growthChanged = f.standardWeight !== f.growthWeight
                return (
                  <tr
                    key={f.key}
                    className={
                      financialsChanged || utilitiesChanged || realEstateChanged || growthChanged
                        ? 'scoring-row-changed'
                        : undefined
                    }
                  >
                    <td className="col-left">{f.label}</td>
                    <td className="num">{fmtPct(f.standardWeight)}</td>
                    <td className={`num${financialsChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.financialsWeight)}</td>
                    <td className={`num${utilitiesChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.utilitiesWeight)}</td>
                    <td className={`num${realEstateChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.realEstateWeight)}</td>
                    <td className={`num${growthChanged ? ' scoring-weight-changed' : ''}`}>{fmtPct(f.growthWeight)}</td>
                    <td
                      className={`num${f.ic !== null && f.ic < 0 ? ' bad' : f.ic !== null && f.ic > 0 ? ' good' : ''}`}
                      title={icByModelTitle(f)}
                    >
                      {fmtIc(f.ic)}
                    </td>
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
                <td className="num">{fmtPct(realEstateTotal)}</td>
                <td className="num">{fmtPct(growthTotal)}</td>
                <td className={`num${totalIc !== null && totalIc < 0 ? ' bad' : totalIc !== null && totalIc > 0 ? ' good' : ''}`}>
                  {fmtIc(totalIc)}
                </td>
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
              </tr>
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

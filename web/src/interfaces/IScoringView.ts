// Types for ScoringView.tsx (the Scoring tab) — one entry from GET
// /api/scoring-formula (see ib_server.py's _handle_scoring_formula /
// scoring.py's FACTOR_WEIGHTS).
export interface ScoringFactor {
  key: string
  label: string
  // Weight [0, 1] applied to this factor for a ticker outside every
  // special sector below / a Financials-sector ticker / a Utilities-
  // sector ticker / a high-growth pre-profitability ticker
  // (revenueGrowth > 20% AND negative current EV/EBITDA) / a
  // Biotechnology-sector ticker respectively (see scoring.py's
  // STANDARD_WEIGHTS/FINANCIALS_WEIGHTS/UTILITIES_WEIGHTS/
  // GROWTH_WEIGHTS/BIOTECH_WEIGHTS and is_financials_sector/
  // is_utilities_sector/is_growth_cohort/is_biotech_sector). Each column
  // sums to 1.0 across every factor. Sector checks take precedence over
  // the growth-cohort check, so a Biotechnology ticker that also happens
  // to match is_growth_cohort still gets BIOTECH_WEIGHTS.
  standardWeight: number
  financialsWeight: number
  utilitiesWeight: number
  growthWeight: number
  biotechWeight: number
  // Spearman rank IC between this factor's rank and the ticker's ACTUAL
  // forward return, pooled across every archived weekly backtest snapshot
  // (modules.backtest.factor_rank_ic) -- positive means "ranked better ->
  // actually did better." null when the backtest hasn't accumulated
  // enough observations yet (e.g. right after a new factor is added).
  ic: number | null
  // One-sample t-test on ic's own per-week tail-weighted values (same
  // method as icMonthly's own `t` below, just at the 1-week hold).
  // ScoringFormulaTable.tsx highlights |t| >= 1.5 (IC_T_HIGHLIGHT,
  // deliberately below the textbook |t| >= 2 -- explicit instruction,
  // 2026-12-04, after discussing that 2 reads as more confirmatory than
  // this small, autocorrelated, multiple-comparison-heavy weekly sample
  // actually supports either way) as "worth a second look," not a hard
  // significance claim.
  icT: number | null
  icObservations: number | null
  // Same Spearman rank IC, broken down per scoring model (the same five
  // columns as the weights above) instead of pooled across all of them --
  // a factor can read fine overall while being dead, or much stronger,
  // inside just one sector's own weight column.
  icByModel: Record<string, { ic: number | null; icObservations: number | null }>
  // Same factor, but IC at a ~1-month forward hold instead of 1 week, via
  // modules.backtest.factor_rank_ic_monthly's within-week-averaged +
  // t-test method -- NOT directly comparable to `ic` above, which pools
  // raw pairs across weeks instead (see that function's own docstring
  // for why: pooling can get contaminated by a week-level common factor
  // that within-week averaging avoids). `t` is a one-sample t-test on
  // the per-week IC values; see icT's own comment above on the
  // |t| >= 1.5 highlight bar. icObservations here counts WEEKS with enough data, not
  // tickers -- shrinks for the most recent weeks (no full month of
  // subsequent trading yet) and grows as the archive accumulates.
  icMonthly: { ic: number | null; t: number | null; icObservations: number | null }
}

// GET /api/scoring-formula's "composite" field -- the IC of the
// backtest's own COMBINED ranking (modules.backtest.composite_score_ic /
// composite_score_ic_monthly: score_rows' weighted sum of that week's
// factor ranks, re-paired against actual forward return) rather than any
// one factor in isolation -- what ScoringFormulaTable's old "total IC"
// stat (a flat sum of each factor's own IC) couldn't show, since it
// ignores both the weights and the ranking's own diversification across
// factors. Same shape/semantics as one ScoringFactor's own ic/icByModel/
// icMonthly fields above, just for the composite instead of a single
// factor.
export interface CompositeIC {
  ic: number | null
  icT: number | null
  icObservations: number | null
  icByModel: Record<string, { ic: number | null; icObservations: number | null }>
  icMonthly: { ic: number | null; t: number | null; icObservations: number | null }
}

// GET /api/scoring-formula's "correlation" field -- pairwise Spearman
// rank correlation between every two FACTOR_WEIGHTS factors' own ranks
// (modules.backtest.factor_rank_correlation), NOT vs. forward return like
// ScoringFactor.ic above (factor vs. factor, not factor vs. return). Same
// order both ways; matrix[i][j] is the correlation between factors[i] and
// factors[j]; diagonal is always 1; a cell is null below the backtest's
// own minimum-observations floor. null (the whole field) when the
// backtest hasn't been run since this was added.
export interface FactorCorrelation {
  factors: string[]
  labels: string[]
  matrix: (number | null)[][]
}

// One row of the Rating Breakdown table -- sorted_screen.csv's `rating`
// column (see main.py's rating_for_percentile), counted per `sector`
// (really an industry, e.g. "Banks - Regional" -- see scoring.py's own
// module docstring on that naming). na counts a priced ticker with a
// non-positive forwardPE (main.py's write_sorted_screen_csv appends
// these unranked, RATING_NA, never scored at all) -- worth keeping as
// its own column rather than dropping it, since a sector where most
// tickers never even reach scoring (e.g. Biotechnology) is itself part
// of the picture, not just noise to filter out.
export interface SectorRatingRow {
  sector: string
  strongBuy: number
  buy: number
  hold: number
  sell: number
  strongSell: number
  na: number
  total: number
  scored: number
  buyPct: number
  sellPct: number
}

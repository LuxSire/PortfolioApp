// Types for ScoringView.tsx (the Scoring tab) — one entry from GET
// /api/scoring-formula (see ib_server.py's _handle_scoring_formula /
// scoring.py's FACTOR_WEIGHTS).
export interface ScoringFactor {
  key: string
  label: string
  // Weight [0, 1] applied to this factor for a ticker outside every
  // special sector below / a Financials-sector ticker / a Utilities-
  // sector ticker / a Real-Estate-sector ticker / a high-growth
  // pre-profitability ticker (revenueGrowth > 20% AND negative current
  // EV/EBITDA) respectively (see scoring.py's STANDARD_WEIGHTS/
  // FINANCIALS_WEIGHTS/UTILITIES_WEIGHTS/REAL_ESTATE_WEIGHTS/
  // GROWTH_WEIGHTS and is_financials_sector/is_utilities_sector/
  // is_real_estate_sector/is_growth_cohort). Each column sums to 1.0
  // across every factor.
  standardWeight: number
  financialsWeight: number
  utilitiesWeight: number
  realEstateWeight: number
  growthWeight: number
  // Spearman rank IC between this factor's rank and the ticker's ACTUAL
  // forward return, pooled across every archived weekly backtest snapshot
  // (modules.backtest.factor_rank_ic) -- positive means "ranked better ->
  // actually did better." null when the backtest hasn't accumulated
  // enough observations yet (e.g. right after a new factor is added).
  ic: number | null
  icObservations: number | null
  // Same Spearman rank IC, broken down per scoring model (the same five
  // columns as the weights above) instead of pooled across all of them --
  // a factor can read fine overall while being dead, or much stronger,
  // inside just one sector's own weight column.
  icByModel: Record<string, { ic: number | null; icObservations: number | null }>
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

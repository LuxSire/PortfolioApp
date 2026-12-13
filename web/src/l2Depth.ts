import { useEffect, useState } from 'react'

// Aggregated Level II depth (see modules/l2_depth.py -- IB's own
// reqMktDepth, isSmartDepth=True) for every stock currently held in the
// account, served at /l2_depth.json the same static-file way /cash.json
// is (see nonEquityHoldings.ts's own loadCashTickers for that pattern,
// duplicated here rather than generalized since this file's shape --
// keyed by date, then ticker -- is different).
export interface L2Level {
  price: number | null
  size: number | null
  marketMaker: string | null
}

export interface L2TickerDepth {
  timestamp: string
  bids: L2Level[]
  asks: L2Level[]
}

type L2DepthByTicker = Record<string, L2TickerDepth>

let cachedPromise: Promise<L2DepthByTicker> | null = null

function loadL2Depth(): Promise<L2DepthByTicker> {
  if (!cachedPromise) {
    cachedPromise = fetch('/l2_depth.json')
      .then((r) => (r.ok ? r.json() : null))
      .then((store: Record<string, { tickers?: L2DepthByTicker }> | null) => {
        if (!store) return {}
        const dates = Object.keys(store).sort()
        const latest = dates[dates.length - 1]
        return (latest && store[latest]?.tickers) || {}
      })
      .catch(() => ({}))
  }
  return cachedPromise
}

// React hook: {ticker: depth} from the most recently collected date in
// /l2_depth.json, {} before the fetch resolves or on any failure --
// empty is indistinguishable from "not collected for this ticker yet"
// (no account depth entitlement, outside the held-positions universe
// collect_market_depth snapshots, or l2depth just hasn't been run today),
// which callers should treat as "nothing to show", not an error.
export function useL2Depth(): L2DepthByTicker {
  const [byTicker, setByTicker] = useState<L2DepthByTicker>({})
  useEffect(() => {
    let alive = true
    loadL2Depth().then((d) => {
      if (alive) setByTicker(d)
    })
    return () => {
      alive = false
    }
  }, [])
  return byTicker
}

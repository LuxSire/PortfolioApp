import { useEffect, useMemo, useState } from 'react'
import { Plus, Search } from 'lucide-react'
import { IB_ADD_SYMBOL_URL, IB_SYMBOLS_URL, IB_TOGGLE_SYMBOL_URL } from '../ibStream'

// Plural -- do not confuse with the existing singular AssetView.tsx
// (a single-ticker drill-down page, unrelated). This page is the full
// symbols.json universe as a table, with a per-row active/inactive
// switch -- explicit instruction, 2026-10-29, after SGRY's acquisition-
// driven deactivation (symbols.json's own inactiveReason: "acquisition
// 2026-10-26: Bon Secours Affiliate to Acquire Surgery Partners...")
// turned out to have no UI anywhere to see or explain why a ticker had
// vanished from every recommendation list.
// symbols.json's curated weighted industry split (main.load_sectors/
// apply_sector_overrides, ib_server.py's set-sector endpoint) -- weights
// sum to 1.0; a single-industry ticker is just a one-element list.
interface SectorEntry {
  industry: string
  weight: number
}

interface SymbolRow {
  symbol: string
  type?: string
  currency?: string
  market?: string
  country?: string
  active: number
  sectors?: SectorEntry[]
  inactiveReason?: string
}

type ActiveFilter = 'all' | 'active' | 'inactive'

// Display string for a row's sectors list -- just the industry name for
// the common single-entry case, "Industry A 60% / Industry B 40%" (sorted
// highest-weight first) when a ticker has a curated multi-industry split.
function sectorDisplay(sectors?: SectorEntry[]): string {
  if (!sectors || !sectors.length) return ''
  if (sectors.length === 1) return sectors[0].industry
  return [...sectors]
    .sort((a, b) => b.weight - a.weight)
    .map((s) => `${s.industry} ${Math.round(s.weight * 100)}%`)
    .join(' / ')
}

export default function AssetsView() {
  const [rows, setRows] = useState<SymbolRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [activeFilter, setActiveFilter] = useState<ActiveFilter>('all')
  const [pending, setPending] = useState<Set<string>>(new Set())
  const [toggleError, setToggleError] = useState<string | null>(null)
  const [newSymbol, setNewSymbol] = useState('')
  const [newType, setNewType] = useState('STOCK')
  const [newCurrency, setNewCurrency] = useState('USD')
  const [newMarket, setNewMarket] = useState('SMART')
  const [newCountry, setNewCountry] = useState('US')
  const [addPending, setAddPending] = useState(false)
  const [addError, setAddError] = useState<string | null>(null)

  function load() {
    fetch(IB_SYMBOLS_URL)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        setRows(Array.isArray(d.symbols) ? d.symbols : [])
        setError(null)
      })
      .catch(() => setError("Couldn't reach ib_server.py for /api/symbols"))
  }

  useEffect(load, [])

  const filtered = useMemo(() => {
    if (!rows) return []
    const q = search.trim().toUpperCase()
    return rows.filter((r) => {
      if (activeFilter === 'active' && r.active !== 1) return false
      if (activeFilter === 'inactive' && r.active === 1) return false
      if (!q) return true
      return r.symbol.toUpperCase().includes(q) || sectorDisplay(r.sectors).toUpperCase().includes(q)
    })
  }, [rows, search, activeFilter])

  const sorted = useMemo(() => [...filtered].sort((a, b) => a.symbol.localeCompare(b.symbol)), [filtered])

  function toggle(row: SymbolRow) {
    const nextActive = row.active === 1 ? 0 : 1
    let reason: string | null = null
    if (nextActive === 0) {
      reason = window.prompt(`Deactivating ${row.symbol} -- reason (e.g. "acquisition 2026-11-01: ..."):`, '')
      if (reason === null) return // cancelled
    }
    setToggleError(null)
    setPending((p) => new Set(p).add(row.symbol))
    fetch(IB_TOGGLE_SYMBOL_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ symbol: row.symbol, active: nextActive, inactiveReason: reason || undefined }),
    })
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        if (d.error) {
          setToggleError(d.error)
          return
        }
        setRows((prev) =>
          (prev || []).map((r) =>
            r.symbol === row.symbol ? { ...r, active: d.active, inactiveReason: d.inactiveReason || undefined } : r
          )
        )
      })
      .catch(() => setToggleError(`Failed to toggle ${row.symbol}`))
      .finally(() => {
        setPending((p) => {
          const next = new Set(p)
          next.delete(row.symbol)
          return next
        })
      })
  }

  function addSymbol() {
    const symbol = newSymbol.trim().toUpperCase()
    if (!symbol) return
    setAddError(null)
    setAddPending(true)
    fetch(IB_ADD_SYMBOL_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ symbol, type: newType, currency: newCurrency, market: newMarket, country: newCountry }),
    })
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d) => {
        if (d.error) {
          setAddError(d.error)
          return
        }
        setRows((prev) => [...(prev || []), d.added])
        setNewSymbol('')
      })
      .catch(() => setAddError(`Failed to add ${symbol}`))
      .finally(() => setAddPending(false))
  }

  const activeCount = rows ? rows.filter((r) => r.active === 1).length : 0
  const inactiveCount = rows ? rows.length - activeCount : 0

  return (
    <div className="assets-view">
      <header>
        <h2>Assets</h2>
        {rows && (
          <div className="stats">
            <div className="stat">
              <span className="n num">{rows.length}</span>
              <span className="l">total</span>
            </div>
            <div className="stat">
              <span className="n num">{activeCount}</span>
              <span className="l">active</span>
            </div>
            <div className="stat">
              <span className="n num">{inactiveCount}</span>
              <span className="l">inactive</span>
            </div>
          </div>
        )}
      </header>

      <div className="controls">
        <div className="search-box">
          <Search />
          <input
            type="text"
            placeholder="Search symbol or sector…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>

        <select value={activeFilter} onChange={(e) => setActiveFilter(e.target.value as ActiveFilter)}>
          <option value="all">All</option>
          <option value="active">Active only</option>
          <option value="inactive">Inactive only</option>
        </select>

        {rows && <div className="result-count">{sorted.length} of {rows.length}</div>}
      </div>

      <div className="controls add-asset-row">
        <input
          type="text"
          className="add-asset-symbol"
          placeholder="Symbol (e.g. NVDA)"
          value={newSymbol}
          onChange={(e) => setNewSymbol(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') addSymbol()
          }}
        />
        <input
          type="text"
          className="add-asset-field"
          placeholder="Type"
          value={newType}
          onChange={(e) => setNewType(e.target.value)}
        />
        <input
          type="text"
          className="add-asset-field"
          placeholder="Currency"
          value={newCurrency}
          onChange={(e) => setNewCurrency(e.target.value)}
        />
        <input
          type="text"
          className="add-asset-field"
          placeholder="Market"
          value={newMarket}
          onChange={(e) => setNewMarket(e.target.value)}
        />
        <input
          type="text"
          className="add-asset-field"
          placeholder="Country"
          value={newCountry}
          onChange={(e) => setNewCountry(e.target.value)}
        />
        <button type="button" onClick={addSymbol} disabled={addPending || !newSymbol.trim()}>
          <Plus size={14} /> Add asset
        </button>
      </div>
      {addError && <div className="status-row" style={{ color: 'var(--red, #c33)' }}>{addError}</div>}

      {toggleError && <div className="status-row" style={{ color: 'var(--red, #c33)' }}>{toggleError}</div>}

      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Sector</th>
              <th>Type</th>
              <th>Active</th>
              <th>Inactive reason</th>
            </tr>
          </thead>
          <tbody>
            {error && (
              <tr className="status-row">
                <td colSpan={5}>{error}</td>
              </tr>
            )}
            {!error && !rows && (
              <tr className="status-row">
                <td colSpan={5}>Loading…</td>
              </tr>
            )}
            {!error && rows && sorted.length === 0 && (
              <tr className="empty-row">
                <td colSpan={5}>No symbols match the current filters.</td>
              </tr>
            )}
            {!error && rows && sorted.map((r) => (
              <tr key={r.symbol} className={r.active === 1 ? '' : 'recommendation-card-blocked-top5'}>
                <td className="col-left col-ticker">
                  <a
                    href={`#/asset/${encodeURIComponent(r.symbol)}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="ticker-link"
                  >
                    {r.symbol}
                  </a>
                </td>
                <td className="col-left">{sectorDisplay(r.sectors) || '—'}</td>
                <td className="col-left">{r.type || '—'}</td>
                <td>
                  <label className={`toggle-switch${pending.has(r.symbol) ? ' pending' : ''}`}>
                    <input
                      type="checkbox"
                      checked={r.active === 1}
                      disabled={pending.has(r.symbol)}
                      onChange={() => toggle(r)}
                    />
                    <span className="toggle-switch-track" />
                    <span className="toggle-switch-label">{r.active === 1 ? 'Active' : 'Inactive'}</span>
                  </label>
                </td>
                <td className="col-left">{r.inactiveReason || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

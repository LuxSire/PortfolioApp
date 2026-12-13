import { useEffect, useState, type ReactNode } from 'react'
import { IB_SCORING_FORMULA_URL } from '../ibStream'

// The Maths tab's "Factors" sub-tab -- how each modules/scoring.py
// factor is actually calculated, ONE SUB-PAGE PER FACTOR. The left-hand
// nav list is the SAME factor list/order as the Scoring tab (GET
// /api/scoring-formula, scoring.FACTOR_WEIGHTS' own insertion order --
// explicit instruction, 2026-12-12), not just whichever factors happen
// to have a write-up yet: a factor with no write-up still shows up in
// the nav (greyed out, "not written up yet"), so the list always
// reflects the full set of factors actually scored rather than silently
// shrinking to whatever's been documented so far.
//
// The write-ups themselves live in public/factors.json (hand-authored,
// no Python involvement, not synced by `main.py` -- same convention as
// maths.json), each section carrying a `key` (a single factor key, or
// an array when one write-up covers a tightly-related pair/group, e.g.
// PEG's two variants) that this component matches against the scoring-
// formula list's own keys.

interface Block {
  type: 'paragraph' | 'list' | 'formula' | 'table'
  text?: string
  items?: string[]
  code?: string
  headers?: string[]
  rows?: string[][]
}

interface Section {
  heading: string
  key: string | string[]
  blocks: Block[]
}

interface FactorsDoc {
  title: string
  subtitle: string
  sections: Section[]
}

interface ScoringFactorStub {
  key: string
  label: string
}

// Same inline-token renderer as MathsView.tsx (kept duplicated rather
// than shared -- the two pages' content/schema can drift independently).
const TOKEN_RE = /(\{\{(?:raw|calc|out):[\s\S]*?\}\}|`[^`]+`|\*\*[^*]+\*\*)/g

// Factors-page-only: highlight the data PROVIDER a factor's own "Raw
// data" paragraph names (yfinance, Eulerpool, SEC EDGAR, FINRA,
// Interactive Brokers, StockTwits, FinBERT), in plain prose text only --
// never inside a `code` token or {{raw/calc/out:}} span, which already
// carry their own color coding. "SEC EDGAR" is listed before the bare
// "SEC" alternative so a full mention colors as one span, not two.
const PROVIDER_RE = /(SEC EDGAR|yfinance|Eulerpool|Interactive Brokers|StockTwits|FinBERT|FINRA|SEC)/g
function renderProviders(text: string, keyBase: string): ReactNode[] {
  return text.split(PROVIDER_RE).filter((s) => s !== '').map((seg, i) => {
    if (/^(SEC EDGAR|yfinance|Eulerpool|Interactive Brokers|StockTwits|FinBERT|FINRA|SEC)$/.test(seg)) {
      return (
        <span key={`${keyBase}-${i}`} className="maths-provider">
          {seg}
        </span>
      )
    }
    return seg
  })
}

function renderInline(text: string, withInline = true): ReactNode[] {
  const parts = text.split(TOKEN_RE).filter((p) => p !== '')
  return parts.map((part, i) => {
    const color = part.match(/^\{\{(raw|calc|out):([\s\S]*)\}\}$/)
    if (color) {
      return (
        <span key={i} className={`maths-${color[1]}`}>
          {renderInline(color[2], withInline)}
        </span>
      )
    }
    if (withInline && part.startsWith('`') && part.endsWith('`')) {
      return <code key={i}>{part.slice(1, -1)}</code>
    }
    if (withInline && part.startsWith('**') && part.endsWith('**')) {
      return <strong key={i}>{part.slice(2, -2)}</strong>
    }
    return <span key={i}>{renderProviders(part, String(i))}</span>
  })
}

function BlockView({ block }: { block: Block }) {
  if (block.type === 'formula') {
    return <pre>{renderInline(block.code || '', false)}</pre>
  }
  if (block.type === 'table') {
    return (
      <div className="maths-table-scroll">
        <table>
          <thead>
            <tr>
              {(block.headers || []).map((h, i) => (
                <th key={i}>{renderInline(h)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {(block.rows || []).map((row, i) => (
              <tr key={i}>
                {row.map((cell, j) => (
                  <td key={j}>{renderInline(cell)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }
  if (block.type === 'list') {
    return (
      <ul>
        {(block.items || []).map((item, i) => (
          <li key={i}>{renderInline(item)}</li>
        ))}
      </ul>
    )
  }
  return <p>{renderInline(block.text || '')}</p>
}

function sectionKeys(s: Section): string[] {
  return Array.isArray(s.key) ? s.key : [s.key]
}

export default function FactorsPanel() {
  const [doc, setDoc] = useState<FactorsDoc | null>(null)
  const [factorList, setFactorList] = useState<ScoringFactorStub[] | null>(null)
  const [error, setError] = useState(false)
  const [selectedKey, setSelectedKey] = useState<string | null>(null)

  useEffect(() => {
    fetch('/factors.json')
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then(setDoc)
      .catch(() => setError(true))
    fetch(IB_SCORING_FORMULA_URL)
      .then((r) => (r.ok ? r.json() : Promise.reject()))
      .then((d: { factors: ScoringFactorStub[] }) => {
        setFactorList(d.factors)
        if (d.factors.length) setSelectedKey(d.factors[0].key)
      })
      .catch(() => setError(true))
  }, [])

  if (error) return <div className="asset-card">Couldn't load the factor list.</div>
  if (!doc || !factorList) return <div className="asset-card">Loading…</div>

  const section = doc.sections.find((s) => sectionKeys(s).includes(selectedKey || ''))

  return (
    <div className="factors-panel">
      {doc.subtitle && <p className="factors-subtitle">{doc.subtitle}</p>}
      <div className="factors-layout">
        <nav className="factors-nav">
          {factorList.map((f) => {
            const written = doc.sections.some((s) => sectionKeys(s).includes(f.key))
            return (
              <button
                key={f.key}
                type="button"
                className={`factors-nav-btn${f.key === selectedKey ? ' active' : ''}${written ? '' : ' unwritten'}`}
                onClick={() => setSelectedKey(f.key)}
              >
                {f.label}
              </button>
            )
          })}
        </nav>
        <div className="asset-card factors-content">
          {section ? (
            <>
              <h2>{section.heading}</h2>
              {section.blocks.map((block, j) => (
                <BlockView block={block} key={j} />
              ))}
            </>
          ) : (
            <p>Not written up yet.</p>
          )}
        </div>
      </div>
    </div>
  )
}

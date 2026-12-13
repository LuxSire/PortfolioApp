import { useRef, useState } from 'react'
import IbFreshnessBadge from './components/IbFreshnessBadge'
import AccountBar from './components/AccountBar'
import ExportTabButton from './components/ExportTabButton'
import ScreenerView from './pages/ScreenerView'
import PositionsView from './pages/PositionsView'
import TradesView from './pages/TradesView'
import PortfolioView from './pages/PortfolioView'
import FactsheetView from './pages/FactsheetView'
import NewsView from './pages/NewsView'
import ThemesView from './pages/ThemesView'
import SectorsView from './pages/SectorsView'
import HoldersView from './pages/HoldersView'
import RecommendationsView from './pages/RecommendationsView'
import SimulationsView from './pages/SimulationsView'
import TargetView from './pages/TargetView'
import DatasetView from './pages/DatasetView'
import ScoringView from './pages/ScoringView'
import BacktestingView from './pages/BacktestingView'
import MathsView from './pages/MathsView'
import AssetsView from './pages/AssetsView'

// VITE_SCREENER_ONLY=1 (see .env / the screener-only build) means this
// frontend is pointed at screener_server.py -- no IB Gateway connection
// at all, so the two tabs that are nothing BUT live IB state (Positions'
// own streamed quotes/holdings, Trades' today's-fills) have nothing to
// show and are dropped in this mode. Portfolio stays -- its own data
// (portfolio_performance.json) is a Flex-Query snapshot synced in at
// build/predev time same as every other static file, not a live IB
// Gateway read, so it still has something to show. Default (unset) keeps
// every tab, same as always.
const SCREENER_ONLY = import.meta.env.VITE_SCREENER_ONLY === '1'

const ALL_TABS = [
  { key: 'positions', label: 'Positions' },
  { key: 'trades', label: 'Trades' },
  { key: 'portfolio', label: 'Portfolio' },
  { key: 'factsheet', label: 'Factsheet' },
  { key: 'news', label: 'News' },
  { key: 'themes', label: 'Themes' },
  { key: 'sectors', label: 'Sectors' },
  { key: 'holders', label: 'Holders' },
  { key: 'recommendations', label: 'Recommendations' },
  { key: 'simulations', label: 'Simulations' },
  { key: 'target', label: 'Target' },
  { key: 'screener', label: 'Screener' },
  { key: 'backtesting', label: 'Backtesting' },
  { key: 'dataset', label: 'Dataset' },
  { key: 'scoring', label: 'Scoring' },
  { key: 'maths', label: 'Maths' },
  { key: 'assets', label: 'Assets' },
]

const TABS = SCREENER_ONLY ? ALL_TABS.filter((t) => t.key !== 'positions' && t.key !== 'trades') : ALL_TABS

export default function App() {
  const [tab, setTab] = useState(SCREENER_ONLY ? 'portfolio' : 'positions')
  const contentRef = useRef(null)
  const tabLabel = TABS.find((t) => t.key === tab)?.label ?? tab

  return (
    <div className="app">
      <div className="tab-bar">
        {TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            className={`tab-btn${tab === t.key ? ' active' : ''}`}
            onClick={() => setTab(t.key)}
          >
            {t.label}
          </button>
        ))}
        <IbFreshnessBadge />
        <ExportTabButton tabKey={tab} tabLabel={tabLabel} contentRef={contentRef} />
      </div>

      <AccountBar />

      <div className="tab-content" ref={contentRef}>
      {tab === 'screener' && <ScreenerView />}
      {tab === 'positions' && !SCREENER_ONLY && <PositionsView />}
      {tab === 'trades' && !SCREENER_ONLY && <TradesView />}
      {tab === 'portfolio' && <PortfolioView />}
      {tab === 'factsheet' && <FactsheetView />}
      {tab === 'news' && <NewsView />}
      {tab === 'themes' && <ThemesView />}
      {tab === 'sectors' && <SectorsView />}
      {tab === 'holders' && <HoldersView />}
      {tab === 'recommendations' && <RecommendationsView />}
      {tab === 'simulations' && <SimulationsView />}
      {tab === 'target' && <TargetView />}
      {tab === 'dataset' && <DatasetView />}
      {tab === 'scoring' && <ScoringView />}
      {tab === 'backtesting' && <BacktestingView />}
      {tab === 'maths' && <MathsView />}
      {tab === 'assets' && <AssetsView />}
      </div>
    </div>
  )
}

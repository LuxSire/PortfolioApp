import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// ib_server.py's own default port -- see ibStream.js's own IB_STREAM_URL
// etc. comment on why this is duplicated rather than imported (this file
// runs under Node, not the browser bundle). Same VITE_SCREENER_ONLY=1
// switch as ibStream.js/App.jsx: proxy to screener_server.py's 8767
// instead when set, rather than a second env var.
const SCREENER_ONLY = process.env.VITE_SCREENER_ONLY === '1'
const IB_SERVER_URL = `http://localhost:${SCREENER_ONLY ? 8767 : 8765}`

// Every file `npm run dev`'s own predev hook (see package.json's
// sync-data script) copies into public/ once at startup -- proxied to
// ib_server.py here instead of falling through to that one-time-copied
// snapshot, so a later rescore/ibprices/form4/etc. run (which rewrites
// the REAL file, not the copy) shows up on a plain page refresh instead
// of needing `npm run dev` restarted. See ib_server.py's own STATIC_FILES
// dict for the server side of this exact same path list -- keep both in
// sync by hand if either changes. Doesn't help a production `npm run
// build`: a built dist/ is a static snapshot with no dev server behind
// it to proxy through, so that still bakes in whatever sync-data copied
// at build time.
// screener_server.py never serves these -- no IB Gateway connection to
// populate them -- and Positions/Trades (the only tabs that read them)
// are dropped in this mode anyway, so don't proxy them to it (ib_server.py
// gets all of them as usual). portfolio_performance.json stays proxied --
// Portfolio's own tab stays in this mode (see App.jsx's SCREENER_ONLY) and
// reads it as a plain synced static file, not a live IB read.
const PORTFOLIO_ONLY_PATHS = new Set(['/trades.json', '/cash.json', '/l2_depth.json'])
const STATIC_DATA_PATHS = [
  '/sorted_screen.csv',
  '/raw_data.json',
  '/social_sentiment.json',
  '/news_sentiment.json',
  '/price_history.json',
  '/price_history_hourly.json',
  '/price_history_daily_3mo.json',
  '/portfolio_performance.json',
  '/trades.json',
  '/theme_taxonomy.json',
  '/ticker_themes.json',
  '/sec/form4/insider_transactions.json',
  '/sec/13f/institutional_holdings.json',
  '/sec/13f/institutional_holders.json',
  '/recommendations.json',
  '/backtest.json',
  '/cash.json',
  '/l2_depth.json',
  '/ARKK_HOLDINGS.csv',
].filter((path) => !SCREENER_ONLY || !PORTFOLIO_ONLY_PATHS.has(path))

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: Object.fromEntries(STATIC_DATA_PATHS.map((path) => [path, { target: IB_SERVER_URL, changeOrigin: true }])),
  },
})

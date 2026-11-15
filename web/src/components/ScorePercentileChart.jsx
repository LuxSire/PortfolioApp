import { Area, AreaChart, CartesianGrid, ReferenceDot, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

function fmtPctile(v) {
  if (typeof v !== 'number') return '—'
  return v.toFixed(1)
}

function fmtAxisDate(iso) {
  const d = new Date(iso + 'T00:00:00')
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

const CHART_FONT = 'ui-monospace, "SF Mono", "Cascadia Code", "Roboto Mono", Menlo, monospace'
const CHART_TICK_STYLE = { fill: 'var(--muted)', fontSize: 10, fontFamily: CHART_FONT }

function ChartTooltip({ active, payload }) {
  if (!active || !payload || !payload.length) return null
  const point = payload[0].payload
  return (
    <div className="chart-tooltip">
      <span className="chart-tooltip-value">{fmtPctile(point.scorePercentile)}</span>
      <span className="chart-tooltip-date">{fmtAxisDate(point.date)}</span>
    </div>
  )
}

// GET /api/score-history (ib_server.py) -- one point per dated snapshot in
// data/output/history/recommendations <date>.json this ticker appears in
// (see main.snapshot_screen_history/modules.backtest's own use of that
// same directory). scorePercentile is 0-100, 0 = best (Strong Buy end of
// that week's own cross-sectional ranking), 100 = worst (Strong Sell) --
// same "0 = best" convention as every rank this project computes. The Y
// axis is drawn INVERTED (domain [100, 0]) so a rising line always reads
// as "got better," matching the Price History chart's own up-is-good feel
// instead of forcing the viewer to remember this one series runs backwards.
export default function ScorePercentileChart({ data }) {
  const first = data[0]
  const last = data[data.length - 1]
  const changePts = last.scorePercentile - first.scorePercentile

  const xTickCount = Math.min(5, data.length)
  const xTicks = [
    ...new Set(
      Array.from({ length: xTickCount }, (_, i) =>
        data[Math.round((i * (data.length - 1)) / (xTickCount - 1 || 1))].date
      )
    ),
  ]

  return (
    <div className="asset-card">
      <h2>
        Score Percentile
        <span className="chart-last-price">{fmtPctile(last.scorePercentile)}</span>
        {Number.isFinite(changePts) && changePts !== 0 && (
          // Falling percentile = improving rank = "good", same inverted
          // sense as the chart's own Y axis.
          <span className={`chart-change ${changePts <= 0 ? 'good' : 'bad'}`}>
            {(changePts > 0 ? '+' : '') + changePts.toFixed(1)}
          </span>
        )}
      </h2>
      <div className="chart-wrap">
        <ResponsiveContainer width="100%" height={260}>
          <AreaChart data={data} margin={{ top: 12, right: 4, bottom: 4, left: 4 }}>
            <CartesianGrid stroke="var(--line)" vertical={false} />
            <XAxis
              dataKey="date"
              type="category"
              ticks={xTicks}
              tickFormatter={fmtAxisDate}
              tick={CHART_TICK_STYLE}
              axisLine={false}
              tickLine={false}
            />
            <YAxis
              domain={[100, 0]}
              ticks={[0, 50, 100]}
              tickFormatter={fmtPctile}
              orientation="right"
              width={56}
              axisLine={false}
              tickLine={false}
              tick={CHART_TICK_STYLE}
            />
            <Tooltip content={<ChartTooltip />} cursor={{ stroke: 'var(--muted)', strokeOpacity: 0.5 }} />
            <Area
              type="monotone"
              dataKey="scorePercentile"
              stroke="var(--accent)"
              strokeWidth={2}
              fill="var(--accent)"
              fillOpacity={0.1}
              dot={false}
              activeDot={{ r: 4, fill: 'var(--accent)', stroke: 'var(--surface)', strokeWidth: 2 }}
              isAnimationActive={false}
            />
            <ReferenceDot
              x={last.date}
              y={last.scorePercentile}
              r={4}
              fill="var(--accent)"
              stroke="var(--surface)"
              strokeWidth={2}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
    </div>
  )
}

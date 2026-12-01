/*
 * Chart.js (UMD, window.Chart) with the console's tokens. Every chart has an
 * accessible data table ("Mostra i dati"), an aria-label on its canvas, an
 * empty state, and no animation. Charts are rebuilt on theme changes.
 * Tooltips are Chart.js canvas tooltips (never HTML).
 */
import { h } from './dom.js'
import { cssVar, onThemeChange } from './theme.js'

const HEIGHTS = [120, 160, 200, 240, 280, 320, 360, 400, 440, 480]

export function chartsAvailable () {
  return typeof window.Chart === 'function'
}

/** Colours and font read from the CSS tokens of the current theme. */
export function chartTheme () {
  const body = getComputedStyle(document.body || document.documentElement)
  return {
    text: cssVar('--smr-chart-text'),
    grid: cssVar('--smr-chart-grid'),
    surface: cssVar('--smr-surface'),
    font: body.fontFamily,
    series: {
      done: cssVar('--smr-series-done'),
      failed: cssVar('--smr-series-failed'),
      refused: cssVar('--smr-series-refused'),
      other: cssVar('--smr-series-other'),
      active: cssVar('--smr-series-active')
    },
    categorical: [1, 2, 3, 4, 5, 6, 7, 8].map((n) => cssVar('--smr-cat-' + n))
  }
}

function applyDefaults (theme) {
  const Chart = window.Chart
  Chart.defaults.color = theme.text
  Chart.defaults.borderColor = theme.grid
  Chart.defaults.font.family = theme.font
  Chart.defaults.animation = false
}

function heightClass (height) {
  const wanted = Number(height) || 240
  const best = HEIGHTS.reduce((a, b) => (Math.abs(b - wanted) < Math.abs(a - wanted) ? b : a))
  return 'smr-chart-h-' + best
}

function dataTable (spec) {
  const table = h('table', { class: 'table table-sm smr-chart-table' })
  const columns = (spec && spec.columns) || []
  const rows = (spec && spec.rows) || []
  table.append(h('thead', null, h('tr', null, ...columns.map((label) => h('th', { attrs: { scope: 'col' }, text: String(label) })))))
  table.append(h('tbody', null, ...rows.map((row) => h('tr', null, ...row.map((cell, index) => (
    index === 0 ? h('th', { attrs: { scope: 'row' }, text: String(cell ?? '') }) : h('td', { text: String(cell ?? '') })
  ))))))
  return table
}

function forceOptions (config) {
  const result = config || {}
  result.options = result.options || {}
  result.options.animation = false
  result.options.maintainAspectRatio = false
  result.options.responsive = true
  return result
}

/**
 * o: { label (string or () => string: the canvas aria-label), height (240),
 * build(theme) -> Chart.js config, table() -> { columns, rows }, isEmpty(),
 * emptyText ('Nessun dato nel periodo') }. Returns { update(), destroy() }.
 */
export function createChart (host, o) {
  const label = () => (typeof o.label === 'function' ? o.label() : String(o.label || 'Grafico'))
  const canvas = h('canvas', { role: 'img', aria: { label: label() } })
  const frame = h('div', { class: ['smr-chart', heightClass(o.height)] }, canvas)
  const empty = h('p', { class: 'smr-chart-empty', hidden: true, text: o.emptyText || 'Nessun dato nel periodo' })
  const summary = h('summary', { text: 'Mostra i dati' })
  const details = h('details', { class: 'smr-chart-data' }, summary)
  host.replaceChildren(frame, empty, details)
  let chart = null
  let destroyed = false

  function renderTable () {
    const old = details.querySelector('table')
    const table = dataTable(o.table ? o.table() : null)
    if (old) old.replaceWith(table)
    else details.append(table)
  }

  function build () {
    if (chart) {
      chart.destroy()
      chart = null
    }
    if (!chartsAvailable()) {
      frame.replaceChildren(h('p', { class: 'smr-chart-empty', text: 'Grafico non disponibile' }))
      details.open = true
      return
    }
    const theme = chartTheme()
    applyDefaults(theme)
    chart = new window.Chart(canvas, forceOptions(o.build(theme)))
  }

  function update () {
    if (destroyed) return
    const isEmpty = o.isEmpty ? Boolean(o.isEmpty()) : false
    canvas.setAttribute('aria-label', label())
    renderTable()
    frame.hidden = isEmpty
    empty.hidden = !isEmpty
    details.hidden = isEmpty
    if (isEmpty) {
      if (chart) {
        chart.destroy()
        chart = null
      }
      return
    }
    if (!chart) {
      build()
      return
    }
    const config = forceOptions(o.build(chartTheme()))
    if (config.type && chart.config.type !== config.type) {
      build()
      return
    }
    chart.data = config.data
    chart.options = config.options
    chart.update('none')
  }

  const offTheme = onThemeChange(() => {
    if (!destroyed && chart) build()
  })
  update()
  return {
    update,
    destroy () {
      destroyed = true
      offTheme()
      if (chart) chart.destroy()
      chart = null
    }
  }
}

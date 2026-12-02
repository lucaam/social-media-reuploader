/*
 * The six charts of Panoramica (api/dashboard), on core/charts.js.
 *
 * Every chart has its card, an aria-label, the "Mostra i dati" table and
 * the "Nessun dato nel periodo" empty state (from createChart). Colours are
 * the --smr-series-* / --smr-cat-* tokens only, always the same colour for
 * the same entity (never by rank); the stacking order (Completate, Altre,
 * Rifiutate, Fallite) keeps the green/red pair (the closest one for
 * colour-blind readers in the light theme) apart,
 * and the segments are separated by a 2px gap in the surface colour. The
 * site and error charts open the filtered requests on click; the same
 * destinations are links under the chart, for keyboard and touch users.
 * "Siti" groups by canonical site (api/dashboard `sites`: TikTok and its
 * vm.tiktok.com links are one site), "Tipi di contenuto" counts the
 * delivered requests only. "Errori più frequenti" counts failures only (not
 * the refusals): the ones of the running version, and in a second series
 * those decided by older versions; "Esiti" has a segment for every status,
 * so its table adds up to the total.
 */
import { h, icon, internalLink } from '../core/dom.js'
import { fmtDate, fmtNumber, fmtPercent } from '../core/format.js'
import { createChart } from '../core/charts.js'
import { errorMeta, mediaMeta } from '../core/labels.js'
import { href, navigate } from '../core/router.js'

const BAR = 24 // px: the bars never fill their slot
const GAP = 2 // px: surface gap between touching marks
const TICK_LABEL_MAX = 26
const UNKNOWN_SITE = 'Sito non riconosciuto'

const hourFmt = new Intl.DateTimeFormat('it-IT', { hour: '2-digit', minute: '2-digit' })
const dayFmt = new Intl.DateTimeFormat('it-IT', { day: '2-digit', month: '2-digit' })
const dayLongFmt = new Intl.DateTimeFormat('it-IT', { weekday: 'short', day: 'numeric', month: 'long' })
const hourLongFmt = new Intl.DateTimeFormat('it-IT', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })

/** The outcome segments of "Esiti", in a colour-blind-safe neighbour order. */
const OUTCOMES = [
  { key: 'done', label: 'Completate', color: (t) => t.series.done },
  { key: 'duplicate', label: 'Duplicati', color: (t) => t.categorical[6] },
  { key: 'cancelled', label: 'Annullate', color: (t) => t.series.other },
  { key: 'rate_limited', label: 'Rifiutate (limite)', color: (t) => t.series.refused },
  { key: 'aborted', label: 'Interrotte', color: (t) => t.categorical[1] },
  { key: 'failed', label: 'Fallite', color: (t) => t.series.failed },
  { key: 'outdated_failed', label: 'Fallite con versioni precedenti', color: (t) => t.categorical[7], optional: true },
  { key: 'active', label: 'In corso', color: (t) => t.series.active },
  // the statuses of v0.8.x (pending, unlimited) and any unknown one
  { key: 'legacy', label: 'Versione precedente', color: (t) => t.categorical[2], optional: true, value: (totals) => (Number(totals.legacy) || 0) + (Number(totals.other) || 0) }
]

/** The count of an outcome segment in the totals. */
function outcomeValue (item, totals) {
  return item.value ? item.value(totals) : Number(totals[item.key]) || 0
}
const REST_LABEL = 'Altri errori'


function sum (values) {
  return values.reduce((total, value) => total + (Number(value) || 0), 0)
}

function truncate (text, max) {
  const value = String(text ?? '')
  return value.length > max ? value.slice(0, max - 1) + '…' : value
}

function plural (n, one, many) {
  return fmtNumber(n) + ' ' + (Number(n) === 1 ? one : many)
}

function legend (theme) {
  return {
    position: 'bottom',
    labels: { color: theme.text, boxWidth: 10, boxHeight: 10, usePointStyle: true, pointStyle: 'rectRounded', padding: 14 }
  }
}

function valueAxis (theme, extra) {
  return {
    beginAtZero: true,
    grid: { color: theme.grid, drawTicks: false },
    border: { display: false },
    ticks: { color: theme.text, precision: 0, padding: 6 },
    ...(extra || {})
  }
}

function categoryAxis (theme, extra) {
  return {
    grid: { display: false },
    border: { color: theme.grid },
    ticks: { color: theme.text },
    ...(extra || {})
  }
}

function barDataset (label, data, color, theme, extra) {
  return {
    label,
    data,
    backgroundColor: color,
    hoverBackgroundColor: color,
    borderColor: theme.surface,
    borderWidth: GAP,
    borderSkipped: 'start',
    borderRadius: 4,
    maxBarThickness: BAR,
    ...(extra || {})
  }
}

/** Ticks of a category axis on the y side: long labels are shortened (tooltip and table keep them whole). */
function shortTicks (theme) {
  return {
    color: theme.text,
    callback (value) {
      return truncate(this.getLabelForValue(value), TICK_LABEL_MAX)
    }
  }
}

function pointLabel (iso, bucketSeconds) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso)
  return bucketSeconds >= 86400 ? dayFmt.format(d) : hourFmt.format(d)
}

function pointTitle (iso, bucketSeconds) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso)
  return bucketSeconds >= 86400 ? dayLongFmt.format(d) : hourLongFmt.format(d)
}

function siteLabel (item) {
  return item.name || item.site || UNKNOWN_SITE
}

function chartCard (o) {
  const titleId = 'overview-chart-' + o.key + '-title'
  const host = h('div', { class: 'smr-chart-host', data: { chart: o.key } })
  const links = o.links ? h('nav', { class: 'smr-chart-links', hidden: true, aria: { label: o.links } }) : null
  const card = h('section', { class: ['card', 'smr-card', 'h-100'], aria: { labelledby: titleId }, data: { 'chart-card': o.key } },
    h('div', { class: 'card-body' },
      h('h2', { id: titleId, class: 'smr-card-title', text: o.title }),
      o.description ? h('p', { class: 'smr-card-description text-body-secondary', text: o.description }) : null,
      host,
      links))
  return { card, host, links }
}

function renderLinks (nav, prefix, items) {
  if (!nav) return
  nav.hidden = !items.length
  nav.replaceChildren(
    h('span', { class: 'smr-chart-links-label', text: prefix }),
    h('ul', null, ...items.map((item) => h('li', null,
      internalLink(item.href, [icon('funnel'), h('span', { text: item.label })], { class: 'smr-chart-link', title: item.title })))))
}

/**
 * Build the chart cards. getData() returns the current api/dashboard
 * payload (or null). Returns { el, update(), destroy() }; update() renders
 * the current data (the charts are created on the first one).
 */
export function overviewCharts (getData) {
  const data = () => getData() || null
  const period = () => (data() && data().window) || { start: null, bucket_seconds: 3600 }
  const cards = {
    trend: chartCard({ key: 'trend', title: 'Andamento', description: 'Richieste ricevute nel periodo, per esito.' }),
    outcomes: chartCard({ key: 'outcomes', title: 'Esiti' }),
    providers: chartCard({ key: 'providers', title: 'Siti', links: 'Richieste per sito' }),
    media: chartCard({ key: 'media', title: 'Tipi di contenuto', description: 'Consegnate per tipo di contenuto.' }),
    errors: chartCard({ key: 'errors', title: 'Errori più frequenti', links: 'Richieste per errore' }),
    durations: chartCard({ key: 'durations', title: "Durata dell'elaborazione", description: 'Richieste completate, per durata.' })
  }
  const col = (cls, card) => h('div', { class: cls }, card.card)
  const el = h('div', { class: 'row g-3' },
    col('col-12', cards.trend),
    col('col-12 col-lg-5', cards.outcomes),
    col('col-12 col-lg-7', cards.providers),
    col('col-12 col-lg-5', cards.media),
    col('col-12 col-lg-7', cards.errors),
    col('col-12', cards.durations))

  const points = () => (data() && data().timeseries && data().timeseries.points) || []
  const totals = () => (data() && data().totals) || {}
  const sites = () => (data() && data().sites) || []
  const media = () => (data() && data().media_types) || []
  const errors = () => (data() && data().error_codes) || []
  const errorRest = () => (data() && data().error_codes_rest) || { count: 0, outdated: 0 }
  // the bars of "Errori più frequenti": the codes, then the folded rest
  const errorBars = () => {
    const list = errors().map((item) => ({ ...item, label: errorMeta(item.error_code).label, outdated: Number(item.outdated) || 0 }))
    const rest = errorRest()
    if (Number(rest.count) || Number(rest.outdated)) list.push({ error_code: null, label: REST_LABEL, count: Number(rest.count) || 0, outdated: Number(rest.outdated) || 0, last_at: null })
    return list
  }
  const hasOutdated = () => errorBars().some((item) => item.outdated > 0)
  const histogram = () => (data() && data().duration_histogram) || { labels: [], counts: [] }
  const bucket = () => period().bucket_seconds || 3600

  const charts = []
  let created = false

  /** The requests of a code; error_code=none (no code) needs status=failed. */
  function errorQuery (item) {
    return item.error_code === 'none' ? { error_code: item.error_code, status: 'failed' } : { error_code: item.error_code }
  }

  function openRequests (query) {
    const start = period().start
    navigate('requests', { ...query, from: start })
  }

  function clickable (handler) {
    return {
      onHover (event, elements) {
        const canvas = event && event.native && event.native.target
        if (canvas && canvas.classList) canvas.classList.toggle('smr-chart-clickable', elements.length > 0)
      },
      onClick (event, elements) {
        if (elements.length) handler(elements[0].index)
      }
    }
  }

  function create () {
    created = true
    charts.push(createChart(cards.trend.host, {
      label: () => 'Andamento: ' + plural(totals().total || 0, 'richiesta', 'richieste') + ' nel periodo',
      height: 240,
      isEmpty: () => !sum(points().map((p) => p.total)),
      build: (theme) => {
        const list = points()
        const series = [
          ['Completate', 'done', theme.series.done],
          ['Altre', 'other', theme.series.other],
          ['Rifiutate', 'refused', theme.series.refused],
          ['Fallite', 'failed', theme.series.failed]
        ]
        return {
          type: 'bar',
          data: {
            labels: list.map((p) => pointLabel(p.t, bucket())),
            datasets: series.map(([label, key, color]) => barDataset(label, list.map((p) => p[key] || 0), color, theme, { stack: 'esiti' }))
          },
          options: {
            interaction: { mode: 'index', intersect: false },
            scales: {
              x: categoryAxis(theme, { stacked: true, ticks: { color: theme.text, maxRotation: 0, autoSkip: true, autoSkipPadding: 12 } }),
              y: valueAxis(theme, { stacked: true })
            },
            plugins: {
              legend: legend(theme),
              tooltip: {
                callbacks: {
                  title: (items) => (items.length ? pointTitle(list[items[0].dataIndex].t, bucket()) : ''),
                  footer: (items) => (items.length ? 'Totale: ' + fmtNumber(list[items[0].dataIndex].total) : '')
                }
              }
            }
          }
        }
      },
      table: () => ({
        columns: [bucket() >= 86400 ? 'Giorno' : 'Ora', 'Completate', 'Altre', 'Rifiutate', 'Fallite', 'Totale'],
        rows: points().map((p) => [pointTitle(p.t, bucket()), p.done, p.other, p.refused, p.failed, p.total])
      })
    }))

    charts.push(createChart(cards.outcomes.host, {
      label: () => {
        const t = totals()
        return 'Esiti: ' + plural(t.total || 0, 'richiesta', 'richieste') + ', ' + fmtNumber(t.done || 0) + ' completate, ' + fmtNumber(t.failed || 0) + ' fallite'
      },
      height: 280,
      isEmpty: () => !(totals().total > 0),
      build: (theme) => {
        const t = totals()
        const shown = OUTCOMES.filter((item) => outcomeValue(item, t) > 0)
        return {
          type: 'doughnut',
          data: {
            labels: shown.map((item) => item.label),
            datasets: [{
              label: 'Richieste',
              data: shown.map((item) => outcomeValue(item, t)),
              backgroundColor: shown.map((item) => item.color(theme)),
              hoverBackgroundColor: shown.map((item) => item.color(theme)),
              borderColor: theme.surface,
              hoverBorderColor: theme.surface,
              borderWidth: GAP,
              borderRadius: 2
            }]
          },
          options: {
            cutout: '62%',
            plugins: {
              legend: legend(theme),
              tooltip: {
                callbacks: {
                  label: (item) => item.label + ': ' + fmtNumber(item.raw) + ' (' + fmtPercent(item.raw / (t.total || 1)) + ')'
                }
              }
            }
          }
        }
      },
      table: () => {
        const t = totals()
        // the optional segments only when they have requests (older versions)
        const listed = OUTCOMES.filter((item) => !item.optional || outcomeValue(item, t) > 0)
        return {
          columns: ['Esito', 'Richieste', 'Quota'],
          rows: listed.map((item) => [item.label, outcomeValue(item, t), fmtPercent(outcomeValue(item, t) / (t.total || 1))])
        }
      }
    }))

    charts.push(createChart(cards.providers.host, {
      label: () => 'Siti: ' + plural(sites().length, 'sito', 'siti') + (sites().length ? ', il primo è ' + siteLabel(sites()[0]) : ''),
      height: 280,
      isEmpty: () => !sites().length,
      build: (theme) => {
        const list = sites()
        const series = [
          ['Completate', 'done', theme.series.done],
          ['Rifiutate', 'refused', theme.series.refused],
          ['Fallite', 'failed', theme.series.failed]
        ]
        return {
          type: 'bar',
          data: {
            labels: list.map(siteLabel),
            datasets: series.map(([label, key, color]) => barDataset(label, list.map((item) => item[key] || 0), color, theme, { stack: 'siti' }))
          },
          options: {
            indexAxis: 'y',
            interaction: { mode: 'index', intersect: false, axis: 'y' },
            scales: {
              x: valueAxis(theme, { stacked: true }),
              y: categoryAxis(theme, { stacked: true, ticks: shortTicks(theme) })
            },
            plugins: {
              legend: legend(theme),
              tooltip: { callbacks: { footer: (items) => (items.length ? 'Totale: ' + fmtNumber(list[items[0].dataIndex].total) + ' · clic per aprire le richieste' : '') } }
            },
            ...clickable((index) => {
              const item = list[index]
              if (item) openRequests({ site: item.site || 'none' })
            })
          }
        }
      },
      table: () => ({
        columns: ['Sito', 'Richieste', 'Completate', 'Rifiutate', 'Fallite'],
        rows: sites().map((item) => [siteLabel(item), item.total, item.done, item.refused, item.failed])
      })
    }))

    charts.push(createChart(cards.media.host, {
      label: () => 'Consegnate per tipo di contenuto: ' + (media().length ? media().map((item) => mediaMeta(item.media_type).label + ' ' + fmtNumber(item.total)).join(', ') : 'nessuna'),
      height: 280,
      isEmpty: () => !media().length,
      build: (theme) => {
        const list = media()
        return {
          type: 'bar',
          data: {
            labels: list.map((item) => mediaMeta(item.media_type).label),
            datasets: [barDataset('Consegnate', list.map((item) => item.total), theme.categorical[0], theme)]
          },
          options: {
            indexAxis: 'y',
            scales: { x: valueAxis(theme), y: categoryAxis(theme) },
            plugins: { legend: { display: false } }
          }
        }
      },
      table: () => ({
        columns: ['Tipo', 'Consegnate'],
        rows: media().map((item) => [mediaMeta(item.media_type).label, item.total])
      })
    }))

    charts.push(createChart(cards.errors.host, {
      label: () => {
        const list = errorBars()
        const t = totals()
        const head = list.length
          ? list.slice(0, 3).map((item) => item.label + ' ' + fmtNumber(item.count + item.outdated)).join(', ')
          : 'nessuno'
        const old = Number(t.outdated_failed) || 0
        return 'Errori più frequenti: ' + head + (old ? ' (' + plural(old, 'da una versione precedente', 'da versioni precedenti') + ')' : '')
      },
      height: 320,
      isEmpty: () => !errorBars().length,
      build: (theme) => {
        const list = errorBars()
        const datasets = [barDataset('Versione attuale', list.map((item) => item.count), theme.series.failed, theme, { stack: 'errori' })]
        if (hasOutdated()) {
          datasets.push(barDataset('Versioni precedenti', list.map((item) => item.outdated), theme.categorical[7], theme, { stack: 'errori' }))
        }
        return {
          type: 'bar',
          data: { labels: list.map((item) => item.label), datasets },
          options: {
            indexAxis: 'y',
            interaction: { mode: 'index', intersect: false, axis: 'y' },
            scales: { x: valueAxis(theme, { stacked: true }), y: categoryAxis(theme, { stacked: true, ticks: shortTicks(theme) }) },
            plugins: {
              legend: hasOutdated() ? legend(theme) : { display: false },
              tooltip: {
                callbacks: {
                  footer: (items) => {
                    const item = items.length ? list[items[0].dataIndex] : null
                    if (!item) return ''
                    return item.error_code ? 'Ultima: ' + fmtDate(item.last_at) + ' · clic per aprire le richieste' : ''
                  }
                }
              }
            },
            ...clickable((index) => {
              const item = list[index]
              if (item && item.error_code) openRequests(errorQuery(item))
            })
          }
        }
      },
      table: () => ({
        columns: hasOutdated() ? ['Errore', 'Versione attuale', 'Versioni precedenti', 'Ultima volta'] : ['Errore', 'Richieste', 'Ultima volta'],
        rows: errorBars().map((item) => (hasOutdated()
          ? [item.label, item.count, item.outdated, item.last_at ? fmtDate(item.last_at) : '—']
          : [item.label, item.count, item.last_at ? fmtDate(item.last_at) : '—']))
      })
    }))

    charts.push(createChart(cards.durations.host, {
      label: () => "Durata dell'elaborazione: " + plural(sum(histogram().counts), 'richiesta completata', 'richieste completate'),
      height: 240,
      isEmpty: () => !sum(histogram().counts),
      build: (theme) => {
        const hist = histogram()
        return {
          type: 'bar',
          data: {
            labels: hist.labels,
            datasets: [barDataset('Richieste', hist.counts, theme.categorical[0], theme, { maxBarThickness: 40 })]
          },
          options: {
            scales: { x: categoryAxis(theme), y: valueAxis(theme) },
            plugins: { legend: { display: false } }
          }
        }
      },
      table: () => {
        const hist = histogram()
        return { columns: ['Durata', 'Richieste'], rows: hist.labels.map((label, index) => [label, hist.counts[index] || 0]) }
      }
    }))
  }

  function update () {
    if (!data()) return
    if (!created) create()
    else for (const chart of charts) chart.update()
    const start = period().start
    renderLinks(cards.providers.links, 'Apri le richieste:', sites().map((item) => ({
      href: href('requests', { site: item.site || 'none', from: start }),
      label: siteLabel(item),
      title: siteLabel(item) + ': ' + plural(item.total, 'richiesta', 'richieste')
    })))
    renderLinks(cards.errors.links, 'Apri le richieste:', errors().map((item) => ({
      href: href('requests', { ...errorQuery(item), from: start }),
      label: errorMeta(item.error_code).label,
      title: errorMeta(item.error_code).label + ': ' + plural((Number(item.count) || 0) + (Number(item.outdated) || 0), 'richiesta fallita', 'richieste fallite')
    })))
  }

  return {
    el,
    update,
    destroy () {
      for (const chart of charts) chart.destroy()
      charts.length = 0
      created = false
    }
  }
}

/*
 * Panoramica: "is everything OK, and what happened in the period?"
 *
 * Data: GET api/dashboard?hours=<24|168|720>&top=10 (one primary resource,
 * reloaded by live events at most every 5 s and every 60 s while visible,
 * so the window keeps rolling), plus the store keys 'worker' (pushed by
 * the WebSocket: the worker card changes at once), 'live' and
 * 'runtimeConfig' (configuration warnings, live clients).
 */
import { get } from '../core/api.js'
import { workerPill } from '../core/badges.js'
import { emptyState, errorState, h, icon, internalLink, loadStylesheet, timeEl } from '../core/dom.js'
import { fmtBytes, fmtDelta, fmtNumber, fmtPercent, fmtSeconds } from '../core/format.js'
import { LIVE_STATE, errorMeta } from '../core/labels.js'
import { href, setQuery } from '../core/router.js'
import * as store from '../core/state.js'
import { getPref, setPref } from '../core/theme.js'
import { overviewCharts } from './overview-charts.js'

export const WINDOWS = Object.freeze([
  Object.freeze({ key: '24h', hours: 24, label: '24 ore', long: 'Ultime 24 ore', previous: 'rispetto alle 24 ore precedenti' }),
  Object.freeze({ key: '7d', hours: 168, label: '7 giorni', long: 'Ultimi 7 giorni', previous: 'rispetto ai 7 giorni precedenti' }),
  Object.freeze({ key: '30d', hours: 720, label: '30 giorni', long: 'Ultimi 30 giorni', previous: 'rispetto ai 30 giorni precedenti' })
])
const PREF = 'overview-window'
const RELOAD_ON = ['request_created', 'request_status', 'request_updated', 'queue_cleared', 'history_cleared',
  'history_pruned', 'rate_limit_changed', 'chat_unlimited', 'chat_unlimited_all']
const ROLLING_MS = 60000
const ATTENTION_ERRORS = 5
const DELTA_HIDDEN = ' rispetto al periodo precedente'

function windowOf (key) {
  return WINDOWS.find((item) => item.key === key) || null
}

function plural (n, one, many) {
  return fmtNumber(n) + ' ' + (Number(n) === 1 ? one : many)
}

function skeleton () {
  return h('span', { class: 'smr-skeleton smr-overview-skeleton', aria: { hidden: 'true' } })
}

/**
 * core/views.js moves the focus to the view's h1 right after show(); on the
 * first show the module loads asynchronously, so the user may already have
 * opened a menu or a dialog: give the focus back to it.
 */
function keepFocusInPopups () {
  const active = document.activeElement
  if (!active || typeof active.closest !== 'function' || !active.closest('[role=menu]:not([hidden]), dialog[open]')) return
  queueMicrotask(() => {
    if (active.isConnected && document.activeElement !== active) active.focus()
  })
}

/** The KPI cards: which way is good news for each delta. */
const KPIS = [
  { key: 'total', label: 'Richieste', rise: 'neutral' },
  { key: 'done', label: 'Completate', rise: 'good' },
  { key: 'failed', label: 'Fallite', rise: 'bad' },
  { key: 'refused', label: 'Rifiutate', rise: 'bad' },
  { key: 'bytes', label: 'Dati', rise: null },
  { key: 'duration', label: 'Durata mediana', rise: null }
]

function deltaNode (current, previous, rise, previousText) {
  const delta = fmtDelta(current, previous)
  if (!delta) return null
  const tone = delta.direction === 'flat'
    ? 'flat'
    : rise === 'neutral' ? 'neutral' : (delta.direction === 'up') === (rise === 'good') ? 'good' : 'bad'
  const arrow = delta.direction === 'up' ? 'arrow-up-right' : delta.direction === 'down' ? 'arrow-down-right' : 'dash'
  return h('span', {
    class: ['smr-delta', delta.direction, tone],
    title: 'Periodo precedente: ' + fmtNumber(previous) + ' (' + previousText + ')',
    data: { direction: delta.direction }
  }, icon(arrow), h('span', { class: 'smr-delta-text', text: delta.text }), h('span', { class: 'visually-hidden', text: DELTA_HIDDEN }))
}

export default function createView (ctx) {
  loadStylesheet('static/views/overview.css')
  ctx.root.classList.add('smr-overview')

  let period = windowOf(getPref(PREF, '24h')) || WINDOWS[0]
  let lastData = null
  let loadedAt = 0
  const disposers = []

  // ---------------------------------------------------------------- header
  const windowButtons = WINDOWS.map((item) => h('button', {
    type: 'button',
    class: 'btn btn-sm btn-outline-secondary',
    text: item.label,
    aria: { pressed: 'false' },
    data: { window: item.key },
    on: {
      click: () => {
        setPref(PREF, item.key)
        if (item.key === period.key && ctx.route().query.get('w') === item.key) return
        setQuery({ w: item.key })
      }
    }
  }))
  const selector = h('div', { class: 'btn-group smr-window', role: 'group', aria: { label: 'Periodo' } }, ...windowButtons)
  ctx.header({ title: 'Panoramica', description: 'Lo stato del servizio e cosa è successo nel periodo.', actions: [selector] })

  function renderSelector () {
    for (const button of windowButtons) {
      const active = button.dataset.window === period.key
      button.setAttribute('aria-pressed', active ? 'true' : 'false')
      button.classList.toggle('active', active)
    }
  }

  // ------------------------------------------------------- service strip
  const workerBody = h('div', { class: 'smr-strip-body' })
  const queueBody = h('div', { class: 'smr-strip-body' }, skeleton())
  const chatsBody = h('div', { class: 'smr-strip-body' }, skeleton())
  const liveBody = h('div', { class: 'smr-strip-body' })

  function stripCard (key, title, body, link) {
    const titleId = 'overview-strip-' + key
    const heading = h('h3', { id: titleId, class: 'smr-strip-title' },
      link ? internalLink(link, [h('span', { text: title }), icon('chevron-right', { class: 'smr-strip-chevron' })], { class: 'stretched-link' }) : title)
    return h('div', { class: 'col-6 col-lg-3' },
      h('section', { class: ['card', 'smr-card', 'h-100', 'smr-strip-card', link ? 'smr-strip-link' : null], aria: { labelledby: titleId }, data: { strip: key } },
        h('div', { class: 'card-body' }, heading, body)))
  }

  const strip = h('section', { class: 'smr-section', aria: { labelledby: 'overview-strip-title' } },
    h('h2', { id: 'overview-strip-title', class: 'smr-section-title', text: 'Stato del servizio' }),
    h('div', { class: 'row g-3' },
      stripCard('worker', 'Worker', workerBody, null),
      stripCard('queue', 'Coda', queueBody, href('queue')),
      stripCard('chats', 'Chat bloccate', chatsBody, href('chats', { blocked: 1 })),
      stripCard('live', 'Connessione', liveBody, null)))

  function renderWorker (worker) {
    if (!worker) {
      workerBody.replaceChildren(skeleton())
      return
    }
    const running = Array.isArray(worker.running) ? worker.running.length : 0
    if (!worker.heartbeat_at) {
      workerBody.replaceChildren(
        h('div', { class: 'smr-strip-main' }, workerPill(worker)),
        h('p', { class: 'smr-strip-sub', text: 'nessun segnale in questo database' }))
      return
    }
    workerBody.replaceChildren(
      h('div', { class: 'smr-strip-main' }, workerPill(worker)),
      h('p', { class: 'smr-strip-sub' }, worker.heartbeat_at ? timeEl(worker.heartbeat_at, { prefix: 'ultimo segnale ' }) : 'nessun segnale'),
      h('p', { class: 'smr-strip-sub', data: { field: 'version' } }, worker.version ? 'versione ' + worker.version : 'versione sconosciuta'),
      h('p', { class: 'smr-strip-sub', data: { field: 'jobs' } },
        fmtNumber(running) + '/' + (worker.workers === null || worker.workers === undefined ? '—' : fmtNumber(worker.workers)) + ' job in esecuzione'))
  }

  function renderQueueCard (current) {
    queueBody.replaceChildren(
      h('p', { class: 'smr-strip-value', data: { field: 'queued' } }, h('span', { class: 'smr-strip-number', text: fmtNumber(current.queued) }), ' in coda'),
      h('p', { class: 'smr-strip-sub' },
        h('span', { data: { field: 'deferred' }, text: plural(current.deferred, 'differita', 'differite') }), ' · ',
        h('span', { data: { field: 'running' }, text: fmtNumber(current.running) + ' in esecuzione' })))
  }

  function renderChatsCard (current) {
    chatsBody.replaceChildren(
      h('p', { class: 'smr-strip-value', data: { field: 'limited' } }, h('span', { class: 'smr-strip-number', text: fmtNumber(current.limited_chats) })),
      h('p', { class: 'smr-strip-sub', text: Number(current.limited_chats) === 1 ? 'bloccata dal limite di frequenza' : 'bloccate dal limite di frequenza' }))
  }

  function renderLive () {
    const live = store.get('live')
    const state = Object.prototype.hasOwnProperty.call(LIVE_STATE, live) ? live : 'connecting'
    const meta = LIVE_STATE[state]
    const cfg = store.get('runtimeConfig')
    const clients = cfg && cfg.gui ? Number(cfg.gui.ws_clients) : NaN
    const nodes = [
      h('div', { class: 'smr-strip-main' },
        h('span', { class: ['smr-pill', 'tone-' + meta.tone], title: meta.title, data: { state } },
          h('span', { class: 'smr-pill-dot', aria: { hidden: 'true' } }), icon(meta.icon), h('span', { text: meta.label }))),
      h('p', { class: 'smr-strip-sub', text: meta.title })
    ]
    // a snapshot of api/config (loaded once by the shell): shown only when known
    if (Number.isFinite(clients) && clients > 0) {
      nodes.push(h('p', { class: 'smr-strip-sub', data: { field: 'clients' }, text: fmtNumber(clients) + ' client in tempo reale' }))
    }
    liveBody.replaceChildren(...nodes)
  }

  // ---------------------------------------------------------- attention
  const attentionList = h('ul', { class: 'smr-attention-list', hidden: true })
  const attentionEmpty = h('div', { class: 'smr-attention-empty', hidden: true }, emptyState({ icon: 'check2-circle', title: 'Tutto in ordine' }))
  const attentionBody = h('div', { class: 'smr-attention-body' }, h('p', { class: 'smr-attention-loading' }, skeleton()))
  const attention = h('section', { class: ['card', 'smr-card', 'smr-section', 'smr-attention'], aria: { labelledby: 'overview-attention-title' } },
    h('div', { class: 'card-body' },
      h('h2', { id: 'overview-attention-title', class: 'smr-card-title', text: 'Da controllare' }),
      attentionBody))

  function attentionItems (data) {
    const items = []
    if (!data) return items
    const start = data.window && data.window.start
    const totals = data.totals || {}
    if (Number(totals.failed) > 0) {
      items.push({
        key: 'failed',
        tone: 'danger',
        icon: 'x-octagon',
        text: Number(totals.failed) === 1 ? '1 richiesta fallita nel periodo' : fmtNumber(totals.failed) + ' richieste fallite nel periodo',
        href: href('requests', { status: 'failed', from: start })
      })
    }
    for (const item of (data.error_codes || []).slice(0, ATTENTION_ERRORS)) {
      const meta = errorMeta(item.error_code)
      items.push({
        key: 'error:' + item.error_code,
        tone: item.error_code === 'duplicate' ? 'secondary' : item.error_code === 'rate_limited' || item.error_code === 'pending_cap' ? 'warning' : 'danger',
        icon: 'exclamation-triangle',
        text: meta.label + ': ' + fmtNumber(item.count),
        href: href('requests', { error_code: item.error_code, from: start })
      })
    }
    const limited = data.current ? Number(data.current.limited_chats) : 0
    if (limited > 0) {
      items.push({
        key: 'chats',
        tone: 'warning',
        icon: 'speedometer',
        text: limited === 1 ? '1 chat bloccata dal limite' : fmtNumber(limited) + ' chat bloccate dal limite',
        href: href('chats', { blocked: 1 })
      })
    }
    const worker = store.get('worker')
    const running = worker && Array.isArray(worker.running) ? worker.running.length : 0
    if (worker && worker.state !== 'online' && running > 0) {
      items.push({
        key: 'worker',
        tone: 'danger',
        icon: 'exclamation-octagon',
        text: running === 1 ? '1 job in esecuzione con worker non attivo' : fmtNumber(running) + ' job in esecuzione con worker non attivo',
        href: href('queue')
      })
    }
    const cfg = store.get('runtimeConfig')
    const warnings = cfg && Array.isArray(cfg.warnings) ? cfg.warnings.length : 0
    if (warnings > 0) {
      items.push({
        key: 'config',
        tone: 'warning',
        icon: 'gear',
        text: warnings === 1 ? '1 avviso di configurazione' : fmtNumber(warnings) + ' avvisi di configurazione',
        href: href('system')
      })
    }
    return items
  }

  function renderAttention () {
    if (!lastData) return
    const items = attentionItems(lastData)
    attentionList.replaceChildren(...items.map((item) => h('li', { data: { attention: item.key } },
      internalLink(item.href, [
        icon(item.icon, { class: 'smr-attention-icon text-' + item.tone + '-emphasis' }),
        h('span', { class: 'smr-attention-text', text: item.text }),
        icon('chevron-right', { class: 'smr-attention-chevron' })
      ], { class: 'smr-attention-link' }))))
    attentionList.hidden = !items.length
    attentionEmpty.hidden = items.length > 0
    if (!attentionBody.contains(attentionList)) attentionBody.replaceChildren(attentionList, attentionEmpty)
  }

  // --------------------------------------------------------------- KPIs
  const kpiNodes = {}
  const kpiPeriod = h('p', { class: 'smr-kpi-period text-body-secondary' })
  const kpiRow = h('div', { class: 'row g-3' }, ...KPIS.map((kpi) => {
    const labelId = 'overview-kpi-' + kpi.key
    const value = h('p', { class: 'smr-kpi-value' }, skeleton())
    const delta = h('p', { class: 'smr-kpi-delta' })
    const sub = h('p', { class: 'smr-kpi-sub' })
    kpiNodes[kpi.key] = { value, delta, sub }
    return h('div', { class: 'col-12 col-md-6 col-lg-4' },
      h('section', { class: ['card', 'smr-card', 'h-100'], aria: { labelledby: labelId }, data: { kpi: kpi.key } },
        h('div', { class: 'card-body smr-kpi' },
          h('h3', { id: labelId, class: 'smr-kpi-label', text: kpi.label }),
          value, delta, sub)))
  }))
  const kpis = h('section', { class: 'smr-section', aria: { labelledby: 'overview-kpi-title' } },
    h('div', { class: 'smr-section-head' },
      h('h2', { id: 'overview-kpi-title', class: 'smr-section-title', text: 'Nel periodo' }),
      kpiPeriod),
    kpiRow)

  function setKpi (key, value, delta, sub) {
    const node = kpiNodes[key]
    node.value.replaceChildren(...(Array.isArray(value) ? value : [value]))
    node.delta.replaceChildren(...(delta ? [delta] : []))
    node.delta.hidden = !delta
    node.sub.replaceChildren(...(sub ? [sub] : []))
    node.sub.hidden = !sub
  }

  function renderKpis (data) {
    const totals = data.totals || {}
    const previous = data.previous || {}
    const bytes = data.bytes || {}
    const durations = data.durations || {}
    const def = (key) => KPIS.find((kpi) => kpi.key === key)
    const delta = (key) => deltaNode(totals[key], previous[key], def(key).rise, period.previous)
    setKpi('total', fmtNumber(totals.total), delta('total'), null)
    setKpi('done', fmtNumber(totals.done), delta('done'),
      data.success_rate === null || data.success_rate === undefined ? 'nessuna conclusa' : 'successo ' + fmtPercent(data.success_rate))
    setKpi('failed', fmtNumber(totals.failed), delta('failed'), null)
    setKpi('refused', fmtNumber(totals.refused), delta('refused'),
      'limite ' + fmtNumber(totals.rate_limited) + ' · duplicati ' + fmtNumber(totals.duplicate))
    setKpi('bytes', [fmtBytes(bytes.downloaded), h('span', { class: 'smr-kpi-unit', text: ' scaricati' })], null,
      'inviati ' + fmtBytes(bytes.uploaded))
    setKpi('duration', fmtSeconds(durations.p50), null,
      durations.count ? 'p95 ' + fmtSeconds(durations.p95) + ' · max ' + fmtSeconds(durations.max) : 'nessuna richiesta completata')
    kpiPeriod.replaceChildren(period.long + ', ' + period.previous + ' · aggiornato ',
      timeEl(data.generated_at))
  }

  // ------------------------------------------------------------- charts
  const charts = overviewCharts(() => lastData)
  const chartsSection = h('section', { class: 'smr-section', aria: { label: 'Grafici del periodo' } }, charts.el)

  // ------------------------------------------------------------- layout
  const errorBox = h('div', { class: 'smr-overview-error', hidden: true })
  const body = h('div', { class: 'smr-overview-body' }, attention, kpis, chartsSection)
  ctx.root.append(errorBox, strip, body)

  function render (data) {
    lastData = data
    const current = data.current || {}
    renderQueueCard(current)
    renderChatsCard(current)
    renderKpis(data)
    renderAttention()
    charts.update()
    ctx.setNavBadge('chats', Number(current.limited_chats) || null, 'warning')
  }

  const dashboard = ctx.resource((signal) => {
    const wanted = period
    return get('api/dashboard', { hours: wanted.hours, top: 10 }, { signal }).then((data) => ({ period: wanted, data }))
  }, {
    name: 'dashboard',
    primary: true,
    reloadOn: RELOAD_ON,
    minIntervalMs: 5000,
    onLoading: (busy) => body.setAttribute('aria-busy', busy ? 'true' : 'false'),
    onData: (result) => {
      errorBox.hidden = true
      errorBox.replaceChildren()
      body.hidden = false
      // a load started before a window switch: the next one brings the right data
      if (result.period !== period) return
      loadedAt = Date.now()
      render(result.data)
    },
    onError: (err) => {
      errorBox.replaceChildren(errorState(err, () => dashboard.load({ force: true })))
      errorBox.hidden = false
      body.hidden = !lastData
      if (!lastData) {
        queueBody.replaceChildren(h('p', { class: 'smr-strip-sub', text: 'Dati non disponibili' }))
        chatsBody.replaceChildren(h('p', { class: 'smr-strip-sub', text: 'Dati non disponibili' }))
      }
    }
  })

  renderSelector()
  renderWorker(store.get('worker'))
  renderLive()
  ctx.onWorker((worker) => {
    renderWorker(worker)
    renderAttention()
  })
  disposers.push(store.subscribe('live', renderLive))
  disposers.push(store.subscribe('runtimeConfig', () => {
    renderLive()
    renderAttention()
  }))
  ctx.every(ROLLING_MS, () => dashboard.load())

  return {
    show (route) {
      keepFocusInPopups()
      const fromQuery = windowOf(route.query.get('w'))
      const next = fromQuery || windowOf(getPref(PREF, '24h')) || WINDOWS[0]
      if (next === period) {
        // back after a while (the 60 s timer only runs while visible): roll the window
        if (dashboard.loaded && !dashboard.loading && Date.now() - loadedAt > ROLLING_MS) dashboard.load()
        return
      }
      period = next
      renderSelector()
      // the first load is started by the view registry right after show()
      if (dashboard.loaded || dashboard.loading) dashboard.load({ force: true })
    },
    dispose () {
      for (const off of disposers.splice(0)) off()
      charts.destroy()
    }
  }
}

/*
 * Panoramica: "is everything OK, and what happened in the period?"
 *
 * Data: GET api/dashboard?hours=<24|168|720>&top=10 (one primary resource,
 * reloaded by live events at most every 5 s and every 60 s while visible,
 * so the window keeps rolling), plus the store keys 'worker' (pushed by
 * the WebSocket: the worker card changes at once), 'live' and
 * 'runtimeConfig' (configuration warnings, privacy mode, live clients).
 * The browser's time zone goes with the request (tz=): the daily buckets
 * of the 7 and 30 day windows are its days.
 *
 * Failures: "Fallite" and "Errori più frequenti" count those of the running
 * version; the ones decided by older versions are counted apart ("N da
 * versioni precedenti"). Refusals are not errors: only the rate-limited ones
 * get one "Da controllare" item (duplicates are normal in groups).
 */
import { get } from '../core/api.js'
import { workerPill } from '../core/badges.js'
import { emptyState, errorState, h, icon, internalLink, loadStylesheet, timeEl } from '../core/dom.js'
import { fmtBytes, fmtDate, fmtDelta, fmtNumber, fmtPercent, fmtSeconds } from '../core/format.js'
import { LIVE_STATE, backendMeta, errorMeta } from '../core/labels.js'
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
const PARTIAL_TEXT = 'confronto parziale'

/** The browser's IANA time zone ("Europe/Rome"), or null. */
export function browserTimeZone () {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null
  } catch {
    return null
  }
}

function windowOf (key) {
  return WINDOWS.find((item) => item.key === key) || null
}

function plural (n, one, many) {
  return fmtNumber(n) + ' ' + (Number(n) === 1 ? one : many)
}

function skeleton () {
  return h('span', { class: 'smr-skeleton smr-overview-skeleton', aria: { hidden: 'true' } })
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

/** "confronto parziale": the database does not cover the whole previous window. */
function partialNode (firstAt) {
  return h('span', {
    class: ['smr-delta', 'flat', 'smr-delta-partial'],
    title: 'I dati iniziano il ' + fmtDate(firstAt) + ': il periodo precedente è coperto solo in parte, il confronto non è significativo.',
    data: { direction: 'partial' }
  }, icon('hourglass-split'), h('span', { class: 'smr-delta-text', text: PARTIAL_TEXT }))
}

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
      // a group, not a region: the landmarks are the sections that hold the cards
      h('div', { class: ['card', 'smr-card', 'h-100', 'smr-strip-card', link ? 'smr-strip-link' : null], role: 'group', aria: { labelledby: titleId }, data: { strip: key } },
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
    const outdated = Number(totals.outdated_failed) || 0
    if (Number(totals.failed) > 0) {
      items.push({
        key: 'failed',
        tone: 'danger',
        icon: 'x-octagon',
        text: Number(totals.failed) === 1 ? '1 richiesta fallita nel periodo' : fmtNumber(totals.failed) + ' richieste fallite nel periodo',
        // the count is of this version only: so is the list when older ones failed too
        href: href('requests', { status: 'failed', outdated: outdated ? 'false' : null, from: start })
      })
    }
    // failure codes of this version only (the refusals are not errors)
    for (const item of (data.error_codes || []).filter((entry) => Number(entry.count) > 0).slice(0, ATTENTION_ERRORS)) {
      const meta = errorMeta(item.error_code)
      items.push({
        key: 'error:' + item.error_code,
        tone: 'danger',
        icon: 'exclamation-triangle',
        text: meta.label + ': ' + fmtNumber(item.count),
        href: href('requests', { error_code: item.error_code, status: item.error_code === 'none' ? 'failed' : null, outdated: outdated ? 'false' : null, from: start })
      })
    }
    if (outdated > 0) {
      items.push({
        key: 'outdated',
        tone: 'secondary',
        icon: 'clock-history',
        text: (outdated === 1 ? '1 richiesta fallita con una versione precedente' : fmtNumber(outdated) + ' richieste fallite con versioni precedenti') + ': riprova',
        href: href('requests', { status: 'failed', outdated: 'true', from: start })
      })
    }
    const limitedRefusals = (data.refusal_reasons || [])
      .filter((item) => item.reason === 'rate_limited' || item.reason === 'pending_cap')
      .reduce((total, item) => total + (Number(item.count) || 0), 0)
    if (limitedRefusals > 0) {
      items.push({
        key: 'refused',
        tone: 'warning',
        icon: 'slash-circle',
        text: limitedRefusals === 1 ? '1 richiesta rifiutata dai limiti nel periodo' : fmtNumber(limitedRefusals) + ' richieste rifiutate dai limiti nel periodo',
        href: href('requests', { status: 'rate_limited', from: start })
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
    const details = cfg && Array.isArray(cfg.warning_items) ? cfg.warning_items : null
    const privacy = details ? details.find((item) => item.kind === 'privacy') : null
    if (privacy) {
      items.push({ key: 'privacy', tone: 'warning', icon: 'eye-slash', text: privacy.text, href: href('system') })
    }
    const warnings = details
      ? details.filter((item) => item.kind !== 'privacy').length
      : cfg && Array.isArray(cfg.warnings) ? cfg.warnings.length : 0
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
      h('div', { class: ['card', 'smr-card', 'h-100'], role: 'group', aria: { labelledby: labelId }, data: { kpi: kpi.key } },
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

  /** "limite 4 · troppe in attesa 1 · duplicati 3" (refusal_reasons). */
  function refusalText (data) {
    const totals = data.totals || {}
    const reasons = Array.isArray(data.refusal_reasons) ? data.refusal_reasons : null
    if (!reasons) return 'limite ' + fmtNumber(totals.rate_limited) + ' · duplicati ' + fmtNumber(totals.duplicate)
    const count = (reason) => reasons.filter((item) => item.reason === reason).reduce((n, item) => n + (Number(item.count) || 0), 0)
    const pending = count('pending_cap')
    const parts = ['limite ' + fmtNumber((Number(totals.rate_limited) || 0) - pending)]
    if (pending) parts.push('troppe in attesa ' + fmtNumber(pending))
    parts.push('duplicati ' + fmtNumber(totals.duplicate))
    return parts.join(' · ')
  }

  function renderKpis (data) {
    const totals = data.totals || {}
    const previous = data.previous || {}
    const bytes = data.bytes || {}
    const durations = data.durations || {}
    const def = (key) => KPIS.find((kpi) => kpi.key === key)
    // the database does not cover the previous window: no percentages
    const comparison = data.comparison || 'full'
    const delta = (key, current, before) => {
      if (comparison === 'none') return null
      if (comparison === 'partial') return partialNode(data.first_request_at)
      return deltaNode(current ?? totals[key], before ?? previous[key], def(key).rise, period.previous)
    }
    setKpi('total', fmtNumber(totals.total), delta('total'), null)
    setKpi('done', fmtNumber(totals.done), delta('done'),
      data.success_rate === null || data.success_rate === undefined ? 'nessuna conclusa' : 'successo ' + fmtPercent(data.success_rate))
    // the delta compares every failure (a version change is not a trend)
    const allFailed = (Number(totals.failed) || 0) + (Number(totals.outdated_failed) || 0)
    const allPrevious = (Number(previous.failed) || 0) + (Number(previous.outdated_failed) || 0)
    const outdated = Number(totals.outdated_failed) || 0
    setKpi('failed', fmtNumber(totals.failed), delta('failed', allFailed, allPrevious),
      outdated
        ? internalLink(href('requests', { status: 'failed', outdated: 'true', from: data.window && data.window.start }),
          (outdated === 1 ? '1 da una versione precedente' : fmtNumber(outdated) + ' da versioni precedenti'), { class: 'smr-kpi-link' })
        : null)
    setKpi('refused', fmtNumber(totals.refused), delta('refused'), refusalText(data))
    setKpi('bytes', [fmtBytes(bytes.downloaded), h('span', { class: 'smr-kpi-unit', text: ' scaricati' })], null,
      'inviati ' + fmtBytes(bytes.uploaded))
    setKpi('duration', fmtSeconds(durations.p50), null,
      durations.count ? 'p95 ' + fmtSeconds(durations.p95) + ' · max ' + fmtSeconds(durations.max) : 'nessuna richiesta completata')
    const compared = comparison === 'none'
      ? ' · nessun dato nel periodo precedente'
      : comparison === 'partial' ? ', ' + period.previous + ' (' + PARTIAL_TEXT + ')' : ', ' + period.previous
    kpiPeriod.replaceChildren(period.long + compared + ' · aggiornato ',
      timeEl(data.generated_at))
  }

  // ------------------------------------------------------------- charts
  const charts = overviewCharts(() => lastData)
  const chartsSection = h('section', { class: 'smr-section', aria: { label: 'Grafici del periodo' } }, charts.el)

  // ---------------------------------------------------------- backends
  // which method served the processed requests: a broken one shows up here
  const backendsBody = h('div', { class: 'smr-backends-body' })
  const backendsCard = h('section', { class: ['card', 'smr-card', 'smr-section', 'smr-backends'], hidden: true, aria: { labelledby: 'overview-backends-title' }, data: { card: 'backends' } },
    h('div', { class: 'card-body' },
      h('h2', { id: 'overview-backends-title', class: 'smr-card-title', text: 'Per backend' }),
      h('p', { class: 'smr-card-description text-body-secondary', text: 'Richieste elaborate nel periodo per metodo di download, con le fallite.' }),
      backendsBody))

  function renderBackends (data) {
    const list = Array.isArray(data.backends) ? data.backends : []
    // shown once a backend is recorded (older rows have none)
    backendsCard.hidden = !list.some((item) => item.backend)
    if (backendsCard.hidden) return
    const start = data.window && data.window.start
    backendsBody.replaceChildren(h('div', { class: 'table-responsive smr-table-wrap' },
      h('table', { class: 'table table-sm align-middle smr-table smr-backends-table' },
        h('caption', { class: 'visually-hidden', text: 'Richieste elaborate per backend' }),
        h('thead', null, h('tr', null,
          h('th', { attrs: { scope: 'col' }, text: 'Servite da' }),
          h('th', { attrs: { scope: 'col' }, class: 'text-end', text: 'Richieste' }),
          h('th', { attrs: { scope: 'col' }, class: 'text-end', text: 'Fallite' }),
          h('th', { attrs: { scope: 'col' }, class: 'text-end', text: 'Quota fallite' }))),
        h('tbody', null, ...list.map((item) => {
          const total = Number(item.total) || 0
          const failed = Number(item.failed) || 0
          return h('tr', { data: { backend: item.backend || 'none' } },
            h('th', { attrs: { scope: 'row' } }, internalLink(href('requests', { backend: item.backend || 'none', from: start }), backendMeta(item.backend).label)),
            h('td', { class: 'text-end', text: fmtNumber(total) }),
            h('td', { class: 'text-end', text: fmtNumber(failed) }),
            h('td', { class: 'text-end', text: total ? fmtPercent(failed / total) : '—' }))
        })))))
  }

  // ------------------------------------------------------------- layout
  const errorBox = h('div', { class: 'smr-overview-error', hidden: true })
  const body = h('div', { class: 'smr-overview-body' }, attention, kpis, chartsSection, backendsCard)
  ctx.root.append(errorBox, strip, body)

  function render (data) {
    lastData = data
    const current = data.current || {}
    renderQueueCard(current)
    renderChatsCard(current)
    renderKpis(data)
    renderAttention()
    charts.update()
    renderBackends(data)
    ctx.setNavBadge('chats', Number(current.limited_chats) || null, 'warning')
  }

  const dashboard = ctx.resource((signal) => {
    const wanted = period
    return get('api/dashboard', { hours: wanted.hours, top: 10, tz: browserTimeZone() }, { signal }).then((data) => ({ period: wanted, data }))
  }, {
    name: 'dashboard',
    primary: true,
    reloadOn: RELOAD_ON,
    // live events: at most every 5 s for 24 h, 15 s for 7 d and 30 s for 30 d
    // (the long windows read many more rows; the timer refreshes them anyway)
    minIntervalMs: () => (period.hours > 168 ? 30000 : period.hours > 24 ? 15000 : 5000),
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

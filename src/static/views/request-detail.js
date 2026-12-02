/*
 * Request detail drawer (?request=<id> on any route).
 *
 * One primary resource loads GET api/requests/{id} and its timeline
 * together. Live events about the request reload it: the sections are
 * re-rendered only when their data changed, and the timeline only gets the
 * new items appended, so the scroll position and any text selection stay.
 * A 404 is a final answer (the "not found" text), not an error to retry.
 */
import { cancelSummary, runAction } from '../core/actions.js'
import { get, post } from '../core/api.js'
import { chatLabel, errorBadge, mediaLabel, requestLink, statusBadge } from '../core/badges.js'
import { confirmDialog } from '../core/dialog.js'
import { copyButton, emptyState, errorState, externalLink, h, icon, internalLink, loadStylesheet, pii, timeEl } from '../core/dom.js'
import { fmtBytes, fmtDate, fmtNumber, fmtPercent, fmtSeconds } from '../core/format.js'
import {
  CRASH_HINT, ERROR, EVENT, FIELD, HISTORY, HISTORY_ICON, NO_VERSION, STATUS, backendMeta, errorMeta, eventMeta, statusMeta, versionLabel
} from '../core/labels.js'
import { href } from '../core/router.js'
import { cancelChatQueue, unlimitChat } from './chats-actions.js'
import { blockedUntilBadge, requeueOne } from './requests-common.js'

const NOT_FOUND = 'Richiesta non trovata: potrebbe essere stata eliminata dallo storico.'
const CALLOUT_STATUSES = ['failed', 'rate_limited', 'duplicate', 'cancelled', 'aborted']
const CALLOUT_TONE = { failed: 'danger', aborted: 'danger', rate_limited: 'warning', duplicate: 'secondary', cancelled: 'secondary' }
const STATUS_HINT = {
  cancelled: "È stata annullata prima dell'elaborazione (da un amministratore o con la coda della chat): puoi rimetterla in coda.",
  aborted: 'È stata interrotta prima di essere completata: puoi rimetterla in coda.'
}
const TEXT_COLLAPSE_LINES = 6
const ITEM_KINDS_WITH_HISTORY = new Set(['request_status', 'request_event', 'request_created'])
// Older versions (v0.8.x) wrote a history row and its event-log row with two
// clocks a few microseconds apart: they are paired within this tolerance.
const PAIR_TOLERANCE_MS = 1000
const BLOCKED_HINT = {
  delivered: 'Il link è già stato consegnato in questa chat: rimetterla in coda lo invierebbe di nuovo, quindi non è possibile.',
  active: 'Lo stesso link è già in coda o in elaborazione in questa chat: non serve rimetterla in coda.'
}

let counter = 0

function dateValue (iso) {
  if (!iso) return null
  return h('span', null, fmtDate(iso), ' ', h('span', { class: 'text-body-secondary' }, '(', timeEl(iso), ')'))
}

function idWithCopy (value, label) {
  if (value === null || value === undefined || value === '') return null
  return h('span', { class: 'smr-rd-inline' }, h('span', { class: 'smr-mono', text: String(value) }), copyButton(String(value), label))
}

function sizesValue (d) {
  const has = (value) => value !== null && value !== undefined
  if (has(d.original_size) && has(d.final_size)) {
    if (d.original_size === d.final_size || !d.original_size) return fmtBytes(d.final_size)
    const change = (d.final_size - d.original_size) / d.original_size
    return fmtBytes(d.original_size) + ' → ' + fmtBytes(d.final_size) + ' (' + fmtPercent(change, 0) + ')'
  }
  if (has(d.final_size)) return fmtBytes(d.final_size)
  if (has(d.original_size)) return fmtBytes(d.original_size)
  return null
}

function section (title, ...children) {
  counter += 1
  const id = 'smr-rd-section-' + counter
  return h('section', { class: 'smr-rd-section', aria: { labelledby: id } },
    h('h3', { id, class: 'smr-rd-section-title', text: title }),
    ...children)
}

// ---------------------------------------------------------------------------
// Timeline: history rows and event-log rows, merged
// ---------------------------------------------------------------------------
function itemKey (item) {
  return (item.source === 'history' ? 'h' : 'l') + item.id
}

function timeOf (item) {
  const value = Date.parse(item.at)
  return Number.isFinite(value) ? value : null
}

/**
 * The status change of the event log and the history row written in the
 * same transaction (same instant) become one item. Older versions wrote the
 * two rows of a request event (or of the creation) with two clocks: those
 * are paired when the history kind is the event's and they are at most
 * PAIR_TOLERANCE_MS apart, so each step appears once.
 */
export function mergeTimeline (items) {
  const result = []
  const single = (item) => ({
    key: itemKey(item),
    at: item.at,
    kind: item.source === 'history' ? item.kind : null,
    logKind: item.source === 'log' ? item.kind : null,
    status: item.status,
    previous: item.previous,
    details: item.details,
    actor: item.actor,
    error_code: item.error_code,
    fields: item.fields,
    version: item.version || null,
    backend: item.backend || null
  })
  const matches = (history, log) => {
    if (log.kind === 'request_event') return history.kind === log.details
    if (log.kind === 'request_created') return history.kind === 'created'
    return history.status === log.status || !history.status
  }
  const nearMatch = (history, log) => (log.kind === 'request_event' && history.kind === log.details) ||
    (log.kind === 'request_created' && history.kind === 'created')
  const partners = new Map()
  // 1. the same instant (one transaction)
  let index = 0
  while (index < items.length) {
    let end = index
    while (end < items.length && items[end].at === items[index].at) end += 1
    const group = items.slice(index, end)
    const history = group.filter((item) => item.source === 'history')
    for (const item of group) {
      if (item.source !== 'log' || !ITEM_KINDS_WITH_HISTORY.has(item.kind)) continue
      const partner = history.find((other) => !partners.has(other) && matches(other, item))
      if (partner) {
        partners.set(partner, item)
        partners.set(item, partner)
      }
    }
    index = end
  }
  // 2. the legacy pairs: the closest unpaired history row within the tolerance
  const unpairedHistory = items.filter((item) => item.source === 'history' && !partners.has(item))
  for (const item of items) {
    if (item.source !== 'log' || partners.has(item) || (item.kind !== 'request_event' && item.kind !== 'request_created')) continue
    const at = timeOf(item)
    if (at === null) continue
    let best = null
    let bestGap = Infinity
    for (const other of unpairedHistory) {
      if (partners.has(other) || !nearMatch(other, item)) continue
      const otherAt = timeOf(other)
      const gap = otherAt === null ? Infinity : Math.abs(otherAt - at)
      if (gap <= PAIR_TOLERANCE_MS && gap < bestGap) {
        best = other
        bestGap = gap
      }
    }
    if (best) {
      partners.set(best, item)
      partners.set(item, best)
    }
  }
  for (const item of items) {
    const partner = partners.get(item)
    if (!partner) {
      result.push(single(item))
    } else if (item.source === 'history') {
      result.push({
        ...single(item),
        key: itemKey(item) + '|' + itemKey(partner),
        logKind: partner.kind,
        status: partner.status || item.status,
        previous: partner.previous,
        actor: partner.actor || item.actor,
        error_code: partner.error_code,
        fields: partner.fields,
        version: partner.version || null,
        backend: partner.backend || null
      })
    }
  }
  return result
}

function statusArrow (previous, status) {
  if (!status) return null
  const next = statusMeta(status).label
  return previous ? statusMeta(previous).label + ' → ' + next : next
}

function itemLook (item) {
  if (item.kind && Object.prototype.hasOwnProperty.call(HISTORY, item.kind)) {
    const iconName = Object.prototype.hasOwnProperty.call(HISTORY_ICON, item.kind) ? HISTORY_ICON[item.kind] : 'dot'
    const sub = item.kind === 'created' ? null : statusArrow(item.previous, item.status)
    return { label: HISTORY[item.kind], icon: iconName, tone: item.kind === 'error' ? 'danger' : 'info', sub }
  }
  if (item.logKind === 'request_status' || (item.kind && Object.prototype.hasOwnProperty.call(STATUS, item.kind))) {
    const status = item.status || item.kind
    const meta = statusMeta(status)
    return { label: item.previous ? statusArrow(item.previous, status) : meta.label, icon: meta.icon, tone: meta.tone }
  }
  if (item.logKind === 'request_created') {
    const created = EVENT.request_created
    return { label: created.label, icon: created.icon, tone: 'primary', sub: item.status && item.status !== 'queued' ? statusMeta(item.status).label : null }
  }
  if (item.logKind === 'request_updated') {
    const fields = (item.fields || []).map((name) => (Object.prototype.hasOwnProperty.call(FIELD, name) ? FIELD[name] : name))
    return { label: EVENT.request_updated.label, icon: EVENT.request_updated.icon, tone: 'secondary', sub: fields.length ? 'Campi: ' + fields.join(', ') : null }
  }
  if (item.kind === 'note') return { label: 'Nota', icon: 'chat-left-text', tone: 'secondary' }
  if (item.kind) return { label: String(item.kind), icon: 'dot', tone: 'secondary' }
  const meta = eventMeta(item.logKind)
  return { label: meta.label, icon: meta.icon, tone: 'secondary' }
}

/** The worker's English details in Italian (the actor is shown apart). */
function detailText (item) {
  const raw = item.details === null || item.details === undefined ? '' : String(item.details)
  if (!raw) return ''
  if (item.logKind === 'request_event' && !item.kind) return raw
  let text = raw.replace(/\s*by gui:\S+$/, '')
  let match = /^attempt (\d+)$/.exec(text)
  if (match) return 'tentativo ' + match[1]
  if (/^requeued from [a-z_]+$/.test(text) || text === 'cancelled') return '' // the label says it
  match = /^([a-z_]+): ([\s\S]*)$/.exec(text)
  if (match && Object.prototype.hasOwnProperty.call(ERROR, match[1])) {
    // the error badge already names the code
    text = item.error_code === match[1] ? match[2] : ERROR[match[1]].label + ': ' + match[2]
  }
  return text.length > 600 ? text.slice(0, 599) + '…' : text
}

function timelineNode (item, previousAt) {
  const look = itemLook(item)
  const details = detailText(item)
  const gap = previousAt ? (new Date(item.at).getTime() - new Date(previousAt).getTime()) / 1000 : null
  const meta = []
  if (item.actor) meta.push(h('span', { class: 'smr-tl-actor', text: 'da ' + item.actor }))
  if (item.version) meta.push(h('span', { class: 'smr-tl-version', text: 'versione ' + (versionLabel(item.version) || item.version) }))
  if (item.backend) meta.push(h('span', { class: 'smr-tl-backend', text: 'servita da ' + backendMeta(item.backend).short }))
  if (gap !== null && gap >= 0.1) {
    meta.push(h('span', { class: 'smr-tl-gap' }, '+' + fmtSeconds(gap), h('span', { class: 'visually-hidden', text: ' dal passo precedente' })))
  }
  return h('li', { class: 'smr-tl-item', data: { key: item.key } },
    h('span', { class: ['smr-timeline-icon', 'tone-' + look.tone] }, icon(look.icon)),
    h('div', { class: 'smr-tl-head' },
      h('span', { class: 'smr-tl-label', text: look.label }),
      timeEl(item.at, { relative: false })),
    look.sub ? h('div', { class: 'smr-tl-sub', text: look.sub }) : null,
    item.error_code ? h('div', { class: 'smr-tl-sub' }, errorBadge(item.error_code)) : null,
    details ? pii(h('div', { class: 'smr-tl-details', text: details })) : null,
    meta.length ? h('div', { class: 'smr-tl-meta' }, ...meta) : null)
}

// ---------------------------------------------------------------------------
// The drawer
// ---------------------------------------------------------------------------
export default function createOverlay (ctx) {
  loadStylesheet('static/views/requests.css')
  loadStylesheet('static/views/request-detail.css')
  const drawer = ctx.drawer
  drawer.el.classList.add('smr-vr', 'smr-request-drawer')

  let currentId = null
  let built = false
  let detail = null
  const rendered = { head: '', callout: '', summary: '', related: '', tech: '', footer: '' }
  const timelineKeys = new Set()
  let lastAt = null

  // persistent containers (re-filled only when their data changes)
  const metaEl = h('p', { class: 'smr-rd-meta' })
  const calloutEl = h('div', { class: 'smr-rd-callout-slot' })
  const summaryEl = h('dl', { class: 'smr-rd-summary' })
  const timelineList = h('ol', { class: 'smr-timeline smr-rd-timeline' })
  const timelineEmpty = h('p', { class: 'text-body-secondary mb-0', hidden: true, text: 'Nessun evento registrato per questa richiesta.' })
  const timelineNote = h('p', { class: 'smr-rd-note text-body-secondary', hidden: true, text: 'Cronologia troncata: sono mostrati i primi 500 eventi di ogni origine.' })
  const relatedEl = h('div', { class: 'smr-rd-related' })
  const techEl = h('div', { class: 'smr-rd-tech' })
  const sections = [
    metaEl,
    calloutEl,
    section('Riepilogo', summaryEl),
    section('Cronologia', timelineList, timelineEmpty, timelineNote),
    section('Altre richieste con lo stesso link', relatedEl),
    techEl
  ]

  const resource = ctx.resource(async (signal) => {
    const id = currentId
    if (!id) return null
    const opts = { signal, quiet: true }
    const detailPromise = get('api/requests/' + id, null, opts)
    const timelinePromise = get('api/requests/' + id + '/timeline', null, opts)
    timelinePromise.catch(() => {}) // awaited below (or irrelevant after a 404)
    let data
    try {
      data = await detailPromise
    } catch (error) {
      if (error && error.status === 404) return { id, notFound: true }
      throw error
    }
    return { id, detail: data, timeline: await timelinePromise }
  }, {
    name: 'request-detail',
    primary: true,
    reloadOn: concerns,
    onData: (result) => {
      if (!result || result.id !== currentId) return
      if (result.notFound) showNotFound()
      else render(result.detail, result.timeline)
    },
    onError: (error) => {
      built = false
      drawer.setBody(errorState(error, () => resource.load({ force: true })))
      drawer.setFooter()
    }
  })

  function concerns (event) {
    if (!currentId || !event) return false
    const id = Number(currentId)
    if (Number(event.request_id) === id) return true
    const type = event.type
    if (type === 'queue_cleared') return Array.isArray(event.ids) ? event.ids.some((item) => Number(item) === id) : Boolean(detail && Number(event.chat_id) === Number(detail.chat_id))
    if (type === 'history_cleared' || type === 'history_pruned' || type === 'chat_unlimited_all') return true
    const chat = detail ? Number(detail.chat_id) : null
    if (chat === null || Number.isNaN(chat)) return false
    return (type === 'rate_limit_changed' || type === 'chat_unlimited' || type === 'request_created') && Number(event.chat_id) === chat
  }

  function reload () {
    return resource.load({ force: true })
  }

  function reset () {
    built = false
    detail = null
    for (const name of Object.keys(rendered)) rendered[name] = ''
    timelineKeys.clear()
    lastAt = null
    timelineList.replaceChildren()
  }

  function showLoading (id) {
    drawer.setTitle('Richiesta #' + id)
    drawer.setBody(h('div', { class: 'smr-rd-loading', aria: { hidden: 'true' } },
      ...[70, 90, 60, 80, 50].map((width) => h('span', { class: ['smr-skeleton', 'smr-rd-skeleton-' + width] }))))
    drawer.setFooter()
  }

  function showNotFound () {
    reset()
    drawer.setTitle('Richiesta #' + currentId)
    drawer.setBody(emptyState({ icon: 'question-circle', title: NOT_FOUND }))
    drawer.setFooter()
  }

  function render (d, timeline) {
    detail = d
    if (!built) {
      drawer.setBody(...sections)
      built = true
    }
    const keyOf = (value) => JSON.stringify(value)
    const headKey = keyOf([d.id, d.status, d.deferred, d.not_before, d.created_at, d.updated_at])
    if (headKey !== rendered.head) {
      rendered.head = headKey
      drawer.setTitle(h('span', { class: 'smr-rd-title' },
        h('span', { text: 'Richiesta #' + d.id }),
        statusBadge(d.status, { deferred: d.deferred, notBefore: d.not_before })))
      // replaceChildren() would write a null as the text "null"
      const updated = d.updated_at && d.updated_at !== d.created_at ? [h('span', null, ' · aggiornata ', timeEl(d.updated_at))] : []
      metaEl.replaceChildren('creata ', timeEl(d.created_at), ...updated)
    }
    const calloutKey = keyOf([d.status, d.error_code, d.error_message, d.requeueable, d.requeue_blocked, d.chat_id, d.chat_limit,
      d.outdated, d.processed_version, d.created_version, d.current_version, d.duplicate_of, d.crash_suspect])
    if (calloutKey !== rendered.callout) {
      rendered.callout = calloutKey
      calloutEl.replaceChildren(...[callout(d)].filter(Boolean))
    }
    const summaryKey = keyOf({ ...d, events: null, related: null })
    if (summaryKey !== rendered.summary) {
      rendered.summary = summaryKey
      renderSummary(d)
    }
    const relatedKey = keyOf(d.related || [])
    if (relatedKey !== rendered.related) {
      rendered.related = relatedKey
      renderRelated(d.related || [])
    }
    const techKey = keyOf(d)
    if (techKey !== rendered.tech) {
      rendered.tech = techKey
      renderTech(d)
    }
    renderTimeline(timeline)
    const footerKey = keyOf([d.id, d.requeueable, d.cancellable, d.chat_id])
    if (footerKey !== rendered.footer) {
      rendered.footer = footerKey
      renderFooter(d)
    }
  }

  // ------------------------------------------------------------- callout
  function requeueAction (d, label) {
    const btn = h('button', { type: 'button', class: 'btn btn-sm btn-primary', id: 'requestRetryBtn' }, icon('arrow-counterclockwise'), ' ' + label)
    btn.addEventListener('click', async () => {
      if (await requeueOne(btn, d.id) !== undefined) reload()
    })
    return btn
  }

  /** "Elaborata con la versione X (ora Y)": an older version decided it. */
  function outdatedNotice (d) {
    if (!d.outdated) return null
    const refused = d.status === 'rate_limited' || d.status === 'duplicate'
    const version = versionLabel(d.processed_version || d.created_version)
    const now = versionLabel(d.current_version)
    const text = version
      ? (refused ? 'Ricevuta con la versione ' : 'Elaborata con la versione ') + version + (now ? ' (ora ' + now + ')' : '')
      : (refused ? 'Ricevuta' : 'Elaborata') + ' prima che la versione venisse registrata'
    return h('div', { class: 'smr-rd-outdated', id: 'requestOutdated' },
      icon('clock-history', { class: 'smr-rd-outdated-icon' }),
      h('div', null,
        h('p', { class: 'smr-rd-outdated-title', text }),
        h('p', { class: 'smr-rd-outdated-text', text: 'Le versioni più recenti supportano più contenuti: riprova.' }),
        d.requeueable ? requeueAction(d, 'Riprova') : null))
  }

  function callout (d) {
    if (!CALLOUT_STATUSES.includes(d.status)) return null
    const meta = errorMeta(d.error_code)
    const reason = meta ? meta.label : statusMeta(d.status).label
    let hint = meta ? meta.hint : (STATUS_HINT[d.status] || (errorMeta(d.status) || {}).hint || '')
    if (d.crash_suspect) hint = CRASH_HINT
    if (d.requeue_blocked && BLOCKED_HINT[d.requeue_blocked]) hint = BLOCKED_HINT[d.requeue_blocked]
    const action = meta ? meta.action : (d.requeueable ? 'requeue' : 'none')
    const titleId = 'requestCalloutTitle'
    const original = d.duplicate_of !== null && d.duplicate_of !== undefined
      ? h('p', { class: 'smr-rd-hint', id: 'requestDuplicateOf' }, 'Già inviato: ', requestLink(d.duplicate_of))
      : null
    const notice = outdatedNotice(d)
    let actionNode = null
    if (notice) {
      // the notice has the Riprova button
    } else if (action === 'requeue' && d.requeueable) {
      const btn = h('button', { type: 'button', class: 'btn btn-sm btn-primary' }, icon('arrow-counterclockwise'), ' Rimetti in coda')
      btn.addEventListener('click', async () => {
        if (await requeueOne(btn, d.id) !== undefined) reload()
      })
      actionNode = btn
    } else if (action === 'unlimit' && d.chat_id !== null && d.chat_id !== undefined) {
      const btn = h('button', { type: 'button', class: 'btn btn-sm btn-primary', id: 'requestUnlimitBtn' }, icon('unlock'), ' Sblocca la chat…')
      btn.addEventListener('click', async () => {
        if (await unlimitChat(d.chat_id, { button: btn }) !== undefined) reload()
      })
      actionNode = btn
    } else if (action === 'config') {
      actionNode = internalLink('#/system', h('span', null, icon('gear'), ' Vedi Sistema'), { class: 'btn btn-sm btn-outline-secondary' })
    }
    const limit = d.chat_limit
    return h('section', { class: ['smr-rd-callout', 'tone-' + (CALLOUT_TONE[d.status] || 'secondary')], aria: { labelledby: titleId } },
      h('h3', { id: titleId, class: 'smr-rd-callout-title' }, icon('question-diamond'), ' Perché non è andata a buon fine'),
      notice,
      h('p', { class: 'smr-rd-reason' }, h('strong', { text: reason })),
      hint ? h('p', { class: 'smr-rd-hint', text: hint }) : null,
      original,
      action === 'unlimit' && limit && limit.blocked && limit.blocked_until ? h('p', { class: 'smr-rd-hint' }, 'La chat è ', blockedUntilBadge(limit.blocked_until)) : null,
      d.error_message
        ? h('div', { class: 'smr-rd-message' },
          h('div', { class: 'smr-rd-message-head' },
            h('span', { text: 'Messaggio di errore' }),
            copyButton(d.error_message, 'Copia il messaggio di errore')),
          pii(h('pre', { class: 'smr-pre', tabIndex: 0, text: d.error_message })))
        : null,
      actionNode ? h('div', { class: 'smr-rd-callout-action' }, actionNode) : null)
  }

  // ------------------------------------------------------------- summary
  function textValue (text) {
    if (!text) return null
    const body = pii(h('div', { class: 'smr-rd-text', tabIndex: 0, text }))
    const lines = String(text).split('\n').length
    if (lines <= TEXT_COLLAPSE_LINES && String(text).length <= 480) return body
    body.classList.add('smr-collapsed-text')
    const toggle = h('button', { type: 'button', class: 'btn btn-link btn-sm p-0 smr-rd-more', aria: { expanded: 'false' } }, 'Mostra tutto')
    toggle.addEventListener('click', () => {
      const open = toggle.getAttribute('aria-expanded') !== 'true'
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false')
      body.classList.toggle('smr-collapsed-text', !open)
      toggle.textContent = open ? 'Mostra meno' : 'Mostra tutto'
    })
    return h('div', null, body, toggle)
  }

  // "v0.13.0", "versione non registrata" (older rows) or nothing (never processed)
  function versionValue (version, expected) {
    const label = versionLabel(version)
    if (label) return h('span', { class: 'smr-mono', text: label })
    return expected ? h('span', { class: 'text-body-secondary', text: NO_VERSION }) : null
  }

  // The yt-dlp extractor: "TikTok (TikTokVM)", or its key alone.
  function extractorText (d) {
    const name = d.provider_name || null
    const key = d.provider || null
    if (name && key && name !== key) return name + ' (' + key + ')'
    return name || key
  }

  function renderSummary (d) {
    const link = h('div', { class: 'smr-rd-link' },
      externalLink(d.url, { maxLength: 2048, class: 'smr-mono text-break' }),
      d.url ? copyButton(d.url, 'Copia il link') : null)
    const chat = d.chat_id === null || d.chat_id === undefined
      ? null
      : h('span', { class: 'smr-rd-inline' }, chatLabel(d.chat_id, d.chat_type),
        d.chat_limit && d.chat_limit.blocked && d.chat_limit.blocked_until ? blockedUntilBadge(d.chat_limit.blocked_until) : null)
    const user = d.user_id === null || d.user_id === undefined
      ? null
      : pii(h('span', { class: 'smr-mono', tabIndex: 0, text: String(d.user_id) }))
    const processed = ['done', 'failed', 'processing', 'sending'].includes(d.status) || Number(d.attempts) > 0
    const rows = [
      ['Link', link],
      d.normalized_url && d.normalized_url !== d.url ? ['Link normalizzato', externalLink(d.normalized_url, { maxLength: 2048, class: 'smr-mono text-break' })] : null,
      ['Sito', d.site_name || d.site || 'Sito non riconosciuto'],
      ['Estrattore', extractorText(d)],
      ['Tipo di contenuto', mediaLabel(d.media_type)],
      ['Chat', chat],
      ['Utente Telegram', user],
      ['Tentativi', d.attempts === null || d.attempts === undefined ? null : fmtNumber(d.attempts)],
      ['Creata', dateValue(d.created_at)],
      ['Aggiornata', dateValue(d.updated_at)],
      d.deferred && d.not_before ? ['Differita fino a', dateValue(d.not_before)] : null,
      ['Inizio elaborazione', dateValue(d.processing_started_at)],
      ['Fine elaborazione', dateValue(d.processing_finished_at)],
      ['Durata', d.processing_duration_seconds === null || d.processing_duration_seconds === undefined ? null : fmtSeconds(d.processing_duration_seconds)],
      ['Dimensioni', sizesValue(d)],
      ['Compressa', d.compressed === null || d.compressed === undefined ? null : d.compressed ? 'sì' : 'no'],
      ['Ricevuta con', versionValue(d.created_version, true)],
      ['Elaborata con', versionValue(d.processed_version, processed)],
      ['Servita da', d.backend ? backendMeta(d.backend).label : null],
      ['Messaggio originale', idWithCopy(d.original_message_id, 'Copia l\'ID del messaggio originale')],
      ['Messaggio inviato', idWithCopy(d.sent_message_id, 'Copia l\'ID del messaggio inviato')],
      ['Testo del messaggio', textValue(d.description)]
    ].filter(Boolean)
    summaryEl.replaceChildren(...rows.map(([label, value]) => h('div', { class: 'smr-rd-row' },
      h('dt', { text: label }),
      h('dd', null, value === null || value === undefined || value === '' ? h('span', { class: 'text-body-secondary', text: '—' }) : value))))
  }

  // ------------------------------------------------------------ timeline
  function renderTimeline (timeline) {
    const items = mergeTimeline((timeline && timeline.items) || [])
    const keys = new Set(items.map((item) => item.key))
    if ([...timelineKeys].some((key) => !keys.has(key))) { // history cleared or pruned
      timelineList.replaceChildren()
      timelineKeys.clear()
      lastAt = null
    }
    for (const item of items) {
      if (timelineKeys.has(item.key)) {
        lastAt = item.at
        continue
      }
      timelineList.append(timelineNode(item, lastAt))
      timelineKeys.add(item.key)
      lastAt = item.at
    }
    timelineList.hidden = items.length === 0
    timelineEmpty.hidden = items.length > 0
    timelineNote.hidden = !(timeline && timeline.truncated)
  }

  // ------------------------------------------------------- related / JSON
  function renderRelated (related) {
    if (!related.length) {
      relatedEl.replaceChildren(h('p', { class: 'text-body-secondary mb-0', text: 'Nessun\'altra richiesta con questo link in questa chat.' }))
      return
    }
    relatedEl.replaceChildren(h('ul', { class: 'smr-rd-list' }, ...related.map((item) => h('li', null,
      requestLink(item.id),
      statusBadge(item.status),
      h('span', { class: 'text-body-secondary' }, timeEl(item.created_at))))))
  }

  function renderTech (d) {
    const json = JSON.stringify(d, null, 2)
    techEl.replaceChildren(h('details', { class: 'smr-rd-details' },
      h('summary', { text: 'Dati tecnici' }),
      h('div', { class: 'smr-rd-json-head' },
        h('span', { class: 'text-body-secondary', text: 'La richiesta così come la restituisce l\'API (JSON).' }),
        copyButton(json, 'Copia JSON')),
      pii(h('pre', { class: 'smr-pre smr-rd-json', tabIndex: 0, text: json }))))
  }

  // -------------------------------------------------------------- footer
  function keepFocus (fn) {
    const hadFocus = drawer.el.contains(document.activeElement) && document.activeElement.closest('.smr-drawer-footer')
    fn()
    if (hadFocus && !drawer.el.contains(document.activeElement)) {
      const title = drawer.el.querySelector('.smr-drawer-title')
      if (title) title.focus()
    }
  }

  function renderFooter (d) {
    const buttons = []
    if (d.requeueable) {
      const btn = h('button', { type: 'button', class: 'btn btn-primary', id: 'requestRequeueBtn' }, icon('arrow-counterclockwise'), ' Rimetti in coda')
      btn.addEventListener('click', async () => {
        if (await requeueOne(btn, d.id) !== undefined) reload()
      })
      buttons.push(btn)
    }
    if (d.cancellable) {
      const btn = h('button', { type: 'button', class: 'btn btn-outline-danger', id: 'requestCancelBtn' }, icon('x-circle'), ' Annulla richiesta')
      btn.addEventListener('click', async () => {
        const ok = await confirmDialog({
          title: 'Annullare la richiesta #' + d.id + '?',
          message: 'La richiesta non verrà elaborata. Potrai rimetterla in coda in seguito.',
          confirmLabel: 'Annulla la richiesta',
          tone: 'danger'
        })
        if (!ok) return
        const result = await runAction(btn, () => post('api/requests/cancel', { ids: [d.id] }), { success: cancelSummary, busyText: 'Annullamento in corso' })
        if (result !== undefined) reload()
      })
      buttons.push(btn)
    }
    if (d.chat_id !== null && d.chat_id !== undefined) {
      const btn = h('button', { type: 'button', class: 'btn btn-outline-danger', id: 'requestCancelChatBtn' }, icon('x-octagon'), ' Annulla la coda della chat…')
      btn.addEventListener('click', async () => {
        if (await cancelChatQueue(d.chat_id, { button: btn }) !== undefined) reload()
      })
      buttons.push(btn)
      buttons.push(internalLink(href('requests', { chat_id: d.chat_id }), h('span', null, icon('list-ul'), ' Apri richieste della chat'), {
        class: 'btn btn-outline-secondary'
      }))
    }
    keepFocus(() => drawer.setFooter(...buttons))
  }

  return {
    open (id) {
      reset()
      currentId = String(id)
      showLoading(currentId)
      resource.load({ force: true })
    },
    close () {
      currentId = null
      reset()
    }
  }
}

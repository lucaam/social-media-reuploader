/*
 * Attività: one human Italian sentence per event-log type.
 *
 * eventSentence(event) returns { main, extra, chat }: `main` and `extra` are
 * lists of DOM children (text and links, never HTML), `chat` tells whether
 * the chat is already linked in the sentence (otherwise the row adds it).
 * Every value from the database goes in as text; URLs only through
 * externalLink(); personal data (e-mails, addresses, URLs) is wrapped with
 * pii().
 */
import { chatLabel, requestLink } from '../core/badges.js'
import { externalLink, h, pii } from '../core/dom.js'
import { fmtDate, fmtNumber, fmtSeconds } from '../core/format.js'
import { AUTH_METHOD, FIELD, REQUEUEABLE, errorMeta, eventMeta, historyLabel, mediaMeta, statusMeta } from '../core/labels.js'

/** Types that count as administrative even without a gui: actor (api/events admin_only). */
export const ADMIN_EVENT_TYPES = Object.freeze(['gui_login', 'gui_logout', 'gui_sessions_revoked', 'gui_export', 'history_cleared'])

const CATEGORY_TONE = Object.freeze({ request: 'primary', limit: 'warning', maintenance: 'secondary', access: 'info', admin: 'info' })
const MAX_LISTED_IDS = 10
const MAX_RAW = 200

/** Badge tone of an event type (by category). */
export function eventTone (type) {
  return CATEGORY_TONE[eventMeta(type).category] || 'secondary'
}

/** Is the event an administrative action (the "Azioni amministrative" preset)? */
export function isAdminEvent (event) {
  return (typeof event.actor === 'string' && event.actor.startsWith('gui:')) || ADMIN_EVENT_TYPES.includes(event.type)
}

function has (value) {
  return value !== null && value !== undefined && value !== ''
}

function count (n, one, many) {
  const value = Number(n) || 0
  return fmtNumber(value) + ' ' + (value === 1 ? one : many)
}

/** The actor as typed in the "Autore" filter (e-mails blurred in privacy mode). */
function actorEl (actor) {
  const node = h('span', { class: 'smr-activity-actor smr-mono', text: String(actor) })
  return String(actor).includes('@') ? pii(node) : node
}

function personal (text, mono) {
  return pii(h('span', { class: mono ? 'smr-mono' : null, text: String(text) }))
}

// event.id is the event-log row; the request is event.request_id
function request (event) {
  return has(event.request_id) ? requestLink(event.request_id) : h('span', { text: 'sconosciuta' })
}

function chat (id) {
  return chatLabel(id, null)
}

function requestIds (ids) {
  const list = Array.isArray(ids) ? ids.filter(has) : []
  if (!list.length) return []
  const shown = list.slice(0, MAX_LISTED_IDS)
  const parts = ['Richieste: ']
  shown.forEach((id, index) => {
    if (index) parts.push(', ')
    parts.push(requestLink(id))
  })
  if (list.length > shown.length) parts.push(' e altre ' + fmtNumber(list.length - shown.length))
  return parts
}

function sessionIds (ids) {
  const list = Array.isArray(ids) ? ids.filter(has) : []
  if (!list.length) return []
  return [(list.length === 1 ? 'sessione ' : 'sessioni ') + list.slice(0, MAX_LISTED_IDS).join(', ') + (list.length > MAX_LISTED_IDS ? '…' : '')]
}

function clip (text, max) {
  const value = String(text ?? '')
  return value.length > max ? value.slice(0, max - 1) + '…' : value
}

function statusSentence (e) {
  const req = request(e)
  const status = e.status
  const previous = e.previous
  const extra = []
  if (has(e.reason)) extra.push('Motivo: ' + String(e.reason))
  if (has(e.actor)) {
    const who = actorEl(e.actor)
    if (status === 'queued' && REQUEUEABLE.includes(previous)) return { main: [who, ' ha rimesso in coda la richiesta ', req], extra }
    if (status === 'cancelled') return { main: [who, ' ha annullato la richiesta ', req], extra }
    return { main: [who, ' ha cambiato lo stato della richiesta ', req, ': ', statusMeta(previous).label, ' → ', statusMeta(status).label], extra }
  }
  switch (status) {
    case 'processing':
      if (previous === 'sending') return { main: ['La richiesta ', req, ' è tornata in elaborazione'], extra }
      return { main: ['La richiesta ', req, ' è in elaborazione', has(e.attempts) ? ' (tentativo ' + fmtNumber(e.attempts) + ')' : ''], extra }
    case 'sending':
      return { main: ['La richiesta ', req, ' è in invio a Telegram'], extra }
    case 'done':
      return { main: ['La richiesta ', req, ' è stata completata', has(e.media_type) ? ' (' + mediaMeta(e.media_type).label + ')' : ''], extra }
    case 'failed': {
      const meta = errorMeta(e.error_code)
      return { main: ['La richiesta ', req, ' è fallita', meta ? ': ' + meta.label : ''], extra }
    }
    case 'queued':
      if (has(e.not_before)) {
        return { main: ['La richiesta ', req, ' è stata rimandata a ', fmtDate(e.not_before)], extra: e.released ? ['Invio restituito alla coda', ...extra] : extra }
      }
      return { main: ['La richiesta ', req, ' è tornata in coda'], extra }
    case 'aborted':
      return { main: ['La richiesta ', req, ' è stata interrotta'], extra }
    case 'cancelled':
      return { main: ['La richiesta ', req, ' è stata annullata'], extra }
    default:
      return { main: ['Richiesta ', req, ': ', statusMeta(previous).label, ' → ', statusMeta(status).label], extra }
  }
}

function createdSentence (e) {
  const main = ['Nuova richiesta ', request(e)]
  let linked = false
  if (has(e.chat_id)) {
    main.push(' nella chat ', chat(e.chat_id))
    linked = true
  }
  if (has(e.status) && e.status !== 'queued') main.push(' · ' + statusMeta(e.status).label)
  else if (has(e.not_before)) main.push(' · differita fino a ' + fmtDate(e.not_before))
  const extra = has(e.url) ? [externalLink(String(e.url), { maxLength: 64, pii: true })] : []
  return { main, extra, chat: linked }
}

function queueSentence (e) {
  const who = has(e.actor) ? actorEl(e.actor) : null
  const ids = Array.isArray(e.ids) ? e.ids : []
  const n = has(e.count) ? Number(e.count) : ids.length
  if (e.selection) {
    if (n === 1 && ids.length === 1) {
      return { main: who ? [who, ' ha annullato la richiesta ', requestLink(ids[0])] : ['Richiesta ', requestLink(ids[0]), ' annullata'], extra: [] }
    }
    const what = count(n, 'richiesta selezionata', 'richieste selezionate')
    return { main: who ? [who, ' ha annullato ', what] : ['Annullate ' + what], extra: requestIds(ids) }
  }
  const tail = who ? [' (', who, ')'] : []
  if (has(e.chat_id)) {
    return { main: ['Coda della chat ', chat(e.chat_id), ' annullata: ', count(n, 'richiesta', 'richieste'), ...tail], extra: requestIds(ids), chat: true }
  }
  return { main: ['Coda annullata: ', count(n, 'richiesta', 'richieste'), ...tail], extra: requestIds(ids) }
}

function loginSentence (e) {
  const method = e.auth === 'oauth' ? 'OAuth' : e.auth === 'token' ? 'token' : (AUTH_METHOD[e.auth] || String(e.auth || 'metodo sconosciuto'))
  const main = ['Accesso con ' + method]
  if (e.auth !== 'token' && has(e.who)) main.push(' di ', personal(e.who))
  if (has(e.client)) main.push(' da ', personal(e.client, true))
  return { main, extra: has(e.session_id) ? ['sessione ' + e.session_id] : [] }
}

function revokedSentence (e) {
  const ids = Array.isArray(e.session_ids) ? e.session_ids : []
  if (e.actor === 'gui:idle') {
    return { main: [count(ids.length, 'sessione terminata', 'sessioni terminate') + ' per inattività'], extra: sessionIds(ids) }
  }
  const what = ids.length === 1 ? 'la sessione ' + ids[0] : count(ids.length, 'sessione', 'sessioni')
  if (has(e.actor)) return { main: [actorEl(e.actor), ' ha terminato ' + what], extra: ids.length === 1 ? [] : sessionIds(ids) }
  return { main: [count(ids.length, 'sessione terminata', 'sessioni terminate')], extra: sessionIds(ids) }
}

function exportSentence (e) {
  const format = has(e.format) ? String(e.format).toUpperCase() : 'CSV'
  const main = [has(e.actor) ? actorEl(e.actor) : 'Qualcuno', ' ha esportato ' + count(e.rows, 'richiesta', 'richieste') + ' in ' + format]
  if (e.truncated) main.push(' (elenco troncato)')
  const extra = []
  const filters = e.filters && typeof e.filters === 'object' ? Object.entries(e.filters).filter(([key]) => key !== 'sort' && key !== 'order') : []
  if (filters.length) {
    extra.push('Filtri: ' + filters.map(([key, value]) => key + '=' + (Array.isArray(value) ? value.join(',') : String(value))).join(' · '))
  } else {
    extra.push('Nessun filtro')
  }
  if (e.include_text) extra.push(' · con il testo dei messaggi')
  return { main, extra }
}

const PRUNED = [
  ['requests', 'richiesta', 'richieste'],
  ['updates', 'evento', 'eventi'],
  ['request_events', 'voce di cronologia', 'voci di cronologia'],
  ['processed_messages', 'messaggio elaborato', 'messaggi elaborati'],
  ['gui_sessions', 'sessione', 'sessioni']
]

function prunedSentence (e) {
  const parts = PRUNED.filter(([key]) => Number(e[key]) > 0).map(([key, one, many]) => count(e[key], one, many))
  return { main: [parts.length ? 'Pulizia automatica, elementi eliminati: ' + parts.join(', ') : 'Pulizia automatica: niente da eliminare'], extra: [] }
}

function updatedSentence (e) {
  const fields = Object.keys(e).filter((key) => Object.prototype.hasOwnProperty.call(FIELD, key)).map((key) => FIELD[key])
  return { main: ['Richiesta ', request(e), ' aggiornata', fields.length ? ': ' + fields.join(', ') : ''], extra: [] }
}

/** { main, extra, chat } for an event-log item (see the module comment). */
export function eventSentence (event) {
  const e = event || {}
  let result
  switch (e.type) {
    case 'request_created':
      result = createdSentence(e)
      break
    case 'request_status':
      result = statusSentence(e)
      break
    case 'request_updated':
      result = updatedSentence(e)
      break
    case 'request_event':
      result = {
        main: ['Richiesta ', request(e), ': ', historyLabel(e.event_type) || 'evento', has(e.duration_seconds) ? ' (' + fmtSeconds(e.duration_seconds) + ')' : ''],
        extra: []
      }
      break
    case 'queue_cleared':
      result = queueSentence(e)
      break
    case 'rate_limit_changed':
      result = has(e.blocked_until)
        ? { main: ['Chat ', chat(e.chat_id), ' bloccata dal limite fino a ' + fmtDate(e.blocked_until)], extra: [], chat: true }
        : { main: ['Limite della chat ', chat(e.chat_id), ' rimosso'], extra: [], chat: true }
      break
    case 'chat_unlimited':
      result = has(e.actor)
        ? { main: [actorEl(e.actor), ' ha sbloccato la chat ', chat(e.chat_id)], extra: [], chat: true }
        : { main: ['Chat ', chat(e.chat_id), ' sbloccata'], extra: [], chat: true }
      break
    case 'chat_unlimited_all': {
      // count = the chats whose limits were reset (not only the blocked ones);
      // unblocked = how many of them were blocked (recorded since v0.10)
      const blocked = has(e.unblocked) ? ', ' + count(e.unblocked, 'bloccata', 'bloccate') : ''
      const what = 'tutte le chat (limiti azzerati per ' + count(e.count, 'chat', 'chat') + blocked + ')'
      result = has(e.actor) ? { main: [actorEl(e.actor), ' ha sbloccato ' + what], extra: [] } : { main: ['Sbloccate ' + what], extra: [] }
      break
    }
    // the types of older versions (v0.8.x)
    case 'request_started':
      result = { main: ['Elaborazione della richiesta ', request(e), ' avviata'], extra: [] }
      break
    case 'request_finished':
      result = { main: ['Elaborazione della richiesta ', request(e), ' terminata', has(e.duration) ? ' (' + fmtSeconds(e.duration) + ')' : ''], extra: [] }
      break
    case 'unlimited':
      result = has(e.chat_id) ? { main: ['Chat ', chat(e.chat_id), ' sbloccata'], extra: [], chat: true } : { main: ['Chat sbloccata'], extra: [] }
      break
    case 'unlimited_all':
      result = { main: ['Sbloccate tutte le chat'], extra: [] }
      break
    case 'db_cleared':
      result = { main: ['Storico eliminato'], extra: [] }
      break
    case 'history_cleared': {
      const what = count(e.requests, 'richiesta', 'richieste') + ', ' + count(e.updates, 'evento', 'eventi')
      result = {
        main: [has(e.actor) ? actorEl(e.actor) : 'Qualcuno', ' ha eliminato lo storico: ' + what],
        extra: has(e.requests_kept) ? [count(e.requests_kept, 'richiesta conservata', 'richieste conservate')] : []
      }
      break
    }
    case 'history_pruned':
      result = prunedSentence(e)
      break
    case 'gui_login':
      result = loginSentence(e)
      break
    case 'gui_logout':
      result = { main: has(e.actor) ? ['Uscita dalla console: ', actorEl(e.actor)] : ['Uscita dalla console'], extra: sessionIds(e.session_ids) }
      break
    case 'gui_sessions_revoked':
      result = revokedSentence(e)
      break
    case 'gui_export':
      result = exportSentence(e)
      break
    case 'update_created':
      result = { main: ['Riga non strutturata del registro'], extra: [h('span', { class: 'smr-mono text-break', text: clip(e.raw, MAX_RAW) })] }
      break
    default:
      result = { main: [eventMeta(e.type).label], extra: [] }
  }
  return { main: result.main, extra: result.extra || [], chat: Boolean(result.chat) }
}

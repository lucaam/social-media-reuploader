/*
 * Badges, pills and small labelled values. Colour is never the only
 * signal: every badge has an icon and a text.
 */
import { h, icon, internalLink } from './dom.js'
import { fmtAgo, fmtDate } from './format.js'
import { AUTH_METHOD, CHAT_TYPE, CHAT_TYPE_ICON, ROLE, WORKER_STATE, errorMeta, mediaMeta, statusMeta } from './labels.js'
import { openOverlay, overlayHref } from './router.js'

/** span.smr-badge.tone-<tone> with an optional icon. */
export function toneBadge (text, tone, iconName) {
  return h('span', { class: ['smr-badge', 'tone-' + (tone || 'secondary')] },
    iconName ? icon(iconName) : null,
    h('span', { text }))
}

/** A request status (o.deferred: queued with a future not_before). */
export function statusBadge (status, o) {
  const opts = o || {}
  const key = opts.deferred && status === 'queued' ? 'deferred' : status
  const meta = statusMeta(key)
  const badge = toneBadge(meta.label, meta.tone, meta.icon)
  badge.dataset.status = String(status || 'unknown')
  if (key === 'deferred' && opts.notBefore) badge.title = 'Differita fino a ' + fmtDate(opts.notBefore)
  return badge
}

const REFUSAL_CODES = { rate_limited: 'warning', pending_cap: 'warning', duplicate: 'secondary' }

/** An error code with its Italian label (null when there is no code). */
export function errorBadge (code) {
  const meta = errorMeta(code)
  if (!meta) return null
  const tone = REFUSAL_CODES[code] || 'danger'
  const badge = toneBadge(meta.label, tone, tone === 'danger' ? 'exclamation-triangle' : 'info-circle')
  badge.dataset.errorCode = String(code)
  return badge
}

/** Media type: icon + text (o.compact: the text is visually hidden). */
export function mediaLabel (type, o) {
  const meta = mediaMeta(type)
  return h('span', { class: 'smr-media' },
    icon(meta.icon),
    h('span', { class: o && o.compact ? 'visually-hidden' : 'ms-1', text: meta.label }))
}

function overlayLink (kind, id, text, cls) {
  const link = internalLink(overlayHref(kind, id), text, { class: cls })
  // The href is computed now; on click use the route of that moment.
  link.addEventListener('click', (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    openOverlay(kind, id)
  })
  return link
}

/** Chat id with its type; a link to the chat overlay unless o.link === false. */
export function chatLabel (chatId, chatType, o) {
  const opts = o || {}
  if (chatId === null || chatId === undefined || chatId === '') return h('span', { class: 'text-body-secondary', text: '—' })
  const typeLabel = chatType && Object.prototype.hasOwnProperty.call(CHAT_TYPE, chatType) ? CHAT_TYPE[chatType] : null
  const iconName = (chatType && CHAT_TYPE_ICON[chatType]) || 'chat'
  const idText = String(chatId)
  const main = opts.link === false
    ? h('span', { class: 'smr-mono', text: idText })
    : overlayLink('chat', idText, idText, 'smr-mono')
  return h('span', { class: 'smr-chat' },
    icon(iconName, { class: 'me-1' }),
    main,
    typeLabel ? h('span', { class: 'smr-chat-type', text: ' ' + typeLabel }) : null)
}

/** '#id' link to the request overlay. */
export function requestLink (id, o) {
  return overlayLink('request', String(id), (o && o.text) || '#' + id, 'smr-mono')
}

/** The worker state pill (also used by the top bar). */
export function workerPill (worker) {
  const state = worker && Object.prototype.hasOwnProperty.call(WORKER_STATE, worker.state) ? worker.state : 'unknown'
  const meta = WORKER_STATE[state]
  const last = worker && worker.heartbeat_at ? 'ultimo segnale ' + fmtAgo(worker.heartbeat_at) : 'nessun segnale'
  return h('span', { class: ['smr-pill', 'tone-' + meta.tone], title: last, data: { state } },
    h('span', { class: 'smr-pill-dot', aria: { hidden: 'true' } }),
    icon(meta.icon),
    h('span', { class: 'smr-pill-text', text: meta.label }),
    h('span', { class: 'visually-hidden', text: ', ' + last }))
}

export function roleBadge (role) {
  const label = Object.prototype.hasOwnProperty.call(ROLE, role) ? ROLE[role] : String(role || '—')
  return toneBadge(label, role === 'admin' ? 'primary' : 'secondary', role === 'admin' ? 'shield-lock' : 'person')
}

export function authBadge (method) {
  const label = Object.prototype.hasOwnProperty.call(AUTH_METHOD, method) ? AUTH_METHOD[method] : String(method || '—')
  return toneBadge(label, method === 'oauth' ? 'info' : 'secondary', method === 'oauth' ? 'person-badge' : 'key')
}

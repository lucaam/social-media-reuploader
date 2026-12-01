/*
 * Small pieces shared by the Richieste and Chat e limiti views and their
 * drawers: overlay buttons, the link / size / time cells and the requeue
 * action of one request.
 */
import { requeueSummary, runAction } from '../core/actions.js'
import { post } from '../core/api.js'
import { errorBadge, statusBadge } from '../core/badges.js'
import { externalLink, h, icon, internalLink, pii, timeEl } from '../core/dom.js'
import { fmtBytes, fmtDate, fmtTime } from '../core/format.js'
import { openOverlay, overlayHref } from '../core/router.js'

/**
 * A link styled as a small button that opens a drawer ('request' | 'chat').
 * o.compact: the label is visually hidden on desktop tables (.smr-btn-label).
 */
export function overlayButton (kind, id, label, opts) {
  const o = opts || {}
  const link = internalLink(overlayHref(kind, id), h('span', null, icon(o.icon || 'card-text'), h('span', { class: 'smr-btn-label', text: ' ' + label })), {
    class: ['btn', 'btn-sm', o.buttonClass || 'btn-outline-secondary', 'smr-overlay-btn', o.compact ? 'smr-compact-btn' : null].filter(Boolean).join(' '),
    title: o.compact ? (o.ariaLabel || label) : undefined,
    aria: o.ariaLabel ? { label: o.ariaLabel } : undefined
  })
  link.addEventListener('click', (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    openOverlay(kind, id)
  })
  return link
}

/** The link of a request (personal data in tables), its site and its text. */
export function linkCell (row, opts) {
  const o = opts || {}
  const site = row.provider_name || row.provider
  const parts = [
    externalLink(row.url, { maxLength: o.maxLength || 36, pii: true }),
    h('div', { class: 'smr-cell-sub', text: site || 'Sito non riconosciuto' })
  ]
  if (o.description !== false && row.description) {
    parts.push(pii(h('div', { class: 'smr-cell-text', title: row.description, text: row.description })))
  }
  return h('div', { class: 'smr-link-cell' }, ...parts)
}

/** 'original → final' (or the one size known). */
export function sizeText (row) {
  const original = row.original_size
  const final = row.final_size
  const has = (value) => value !== null && value !== undefined
  const bytes = (value) => fmtBytes(value).replace(' ', '\u00a0') // never split "12,3 MiB"
  if (has(original) && has(final) && original !== final) return bytes(original) + ' → ' + bytes(final)
  if (has(final)) return bytes(final)
  if (has(original)) return bytes(original)
  return null
}

const shortDate = new Intl.DateTimeFormat('it-IT', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
const shortDateYear = new Intl.DateTimeFormat('it-IT', { day: '2-digit', month: '2-digit', year: '2-digit', hour: '2-digit', minute: '2-digit' })

/**
 * Relative time with the absolute date visible underneath (touch friendly;
 * the seconds are in the title).
 */
export function timeCell (iso) {
  if (!iso) return null
  const d = new Date(iso)
  const format = d.getFullYear() === new Date().getFullYear() ? shortDate : shortDateYear
  const text = Number.isNaN(d.getTime()) ? fmtDate(iso) : format.format(d)
  return h('div', { class: 'smr-time-cell' }, timeEl(iso), h('div', { class: 'smr-cell-sub', title: fmtDate(iso), text }))
}

/** Why a request was refused / failed: the error badge, else the status. */
export function reasonBadge (row) {
  return errorBadge(row.error_code) || statusBadge(row.status, { deferred: row.deferred, notBefore: row.not_before })
}

/** POST api/requests/requeue {ids:[id]} for a button; resolves the result. */
export function requeueOne (button, id) {
  return runAction(button, () => post('api/requests/requeue', { ids: [id] }), { success: requeueSummary, busyText: 'Rimessa in coda in corso' })
}

/**
 * A small "Rimetti in coda" button; onDone() after a successful requeue.
 * o.compact: the label is visually hidden on desktop tables.
 */
export function requeueButton (row, onDone, opts) {
  const o = opts || {}
  const name = 'Rimetti in coda la richiesta ' + row.id
  const btn = h('button', {
    type: 'button',
    class: ['btn', 'btn-sm', o.buttonClass || 'btn-outline-primary', o.compact ? 'smr-compact-btn' : null],
    title: o.compact ? name : null,
    aria: { label: name }
  }, icon('arrow-counterclockwise'), h('span', { class: 'smr-btn-label', text: ' Rimetti in coda' }))
  btn.addEventListener('click', async () => {
    const result = await requeueOne(btn, row.id)
    if (result !== undefined && onDone) onDone(result)
  })
  return btn
}

function sameDay (a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

/** 'Bloccata fino a 16:12:44 (tra 30 minuti)'. */
export function blockedUntilBadge (iso) {
  const until = new Date(iso)
  const when = sameDay(until, new Date()) ? fmtTime(iso) : fmtDate(iso)
  return h('span', { class: 'smr-badge tone-warning smr-blocked-badge' },
    icon('lock'),
    h('span', null, 'Bloccata fino a ' + when + ' (', timeEl(iso), ')'))
}

/*
 * Buttons that call the API: disabled with an inline spinner while busy (no
 * double submit), success and failure toasted, then re-enabled. The view
 * reloads its resources itself after runAction() resolves.
 *
 * The focus is kept: when the action (or the reload after it) removes or
 * disables the button, which drops the focus to <body>, it moves to the
 * same row (same column first), else the row now in its place (or the one
 * before), else the button's container (a drawer footer: the new primary
 * action), else the title of its card, else the heading of the drawer or
 * view.
 */
import { announce, clearAnnouncement } from './dom.js'
import { fmtNumber } from './format.js'
import { toast } from './toast.js'

/**
 * Run fn() for a button. opts.success(result) returns the success toast text
 * (or null for none); opts.busyText is announced while it runs. Resolves with
 * the result, or undefined on error (already toasted).
 */
export async function runAction (button, fn, opts) {
  const o = opts || {}
  if (button && button.dataset.busy === '1') return undefined
  const guard = keepFocus(button)
  if (button) {
    button.dataset.busy = '1'
    button.disabled = true
    button.classList.add('smr-busy')
    button.setAttribute('aria-busy', 'true')
  }
  if (o.busyText) announce(o.busyText)
  try {
    const result = await fn()
    const message = o.success ? o.success(result) : null
    if (message) toast(message, { tone: 'success' })
    return result
  } catch (error) {
    const status = error && error.status
    if (status !== 401 && status !== 403 && !(error && error.toasted)) {
      toast((error && (error.detail || error.message)) || 'Operazione non riuscita', { tone: 'danger' })
    }
    if (!error || error.name !== 'ApiError') console.warn('Action failed', error)
    return undefined
  } finally {
    // the toast says how it went: the "... in corso" text must not stay
    if (o.busyText) clearAnnouncement(o.busyText)
    if (button) {
      delete button.dataset.busy
      button.disabled = false
      button.classList.remove('smr-busy')
      button.removeAttribute('aria-busy')
    }
    guard.watch()
  }
}

// ---------------------------------------------------------------------------
// Focus kept after an action (WCAG 2.4.3)
// ---------------------------------------------------------------------------
const FOCUS_WATCH_MS = 10000 // the view's reload after the action may take a while
const FOCUS_STEP_MS = 100
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex="0"]'

function shown (el) {
  return Boolean(el && el.isConnected && el.getClientRects().length && !el.closest('[hidden], [inert]'))
}

function firstFocusable (root) {
  if (!shown(root)) return null
  if (root.matches(FOCUSABLE)) return root
  for (const el of root.querySelectorAll(FOCUSABLE)) {
    if (shown(el)) return el
  }
  return null
}

/** In `row`: the same kind of control (data-action, text), else the first of the same column, else of the row. */
function inRow (row, c) {
  if (!row) return null
  const cell = c.column ? row.querySelector(':scope > [data-col="' + CSS.escape(c.column) + '"]') : null
  for (const scope of [cell, row]) {
    if (!shown(scope)) continue
    const alike = [...scope.querySelectorAll(FOCUSABLE)].find((el) => shown(el) &&
      ((c.action && el.dataset.action === c.action) || (c.text && el.textContent.trim() === c.text)))
    if (alike) return alike
  }
  return firstFocusable(cell) || firstFocusable(row)
}

function lostFocus () {
  const active = document.activeElement
  return !active || active === document.body || active === document.documentElement
}

/** Where the focus goes when `c.trigger` (see keepFocus) can no longer have it. */
function focusTarget (c) {
  if (shown(c.trigger) && !c.trigger.disabled) return c.trigger
  // a drawer closed or a view left meanwhile: not ours to focus
  if (c.region && !shown(c.region)) return null
  const scope = c.region && c.region.isConnected ? c.region : document
  if (c.key !== null) {
    const selector = '[data-key="' + CSS.escape(c.key) + '"]'
    const list = c.list && c.list.isConnected ? c.list : null
    const same = list
      ? [...list.children].find((el) => el.matches(selector))
      : [...scope.querySelectorAll(selector)].find((el) => el.tagName === c.rowTag)
    const kept = inRow(same, c)
    if (kept) return kept
    const rows = list ? [...list.children].filter((el) => el.matches('[data-key]') && shown(el)) : []
    if (rows.length) {
      const at = Math.min(Math.max(c.index, 0), rows.length - 1)
      for (const candidate of [rows[at], rows[at - 1]]) {
        const next = inRow(candidate, c)
        if (next) return next
      }
    }
  }
  const container = c.parent && c.parent.isConnected ? firstFocusable(c.parent) : null
  if (container) return container
  const cardTitle = c.card && shown(c.card) ? c.card.querySelector('.smr-card-title, h2, h3') : null
  if (cardTitle && shown(cardTitle)) {
    if (!cardTitle.hasAttribute('tabindex')) cardTitle.tabIndex = -1
    return cardTitle
  }
  if (c.region && c.region.isConnected) {
    const heading = c.region.querySelector('.smr-drawer-title, h1')
    if (heading && shown(heading)) return heading
  }
  return null
}

/**
 * Remember where `trigger` is; watch() then gives the focus back (see the
 * header) whenever it falls to <body> in the next FOCUS_WATCH_MS, and stops
 * as soon as the user moves it elsewhere.
 */
function keepFocus (trigger) {
  if (!(trigger instanceof Element)) return { watch () {} }
  const row = trigger.closest('[data-key]')
  const list = row ? row.parentElement : null
  const cell = trigger.closest('[data-col]')
  const c = {
    trigger,
    key: row ? row.dataset.key : null,
    rowTag: row ? row.tagName : null,
    list,
    index: list ? [...list.children].filter((el) => el.matches('[data-key]')).indexOf(row) : -1,
    column: cell && row && row.contains(cell) ? cell.dataset.col : null,
    action: trigger.dataset.action || null,
    text: trigger.textContent.trim(),
    parent: trigger.parentElement,
    card: trigger.closest('.card'),
    region: trigger.closest('dialog, .smr-view')
  }
  let timer = null
  return {
    watch () {
      clearTimeout(timer)
      const deadline = Date.now() + FOCUS_WATCH_MS
      const check = () => {
        timer = null
        const active = document.activeElement
        if (!lostFocus() && active !== trigger) return // the user moved it
        if (lostFocus()) {
          const target = focusTarget(c)
          if (target) {
            target.focus({ preventScroll: false })
            if (target !== trigger) return
          }
        }
        if (Date.now() < deadline) timer = setTimeout(check, FOCUS_STEP_MS)
      }
      check()
    }
  }
}

function count (value) {
  if (Array.isArray(value)) return value.length
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

/** "1 richiesta rimessa in coda" / "5 richieste rimesse in coda" / "Nessuna ...". */
export function requeuedText (n) {
  if (!n) return 'nessuna richiesta rimessa in coda'
  return n === 1 ? '1 richiesta rimessa in coda' : fmtNumber(n) + ' richieste rimesse in coda'
}

function skippedText (n) {
  return (n === 1 ? '1 saltata' : fmtNumber(n) + ' saltate') + ' (già in coda o già consegnate)'
}

function capitalized (text) {
  return text.charAt(0).toUpperCase() + text.slice(1)
}

/** Toast text of POST api/requests/requeue (and the unlimit requeues). */
export function requeueSummary (res) {
  const requeued = count(res && res.requeued)
  const skipped = count(res && res.skipped)
  if (requeued && skipped) return requeuedText(requeued) + ', ' + skippedText(skipped)
  if (skipped) return 'Nessuna richiesta rimessa in coda: ' + skippedText(skipped)
  return capitalized(requeuedText(requeued))
}

/** Toast text of POST api/requests/cancel and api/queue/cancel. */
export function cancelSummary (res) {
  const cancelled = count(res && res.cancelled)
  const skipped = count(res && res.skipped)
  let text = cancelled === 1 ? 'Annullata 1 richiesta' : 'Annullate ' + fmtNumber(cancelled) + ' richieste'
  if (skipped) text += ', ' + fmtNumber(skipped) + (skipped === 1 ? ' saltata' : ' saltate')
  return text
}

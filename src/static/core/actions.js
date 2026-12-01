/*
 * Buttons that call the API: disabled with an inline spinner while busy (no
 * double submit), success and failure toasted, then re-enabled. The view
 * reloads its resources itself after runAction() resolves.
 */
import { announce } from './dom.js'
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
    if (button) {
      delete button.dataset.busy
      button.disabled = false
      button.classList.remove('smr-busy')
      button.removeAttribute('aria-busy')
    }
  }
}

function count (value) {
  if (Array.isArray(value)) return value.length
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

/** Toast text of POST api/requests/requeue (and the unlimit requeues). */
export function requeueSummary (res) {
  const requeued = count(res && res.requeued)
  const skipped = count(res && res.skipped)
  const reason = ' (già in coda o già consegnate)'
  if (requeued && skipped) return 'Rimesse in coda ' + fmtNumber(requeued) + ', saltate ' + fmtNumber(skipped) + reason
  if (requeued) return 'Rimesse in coda ' + fmtNumber(requeued)
  if (skipped) return 'Nessuna richiesta rimessa in coda: ' + fmtNumber(skipped) + ' saltate' + reason
  return 'Nessuna richiesta rimessa in coda'
}

/** Toast text of POST api/requests/cancel and api/queue/cancel. */
export function cancelSummary (res) {
  const cancelled = count(res && res.cancelled)
  const skipped = count(res && res.skipped)
  let text = cancelled === 1 ? 'Annullata 1 richiesta' : 'Annullate ' + fmtNumber(cancelled) + ' richieste'
  if (skipped) text += ', ' + fmtNumber(skipped) + (skipped === 1 ? ' saltata' : ' saltate')
  return text
}

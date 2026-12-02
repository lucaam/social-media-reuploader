/*
 * Chat actions shared by Chat e limiti, the chat drawer and the request
 * drawer: unblock one chat / every chat (with the optional requeue of the
 * latest refusals) and cancel the queue of a chat.
 */
import { cancelSummary, requeuedText, runAction } from '../core/actions.js'
import { get, post } from '../core/api.js'
import { chooseDialog, confirmDialog } from '../core/dialog.js'
import { h } from '../core/dom.js'
import { fmtNumber, fmtWindow } from '../core/format.js'
import * as store from '../core/state.js'

const DISABLED_TEXT = 'Rimettere in coda le richieste rifiutate è disattivato (GUI_REQUEUE_MAX_AGE_SECONDS = 0).'

/**
 * GUI_REQUEUE_MAX_AGE_SECONDS: from o.maxAge, the runtime config of the
 * shell, or api/rate_limits.
 */
async function requeueMaxAge (known) {
  if (typeof known === 'number') return known
  const config = store.get('runtimeConfig')
  const fromConfig = config && config.gui ? config.gui.requeue_max_age_seconds : null
  if (typeof fromConfig === 'number') return fromConfig
  try {
    const limits = await get('api/rate_limits', null, { quiet: true })
    return typeof limits.requeue_max_age_seconds === 'number' ? limits.requeue_max_age_seconds : null
  } catch {
    return null
  }
}

function dialogMessage (lead, maxAge) {
  return h('div', null,
    h('p', { class: 'smr-dialog-message', text: lead }),
    maxAge === 0 ? h('p', { class: 'smr-dialog-message mt-2 text-body-secondary', text: DISABLED_TEXT }) : null)
}

// The server requeues the latest refusal of every link (of the chat, or of
// every chat): say so, an operator expecting one retry got several.
function requeueDescription (all, maxAge) {
  const scope = all ? 'di ogni chat' : 'della chat'
  const age = typeof maxAge === 'number' ? ', se non è più vecchia di ' + fmtWindow(maxAge) : ', se è recente'
  return 'Rimette in coda anche le richieste rifiutate dai limiti ' + scope + ', una per link: la più recente' + age +
    ' (solo se il link non è stato inviato di nuovo nel frattempo).'
}

function choices (all, maxAge) {
  const list = [{
    value: 'unlimit',
    label: 'Solo sblocca',
    tone: 'outline-primary',
    description: all ? 'Azzera i limiti di frequenza di ogni chat.' : 'Azzera i limiti di frequenza della chat.'
  }]
  if (maxAge !== 0) {
    list.push({ value: 'requeue', label: 'Sblocca e rimetti in coda', tone: 'primary', description: requeueDescription(all, maxAge) })
  }
  return list
}

/**
 * "1 chat sbloccata, limiti azzerati per 3" / "Limiti azzerati per 3 chat":
 * `unblocked` are the chats that were blocked, `chats` every chat reset.
 */
export function unlimitAllText (result) {
  const reset = Number(result && result.chats) || 0
  const known = result && typeof result.unblocked === 'number'
  const unblocked = known ? result.unblocked : reset
  const resetText = reset === 1 ? '1 chat' : fmtNumber(reset) + ' chat'
  if (!unblocked) return 'Limiti azzerati per ' + resetText
  const head = unblocked === 1 ? '1 chat sbloccata' : fmtNumber(unblocked) + ' chat sbloccate'
  return known && reset !== unblocked ? head + ', limiti azzerati per ' + fmtNumber(reset) : head
}

function requeuedOf (result) {
  return requeuedText(Array.isArray(result && result.requeued) ? result.requeued.length : 0)
}

/**
 * "Sbloccare la chat?" (Annulla / Solo sblocca / Sblocca e rimetti in coda).
 * Resolves with the API result, or undefined when cancelled or failed.
 */
export async function unlimitChat (chatId, opts) {
  const o = opts || {}
  const maxAge = await requeueMaxAge(o.maxAge)
  const choice = await chooseDialog({
    title: 'Sbloccare la chat?',
    message: dialogMessage('La chat ' + chatId + ' riparte da zero con i limiti di frequenza.', maxAge),
    choices: choices(false, maxAge)
  })
  if (!choice) return undefined
  const requeue = choice === 'requeue'
  return runAction(o.button || null, () => post('api/rate_limits/unlimit', { chat_id: Number(chatId), requeue }), {
    success: (result) => 'Chat sbloccata' + (requeue ? ' · ' + requeuedOf(result) : ''),
    busyText: 'Sblocco della chat in corso'
  })
}

/** "Sbloccare tutte le chat?"; resolves with the API result or undefined. */
export async function unlimitAll (opts) {
  const o = opts || {}
  const maxAge = await requeueMaxAge(o.maxAge)
  const choice = await chooseDialog({
    title: 'Sbloccare tutte le chat?',
    message: dialogMessage('Tutte le chat ripartono da zero con i limiti di frequenza.', maxAge),
    choices: choices(true, maxAge)
  })
  if (!choice) return undefined
  const requeue = choice === 'requeue'
  return runAction(o.button || null, () => post('api/rate_limits/unlimit_all', { requeue }), {
    success: (result) => unlimitAllText(result) + (requeue ? ' · ' + requeuedOf(result) : ''),
    busyText: 'Sblocco delle chat in corso'
  })
}

/** "Annullare la coda della chat?" then POST api/queue/cancel {chat_id}. */
export async function cancelChatQueue (chatId, opts) {
  const o = opts || {}
  const ok = await confirmDialog({
    title: 'Annullare la coda della chat ' + chatId + '?',
    message: 'Le richieste in coda o differite della chat ' + chatId + ' verranno annullate. Quelle già in elaborazione proseguono.',
    confirmLabel: 'Annulla la coda della chat',
    tone: 'danger'
  })
  if (!ok) return undefined
  return runAction(o.button || null, () => post('api/queue/cancel', { chat_id: Number(chatId) }), {
    success: cancelSummary,
    busyText: 'Annullamento in corso'
  })
}

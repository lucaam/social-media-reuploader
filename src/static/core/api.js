/*
 * JSON API client. Paths are relative (sub-path deployments): 'api/...',
 * 'config', 'login', 'logout', 'health'. Errors become ApiError; 401 shows
 * the login screen and 403 re-checks the session (core/auth.js); the others
 * are toasted (unless quiet) with an Italian text.
 */
import { handleAuthError } from './auth.js'
import { FIELD_NAMES } from './labels.js'
import { toast } from './toast.js'

export class ApiError extends Error {
  constructor (status, detail, opts) {
    super(detail)
    const o = opts || {}
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
    this.retryAfter = o.retryAfter ?? null
    this.body = o.body ?? null
    this.toasted = false
  }
}

function checkPath (path) {
  if (typeof path !== 'string' || !path || path.startsWith('/') || path.includes(':')) {
    throw new TypeError('API paths must be relative (no leading "/", no scheme): ' + path)
  }
}

function queryValue (value) {
  if (Array.isArray(value)) return value.filter((item) => item !== null && item !== undefined && item !== '').join(',')
  if (value === true) return '1'
  if (value === false) return '0'
  return String(value)
}

/** '?a=1&b=x,y' (null/undefined/'' and empty lists are skipped) or ''. */
export function buildQuery (params) {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === '') continue
    const text = queryValue(value)
    if (text === '') continue
    search.set(key, text)
  }
  const text = search.toString()
  return text ? '?' + text : ''
}

/** A relative URL for <a download> (export). */
export function downloadUrl (path, query) {
  checkPath(path)
  return path + buildQuery(query)
}

function fieldName (loc) {
  if (!Array.isArray(loc)) return null
  const parts = loc.filter((part) => part !== 'body' && part !== 'query' && part !== 'path' && typeof part === 'string')
  const name = parts[parts.length - 1]
  if (!name) return null
  return Object.prototype.hasOwnProperty.call(FIELD_NAMES, name) ? FIELD_NAMES[name] : name
}

/** FastAPI "detail" -> Italian text (422 lists become "Dati non validi: <campo>"). */
export function detailText (body, status) {
  if (body && typeof body.detail === 'string' && body.detail) return body.detail
  if (body && Array.isArray(body.detail)) {
    const names = [...new Set(body.detail.map((item) => fieldName(item && item.loc)).filter(Boolean))]
    return names.length ? 'Dati non validi: ' + names.join(', ') : 'Dati non validi'
  }
  if (status === 0) return 'Server non raggiungibile'
  if (status === 413) return 'Richiesta troppo grande'
  if (status === 429) return 'Troppe richieste: riprova più tardi'
  if (status) return 'Errore del server (HTTP ' + status + ')'
  return 'Errore imprevisto'
}

function retryAfterSeconds (response) {
  const raw = response.headers.get('Retry-After')
  if (!raw) return null
  const seconds = Number(raw)
  if (Number.isFinite(seconds)) return Math.max(0, Math.ceil(seconds))
  const date = Date.parse(raw)
  return Number.isNaN(date) ? null : Math.max(0, Math.ceil((date - Date.now()) / 1000))
}

function toastText (error) {
  if (error.status === 429) {
    return error.retryAfter !== null ? 'Troppe richieste: riprova tra ' + error.retryAfter + ' secondi' : error.detail
  }
  if (error.status === 413) return 'Richiesta troppo grande'
  return error.detail
}

// The session gate. stopShell() (logout, 401, lost privilege) closes it:
// the reads in flight are aborted and new session requests are refused
// without touching the network, so nothing answered by a 401 after the
// logout reaches the browser console. startShell() opens it again. The
// requests with authHandling: false (config, api/me, login, logout) pass.
let sessionOpen = true
const inFlightReads = new Set() // AbortControllers of the GETs in flight

function closedError () {
  return new DOMException('Sessione terminata', 'AbortError')
}

/** Abort the reads in flight and refuse new requests; returns how many were aborted. */
export function closeSession () {
  sessionOpen = false
  const aborted = inFlightReads.size
  for (const controller of inFlightReads) controller.abort(closedError())
  inFlightReads.clear()
  return aborted
}

export function openSession () {
  sessionOpen = true
}

// Background requests: the ones the console makes by itself (timer,
// live-event, resync and polling reloads, reconnection checks). They carry
// BACKGROUND_HEADER, so the server does not count them as session activity:
// a tab left open, even in the background, must not keep an unattended
// session alive. A request is background when opts.background is set, when
// its signal was marked (core/resource.js does it for the loads it starts by
// itself), or when it starts inside inBackground(fn).
export const BACKGROUND_HEADER = 'X-SMR-Background'
const backgroundSignals = new WeakSet()
let backgroundDepth = 0

/** Mark an AbortSignal: the requests made with it are background. */
export function markBackground (signal) {
  if (signal) backgroundSignals.add(signal)
  return signal
}

/** Run fn(): the requests (and resource loads) it starts synchronously are background. */
export function inBackground (fn) {
  backgroundDepth += 1
  try {
    return fn()
  } finally {
    backgroundDepth -= 1
  }
}

/** Is the code running now inside inBackground()? */
export function inBackgroundNow () {
  return backgroundDepth > 0
}

// This tab's last user request: every authenticated request that is not
// background moves the idle deadline of the session on the server
// (core/shell.js computes the "La sessione scade" banner from it, without
// asking api/me again: that request would itself be activity). skewMs =
// server clock - this clock, from the Date header (whole seconds).
let lastActivityAt = 0
let skewMs = 0

/** { at: ms (this clock) of the last successful api/ user answer or 0, skewMs }. */
export function activity () {
  return { at: lastActivityAt, skewMs }
}

function noteActivity (path, response, background) {
  if (background || !response.ok || !path.startsWith('api/')) return
  const now = Date.now()
  lastActivityAt = now
  const date = Date.parse(response.headers.get('Date') || '')
  if (Number.isFinite(date)) skewMs = date - now
}

/**
 * fetch() wrapper. opts: method, query, body (JSON), quiet (no toast),
 * authHandling (default true), timeoutMs (default 30000), signal,
 * background (not user activity, see BACKGROUND_HEADER).
 * Resolves with the parsed JSON (null for an empty or non-JSON body).
 */
export async function request (path, opts) {
  checkPath(path)
  const o = opts || {}
  const method = o.method || 'GET'
  const headers = { Accept: 'application/json' }
  const background = Boolean(o.background) || backgroundDepth > 0 || Boolean(o.signal && backgroundSignals.has(o.signal))
  if (background) headers[BACKGROUND_HEADER] = '1'
  const init = { method, credentials: 'same-origin', cache: 'no-store', headers }
  if (o.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(o.body)
  }
  const gated = o.authHandling !== false
  if (gated && !sessionOpen) throw closedError()
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), o.timeoutMs || 30000)
  const onAbort = () => controller.abort(o.signal.reason)
  if (o.signal) {
    if (o.signal.aborted) controller.abort(o.signal.reason)
    else o.signal.addEventListener('abort', onAbort, { once: true })
  }
  init.signal = controller.signal
  const tracked = gated && method === 'GET'
  if (tracked) inFlightReads.add(controller)

  let response
  let body = null
  try {
    response = await fetch(path + buildQuery(o.query), init)
    noteActivity(path, response, background)
    const type = response.headers.get('Content-Type') || ''
    if (type.includes('json')) {
      try {
        body = await response.json()
      } catch (e) {
        body = null
      }
    } else {
      await response.text()
    }
  } catch (e) {
    if (o.signal && o.signal.aborted) throw e // the caller cancelled: no toast
    const reason = controller.signal.aborted ? controller.signal.reason : null
    if (reason && reason.name === 'AbortError') throw reason // closeSession(): no toast
    const error = new ApiError(0, 'Server non raggiungibile')
    if (!o.quiet) {
      toast(error.detail, { tone: 'danger' })
      error.toasted = true
    }
    throw error
  } finally {
    clearTimeout(timeout)
    if (tracked) inFlightReads.delete(controller)
    if (o.signal) o.signal.removeEventListener('abort', onAbort)
  }
  // aborted while the body was read: the caller or closeSession() cancelled
  const late = controller.signal.aborted ? controller.signal.reason : null
  if (late && late.name === 'AbortError') throw late
  if (response.ok) return body
  const error = new ApiError(response.status, detailText(body, response.status), {
    retryAfter: retryAfterSeconds(response),
    body
  })
  if (o.authHandling !== false && (response.status === 401 || response.status === 403)) {
    handleAuthError(response.status, error)
  } else if (!o.quiet) {
    toast(toastText(error), { tone: 'danger' })
    error.toasted = true
  }
  throw error
}

export const get = (path, query, opts) => request(path, { ...opts, query })
export const post = (path, body, opts) => request(path, { ...opts, method: 'POST', body })
export const put = (path, body, opts) => request(path, { ...opts, method: 'PUT', body })
export const del = (path, opts) => request(path, { ...opts, method: 'DELETE' })

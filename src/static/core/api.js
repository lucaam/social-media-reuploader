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

/**
 * fetch() wrapper. opts: method, query, body (JSON), quiet (no toast),
 * authHandling (default true), timeoutMs (default 30000), signal.
 * Resolves with the parsed JSON (null for an empty or non-JSON body).
 */
export async function request (path, opts) {
  checkPath(path)
  const o = opts || {}
  const method = o.method || 'GET'
  const headers = { Accept: 'application/json' }
  const init = { method, credentials: 'same-origin', cache: 'no-store', headers }
  if (o.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(o.body)
  }
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), o.timeoutMs || 30000)
  const onAbort = () => controller.abort(o.signal.reason)
  if (o.signal) {
    if (o.signal.aborted) controller.abort(o.signal.reason)
    else o.signal.addEventListener('abort', onAbort, { once: true })
  }
  init.signal = controller.signal

  let response
  let body = null
  try {
    response = await fetch(path + buildQuery(o.query), init)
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
    const error = new ApiError(0, 'Server non raggiungibile')
    if (!o.quiet) {
      toast(error.detail, { tone: 'danger' })
      error.toasted = true
    }
    throw error
  } finally {
    clearTimeout(timeout)
    if (o.signal) o.signal.removeEventListener('abort', onAbort)
  }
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

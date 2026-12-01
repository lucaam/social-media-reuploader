/*
 * Hash router: '#/<view>[/<path>...][?query]'.
 *
 * Old hashes ('#limits', ...) and unknown routes are replaced (no history
 * entry); '#main' (the skip link) is ignored. Lists in the query are
 * comma-joined. The query keys 'request' and 'chat' are reserved for the
 * overlays (side drawers).
 */
import { LEGACY_HASHES, VIEWS } from './views.js'

const DEFAULT_VIEW = 'overview'
const OVERLAY_KEYS = ['request', 'chat']
let handler = null
let started = false
let last = null

function parse (hash) {
  const text = String(hash || '')
  if (!text.startsWith('#/')) return null
  const [pathPart, queryPart] = text.slice(2).split(/\?(.*)/s)
  const segments = pathPart.split('/').filter(Boolean).map((part) => {
    try {
      return decodeURIComponent(part)
    } catch (e) {
      return part
    }
  })
  const view = segments[0]
  if (!VIEWS.some((def) => def.id === view)) return null
  return { view, path: segments.slice(1), query: new URLSearchParams(queryPart || ''), hash: text }
}

function encodeValue (value) {
  if (Array.isArray(value)) return value.filter((item) => item !== null && item !== undefined && item !== '').join(',')
  return String(value)
}

function queryString (params) {
  const text = params.toString()
  return text ? '?' + text : ''
}

function routeHash (view, path, params) {
  const parts = [view, ...(path || []).map((part) => encodeURIComponent(part))]
  return '#/' + parts.join('/') + queryString(params)
}

/** '#/requests?status=failed' (null/undefined/'' values and empty lists skipped). */
export function href (view, query) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query || {})) {
    if (value === null || value === undefined || value === '') continue
    const text = encodeValue(value)
    if (text !== '') params.set(key, text)
  }
  return routeHash(view, [], params)
}

function replaceHash (hash) {
  history.replaceState(history.state, '', hash)
}

function handle () {
  const hash = location.hash
  if (hash === '#main') {
    // Skip link: the browser already moved the focus; keep the route.
    if (last) replaceHash(last.hash)
    return
  }
  const legacy = /^#([a-z]+)$/.exec(hash)
  if (legacy && Object.prototype.hasOwnProperty.call(LEGACY_HASHES, legacy[1])) {
    replaceHash('#/' + LEGACY_HASHES[legacy[1]])
    return handle()
  }
  const route = parse(hash)
  if (!route) {
    replaceHash('#/' + DEFAULT_VIEW)
    return handle()
  }
  last = route
  if (handler) handler(route)
}

/** Start listening to 'hashchange'; onChange(route) runs now and on every change. */
export function startRouter (onChange) {
  handler = onChange
  if (!started) {
    started = true
    window.addEventListener('hashchange', () => { if (handler) handle() })
  }
  handle()
}

/** Stop calling the handler (logout). */
export function stopRouter () {
  handler = null
}

export function currentRoute () {
  return parse(location.hash) || last || { view: DEFAULT_VIEW, path: [], query: new URLSearchParams(), hash: '#/' + DEFAULT_VIEW }
}

function go (hash, replace) {
  if (replace) {
    replaceHash(hash)
    handle()
  } else if (location.hash === hash) {
    handle()
  } else {
    location.hash = hash
  }
}

/** Go to a view (push), or replace the current entry with opts.replace. */
export function navigate (view, query, opts) {
  go(href(view, query), Boolean(opts && opts.replace))
}

/** Change the query of the current route (null removes a key); replace by default. */
export function setQuery (patch, opts) {
  const route = currentRoute()
  const params = new URLSearchParams(route.query)
  for (const [key, value] of Object.entries(patch || {})) {
    if (value === null || value === undefined || value === '' || (Array.isArray(value) && !value.length)) params.delete(key)
    else params.set(key, encodeValue(value))
  }
  const replace = !opts || opts.replace !== false
  go(routeHash(route.view, route.path, params), replace)
}

function withOverlay (kind, id) {
  const route = currentRoute()
  const params = new URLSearchParams(route.query)
  for (const key of OVERLAY_KEYS) params.delete(key)
  params.set(kind, String(id))
  return routeHash(route.view, route.path, params)
}

/** The current route plus ?<kind>=<id> (the other overlay key removed). */
export function overlayHref (kind, id) {
  return withOverlay(kind, id)
}

export function openOverlay (kind, id) {
  go(withOverlay(kind, id), false)
}

/** Remove 'request' and 'chat' from the query. */
export function closeOverlay () {
  setQuery({ request: null, chat: null }, { replace: true })
}

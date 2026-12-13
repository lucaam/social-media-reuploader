/*
 * View registry and lifecycle (the only place that knows every view).
 *
 * Every view is a lazily imported ES module src/static/views/<module>.js
 * exporting `default function createView(ctx)`; the overlays (side drawers)
 * export `default function createOverlay(ctx)`. A module is imported only
 * when it is listed in <html data-views> (filled by the server from the files
 * present); otherwise a placeholder is shown, without any request.
 *
 * Readiness (the browser tests rely on it): the view root (and the drawer)
 * has data-state="ready" once the first load of every primary resource has
 * succeeded, "error" when one failed, "loading" before.
 */
import * as api from './api.js'
import { emptyState, h, icon } from './dom.js'
import { onEvents as onLiveEvents, onResync, onWorker as onLiveWorker } from './live.js'
import { createResource } from './resource.js'
import { closeOverlay, currentRoute } from './router.js'
import { setNavBadge } from './shell.js'
import * as store from './state.js'
import { onThemeChange } from './theme.js'

export const VIEWS = [
  { id: 'overview', path: 'overview', title: 'Panoramica', icon: 'speedometer2', group: 'Monitoraggio', module: 'overview' },
  { id: 'queue', path: 'queue', title: 'Coda', icon: 'hourglass-split', group: 'Monitoraggio', module: 'queue' },
  { id: 'requests', path: 'requests', title: 'Richieste', icon: 'list-ul', group: 'Richieste', module: 'requests' },
  { id: 'chats', path: 'chats', title: 'Chat e limiti', icon: 'chat-square-dots', group: 'Richieste', module: 'chats' },
  { id: 'activity', path: 'activity', title: 'Attività', icon: 'journal-text', group: 'Amministrazione', module: 'activity' },
  { id: 'authorization', path: 'authorization', title: 'Autorizzazioni', icon: 'shield-lock', group: 'Amministrazione', module: 'authorization' },
  { id: 'access', path: 'access', title: 'Accessi', icon: 'people', group: 'Amministrazione', module: 'access' },
  { id: 'system', path: 'system', title: 'Sistema', icon: 'gear', group: 'Amministrazione', module: 'system' }
]
export const OVERLAYS = {
  request: { module: 'request-detail', title: 'Richiesta' },
  chat: { module: 'chat-detail', title: 'Chat' }
}
export const LEGACY_HASHES = { overview: 'overview', requests: 'requests', queue: 'queue', limits: 'chats', events: 'activity', users: 'access', system: 'system' }

export const UNAVAILABLE_TEXT = 'Questa sezione non è disponibile in questa versione'
const OVERLAY_ID = { request: /^\d{1,19}$/, chat: /^-?\d{1,19}$/ }
const POLL_MS = 15000
const TITLE_SUFFIX = ' · Console SMR'

let container = null
let overlayContainer = null
const entries = new Map() // view id -> entry
const overlays = new Map() // overlay kind -> entry
let currentViewId = null
let openKind = null
let liveUnsubscribers = []
let pollTimer = null
let showToken = 0
let visibilityListening = false

/** The view modules present on the server (<html data-views>). */
export function availableModules () {
  const raw = document.documentElement.dataset.views || ''
  return new Set(raw.split(',').map((item) => item.trim()).filter((item) => /^[a-z0-9-]+$/.test(item)))
}

function setTitle (text) {
  document.title = String(text) + TITLE_SUFFIX
}

function documentVisible () {
  return document.visibilityState !== 'hidden'
}

// ---------------------------------------------------------------------------
// Entries (one per view / overlay): resources, listeners, timers
// ---------------------------------------------------------------------------
function makeEntry (kind, key, root) {
  const entry = {
    kind, // 'view' | 'overlay'
    key,
    root,
    instance: null,
    loading: null,
    visible: false,
    disposed: false, // set by disposeEntry (logout): a late module import must not start it
    resources: new Set(),
    eventHandlers: new Set(),
    disposers: [],
    primaryErrors: new Set(),
    setState (state) {
      root.dataset.state = state
      root.setAttribute('aria-busy', state === 'loading' ? 'true' : 'false')
    },
    onPrimary (resource, ok) {
      if (!ok) {
        entry.primaryErrors.add(resource)
        entry.setState('error')
        return
      }
      entry.primaryErrors.delete(resource)
      const primaries = [...entry.resources].filter((item) => item.primary)
      if (!entry.primaryErrors.size && primaries.every((item) => item.loaded)) entry.setState('ready')
    }
  }
  return entry
}

function baseContext (entry) {
  const ctx = {
    id: entry.key,
    root: entry.root,
    setState: (state) => entry.setState(state),
    setTitle: (text) => { if (entry.visible) setTitle(text) },
    isVisible: () => entry.visible && documentVisible(),
    route: () => currentRoute(),
    resource (loader, opts) {
      const resource = createResource(loader, {
        ...(opts || {}),
        // A hidden browser tab only marks its resources dirty: onVisibility()
        // reloads them when it is shown again.
        owner: { isVisible: () => entry.visible && documentVisible(), onPrimary: entry.onPrimary }
      })
      entry.resources.add(resource)
      return resource
    },
    onEvents (fn) {
      entry.eventHandlers.add(fn)
      return () => entry.eventHandlers.delete(fn)
    },
    onWorker (fn) {
      const off = onLiveWorker(fn)
      entry.disposers.push(off)
      return off
    },
    onThemeChange (fn) {
      const off = onThemeChange(fn)
      entry.disposers.push(off)
      return off
    },
    every (ms, fn) {
      const timer = setInterval(() => {
        if (entry.visible && documentVisible()) {
          try {
            api.inBackground(fn) // a timer reload is not user activity
          } catch (error) {
            console.error('Timer of ' + entry.key + ' failed', error)
          }
        }
      }, ms)
      const stop = () => clearInterval(timer)
      entry.disposers.push(stop)
      return stop
    }
  }
  return ctx
}

function disposeEntry (entry) {
  entry.disposed = true
  entry.visible = false
  try {
    if (entry.instance && typeof entry.instance.dispose === 'function') entry.instance.dispose()
  } catch (error) {
    console.error('Dispose of ' + entry.key + ' failed', error)
  }
  for (const resource of entry.resources) resource.dispose()
  for (const off of entry.disposers) {
    try { off() } catch (e) { /* already gone */ }
  }
  entry.resources.clear()
  entry.eventHandlers.clear()
  entry.disposers = []
  entry.instance = null
}

function showEntryResources (entry) {
  for (const resource of entry.resources) resource.showOwner()
}

// ---------------------------------------------------------------------------
// Views
// ---------------------------------------------------------------------------
function viewDef (id) {
  return VIEWS.find((def) => def.id === id) || null
}

function pageHeader (entry, o) {
  const titleId = 'view-' + entry.key + '-title'
  const titleEl = h('h1', { id: titleId, class: 'smr-page-title', tabIndex: -1, text: o.title })
  const actionsEl = h('div', { class: 'smr-page-actions' }, ...(o.actions || []))
  const header = h('div', { class: 'smr-page-header' },
    h('div', { class: 'smr-page-heading' }, titleEl, o.description ? h('p', { class: 'smr-page-description text-body-secondary', text: o.description }) : null),
    actionsEl)
  const existing = entry.root.querySelector(':scope > .smr-page-header')
  if (existing) existing.replaceWith(header)
  else entry.root.prepend(header)
  return { titleEl, actionsEl }
}

function placeholder (entry, def) {
  pageHeader(entry, { title: def.title })
  entry.root.append(h('div', { class: 'card smr-card' },
    h('div', { class: 'card-body' }, emptyState({ icon: 'cone-striped', title: UNAVAILABLE_TEXT }))))
  entry.setState('ready')
  entry.instance = { show () {} }
}

/** One hidden <section> per view (called by the shell at start). */
export function mountViews (target) {
  container = target
  overlayContainer = document.getElementById('overlays')
  for (const def of VIEWS) {
    if (entries.has(def.id)) continue
    const section = h('section', {
      id: 'view-' + def.id,
      class: 'smr-view',
      hidden: true,
      aria: { labelledby: 'view-' + def.id + '-title', busy: 'true' },
      data: { view: def.id, state: 'loading' }
    })
    container.append(section)
    entries.set(def.id, makeEntry('view', def.id, section))
  }
  if (!liveUnsubscribers.length) {
    liveUnsubscribers = [
      onLiveEvents(dispatchEvents),
      onResync(resyncAll),
      store.subscribe('live', updatePolling)
    ]
  }
  if (!visibilityListening) {
    document.addEventListener('visibilitychange', onVisibility)
    visibilityListening = true
  }
  updatePolling(store.get('live'))
}

async function createViewInstance (entry, def) {
  if (!availableModules().has(def.module)) {
    placeholder(entry, def)
    return
  }
  let module
  try {
    module = await import(`../views/${def.module}.js`)
  } catch (error) {
    console.warn('Cannot load the view module ' + def.module, error)
    placeholder(entry, def)
    return
  }
  // Logout (disposeAll) while the module was loading: starting the view now
  // would send its first requests without a session.
  if (entry.disposed) return
  const ctx = baseContext(entry)
  ctx.header = (o) => pageHeader(entry, o)
  ctx.setNavBadge = (viewId, value, tone) => setNavBadge(viewId, value, tone)
  try {
    entry.instance = module.default(ctx)
  } catch (error) {
    console.error('The view ' + def.module + ' failed to start', error)
    entry.root.replaceChildren()
    placeholder(entry, def)
    entry.setState('error')
  }
}

/**
 * Focus the view's h1 after a navigation, unless the focus has moved since
 * it began (`before`): a lazily loaded view must not take it from a menu or
 * a dialog the user opened meanwhile. Left on the body or in the views (the
 * old view, now hidden) it still moves.
 */
function focusTitle (entry, before) {
  const active = document.activeElement
  const moved = active && active !== before && active !== document.body && !(container && container.contains(active))
  if (moved) return
  const title = entry.root.querySelector('h1')
  if (title) title.focus({ preventScroll: false })
}

/** Show the route's view (create it on first use), then sync the overlay. */
export async function showView (route) {
  const entry = entries.get(route.view)
  const def = viewDef(route.view)
  if (!entry || !def) return
  const token = ++showToken
  const changed = currentViewId !== route.view
  const focusBefore = document.activeElement
  if (changed) {
    for (const other of entries.values()) {
      if (other === entry || !other.visible) continue
      other.visible = false
      other.root.hidden = true
      try {
        if (other.instance && typeof other.instance.hide === 'function') other.instance.hide()
      } catch (error) {
        console.error('Hide of ' + other.key + ' failed', error)
      }
    }
    currentViewId = route.view
  }
  entry.root.hidden = false
  entry.visible = true
  setTitle(def.title)
  if (!entry.instance) {
    if (!entry.loading) entry.loading = createViewInstance(entry, def).finally(() => { entry.loading = null })
    await entry.loading
    if (token !== showToken || currentViewId !== route.view) return
  }
  try {
    if (entry.instance && typeof entry.instance.show === 'function') entry.instance.show(route)
  } catch (error) {
    console.error('Show of ' + entry.key + ' failed', error)
  }
  showEntryResources(entry)
  if (changed) focusTitle(entry, focusBefore)
  await syncOverlay(route)
}

/** #refreshBtn: reload every resource of the current view and overlay now. */
export async function refreshCurrent () {
  const targets = []
  const view = currentViewId && entries.get(currentViewId)
  if (view) targets.push(view)
  const overlay = openKind && overlays.get(openKind)
  if (overlay) targets.push(overlay)
  const loads = []
  for (const entry of targets) {
    for (const resource of entry.resources) loads.push(resource.load({ force: true }))
  }
  loads.push(refreshWorker())
  await Promise.allSettled(loads)
}

async function refreshWorker (background) {
  try {
    const worker = await api.get('api/worker', null, { quiet: true, background: Boolean(background) })
    store.set('worker', worker)
  } catch (error) { /* the pill keeps the last state */ }
}

function allEntries () {
  return [...entries.values(), ...overlays.values()]
}

/** Invalidate every resource of every created view and overlay (after a reconnect). */
export function resyncAll () {
  for (const entry of allEntries()) {
    for (const resource of entry.resources) resource.invalidate()
  }
  refreshWorker(true)
}

/**
 * The browser tab is visible again: reload what changed while it was hidden
 * (the invalidations then only marked the resources dirty). Not user
 * activity: the user may not be there.
 */
function onVisibility () {
  if (!documentVisible()) return
  for (const entry of allEntries()) {
    if (!entry.visible) continue
    for (const resource of entry.resources) resource.showOwner({ background: true })
  }
}

function dispatchEvents (events) {
  if (!events || !events.length) return
  for (const entry of allEntries()) {
    for (const resource of entry.resources) {
      if (resource.matches(events)) resource.invalidate()
    }
    if (!entry.visible || !documentVisible()) continue
    for (const fn of [...entry.eventHandlers]) {
      try {
        api.inBackground(() => fn(events))
      } catch (error) {
        console.error('Event handler of ' + entry.key + ' failed', error)
      }
    }
  }
}

function updatePolling (live) {
  const online = live === 'online'
  if (online || !entries.size) {
    clearInterval(pollTimer)
    pollTimer = null
    return
  }
  if (pollTimer) return
  pollTimer = setInterval(() => {
    if (!documentVisible()) return
    for (const entry of allEntries()) {
      if (!entry.visible) continue
      for (const resource of entry.resources) resource.invalidate()
    }
    refreshWorker(true)
  }, POLL_MS)
}

// ---------------------------------------------------------------------------
// Overlays (side drawers on <dialog>)
// ---------------------------------------------------------------------------
function buildDrawer (kind) {
  const titleId = 'overlay-' + kind + '-title'
  const title = h('h2', { id: titleId, class: 'smr-drawer-title', tabIndex: -1, text: OVERLAYS[kind].title })
  const closeBtn = h('button', { type: 'button', class: 'btn smr-icon-btn smr-drawer-close', aria: { label: 'Chiudi' }, title: 'Chiudi' }, icon('x-lg'))
  const body = h('div', { class: 'smr-drawer-body' })
  const footer = h('div', { class: 'smr-drawer-footer', hidden: true })
  const dialog = h('dialog', {
    id: 'overlay-' + kind,
    class: 'smr-drawer',
    aria: { labelledby: titleId },
    data: { overlay: kind, state: 'loading' }
  }, h('div', { class: 'smr-drawer-header' }, title, closeBtn), body, footer)
  closeBtn.addEventListener('click', () => closeOverlay())
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault()
    closeOverlay()
  })
  dialog.addEventListener('click', (event) => {
    if (event.target !== dialog) return
    const rect = dialog.getBoundingClientRect()
    const inside = event.clientX >= rect.left && event.clientX <= rect.right && event.clientY >= rect.top && event.clientY <= rect.bottom
    if (!inside) closeOverlay()
  })
  ;(overlayContainer || document.body).append(dialog)
  const drawer = {
    el: dialog,
    setTitle (value) {
      title.replaceChildren(value instanceof Node ? value : document.createTextNode(String(value ?? '')))
    },
    setBody (...nodes) { body.replaceChildren(...nodes.flat().filter(Boolean)) },
    setFooter (...buttons) {
      const list = buttons.flat().filter(Boolean)
      footer.replaceChildren(...list)
      footer.hidden = !list.length
    },
    setState (state) {
      dialog.dataset.state = state
      dialog.setAttribute('aria-busy', state === 'loading' ? 'true' : 'false')
    }
  }
  return drawer
}

async function createOverlayInstance (entry, kind) {
  const def = OVERLAYS[kind]
  const unavailable = () => {
    entry.drawer.setTitle(def.title)
    entry.drawer.setBody(emptyState({ icon: 'cone-striped', title: UNAVAILABLE_TEXT }))
    entry.instance = { open () { entry.setState('ready') }, close () {} }
  }
  if (!availableModules().has(def.module)) {
    unavailable()
    return
  }
  let module
  try {
    module = await import(`../views/${def.module}.js`)
  } catch (error) {
    console.warn('Cannot load the overlay module ' + def.module, error)
    unavailable()
    return
  }
  if (entry.disposed) return // see createViewInstance
  const ctx = baseContext(entry)
  ctx.drawer = entry.drawer
  ctx.close = () => closeOverlay()
  try {
    entry.instance = module.default(ctx)
  } catch (error) {
    console.error('The overlay ' + def.module + ' failed to start', error)
    unavailable()
    entry.setState('error')
  }
}

function overlayEntry (kind) {
  let entry = overlays.get(kind)
  if (entry) return entry
  const drawer = buildDrawer(kind)
  entry = makeEntry('overlay', kind, drawer.el)
  entry.drawer = drawer
  entry.openId = null
  entry.opener = null
  drawer.el.addEventListener('close', () => {
    const opener = entry.opener
    entry.opener = null
    // The 'close' event is queued after dialog.close(), which has already
    // returned the focus to the opener. Restore it only if it was lost (body)
    // or is still in the drawer: by now the user (or the next view) may have
    // moved it elsewhere, and taking it back would steal it.
    const active = document.activeElement
    const lost = !active || active === document.body || entry.drawer.el.contains(active)
    if (lost && opener && opener.isConnected && typeof opener.focus === 'function') opener.focus()
  })
  overlays.set(kind, entry)
  return entry
}

function hideOverlay (entry) {
  if (!entry || !entry.visible) return
  entry.visible = false
  entry.openId = null
  try {
    if (entry.instance && typeof entry.instance.close === 'function') entry.instance.close()
  } catch (error) {
    console.error('Close of overlay ' + entry.key + ' failed', error)
  }
  if (entry.drawer.el.open) entry.drawer.el.close()
}

/** Open, switch or close the drawer for the route's 'request' / 'chat' key. */
export async function syncOverlay (route) {
  const kind = route.query.has('request') ? 'request' : route.query.has('chat') ? 'chat' : null
  for (const [otherKind, entry] of overlays) {
    if (otherKind !== kind) hideOverlay(entry)
  }
  if (!kind) {
    openKind = null
    return
  }
  const id = route.query.get(kind) || ''
  if (!OVERLAY_ID[kind].test(id)) {
    closeOverlay()
    return
  }
  const entry = overlayEntry(kind)
  openKind = kind
  if (!entry.drawer.el.open) {
    entry.opener = document.activeElement
    entry.drawer.el.showModal()
  }
  entry.visible = true
  if (!entry.instance) {
    if (!entry.loading) entry.loading = createOverlayInstance(entry, kind).finally(() => { entry.loading = null })
    await entry.loading
    if (openKind !== kind || !entry.visible) return
  }
  if (entry.openId !== id) {
    entry.openId = id
    entry.primaryErrors.clear()
    entry.setState('loading')
    try {
      entry.instance.open(id, route)
    } catch (error) {
      console.error('Open of overlay ' + kind + ' failed', error)
      entry.setState('error')
    }
  }
  showEntryResources(entry)
  const heading = entry.drawer.el.querySelector('.smr-drawer-title')
  if (heading && !entry.drawer.el.contains(document.activeElement)) heading.focus()
}

/** Logout: dispose every view and overlay. */
export function disposeAll () {
  clearInterval(pollTimer)
  pollTimer = null
  document.removeEventListener('visibilitychange', onVisibility)
  visibilityListening = false
  for (const off of liveUnsubscribers) off()
  liveUnsubscribers = []
  for (const entry of overlays.values()) {
    hideOverlay(entry)
    disposeEntry(entry)
    entry.drawer.el.remove()
  }
  overlays.clear()
  for (const entry of entries.values()) {
    disposeEntry(entry)
    entry.root.remove()
  }
  entries.clear()
  currentViewId = null
  openKind = null
  showToken += 1
}

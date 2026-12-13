/*
 * The console shell: top bar (search, worker / live pills, refresh, theme,
 * privacy, user menu), the sidebar (a <dialog> drawer below lg), nav badges
 * and the banner area (#banners).
 */
import * as api from './api.js'
import { displayName, logout, showScreen } from './auth.js'
import { chooseDialog } from './dialog.js'
import { announce, h, icon, internalLink, refreshRelativeTimes } from './dom.js'
import { fmtAgo, fmtSeconds } from './format.js'
import { AUTH_METHOD, LIVE_STATE, WORKER_STATE } from './labels.js'
import { onEvents as onLiveEvents, onResync, startLive, stopLive } from './live.js'
import { bindMenu } from './menu.js'
import { currentRoute, href, navigate, openOverlay, startRouter, stopRouter } from './router.js'
import * as store from './state.js'
import { getPref, getPrivacy, setPref, setPrivacy } from './theme.js'
import { VIEWS, availableModules, disposeAll, mountViews, refreshCurrent, showView } from './views.js'

const LIVE_BANNER_DELAY_MS = 10000
const ACCESS_BADGE_EVENTS = new Set(['access_requested', 'access_decided', 'access_admin_changed'])
const ACCESS_BADGE_DELAY_MS = 1000
const SESSION_WARNING_MS = 10 * 60 * 1000
const TICK_MS = 15000

const $ = (id) => document.getElementById(id)
let running = false
let bound = false
let subscriptions = []
let timers = []
let liveBannerTimer = null
let accessBadgeTimer = null
const navBadges = new Map() // view id -> { value, tone }

// ---------------------------------------------------------------------------
// Banners
// ---------------------------------------------------------------------------
const BANNER_ICONS = { danger: 'exclamation-octagon', warning: 'exclamation-triangle', info: 'info-circle', secondary: 'pause-circle', success: 'check-circle' }

/** Show (or replace) the banner with this id; null removes it. */
export function setBanner (id, o) {
  const container = $('banners')
  if (!container) return
  const existing = document.getElementById(id)
  if (!o) {
    if (existing) existing.remove()
    return
  }
  const tone = o.tone || 'info'
  // No live role: a banner is announced once when it appears, not at every
  // refresh of its text (the worker age changes every 15 s).
  const banner = h('div', { id, class: ['smr-banner', 'tone-' + tone], data: { tone } },
    icon(BANNER_ICONS[tone] || 'info-circle', { class: 'smr-banner-icon' }),
    h('div', { class: 'smr-banner-text', text: o.text }),
    o.action ? h('div', { class: 'smr-banner-action' }, o.action) : null)
  if (existing) {
    if (existing.textContent === banner.textContent && existing.className === banner.className) return
    const announced = existing.dataset.tone === tone
    existing.replaceWith(banner)
    if (!announced) announce(o.text)
  } else {
    container.append(banner)
    announce(o.text)
  }
}

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------
function navLink (def, collapsed) {
  const badge = h('span', { class: 'smr-nav-badge', hidden: true, data: { 'badge-for': def.id } })
  const link = internalLink('#/' + def.path, [
    icon(def.icon, { class: 'smr-nav-icon' }),
    h('span', { class: 'smr-nav-label', text: def.title }),
    badge
  ], { class: 'smr-nav-link' })
  link.dataset.view = def.id
  if (collapsed) link.setAttribute('aria-label', def.title)
  link.title = def.title
  return link
}

function buildNav (target, collapsed) {
  const groups = []
  for (const def of VIEWS) {
    let group = groups.find((item) => item.name === def.group)
    if (!group) {
      group = { name: def.group, items: [] }
      groups.push(group)
    }
    group.items.push(def)
  }
  target.replaceChildren(...groups.map((group, index) => {
    const headingId = target.id + '-group-' + index
    return h('div', { class: 'smr-nav-group', role: 'group', aria: { labelledby: headingId } },
      h('p', { id: headingId, class: 'smr-nav-heading', text: group.name }),
      h('ul', { class: 'smr-nav-items' }, ...group.items.map((def) => h('li', null, navLink(def, collapsed)))))
  }))
}

function markActive (viewId) {
  for (const link of document.querySelectorAll('.smr-nav-link[data-view]')) {
    if (link.dataset.view === viewId) link.setAttribute('aria-current', 'page')
    else link.removeAttribute('aria-current')
  }
}

function renderBadges () {
  for (const node of document.querySelectorAll('[data-badge-for]')) {
    const badge = navBadges.get(node.dataset.badgeFor)
    const show = badge && badge.value !== null && badge.value !== undefined && Number(badge.value) > 0
    node.hidden = !show
    node.className = 'smr-nav-badge tone-' + ((badge && badge.tone) || 'secondary')
    node.textContent = show ? String(badge.value) : ''
    const link = node.closest('.smr-nav-link')
    if (link) {
      const def = VIEWS.find((item) => item.id === node.dataset.badgeFor)
      const label = def ? def.title + (show ? ' (' + badge.value + ')' : '') : null
      if (label && link.hasAttribute('aria-label')) link.setAttribute('aria-label', label)
    }
  }
}

/** The number next to a sidebar entry (hidden when null or 0). */
export function setNavBadge (viewId, value, tone = 'secondary') {
  navBadges.set(viewId, { value, tone })
  renderBadges()
}

function setSidebarCollapsed (collapsed) {
  const app = $('app')
  app.classList.toggle('smr-collapsed', collapsed)
  const btn = $('sidebarCollapse')
  btn.setAttribute('aria-pressed', collapsed ? 'true' : 'false')
  btn.querySelector('.smr-nav-label').textContent = collapsed ? 'Espandi il menu' : 'Comprimi il menu'
  btn.setAttribute('aria-label', collapsed ? 'Espandi il menu' : 'Comprimi il menu')
  btn.querySelector('i').className = 'bi bi-chevron-double-' + (collapsed ? 'right' : 'left')
  for (const link of $('navList').querySelectorAll('.smr-nav-link')) {
    if (collapsed) link.setAttribute('aria-label', link.title)
    else link.removeAttribute('aria-label')
  }
  renderBadges()
}

function openDrawer () {
  const drawer = $('navDrawer')
  if (drawer.open) return
  drawer.showModal()
  $('navToggle').setAttribute('aria-expanded', 'true')
  const current = drawer.querySelector('.smr-nav-link[aria-current="page"]') || drawer.querySelector('.smr-nav-link')
  if (current) current.focus()
}

let drawerNavigating = false

/** navigating: the focus goes to the new view, not back to #navToggle. */
function closeDrawer (navigating = false) {
  const drawer = $('navDrawer')
  if (!drawer.open) return
  drawerNavigating = navigating
  drawer.close()
}

// ---------------------------------------------------------------------------
// Pills and banners from the store
// ---------------------------------------------------------------------------
let lastWorkerState = null
let lastLiveState = null

function renderWorker (worker) {
  const pill = $('workerPill')
  const state = worker && Object.prototype.hasOwnProperty.call(WORKER_STATE, worker.state) ? worker.state : 'unknown'
  const meta = WORKER_STATE[state]
  if (worker && lastWorkerState !== null && lastWorkerState !== state) announce(meta.label)
  if (worker) lastWorkerState = state
  const last = worker && worker.heartbeat_at ? 'ultimo segnale ' + fmtAgo(worker.heartbeat_at) : 'nessun segnale'
  pill.className = 'smr-pill tone-' + meta.tone
  pill.dataset.state = state
  pill.title = last
  pill.replaceChildren(
    h('span', { class: 'smr-pill-dot', aria: { hidden: 'true' } }),
    icon(meta.icon),
    h('span', { class: 'smr-pill-text', text: meta.label }),
    h('span', { class: 'visually-hidden', text: ', ' + last }))
  if (!worker || state === 'online') {
    setBanner('banner-worker', null)
  } else if (state === 'unknown') {
    setBanner('banner-worker', { tone: 'warning', text: 'Nessun heartbeat del worker in questo database: controlla che bot e console usino lo stesso REQUESTS_DB.' })
  } else if (state === 'offline') {
    setBanner('banner-worker', {
      tone: 'danger',
      text: 'Il worker non risponde da ' + fmtSeconds(worker.age_seconds) + ' (limite ' + fmtSeconds(worker.stale_after_seconds) + '): le richieste non vengono elaborate.'
    })
  } else if (state === 'stopped') {
    setBanner('banner-worker', { tone: 'secondary', text: 'Il worker è fermo (' + last + ').' })
  }
  if (worker) {
    const busy = (Number(worker.queued) || 0) + (Number(worker.deferred) || 0) + (Array.isArray(worker.running) ? worker.running.length : 0)
    setNavBadge('queue', busy || null, 'primary')
  }
}

function renderLive (live) {
  const state = Object.prototype.hasOwnProperty.call(LIVE_STATE, live) ? live : 'connecting'
  const meta = LIVE_STATE[state]
  if (lastLiveState === 'online' && state === 'offline') announce(meta.label)
  lastLiveState = state
  const pill = $('livePill')
  pill.className = 'smr-pill tone-' + meta.tone
  pill.dataset.state = state
  pill.title = meta.title
  pill.replaceChildren(
    h('span', { class: 'smr-pill-dot', aria: { hidden: 'true' } }),
    icon(meta.icon),
    h('span', { class: 'smr-pill-text', text: meta.label }))
  if (state === 'online') {
    clearTimeout(liveBannerTimer)
    liveBannerTimer = null
    setBanner('banner-live', null)
  } else if (!liveBannerTimer && running) {
    liveBannerTimer = setTimeout(() => {
      liveBannerTimer = null
      if (running && store.get('live') !== 'online') {
        setBanner('banner-live', { tone: 'info', text: 'Aggiornamenti in tempo reale non disponibili: i dati si aggiornano ogni 15 secondi.' })
      }
    }, LIVE_BANNER_DELAY_MS)
  }
}

function renderConfig (cfg) {
  const warnings = cfg && Array.isArray(cfg.warnings) ? cfg.warnings.length : 0
  setNavBadge('system', warnings || null, 'warning')
  if (!warnings) {
    setBanner('banner-config', null)
    return
  }
  setBanner('banner-config', {
    tone: 'warning',
    text: warnings === 1 ? '1 avviso di configurazione.' : warnings + ' avvisi di configurazione.',
    action: internalLink(href('system'), 'Vedi Sistema', { class: 'btn btn-sm btn-outline-secondary' })
  })
}

// The server writes last_seen_at at most once a minute (GUI_SESSION_TOUCH_SECONDS).
const SESSION_TOUCH_MS = 60 * 1000

/**
 * When the session ends (ms, this clock), or null. The idle deadline that
 * api/me reported is moved by every later request of this tab, so it is
 * computed again from this tab's last API answer (minus the touch interval),
 * never by polling api/me; expires_at caps it.
 */
function sessionDeadline (me) {
  const session = me && me.session
  if (!session) return null
  const { at, skewMs } = api.activity()
  const local = (value) => (value ? Date.parse(value) - skewMs : NaN)
  const limits = []
  const hard = local(session.expires_at)
  if (Number.isFinite(hard)) limits.push(hard)
  const idle = Number(session.idle_timeout_seconds)
  const idleLimits = [local(session.idle_expires_at)]
  if (idle > 0 && at) idleLimits.push(at + idle * 1000 - SESSION_TOUCH_MS)
  const idleLimit = Math.max(...idleLimits.filter((value) => Number.isFinite(value)))
  if (Number.isFinite(idleLimit)) limits.push(idleLimit)
  return limits.length ? Math.min(...limits) : null
}

function renderSession () {
  const me = store.get('me')
  const deadline = sessionDeadline(me)
  const info = $('sessionInfo')
  if (deadline === null) {
    info.hidden = true
    setBanner('banner-session', null)
    return
  }
  const iso = new Date(deadline).toISOString()
  info.hidden = false
  info.textContent = 'La sessione scade ' + fmtAgo(iso)
  if (deadline - Date.now() < SESSION_WARNING_MS) {
    const again = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', text: 'Accedi di nuovo' })
    again.addEventListener('click', () => { logout() })
    setBanner('banner-session', { tone: 'warning', text: 'La sessione scade ' + fmtAgo(iso) + '.', action: again })
  } else {
    setBanner('banner-session', null)
  }
}

function renderUpdate (available) {
  if (!available) {
    setBanner('banner-update', null)
    return
  }
  const reload = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', text: 'Ricarica' })
  reload.addEventListener('click', () => location.reload())
  setBanner('banner-update', { tone: 'info', text: 'È disponibile una versione aggiornata della console.', action: reload })
}

function renderUser (me) {
  const name = displayName(me && me.user) || 'Amministratore'
  $('userName').textContent = name
  $('userMenuName').textContent = name
  $('userMenuBtn').setAttribute('aria-label', 'Utente: ' + name)
  const method = me && me.auth
  $('userAuth').textContent = method === 'oauth'
    ? 'Accesso con OAuth'
    : method === 'token' ? 'Accesso con token' : 'Accesso con ' + (AUTH_METHOD[method] || 'token')
  renderSession()
}

// ---------------------------------------------------------------------------
// Global search
// ---------------------------------------------------------------------------
/** Does GET path answer (true), say 404 (false), or fail (null)? */
async function found (path) {
  try {
    await api.get(path, null, { quiet: true })
    return true
  } catch (error) {
    return error && error.status === 404 ? false : null
  }
}

/**
 * A bare positive number: a request id or a private chat id (a Telegram
 * user id). The request opens when only it exists, the chat when only the
 * chat does; both: a small chooser; neither: the requests search.
 */
async function searchNumber (id) {
  const [request, chat] = await Promise.all([found('api/requests/' + id), found('api/chats/' + id)])
  if (request === null && chat === null) {
    openOverlay('request', id) // the API is down: the drawer shows the error
    return
  }
  if (request && chat) {
    const choice = await chooseDialog({
      title: 'Cosa vuoi aprire?',
      message: id + " è sia l'ID di una richiesta sia quello di una chat.",
      choices: [
        { value: 'request', label: 'Richiesta #' + id, tone: 'primary' },
        { value: 'chat', label: 'Chat ' + id, tone: 'outline-primary' }
      ]
    })
    if (choice) openOverlay(choice, id)
    return
  }
  if (request) openOverlay('request', id)
  else if (chat) openOverlay('chat', id)
  else navigate('requests', { q: id })
}

/**
 * The global search: "#id" opens a request, "chat:<id>" or a negative id a
 * chat, a bare number whichever of the two exists (searchNumber), anything
 * else searches the requests.
 */
function search (text) {
  const value = String(text || '').trim()
  if (!value) return
  let match = /^#(\d{1,18})$/.exec(value)
  if (match) {
    openOverlay('request', match[1])
    return
  }
  match = /^chat:\s*(-?\d{1,19})$/i.exec(value) || /^(-\d{5,19})$/.exec(value)
  if (match) {
    openOverlay('chat', match[1])
    return
  }
  match = /^(\d{1,18})$/.exec(value)
  if (match) {
    searchNumber(match[1])
    return
  }
  navigate('requests', { q: value })
}

function bindSearch (form, input) {
  form.addEventListener('submit', (event) => {
    event.preventDefault()
    const value = input.value
    closeDrawer(true)
    search(value)
    input.value = ''
  })
}

// ---------------------------------------------------------------------------
// Start / stop
// ---------------------------------------------------------------------------
function bindOnce () {
  if (bound) return
  bound = true
  const refresh = $('refreshBtn')
  refresh.addEventListener('click', async () => {
    if (refresh.classList.contains('smr-spinning')) return
    refresh.classList.add('smr-spinning')
    refresh.setAttribute('aria-busy', 'true')
    try {
      await refreshCurrent()
    } finally {
      refresh.classList.remove('smr-spinning')
      refresh.removeAttribute('aria-busy')
    }
  })
  $('logoutBtn').addEventListener('click', () => { logout() })
  $('privacyToggle').addEventListener('click', () => setPrivacy(!getPrivacy()))
  bindMenu($('userMenuBtn'), $('userMenu'))
  $('navToggle').addEventListener('click', openDrawer)
  $('navDrawerClose').addEventListener('click', closeDrawer)
  const drawer = $('navDrawer')
  drawer.addEventListener('close', () => {
    $('navToggle').setAttribute('aria-expanded', 'false')
    if (!drawerNavigating) $('navToggle').focus()
    drawerNavigating = false
  })
  drawer.addEventListener('click', (event) => {
    if (event.target === drawer) closeDrawer() // the backdrop
    else if (event.target instanceof Element && event.target.closest('.smr-nav-link')) closeDrawer(true)
  })
  $('sidebarCollapse').addEventListener('click', () => {
    const collapsed = !$('app').classList.contains('smr-collapsed')
    setPref('sidebar', collapsed ? 'collapsed' : 'expanded')
    setSidebarCollapsed(collapsed)
  })
  bindSearch($('globalSearch'), $('globalSearchInput'))
  bindSearch($('drawerSearch'), $('drawerSearchInput'))
  document.addEventListener('keydown', (event) => {
    if (!running || event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return
    const target = event.target
    if (target instanceof Element && target.closest('input, textarea, select, [contenteditable], dialog')) return
    const input = $('globalSearchInput')
    if (input.offsetParent === null) return
    event.preventDefault()
    input.focus()
  })
}

function onRoute (route) {
  markActive(route.view)
  closeDrawer(true)
  showView(route)
}

async function loadRuntimeConfig () {
  try {
    store.set('runtimeConfig', await api.get('api/config', null, { quiet: true }))
  } catch (error) { /* the Sistema view shows the error */ }
}

/**
 * The bot-access requests waiting for a decision, next to "Autorizzazioni"
 * also while that view is not open (when it is, its own reloads set the
 * badge). Reloaded on the access events, after a reconnection and, without
 * live updates, at every tick.
 */
async function loadAccessBadge (background) {
  if (!running || currentRoute().view === 'authorization' || !availableModules().has('authorization')) return
  try {
    const data = await api.get('api/access', null, { quiet: true, background: Boolean(background) })
    if (running) setNavBadge('authorization', Number(data && data.counts && data.counts.pending) || null, 'warning')
  } catch (error) { /* the view shows the error */ }
}

function reloadAccessBadgeSoon () {
  if (accessBadgeTimer) return
  accessBadgeTimer = setTimeout(() => {
    accessBadgeTimer = null
    loadAccessBadge(true)
  }, ACCESS_BADGE_DELAY_MS)
}

async function loadWorker () {
  try {
    store.set('worker', await api.get('api/worker', null, { quiet: true }))
  } catch (error) { /* the WebSocket brings it later */ }
}

/** Build and start the console for an administrator (me = api/me). */
export async function startShell (me) {
  api.openSession()
  store.set('me', me)
  showScreen('app')
  renderUser(me)
  if (running) return
  running = true
  bindOnce()
  const collapsed = getPref('sidebar', 'expanded') === 'collapsed'
  buildNav($('navList'), collapsed)
  buildNav($('drawerNavList'), false)
  setSidebarCollapsed(collapsed)
  mountViews($('views'))
  subscriptions = [
    store.subscribe('worker', renderWorker),
    store.subscribe('live', renderLive),
    store.subscribe('runtimeConfig', renderConfig),
    store.subscribe('updateAvailable', renderUpdate),
    store.subscribe('me', (value) => { if (value && value.is_admin) renderUser(value) }),
    onLiveEvents((events) => { if (events.some((event) => ACCESS_BADGE_EVENTS.has(event.type))) reloadAccessBadgeSoon() }),
    onResync(reloadAccessBadgeSoon)
  ]
  renderLive(store.get('live') || 'connecting')
  timers = [
    setInterval(() => {
      if (document.visibilityState === 'hidden') return
      refreshRelativeTimes()
      const worker = store.get('worker')
      if (worker) renderWorker(worker)
      renderSession()
      if (store.get('live') !== 'online') reloadAccessBadgeSoon()
    }, TICK_MS)
  ]
  startRouter(onRoute)
  startLive()
  await Promise.all([loadWorker(), loadRuntimeConfig(), loadAccessBadge(false)])
}

/** Logout or 401: close the socket, the overlays and the dialogs; dispose the views. */
export function stopShell () {
  api.closeSession() // no request of the old session after this point
  if (!running) return
  running = false
  stopRouter()
  stopLive()
  for (const off of subscriptions) off()
  subscriptions = []
  for (const timer of timers) clearInterval(timer)
  timers = []
  clearTimeout(liveBannerTimer)
  liveBannerTimer = null
  clearTimeout(accessBadgeTimer)
  accessBadgeTimer = null
  closeDrawer()
  for (const dialog of document.querySelectorAll('dialog.smr-dialog')) {
    dialog.dispatchEvent(new Event('cancel', { cancelable: true }))
    if (dialog.isConnected) dialog.remove()
  }
  disposeAll()
  navBadges.clear()
  lastWorkerState = null
  lastLiveState = null
  for (const [id, text] of [['workerPill', 'Worker…'], ['livePill', 'Connessione…']]) {
    const pill = $(id)
    pill.className = 'smr-pill tone-secondary'
    delete pill.dataset.state
    pill.replaceChildren(h('span', { class: 'smr-pill-dot', aria: { hidden: 'true' } }), h('span', { class: 'smr-pill-text', text }))
  }
  $('banners').replaceChildren()
  $('app').hidden = true
  store.reset(['publicConfig', 'me'])
}

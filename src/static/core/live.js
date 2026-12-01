/*
 * Live updates: one WebSocket (ws/updates) carrying event-log batches and
 * worker summaries.
 *
 * - hello: stored; a different asset_version sets the store key
 *   'updateAvailable'; every hello after the first one (a reconnect) emits a
 *   resync, since events may have been missed while disconnected;
 * - events: emitted to onEvents listeners; worker: stored ('worker');
 * - ping and unknown kinds are ignored.
 * Reconnects back off (1 s .. 30 s, with jitter). Close code 1008 (not
 * authorized any more) re-checks the session first; when the page becomes
 * visible again without a socket the session is re-checked, then it connects.
 */
import { recheck } from './auth.js'
import * as store from './state.js'

const eventListeners = new Set()
const resyncListeners = new Set()
const CLOSE_POLICY = 1008

let socket = null
let wanted = false
let attempts = 0
let timer = null
let hellos = 0
let visibilityBound = false

function setLive (value) {
  if (store.get('live') !== value) store.set('live', value)
}

function emit (listeners, value) {
  for (const fn of [...listeners]) {
    try {
      fn(value)
    } catch (error) {
      console.error('Live listener failed', error)
    }
  }
}

function socketUrl () {
  const url = new URL('ws/updates', location.href)
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  url.hash = ''
  url.search = ''
  return url.href
}

function handleMessage (text) {
  let message
  try {
    message = JSON.parse(text)
  } catch (e) {
    return
  }
  if (!message || typeof message !== 'object') return
  switch (message.kind) {
    case 'hello': {
      store.set('hello', message)
      const mine = document.documentElement.dataset.assetVersion
      if (message.asset_version && mine && message.asset_version !== mine) store.set('updateAvailable', true)
      hellos += 1
      if (hellos > 1) emit(resyncListeners, undefined)
      break
    }
    case 'events':
      if (Array.isArray(message.events) && message.events.length) emit(eventListeners, message.events)
      break
    case 'worker':
      if (message.worker && typeof message.worker === 'object') store.set('worker', message.worker)
      break
    default:
      break // 'ping' and kinds added by newer servers
  }
}

function connect () {
  if (!wanted || socket) return
  clearTimeout(timer)
  timer = null
  setLive('connecting')
  let ws
  try {
    ws = new WebSocket(socketUrl())
  } catch (e) {
    scheduleReconnect()
    return
  }
  socket = ws
  ws.addEventListener('open', () => {
    if (socket !== ws) return
    attempts = 0
    setLive('online')
  })
  ws.addEventListener('message', (event) => {
    if (socket === ws) handleMessage(event.data)
  })
  ws.addEventListener('close', (event) => {
    if (socket !== ws) return
    socket = null
    setLive('offline')
    if (!wanted) return
    if (event.code === CLOSE_POLICY) {
      recheck({ background: true }).then((result) => {
        if (result === 'admin' && wanted) scheduleReconnect()
      })
      return
    }
    scheduleReconnect()
  })
}

function scheduleReconnect () {
  const base = Math.min(30000, 1000 * Math.pow(2, Math.min(attempts, 5)))
  const delay = base / 2 + Math.random() * (base / 2)
  attempts += 1
  clearTimeout(timer)
  timer = setTimeout(async () => {
    timer = null
    if (!wanted || socket) return
    // A refused handshake looks like a network error: check the session first.
    const result = await recheck({ background: true })
    if (result === 'admin' && wanted) connect()
  }, delay)
}

function onVisibility () {
  if (document.visibilityState !== 'visible' || !wanted || socket) return
  clearTimeout(timer)
  timer = null
  recheck({ background: true }).then((result) => {
    if (result === 'admin' && wanted) connect()
  })
}

export function startLive () {
  wanted = true
  hellos = 0
  attempts = 0
  if (!visibilityBound) {
    visibilityBound = true
    document.addEventListener('visibilitychange', onVisibility)
  }
  connect()
}

export function stopLive () {
  wanted = false
  clearTimeout(timer)
  timer = null
  const ws = socket
  socket = null
  if (ws) {
    try {
      ws.close(1000)
    } catch (e) { /* already closing */ }
  }
  setLive('offline')
}

/** fn(events) for every event batch; returns the unsubscribe function. */
export function onEvents (fn) {
  eventListeners.add(fn)
  return () => eventListeners.delete(fn)
}

/** fn(worker) for every worker summary (the store key 'worker'). */
export function onWorker (fn) {
  return store.subscribe('worker', (worker) => {
    if (worker) fn(worker)
  })
}

/** fn() after a reconnect (events may have been missed). */
export function onResync (fn) {
  resyncListeners.add(fn)
  return () => resyncListeners.delete(fn)
}

export function liveState () {
  return store.get('live') || 'connecting'
}

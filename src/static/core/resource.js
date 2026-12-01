/*
 * A piece of server data with its loading rules:
 * - one load in flight; a load() during a load runs once more afterwards;
 * - stale responses are dropped (sequence guard);
 * - invalidate() coalesces bursts (coalesceMs) and respects minIntervalMs
 *   (a number or a function returning one, read at each load);
 * - while the owner (view / overlay) is hidden, invalidate() only marks it
 *   dirty: core/views.js reloads it when the owner is shown again;
 * - 401/403 errors never reach onError (core/auth.js handles them).
 *
 * Views create resources through ctx.resource(loader, opts), which wires
 * reloadOn (live events), visibility, polling, resync and disposal.
 *
 * Background loads: a load the resource starts by itself (invalidate(), the
 * minIntervalMs wait), one asked with load({ background: true }) or inside
 * api.inBackground() is not user activity. Its signal is marked
 * (api.markBackground), so the loader's requests made with it carry the
 * background header; one user load() in the same cycle makes it a user load.
 */
import { inBackgroundNow, markBackground } from './api.js'

let sequence = 0

function isAbort (error) {
  return error && (error.name === 'AbortError' || error.name === 'TimeoutError') && !('status' in error)
}

/**
 * opts: name, primary, coalesceMs (400), minIntervalMs (0), reloadOn
 * (event types or a predicate), onData, onError, onLoading. `owner` is set by
 * core/views.js ({ isVisible(), onPrimary(resource, ok) }).
 */
export function createResource (loader, opts) {
  const o = opts || {}
  const coalesceMs = o.coalesceMs ?? 400
  const minInterval = () => {
    const value = typeof o.minIntervalMs === 'function' ? o.minIntervalMs() : o.minIntervalMs
    return Number(value) || 0
  }
  let data
  let error = null
  let loading = false
  let loaded = false
  let dirty = false
  let disposed = false
  let rerun = false
  let current = null // promise of the running cycle
  let timer = null
  let lastStart = 0
  let seq = 0
  let controller = null
  let userAsked = false // a load() of the user is pending (not background)
  const id = ++sequence

  function setLoading (value) {
    loading = value
    if (o.onLoading) {
      try {
        o.onLoading(value)
      } catch (e) {
        console.error('Resource ' + (o.name || id) + ': onLoading failed', e)
      }
    }
  }

  async function runOnce () {
    const mine = ++seq
    controller = new AbortController()
    if (!userAsked) markBackground(controller.signal)
    userAsked = false
    lastStart = Date.now()
    try {
      const result = await loader(controller.signal)
      if (mine !== seq || disposed) return
      data = result
      error = null
      loaded = true
      dirty = false
      if (o.onData) o.onData(result)
      if (o.owner && o.primary) o.owner.onPrimary(resource, true)
    } catch (err) {
      if (mine !== seq || disposed || isAbort(err)) return
      error = err
      dirty = false
      const status = err && err.status
      if (status === 401 || status === 403) return
      if (!err || err.name !== 'ApiError') console.warn('Resource ' + (o.name || id) + ' failed', err)
      if (o.onError) o.onError(err)
      if (o.owner && o.primary) o.owner.onPrimary(resource, false)
    }
  }

  function cycle () {
    setLoading(true)
    current = (async () => {
      try {
        do {
          rerun = false
          await runOnce()
        } while (rerun && !disposed)
      } finally {
        current = null
        if (!disposed) setLoading(false)
      }
      return data
    })()
    return current
  }

  const resource = {
    get data () { return data },
    get error () { return error },
    get loading () { return loading },
    get loaded () { return loaded },
    get dirty () { return dirty },
    get name () { return o.name || null },
    get primary () { return Boolean(o.primary) },

    /**
     * Load now (force skips minIntervalMs; background: not user activity);
     * resolves with the data.
     */
    load (loadOpts) {
      if (disposed) return Promise.resolve(undefined)
      const force = Boolean(loadOpts && loadOpts.force)
      if (!(loadOpts && loadOpts.background) && !inBackgroundNow()) userAsked = true
      clearTimeout(timer)
      timer = null
      if (current) {
        rerun = true
        return current
      }
      const wait = minInterval() - (Date.now() - lastStart)
      if (!force && lastStart && wait > 0) {
        timer = setTimeout(() => { timer = null; resource.load({ force: true, background: true }) }, wait)
        return Promise.resolve(data)
      }
      return cycle()
    },

    /** Data changed on the server: reload soon (or mark dirty while hidden). */
    invalidate () {
      if (disposed) return
      if (o.owner && !o.owner.isVisible()) {
        dirty = true
        return
      }
      if (timer) return
      timer = setTimeout(() => { timer = null; resource.load({ background: true }) }, coalesceMs)
    },

    /**
     * Called by core/views.js when the owner is shown (by the user, or with
     * { background: true } when the browser tab becomes visible again).
     */
    showOwner (showOpts) {
      if (disposed) return
      if ((dirty || !loaded) && !current && !timer) resource.load(showOpts)
    },

    /** Does this event batch concern the resource (reloadOn)? */
    matches (events) {
      const rule = o.reloadOn
      if (!rule || !events || !events.length) return false
      if (typeof rule === 'function') return events.some((event) => { try { return Boolean(rule(event)) } catch (e) { return false } })
      return events.some((event) => rule.includes(event.type))
    },

    dispose () {
      disposed = true
      clearTimeout(timer)
      timer = null
      seq += 1
      if (controller) controller.abort()
    }
  }
  return resource
}

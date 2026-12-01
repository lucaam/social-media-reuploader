/*
 * A tiny store shared by the core modules and the views.
 *
 * Keys: me (api/me), publicConfig (/config), worker (worker summary), live
 * ('connecting' | 'online' | 'offline'), runtimeConfig (api/config, loaded
 * once by the shell; views may reload it), updateAvailable (boolean: the
 * server runs newer console files).
 */
const values = new Map()
const listeners = new Map()

export function get (key) {
  return values.get(key)
}

export function set (key, value) {
  const previous = values.get(key)
  values.set(key, value)
  for (const fn of [...(listeners.get(key) || [])]) {
    try {
      fn(value, previous)
    } catch (error) {
      console.error('State listener for ' + key + ' failed', error)
    }
  }
}

export function update (key, fn) {
  set(key, fn(values.get(key)))
}

/** Calls fn(value, previous) on every set(key); returns the unsubscribe function. */
export function subscribe (key, fn) {
  if (!listeners.has(key)) listeners.set(key, new Set())
  listeners.get(key).add(fn)
  return () => {
    const set = listeners.get(key)
    if (set) set.delete(fn)
  }
}

/** Forget every value except the given keys (logout). Listeners stay. */
export function reset (keep = []) {
  for (const key of [...values.keys()]) {
    if (!keep.includes(key)) values.delete(key)
  }
}

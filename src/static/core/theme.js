/*
 * Theme (light / dark / auto), privacy mode and local preferences.
 *
 * static/theme.js applies the saved theme before the first paint; this
 * module wires the theme menus ([data-theme-value] items), follows the OS
 * setting in auto mode, syncs other tabs (storage event) and lets charts
 * rebuild on changes (onThemeChange).
 */
import { bindMenu } from './menu.js'

const THEME_KEY = 'smr-theme'
const PRIVACY_KEY = 'smr-privacy'
const PREF_PREFIX = 'smr-pref:'
const ICONS = { light: 'sun', dark: 'moon-stars', auto: 'circle-half' }
const listeners = new Set()
let media = null
let lastEffective = null
let lastPref = null
let initialized = false

function storageGet (key) {
  try {
    return window.localStorage.getItem(key)
  } catch (e) {
    return null
  }
}

function storageSet (key, value) {
  try {
    if (value === null) window.localStorage.removeItem(key)
    else window.localStorage.setItem(key, value)
  } catch (e) { /* storage disabled: the setting lasts for this page only */ }
}

function systemDark () {
  return Boolean(media ? media.matches : window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches)
}

export function getPreference () {
  const value = storageGet(THEME_KEY)
  return value === 'light' || value === 'dark' ? value : 'auto'
}

export function effectiveTheme () {
  const pref = getPreference()
  if (pref === 'auto') return systemDark() ? 'dark' : 'light'
  return pref
}

function renderControls (pref) {
  for (const item of document.querySelectorAll('[data-theme-value]')) {
    item.setAttribute('aria-checked', item.dataset.themeValue === pref ? 'true' : 'false')
  }
  for (const iconEl of document.querySelectorAll('[data-theme-icon]')) {
    iconEl.className = 'bi bi-' + ICONS[pref]
  }
}

function apply () {
  const pref = getPreference()
  const effective = effectiveTheme()
  const root = document.documentElement
  root.setAttribute('data-bs-theme', effective)
  root.setAttribute('data-theme-pref', pref)
  renderControls(pref)
  if (effective !== lastEffective || pref !== lastPref) {
    const changed = lastEffective !== null
    lastEffective = effective
    lastPref = pref
    if (changed) {
      for (const fn of [...listeners]) {
        try {
          fn(effective, pref)
        } catch (error) {
          console.error('Theme listener failed', error)
        }
      }
    }
  }
}

/** Persist the preference ('auto' removes the key), apply it and notify. */
export function setPreference (pref) {
  const value = pref === 'light' || pref === 'dark' ? pref : 'auto'
  storageSet(THEME_KEY, value === 'auto' ? null : value)
  apply()
}

/** fn(effective, pref) after every change; returns the unsubscribe function. */
export function onThemeChange (fn) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

/** Trimmed computed value of a CSS custom property on <html>. */
export function cssVar (name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

export function getPrivacy () {
  return document.documentElement.getAttribute('data-privacy') === 'on'
}

function renderPrivacy (on) {
  if (on) document.documentElement.setAttribute('data-privacy', 'on')
  else document.documentElement.removeAttribute('data-privacy')
  for (const toggle of document.querySelectorAll('[data-privacy-toggle], #privacyToggle')) {
    toggle.setAttribute('aria-pressed', on ? 'true' : 'false')
  }
  document.dispatchEvent(new CustomEvent('smr-privacy', { detail: { on } }))
}

/** Privacy mode: blurs .smr-pii (stored in localStorage 'smr-privacy'). */
export function setPrivacy (on) {
  storageSet(PRIVACY_KEY, on ? 'on' : 'off')
  renderPrivacy(Boolean(on))
}

/** A console preference (localStorage 'smr-pref:<name>'). */
export function getPref (name, fallback) {
  const value = storageGet(PREF_PREFIX + name)
  return value === null ? fallback : value
}

export function setPref (name, value) {
  storageSet(PREF_PREFIX + name, value === null || value === undefined ? null : String(value))
}

/** Bind the theme menus ([data-theme-menu-button] + [data-theme-value]
 * items), the OS listener and the cross-tab sync. */
export function initTheme () {
  if (initialized) return
  initialized = true
  if (window.matchMedia) {
    media = window.matchMedia('(prefers-color-scheme: dark)')
    media.addEventListener('change', () => {
      if (getPreference() === 'auto') apply()
    })
  }
  window.addEventListener('storage', (event) => {
    if (event.key === THEME_KEY || event.key === null) apply()
    if (event.key === PRIVACY_KEY || event.key === null) renderPrivacy(storageGet(PRIVACY_KEY) === 'on')
  })
  document.addEventListener('click', (event) => {
    const item = event.target instanceof Element ? event.target.closest('[data-theme-value]') : null
    if (item) setPreference(item.dataset.themeValue)
  })
  // the theme menus of the top bar and of the login screen
  for (const button of document.querySelectorAll('[data-theme-menu-button]')) {
    const panel = document.getElementById(button.getAttribute('aria-controls'))
    if (panel) bindMenu(button, panel)
  }
  apply()
  renderPrivacy(getPrivacy())
}

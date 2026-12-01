/*
 * Formatting for the Italian UI (dates in the browser's local time zone).
 * Every function accepts null/undefined and returns '—' for them.
 */
import { SETTINGS } from './labels.js'

const DASH = '—'
const MINUS = '−'
const dateFmt = new Intl.DateTimeFormat('it-IT', { dateStyle: 'short', timeStyle: 'medium' })
const timeFmt = new Intl.DateTimeFormat('it-IT', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
const dayFmt = new Intl.DateTimeFormat('it-IT', { weekday: 'long', day: 'numeric', month: 'long' })
const dayYearFmt = new Intl.DateTimeFormat('it-IT', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })
const relFmt = new Intl.RelativeTimeFormat('it', { numeric: 'auto' })
const numFmt = new Intl.NumberFormat('it-IT')

function isNil (value) {
  return value === null || value === undefined || value === ''
}

/** Date of an ISO string (or Date / epoch ms), or null when invalid. */
export function parseDate (iso) {
  if (isNil(iso)) return null
  const d = iso instanceof Date ? iso : new Date(iso)
  return Number.isNaN(d.getTime()) ? null : d
}

/** '01/12/26, 10:00:00' */
export function fmtDate (iso) {
  const d = parseDate(iso)
  return d ? dateFmt.format(d) : DASH
}

/** 'HH:mm:ss' */
export function fmtTime (iso) {
  const d = parseDate(iso)
  return d ? timeFmt.format(d) : DASH
}

function startOfDay (d) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate())
}

/** 'Oggi', 'Ieri' or 'lunedì 30 novembre' (with the year when not this year). */
export function fmtDay (iso) {
  const d = parseDate(iso)
  if (!d) return DASH
  const today = startOfDay(new Date())
  const day = startOfDay(d)
  const diff = Math.round((today - day) / 86400000)
  if (diff === 0) return 'Oggi'
  if (diff === 1) return 'Ieri'
  return (d.getFullYear() === today.getFullYear() ? dayFmt : dayYearFmt).format(d)
}

/** 'tra 5 minuti', '3 ore fa', ... */
export function fmtAgo (iso) {
  const d = parseDate(iso)
  if (!d) return DASH
  const seconds = Math.round((d.getTime() - Date.now()) / 1000)
  const abs = Math.abs(seconds)
  if (abs < 45) return relFmt.format(seconds, 'second')
  if (abs < 45 * 60) return relFmt.format(Math.round(seconds / 60), 'minute')
  if (abs < 22 * 3600) return relFmt.format(Math.round(seconds / 3600), 'hour')
  return relFmt.format(Math.round(seconds / 86400), 'day')
}

export function fmtNumber (n) {
  if (isNil(n) || !Number.isFinite(Number(n))) return DASH
  return numFmt.format(Number(n))
}

/** 0.123 -> '12,3 %' */
export function fmtPercent (ratio, digits = 1) {
  if (isNil(ratio) || !Number.isFinite(Number(ratio))) return DASH
  const value = Number(ratio) * 100
  return value.toLocaleString('it-IT', { maximumFractionDigits: digits }).replace('-', MINUS) + ' %'
}

/**
 * Change against the previous period: { text: '+12 %', direction } with
 * direction 'up' | 'down' | 'flat'; null when a value is missing.
 */
export function fmtDelta (current, previous) {
  if (isNil(current) || isNil(previous)) return null
  const c = Number(current)
  const p = Number(previous)
  if (!Number.isFinite(c) || !Number.isFinite(p)) return null
  if (p === 0) {
    if (c === 0) return { text: '0 %', direction: 'flat' }
    return { text: 'nuovo', direction: c > 0 ? 'up' : 'down' }
  }
  const pct = Math.round(((c - p) / Math.abs(p)) * 100)
  if (pct === 0) return { text: '0 %', direction: 'flat' }
  const abs = Math.abs(pct).toLocaleString('it-IT')
  return pct > 0 ? { text: '+' + abs + ' %', direction: 'up' } : { text: MINUS + abs + ' %', direction: 'down' }
}

/** 1536 -> '1,5 KiB' */
export function fmtBytes (n) {
  if (isNil(n) || !Number.isFinite(Number(n))) return DASH
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let value = Number(n)
  let unit = 0
  while (Math.abs(value) >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  const digits = unit === 0 || Math.abs(value) >= 100 ? 0 : 1
  return value.toLocaleString('it-IT', { maximumFractionDigits: digits }) + ' ' + units[unit]
}

/** A duration: '4,2 s', '3 min 5 s', '2 h 10 min', '3 giorni'. */
export function fmtSeconds (seconds) {
  if (isNil(seconds) || !Number.isFinite(Number(seconds))) return DASH
  const s = Number(seconds)
  if (s < 60) return s.toLocaleString('it-IT', { maximumFractionDigits: s < 10 ? 1 : 0 }) + ' s'
  const minutes = Math.floor(s / 60)
  if (minutes < 60) return minutes + ' min ' + Math.round(s % 60) + ' s'
  const hours = Math.floor(minutes / 60)
  if (hours < 48) return hours + ' h ' + (minutes % 60) + ' min'
  return Math.round(hours / 24) + ' giorni'
}

/** A configured window: 5400 -> '90 minuti', 3600 -> '1 ora', 86400 -> '1 giorno'. */
export function fmtWindow (seconds) {
  if (isNil(seconds) || !Number.isFinite(Number(seconds))) return DASH
  const s = Number(seconds)
  const units = [[86400, 'giorno', 'giorni'], [3600, 'ora', 'ore'], [60, 'minuto', 'minuti'], [1, 'secondo', 'secondi']]
  for (const [size, one, many] of units) {
    if (s >= size && s % size === 0) {
      const n = s / size
      return n + ' ' + (n === 1 ? one : many)
    }
  }
  return s.toLocaleString('it-IT') + ' secondi'
}

/** A recurring window: 600 -> 'ogni 10 minuti', 3600 -> 'ogni ora' (not 'ogni 1 ora'). */
export function fmtEvery (seconds) {
  const text = fmtWindow(seconds)
  if (text === DASH) return DASH
  const single = /^1 (giorno|ora|minuto|secondo)$/.exec(text)
  return 'ogni ' + (single ? single[1] : text)
}

/** One rate limit ({count, seconds} or [count, seconds]): '5 link ogni 10 minuti', '20 link ogni giorno'. */
export function fmtRateLimit (limit) {
  const count = Array.isArray(limit) ? limit[0] : limit && limit.count
  const seconds = Array.isArray(limit) ? limit[1] : limit && (limit.seconds ?? limit.window)
  if (isNil(count) || isNil(seconds)) return DASH
  return fmtNumber(count) + ' link ' + fmtEvery(seconds)
}

/**
 * A bot setting (SETTINGS unit): a string, or a list of strings for list and
 * rate_limits units. Unknown keys give String(value).
 */
export function fmtSetting (key, value) {
  const meta = Object.prototype.hasOwnProperty.call(SETTINGS, key) ? SETTINGS[key] : null
  if (value === null || value === undefined) return DASH
  if (!meta) return typeof value === 'object' ? JSON.stringify(value) : String(value)
  if (meta.values && typeof value === 'string' && Object.prototype.hasOwnProperty.call(meta.values, value)) {
    return meta.values[value]
  }
  switch (meta.unit) {
    case 'bytes':
      return typeof value === 'number' ? fmtBytes(value) : String(value)
    case 'seconds':
      return typeof value === 'number' ? fmtWindow(value) : String(value)
    case 'bool':
      return value ? 'sì' : 'no'
    case 'count':
      if (value === 'auto') return 'automatico'
      return typeof value === 'number' ? fmtNumber(value) : String(value)
    case 'list':
      return Array.isArray(value) ? value.map(String) : [String(value)]
    case 'rate_limits':
      return Array.isArray(value) ? value.map(fmtRateLimit) : [String(value)]
    default:
      return String(value)
  }
}

/** 'Firefox su Linux' (plain string matching, no UA parsing library). */
export function shortUserAgent (ua) {
  if (isNil(ua)) return DASH
  const text = String(ua)
  let browser = 'Altro'
  if (/\bEdg(e|A|iOS)?\//.test(text)) browser = 'Edge'
  else if (/\b(Firefox|FxiOS)\//.test(text)) browser = 'Firefox'
  else if (/\b(OPR|Opera)\//.test(text)) browser = 'Altro'
  else if (/\b(Chrome|CriOS|Chromium)\//.test(text)) browser = 'Chrome'
  else if (/\bSafari\//.test(text) && /\bVersion\//.test(text)) browser = 'Safari'
  let os = null
  if (/Windows/.test(text)) os = 'Windows'
  else if (/Android/.test(text)) os = 'Android'
  else if (/iPhone|iPad|iPod/.test(text)) os = 'iOS'
  else if (/Mac OS X|Macintosh/.test(text)) os = 'macOS'
  else if (/CrOS/.test(text)) os = 'ChromeOS'
  else if (/Linux/.test(text)) os = 'Linux'
  return os ? browser + ' su ' + os : browser
}

function localDate (dateInput) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateInput || ''))
  if (!match) return null
  const d = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
  return Number.isNaN(d.getTime()) || d.getDate() !== Number(match[3]) ? null : d
}

/** 'YYYY-MM-DD' -> ISO UTC of that local midnight (null when invalid). */
export function localDayStartIso (dateInput) {
  const d = localDate(dateInput)
  return d ? d.toISOString() : null
}

/** 'YYYY-MM-DD' -> ISO UTC of the next local midnight (exclusive end of the day). */
export function localDayEndIso (dateInput) {
  const d = localDate(dateInput)
  if (!d) return null
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).toISOString()
}

/** ISO (or 'YYYY-MM-DD') -> 'YYYY-MM-DD' of the local day, for <input type=date>. */
export function localDateInput (iso) {
  if (isNil(iso)) return ''
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(iso))) return String(iso)
  const d = parseDate(iso)
  if (!d) return ''
  const pad = (n) => String(n).padStart(2, '0')
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
}

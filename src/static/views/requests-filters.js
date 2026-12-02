/*
 * Richieste: the filter state (mirrored in the route query), its API
 * parameters, the filter bar (form#requestFilters) and the quick filters.
 *
 * Query keys: q, status (comma list; "deferred" = queued with a future
 * not_before), site, media_type, error_code, processed_version, backend,
 * outdated (true | false: failed or refused by another version), chat_id,
 * from, to (ISO instants or YYYY-MM-DD local days), sort, order, page
 * (1-based). 'request' and 'chat' are reserved for the overlays.
 * site is the canonical site of api/requests/facets `sites` ("none": not
 * recognised); the legacy key provider (links of older versions) is read
 * as site and dropped from the route at the next change.
 */
import { h, icon } from '../core/dom.js'
import { chipGroup, dateRangeField, idField, searchField, selectField } from '../core/filters.js'
import { localDateInput, localDayEndIso, localDayStartIso, parseDate } from '../core/format.js'
import { MEDIA, NO_BACKEND, STATUS, STATUS_GROUPS, backendMeta, errorMeta, versionLabel } from '../core/labels.js'

export const DEFAULT_SORT = 'id'
export const DEFAULT_ORDER = 'desc'
export const SORTS = ['id', 'created_at', 'updated_at', 'duration', 'original_size', 'final_size', 'attempts', 'not_before']
export const FILTER_KEYS = ['q', 'status', 'site', 'media_type', 'error_code', 'processed_version', 'backend', 'outdated', 'chat_id', 'from', 'to']
const MEDIA_VALUES = ['video', 'audio', 'photo', 'album', 'image', 'none']
const STATUS_RE = /^[a-z_]{1,32}$/
const SITE_RE = /^(none|[a-z0-9][a-z0-9_.-]{0,63})$/
const ERROR_RE = /^[a-z0-9_]{1,64}$/
const VERSION_RE = /^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$/
const BACKEND_RE = /^(none|[a-z0-9][a-z0-9_.-]{0,63})$/
const OUTDATED_VALUES = ['true', 'false']
export const CHAT_ID_RE = /^-?\d{1,19}$/
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/
const MAX_ITEMS = 12

function list (raw, valid, keepCase) {
  const values = String(raw || '').split(',').map((item) => (keepCase ? item.trim() : item.trim().toLowerCase())).filter(Boolean)
  const unique = [...new Set(values)]
  if (unique.length > MAX_ITEMS || !unique.every(valid)) return []
  return unique
}

function dateValue (raw) {
  const text = String(raw || '').trim()
  if (!text || text.length > 40) return ''
  if (DAY_RE.test(text)) return localDayStartIso(text) ? text : ''
  return parseDate(text) ? text : ''
}

/** The filter state of a route query (invalid values are dropped). */
export function parseState (query) {
  const q = (query.get('q') || '').trim().slice(0, 200)
  const chatId = (query.get('chat_id') || '').trim()
  const sort = (query.get('sort') || '').trim().toLowerCase()
  const order = (query.get('order') || '').trim().toLowerCase()
  const page = Number(query.get('page'))
  return {
    q,
    status: list(query.get('status'), (item) => STATUS_RE.test(item)),
    site: list(query.has('site') ? query.get('site') : query.get('provider'), (item) => SITE_RE.test(item)).join(','),
    media_type: list(query.get('media_type'), (item) => MEDIA_VALUES.includes(item)).join(','),
    error_code: list(query.get('error_code'), (item) => ERROR_RE.test(item)).join(','),
    processed_version: list(query.get('processed_version'), (item) => VERSION_RE.test(item), true).join(','),
    backend: list(query.get('backend'), (item) => BACKEND_RE.test(item)).join(','),
    outdated: OUTDATED_VALUES.includes((query.get('outdated') || '').trim().toLowerCase()) ? query.get('outdated').trim().toLowerCase() : '',
    chat_id: CHAT_ID_RE.test(chatId) ? chatId : '',
    from: dateValue(query.get('from')),
    to: dateValue(query.get('to')),
    sort: SORTS.includes(sort) ? sort : DEFAULT_SORT,
    order: order === 'asc' || order === 'desc' ? order : DEFAULT_ORDER,
    page: Number.isInteger(page) && page >= 1 && page <= 1000000 ? page : 1
  }
}

/** A stable key of a state (to detect real changes of the route). */
export function stateKey (state) {
  return JSON.stringify([state.q, [...state.status].sort(), state.site, state.media_type, state.error_code,
    state.processed_version, state.backend, state.outdated, state.chat_id, state.from, state.to, state.sort, state.order, state.page])
}

export function hasFilters (state) {
  return FILTER_KEYS.some((key) => (Array.isArray(state[key]) ? state[key].length : Boolean(state[key])))
}

/** The query patch (for router.setQuery) of a state; defaults are removed. */
export function toQuery (state) {
  return {
    q: state.q || null,
    status: state.status.length ? state.status : null,
    site: state.site || null,
    provider: null, // legacy key, read as site
    media_type: state.media_type || null,
    error_code: state.error_code || null,
    processed_version: state.processed_version || null,
    backend: state.backend || null,
    outdated: state.outdated || null,
    chat_id: state.chat_id || null,
    from: state.from || null,
    to: state.to || null,
    sort: state.sort === DEFAULT_SORT ? null : state.sort,
    order: state.order === DEFAULT_ORDER ? null : state.order,
    page: state.page > 1 ? state.page : null
  }
}

/** A patch that removes every filter (sort kept). */
export function clearedFilters () {
  return {
    q: null,
    status: null,
    site: null,
    provider: null,
    media_type: null,
    error_code: null,
    processed_version: null,
    backend: null,
    outdated: null,
    chat_id: null,
    from: null,
    to: null,
    page: null
  }
}

function isoStart (value) {
  if (!value) return null
  if (DAY_RE.test(value)) return localDayStartIso(value)
  const d = parseDate(value)
  return d ? d.toISOString() : null
}

function isoEnd (value) {
  if (!value) return null
  if (DAY_RE.test(value)) return localDayEndIso(value)
  const d = parseDate(value)
  return d ? d.toISOString() : null
}

/** The filters as API parameters (GET api/requests, export, requeue). */
export function filterParams (state) {
  return {
    status: state.status.length ? state.status : null,
    q: state.q || null,
    chat_id: state.chat_id || null,
    site: state.site || null,
    media_type: state.media_type || null,
    error_code: state.error_code || null,
    processed_version: state.processed_version || null,
    backend: state.backend || null,
    outdated: state.outdated || null,
    created_from: isoStart(state.from),
    created_to: isoEnd(state.to)
  }
}

// ---------------------------------------------------------------------------
// Quick filters
// ---------------------------------------------------------------------------
function todayStart () {
  return localDayStartIso(localDateInput(new Date()))
}

const QUICK = [
  { id: 'failed-today', label: 'Fallite oggi', icon: 'x-octagon', build: () => ({ status: ['failed'], from: todayStart() }) },
  { id: 'refused', label: 'Rifiutate', icon: 'slash-circle', build: () => ({ status: ['rate_limited', 'duplicate'] }) },
  { id: 'active', label: 'In corso', icon: 'gear-wide-connected', build: () => ({ status: ['queued', 'processing', 'sending'] }) },
  // the pseudo-status: queued with a future not_before (not every queued row)
  { id: 'deferred', label: 'Differite', icon: 'calendar-event', build: () => ({ status: ['deferred'], sort: 'not_before', order: 'asc' }) },
  { id: 'outdated', label: 'Errori di versioni precedenti', icon: 'clock-history', build: () => ({ status: ['failed'], outdated: 'true' }) }
]

function sameInstant (a, b) {
  const x = isoStart(a)
  const y = isoStart(b)
  return Boolean(x && y && x === y)
}

function quickMatches (def, state) {
  const target = def.build()
  const wanted = [...target.status].sort().join(',')
  if ([...state.status].sort().join(',') !== wanted) return false
  if (target.from ? !sameInstant(target.from, state.from) : state.from) return false
  if ((target.outdated || '') !== state.outdated) return false
  if (state.q || state.site || state.media_type || state.error_code || state.processed_version || state.backend || state.chat_id || state.to) return false
  if (target.sort && (state.sort !== target.sort || state.order !== target.order)) return false
  return true
}

/**
 * The quick-filter chips above the table. onApply(patch) receives a full
 * query patch (every filter replaced).
 */
export function quickFilters (o) {
  const buttons = QUICK.map((def) => {
    const btn = h('button', { type: 'button', class: 'smr-chip', aria: { pressed: 'false' }, data: { quick: def.id } },
      icon(def.icon), h('span', { text: def.label }))
    btn.addEventListener('click', () => {
      const active = btn.getAttribute('aria-pressed') === 'true'
      const patch = clearedFilters()
      if (active) {
        if (def.build().sort) Object.assign(patch, { sort: null, order: null })
      } else {
        const target = def.build()
        Object.assign(patch, { status: target.status, from: target.from || null, outdated: target.outdated || null })
        Object.assign(patch, target.sort ? { sort: target.sort, order: target.order } : {})
      }
      o.onApply(patch)
    })
    return { def, btn }
  })
  const el = h('div', { class: 'smr-quick-filters' },
    h('span', { class: 'smr-quick-label', id: 'requestsQuickLabel', text: 'Filtri rapidi' }),
    h('div', { class: 'smr-chips', role: 'group', aria: { labelledby: 'requestsQuickLabel' } }, ...buttons.map((item) => item.btn)))
  return {
    el,
    sync (state) {
      for (const { def, btn } of buttons) btn.setAttribute('aria-pressed', quickMatches(def, state) ? 'true' : 'false')
    }
  }
}

// ---------------------------------------------------------------------------
// The filter bar
// ---------------------------------------------------------------------------
const MEDIA_OPTIONS = [
  { value: 'video', label: MEDIA.video },
  { value: 'audio', label: MEDIA.audio },
  { value: 'photo', label: MEDIA.photo },
  { value: 'album', label: MEDIA.album },
  { value: 'none', label: MEDIA.null }
]
const UNKNOWN_SITE = 'Sito non riconosciuto'
const NO_VERSION_OPTION = 'Non registrata'
const OUTDATED_OPTIONS = [
  { value: 'true', label: 'Fallite o rifiutate con versioni precedenti' },
  { value: 'false', label: 'Escluse quelle di versioni precedenti' }
]

/**
 * form#requestFilters. o.onChange(patch, { replace }) gets a query patch
 * (replace while typing, push for explicit changes); o.onReset().
 * Returns { el, sync(state), setFacets(facets) }.
 */
export function filterBar (o) {
  // what each control last emitted (or was set to): the route is applied to
  // a control only when it differs, so typing is never overwritten
  const shown = { q: '', status: [], site: '', media_type: '', error_code: '', processed_version: '', backend: '', outdated: '', chat_id: '', from: '', to: '' }
  let statuses = []
  const emit = (patch, replace) => {
    Object.assign(shown, patch)
    // a legacy provider key of the route becomes site at the first change
    o.onChange({ site: shown.site || null, ...patch, provider: null, page: null }, { replace: Boolean(replace) })
  }

  const search = searchField({
    label: 'Cerca',
    placeholder: 'Link, testo del messaggio o ID chat',
    maxLength: 200,
    onInput: (value) => { if (value !== shown.q) emit({ q: value }, true) }
  })
  search.classList.add('smr-filter-q')
  const site = selectField({ label: 'Sito', options: [], allLabel: 'Tutti i siti', onChange: (value) => emit({ site: value }) })
  const media = selectField({ label: 'Tipo di contenuto', options: MEDIA_OPTIONS, allLabel: 'Tutti i tipi', onChange: (value) => emit({ media_type: value }) })
  const error = selectField({ label: 'Errore', options: [], allLabel: 'Tutti gli errori', onChange: (value) => emit({ error_code: value }) })
  const version = selectField({ label: 'Versione', options: [], allLabel: 'Tutte le versioni', onChange: (value) => emit({ processed_version: value }) })
  const backend = selectField({ label: 'Servita da', options: [], allLabel: 'Tutti i metodi', onChange: (value) => emit({ backend: value }) })
  const outdated = selectField({ label: 'Esiti di altre versioni', options: OUTDATED_OPTIONS, allLabel: 'Tutti gli esiti', onChange: (value) => emit({ outdated: value }) })
  const chat = idField({ label: 'ID chat', invalidText: 'ID chat non valido', onChange: (value) => emit({ chat_id: value || '' }) })
  const dates = dateRangeField({ onChange: (range) => emit({ from: range.from || '', to: range.to || '' }) })

  let reportedStatuses = new Set()
  const groups = STATUS_GROUPS.map((group) => {
    const labelId = 'requestsStatus-' + group.id
    const chips = chipGroup({
      label: group.label,
      options: group.statuses.map((status) => ({ value: status, label: STATUS[status].label, icon: STATUS[status].icon })),
      value: [],
      onChange: (values) => {
        const others = statuses.filter((status) => !group.statuses.includes(status))
        statuses = [...others, ...values]
        emit({ status: [...statuses] })
      }
    })
    chips.removeAttribute('aria-label')
    chips.setAttribute('aria-labelledby', labelId)
    return {
      group,
      chips,
      el: h('div', { class: 'smr-status-group', hidden: Boolean(group.onlyWithData), data: { group: group.id } },
        h('span', { id: labelId, class: 'smr-status-group-label', text: group.label }), chips)
    }
  })

  // the legacy statuses: only when the database has some (or one is selected)
  function syncGroups () {
    for (const item of groups) {
      if (!item.group.onlyWithData) continue
      item.el.hidden = !item.group.statuses.some((status) => reportedStatuses.has(status) || statuses.includes(status))
    }
  }

  const reset = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary smr-filters-reset' }, icon('x-circle'), ' Azzera filtri')
  reset.addEventListener('click', () => o.onReset())

  // phones: the filters fold behind a "Filtri" button
  const toggleText = h('span', { class: 'ms-1', text: 'Filtri' })
  const toggle = h('button', {
    type: 'button',
    class: 'btn btn-sm btn-outline-secondary smr-filters-toggle',
    aria: { expanded: 'false', controls: 'requestFiltersContent' }
  }, icon('funnel'), toggleText, icon('chevron-down', { class: 'ms-1 small' }))
  const content = h('div', { id: 'requestFiltersContent', class: 'smr-filters-content' },
    h('div', { class: 'smr-filters-grid' }, search, site, media, error, version, backend, outdated, chat, dates),
    h('div', { class: 'smr-filters-status' },
      h('span', { class: 'smr-filters-status-label', text: 'Stato' }),
      ...groups.map((item) => item.el),
      reset))
  const el = h('form', { id: 'requestFilters', class: 'card smr-card smr-filters', role: 'search', aria: { label: 'Filtri delle richieste' }, attrs: { novalidate: true } },
    h('div', { class: 'card-body' }, toggle, content))
  el.addEventListener('submit', (event) => event.preventDefault())
  toggle.addEventListener('click', () => {
    const open = toggle.getAttribute('aria-expanded') !== 'true'
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false')
    el.classList.toggle('smr-filters-open', open)
  })

  let siteOptions = []
  let errorOptions = []

  return {
    el,
    sync (state) {
      if (state.q !== shown.q) search.setValue(state.q)
      if (state.site !== shown.site) site.setValue(state.site)
      if (state.media_type !== shown.media_type) media.setValue(state.media_type)
      if (state.error_code !== shown.error_code) error.setValue(state.error_code)
      if (state.processed_version !== shown.processed_version) version.setValue(state.processed_version)
      if (state.backend !== shown.backend) backend.setValue(state.backend)
      if (state.outdated !== shown.outdated) outdated.setValue(state.outdated)
      if (state.chat_id !== shown.chat_id) chat.setValue(state.chat_id)
      if (state.from !== shown.from || state.to !== shown.to) dates.setValue({ from: state.from, to: state.to })
      statuses = [...state.status]
      for (const item of groups) item.chips.setValue(state.status.filter((status) => item.group.statuses.includes(status)))
      Object.assign(shown, {
        q: state.q,
        status: [...state.status],
        site: state.site,
        media_type: state.media_type,
        error_code: state.error_code,
        processed_version: state.processed_version,
        backend: state.backend,
        outdated: state.outdated,
        chat_id: state.chat_id,
        from: state.from,
        to: state.to
      })
      syncGroups()
      reset.disabled = !hasFilters(state)
      const active = FILTER_KEYS.filter((key) => (Array.isArray(state[key]) ? state[key].length : Boolean(state[key]))).length
      toggleText.textContent = active === 0 ? 'Filtri' : active === 1 ? 'Filtri (1 attivo)' : 'Filtri (' + active + ' attivi)'
    },
    setFacets (facets) {
      siteOptions = (facets.sites || []).map((item) => ({
        value: item.site ? String(item.site) : 'none',
        label: (item.site ? item.name || item.site : UNKNOWN_SITE) + ' (' + item.count + ')'
      }))
      errorOptions = (facets.error_codes || []).filter((item) => item.value).map((item) => ({
        value: String(item.value),
        label: errorMeta(item.value).label + ' (' + item.count + ')'
      }))
      site.setOptions(siteOptions)
      error.setOptions(errorOptions)
      const current = facets.current_version || null
      version.setOptions((facets.versions || []).map((item) => ({
        value: item.version ? String(item.version) : 'none',
        label: (item.version ? versionLabel(item.version) + (item.version === current ? ' (attuale)' : '') : NO_VERSION_OPTION) + ' (' + item.count + ')'
      })))
      backend.setOptions((facets.backends || []).map((item) => ({
        value: item.backend ? String(item.backend) : 'none',
        label: (item.backend ? backendMeta(item.backend).label : NO_BACKEND) + ' (' + item.count + ')'
      })))
      reportedStatuses = new Set((facets.statuses || []).filter((item) => Number(item.count) > 0).map((item) => String(item.value)))
      syncGroups()
    }
  }
}

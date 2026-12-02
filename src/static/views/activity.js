/*
 * Attività (#/activity): the audit log, "who did what, when".
 *
 * - Preset chips and filters (type list, actor, chat, request, dates), all
 *   mirrored in the route query.
 * - Rows grouped under day headings, one Italian sentence per event type
 *   (activity-summary.js), a "Dettagli" toggle with the raw JSON.
 * - Cursor paging ("Carica altri", before_id): rows are appended, never
 *   duplicated.
 * - Live: new matching events are NOT inserted (rows never shift while
 *   reading): a sticky pill "N nuovi eventi · Mostra" reloads from the top.
 *   Only "Tutto" without filters, scrolled to the top, prepends them (at most
 *   50 rows kept before "Carica altri"). Reloads triggered by the core
 *   (polling fallback, resync, the refresh button) only look for new events
 *   (after_id), with the same rule.
 */
import { runAction } from '../core/actions.js'
import * as api from '../core/api.js'
import { chatLabel, toneBadge } from '../core/badges.js'
import { announce, copyButton, emptyState, errorState, h, icon, loadStylesheet } from '../core/dom.js'
import { dateRangeField, idField, searchField } from '../core/filters.js'
import { fmtDate, fmtDay, fmtNumber, fmtTime, localDateInput, localDayEndIso, localDayStartIso, parseDate } from '../core/format.js'
import { EVENT, eventMeta } from '../core/labels.js'
import { setQuery } from '../core/router.js'
import { eventSentence, eventTone, isAdminEvent } from './activity-summary.js'

loadStylesheet('static/views/activity.css')

const PAGE = 50
const CATCH_UP = 100
const TYPE_RE = /^[a-z_]{1,64}$/
const MAX_TYPES = 16
const ACTOR_MAX = 120
const PRESETS = [
  { id: 'all', label: 'Tutto', icon: 'list-ul', types: [], adminOnly: false },
  { id: 'admin', label: 'Azioni amministrative', icon: 'shield-check', types: [], adminOnly: true },
  { id: 'access', label: 'Accessi', icon: 'box-arrow-in-right', types: ['gui_login', 'gui_logout', 'gui_sessions_revoked'], adminOnly: false },
  { id: 'requests', label: 'Richieste', icon: 'list-check', types: ['request_created', 'request_status', 'request_updated', 'request_event'], adminOnly: false },
  { id: 'limits', label: 'Limiti', icon: 'speedometer', types: ['rate_limit_changed', 'chat_unlimited', 'chat_unlimited_all'], adminOnly: false },
  { id: 'maintenance', label: 'Manutenzione', icon: 'tools', types: ['queue_cleared', 'history_cleared', 'history_pruned', 'gui_export'], adminOnly: false }
]
const CATEGORIES = [
  ['request', 'Richieste'],
  ['limit', 'Limiti'],
  ['access', 'Accessi'],
  ['maintenance', 'Manutenzione'],
  ['admin', 'Amministrazione']
]

function plural (n, one, many) {
  const value = Number(n) || 0
  return fmtNumber(value) + ' ' + (value === 1 ? one : many)
}

function dateParam (raw, end) {
  const text = String(raw || '').trim()
  if (!text) return { raw: null, iso: null }
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) {
    const iso = end ? localDayEndIso(text) : localDayStartIso(text)
    return iso ? { raw: text, iso } : { raw: null, iso: null }
  }
  const date = parseDate(text)
  return date && text.length <= 40 ? { raw: text, iso: date.toISOString() } : { raw: null, iso: null }
}

/** The filters of a route query (invalid values are ignored). */
function parseFilters (query) {
  const types = [...new Set(String(query.get('type') || '').split(',').map((item) => item.trim()).filter((item) => TYPE_RE.test(item)))].slice(0, MAX_TYPES)
  const id = (value, negative) => {
    const text = String(value || '').trim()
    return (negative ? /^-?\d{1,19}$/ : /^\d{1,19}$/).test(text) ? text : null
  }
  const actor = String(query.get('actor') || '').trim().slice(0, ACTOR_MAX) || null
  const from = dateParam(query.get('from'), false)
  const to = dateParam(query.get('to'), true)
  return {
    types,
    adminOnly: query.get('admin_only') === '1',
    actor,
    chatId: id(query.get('chat_id'), true),
    requestId: id(query.get('request_id'), false),
    from: from.raw,
    fromIso: from.iso,
    to: to.raw,
    toIso: to.iso
  }
}

function sameTypes (a, b) {
  return a.length === b.length && [...a].sort().join(',') === [...b].sort().join(',')
}

function sameFilters (a, b) {
  return sameTypes(a.types, b.types) && a.adminOnly === b.adminOnly && a.actor === b.actor &&
    a.chatId === b.chatId && a.requestId === b.requestId && a.fromIso === b.fromIso && a.toIso === b.toIso
}

function pristine (f) {
  return !f.types.length && !f.adminOnly && !f.actor && !f.chatId && !f.requestId && !f.fromIso && !f.toIso
}

function presetOf (f) {
  if (f.adminOnly) return f.types.length ? null : 'admin'
  const match = PRESETS.find((preset) => !preset.adminOnly && sameTypes(preset.types, f.types))
  return match ? match.id : null
}

function apiQuery (f, extra) {
  return {
    type: f.types,
    admin_only: f.adminOnly ? 1 : null,
    actor: f.actor,
    chat_id: f.chatId,
    request_id: f.requestId,
    created_from: f.fromIso,
    created_to: f.toIso,
    ...extra
  }
}

/** Client-side check of a live event against the filters (as the server does). */
function matches (event, f) {
  if (!event || typeof event.id !== 'number') return false
  if (f.types.length && !f.types.includes(event.type)) return false
  if (f.adminOnly && !isAdminEvent(event)) return false
  if (f.actor && event.actor !== f.actor) return false
  if (f.chatId && String(event.chat_id ?? '') !== f.chatId) return false
  if (f.requestId && String(event.request_id ?? '') !== f.requestId) return false
  const at = Date.parse(event.created_at)
  if (f.fromIso && !(at >= Date.parse(f.fromIso))) return false
  if (f.toIso && !(at < Date.parse(f.toIso))) return false
  return true
}

let counter = 0

export default function createView (ctx) {
  // ---------------------------------------------------------------- state
  let applied = null // current filters (from the route)
  let loadedOnce = false
  let resetNext = true // the next load replaces the list (else: look for new events)
  let generation = 0 // bumped on every reset: drops late "Carica altri" pages
  let items = [] // newest first
  const rows = new Map() // event id -> <li>
  let days = [] // [{ key, section, list }] newest first
  let nextBefore = null
  let hasMore = false
  let total = 0
  const pending = new Set() // ids of new matching events not shown
  let pendingMore = false
  let buffered = [] // live events received while a reset is loading
  let wasHidden = false

  // ------------------------------------------------------------- header
  const totalEl = h('span', { class: 'smr-activity-total text-body-secondary' })
  ctx.header({
    title: 'Attività',
    description: 'Il registro delle azioni: chi ha fatto cosa, e quando.',
    actions: [totalEl]
  })

  // ------------------------------------------------------------ filters
  const presetButtons = PRESETS.map((preset) => h('button', {
    type: 'button',
    class: 'smr-chip',
    aria: { pressed: 'false' },
    data: { preset: preset.id },
    on: { click: () => applyPatch({ type: preset.types.length ? preset.types : null, admin_only: preset.adminOnly ? '1' : null }, true) }
  }, icon(preset.icon), h('span', { text: preset.label })))
  const presets = h('div', { class: 'smr-chips smr-activity-presets', role: 'group', aria: { label: 'Selezioni rapide' } }, ...presetButtons)

  // type multi-select: a <details> dropdown with one checkbox per EVENT type
  counter += 1
  const typeLabelId = 'smr-activity-type-label-' + counter
  const typeValueId = 'smr-activity-type-value-' + counter
  const typeValue = h('span', { id: typeValueId, text: 'Tutti' })
  const typeSummary = h('summary', { class: 'form-select form-select-sm smr-activity-types-summary', aria: { labelledby: typeLabelId + ' ' + typeValueId } }, typeValue)
  const typeChecks = new Map()
  const groups = CATEGORIES.map(([category, label]) => {
    const types = Object.keys(EVENT).filter((type) => EVENT[type].category === category && !EVENT[type].legacy)
    if (!types.length) return null
    return h('fieldset', { class: 'smr-activity-types-group' },
      h('legend', { text: label }),
      ...types.map((type) => {
        const id = 'smr-activity-type-' + counter + '-' + type
        const check = h('input', { id, type: 'checkbox', class: 'form-check-input', value: type, data: { type } })
        check.addEventListener('change', () => {
          const chosen = [...typeChecks.entries()].filter(([, input]) => input.checked).map(([value]) => value)
          applyPatch({ type: chosen.length ? chosen : null }, false)
        })
        typeChecks.set(type, check)
        return h('div', { class: 'form-check' }, check, h('label', { class: 'form-check-label', for: id }, icon(EVENT[type].icon, { class: 'me-1' }), EVENT[type].label))
      }))
  })
  const typeClear = h('button', { type: 'button', class: 'btn btn-sm btn-link px-0', on: { click: () => applyPatch({ type: null }, false) } }, 'Tutti i tipi')
  const typeDetails = h('details', { class: 'smr-activity-types' },
    typeSummary,
    h('div', { class: 'smr-activity-types-panel' }, ...groups, typeClear))
  const onOutside = (event) => {
    if (typeDetails.open && !typeDetails.contains(event.target)) typeDetails.open = false
  }
  document.addEventListener('pointerdown', onOutside)
  typeDetails.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && typeDetails.open) {
      event.preventDefault()
      event.stopPropagation()
      typeDetails.open = false
      typeSummary.focus()
    }
  })
  const typeField = h('div', { class: 'smr-field smr-activity-type-field' },
    // inline-block like the <label>s of the other fields (same baseline)
    h('span', { id: typeLabelId, class: 'form-label d-inline-block', text: 'Tipo' }),
    typeDetails)

  counter += 1
  const actorHintId = 'smr-activity-actor-hint-' + counter
  const actorField = searchField({
    label: 'Autore',
    placeholder: 'es. gui:token',
    maxLength: ACTOR_MAX,
    onInput: (value) => applyPatch({ actor: value || null }, false)
  })
  actorField.input.setAttribute('aria-describedby', actorHintId)
  actorField.append(h('div', { id: actorHintId, class: 'form-text', text: 'Corrispondenza esatta, es. gui:oauth:anna@example.com' }))
  const chatField = idField({ label: 'ID chat', invalidText: 'ID chat non valido', onChange: (value) => applyPatch({ chat_id: value }, false) })
  const requestField = idField({ label: 'ID richiesta', allowNegative: false, invalidText: 'ID richiesta non valido', onChange: (value) => applyPatch({ request_id: value }, false) })
  const dateField = dateRangeField({ onChange: (range) => applyPatch({ from: range.from, to: range.to }, false) })
  const resetBtn = h('button', {
    type: 'button',
    class: 'btn btn-sm btn-outline-secondary',
    on: { click: () => resetFilters() }
  }, icon('x-circle'), ' Azzera filtri')
  counter += 1
  const filterFormId = 'smr-activity-filters-' + counter
  const filterForm = h('form', {
    id: filterFormId,
    class: 'smr-activity-filters smr-activity-filters-collapsed',
    role: 'search',
    aria: { label: 'Filtri del registro' },
    on: { submit: (event) => event.preventDefault() }
  }, typeField, actorField, chatField, requestField, dateField, h('div', { class: 'smr-activity-filter-actions' }, resetBtn))
  // phones only (CSS): the filter form folds behind a "Filtri" button
  const filterCount = h('span')
  const filterToggle = h('button', {
    type: 'button',
    class: 'btn btn-sm btn-outline-secondary smr-activity-filters-toggle',
    aria: { expanded: 'false', controls: filterFormId }
  }, icon('funnel'), h('span', { class: 'ms-1', text: 'Filtri' }), filterCount)
  filterToggle.addEventListener('click', () => {
    const open = filterForm.classList.toggle('smr-activity-filters-collapsed') === false
    filterToggle.setAttribute('aria-expanded', open ? 'true' : 'false')
  })

  // --------------------------------------------------------------- list
  const pillText = h('span')
  const pill = h('button', {
    type: 'button',
    class: 'btn btn-sm btn-primary smr-activity-pill',
    on: { click: () => showNew() }
  }, icon('arrow-up-circle'), pillText)
  const pillWrap = h('div', { class: 'smr-activity-pill-wrap', hidden: true }, pill)
  const listEl = h('div', { class: 'smr-activity-list', tabIndex: -1, aria: { label: 'Eventi del registro', busy: 'true' } })
  const shownEl = h('span', { class: 'text-body-secondary small' })
  const moreBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', hidden: true }, icon('chevron-double-down'), ' Carica altri')
  moreBtn.addEventListener('click', () => loadMore())
  const footer = h('div', { class: 'smr-activity-more', hidden: true }, shownEl, moreBtn)

  ctx.root.append(
    h('section', { class: 'card smr-card smr-section', aria: { label: 'Filtri' } },
      h('div', { class: 'card-body' }, presets, filterToggle, filterForm)),
    h('section', { class: 'card smr-card smr-section smr-activity-card', aria: { label: 'Eventi' } },
      h('div', { class: 'card-body' }, pillWrap, listEl, footer)))

  // ----------------------------------------------------------- controls
  function applyPatch (patch, push) {
    setQuery(patch, { replace: !push })
  }

  function resetFilters () {
    typeDetails.open = false
    applyPatch({ type: null, admin_only: null, actor: null, chat_id: null, request_id: null, from: null, to: null }, true)
  }

  function syncControls () {
    const f = applied
    const preset = presetOf(f)
    for (const btn of presetButtons) btn.setAttribute('aria-pressed', btn.dataset.preset === preset ? 'true' : 'false')
    for (const [type, check] of typeChecks) check.checked = f.types.includes(type)
    typeValue.textContent = !f.types.length
      ? 'Tutti'
      : f.types.length === 1 ? eventMeta(f.types[0]).label : f.types.length + ' tipi selezionati'
    if (document.activeElement !== actorField.input) actorField.setValue(f.actor || '')
    if (document.activeElement !== chatField.input) chatField.setValue(f.chatId || '')
    if (document.activeElement !== requestField.input) requestField.setValue(f.requestId || '')
    dateField.setValue({ from: f.from, to: f.to })
    resetBtn.disabled = pristine(f)
    const active = [f.types.length, f.actor, f.chatId, f.requestId, f.fromIso || f.toIso].filter(Boolean).length
    filterCount.textContent = active ? ' (' + active + ' attivi)' : ''
  }

  // ------------------------------------------------------------ rendering
  function dayKey (iso) {
    return localDateInput(iso) || 'unknown'
  }

  function newDay (event) {
    counter += 1
    const titleId = 'smr-activity-day-' + counter
    const list = h('ol', { class: 'smr-activity-items', aria: { labelledby: titleId } })
    const section = h('section', { class: 'smr-activity-day' },
      h('h2', { id: titleId, class: 'smr-activity-day-title', text: event.created_at ? fmtDay(event.created_at) : 'Data sconosciuta' }),
      list)
    return { key: dayKey(event.created_at), section, list }
  }

  function details (event, panel) {
    const json = JSON.stringify(event, null, 2)
    panel.replaceChildren(
      h('p', { class: 'smr-activity-details-meta' },
        h('span', { text: 'Data: ' }),
        h('time', { attrs: { datetime: event.created_at }, text: fmtDate(event.created_at) }),
        h('span', { text: ' · Evento n. ' + event.id + ' · Tipo ' }),
        h('code', { text: String(event.type) })),
      h('pre', { class: 'smr-pre smr-pii smr-activity-json', text: json }),
      h('div', { class: 'mt-2' }, copyButton(json, 'Copia JSON')))
  }

  function itemEl (event) {
    const meta = eventMeta(event.type)
    const sentence = eventSentence(event)
    counter += 1
    const panelId = 'smr-activity-details-' + counter
    const panel = h('div', { id: panelId, class: 'smr-activity-details', hidden: true })
    const toggle = h('button', {
      type: 'button',
      class: 'btn btn-sm btn-link smr-activity-toggle',
      aria: { expanded: 'false', controls: panelId }
    }, icon('chevron-down', { class: 'smr-activity-chevron' }), h('span', { text: 'Dettagli' }))
    toggle.addEventListener('click', () => {
      const open = panel.hidden
      if (open && !panel.childElementCount) details(event, panel)
      panel.hidden = !open
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false')
    })
    const extra = [...sentence.extra]
    if (!sentence.chat && event.chat_id !== null && event.chat_id !== undefined) {
      if (extra.length) extra.push(' · ')
      extra.push(h('span', { class: 'smr-activity-chat' }, 'Chat ', chatLabel(event.chat_id, null)))
    }
    return h('li', { class: 'smr-activity-item', tabIndex: -1, data: { id: String(event.id), type: String(event.type) } },
      h('div', { class: 'smr-activity-row' },
        h('time', { class: 'smr-activity-time smr-mono', title: fmtDate(event.created_at), attrs: { datetime: event.created_at || '' }, text: fmtTime(event.created_at) }),
        h('div', { class: 'smr-activity-type' }, toneBadge(meta.label, eventTone(event.type), meta.icon)),
        h('div', { class: 'smr-activity-text' },
          h('p', { class: 'smr-activity-sentence' }, ...sentence.main),
          extra.length ? h('p', { class: 'smr-activity-extra' }, ...extra) : null),
        toggle),
      panel)
  }

  function clearList () {
    listEl.replaceChildren()
    rows.clear()
    days = []
  }

  function appendItems (events) {
    for (const event of events) {
      const key = dayKey(event.created_at)
      let day = days[days.length - 1]
      if (!day || day.key !== key) {
        day = newDay(event)
        days.push(day)
        listEl.append(day.section)
      }
      const li = itemEl(event)
      rows.set(event.id, li)
      day.list.append(li)
    }
  }

  function prependItems (events) {
    // events newest first: insert the oldest one first
    for (const event of [...events].reverse()) {
      const key = dayKey(event.created_at)
      let day = days[0]
      if (!day || day.key !== key) {
        day = newDay(event)
        days.unshift(day)
        listEl.prepend(day.section)
      }
      const li = itemEl(event)
      rows.set(event.id, li)
      day.list.prepend(li)
    }
  }

  function trim (max) {
    if (items.length <= max) return
    for (const event of items.slice(max)) {
      const li = rows.get(event.id)
      rows.delete(event.id)
      if (li) li.remove()
    }
    items = items.slice(0, max)
    days = days.filter((day) => {
      if (day.list.childElementCount) return true
      day.section.remove()
      return false
    })
    nextBefore = items.length ? items[items.length - 1].id : null
    hasMore = true
  }

  function renderTotal () {
    totalEl.textContent = plural(total, 'evento', 'eventi')
  }

  function renderFooter () {
    footer.hidden = !items.length
    shownEl.textContent = 'Mostrati ' + fmtNumber(items.length) + ' di ' + fmtNumber(Math.max(total, items.length))
    moreBtn.hidden = !hasMore || nextBefore === null
  }

  function renderEmpty () {
    const filtered = !pristine(applied)
    listEl.replaceChildren(emptyState(filtered
      ? {
          icon: 'funnel',
          title: 'Nessun evento corrisponde ai filtri',
          action: h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', on: { click: () => resetFilters() } }, 'Azzera filtri')
        }
      : { icon: 'journal', title: 'Nessun evento nel registro', text: 'Le azioni del bot e della console appariranno qui.' }))
  }

  function renderPill () {
    const n = pending.size
    pillWrap.hidden = n === 0
    if (!n) return
    const label = pendingMore ? 'Più di ' + fmtNumber(n) + ' nuovi eventi' : plural(n, 'nuovo evento', 'nuovi eventi')
    pillText.textContent = ' ' + label + ' · Mostra'
  }

  function renderSkeleton () {
    listEl.replaceChildren(...Array.from({ length: 6 }, () => h('div', { class: 'smr-activity-skeleton', aria: { hidden: 'true' } },
      h('span', { class: 'smr-skeleton' }), h('span', { class: 'smr-skeleton' }))))
  }

  // ---------------------------------------------------------------- data
  function newestId () {
    return items.length ? items[0].id : 0
  }

  function atTop () {
    const bar = document.querySelector('.smr-topbar')
    const offset = bar ? bar.getBoundingClientRect().height : 0
    return listEl.getBoundingClientRect().top >= offset - 1
  }

  function showPage (page) {
    generation += 1
    pending.clear()
    pendingMore = false
    const list = Array.isArray(page.items) ? page.items : []
    items = list.slice()
    clearList()
    if (items.length) appendItems(items)
    else renderEmpty()
    nextBefore = page.next_before_id ?? null
    hasMore = Boolean(page.has_more)
    total = Number(page.total) || 0
    renderTotal()
    renderFooter()
    renderPill()
  }

  /**
   * New events that match the filters: prepend them ("Tutto" at the top) or
   * count them in the pill. serverTotal: the API total (catch-up loads).
   */
  function deliver (fresh, more, serverTotal) {
    const list = fresh.filter((event) => !rows.has(event.id) && !pending.has(event.id) && event.id > newestId())
    if (serverTotal !== undefined) {
      total = Math.max(total, serverTotal)
      renderTotal()
    }
    if (!list.length) return
    list.sort((a, b) => b.id - a.id)
    if (pristine(applied) && !pending.size && !more && atTop()) {
      if (!items.length) clearList()
      prependItems(list)
      items = [...list, ...items]
      if (serverTotal === undefined) total += list.length
      trim(PAGE)
      renderTotal()
      renderFooter()
      return
    }
    const before = pending.size
    for (const event of list) pending.add(event.id)
    pendingMore = pendingMore || more
    renderPill()
    if (!before) announce(pillText.textContent.replace(' · Mostra', ''))
  }

  const resource = ctx.resource(async (signal) => {
    const filters = applied
    if (resetNext || !loadedOnce) {
      const page = await api.get('api/events', apiQuery(filters, { limit: PAGE }), { signal })
      return { kind: 'page', page, filters }
    }
    try {
      const page = await api.get('api/events', apiQuery(filters, { limit: CATCH_UP, after_id: newestId() || null }), { signal, quiet: true })
      return { kind: 'fresh', page, filters }
    } catch (error) {
      if (signal.aborted) throw error
      return { kind: 'fresh', page: null, filters } // keep the list as it is
    }
  }, {
    name: 'events',
    primary: true,
    onLoading: (busy) => {
      listEl.setAttribute('aria-busy', busy ? 'true' : 'false')
      if (busy && !loadedOnce && !listEl.querySelector('.smr-activity-skeleton')) renderSkeleton()
    },
    onData: (result) => {
      if (!result || result.filters !== applied) return // the filters changed: another load follows
      if (result.kind === 'page') {
        resetNext = false
        loadedOnce = true
        showPage(result.page)
        const late = buffered
        buffered = []
        if (late.length) onLive(late)
        return
      }
      if (!result.page) return
      deliver(Array.isArray(result.page.items) ? result.page.items : [], Boolean(result.page.has_more), Number(result.page.total) || 0)
    },
    onError: (error) => {
      resetNext = true
      loadedOnce = false
      items = []
      clearList()
      footer.hidden = true
      pillWrap.hidden = true
      listEl.replaceChildren(errorState(error, () => reload()))
    }
  })

  function reload () {
    resetNext = true
    buffered = []
    return resource.load({ force: true })
  }

  async function showNew () {
    pillWrap.hidden = true
    const loading = reload()
    listEl.closest('.smr-activity-card').scrollIntoView({ block: 'start' })
    await loading
    listEl.focus({ preventScroll: true })
  }

  async function loadMore () {
    if (!hasMore || nextBefore === null) return
    const mine = generation
    const filters = applied
    const page = await runAction(moreBtn, () => api.get('api/events', apiQuery(filters, { limit: PAGE, before_id: nextBefore })))
    if (!page || mine !== generation || filters !== applied) return
    const fresh = (Array.isArray(page.items) ? page.items : []).filter((event) => !rows.has(event.id))
    const first = fresh[0]
    items = [...items, ...fresh]
    appendItems(fresh)
    nextBefore = page.next_before_id ?? null
    hasMore = Boolean(page.has_more)
    total = Number(page.total) || total
    renderTotal()
    renderFooter()
    announce('Caricati ' + plural(fresh.length, 'evento', 'eventi'))
    if (moreBtn.hidden && first && rows.get(first.id)) rows.get(first.id).focus()
  }

  function onLive (events) {
    if (!applied) return
    if (!loadedOnce || resetNext) {
      buffered = buffered.concat(events).slice(-CATCH_UP) // bounded while a load fails
      return
    }
    deliver(events.filter((event) => matches(event, applied)), false)
  }
  ctx.onEvents(onLive)

  const onVisibility = () => {
    if (document.visibilityState === 'visible' && ctx.isVisible() && loadedOnce) resource.load({ background: true })
  }
  document.addEventListener('visibilitychange', onVisibility)

  return {
    show (route) {
      const next = parseFilters(route.query)
      if (!applied || !sameFilters(next, applied)) {
        const first = !applied
        applied = next
        syncControls()
        if (!first) reload()
      } else if (wasHidden && loadedOnce) {
        resource.load() // look for what happened while away
      }
      wasHidden = false
    },
    hide () {
      wasHidden = true
      typeDetails.open = false
    },
    dispose () {
      document.removeEventListener('pointerdown', onOutside)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }
}

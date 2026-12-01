/*
 * Chat e limiti (#/chats): which chats are active or blocked, the limits in
 * force, the recent refusals, and how to unblock.
 *
 * Query keys: q (chat id, or part of it), blocked=1, sort, order, page. The
 * pager of "Rifiuti recenti" is local. The nav badge of this view is the
 * number of blocked chats (blocked_total).
 */
import { get } from '../core/api.js'
import { chatLabel, toneBadge } from '../core/badges.js'
import { h, icon, internalLink, loadStylesheet } from '../core/dom.js'
import { switchField, searchField } from '../core/filters.js'
import { fmtNumber, fmtRateLimit, fmtWindow } from '../core/format.js'
import { LIMIT_SOURCE } from '../core/labels.js'
import { pageSizeSelect, pager } from '../core/pager.js'
import { href, setQuery } from '../core/router.js'
import { dataTable } from '../core/table.js'
import { getPref, setPref } from '../core/theme.js'
import { unlimitAll, unlimitChat } from './chats-actions.js'
import { blockedUntilBadge, linkCell, overlayButton, reasonBadge, requeueButton, timeCell } from './requests-common.js'

const SORTS = [
  { value: 'last_activity', label: 'Ultima attività' },
  { value: 'total', label: 'Richieste' },
  { value: 'failed', label: 'Fallite' },
  { value: 'refused_24h', label: 'Rifiutate 24 h' },
  { value: 'chat_id', label: 'ID chat' }
]
const DEFAULT_SORT = 'last_activity'
const CHAT_ID_RE = /^-?\d{1,19}$/
const PAGE_SIZES = [25, 50, 100]
const REFUSALS_PAGE = 25
const LIVE = ['rate_limit_changed', 'chat_unlimited', 'chat_unlimited_all', 'request_created', 'request_status', 'history_cleared', 'history_pruned']
// The chats table aggregates every request of every chat: the request events
// (one per request and status change) refresh its counters at most every
// COUNTERS_MS; the limit events reload it at once.
const LIMIT_LIVE = new Set(['rate_limit_changed', 'chat_unlimited', 'chat_unlimited_all', 'history_cleared', 'history_pruned'])
const COUNTER_LIVE = new Set(['request_created', 'request_status'])
const COUNTERS_MS = 15000
const SOURCE_TONE = { worker: 'success', worker_last_seen: 'warning', gui_config: 'secondary' }

function pageSizePref () {
  const n = Number(getPref('page-size', '25'))
  return PAGE_SIZES.includes(n) ? n : 25
}

function parseState (query) {
  const q = (query.get('q') || '').trim()
  const sort = (query.get('sort') || '').trim()
  const order = (query.get('order') || '').trim()
  const page = Number(query.get('page'))
  return {
    q: CHAT_ID_RE.test(q) ? q : '',
    blocked: query.get('blocked') === '1',
    sort: SORTS.some((item) => item.value === sort) ? sort : DEFAULT_SORT,
    order: order === 'asc' ? 'asc' : 'desc',
    page: Number.isInteger(page) && page >= 1 && page <= 1000000 ? page : 1
  }
}

function stateKey (state) {
  return JSON.stringify([state.q, state.blocked, state.sort, state.order, state.page])
}

/** The limits in force as plain sentences. */
export function limitSentences (limits) {
  const l = limits || {}
  const out = []
  const windows = Array.isArray(l.rate_limits) ? l.rate_limits : []
  if (!windows.length) out.push('Nessun limite di frequenza configurato')
  for (const item of windows) out.push('Al massimo ' + fmtRateLimit(item) + ' per chat')
  if (l.max_pending_per_chat) out.push('Al massimo ' + fmtNumber(l.max_pending_per_chat) + ' richieste in attesa per chat')
  if (l.duplicate_window_seconds) out.push('Duplicati rifiutati per ' + fmtWindow(l.duplicate_window_seconds))
  if (l.max_defer_seconds) out.push('Ritardo massimo ' + fmtWindow(l.max_defer_seconds) + ': oltre i limiti i link vengono differiti, poi rifiutati')
  return out
}

export default function createView (ctx) {
  loadStylesheet('static/views/requests.css')
  loadStylesheet('static/views/chats.css')
  ctx.root.classList.add('smr-vr', 'smr-chats')

  let state = parseState(ctx.route().query)
  let key = null
  let countersStale = false // request events since the last chats load (COUNTERS_MS)
  let pageSize = pageSizePref()
  let refusalsOffset = 0
  let maxAge = null

  const unlimitAllBtn = h('button', { type: 'button', id: 'unlimitAllBtn', class: 'btn btn-sm btn-outline-primary', disabled: true },
    icon('unlock'), h('span', { class: 'ms-1', text: 'Sblocca tutte…' }))
  unlimitAllBtn.addEventListener('click', async () => {
    const result = await unlimitAll({ button: unlimitAllBtn, maxAge })
    if (result !== undefined) reloadAll()
  })
  ctx.header({
    title: 'Chat e limiti',
    description: 'Quali chat sono attive o bloccate dai limiti, e come sbloccarle.',
    actions: [unlimitAllBtn]
  })

  // ------------------------------------------------------------ limits card
  const sourceSlot = h('span', { class: 'smr-limits-source' })
  const limitsList = h('ul', { class: 'smr-limits-list' })
  const limitsBody = h('div', { class: 'card-body' },
    h('div', { class: 'smr-card-head' }, h('h2', { class: 'smr-card-title', id: 'chatsLimitsTitle', text: 'Limiti attivi' }), sourceSlot),
    limitsList)
  const limitsCard = h('section', { class: 'card smr-card smr-section smr-limits-card', aria: { labelledby: 'chatsLimitsTitle' } }, limitsBody)

  const limits = ctx.resource((signal) => get('api/rate_limits', null, { signal, quiet: true }), {
    name: 'rate-limits',
    primary: true,
    coalesceMs: 1000,
    reloadOn: ['rate_limit_changed', 'chat_unlimited', 'chat_unlimited_all'],
    onData: (data) => {
      maxAge = typeof data.requeue_max_age_seconds === 'number' ? data.requeue_max_age_seconds : null
      const l = data.limits || {}
      const source = l.source
      sourceSlot.replaceChildren(source
        ? toneBadge('Fonte: ' + (Object.prototype.hasOwnProperty.call(LIMIT_SOURCE, source) ? LIMIT_SOURCE[source] : source), SOURCE_TONE[source] || 'secondary', 'info-circle')
        : '')
      limitsList.replaceChildren(...limitSentences(l).map((text) => h('li', null, icon('dot', { class: 'smr-limits-dot' }), h('span', { text }))))
    },
    onError: (error) => {
      sourceSlot.replaceChildren()
      limitsList.replaceChildren(h('li', { class: 'text-danger-emphasis', text: 'Limiti non disponibili: ' + (error.detail || error.message) }))
    }
  })

  // ------------------------------------------------------------- chat table
  const searchFeedback = h('div', { id: 'chatsSearchFeedback', class: 'invalid-feedback d-block', hidden: true, text: 'ID chat non valido' })
  let shownQ = ''
  const search = searchField({
    label: 'Cerca una chat',
    placeholder: 'ID chat, es. -1001',
    maxLength: 20,
    onInput: (value) => {
      const valid = !value || CHAT_ID_RE.test(value)
      search.input.classList.toggle('is-invalid', !valid)
      if (valid) search.input.removeAttribute('aria-invalid')
      else search.input.setAttribute('aria-invalid', 'true')
      searchFeedback.hidden = valid
      if (!valid || value === shownQ) return
      shownQ = value
      setQuery({ q: value || null, page: null }, { replace: true })
    }
  })
  search.input.setAttribute('aria-describedby', 'chatsSearchFeedback')
  search.append(searchFeedback)
  const blockedSwitch = switchField({
    label: 'Solo bloccate',
    checked: state.blocked,
    onChange: (checked) => setQuery({ blocked: checked ? '1' : null, page: null }, { replace: false })
  })
  const sortId = 'chatsSort'
  const sortSelect = h('select', { id: sortId, class: 'form-select form-select-sm' },
    ...SORTS.map((item) => h('option', { value: item.value, text: item.label })))
  sortSelect.addEventListener('change', () => setQuery({
    sort: sortSelect.value === DEFAULT_SORT ? null : sortSelect.value,
    order: null,
    page: null
  }, { replace: false }))
  const filters = h('div', { class: 'smr-chats-filters', role: 'search', aria: { label: 'Filtri delle chat' } },
    search,
    h('div', { class: 'smr-field' }, h('label', { class: 'form-label', for: sortId, text: 'Ordina per' }), sortSelect),
    blockedSwitch)

  const emptyTexts = {
    filtered: { title: 'Nessuna chat corrisponde ai filtri', text: 'Togli il filtro o cerca un altro ID.' },
    all: { title: 'Nessuna chat', text: 'Le chat compaiono qui dopo la prima richiesta.' }
  }
  const chatsEmpty = { icon: 'chat-square', ...emptyTexts.all } // read by dataTable at every render
  const table = dataTable({
    caption: 'Chat',
    columns: [
      { key: 'chat', label: 'Chat', sort: 'chat_id', render: (row) => chatLabel(row.chat_id, row.chat_type) },
      { key: 'total', label: 'Richieste', sort: 'total', align: 'end', render: (row) => fmtNumber(row.total) },
      { key: 'done', label: 'Completate', align: 'end', render: (row) => fmtNumber(row.done) },
      { key: 'failed', label: 'Fallite', sort: 'failed', align: 'end', render: (row) => fmtNumber(row.failed) },
      { key: 'refused_24h', label: 'Rifiutate 24 h', sort: 'refused_24h', align: 'end', render: (row) => fmtNumber(row.refused_24h) },
      { key: 'active', label: 'Attive', align: 'end', render: (row) => fmtNumber(row.active) },
      { key: 'last', label: 'Ultima attività', sort: 'last_activity', render: (row) => timeCell(row.last_request_at) },
      {
        key: 'limit',
        label: 'Limite',
        render: (row) => (row.blocked && row.blocked_until ? blockedUntilBadge(row.blocked_until) : toneBadge('Libera', 'secondary', 'unlock'))
      },
      { key: 'actions', label: '', render: chatActions }
    ],
    rowKey: (row) => row.chat_id,
    sort: { key: state.sort, order: state.order },
    onSort: (sort, order) => setQuery({ sort: sort === DEFAULT_SORT ? null : sort, order: order === 'desc' ? null : order, page: null }, { replace: false }),
    empty: chatsEmpty
  })
  table.el.classList.add('smr-chats-table')

  function chatActions (row) {
    const unlimit = row.blocked
      ? h('button', { type: 'button', class: 'btn btn-sm btn-outline-primary', aria: { label: 'Sblocca la chat ' + row.chat_id } }, icon('unlock'), ' Sblocca…')
      : null
    if (unlimit) {
      unlimit.addEventListener('click', async () => {
        const result = await unlimitChat(row.chat_id, { button: unlimit, maxAge })
        if (result !== undefined) reloadAll()
      })
    }
    return h('div', { class: 'smr-row-actions' },
      overlayButton('chat', row.chat_id, 'Dettagli', { ariaLabel: 'Dettagli della chat ' + row.chat_id, compact: true }),
      internalLink(href('requests', { chat_id: row.chat_id }), h('span', null, icon('list-ul'), h('span', { class: 'smr-btn-label', text: ' Richieste' })), {
        class: 'btn btn-sm btn-outline-secondary smr-compact-btn',
        title: 'Richieste della chat ' + row.chat_id,
        aria: { label: 'Richieste della chat ' + row.chat_id }
      }),
      unlimit)
  }

  const chatPages = pager({
    label: 'Pagine delle chat',
    onChange: (offset) => setQuery({ page: offset > 0 ? Math.floor(offset / pageSize) + 1 : null }, { replace: false })
  })
  const sizeSelect = pageSizeSelect({
    value: pageSize,
    onChange: (n) => {
      pageSize = n
      setPref('page-size', String(n))
      if (state.page > 1) setQuery({ page: null }, { replace: false })
      else chats.load({ force: true })
    }
  })

  const chatsCard = h('section', { class: 'card smr-card smr-section', aria: { labelledby: 'chatsTableTitle' } },
    h('div', { class: 'card-body' },
      h('h2', { class: 'smr-card-title', id: 'chatsTableTitle', text: 'Chat' }),
      filters,
      table.el,
      h('div', { class: 'smr-table-footer' }, chatPages.el, sizeSelect)))

  const chats = ctx.resource(async (signal) => {
    const loadKey = key
    const limit = pageSize
    const data = await get('api/chats', {
      limit,
      offset: (state.page - 1) * limit,
      q: state.q || null,
      blocked: state.blocked ? 1 : null,
      sort: state.sort,
      order: state.order
    }, { signal, quiet: true })
    return { key: loadKey, data }
  }, {
    name: 'chats',
    primary: true,
    coalesceMs: 1000,
    reloadOn: (event) => {
      if (LIMIT_LIVE.has(event.type)) return true
      if (COUNTER_LIVE.has(event.type)) countersStale = true
      return false
    },
    onLoading: (busy) => { if (busy) table.setLoading() },
    onData: (result) => {
      countersStale = false
      if (result.key !== key) return
      const data = result.data
      Object.assign(chatsEmpty, state.q || state.blocked ? emptyTexts.filtered : emptyTexts.all)
      table.setRows(data.items || [])
      chatPages.update({ total: data.total, offset: data.offset, limit: data.limit })
      chatPages.el.hidden = !data.total
      const blocked = Number(data.blocked_total) || 0
      unlimitAllBtn.disabled = blocked === 0
      unlimitAllBtn.title = blocked === 0 ? 'Nessuna chat è bloccata' : ''
      ctx.setNavBadge('chats', blocked || null, 'warning')
      if (!(data.items || []).length && data.total > 0 && data.offset > 0) {
        setQuery({ page: Math.max(1, Math.ceil(data.total / pageSize)) }, { replace: true })
      }
    },
    onError: (error) => table.setError(error, () => chats.load({ force: true }))
  })

  // -------------------------------------------------------- recent refusals
  const refusalsTable = dataTable({
    caption: 'Rifiuti recenti',
    columns: [
      { key: 'created_at', label: 'Data', render: (row) => timeCell(row.created_at) },
      { key: 'chat', label: 'Chat', render: (row) => chatLabel(row.chat_id, row.chat_type) },
      { key: 'url', label: 'Link', class: 'smr-col-link', render: (row) => linkCell(row, { description: false }) },
      { key: 'reason', label: 'Motivo', render: reasonBadge },
      {
        key: 'actions',
        label: '',
        render: (row) => h('div', { class: 'smr-row-actions' },
          overlayButton('request', row.id, 'Dettagli', { ariaLabel: 'Dettagli della richiesta ' + row.id, compact: true }),
          row.requeueable ? requeueButton(row, () => reloadAll(), { compact: true }) : null)
      }
    ],
    rowKey: (row) => row.id,
    empty: { icon: 'check2-circle', title: 'Nessun rifiuto', text: 'Nessuna richiesta è stata rifiutata dai limiti o come duplicato.' }
  })
  refusalsTable.el.classList.add('smr-refusals-table')
  const refusalPages = pager({
    label: 'Pagine dei rifiuti recenti',
    onChange: (offset) => {
      refusalsOffset = offset
      refusals.load({ force: true })
    }
  })
  const refusalsCard = h('section', { class: 'card smr-card smr-section', id: 'chatsRefusals', aria: { labelledby: 'chatsRefusalsTitle' } },
    h('div', { class: 'card-body' },
      h('h2', { class: 'smr-card-title', id: 'chatsRefusalsTitle', text: 'Rifiuti recenti' }),
      h('p', { class: 'smr-card-description text-body-secondary', text: 'Le richieste rifiutate dai limiti di frequenza o come duplicati, dalla più recente.' }),
      refusalsTable.el,
      refusalPages.el))

  const refusals = ctx.resource(async (signal) => {
    const offset = refusalsOffset
    const data = await get('api/requests', { status: 'rate_limited,duplicate', limit: REFUSALS_PAGE, offset }, { signal, quiet: true })
    return { offset, data }
  }, {
    name: 'recent-refusals',
    primary: true,
    coalesceMs: 1000,
    reloadOn: LIVE,
    onLoading: (busy) => { if (busy) refusalsTable.setLoading() },
    onData: (result) => {
      if (result.offset !== refusalsOffset) return
      const data = result.data
      refusalsTable.setRows(data.items || [])
      refusalPages.update({ total: data.total, offset: data.offset, limit: data.limit })
      refusalPages.el.hidden = !data.total
      if (!(data.items || []).length && data.total > 0 && data.offset > 0) {
        refusalsOffset = Math.max(0, (Math.ceil(data.total / REFUSALS_PAGE) - 1) * REFUSALS_PAGE)
        refusals.load({ force: true })
      }
    },
    onError: (error) => refusalsTable.setError(error, () => refusals.load({ force: true }))
  })

  ctx.root.append(limitsCard, chatsCard, refusalsCard)

  function reloadAll () {
    limits.load({ force: true })
    chats.load({ force: true })
    refusals.load({ force: true })
  }

  // a block ends by itself (no event): refresh the table now and then
  ctx.every(60000, () => chats.invalidate())
  ctx.every(COUNTERS_MS, () => { if (countersStale) chats.invalidate() })

  function apply (next) {
    state = next
    key = stateKey(next)
    if (state.q !== shownQ) {
      shownQ = state.q
      search.setValue(state.q)
      search.input.classList.remove('is-invalid')
      search.input.removeAttribute('aria-invalid')
      searchFeedback.hidden = true
    }
    blockedSwitch.setValue(state.blocked)
    sortSelect.value = state.sort
    table.setSort({ key: state.sort, order: state.order })
  }

  return {
    show (route) {
      const next = parseState(route.query)
      const size = pageSizePref()
      if (stateKey(next) === key && size === pageSize) {
        if (countersStale) chats.invalidate() // requests came in while away
        return
      }
      if (size !== pageSize) {
        pageSize = size
        sizeSelect.querySelector('select').value = String(size)
      }
      apply(next)
      chats.load({ force: true })
    }
  }
}

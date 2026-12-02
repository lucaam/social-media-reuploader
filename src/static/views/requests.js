/*
 * Richieste (#/requests): find any request, understand it, act in bulk.
 *
 * Every filter, the sort and the page live in the route query (shareable
 * URLs, working back button); the page size is a local preference
 * (smr-pref:page-size). Live updates refresh page 1 sorted by id desc with
 * no selection; anywhere else new requests only show the "N nuove
 * richieste · Aggiorna" pill, so rows never move under the user. Status
 * changes of the rows on screen refresh the page silently (the table keeps
 * selection and focus by row key).
 */
import { cancelSummary, requeueSummary, runAction } from '../core/actions.js'
import { downloadUrl, get, post } from '../core/api.js'
import { chatLabel, errorBadge, mediaLabel, requestLink, statusBadge } from '../core/badges.js'
import { confirmDialog } from '../core/dialog.js'
import { announce, h, icon, loadStylesheet } from '../core/dom.js'
import { fmtNumber, fmtSeconds } from '../core/format.js'
import { REQUEUEABLE, mediaMeta, statusMeta, versionLabel } from '../core/labels.js'
import { bindMenu } from '../core/menu.js'
import { pageSizeSelect, pager } from '../core/pager.js'
import { setQuery } from '../core/router.js'
import { dataTable } from '../core/table.js'
import { getPref, setPref } from '../core/theme.js'
import { linkCell, overlayButton, requeueButton, sizeText, timeCell } from './requests-common.js'
import {
  DEFAULT_ORDER, DEFAULT_SORT, clearedFilters, filterBar, filterParams, hasFilters, parseState, quickFilters, stateKey
} from './requests-filters.js'

const PAGE_SIZES = [25, 50, 100]
const LIVE_TYPES = new Set(['request_created', 'request_status', 'request_updated', 'queue_cleared', 'history_cleared', 'history_pruned'])

function pageSizePref () {
  const n = Number(getPref('page-size', '25'))
  return PAGE_SIZES.includes(n) ? n : 25
}

function plural (n, one, many) {
  return n === 1 ? one : fmtNumber(n) + ' ' + many
}

export default function createView (ctx) {
  loadStylesheet('static/views/requests.css')
  ctx.root.classList.add('smr-vr', 'smr-requests')

  let state = parseState(ctx.route().query)
  let key = null // stateKey of the state on screen
  let pageSize = pageSizePref()
  let onScreen = new Set()
  let total = 0
  let newCount = 0

  // ------------------------------------------------------------- export menu
  const exportMenu = buildExportMenu()
  ctx.header({
    title: 'Richieste',
    description: 'Cerca qualsiasi richiesta, capisci cosa è successo e agisci anche su più righe insieme.',
    actions: [exportMenu.el]
  })

  function buildExportMenu () {
    const menuId = 'requestsExportMenu'
    const noteId = 'requestsExportNote'
    let includeText = false
    const button = h('button', {
      type: 'button',
      id: 'requestsExportBtn',
      class: 'btn btn-sm btn-outline-secondary',
      aria: { haspopup: 'menu', controls: menuId }
    }, icon('download'), h('span', { class: 'ms-1', text: 'Esporta' }), icon('chevron-down', { class: 'ms-1 small' }))
    const link = (format, label, iconName) => h('a', {
      role: 'menuitem',
      href: 'api/requests/export',
      attrs: { download: '' },
      data: { format }
    }, icon(iconName), h('span', { text: label }))
    const csv = link('csv', 'CSV', 'filetype-csv')
    const json = link('json', 'JSON', 'filetype-json')
    const checkIcon = icon('square', { class: 'smr-check-icon' })
    const textItem = h('button', { type: 'button', role: 'menuitemcheckbox', aria: { checked: 'false' } },
      checkIcon, h('span', { text: 'Includi testo dei messaggi' }))
    textItem.addEventListener('click', (event) => {
      event.stopPropagation() // a checkbox: the menu stays open
      includeText = !includeText
      textItem.setAttribute('aria-checked', includeText ? 'true' : 'false')
      checkIcon.className = 'bi smr-check-icon bi-' + (includeText ? 'check-square-fill' : 'square')
      update()
    })
    const list = h('ul', {
      id: menuId,
      class: 'smr-menu-list smr-menu-end smr-export-menu',
      role: 'menu',
      hidden: true,
      aria: { label: 'Esporta le richieste filtrate', describedby: noteId }
    },
    h('li', { role: 'none' }, csv),
    h('li', { role: 'none' }, json),
    h('li', { role: 'separator', class: 'smr-menu-separator' }),
    h('li', { role: 'none' }, textItem),
    h('li', { role: 'none', id: noteId, class: 'smr-export-note', text: 'Le richieste filtrate, massimo 10.000 righe' }))
    function update () {
      const params = { ...filterParams(state), sort: state.sort, order: state.order, include_text: includeText ? 1 : null }
      csv.setAttribute('href', downloadUrl('api/requests/export', { format: 'csv', ...params }))
      json.setAttribute('href', downloadUrl('api/requests/export', { format: 'json', ...params }))
    }
    bindMenu(button, list, { onOpen: update })
    update()
    return { el: h('div', { class: 'smr-menu smr-export' }, button, list), update }
  }

  // ---------------------------------------------------------------- filters
  const filters = filterBar({
    onChange: (patch, opts) => setQuery(patch, { replace: opts.replace }),
    onReset: () => setQuery(clearedFilters(), { replace: false })
  })
  const quick = quickFilters({ onApply: (patch) => setQuery(patch, { replace: false }) })

  const requeueAllBtn = h('button', { type: 'button', id: 'requeueFilteredBtn', class: 'btn btn-sm btn-outline-primary', hidden: true },
    icon('arrow-counterclockwise'), h('span', { class: 'ms-1', text: 'Rimetti in coda tutte quelle filtrate…' }))
  requeueAllBtn.addEventListener('click', requeueFiltered)

  const livePill = h('button', { type: 'button', id: 'requestsLivePill', class: 'smr-live-pill', hidden: true })
  livePill.addEventListener('click', () => {
    newCount = 0
    renderPill()
    list.load({ force: true })
  })

  // ------------------------------------------------------------------ table
  const resetAction = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary' }, icon('x-circle'), ' Azzera filtri')
  resetAction.addEventListener('click', () => setQuery(clearedFilters(), { replace: false }))
  const empty = { icon: 'search', title: 'Nessuna richiesta corrisponde ai filtri', action: resetAction }

  const table = dataTable({
    caption: 'Richieste',
    columns: [
      { key: 'id', label: 'ID', sort: 'id', render: (row) => requestLink(row.id) },
      { key: 'created_at', label: 'Data', sort: 'created_at', render: (row) => timeCell(row.created_at) },
      { key: 'chat', label: 'Chat', render: (row) => chatLabel(row.chat_id, row.chat_type) },
      { key: 'url', label: 'Link', class: 'smr-col-link', render: (row) => linkCell(row) },
      {
        key: 'media',
        label: 'Tipo',
        render: (row) => {
          const label = mediaLabel(row.media_type)
          label.title = mediaMeta(row.media_type).label
          return label
        }
      },
      { key: 'status', label: 'Stato', render: statusCell },
      { key: 'size', label: 'Dimensioni', sort: 'final_size', align: 'end', class: 'smr-col-size', render: (row) => sizeText(row) },
      {
        key: 'duration',
        label: 'Durata',
        sort: 'duration',
        align: 'end',
        class: 'smr-nowrap',
        render: (row) => (row.processing_duration_seconds === null || row.processing_duration_seconds === undefined ? null : fmtSeconds(row.processing_duration_seconds))
      },
      { key: 'error', label: 'Errore', render: (row) => errorBadge(row.error_code) },
      { key: 'actions', label: '', render: rowActions }
    ],
    rowKey: (row) => row.id,
    selectable: (row) => Boolean(row.requeueable || row.cancellable),
    sort: { key: state.sort, order: state.order },
    onSort: (sortKey, order) => setQuery({
      sort: sortKey === DEFAULT_SORT ? null : sortKey,
      order: order === DEFAULT_ORDER ? null : order,
      page: null
    }, { replace: false }),
    empty
  })
  table.el.classList.add('smr-requests-table')

  // an outdated failure or refusal: a compact chip with the version that decided it
  function statusCell (row) {
    const badge = statusBadge(row.status, { deferred: row.deferred, notBefore: row.not_before })
    if (!row.outdated) return badge
    const version = versionLabel(row.processed_version || row.created_version)
    const now = versionLabel(row.current_version)
    const chip = h('span', {
      class: 'smr-version-chip',
      title: (version ? 'Versione ' + version : 'Versione non registrata') + (now ? ', ora ' + now : '') + ': le versioni più recenti potrebbero riuscirci',
      data: { outdated: 'true' }
    }, icon('clock-history'), h('span', { text: version || 'versione precedente' }))
    return h('div', { class: 'smr-status-cell' }, badge, chip)
  }

  function rowActions (row) {
    return h('div', { class: 'smr-row-actions' },
      overlayButton('request', row.id, 'Dettagli', { ariaLabel: 'Dettagli della richiesta ' + row.id, compact: true }),
      row.requeueable ? requeueButton(row, () => list.load({ force: true }), { compact: true }) : null)
  }

  const pages = pager({
    label: 'Pagine delle richieste',
    onChange: (offset) => setQuery({ page: offset > 0 ? Math.floor(offset / pageSize) + 1 : null }, { replace: false })
  })
  const sizeSelect = pageSizeSelect({
    value: pageSize,
    onChange: (n) => {
      pageSize = n
      setPref('page-size', String(n))
      if (state.page > 1) setQuery({ page: null }, { replace: false })
      else list.load({ force: true })
    }
  })

  // --------------------------------------------------------------- bulk bar
  const bulkCount = h('span', { class: 'smr-bulkbar-count', aria: { live: 'polite' } })
  const bulkRequeueText = h('span', { class: 'ms-1' })
  const bulkCancelText = h('span', { class: 'ms-1' })
  const bulkRequeue = h('button', { type: 'button', class: 'btn btn-sm btn-primary', id: 'bulkRequeueBtn' }, icon('arrow-counterclockwise'), bulkRequeueText)
  const bulkCancel = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger', id: 'bulkCancelBtn' }, icon('x-circle'), bulkCancelText)
  const bulkClear = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', id: 'bulkClearBtn' }, 'Deseleziona')
  const bulkbar = h('div', { class: 'smr-bulkbar smr-requests-bulkbar', hidden: true, role: 'region', aria: { label: 'Azioni sulle righe selezionate' } },
    bulkCount, h('div', { class: 'smr-bulkbar-actions' }, bulkRequeue, bulkCancel, bulkClear))

  function selectedOf (predicate) {
    return table.selectedRows().filter(predicate)
  }

  function updateBulk () {
    const rows = table.selectedRows()
    bulkbar.hidden = rows.length === 0
    bulkCount.textContent = rows.length === 1 ? '1 selezionata' : fmtNumber(rows.length) + ' selezionate'
    const requeueable = rows.filter((row) => row.requeueable).length
    const cancellable = rows.filter((row) => row.cancellable).length
    bulkRequeueText.textContent = 'Rimetti in coda (' + fmtNumber(requeueable) + ')'
    bulkCancelText.textContent = 'Annulla (' + fmtNumber(cancellable) + ')'
    if (bulkRequeue.dataset.busy !== '1') bulkRequeue.disabled = requeueable === 0
    if (bulkCancel.dataset.busy !== '1') bulkCancel.disabled = cancellable === 0
  }
  table.onSelectionChange(updateBulk)

  bulkRequeue.addEventListener('click', async () => {
    const ids = selectedOf((row) => row.requeueable).map((row) => row.id)
    if (!ids.length) return
    const result = await runAction(bulkRequeue, () => post('api/requests/requeue', { ids }), { success: requeueSummary, busyText: 'Rimessa in coda in corso' })
    if (result === undefined) return
    table.clearSelection()
    list.load({ force: true })
  })

  bulkCancel.addEventListener('click', async () => {
    const ids = selectedOf((row) => row.cancellable).map((row) => row.id)
    if (!ids.length) return
    const ok = await confirmDialog({
      title: ids.length === 1 ? 'Annullare 1 richiesta?' : 'Annullare ' + fmtNumber(ids.length) + ' richieste?',
      message: 'Le richieste in coda selezionate non verranno elaborate. Quelle già prese in carico dal worker vengono saltate.',
      confirmLabel: ids.length === 1 ? 'Annulla la richiesta' : 'Annulla le richieste',
      tone: 'danger'
    })
    if (!ok) return
    const result = await runAction(bulkCancel, () => post('api/requests/cancel', { ids }), { success: cancelSummary, busyText: 'Annullamento in corso' })
    if (result === undefined) return
    table.clearSelection()
    list.load({ force: true })
  })

  bulkClear.addEventListener('click', () => {
    table.clearSelection()
    announce('Selezione annullata')
  })

  // ------------------------------------------------------------- the layout
  ctx.root.append(
    filters.el,
    h('div', { class: 'smr-requests-toolbar' }, quick.el, h('div', { class: 'smr-requests-toolbar-actions' }, requeueAllBtn)),
    h('div', { class: 'smr-live-pill-wrap' }, livePill),
    h('div', { class: 'card smr-card smr-requests-card' },
      h('div', { class: 'card-body' },
        table.el,
        h('div', { class: 'smr-table-footer' }, pages.el, sizeSelect))),
    bulkbar)

  // ------------------------------------------------------------------- data
  function autoRefresh () {
    return state.page === 1 && state.sort === 'id' && state.order === 'desc' && table.selected().length === 0
  }

  function shouldReload (event) {
    const type = event && event.type
    if (!LIVE_TYPES.has(type)) return false
    if (!ctx.isVisible()) return true // hidden: just mark the list dirty
    if (type === 'history_cleared' || type === 'history_pruned') return true
    if (autoRefresh()) return true
    if (type === 'request_created') return false // counted by the pill
    if (type === 'queue_cleared') return Array.isArray(event.ids) && event.ids.some((id) => onScreen.has(Number(id)))
    return onScreen.has(Number(event.request_id))
  }

  function createdMatches (event) {
    const deferred = event.status === 'queued' && Boolean(event.not_before)
    if (state.status.length && !state.status.includes(event.status) && !(deferred && state.status.includes('deferred'))) return false
    if (state.chat_id && String(event.chat_id) !== state.chat_id) return false
    return true
  }

  ctx.onEvents((events) => {
    if (autoRefresh()) return
    const created = events.filter((event) => event.type === 'request_created' && createdMatches(event)).length
    if (!created) return
    newCount += created
    renderPill()
  })

  function renderPill () {
    const wasHidden = livePill.hidden
    livePill.hidden = newCount === 0
    if (!newCount) return
    const text = plural(newCount, '1 nuova richiesta', 'nuove richieste')
    livePill.replaceChildren(icon('arrow-up-circle'), h('span', { text: text + ' · ' }), h('strong', { text: 'Aggiorna' }))
    if (wasHidden) announce(text + ': premi Aggiorna per vederle')
  }

  const list = ctx.resource(async (signal) => {
    const loadKey = key
    const limit = pageSize
    const offset = (state.page - 1) * limit
    const data = await get('api/requests', { ...filterParams(state), sort: state.sort, order: state.order, limit, offset }, { signal, quiet: true })
    return { key: loadKey, data }
  }, {
    name: 'requests',
    primary: true,
    reloadOn: shouldReload,
    onLoading: (busy) => { if (busy) table.setLoading() },
    onData: (result) => {
      if (result.key !== key) return // the filters changed meanwhile: the rerun renders
      render(result.data)
    },
    onError: (err) => table.setError(err, () => list.load({ force: true }))
  })

  ctx.resource((signal) => get('api/requests/facets', null, { signal, quiet: true }), {
    name: 'request-facets',
    reloadOn: ['history_cleared', 'history_pruned'],
    onData: (data) => filters.setFacets(data || {})
  })

  function render (data) {
    total = Number(data.total) || 0
    onScreen = new Set((data.items || []).map((row) => Number(row.id)))
    empty.title = hasFilters(state) ? 'Nessuna richiesta corrisponde ai filtri' : 'Nessuna richiesta'
    empty.text = hasFilters(state) ? 'Prova a togliere qualche filtro.' : 'Le richieste compaiono qui quando qualcuno invia un link al bot.'
    empty.action = hasFilters(state) ? resetAction : null
    table.setRows(data.items || [])
    pages.update({ total, offset: data.offset, limit: data.limit })
    pages.el.hidden = total === 0
    newCount = 0
    renderPill()
    updateRequeueAll()
    exportMenu.update()
    if (!(data.items || []).length && total > 0 && data.offset > 0) {
      setQuery({ page: Math.max(1, Math.ceil(total / pageSize)) }, { replace: true })
    }
  }

  function updateRequeueAll () {
    const only = state.status.length === 1 ? state.status[0] : null
    requeueAllBtn.hidden = !(only && REQUEUEABLE.includes(only) && total > 0)
  }

  async function requeueFiltered () {
    const status = state.status[0]
    if (!status || !REQUEUEABLE.includes(status)) return
    const ok = await confirmDialog({
      title: 'Rimettere in coda le richieste filtrate?',
      message: 'Fino a 500 richieste «' + statusMeta(status).label + '» che corrispondono ai filtri (ora ' + fmtNumber(total) +
        ') verranno rimesse in coda. I link già in coda o già consegnati vengono saltati.',
      confirmLabel: 'Rimetti in coda'
    })
    if (!ok) return
    const params = filterParams(state)
    const body = { status }
    for (const name of ['q', 'site', 'media_type', 'error_code', 'processed_version', 'backend', 'created_from', 'created_to']) {
      if (params[name]) body[name] = params[name]
    }
    if (params.outdated) body.outdated = params.outdated === 'true'

    if (params.chat_id) body.chat_id = Number(params.chat_id)
    const result = await runAction(requeueAllBtn, () => post('api/requests/requeue', body), { success: requeueSummary, busyText: 'Rimessa in coda in corso' })
    if (result !== undefined) list.load({ force: true })
  }

  function apply (next) {
    state = next
    key = stateKey(next)
    total = 0 // unknown until the new page arrives
    filters.sync(state)
    quick.sync(state)
    table.setSort({ key: state.sort, order: state.order })
    newCount = 0
    renderPill()
    updateRequeueAll()
    exportMenu.update()
  }

  return {
    show (route) {
      const next = parseState(route.query)
      const size = pageSizePref() // may have changed in Sistema
      if (stateKey(next) === key && size === pageSize) return
      if (size !== pageSize) {
        pageSize = size
        sizeSelect.querySelector('select').value = String(size)
      }
      apply(next)
      list.load({ force: true })
    }
  }
}

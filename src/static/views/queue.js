/*
 * Coda: "what is running, what is waiting, what can I retry?"
 *
 * Data: GET api/queue?limit=100 (one primary resource, reloaded by live
 * events coalesced at 400 ms) plus the store key 'worker' (WebSocket worker
 * messages): the worker card and the stage steppers of the running jobs
 * follow it without reloading. Actions: POST api/requests/cancel (one
 * request or the selection), api/queue/cancel (everything or one chat) and
 * api/requests/requeue (one row or the rows shown in "Da riprovare").
 */
import { cancelSummary, requeueSummary, runAction } from '../core/actions.js'
import { get, post } from '../core/api.js'
import { chatLabel, errorBadge, requestLink, statusBadge, toneBadge, workerPill } from '../core/badges.js'
import { confirmDialog } from '../core/dialog.js'
import { emptyState, errorState, externalLink, h, icon, internalLink, loadStylesheet, timeEl } from '../core/dom.js'
import { fmtDate, fmtNumber, fmtSeconds, parseDate } from '../core/format.js'
import { REPORTED_STATE } from '../core/labels.js'
import { menuButton } from '../core/menu.js'
import { href, openOverlay } from '../core/router.js'
import * as store from '../core/state.js'
import { dataTable } from '../core/table.js'
import { stageStepper, stageText } from './queue-stepper.js'

const LIMIT = 100
const RELOAD_ON = ['request_created', 'request_status', 'queue_cleared', 'history_cleared', 'history_pruned']

function heartbeatTime (worker) {
  const d = worker && parseDate(worker.heartbeat_at)
  return d ? d.getTime() : -1
}

/** The newest of two worker summaries (the store one wins a tie). */
function newestWorker (a, b) {
  if (!a) return b || null
  if (!b) return a
  return heartbeatTime(b) > heartbeatTime(a) ? b : a
}

function elapsedText (startedMs) {
  const seconds = Math.max(0, Math.floor((Date.now() - startedMs) / 1000))
  return 'da ' + fmtSeconds(seconds)
}

/**
 * core/views.js moves the focus to the view's h1 right after show(); on the
 * first show the module loads asynchronously, so the user may already have
 * opened a menu or a dialog: give the focus back to it.
 */
function keepFocusInPopups () {
  const active = document.activeElement
  if (!active || typeof active.closest !== 'function' || !active.closest('[role=menu]:not([hidden]), dialog[open]')) return
  queueMicrotask(() => {
    if (active.isConnected && document.activeElement !== active) active.focus()
  })
}

export default function createView (ctx) {
  loadStylesheet('static/views/queue.css')
  ctx.root.classList.add('smr-queue')

  let lastData = null
  let nextDue = null // ms: when the first deferred row becomes due (no event marks it)
  const runningNodes = new Map() // request id -> { stepper, stale, status, elapsed, started }

  // ---------------------------------------------------------------- header
  const cancelAllBtn = h('button', {
    type: 'button',
    class: 'btn btn-sm btn-outline-danger',
    disabled: true,
    data: { action: 'cancel-all' }
  }, icon('x-circle'), h('span', { class: 'ms-1', text: 'Annulla tutta la coda…' }))
  ctx.header({
    title: 'Coda',
    description: 'Cosa è in esecuzione, cosa aspetta e cosa si può riprovare.',
    actions: [cancelAllBtn]
  })

  function sectionCard (key, title, o) {
    const opts = o || {}
    const titleId = 'queue-' + key + '-title'
    const count = h('span', { class: 'smr-badge tone-secondary smr-count', hidden: true, data: { count: key } })
    const description = opts.description ? h('p', { class: 'smr-card-description text-body-secondary', text: opts.description }) : null
    const actions = h('div', { class: 'smr-card-actions' }, ...(opts.actions || []))
    const body = h('div', { class: 'smr-card-content' })
    const el = h('section', { class: ['card', 'smr-card', opts.class], aria: { labelledby: titleId }, data: { section: key } },
      h('div', { class: 'card-body' },
        h('div', { class: 'smr-card-head' },
          h('div', { class: 'smr-card-heading' },
            h('h2', { id: titleId, class: 'smr-card-title' }, h('span', { text: title }), ' ', count),
            description),
          actions),
        body))
    return {
      el,
      body,
      setCount (value) {
        count.hidden = value === null || value === undefined
        count.textContent = value === null || value === undefined ? '' : fmtNumber(value)
      }
    }
  }

  // ---------------------------------------------------------------- worker
  const workerCard = sectionCard('worker', 'Worker', { class: 'h-100' })
  const workerList = h('dl', { class: 'smr-worker-dl' })
  workerCard.body.append(workerList)

  function renderWorker (worker) {
    if (!worker) {
      workerList.replaceChildren(h('div', { class: 'smr-worker-item' },
        h('dt', { text: 'Stato' }), h('dd', null, h('span', { class: 'smr-skeleton', aria: { hidden: 'true' } }))))
      return
    }
    const w = worker
    const row = (label, value, field) => [h('div', { class: 'smr-worker-item' },
      h('dt', { text: label }),
      h('dd', { data: { field } }, value === null || value === undefined || value === '' ? '—' : value))]
    const reported = w.reported_state
      ? (Object.prototype.hasOwnProperty.call(REPORTED_STATE, w.reported_state) ? REPORTED_STATE[w.reported_state] : String(w.reported_state))
      : null
    workerList.replaceChildren(
      ...row('Stato', workerPill(worker), 'state'),
      ...row('Ultimo segnale', w.heartbeat_at ? timeEl(w.heartbeat_at) : 'nessun segnale', 'heartbeat'),
      ...row('Avviato', w.started_at ? timeEl(w.started_at) : null, 'started'),
      ...row('Versione', w.version ? h('span', { class: 'smr-mono', text: w.version }) : null, 'version'),
      ...row('PID', w.pid ? h('span', { class: 'smr-mono', text: String(w.pid) }) : null, 'pid'),
      ...row('Modalità', w.mode || null, 'mode'),
      ...row('Worker paralleli', w.workers === null || w.workers === undefined ? null : fmtNumber(w.workers), 'workers'),
      ...row('Stato riportato', reported, 'reported'))
  }

  // --------------------------------------------------------------- running
  const runningCard = sectionCard('running', 'In esecuzione', { class: 'h-100' })
  const runningList = h('ul', { class: 'smr-running-list' })
  runningCard.body.append(runningList)

  function detailsButton (row) {
    return h('button', {
      type: 'button',
      class: 'btn btn-sm btn-outline-secondary',
      aria: { label: 'Dettagli della richiesta #' + row.id },
      on: { click: () => openOverlay('request', row.id) }
    }, 'Dettagli')
  }

  function workerStage (worker, id) {
    const items = worker && Array.isArray(worker.running) ? worker.running : []
    return items.find((item) => item && item.request_id === id) || null
  }

  function renderRunning (rows, worker) {
    runningNodes.clear()
    if (!rows.length) {
      runningList.replaceChildren(h('li', { class: 'smr-running-empty' }, emptyState({ icon: 'cpu', title: 'Nessun job in esecuzione' })))
      return
    }
    const stale = worker ? worker.state !== 'online' : rows.some((row) => row.stale)
    runningList.replaceChildren(...rows.map((row) => {
      const info = workerStage(worker, row.id)
      const stage = info ? info.stage : row.stage
      const stepper = stageStepper({ stage, status: row.status, label: 'Fasi della richiesta #' + row.id })
      const staleBadge = toneBadge('worker non attivo', 'warning', 'exclamation-triangle')
      staleBadge.classList.add('smr-stale')
      staleBadge.hidden = !stale
      const startedIso = row.processing_started_at || (info && info.started_at) || row.updated_at
      const startedDate = parseDate(startedIso)
      const elapsed = h('span', {
        class: 'smr-elapsed',
        title: startedDate ? 'Iniziata ' + fmtDate(startedIso) : null,
        text: startedDate ? elapsedText(startedDate.getTime()) : ''
      })
      const stageLabel = h('span', { class: 'smr-stage-text', text: stageText(stage, row.status) })
      runningNodes.set(row.id, { stepper, staleBadge, status: row.status, elapsed, started: startedDate ? startedDate.getTime() : null, stageLabel })
      return h('li', { class: 'smr-running-item', data: { key: String(row.id) } },
        h('div', { class: 'smr-running-head' },
          requestLink(row.id),
          statusBadge(row.status),
          staleBadge,
          h('span', { class: 'smr-running-time' }, icon('stopwatch'), ' ', elapsed),
          h('span', { class: 'smr-running-actions' }, detailsButton(row))),
        h('div', { class: 'smr-running-meta' },
          chatLabel(row.chat_id, row.chat_type),
          h('span', { class: 'smr-running-url' }, externalLink(row.url, { pii: true, maxLength: 60 })),
          h('span', { class: 'text-body-secondary' }, 'fase: ', stageLabel)),
        stepper.el)
    }))
  }

  function updateRunning (worker) {
    if (!worker) return
    const stale = worker.state !== 'online'
    for (const [id, node] of runningNodes) {
      const info = workerStage(worker, id)
      if (info) {
        node.stepper.update(info.stage, node.status)
        node.stageLabel.textContent = stageText(info.stage, node.status)
      }
      node.staleBadge.hidden = !stale
    }
  }

  function tick () {
    for (const node of runningNodes.values()) {
      if (node.started !== null) node.elapsed.textContent = elapsedText(node.started)
    }
    // a deferred row that is due moves to "In coda" (nothing in the log says so)
    if (nextDue !== null && Date.now() >= nextDue) {
      nextDue = null
      queue.invalidate()
    }
  }

  // ------------------------------------------------- queued and deferred
  /**
   * core/menu.js positions its list absolutely, so inside the scrolling
   * table wrapper it would be clipped: while open, the list is fixed next
   * to its button (above it when there is no room below).
   */
  function floatingMenu (wrapper) {
    const button = wrapper.querySelector('button')
    const list = wrapper.querySelector('[role=menu]')
    if (!button || !list) return wrapper
    const place = () => {
      if (list.hidden || !button.isConnected) return
      const rect = button.getBoundingClientRect()
      const height = list.offsetHeight
      const below = rect.bottom + 4
      list.style.top = (below + height > window.innerHeight && rect.top - height - 4 > 0 ? rect.top - height - 4 : below) + 'px'
      list.style.right = Math.max(4, document.documentElement.clientWidth - rect.right) + 'px'
    }
    list.classList.add('smr-menu-floating')
    new MutationObserver(() => {
      if (list.hidden) {
        window.removeEventListener('scroll', place, true)
        window.removeEventListener('resize', place)
      } else {
        place()
        window.addEventListener('scroll', place, { capture: true, passive: true })
        window.addEventListener('resize', place)
      }
    }).observe(list, { attributes: true, attributeFilter: ['hidden'] })
    return wrapper
  }

  function rowActions (row) {
    const cancel = h('button', {
      type: 'button',
      class: 'btn btn-sm btn-outline-danger',
      aria: { label: 'Annulla la richiesta #' + row.id },
      data: { action: 'cancel' }
    }, 'Annulla')
    cancel.addEventListener('click', () => cancelOne(row, cancel))
    let more = null
    if (row.chat_id !== null && row.chat_id !== undefined) {
      more = floatingMenu(menuButton({
        ariaLabel: 'Altre azioni per la richiesta #' + row.id,
        icon: 'three-dots',
        align: 'end',
        items: [{
          label: 'Annulla la coda della chat…',
          icon: 'x-circle',
          danger: true,
          onSelect: () => cancelChat(row.chat_id, more.querySelector('button'))
        }]
      }))
    }
    return h('div', { class: 'smr-row-actions' }, detailsButton(row), cancel, more)
  }

  function pendingColumns (deferred) {
    return [
      { key: 'position', label: 'Posizione', class: 'smr-col-position', render: (row) => h('span', { class: 'smr-position', text: fmtNumber(row.position) }) },
      { key: 'id', label: 'ID', render: (row) => requestLink(row.id) },
      { key: 'chat', label: 'Chat', render: (row) => chatLabel(row.chat_id, row.chat_type) },
      { key: 'url', label: 'Link', render: (row) => externalLink(row.url, { pii: true }) },
      { key: 'created', label: 'Ricevuta', render: (row) => timeEl(row.created_at) },
      deferred ? { key: 'not_before', label: 'Parte', render: (row) => timeEl(row.not_before) } : null,
      { key: 'actions', label: '', render: rowActions }
    ].filter(Boolean)
  }

  const queuedTable = dataTable({
    caption: 'Richieste in coda, dalla prima che verrà elaborata',
    columns: pendingColumns(false),
    rowKey: (row) => row.id,
    selectable: (row) => row.cancellable !== false,
    empty: { icon: 'inbox', title: 'La coda è vuota' }
  })
  const deferredTable = dataTable({
    caption: 'Richieste differite, dalla prima che partirà',
    columns: pendingColumns(true),
    rowKey: (row) => row.id,
    selectable: (row) => row.cancellable !== false,
    empty: { icon: 'calendar-check', title: 'Nessuna richiesta differita' }
  })
  const queuedNote = h('p', { class: 'smr-table-note text-body-secondary', hidden: true })
  const deferredNote = h('p', { class: 'smr-table-note text-body-secondary', hidden: true })
  const queuedCard = sectionCard('queued', 'In coda', { description: 'In ordine di elaborazione: la prima riga è la prossima.' })
  queuedCard.body.append(queuedTable.el, queuedNote)
  const deferredCard = sectionCard('deferred', 'Differite', { description: "Rimandate dal limite di frequenza: partono all'orario indicato." })
  deferredCard.body.append(deferredTable.el, deferredNote)

  const bulkText = h('span', { class: 'smr-bulkbar-text' })
  const bulkCancel = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger', data: { action: 'cancel-selected' } })
  const bulkClear = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary', text: 'Deseleziona' })
  const bulkbar = h('div', { class: 'smr-bulkbar', role: 'region', hidden: true, aria: { label: 'Azioni sulle richieste selezionate' } },
    bulkText, h('div', { class: 'smr-bulkbar-actions' }, bulkCancel, bulkClear))

  function selectedIds () {
    return [...queuedTable.selected(), ...deferredTable.selected()]
  }

  function renderBulk () {
    const n = selectedIds().length
    bulkbar.hidden = n === 0
    bulkText.textContent = n === 1 ? '1 richiesta selezionata' : fmtNumber(n) + ' richieste selezionate'
    bulkCancel.replaceChildren(icon('x-circle'), h('span', { class: 'ms-1', text: 'Annulla selezionate (' + fmtNumber(n) + ')' }))
  }
  queuedTable.onSelectionChange(renderBulk)
  deferredTable.onSelectionChange(renderBulk)
  bulkClear.addEventListener('click', () => {
    queuedTable.clearSelection()
    deferredTable.clearSelection()
  })

  // ---------------------------------------------------------------- retry
  const requeueAllBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-primary', hidden: true, data: { action: 'requeue-shown' } })
  const failedLink = internalLink(href('requests', { status: 'failed' }), [h('span', { text: 'Vedi tutte le fallite' }), icon('arrow-right', { class: 'ms-1' })], { class: 'btn btn-sm btn-link' })
  const retryTable = dataTable({
    caption: 'Richieste fallite o rifiutate più recenti',
    columns: [
      { key: 'id', label: 'ID', render: (row) => requestLink(row.id) },
      { key: 'status', label: 'Stato', render: (row) => statusBadge(row.status) },
      { key: 'chat', label: 'Chat', render: (row) => chatLabel(row.chat_id, row.chat_type) },
      { key: 'url', label: 'Link', render: (row) => externalLink(row.url, { pii: true }) },
      { key: 'when', label: 'Quando', render: (row) => timeEl(row.updated_at || row.created_at) },
      { key: 'error', label: 'Errore', render: (row) => errorBadge(row.error_code) },
      {
        key: 'actions',
        label: '',
        render: (row) => {
          const requeue = row.requeueable
            ? h('button', {
              type: 'button',
              class: 'btn btn-sm btn-outline-primary',
              aria: { label: 'Rimetti in coda la richiesta #' + row.id },
              data: { action: 'requeue' }
            }, 'Rimetti in coda')
            : null
          if (requeue) requeue.addEventListener('click', () => requeueOne(row, requeue))
          return h('div', { class: 'smr-row-actions' }, requeue)
        }
      }
    ],
    rowKey: (row) => row.id,
    empty: { icon: 'emoji-smile', title: 'Niente da riprovare' }
  })
  const retryCard = sectionCard('retryable', 'Da riprovare', {
    description: 'Le richieste fallite o rifiutate più recenti (al massimo 20).',
    actions: [requeueAllBtn, failedLink]
  })
  retryCard.body.append(retryTable.el)

  function retryIds () {
    return ((lastData && lastData.retryable) || []).filter((row) => row.requeueable).map((row) => row.id)
  }

  function renderRequeueAll () {
    const n = retryIds().length
    requeueAllBtn.hidden = n === 0
    requeueAllBtn.replaceChildren(icon('arrow-counterclockwise'),
      h('span', { class: 'ms-1', text: n === 1 ? 'Rimetti in coda questa richiesta…' : 'Rimetti in coda queste ' + fmtNumber(n) + '…' }))
  }

  // --------------------------------------------------------------- layout
  const errorBox = h('div', { class: 'smr-queue-error', hidden: true })
  const content = h('div', { class: 'smr-queue-body' },
    h('div', { class: 'row g-3 smr-section' },
      h('div', { class: 'col-12 col-xxl-4' }, workerCard.el),
      h('div', { class: 'col-12 col-xxl-8' }, runningCard.el)),
    h('div', { class: 'smr-section smr-queue-pending' }, queuedCard.el, deferredCard.el, bulkbar),
    h('div', { class: 'smr-section' }, retryCard.el))
  ctx.root.append(errorBox, content)

  function positions (rows) {
    return (rows || []).map((row, index) => ({ ...row, position: index + 1 }))
  }

  function tableNote (node, shown, total, what) {
    node.hidden = !(total > shown)
    node.textContent = total > shown ? 'Sono mostrate le prime ' + fmtNumber(shown) + ' di ' + fmtNumber(total) + ' ' + what + '.' : ''
  }

  function render (data) {
    lastData = data
    const counts = data.counts || {}
    const pending = (Number(counts.queued) || 0) + (Number(counts.deferred) || 0)
    if (cancelAllBtn.dataset.busy !== '1') cancelAllBtn.disabled = pending === 0
    const worker = newestWorker(store.get('worker'), data.worker)
    renderWorker(worker)
    renderRunning(data.running || [], worker)
    queuedTable.setRows(positions(data.queued))
    deferredTable.setRows(positions(data.deferred))
    retryTable.setRows(data.retryable || [])
    runningCard.setCount(Number(counts.running) || (data.running || []).length)
    queuedCard.setCount(Number(counts.queued) || 0)
    deferredCard.setCount(Number(counts.deferred) || 0)
    retryCard.setCount((data.retryable || []).length)
    tableNote(queuedNote, (data.queued || []).length, Number(counts.queued) || 0, 'richieste in coda')
    tableNote(deferredNote, (data.deferred || []).length, Number(counts.deferred) || 0, 'richieste differite')
    renderRequeueAll()
    renderBulk()
    const due = (data.deferred || []).map((item) => parseDate(item.not_before)).filter(Boolean).map((d) => d.getTime())
    nextDue = due.length ? Math.min(...due) + 1000 : null
  }

  const queue = ctx.resource((signal) => get('api/queue', { limit: LIMIT }, { signal }), {
    name: 'queue',
    primary: true,
    reloadOn: RELOAD_ON,
    coalesceMs: 400,
    onLoading: (busy) => {
      if (busy) {
        queuedTable.setLoading()
        deferredTable.setLoading()
        retryTable.setLoading()
      }
      content.setAttribute('aria-busy', busy ? 'true' : 'false')
    },
    onData: (data) => {
      errorBox.hidden = true
      errorBox.replaceChildren()
      content.hidden = false
      render(data)
    },
    onError: (err) => {
      errorBox.replaceChildren(errorState(err, () => queue.load({ force: true })))
      errorBox.hidden = false
      content.hidden = !lastData
    }
  })
  const reload = () => queue.load({ force: true })

  // -------------------------------------------------------------- actions
  async function cancelOne (row, button) {
    const ok = await confirmDialog({
      title: 'Annullare la richiesta #' + row.id + '?',
      message: 'La richiesta non verrà elaborata; potrai rimetterla in coda in seguito.',
      confirmLabel: 'Annulla la richiesta',
      tone: 'danger'
    })
    if (!ok) return
    await runAction(button, () => post('api/requests/cancel', { ids: [row.id] }), { success: cancelSummary, busyText: 'Annullamento in corso' })
    await reload()
  }

  async function cancelChat (chatId, button) {
    const ok = await confirmDialog({
      title: 'Annullare la coda della chat?',
      message: 'Tutte le richieste in coda o differite della chat ' + chatId + ' verranno annullate. I job già in esecuzione non vengono interrotti.',
      confirmLabel: 'Annulla la coda della chat',
      tone: 'danger'
    })
    if (!ok) return
    await runAction(button, () => post('api/queue/cancel', { chat_id: chatId }), { success: cancelSummary, busyText: 'Annullamento in corso' })
    await reload()
  }

  bulkCancel.addEventListener('click', async () => {
    const ids = selectedIds()
    if (!ids.length) return
    const one = ids.length === 1
    const ok = await confirmDialog({
      title: one ? 'Annullare la richiesta selezionata?' : 'Annullare le richieste selezionate?',
      message: one ? '1 richiesta in coda verrà annullata.' : fmtNumber(ids.length) + ' richieste in coda verranno annullate.',
      confirmLabel: one ? 'Annulla la richiesta' : 'Annulla le richieste',
      tone: 'danger'
    })
    if (!ok) return
    const result = await runAction(bulkCancel, () => post('api/requests/cancel', { ids }), { success: cancelSummary, busyText: 'Annullamento in corso' })
    if (result) {
      queuedTable.clearSelection()
      deferredTable.clearSelection()
    }
    await reload()
  })

  cancelAllBtn.addEventListener('click', async () => {
    const counts = (lastData && lastData.counts) || {}
    const n = (Number(counts.queued) || 0) + (Number(counts.deferred) || 0)
    const ok = await confirmDialog({
      title: 'Annullare tutta la coda?',
      message: n === 1 ? '1 richiesta in coda o differita verrà annullata.' : fmtNumber(n) + ' richieste in coda o differite verranno annullate.',
      confirmLabel: 'Annulla la coda',
      tone: 'danger'
    })
    if (!ok) return
    await runAction(cancelAllBtn, () => post('api/queue/cancel', {}), { success: cancelSummary, busyText: 'Annullamento in corso' })
    await reload()
  })

  async function requeueOne (row, button) {
    await runAction(button, () => post('api/requests/requeue', { ids: [row.id] }), { success: requeueSummary, busyText: 'Rimessa in coda in corso' })
    await reload()
  }

  requeueAllBtn.addEventListener('click', async () => {
    const ids = retryIds()
    if (!ids.length) return
    const one = ids.length === 1
    const ok = await confirmDialog({
      title: one ? 'Rimettere in coda questa richiesta?' : 'Rimettere in coda queste ' + fmtNumber(ids.length) + ' richieste?',
      message: (one ? 'La richiesta fallita o rifiutata mostrata qui verrà rimessa in coda.' : 'Le ' + fmtNumber(ids.length) + ' richieste fallite o rifiutate mostrate qui verranno rimesse in coda.') +
        ' I link già in coda o già consegnati vengono saltati.',
      confirmLabel: 'Rimetti in coda'
    })
    if (!ok) return
    await runAction(requeueAllBtn, () => post('api/requests/requeue', { ids }), { success: requeueSummary, busyText: 'Rimessa in coda in corso' })
    await reload()
  })

  // ----------------------------------------------------------------- live
  renderWorker(store.get('worker'))
  renderRunning([], null)
  runningList.replaceChildren(h('li', { class: 'smr-running-loading' }, h('span', { class: 'smr-skeleton', aria: { hidden: 'true' } })))
  ctx.onWorker((worker) => {
    renderWorker(worker)
    updateRunning(worker)
  })
  ctx.every(1000, tick)

  return {
    show () {
      keepFocusInPopups()
    },
    dispose () {
      runningNodes.clear()
    }
  }
}

/*
 * Data tables: sortable headers (<button> in <th aria-sort>), row selection,
 * skeleton / busy / error / empty states, and the stacked-card layout on
 * phones (every <td> carries data-label, see app.css).
 */
import { emptyState, errorState, h, icon, skeletonRows } from './dom.js'

const ARIA_SORT = { asc: 'ascending', desc: 'descending' }

/**
 * o: { caption, columns: [{ key, label, sort?, align?, class?, render(row),
 * mobileHidden? }], rowKey(row), selectable (bool | row => bool), sort: {
 * key, order } | null, onSort(key, order), empty: { icon, title, text,
 * action } }.
 */
export function dataTable (o) {
  const columns = o.columns || []
  const selectable = Boolean(o.selectable)
  const canSelect = typeof o.selectable === 'function' ? o.selectable : () => selectable
  const listeners = new Set()
  let rows = []
  let rowsByKey = new Map()
  const selection = new Map() // String(key) -> original key
  let sort = o.sort || null
  let hadRows = false

  const table = h('table', { class: 'table table-sm table-hover align-middle smr-table' })
  table.append(h('caption', { class: 'visually-hidden', text: o.caption }))
  const headRow = h('tr')
  let selectAll = null
  if (selectable) {
    selectAll = h('input', { type: 'checkbox', class: 'form-check-input', aria: { label: 'Seleziona tutte' } })
    selectAll.addEventListener('change', () => {
      for (const row of rows) {
        if (!canSelect(row)) continue
        const key = o.rowKey(row)
        if (selectAll.checked) selection.set(String(key), key)
        else selection.delete(String(key))
      }
      syncChecks()
      notify()
    })
    headRow.append(h('th', { class: 'smr-col-select', attrs: { scope: 'col' } }, selectAll))
  }
  const sortHeaders = []
  for (const column of columns) {
    const th = h('th', {
      class: [column.class, column.align === 'end' ? 'text-end' : null, column.mobileHidden ? 'smr-mobile-hidden' : null],
      attrs: { scope: 'col' }
    })
    if (column.sort) {
      const indicator = icon('arrow-down-up', { class: 'smr-sort-icon' })
      const btn = h('button', { type: 'button', class: 'smr-sort' }, h('span', { text: column.label }), indicator)
      btn.addEventListener('click', () => {
        const order = sort && sort.key === column.sort && sort.order === 'desc' ? 'asc' : 'desc'
        setSort({ key: column.sort, order })
        if (o.onSort) o.onSort(column.sort, order)
      })
      th.append(btn)
      sortHeaders.push({ column, th, indicator })
    } else if (column.label) {
      th.append(document.createTextNode(column.label))
    } else {
      th.append(h('span', { class: 'visually-hidden', text: 'Azioni' }))
    }
    headRow.append(th)
  }
  table.append(h('thead', null, headRow))
  const tbody = h('tbody')
  table.append(tbody)
  const el = h('div', { class: 'table-responsive smr-table-wrap' }, table)
  const width = columns.length + (selectable ? 1 : 0)

  function setSort (value) {
    sort = value
    for (const { column, th, indicator } of sortHeaders) {
      const active = sort && sort.key === column.sort
      if (active) th.setAttribute('aria-sort', ARIA_SORT[sort.order] || 'none')
      else th.removeAttribute('aria-sort')
      indicator.className = 'bi smr-sort-icon bi-' + (active ? (sort.order === 'asc' ? 'sort-up' : 'sort-down') : 'arrow-down-up')
    }
  }
  setSort(sort)

  function notify () {
    const keys = [...selection.values()]
    for (const fn of [...listeners]) fn(keys)
  }

  function syncChecks () {
    for (const check of tbody.querySelectorAll('input[data-row-key]')) {
      check.checked = selection.has(check.dataset.rowKey)
      const tr = check.closest('tr')
      if (tr) tr.classList.toggle('table-active', check.checked)
    }
    if (selectAll) {
      const selectableRows = rows.filter((row) => canSelect(row))
      const chosen = selectableRows.filter((row) => selection.has(String(o.rowKey(row)))).length
      selectAll.checked = selectableRows.length > 0 && chosen === selectableRows.length
      selectAll.indeterminate = chosen > 0 && chosen < selectableRows.length
      selectAll.disabled = selectableRows.length === 0
    }
  }

  function fullRow (node) {
    return h('tr', { class: 'smr-table-message' }, h('td', { attrs: { colspan: width }, data: { label: '' } }, node))
  }

  function renderCell (column, row) {
    let content
    try {
      content = column.render(row)
    } catch (error) {
      console.error('Cell ' + column.key + ' failed', error)
      content = '—'
    }
    const td = h('td', {
      class: [column.class, column.align === 'end' ? 'text-end' : null, column.mobileHidden ? 'smr-mobile-hidden' : null,
        column.label ? null : 'smr-cell-actions'],
      data: { label: column.label || '', col: column.key }
    })
    if (content === null || content === undefined || content === '') td.append(document.createTextNode('—'))
    else if (content instanceof Node) td.append(content)
    else td.append(document.createTextNode(String(content)))
    return td
  }

  const CELL_FOCUSABLE = 'a[href], button, input, select, [tabindex]'

  function focusInfo () {
    const active = document.activeElement
    if (!active || !tbody.contains(active)) return null
    const tr = active.closest('tr[data-key]')
    const td = active.closest('td')
    if (!tr || !td) return null
    // the same control of the cell (a cell may hold several buttons)
    const item = [...td.querySelectorAll(CELL_FOCUSABLE)].indexOf(active)
    return { key: tr.dataset.key, cell: [...tr.children].indexOf(td), item: Math.max(0, item) }
  }

  function restoreFocus (info) {
    if (!info) return
    const tr = [...tbody.querySelectorAll('tr[data-key]')].find((row) => row.dataset.key === info.key)
    const td = tr && tr.children[info.cell]
    const items = td ? [...td.querySelectorAll(CELL_FOCUSABLE)] : []
    const target = items[info.item] || items[0]
    if (target) target.focus()
  }

  return {
    el,
    setRows (next) {
      const info = focusInfo()
      rows = Array.isArray(next) ? next : []
      rowsByKey = new Map(rows.map((row) => [String(o.rowKey(row)), row]))
      for (const key of [...selection.keys()]) {
        const row = rowsByKey.get(key)
        if (!row || !canSelect(row)) selection.delete(key)
      }
      const fragment = []
      if (!rows.length) {
        const empty = o.empty || { title: 'Nessun dato' }
        fragment.push(fullRow(emptyState(empty)))
      }
      for (const row of rows) {
        const key = String(o.rowKey(row))
        const tr = h('tr', { data: { key } })
        if (selectable) {
          const td = h('td', { class: 'smr-col-select', data: { label: '' } })
          if (canSelect(row)) {
            const check = h('input', {
              type: 'checkbox',
              class: 'form-check-input',
              aria: { label: 'Seleziona la riga ' + key },
              data: { 'row-key': key }
            })
            check.addEventListener('change', () => {
              if (check.checked) selection.set(key, o.rowKey(row))
              else selection.delete(key)
              syncChecks()
              notify()
            })
            td.append(check)
          }
          tr.append(td)
        }
        for (const column of columns) tr.append(renderCell(column, row))
        fragment.push(tr)
      }
      tbody.replaceChildren(...fragment)
      table.removeAttribute('aria-busy')
      hadRows = true
      syncChecks()
      restoreFocus(info)
      notify()
    },
    setLoading () {
      if (!hadRows) {
        tbody.replaceChildren(...skeletonRows(width))
      }
      table.setAttribute('aria-busy', 'true')
    },
    setError (err, onRetry) {
      tbody.replaceChildren(fullRow(errorState(err, onRetry)))
      table.removeAttribute('aria-busy')
    },
    setSort,
    selected: () => [...selection.values()],
    selectedRows: () => [...selection.keys()].map((key) => rowsByKey.get(key)).filter(Boolean),
    clearSelection () {
      selection.clear()
      syncChecks()
      notify()
    },
    onSelectionChange (fn) {
      listeners.add(fn)
      return () => listeners.delete(fn)
    }
  }
}

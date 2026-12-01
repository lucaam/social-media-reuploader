/*
 * Offset pagination: "x–y di N", first / previous / 5-page window / next /
 * last, and the page-size select (stored by the views in smr-pref:page-size).
 */
import { h, icon } from './dom.js'
import { fmtNumber } from './format.js'

let counter = 0

/** '1–25 di 312', or 'Nessun risultato'. */
export function rangeText (p) {
  const total = Number(p && p.total) || 0
  if (!total) return 'Nessun risultato'
  const offset = Math.max(0, Number(p.offset) || 0)
  const limit = Math.max(1, Number(p.limit) || 1)
  const first = Math.min(offset + 1, total)
  const last = Math.min(offset + limit, total)
  return fmtNumber(first) + '–' + fmtNumber(last) + ' di ' + fmtNumber(total)
}

/** onChange(offset) when the user picks a page. */
export function pager (o) {
  const range = h('span', { class: 'smr-pager-range', aria: { live: 'polite' } })
  const list = h('ul', { class: 'pagination pagination-sm mb-0' })
  const el = h('nav', { class: 'smr-pager', aria: { label: o.label || 'Pagine' } }, range, list)
  let state = { total: 0, offset: 0, limit: 25 }

  function item (content, label, offset, opts) {
    const options = opts || {}
    const btn = h('button', {
      type: 'button',
      class: 'page-link',
      disabled: Boolean(options.disabled),
      aria: { label, current: options.current ? 'page' : null }
    }, content)
    if (!options.disabled && !options.current) btn.addEventListener('click', () => o.onChange(offset))
    return h('li', { class: ['page-item', options.disabled ? 'disabled' : null, options.current ? 'active' : null] }, btn)
  }

  function update (p) {
    state = { total: Number(p.total) || 0, offset: Math.max(0, Number(p.offset) || 0), limit: Math.max(1, Number(p.limit) || 25) }
    range.textContent = rangeText(state)
    const pages = Math.max(1, Math.ceil(state.total / state.limit))
    const page = Math.min(pages - 1, Math.floor(state.offset / state.limit))
    const at = (n) => n * state.limit
    const items = [
      item(icon('chevron-double-left'), 'Prima pagina', 0, { disabled: page === 0 }),
      item(icon('chevron-left'), 'Pagina precedente', at(page - 1), { disabled: page === 0 })
    ]
    let start = Math.max(0, page - 2)
    const end = Math.min(pages - 1, start + 4)
    start = Math.max(0, end - 4)
    for (let n = start; n <= end; n++) {
      items.push(item(String(n + 1), 'Pagina ' + (n + 1), at(n), { current: n === page }))
    }
    items.push(item(icon('chevron-right'), 'Pagina successiva', at(page + 1), { disabled: page >= pages - 1 }))
    items.push(item(icon('chevron-double-right'), 'Ultima pagina', at(pages - 1), { disabled: page >= pages - 1 }))
    list.replaceChildren(...items)
  }
  update(state)
  return { el, update }
}

/** "Righe per pagina" select. */
export function pageSizeSelect (o) {
  counter += 1
  const id = 'smr-page-size-' + counter
  const options = o.options || [25, 50, 100]
  const select = h('select', { id, class: 'form-select form-select-sm', value: String(o.value) },
    ...options.map((n) => h('option', { value: String(n), text: String(n) })))
  select.addEventListener('change', () => o.onChange(Number(select.value)))
  return h('div', { class: 'smr-page-size' },
    h('label', { class: 'form-label mb-0', for: id, text: 'Righe per pagina' }),
    select)
}

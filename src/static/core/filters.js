/*
 * Filter controls. Each returns its wrapper element; the values are given to
 * the callbacks already validated (invalid input is marked with Bootstrap's
 * is-invalid and not emitted).
 */
import { debounce, h, icon } from './dom.js'
import { localDateInput, localDayEndIso, localDayStartIso } from './format.js'

let counter = 0
const nextId = (prefix) => 'smr-' + prefix + '-' + (++counter)

function field (id, label, control, extra) {
  return h('div', { class: ['smr-field', extra && extra.class] },
    h('label', { class: 'form-label', for: id, text: label }),
    control,
    extra && extra.after)
}

/** A search box; onInput(value) debounced (Enter applies at once). */
export function searchField (o) {
  const id = nextId('search')
  const input = h('input', {
    id,
    type: 'search',
    class: 'form-control form-control-sm',
    placeholder: o.placeholder || null,
    value: o.value || '',
    attrs: { maxlength: o.maxLength || 200, autocomplete: 'off' }
  })
  const emit = debounce(() => o.onInput(input.value.trim()), o.delayMs ?? 300)
  input.addEventListener('input', emit)
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault()
      emit.cancel()
      o.onInput(input.value.trim())
    }
  })
  const wrapper = field(id, o.label, h('div', { class: 'smr-input-icon' }, icon('search'), input))
  wrapper.setValue = (value) => { input.value = value || '' }
  wrapper.input = input
  return wrapper
}

/** A select with an "all" first option (value ''). */
export function selectField (o) {
  const id = nextId('select')
  const select = h('select', { id, class: 'form-select form-select-sm' })
  let current = o.value || ''
  function setOptions (options) {
    const list = [{ value: '', label: o.allLabel || 'Tutti' }, ...(options || [])]
    select.replaceChildren(...list.map((option) => h('option', { value: String(option.value ?? ''), text: option.label })))
    if (list.some((option) => String(option.value ?? '') === current)) select.value = current
    else if (current) {
      select.append(h('option', { value: current, text: current }))
      select.value = current
    }
  }
  select.addEventListener('change', () => {
    current = select.value
    o.onChange(current)
  })
  setOptions(o.options)
  const wrapper = field(id, o.label, select)
  wrapper.setOptions = setOptions
  wrapper.setValue = (value) => {
    current = value || ''
    setOptions([...select.options].slice(1).map((option) => ({ value: option.value, label: option.textContent })))
  }
  wrapper.select = select
  return wrapper
}

/** Toggle chips (multi-select): onChange(values). */
export function chipGroup (o) {
  let values = new Set(o.value || [])
  const buttons = (o.options || []).map((option) => {
    const btn = h('button', {
      type: 'button',
      class: 'smr-chip',
      aria: { pressed: values.has(option.value) ? 'true' : 'false' },
      data: { value: option.value }
    }, option.icon ? icon(option.icon) : null, h('span', { text: option.label }))
    btn.addEventListener('click', () => {
      if (values.has(option.value)) values.delete(option.value)
      else values.add(option.value)
      render()
      o.onChange([...values])
    })
    return btn
  })
  function render () {
    for (const btn of buttons) btn.setAttribute('aria-pressed', values.has(btn.dataset.value) ? 'true' : 'false')
  }
  const wrapper = h('div', { class: 'smr-chips', role: 'group', aria: { label: o.label } }, ...buttons)
  wrapper.setValue = (next) => {
    values = new Set(next || [])
    render()
  }
  return wrapper
}

/**
 * A numeric id (chat or request id): onChange(value | null). Invalid input
 * shows o.invalidText (default "Valore non valido") and is not emitted.
 */
export function idField (o) {
  const id = nextId('id')
  const pattern = o.allowNegative === false ? /^\d{1,19}$/ : /^-?\d{1,19}$/
  const feedbackId = id + '-feedback'
  const input = h('input', {
    id,
    type: 'text',
    class: 'form-control form-control-sm smr-mono',
    value: o.value || '',
    attrs: { inputmode: 'numeric', autocomplete: 'off', maxlength: 20, 'aria-describedby': feedbackId }
  })
  const feedback = h('div', { id: feedbackId, class: 'invalid-feedback', text: o.invalidText || 'Valore non valido' })
  let last = o.value || null
  const check = () => {
    const value = input.value.trim()
    if (!value) {
      input.classList.remove('is-invalid')
      input.removeAttribute('aria-invalid')
      if (last !== null) {
        last = null
        o.onChange(null)
      }
      return
    }
    if (!pattern.test(value)) {
      input.classList.add('is-invalid')
      input.setAttribute('aria-invalid', 'true')
      return
    }
    input.classList.remove('is-invalid')
    input.removeAttribute('aria-invalid')
    if (value !== last) {
      last = value
      o.onChange(value)
    }
  }
  const delayed = debounce(check, 400)
  input.addEventListener('input', delayed)
  input.addEventListener('change', () => { delayed.cancel(); check() })
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault()
      delayed.cancel()
      check()
    }
  })
  const wrapper = field(id, o.label, input, { after: feedback })
  wrapper.setValue = (value) => {
    input.value = value || ''
    last = value || null
    input.classList.remove('is-invalid')
  }
  wrapper.input = input
  return wrapper
}

/**
 * From / to dates (<input type=date>, local days). onChange({ from, to })
 * with ISO UTC strings: from = local midnight, to = the end of that day
 * (exclusive). Accepts 'YYYY-MM-DD' or ISO values.
 */
const timeFmt = new Intl.DateTimeFormat('it-IT', { hour: '2-digit', minute: '2-digit' })
const dayFmt = new Intl.DateTimeFormat('it-IT', { day: '2-digit', month: '2-digit', year: 'numeric' })

/** An instant (ISO) that is not a local midnight, as a Date; else null. */
function preciseInstant (value) {
  if (!value || /^\d{4}-\d{2}-\d{2}$/.test(String(value))) return null
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return null
  return d.getHours() || d.getMinutes() || d.getSeconds() || d.getMilliseconds() ? d : null
}

/**
 * The time a range carries beyond its days ("dalle 18:36 del 30/11/2026"),
 * or ''. The inputs show days only: a link from Panoramica ("last 24 h")
 * starts at an exact instant, and the visible filter must say so.
 */
export function preciseRangeText (range) {
  const v = range || {}
  const start = preciseInstant(v.from)
  const end = preciseInstant(v.to)
  const parts = []
  if (start) parts.push('dalle ' + timeFmt.format(start) + ' del ' + dayFmt.format(start))
  if (end) parts.push('fino alle ' + timeFmt.format(end) + ' del ' + dayFmt.format(end))
  if (!parts.length) return ''
  const text = parts.join(', ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

export function dateRangeField (o) {
  const fromId = nextId('from')
  const toId = nextId('to')
  const feedbackId = fromId + '-feedback'
  const preciseId = fromId + '-precise'
  const described = feedbackId + ' ' + preciseId
  const from = h('input', { id: fromId, type: 'date', class: 'form-control form-control-sm', value: localDateInput(o.from), attrs: { 'aria-describedby': described } })
  const to = h('input', { id: toId, type: 'date', class: 'form-control form-control-sm', value: localDateInput(o.to), attrs: { 'aria-describedby': described } })
  const feedback = h('div', { id: feedbackId, class: 'invalid-feedback d-block', hidden: true, text: 'La data iniziale è successiva a quella finale' })
  // the exact instants of the range, when it has them, and a way back to whole days
  const preciseText = h('span', { class: 'smr-date-precise-text' })
  const wholeDays = h('button', { type: 'button', class: 'btn btn-link btn-sm p-0 smr-date-precise-reset', text: 'Usa i giorni interi' })
  const precise = h('div', { id: preciseId, class: 'form-text smr-date-precise', hidden: true },
    icon('clock'), ' ', preciseText, ' · ', wholeDays)
  const check = () => {
    const invalid = Boolean(from.value && to.value && from.value > to.value)
    for (const input of [from, to]) {
      input.classList.toggle('is-invalid', invalid)
      if (invalid) input.setAttribute('aria-invalid', 'true')
      else input.removeAttribute('aria-invalid')
    }
    feedback.hidden = !invalid
    if (invalid) return
    o.onChange({ from: from.value ? localDayStartIso(from.value) : null, to: to.value ? localDayEndIso(to.value) : null })
  }
  from.addEventListener('change', check)
  to.addEventListener('change', check)
  wholeDays.addEventListener('click', () => {
    precise.hidden = true
    check()
    from.focus()
  })
  const wrapper = h('div', { class: 'smr-field smr-date-range' },
    h('div', { class: 'smr-date-range-inputs' },
      h('div', null, h('label', { class: 'form-label', for: fromId, text: 'Dal' }), from),
      h('div', null, h('label', { class: 'form-label', for: toId, text: 'Al' }), to)),
    feedback,
    precise)
  wrapper.setValue = (value) => {
    const v = value || {}
    const text = preciseRangeText(v)
    preciseText.textContent = text
    precise.hidden = !text
    from.value = localDateInput(v.from)
    // an exclusive end (next local midnight) is shown as the day before
    const end = v.to && !/^\d{4}-\d{2}-\d{2}$/.test(String(v.to)) ? new Date(new Date(v.to).getTime() - 1) : v.to
    to.value = localDateInput(end)
    feedback.hidden = true
    from.classList.remove('is-invalid')
    to.classList.remove('is-invalid')
  }
  if ((o.to && !/^\d{4}-\d{2}-\d{2}$/.test(String(o.to))) || preciseRangeText(o)) wrapper.setValue({ from: o.from, to: o.to })
  return wrapper
}

/** A Bootstrap switch: onChange(checked). */
export function switchField (o) {
  const id = nextId('switch')
  const input = h('input', { id, type: 'checkbox', class: 'form-check-input', role: 'switch', checked: Boolean(o.checked) })
  input.addEventListener('change', () => o.onChange(input.checked))
  const wrapper = h('div', { class: 'form-check form-switch smr-switch' },
    input,
    h('label', { class: 'form-check-label', for: id, text: o.label }))
  wrapper.setValue = (checked) => { input.checked = Boolean(checked) }
  wrapper.input = input
  return wrapper
}

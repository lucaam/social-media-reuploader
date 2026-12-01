/*
 * Modal dialogs on native <dialog> (top layer, focus trap and Escape for
 * free). Footer buttons are the direct children of .smr-dialog-footer:
 * cancel first, then the choices / the confirm button. Initial focus: the
 * typed-confirmation input, else the cancel button for danger dialogs (so
 * Enter never confirms a destructive action), else the confirm button.
 * Escape and a click on the backdrop cancel; the focus returns to the opener.
 */
import { h, icon } from './dom.js'

let counter = 0

function button (label, tone, extra) {
  return h('button', { type: 'button', class: ['btn', 'btn-' + tone], ...(extra || {}) }, label)
}

function bodyContent (message) {
  if (message instanceof Node) return message
  return h('p', { class: 'smr-dialog-message', text: String(message ?? '') })
}

/** Create, show and wire a dialog; resolves with the value given to finish(). */
function openDialog (build) {
  counter += 1
  const titleId = 'smr-dialog-' + counter + '-title'
  const opener = document.activeElement
  return new Promise((resolve) => {
    let done = false
    const dialog = h('dialog', { class: 'smr-dialog', aria: { labelledby: titleId } })
    const finish = (value) => {
      if (done) return
      done = true
      if (dialog.open) dialog.close()
      dialog.remove()
      if (opener && opener.isConnected && typeof opener.focus === 'function') opener.focus()
      resolve(value)
    }
    const parts = build({ titleId, finish, dialog })
    dialog.append(...parts.nodes)
    // closed by the browser itself (e.g. a repeated Escape): still resolve
    dialog.addEventListener('close', () => { if (!done) finish(parts.cancelValue) })
    dialog.addEventListener('cancel', (event) => {
      event.preventDefault()
      if (!parts.busy || !parts.busy()) finish(parts.cancelValue)
    })
    dialog.addEventListener('click', (event) => {
      if (event.target !== dialog) return
      const rect = dialog.getBoundingClientRect()
      const inside = event.clientX >= rect.left && event.clientX <= rect.right && event.clientY >= rect.top && event.clientY <= rect.bottom
      if (!inside && (!parts.busy || !parts.busy())) finish(parts.cancelValue)
    })
    document.body.append(dialog)
    dialog.showModal()
    if (parts.focus) parts.focus.focus()
  })
}

function header (titleId, title, tone) {
  return h('div', { class: 'smr-dialog-header' },
    tone === 'danger' ? icon('exclamation-triangle', { class: 'smr-dialog-icon text-danger' }) : null,
    h('h2', { id: titleId, class: 'smr-dialog-title', text: title }))
}

// In Italian "Annulla" is both "dismiss this dialog" and "cancel the
// request": next to an action that cancels something, the dismiss button
// says "Indietro" instead, so the safe button never reads like the action.
const CANCELS = /^annull/i

function dismissLabel (given, ...actions) {
  if (given) return given
  return actions.some((label) => CANCELS.test(String(label || ''))) ? 'Indietro' : 'Annulla'
}

/**
 * Ask for confirmation; resolves true (confirmed) or false.
 * o: { title, message, confirmLabel, cancelLabel = 'Annulla' ('Indietro'
 * when confirmLabel starts with "Annulla"), tone = 'primary' | 'danger',
 * typedConfirmation } — with typedConfirmation the confirm button stays
 * disabled until the input matches exactly.
 */
export function confirmDialog (o) {
  const tone = o.tone === 'danger' ? 'danger' : 'primary'
  return openDialog(({ titleId, finish }) => {
    const cancel = button(dismissLabel(o.cancelLabel, o.confirmLabel), 'outline-secondary', { on: { click: () => finish(false) } })
    const confirm = button(o.confirmLabel, tone, { on: { click: () => finish(true) } })
    let input = null
    let typed = null
    if (o.typedConfirmation) {
      const inputId = titleId + '-confirm'
      confirm.disabled = true
      input = h('input', {
        id: inputId,
        class: 'form-control smr-mono',
        type: 'text',
        attrs: { autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false' }
      })
      input.addEventListener('input', () => { confirm.disabled = input.value !== o.typedConfirmation })
      input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault()
          if (!confirm.disabled) finish(true)
        }
      })
      typed = h('div', { class: 'smr-dialog-typed' },
        h('label', { class: 'form-label', for: inputId }, 'Per confermare scrivi ', h('strong', { class: 'smr-mono', text: o.typedConfirmation })),
        input)
    }
    return {
      nodes: [
        header(titleId, o.title, tone),
        h('div', { class: 'smr-dialog-body' }, bodyContent(o.message), typed),
        h('div', { class: 'smr-dialog-footer' }, cancel, confirm)
      ],
      cancelValue: false,
      focus: input || (tone === 'danger' ? cancel : confirm)
    }
  })
}

/**
 * Choose among several actions; resolves with the chosen value or null.
 * o: { title, message, choices: [{ value, label, tone, description }], cancelLabel }.
 */
export function chooseDialog (o) {
  return openDialog(({ titleId, finish }) => {
    const cancel = button(dismissLabel(o.cancelLabel, ...(o.choices || []).map((choice) => choice.label)), 'outline-secondary', { on: { click: () => finish(null) } })
    const choices = (o.choices || []).map((choice) => button(choice.label, choice.tone || 'primary', {
      on: { click: () => finish(choice.value) },
      data: { value: choice.value }
    }))
    const described = (o.choices || []).filter((choice) => choice.description)
    const list = described.length
      ? h('dl', { class: 'smr-dialog-choices' }, ...described.flatMap((choice) => [
        h('dt', { text: choice.label }),
        h('dd', { text: choice.description })
      ]))
      : null
    return {
      nodes: [
        header(titleId, o.title, null),
        h('div', { class: 'smr-dialog-body' }, bodyContent(o.message), list),
        h('div', { class: 'smr-dialog-footer' }, cancel, ...choices)
      ],
      cancelValue: null,
      focus: cancel
    }
  })
}

/**
 * A form in a dialog. onSubmit(form) resolves true (close, resolves true) or
 * a string shown as an inline error (the dialog stays open). Native
 * validation runs first, without the browser's bubble (it covered the
 * views' own feedback, in the browser's language): the 'invalid' events let
 * the view explain, the invalid fields get is-invalid / aria-invalid and the
 * first one the focus. Resolves false when cancelled.
 */
export function formDialog (o) {
  const tone = o.tone === 'danger' ? 'danger' : 'primary'
  return openDialog(({ titleId, finish }) => {
    let busy = false
    const errorBox = h('div', { class: 'alert alert-danger smr-dialog-error', role: 'alert', hidden: true })
    const cancel = button(dismissLabel(null, o.submitLabel), 'outline-secondary', { on: { click: () => { if (!busy) finish(false) } } })
    const submit = h('button', { type: 'submit', class: ['btn', 'btn-' + tone] }, o.submitLabel)
    const form = h('form', { class: 'smr-dialog-form', attrs: { novalidate: true } },
      h('div', { class: 'smr-dialog-body' }, o.body, errorBox),
      h('div', { class: 'smr-dialog-footer' }, cancel, submit))
    form.addEventListener('input', (event) => {
      const el = event.target
      if (el && el.validity && el.validity.valid && el.getAttribute('aria-invalid') === 'true') {
        el.classList.remove('is-invalid')
        el.removeAttribute('aria-invalid')
      }
    })
    form.addEventListener('submit', async (event) => {
      event.preventDefault()
      if (busy) return
      if (!form.checkValidity()) { // fires 'invalid' on each invalid field
        const invalid = [...form.elements].filter((el) => el.willValidate && !el.validity.valid)
        for (const el of invalid) {
          el.classList.add('is-invalid')
          el.setAttribute('aria-invalid', 'true')
        }
        if (invalid[0]) invalid[0].focus()
        return
      }
      busy = true
      submit.disabled = true
      submit.classList.add('smr-busy')
      errorBox.hidden = true
      let result
      try {
        result = await o.onSubmit(form)
      } catch (error) {
        result = (error && (error.detail || error.message)) || 'Operazione non riuscita'
      } finally {
        busy = false
        submit.disabled = false
        submit.classList.remove('smr-busy')
      }
      if (result === true) {
        finish(true)
        return
      }
      errorBox.textContent = typeof result === 'string' && result ? result : 'Operazione non riuscita'
      errorBox.hidden = false
    })
    const first = o.body && o.body.querySelector ? o.body.querySelector('input:not([type=hidden]), select, textarea') : null
    return {
      nodes: [header(titleId, o.title, tone), form],
      cancelValue: false,
      busy: () => busy,
      focus: first || submit
    }
  })
}

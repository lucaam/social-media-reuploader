/*
 * The stage stepper of a running job (Coda): Analisi → Download →
 * Conversione → Invio → Completamento. The current stage has
 * aria-current="step"; the stages before it are marked done (icon and
 * visually hidden text, never colour alone). "server_fetch" (Telegram
 * downloads the file itself) replaces "Download" with "Download da
 * Telegram"; "starting" comes before the first step.
 */
import { h, icon } from '../core/dom.js'
import { STAGE, STAGE_STEPS, STAGE_STEP_LABELS, stageStep } from '../core/labels.js'

/** Index of the current step: the worker's stage, else what the status implies. */
export function currentStep (stage, status) {
  if (stage) return stageStep(stage)
  if (status === 'sending') return STAGE_STEPS.indexOf('sending')
  return -1
}

/** A short Italian text of the stage ("download", "in avvio", ...). */
export function stageText (stage, status) {
  if (stage === 'starting') return 'in avvio'
  if (stage && Object.prototype.hasOwnProperty.call(STAGE, stage)) return STAGE[stage]
  if (status === 'sending') return STAGE.sending
  return 'fase non indicata'
}

/**
 * o: { stage, status, label (the aria-label of the list) }. Returns { el,
 * update(stage, status) }; update() only touches the changed attributes.
 */
export function stageStepper (o) {
  const items = STAGE_STEPS.map((step) => {
    const mark = icon('circle', { class: 'smr-step-icon' })
    const text = h('span', { class: 'smr-step-label', text: STAGE_STEP_LABELS[step] })
    const state = h('span', { class: 'visually-hidden' })
    const li = h('li', { data: { step } }, mark, text, state)
    return { step, li, mark, text, state }
  })
  const list = h('ol', { class: 'smr-stepper smr-queue-stepper', aria: { label: o.label || 'Fasi' } }, ...items.map((item) => item.li))
  const note = h('p', { class: 'smr-step-note text-body-secondary', hidden: true })
  const el = h('div', { class: 'smr-stepper-wrap' }, list, note)
  let last = null

  function update (stage, status) {
    const key = String(stage ?? '') + '|' + String(status ?? '')
    if (key === last) return
    last = key
    const current = currentStep(stage, status)
    el.dataset.stage = stage || ''
    for (const [index, item] of items.entries()) {
      const done = current >= 0 && index < current
      const active = index === current
      item.li.classList.toggle('done', done)
      if (active) item.li.setAttribute('aria-current', 'step')
      else item.li.removeAttribute('aria-current')
      item.mark.className = 'bi smr-step-icon bi-' + (done ? 'check-circle-fill' : active ? 'arrow-right-circle-fill' : 'circle')
      item.state.textContent = done ? ' (completata)' : active ? ' (in corso)' : ''
      if (item.step === 'downloading') {
        item.text.textContent = stage === 'server_fetch' ? STAGE_STEP_LABELS.server_fetch : STAGE_STEP_LABELS.downloading
      }
    }
    if (current < 0) {
      note.hidden = false
      note.textContent = stage === 'starting' ? 'In avvio: la prima fase non è ancora iniziata.' : 'Il worker non ha ancora indicato la fase.'
    } else {
      note.hidden = true
      note.textContent = ''
    }
  }

  update(o.stage, o.status)
  return { el, update }
}

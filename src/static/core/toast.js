/*
 * Toasts (#toasts): text only, at most 5, identical messages deduplicated
 * for 10 s. Danger toasts are role=alert and stay 9 s; the others 5 s.
 */
const DEDUPE_MS = 10000
const MAX_TOASTS = 5
const ICONS = { success: 'check-circle', danger: 'exclamation-octagon', warning: 'exclamation-triangle', info: 'info-circle' }
const recent = new Map()

function prune (now) {
  for (const [message, at] of recent) {
    if (now - at >= DEDUPE_MS) recent.delete(message)
  }
}

export function toast (message, opts) {
  const o = opts || {}
  const tone = ICONS[o.tone] ? o.tone : 'info'
  const text = String(message ?? '')
  if (!text) return
  const now = Date.now()
  prune(now)
  if (recent.has(text)) return
  recent.set(text, now)
  const container = document.getElementById('toasts')
  if (!container) return

  const node = document.createElement('div')
  node.className = 'smr-toast tone-' + tone
  node.setAttribute('role', tone === 'danger' ? 'alert' : 'status')
  const iconEl = document.createElement('i')
  iconEl.className = 'bi bi-' + ICONS[tone] + ' smr-toast-icon'
  iconEl.setAttribute('aria-hidden', 'true')
  const body = document.createElement('div')
  body.className = 'smr-toast-body'
  body.textContent = text
  const close = document.createElement('button')
  close.type = 'button'
  close.className = 'btn-close smr-toast-close'
  close.setAttribute('aria-label', 'Chiudi')
  node.append(iconEl, body, close)

  let timer = null
  const remove = () => {
    clearTimeout(timer)
    node.remove()
  }
  close.addEventListener('click', remove)
  container.append(node)
  while (container.children.length > MAX_TOASTS) container.firstElementChild.remove()
  timer = setTimeout(remove, o.timeoutMs || (tone === 'danger' ? 9000 : 5000))
}

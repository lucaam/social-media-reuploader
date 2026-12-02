/*
 * Chat detail drawer (?chat=<chat id> on any route): limit state with a
 * countdown, totals, breakdowns and the latest requests of the chat.
 * "Errori" lists failures only, "Motivi dei rifiuti" the refusals. In a
 * group, when the bot reported privacy mode on (runtimeConfig.bot), a note
 * says it may not see the links.
 */
import { get } from '../core/api.js'
import { requestLink, statusBadge, toneBadge } from '../core/badges.js'
import { emptyState, errorState, externalLink, h, icon, internalLink, loadStylesheet, timeEl } from '../core/dom.js'
import { fmtDate, fmtNumber, fmtSeconds } from '../core/format.js'
import { CHAT_TYPE, CHAT_TYPE_ICON, errorMeta, mediaMeta, refusalLabel } from '../core/labels.js'
import { href } from '../core/router.js'
import * as store from '../core/state.js'
import { cancelChatQueue, unlimitChat } from './chats-actions.js'

const NOT_FOUND = 'Nessuna richiesta o limite per questa chat.'
const GROUP_TYPES = ['group', 'supergroup']
const PRIVACY_NOTE = 'Il bot potrebbe non vedere i link di questa chat: la modalità privacy è attiva, quindi nei gruppi li vede solo se è amministratore (disattivala con /setprivacy in @BotFather).'

let counter = 0

function section (title, ...children) {
  counter += 1
  const id = 'smr-cd-section-' + counter
  return h('section', { class: 'smr-rd-section', aria: { labelledby: id } },
    h('h3', { id, class: 'smr-rd-section-title', text: title }),
    ...children)
}

export default function createOverlay (ctx) {
  loadStylesheet('static/views/requests.css')
  loadStylesheet('static/views/request-detail.css')
  loadStylesheet('static/views/chats.css')
  const drawer = ctx.drawer
  drawer.el.classList.add('smr-vr', 'smr-chat-drawer')

  let currentId = null
  let rendered = ''
  let countdown = null // { el, until }

  const resource = ctx.resource(async (signal) => {
    const id = currentId
    if (!id) return null
    try {
      return { id, data: await get('api/chats/' + id, null, { signal, quiet: true }) }
    } catch (error) {
      if (error && error.status === 404) return { id, notFound: true }
      throw error
    }
  }, {
    name: 'chat-detail',
    primary: true,
    coalesceMs: 1000,
    reloadOn: (event) => {
      if (!currentId || !event) return false
      if (event.type === 'chat_unlimited_all' || event.type === 'history_cleared' || event.type === 'history_pruned') return true
      return event.chat_id !== null && event.chat_id !== undefined && String(event.chat_id) === currentId
    },
    onData: (result) => {
      if (!result || result.id !== currentId) return
      if (result.notFound) {
        rendered = ''
        countdown = null
        drawer.setTitle('Chat ' + currentId)
        drawer.setBody(emptyState({ icon: 'question-circle', title: NOT_FOUND }))
        drawer.setFooter()
        return
      }
      // the remaining seconds change at every load: not a reason to re-render
      const key = JSON.stringify(result.data, (name, value) => (name === 'remaining_seconds' ? undefined : value))
      if (key === rendered) return
      rendered = key
      render(result.data)
    },
    onError: (error) => {
      rendered = ''
      countdown = null
      drawer.setBody(errorState(error, () => resource.load({ force: true })))
      drawer.setFooter()
    }
  })

  ctx.every(1000, tick)

  function tick () {
    if (!countdown || !countdown.el.isConnected) return
    const left = (new Date(countdown.until).getTime() - Date.now()) / 1000
    if (left <= 0) {
      countdown.el.textContent = 'Il blocco è terminato'
      countdown = null
      resource.load({ force: true })
      return
    }
    countdown.el.textContent = 'Ancora ' + fmtSeconds(Math.round(left))
  }

  function reload () {
    return resource.load({ force: true })
  }

  function limitState (chat) {
    countdown = null
    if (chat.blocked && chat.blocked_until) {
      const left = h('span', { class: 'smr-cd-countdown', attrs: { role: 'timer' }, aria: { live: 'off' } })
      countdown = { el: left, until: chat.blocked_until }
      tick()
      return h('div', { class: 'smr-cd-limit tone-warning' },
        icon('lock', { class: 'smr-cd-limit-icon' }),
        h('div', null,
          h('p', { class: 'smr-cd-limit-title' }, 'Bloccata fino a ' + fmtDate(chat.blocked_until)),
          h('p', { class: 'smr-cd-limit-text' }, left)))
    }
    return h('div', { class: 'smr-cd-limit tone-success' },
      icon('unlock', { class: 'smr-cd-limit-icon' }),
      h('div', null,
        h('p', { class: 'smr-cd-limit-title', text: 'Nessun limite attivo' }),
        chat.reset_at ? h('p', { class: 'smr-cd-limit-text' }, 'Ultimo sblocco ', timeEl(chat.reset_at)) : null))
  }

  // the bot said it cannot read every group message (privacy mode on)
  function privacyNote (chat) {
    if (!GROUP_TYPES.includes(chat.chat_type)) return null
    const cfg = store.get('runtimeConfig')
    const bot = cfg && cfg.bot
    if (!bot || bot.can_read_all_group_messages !== false) return null
    return h('div', { class: 'smr-cd-limit tone-warning smr-cd-privacy', data: { note: 'privacy' } },
      icon('eye-slash', { class: 'smr-cd-limit-icon' }),
      h('p', { class: 'smr-cd-limit-text mb-0', text: PRIVACY_NOTE }))
  }

  function stats (chat) {
    const items = [
      ['Richieste', fmtNumber(chat.total)],
      ['Completate', fmtNumber(chat.done)],
      ['Fallite', fmtNumber(chat.failed)],
      ['Rifiutate 24 h', fmtNumber(chat.refused_24h)],
      ['Attive', fmtNumber(chat.active)]
    ]
    return h('div', null,
      h('dl', { class: 'smr-cd-stats' }, ...items.map(([label, value]) => h('div', { class: 'smr-cd-stat' },
        h('dt', { text: label }),
        h('dd', { text: value })))),
      h('dl', { class: 'smr-rd-summary smr-cd-dates' },
        h('div', { class: 'smr-rd-row' }, h('dt', { text: 'Prima attività' }), h('dd', null, chat.first_request_at ? h('span', null, fmtDate(chat.first_request_at), ' (', timeEl(chat.first_request_at), ')') : '—')),
        h('div', { class: 'smr-rd-row' }, h('dt', { text: 'Ultima attività' }), h('dd', null, chat.last_request_at ? h('span', null, fmtDate(chat.last_request_at), ' (', timeEl(chat.last_request_at), ')') : '—'))))
  }

  function breakdown (title, rows, label, query) {
    const list = rows.length
      ? h('ul', { class: 'smr-cd-breakdown-list' }, ...rows.map((row) => h('li', null,
        internalLink(href('requests', query(row)), label(row)),
        h('span', { class: 'smr-cd-count', text: fmtNumber(row.count) }))))
      : h('p', { class: 'text-body-secondary mb-0', text: 'Nessun dato' })
    return h('div', { class: 'smr-cd-breakdown' }, h('h4', { class: 'smr-cd-breakdown-title', text: title }), list)
  }

  function recentList (recent) {
    if (!recent.length) return h('p', { class: 'text-body-secondary mb-0', text: 'Nessuna richiesta per questa chat.' })
    return h('ul', { class: 'smr-rd-list smr-cd-recent' }, ...recent.map((item) => h('li', null,
      requestLink(item.id),
      statusBadge(item.status, { deferred: item.deferred, notBefore: item.not_before }),
      h('span', { class: 'smr-cd-recent-link' }, externalLink(item.url, { maxLength: 40, pii: true })),
      h('span', { class: 'text-body-secondary smr-cd-recent-time' }, timeEl(item.created_at)))))
  }

  function render (data) {
    const chat = data.chat || {}
    const id = String(chat.chat_id ?? currentId)
    const type = chat.chat_type && Object.prototype.hasOwnProperty.call(CHAT_TYPE, chat.chat_type) ? chat.chat_type : null
    drawer.setTitle(h('span', { class: 'smr-rd-title' },
      h('span', { text: 'Chat ' + id }),
      type ? toneBadge(CHAT_TYPE[type], 'secondary', CHAT_TYPE_ICON[type]) : null))
    const all = h('p', { class: 'smr-cd-all' },
      internalLink(href('requests', { chat_id: id }), h('span', null, 'Vedi tutte', h('span', { class: 'visually-hidden', text: ' le richieste della chat ' + id }), ' ', icon('arrow-right'))))
    drawer.setBody(
      limitState(chat),
      privacyNote(chat),
      section('Numeri', stats(chat)),
      section('Distribuzione',
        h('div', { class: 'smr-cd-breakdowns' },
          breakdown('Siti', data.sites || [], (row) => row.name || row.site || 'Sito non riconosciuto', (row) => ({ chat_id: id, site: row.site || 'none' })),
          // failures only: the refusals are the next list
          breakdown('Errori', data.error_codes || [], (row) => errorMeta(row.error_code).label,
            (row) => ({ chat_id: id, error_code: row.error_code, status: row.error_code === 'none' ? 'failed' : null })),
          breakdown('Motivi dei rifiuti', data.refusal_reasons || [], (row) => refusalLabel(row.reason),
            (row) => (row.reason === 'duplicate' ? { chat_id: id, status: 'duplicate' } : { chat_id: id, status: 'rate_limited', error_code: row.reason === 'rate_limited' ? null : row.reason })),
          // delivered requests only; 'historical' = done without a stored type
          breakdown('Consegnate per tipo', data.media_types || [], (row) => mediaMeta(row.media_type).label,
            (row) => ({ chat_id: id, status: 'done', media_type: !row.media_type || row.media_type === 'historical' ? 'none' : row.media_type })))),
      section('Ultime richieste', recentList(data.recent || []), all))

    const buttons = []
    if (chat.blocked) {
      const btn = h('button', { type: 'button', class: 'btn btn-primary', id: 'chatUnlimitBtn' }, icon('unlock'), ' Sblocca…')
      btn.addEventListener('click', async () => {
        if (await unlimitChat(id, { button: btn }) !== undefined) reload()
      })
      buttons.push(btn)
    }
    if (Number(chat.active) > 0) {
      const btn = h('button', { type: 'button', class: 'btn btn-outline-danger', id: 'chatCancelQueueBtn' }, icon('x-octagon'), ' Annulla la coda della chat…')
      btn.addEventListener('click', async () => {
        if (await cancelChatQueue(id, { button: btn }) !== undefined) reload()
      })
      buttons.push(btn)
    }
    const hadFocus = drawer.el.contains(document.activeElement) && document.activeElement.closest('.smr-drawer-footer, .smr-drawer-body')
    drawer.setFooter(...buttons)
    if (hadFocus && !drawer.el.contains(document.activeElement)) {
      const title = drawer.el.querySelector('.smr-drawer-title')
      if (title) title.focus()
    }
  }

  return {
    open (id) {
      currentId = String(id)
      rendered = ''
      countdown = null
      drawer.setTitle('Chat ' + currentId)
      drawer.setBody(h('div', { class: 'smr-rd-loading', aria: { hidden: 'true' } },
        ...[60, 90, 80, 70].map((width) => h('span', { class: ['smr-skeleton', 'smr-rd-skeleton-' + width] }))))
      drawer.setFooter()
      resource.load({ force: true })
    },
    close () {
      currentId = null
      countdown = null
      rendered = ''
    }
  }
}

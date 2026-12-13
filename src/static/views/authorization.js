/*
 * Autorizzazioni (#/authorization): who may use the bot on Telegram
 * (src/access.py). The console takes the same decisions as the
 * administrators of the bot do from the bot; the bot carries them out on
 * Telegram (greets or leaves a group, tells the user).
 *
 * - Riepilogo: api/access (counts, policies, pairing state); the nav badge
 *   is the number of waiting requests (core/shell.js keeps it while this
 *   view is not open). Without any bot administrator an alert explains how
 *   to name one.
 * - Richieste in attesa: api/access/requests; Autorizza / Approva, Rifiuta,
 *   Blocca… (confirmed).
 * - Amministratori del bot: api/access/users?admins=true; the "senza
 *   conferma" switch, Rimuovi… (not for BOT_ADMIN_IDS), "Aggiungi
 *   amministratore…" and the pairing code. The code is in the answer of
 *   POST api/access/pairing only: it lives in this module's memory while
 *   the page is open, never in the storage or the URL; after a reload only
 *   "Codice attivo fino alle HH:MM" is known.
 * - Utenti Telegram / Gruppi e canali: status filter, search and pager
 *   (local state), the decisions each status allows, "… per ID…" dialogs.
 * - Criteri di accesso: three selects ("default" = the configuration),
 *   only the changed ones are sent.
 * Live: the access_* events reload what they concern.
 *
 * Names, usernames and titles are Telegram user input: text nodes only,
 * marked as personal data (blurred in privacy mode).
 */
import { runAction } from '../core/actions.js'
import * as api from '../core/api.js'
import { toneBadge } from '../core/badges.js'
import { confirmDialog, formDialog } from '../core/dialog.js'
import { announce, copyButton, emptyState, errorState, h, icon, pii, timeEl } from '../core/dom.js'
import { searchField, selectField, switchField } from '../core/filters.js'
import { fmtDate, fmtNumber, fmtTime, fmtWindow } from '../core/format.js'
import {
  ACCESS_POLICY, ADMIN_SOURCE, CHAT_TYPE_ICON, PREEXISTING_HINT, TG_CHAT_STATUS, TG_CHAT_TYPE, TG_USER_STATUS, decidedByLabel
} from '../core/labels.js'
import { pager } from '../core/pager.js'
import { dataTable } from '../core/table.js'
import { getPref } from '../core/theme.js'
import { toast } from '../core/toast.js'

const EVENTS = Object.freeze({
  overview: ['access_requested', 'access_decided', 'access_admin_changed', 'access_policy_changed', 'access_pairing'],
  requests: ['access_requested', 'access_decided', 'access_admin_changed'],
  admins: ['access_admin_changed', 'access_pairing'],
  users: ['access_requested', 'access_decided', 'access_admin_changed'],
  chats: ['access_requested', 'access_decided']
})
const POLICY_NAMES = Object.freeze(['private', 'groups', 'pending_groups'])
const PAGE_SIZES = [25, 50, 100]
const SEARCH_MAX = 64
const ADMINS_MAX = 200
// Telegram ids stay within 53 bits (the API's limit too): exact JS numbers.
const USER_ID_PATTERN = '\\s*[1-9][0-9]{0,15}\\s*'
const CHAT_ID_PATTERN = '\\s*-[1-9][0-9]{0,15}\\s*'
const DECISION_STATUS = Object.freeze({ allow: 'allowed', refuse: 'refused', block: 'blocked' })
const DECISION_LOOK = Object.freeze({
  allow: { icon: 'check-lg', tone: 'outline-success' },
  refuse: { icon: 'x-lg', tone: 'outline-secondary' },
  block: { icon: 'slash-circle', tone: 'outline-danger' }
})
// the decisions offered for each status (an administrator of the bot is only
// "allowed": it is managed in its own card)
const USER_DECISIONS = Object.freeze({
  none: ['allow', 'block'],
  pending: ['allow', 'refuse', 'block'],
  allowed: ['refuse', 'block'],
  refused: ['allow', 'block'],
  blocked: ['allow', 'refuse']
})
const CHAT_DECISIONS = Object.freeze({
  pending: ['allow', 'refuse', 'block'],
  allowed: ['refuse', 'block'],
  refused: ['allow', 'block'],
  blocked: ['allow', 'refuse']
})
const ADMIN_SOURCE_LOOK = Object.freeze({
  config: { tone: 'info', icon: 'gear' },
  gui: { tone: 'secondary', icon: 'display' },
  bot: { tone: 'secondary', icon: 'robot' },
  pairing: { tone: 'secondary', icon: 'key' }
})
const AUTO_LABEL = 'Aggiunge il bot ai gruppi senza conferma'
const AUTO_HINT = 'Spento: i gruppi a cui aggiunge il bot vanno comunque confermati, dal bot o da qui.'
const CONFIG_ADMIN_NOTE = 'È in BOT_ADMIN_IDS: si toglie dalla configurazione'

let counter = 0
const nextId = (prefix) => 'smr-authz-' + prefix + '-' + (++counter)
const has = (table, key) => Object.prototype.hasOwnProperty.call(table, key)

function plural (n, one, many) {
  const value = Number(n) || 0
  return fmtNumber(value) + ' ' + (value === 1 ? one : many)
}

function pageSize () {
  const value = Number(getPref('page-size', '25'))
  return PAGE_SIZES.includes(value) ? value : 25
}

/** 'HH:MM' of an ISO instant. */
function hhmm (iso) {
  return fmtTime(iso).slice(0, 5)
}

// ---------------------------------------------------------------------------
// Rows: text and cells
// ---------------------------------------------------------------------------
function fullName (row) {
  return [row.first_name, row.last_name].filter(Boolean).join(' ')
}

/** "Mario Rossi (@mario)", "@mario" or "ID 123": for dialogs and toasts. */
function userText (row) {
  const name = fullName(row)
  const handle = row.username ? '@' + row.username : ''
  if (name && handle) return name + ' (' + handle + ')'
  return name || handle || 'ID ' + row.user_id
}

function chatTypeLabel (type) {
  return has(TG_CHAT_TYPE, type) ? TG_CHAT_TYPE[type] : 'Gruppo'
}

/** "«Amici»" or "Gruppo ID -1001". */
function chatText (row) {
  return row.title ? '«' + row.title + '»' : chatTypeLabel(row.chat_type) + ' ID ' + row.chat_id
}

function sub (...children) {
  return h('span', { class: 'small text-body-secondary' }, ...children)
}

function personal (text, cls) {
  return pii(h('span', { class: cls, text: String(text) }))
}

function preexistingBadge () {
  const badge = toneBadge('Preesistente', 'info', 'clock-history')
  badge.classList.add('smr-authz-preexisting')
  badge.title = PREEXISTING_HINT
  // the tooltip is not reachable by touch or keyboard: the same text for screen readers
  badge.append(h('span', { class: 'visually-hidden', text: ': ' + PREEXISTING_HINT }))
  return badge
}

function who (...children) {
  return h('div', { class: 'd-flex flex-column align-items-end align-items-md-start text-end text-md-start gap-1 text-break' }, ...children)
}

function userCell (row) {
  const name = fullName(row)
  const handle = row.username ? '@' + row.username : ''
  const main = name || handle
  return who(
    main ? personal(main, 'fw-semibold') : h('span', { class: 'fw-semibold smr-mono', text: 'ID ' + row.user_id }),
    name && handle ? sub(personal(handle)) : null,
    main ? sub(h('span', { class: 'smr-mono', text: 'ID ' + row.user_id })) : null,
    row.source === 'preexisting' ? preexistingBadge() : null)
}

function chatCell (row) {
  const type = has(TG_CHAT_TYPE, row.chat_type) ? row.chat_type : null
  return who(
    row.title ? personal(row.title, 'fw-semibold') : h('span', { class: 'fw-semibold', text: chatTypeLabel(type) + ' senza titolo' }),
    sub(icon(CHAT_TYPE_ICON[type] || 'people', { class: 'me-1' }), type ? TG_CHAT_TYPE[type] : 'Tipo sconosciuto',
      row.username ? ' · ' : null, row.username ? personal('@' + row.username) : null),
    sub(h('span', { class: 'smr-mono', text: 'ID ' + row.chat_id })),
    row.migrated_to ? sub('Diventato supergruppo: ', h('span', { class: 'smr-mono', text: 'ID ' + row.migrated_to })) : null,
    row.source === 'preexisting' ? preexistingBadge() : null)
}

function statusBadge (table, status) {
  const meta = has(table, status) ? table[status] : { label: String(status || '—'), tone: 'secondary', icon: 'question-circle' }
  const badge = toneBadge(meta.label, meta.tone, meta.icon)
  badge.dataset.status = String(status || '')
  return badge
}

function userStatusCell (row) {
  return h('div', { class: 'd-flex flex-wrap gap-1 justify-content-end justify-content-md-start' },
    statusBadge(TG_USER_STATUS, row.status),
    row.is_admin ? toneBadge('Amministratore del bot', 'primary', 'shield-lock') : null)
}

function actorNode (label) {
  const node = h('span', { text: label })
  return label.includes('@') ? pii(node) : node
}

function decisionCell (row) {
  const by = decidedByLabel(row.decided_by)
  if (!by && !row.decided_at) return null
  return who(by ? actorNode(by) : null, row.decided_at ? sub(h('span', { class: 'text-nowrap' }, timeEl(row.decided_at))) : null)
}

function memberCell (row) {
  return h('span', null, icon(row.is_member ? 'check-lg' : 'dash', { class: 'me-1' }), row.is_member ? 'Sì' : 'No')
}

function addedByCell (row) {
  return row.added_by_label ? personal(row.added_by_label, 'text-break') : null
}

function decisionLabel (kind, decision) {
  if (decision === 'allow') return kind === 'user' ? 'Autorizza' : 'Approva'
  return decision === 'refuse' ? 'Rifiuta' : 'Blocca…'
}

function actions (...buttons) {
  const list = buttons.flat().filter(Boolean)
  if (!list.length) return h('span', { class: 'visually-hidden', text: 'Nessuna azione' })
  return h('div', { class: 'd-flex flex-wrap gap-2 justify-content-md-end' }, ...list)
}

// ---------------------------------------------------------------------------
// Dialog bodies
// ---------------------------------------------------------------------------
/** A Telegram id input for formDialog (native validation, our own messages). */
function idInput (o) {
  const id = nextId('id')
  const hintId = id + '-hint'
  const feedbackId = id + '-feedback'
  const input = h('input', {
    id,
    name: o.name,
    type: 'text',
    class: 'form-control smr-mono',
    placeholder: o.placeholder,
    attrs: {
      required: true,
      pattern: o.pattern,
      maxlength: 24,
      autocomplete: 'off',
      autocapitalize: 'off',
      spellcheck: 'false',
      inputmode: o.inputmode || null,
      'aria-describedby': hintId + ' ' + feedbackId
    }
  })
  const feedback = h('div', { id: feedbackId, class: 'invalid-feedback' })
  input.addEventListener('invalid', () => { feedback.textContent = input.validity.valueMissing ? o.missing : o.invalid })
  const wrapper = h('div', { class: 'mb-3' },
    h('label', { class: 'form-label', for: id, text: o.label }),
    input,
    h('div', { id: hintId, class: 'form-text', text: o.hint }),
    feedback)
  return {
    wrapper,
    input,
    /** The id as a number, or an error text (beyond 53 bits). */
    value () {
      const n = Number(input.value.trim())
      return Number.isSafeInteger(n) ? n : 'ID non valido: è troppo lungo'
    }
  }
}

function autoSwitchField (checked) {
  const field = switchField({ label: AUTO_LABEL, checked, onChange: () => {} })
  const hintId = nextId('auto-hint')
  field.input.setAttribute('aria-describedby', hintId)
  field.input.name = 'auto_approve_groups'
  field.append(h('div', { id: hintId, class: 'form-text mt-0', text: AUTO_HINT }))
  return field
}

function errorText (error) {
  return (error && (error.detail || error.message)) || 'Operazione non riuscita'
}

// ---------------------------------------------------------------------------
// The view
// ---------------------------------------------------------------------------
export default function createView (ctx) {
  let counts = null
  let policies = null
  let limits = {}
  let pairing = { active: false, expires_at: null }
  // The pairing code just generated in this page (memory only), or null.
  let shownCode = null

  ctx.header({
    title: 'Autorizzazioni',
    description: 'Chi può usare il bot su Telegram: richieste di accesso, amministratori del bot, utenti, gruppi e canali. Gli accessi alla console sono in Accessi.'
  })

  function card (title, o, ...body) {
    const titleId = nextId('title')
    const opts = o || {}
    return h('section', { class: ['card smr-card smr-section', opts.class], aria: { labelledby: titleId } },
      h('div', { class: 'card-body' },
        h('div', { class: 'd-flex flex-wrap align-items-start justify-content-between gap-2 mb-2' },
          h('h2', { id: titleId, class: 'smr-card-title mb-0', text: title }),
          opts.actions ? h('div', { class: 'd-flex flex-wrap gap-2' }, ...opts.actions) : null),
        opts.hint ? h('p', { class: 'small text-body-secondary mb-3 smr-authz-hint', text: opts.hint }) : null,
        ...body))
  }

  function reloadAll () {
    for (const resource of [overview, requests, admins, users, chats]) resource.load({ force: true })
  }

  // ------------------------------------------------------------ summary
  const KPIS = [
    { key: 'pending', label: 'Richieste in attesa' },
    { key: 'admins', label: 'Amministratori del bot' },
    { key: 'users', label: 'Utenti autorizzati' },
    { key: 'chats', label: 'Gruppi approvati' }
  ]
  const kpiNodes = {}
  const kpiRow = h('div', { class: 'row g-3' }, ...KPIS.map((kpi) => {
    const labelId = nextId('kpi')
    const value = h('p', { class: 'smr-kpi-value mb-0', text: '—' })
    const extra = h('p', { class: 'smr-kpi-sub mb-0' })
    kpiNodes[kpi.key] = { value, extra }
    return h('div', { class: 'col-6 col-lg-3' },
      h('div', { class: 'card smr-card h-100', role: 'group', aria: { labelledby: labelId }, data: { kpi: kpi.key } },
        h('div', { class: 'card-body smr-kpi' },
          h('h3', { id: labelId, class: 'smr-kpi-label mb-0', text: kpi.label }),
          value, extra)))
  }))
  const noAdminAlert = h('div', { class: 'alert alert-info d-flex align-items-start gap-2 mt-3 mb-0 smr-authz-no-admin', hidden: true },
    icon('info-circle'),
    h('p', { class: 'mb-0', text: 'Nessun amministratore del bot: le richieste di accesso si possono gestire solo da qui. Per riceverle anche su Telegram imposta BOT_ADMIN_IDS, nomina un amministratore con il suo ID Telegram oppure genera un codice di abbinamento (in «Amministratori del bot»).' }))
  const summaryError = h('div', { hidden: true })
  const summaryCard = card('Riepilogo', { class: 'smr-authz-summary' }, kpiRow, noAdminAlert, summaryError)

  function setKpi (key, value, extra, attention) {
    const node = kpiNodes[key]
    node.value.textContent = fmtNumber(value)
    node.value.classList.toggle('text-warning-emphasis', Boolean(attention))
    node.extra.replaceChildren(...[
      attention ? toneBadge('Da gestire', 'warning', 'exclamation-triangle') : null,
      extra ? h('span', { class: attention ? 'ms-2' : null, text: extra }) : null
    ].filter(Boolean))
  }

  function renderSummary () {
    if (!counts) return
    const c = counts
    const users = c.users || {}
    const chats = c.chats || {}
    const pending = Number(c.pending) || 0
    setKpi('pending', pending,
      pending ? plural(users.pending, 'utente', 'utenti') + ' · ' + plural(chats.pending, 'gruppo', 'gruppi') : 'Nessuna da decidere',
      pending > 0)
    setKpi('admins', Number(c.admins) || 0, null, false)
    setKpi('users', Number(users.allowed) || 0, users.blocked ? plural(users.blocked, 'bloccato', 'bloccati') : null, false)
    setKpi('chats', Number(chats.allowed) || 0, chats.blocked ? plural(chats.blocked, 'bloccato', 'bloccati') : null, false)
    noAdminAlert.hidden = Number(c.admins) > 0
  }

  // ------------------------------------------------- pending requests
  const pendingUsersTable = dataTable({
    caption: 'Utenti in attesa di autorizzazione',
    columns: [
      { key: 'user', label: 'Utente', render: userCell },
      { key: 'requested', label: 'Richiesta', class: 'text-nowrap', render: (row) => timeEl(row.requested_at) },
      { key: 'actions', label: '', render: (row) => actions(USER_DECISIONS.pending.map((decision) => decisionButton('user', row, decision))) }
    ],
    rowKey: (row) => row.user_id,
    empty: { icon: 'person-check', title: 'Nessun utente in attesa' }
  })
  pendingUsersTable.el.classList.add('smr-authz-pending-users')
  const pendingChatsTable = dataTable({
    caption: 'Gruppi e canali in attesa di approvazione',
    columns: [
      { key: 'chat', label: 'Gruppo', render: chatCell },
      { key: 'added_by', label: 'Aggiunto da', render: addedByCell },
      { key: 'member', label: 'Il bot è nel gruppo', render: memberCell },
      { key: 'requested', label: 'Richiesta', class: 'text-nowrap', render: (row) => timeEl(row.requested_at) },
      { key: 'actions', label: '', render: (row) => actions(CHAT_DECISIONS.pending.map((decision) => decisionButton('chat', row, decision))) }
    ],
    rowKey: (row) => row.chat_id,
    empty: { icon: 'people', title: 'Nessun gruppo in attesa' }
  })
  pendingChatsTable.el.classList.add('smr-authz-pending-chats')
  const pendingUsersTitle = h('h3', { class: 'h6 mt-2 mb-2', text: 'Utenti' })
  const pendingChatsTitle = h('h3', { class: 'h6 mt-3 mb-2', text: 'Gruppi e canali' })
  const pendingUsersBox = h('div', { class: 'smr-authz-pending-users-box' }, pendingUsersTitle, pendingUsersTable.el)
  const pendingChatsBox = h('div', { class: 'smr-authz-pending-chats-box' }, pendingChatsTitle, pendingChatsTable.el)
  const pendingEmpty = h('div', { class: 'smr-authz-requests-empty', hidden: true },
    emptyState({
      icon: 'check2-circle',
      title: 'Nessuna richiesta in attesa',
      text: 'Quando qualcuno scrive al bot per la prima volta o lo aggiunge a un gruppo, la richiesta compare qui (e agli amministratori del bot, su Telegram).'
    }))
  const pendingCard = card('Richieste in attesa', {
    class: 'smr-authz-requests',
    hint: 'Rifiutato: può chiedere di nuovo dopo ' + fmtWindow(86400) + '. Bloccato: il bot lo ignora per sempre, senza rispondere.'
  }, pendingEmpty, pendingUsersBox, pendingChatsBox)
  const pendingHint = pendingCard.querySelector('.smr-authz-hint')

  function renderRequests (data) {
    const users = Array.isArray(data && data.users) ? data.users : []
    const chats = Array.isArray(data && data.chats) ? data.chats : []
    pendingUsersTable.setRows(users)
    pendingChatsTable.setRows(chats)
    pendingUsersTitle.textContent = 'Utenti (' + fmtNumber(users.length) + ')'
    pendingChatsTitle.textContent = 'Gruppi e canali (' + fmtNumber(chats.length) + ')'
    pendingUsersBox.hidden = !users.length
    pendingChatsBox.hidden = !chats.length
    pendingEmpty.hidden = Boolean(users.length || chats.length)
  }

  function decisionButton (kind, row, decision) {
    const look = DECISION_LOOK[decision]
    const label = decisionLabel(kind, decision)
    // the visible text starts the accessible name (label in name)
    const btn = h('button', { type: 'button', class: ['btn', 'btn-sm', 'btn-' + look.tone], data: { action: decision } },
      icon(look.icon), ' ' + label,
      h('span', { class: 'visually-hidden', text: ' ' + (kind === 'user' ? userText(row) : chatText(row)) }))
    btn.addEventListener('click', () => decide(kind, row, decision, btn))
    return btn
  }

  function decisionDone (kind, decision, row, res) {
    const user = kind === 'user'
    const name = user ? userText(row) : chatText(row)
    const status = DECISION_STATUS[decision]
    let text
    if (res && res.changed === false) {
      const table = user ? TG_USER_STATUS : TG_CHAT_STATUS
      text = name + ': già ' + table[status].label.toLowerCase()
    } else if (decision === 'allow') {
      text = (user ? 'Autorizzato: ' : 'Approvato: ') + name
    } else if (decision === 'refuse') {
      text = 'Rifiutato: ' + name + (!user && row.is_member ? ' (il bot esce dal gruppo)' : '')
    } else {
      text = 'Bloccato: ' + name
    }
    // the queued links of a refused or blocked user / group are cancelled
    const cancelled = Array.isArray(res && res.cancelled) ? res.cancelled.length : 0
    if (cancelled) text += ' · ' + plural(cancelled, 'link in coda annullato', 'link in coda annullati')
    return text
  }

  async function decide (kind, row, decision, button) {
    const user = kind === 'user'
    const name = user ? userText(row) : chatText(row)
    if (decision === 'block') {
      const ok = await confirmDialog({
        title: 'Bloccare ' + name + '?',
        message: user
          ? "Il bot ignorerà i suoi messaggi senza rispondere e non potrà più chiedere l'accesso. Potrai sbloccarlo da qui, autorizzandolo."
          : 'Il bot esce dal gruppo e ne uscirà ogni volta che qualcuno lo aggiunge. Potrai sbloccarlo da qui, approvandolo.',
        confirmLabel: 'Blocca',
        tone: 'danger'
      })
      if (!ok) return
    }
    const id = String(user ? row.user_id : row.chat_id)
    const path = 'api/access/' + (user ? 'users/' : 'chats/') + encodeURIComponent(id) + '/decision'
    const result = await runAction(button, () => api.post(path, { decision }), {
      busyText: 'Salvataggio della decisione…',
      success: (res) => decisionDone(kind, decision, row, res)
    })
    if (result) reloadAll()
  }

  // ------------------------------------------------------ bot admins
  const addAdminBtn = h('button', { type: 'button', class: 'btn btn-sm btn-primary' }, icon('person-plus'), ' Aggiungi amministratore…')
  addAdminBtn.addEventListener('click', () => adminDialog(null))

  const adminsTable = dataTable({
    caption: 'Amministratori del bot',
    columns: [
      { key: 'admin', label: 'Amministratore', render: userCell },
      { key: 'source', label: 'Origine', render: adminSourceBadge },
      { key: 'auto', label: 'Gruppi senza conferma', render: autoSwitch },
      { key: 'actions', label: '', render: (row) => actions(removeControl(row)) }
    ],
    rowKey: (row) => row.user_id,
    empty: {
      icon: 'shield-lock',
      title: 'Nessun amministratore del bot',
      text: 'Gli amministratori ricevono le richieste su Telegram e le decidono dal bot. Aggiungine uno con il suo ID Telegram o con un codice di abbinamento.'
    }
  })
  adminsTable.el.classList.add('smr-authz-admins')

  function adminSourceBadge (row) {
    const source = row.admin_source
    const look = has(ADMIN_SOURCE_LOOK, source) ? ADMIN_SOURCE_LOOK[source] : { tone: 'secondary', icon: 'question-circle' }
    return toneBadge(has(ADMIN_SOURCE, source) ? ADMIN_SOURCE[source] : String(source || '—'), look.tone, look.icon)
  }

  function autoSwitch (row) {
    const field = switchField({
      label: AUTO_LABEL,
      checked: Boolean(row.auto_approve_groups),
      onChange: (checked) => setAutoApprove(row, checked, field)
    })
    field.querySelector('label').append(h('span', { class: 'visually-hidden', text: ' (' + userText(row) + ')' }))
    field.input.dataset.action = 'auto'
    field.classList.add('mb-0')
    return field
  }

  async function setAutoApprove (row, checked, field) {
    const name = userText(row)
    const result = await runAction(field.input, () => api.post('api/access/admins/' + encodeURIComponent(String(row.user_id)), { auto_approve_groups: checked }), {
      success: () => checked ? name + ': i gruppi che aggiunge sono approvati senza conferma' : name + ': i gruppi che aggiunge vanno confermati'
    })
    if (!result) field.setValue(!checked)
    admins.load({ force: true })
  }

  function removeControl (row) {
    if (row.admin_source === 'config') {
      const noteId = nextId('config-note')
      return h('div', { class: 'd-flex flex-column align-items-end align-items-md-end gap-1 smr-authz-config-admin' },
        h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger', disabled: true, aria: { describedby: noteId } },
          icon('person-dash'), ' Rimuovi…', h('span', { class: 'visually-hidden', text: ' ' + userText(row) })),
        h('span', { id: noteId, class: 'small text-body-secondary text-end', text: CONFIG_ADMIN_NOTE }))
    }
    const btn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger', data: { action: 'remove' } },
      icon('person-dash'), ' Rimuovi…', h('span', { class: 'visually-hidden', text: ' ' + userText(row) }))
    btn.addEventListener('click', async () => {
      const name = userText(row)
      const ok = await confirmDialog({
        title: 'Rimuovere ' + name + ' dagli amministratori del bot?',
        message: 'Resta autorizzato a usare il bot, ma non riceve più le richieste di accesso e non può più deciderle.',
        confirmLabel: 'Rimuovi',
        tone: 'danger'
      })
      if (!ok) return
      const result = await runAction(btn, () => api.post('api/access/admins/' + encodeURIComponent(String(row.user_id)) + '/remove', {}), {
        success: () => 'Rimosso dagli amministratori del bot: ' + name
      })
      if (result) reloadAll()
    })
    return btn
  }

  /** Name an administrator: `row` from the users list, or null (by Telegram id). */
  function adminDialog (row) {
    const idField = row
      ? null
      : idInput({
        name: 'user_id',
        label: 'ID Telegram',
        pattern: USER_ID_PATTERN,
        inputmode: 'numeric',
        placeholder: 'es. 123456789',
        hint: "Un numero positivo. Chi scrive al bot quando l'accesso è chiuso riceve il proprio ID; se non lo conosci, usa un codice di abbinamento.",
        missing: "Inserisci l'ID Telegram",
        invalid: "ID non valido: è un numero positivo, senza spazi né segni"
      })
    const auto = autoSwitchField(Boolean(row && row.auto_approve_groups))
    const name = row ? userText(row) : null
    const body = h('div', { class: 'smr-authz-dialog' },
      row
        ? h('p', { class: 'smr-dialog-message', text: name + ' riceverà le richieste di accesso su Telegram e potrà deciderle dal bot.' })
        : h('p', { class: 'smr-dialog-message', text: 'Riceverà le richieste di accesso su Telegram e potrà deciderle dal bot.' }),
      idField ? idField.wrapper : null,
      auto)
    return formDialog({
      title: row ? 'Nominare ' + name + ' amministratore del bot?' : 'Aggiungi amministratore del bot',
      body,
      submitLabel: row ? 'Nomina amministratore' : 'Aggiungi',
      onSubmit: async () => {
        const userId = row ? row.user_id : idField.value()
        if (typeof userId === 'string') return userId
        let res
        try {
          res = await api.post('api/access/admins', { user_id: userId, auto_approve_groups: auto.input.checked }, { quiet: true })
        } catch (error) {
          return errorText(error)
        }
        toast('Amministratore del bot: ' + userText((res && res.user) || { user_id: userId }), { tone: 'success' })
        reloadAll()
        return true
      }
    })
  }

  // ------------------------------------------------- pairing code
  const pairingBox = h('div', { class: 'smr-authz-pairing' })
  let countdown = null // the countdown paragraph while a code is shown
  let renderedTtl = null

  /** Until `iso` on the server's clock (the Date header has whole seconds: a skew under 2 s is noise). */
  function remainingMs (iso, ttlSeconds) {
    const end = Date.parse(iso || '')
    if (!Number.isFinite(end)) return 0
    const skew = api.activity().skewMs
    const left = end - (Date.now() + (Math.abs(skew) > 2000 ? skew : 0))
    return ttlSeconds ? Math.min(left, ttlSeconds * 1000) : left
  }

  function countdownText (iso, ttlSeconds) {
    const seconds = Math.max(0, Math.ceil(remainingMs(iso, ttlSeconds) / 1000))
    const m = Math.floor(seconds / 60)
    const s = String(seconds % 60).padStart(2, '0')
    return 'Scade tra ' + m + ':' + s + ' (alle ' + hhmm(iso) + ')'
  }

  function pairingButton (label, iconName, tone, run) {
    const btn = h('button', { type: 'button', class: ['btn', 'btn-sm', 'btn-' + tone] }, icon(iconName), ' ' + label)
    btn.addEventListener('click', () => run(btn))
    return btn
  }

  function renderPairing () {
    const ttl = Number(limits.pairing_ttl_seconds) || 600
    renderedTtl = ttl
    const parts = []
    countdown = null
    if (shownCode) {
      const code = shownCode.code
      const labelId = nextId('code-label')
      const codeEl = pii(h('span', { class: 'fs-2 fw-semibold smr-mono smr-authz-code', tabIndex: 0, text: code, aria: { describedby: labelId } }))
      countdown = h('p', { class: 'small text-body-secondary mb-2 smr-authz-countdown', role: 'timer', text: countdownText(shownCode.expiresAt, shownCode.ttl) })
      parts.push(h('div', { class: 'border rounded p-3 smr-authz-code-box', role: 'group', aria: { labelledby: labelId } },
        h('p', { id: labelId, class: 'small text-body-secondary mb-1', text: 'Codice di abbinamento (vale una volta sola: copialo ora, non verrà più mostrato)' }),
        h('div', { class: 'd-flex flex-wrap align-items-center gap-2 mb-2' }, codeEl, copyButton('/abbina ' + code, 'Copia il comando /abbina')),
        h('p', { class: 'mb-1 smr-authz-instruction' },
          'Invia ', pii(h('span', { class: 'smr-mono fw-semibold', text: '/abbina ' + code })),
          ' al bot in una chat privata entro ' + fmtWindow(shownCode.ttl || ttl) + ': diventi amministratore del bot'),
        countdown,
        h('div', { class: 'd-flex flex-wrap gap-2' },
          pairingButton('Annulla il codice', 'x-circle', 'outline-danger', cancelPairing),
          pairingButton('Genera un nuovo codice', 'arrow-repeat', 'outline-secondary', createPairing))))
    } else if (pairing.active) {
      parts.push(h('p', { class: 'mb-2 smr-authz-active' }, icon('key', { class: 'me-1' }), 'Codice attivo fino alle ' + hhmm(pairing.expires_at)),
        h('p', { class: 'small text-body-secondary mb-2', text: 'Il codice si vede solo appena generato: se non lo hai più, generane uno nuovo (sostituisce questo).' }),
        h('div', { class: 'd-flex flex-wrap gap-2' },
          pairingButton('Annulla il codice', 'x-circle', 'outline-danger', cancelPairing),
          pairingButton('Genera un nuovo codice', 'arrow-repeat', 'outline-secondary', createPairing)))
    } else {
      parts.push(pairingButton('Genera codice di abbinamento', 'key', 'outline-primary', createPairing))
    }
    pairingBox.replaceChildren(
      h('h3', { class: 'h6 mb-1', text: 'Codice di abbinamento' }),
      h('p', { class: 'small text-body-secondary mb-2', text: 'Chi invia il codice al bot in privato diventa amministratore del bot: utile quando non conosci il suo ID Telegram. Vale una volta sola, per ' + fmtWindow(ttl) + '.' }),
      ...parts)
  }

  async function createPairing (button) {
    const res = await runAction(button, () => api.post('api/access/pairing', {}), { busyText: 'Generazione del codice…' })
    if (!res || !res.code) return
    shownCode = { code: String(res.code), expiresAt: res.expires_at, ttl: Number(res.ttl_seconds) || null, createdAt: Date.now() }
    pairing = { active: true, expires_at: res.expires_at }
    renderPairing()
    const codeEl = pairingBox.querySelector('.smr-authz-code')
    if (codeEl) codeEl.focus()
  }

  async function cancelPairing (button) {
    const res = await runAction(button, () => api.post('api/access/pairing/cancel', {}), {
      success: (r) => r && r.cancelled ? 'Codice di abbinamento annullato' : 'Nessun codice attivo da annullare'
    })
    if (!res) return
    shownCode = null
    pairing = { active: false, expires_at: null }
    renderPairing()
    const next = pairingBox.querySelector('button')
    if (next) next.focus()
    overview.load({ force: true })
  }

  function tickPairing () {
    if (shownCode) {
      if (remainingMs(shownCode.expiresAt) > 0) {
        if (countdown) countdown.textContent = countdownText(shownCode.expiresAt, shownCode.ttl)
        return
      }
      shownCode = null
      pairing = { active: false, expires_at: null }
      renderPairing()
      announce('Il codice di abbinamento è scaduto')
      overview.invalidate()
    } else if (pairing.active && remainingMs(pairing.expires_at) <= 0) {
      pairing = { active: false, expires_at: null }
      renderPairing()
    }
  }
  ctx.every(1000, tickPairing)

  /** The pairing state of api/access (`started`: when that load began). */
  function syncPairing (state, started) {
    const next = { active: Boolean(state && state.active), expires_at: (state && state.expires_at) || null }
    // a load that began before the code was made does not know it yet
    if (shownCode && started > shownCode.createdAt && (!next.active || next.expires_at !== shownCode.expiresAt)) {
      shownCode = null
      toast('Il codice di abbinamento non è più valido: è stato usato, annullato o sostituito', { tone: 'info' })
    }
    if (shownCode) return
    // re-rendered only when it changed: the focus may be on its buttons
    const ttl = Number(limits.pairing_ttl_seconds) || 600
    if (next.active === pairing.active && next.expires_at === pairing.expires_at && ttl === renderedTtl) return
    pairing = next
    renderPairing()
  }

  const adminsCard = card('Amministratori del bot', {
    class: 'smr-authz-admins-card',
    actions: [addAdminBtn],
    hint: 'Ricevono le richieste di accesso su Telegram e le decidono dal bot. «Senza conferma»: i gruppi a cui aggiungono il bot sono approvati subito.'
  }, adminsTable.el, h('hr', { class: 'my-3' }), pairingBox)

  // ------------------------------------------------------ users list
  const usersState = { status: '', q: '', offset: 0, limit: null }
  const usersSummary = h('p', { class: 'small text-body-secondary mb-0 smr-authz-users-summary' })
  const usersStatus = selectField({
    label: 'Stato',
    allLabel: 'Tutti gli stati',
    options: Object.entries(TG_USER_STATUS).map(([value, meta]) => ({ value, label: meta.label })),
    onChange: (value) => { usersState.status = value; usersState.offset = 0; users.load({ force: true }) }
  })
  const usersSearch = searchField({
    label: 'Cerca un utente',
    placeholder: 'Nome, @username o ID',
    maxLength: SEARCH_MAX,
    onInput: (value) => {
      if (value === usersState.q) return
      usersState.q = value
      usersState.offset = 0
      users.load({ force: true })
    }
  })
  const authorizeByIdBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-primary' }, icon('person-check'), ' Autorizza un utente per ID…')
  authorizeByIdBtn.addEventListener('click', () => authorizeUserById())

  function userActions (row) {
    if (row.is_admin) return actions()
    const list = (USER_DECISIONS[row.status] || ['allow', 'block']).map((decision) => decisionButton('user', row, decision))
    if (row.status !== 'blocked') {
      const btn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-primary', data: { action: 'admin' } },
        icon('shield-plus'), ' Nomina amministratore…', h('span', { class: 'visually-hidden', text: ' ' + userText(row) }))
      btn.addEventListener('click', () => adminDialog(row))
      list.push(btn)
    }
    return actions(list)
  }

  const usersEmpty = { icon: 'people', title: 'Nessun utente', text: 'Gli utenti compaiono qui quando scrivono al bot o aggiungono il bot a un gruppo.' }
  const usersTable = dataTable({
    caption: 'Utenti Telegram',
    columns: [
      { key: 'user', label: 'Utente', render: userCell },
      { key: 'status', label: 'Stato', render: userStatusCell },
      { key: 'requested', label: 'Richiesta', class: 'text-nowrap', render: (row) => (row.requested_at ? timeEl(row.requested_at) : null) },
      { key: 'decision', label: 'Decisione', render: decisionCell },
      { key: 'actions', label: '', render: userActions }
    ],
    rowKey: (row) => row.user_id,
    empty: usersEmpty
  })
  usersTable.el.classList.add('smr-authz-users')
  const usersPager = pager({ label: 'Pagine degli utenti', onChange: (offset) => { usersState.offset = offset; users.load({ force: true }) } })

  const usersCard = card('Utenti Telegram', {
    class: 'smr-authz-users-card',
    actions: [authorizeByIdBtn],
    hint: 'Chi usa il bot in privato. Un amministratore del bot è sempre autorizzato: si gestisce nella sezione qui sopra.'
  },
  h('div', { class: 'row g-2 align-items-end mb-3', role: 'search', aria: { label: 'Filtri degli utenti' } },
    h('div', { class: 'col-12 col-md-4 col-lg-3' }, usersStatus),
    h('div', { class: 'col-12 col-md-5 col-lg-4' }, usersSearch),
    h('div', { class: 'col-12 col-md-3 col-lg-5' }, usersSummary)),
  usersTable.el, usersPager.el)

  function authorizeUserById () {
    const field = idInput({
      name: 'user_id',
      label: 'ID Telegram',
      pattern: USER_ID_PATTERN,
      inputmode: 'numeric',
      placeholder: 'es. 123456789',
      hint: "Un numero positivo. Chi scrive al bot quando l'accesso è chiuso riceve il proprio ID da comunicarti.",
      missing: "Inserisci l'ID Telegram",
      invalid: 'ID non valido: è un numero positivo, senza spazi né segni'
    })
    formDialog({
      title: 'Autorizza un utente per ID',
      body: h('div', { class: 'smr-authz-dialog' },
        h('p', { class: 'smr-dialog-message', text: 'Potrà usare il bot in privato, anche se non gli ha ancora scritto.' }),
        field.wrapper),
      submitLabel: 'Autorizza',
      onSubmit: async () => {
        const userId = field.value()
        if (typeof userId === 'string') return userId
        let res
        try {
          res = await api.post('api/access/users', { user_id: userId, decision: 'allow' }, { quiet: true })
        } catch (error) {
          return errorText(error)
        }
        const name = userText((res && res.user) || { user_id: userId })
        toast(res && res.changed === false ? name + ': già autorizzato' : 'Autorizzato: ' + name, { tone: 'success' })
        reloadAll()
        return true
      }
    })
  }

  // ------------------------------------------------------ chats list
  const chatsState = { status: '', q: '', offset: 0, limit: null }
  const chatsSummary = h('p', { class: 'small text-body-secondary mb-0 smr-authz-chats-summary' })
  const chatsStatus = selectField({
    label: 'Stato',
    allLabel: 'Tutti gli stati',
    options: Object.entries(TG_CHAT_STATUS).map(([value, meta]) => ({ value, label: meta.label })),
    onChange: (value) => { chatsState.status = value; chatsState.offset = 0; chats.load({ force: true }) }
  })
  const chatsSearch = searchField({
    label: 'Cerca un gruppo',
    placeholder: 'Titolo, @username o ID',
    maxLength: SEARCH_MAX,
    onInput: (value) => {
      if (value === chatsState.q) return
      chatsState.q = value
      chatsState.offset = 0
      chats.load({ force: true })
    }
  })
  const approveByIdBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-primary' }, icon('check2-circle'), ' Approva un gruppo per ID…')
  approveByIdBtn.addEventListener('click', () => approveChatById())

  const chatsEmpty = { icon: 'people', title: 'Nessun gruppo', text: 'Un gruppo o un canale compare qui, con il suo ID, appena qualcuno aggiunge il bot.' }
  const chatsTable = dataTable({
    caption: 'Gruppi e canali',
    columns: [
      { key: 'chat', label: 'Gruppo', render: chatCell },
      { key: 'status', label: 'Stato', render: (row) => statusBadge(TG_CHAT_STATUS, row.status) },
      { key: 'member', label: 'Il bot è nel gruppo', render: memberCell },
      { key: 'added_by', label: 'Aggiunto da', render: addedByCell },
      { key: 'decision', label: 'Decisione', render: decisionCell },
      { key: 'actions', label: '', render: (row) => actions((CHAT_DECISIONS[row.status] || ['allow', 'block']).map((decision) => decisionButton('chat', row, decision))) }
    ],
    rowKey: (row) => row.chat_id,
    empty: chatsEmpty
  })
  chatsTable.el.classList.add('smr-authz-chats')
  const chatsPager = pager({ label: 'Pagine dei gruppi', onChange: (offset) => { chatsState.offset = offset; chats.load({ force: true }) } })

  const chatsCard = card('Gruppi e canali', {
    class: 'smr-authz-chats-card',
    actions: [approveByIdBtn],
    hint: 'Rifiutare o bloccare un gruppo in cui c\'è il bot lo fa uscire. Approvare un gruppo in cui il bot non è ancora lo autorizza in anticipo.'
  },
  h('div', { class: 'row g-2 align-items-end mb-3', role: 'search', aria: { label: 'Filtri dei gruppi' } },
    h('div', { class: 'col-12 col-md-4 col-lg-3' }, chatsStatus),
    h('div', { class: 'col-12 col-md-5 col-lg-4' }, chatsSearch),
    h('div', { class: 'col-12 col-md-3 col-lg-5' }, chatsSummary)),
  chatsTable.el, chatsPager.el)

  function approveChatById () {
    const field = idInput({
      name: 'chat_id',
      label: 'ID del gruppo o del canale',
      pattern: CHAT_ID_PATTERN,
      placeholder: 'es. -1001234567890',
      hint: 'Un numero negativo (supergruppi e canali iniziano con -100). Un gruppo compare in «Gruppi e canali», con il suo ID, appena qualcuno aggiunge il bot: approvarlo prima lo autorizza in anticipo.',
      missing: "Inserisci l'ID del gruppo",
      invalid: 'ID non valido: è un numero negativo, es. -1001234567890'
    })
    formDialog({
      title: 'Approva un gruppo per ID',
      body: h('div', { class: 'smr-authz-dialog' },
        h('p', { class: 'smr-dialog-message', text: 'Il bot servirà il gruppo o il canale appena qualcuno lo aggiunge (o subito, se c\'è già).' }),
        field.wrapper),
      submitLabel: 'Approva',
      onSubmit: async () => {
        const chatId = field.value()
        if (typeof chatId === 'string') return chatId
        let res
        try {
          res = await api.post('api/access/chats', { chat_id: chatId, decision: 'allow' }, { quiet: true })
        } catch (error) {
          return errorText(error)
        }
        const name = chatText((res && res.chat) || { chat_id: chatId })
        toast(res && res.changed === false ? name + ': già approvato' : 'Approvato: ' + name, { tone: 'success' })
        reloadAll()
        return true
      }
    })
  }

  // --------------------------------------------------------- policies
  const policyFields = {}
  const policyGrid = h('div', { class: 'row g-3' })
  for (const name of POLICY_NAMES) {
    const def = ACCESS_POLICY[name]
    const id = nextId('policy-' + name)
    const hintId = id + '-hint'
    const sourceId = id + '-source'
    const select = h('select', { id, name, class: 'form-select', attrs: { 'aria-describedby': hintId + ' ' + sourceId } })
    const hint = h('div', { id: hintId, class: 'form-text smr-authz-policy-hint' })
    const source = h('div', { id: sourceId, class: 'small text-body-secondary mt-1 smr-authz-policy-source' })
    const field = { name, def, select, hint, source, dirty: false, defaultValue: null }
    select.addEventListener('change', () => {
      field.dirty = true
      renderPolicyHint(field)
    })
    policyFields[name] = field
    policyGrid.append(h('div', { class: 'col-12 col-lg-4', data: { policy: name } },
      h('label', { class: 'form-label fw-semibold', for: id, text: def.label }), select, hint, source))
  }
  const saveBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, icon('check-lg'), ' Salva')
  const policyHelp = h('details', { class: 'mt-3 small smr-authz-policy-help' },
    h('summary', { class: 'text-body-secondary' }, icon('question-circle', { class: 'me-1' }), 'Cosa significano le opzioni'),
    ...POLICY_NAMES.map((name) => h('div', { class: 'mt-2' },
      h('p', { class: 'fw-semibold mb-1', text: ACCESS_POLICY[name].label }),
      h('dl', { class: 'mb-0 ms-3' }, ...Object.values(ACCESS_POLICY[name].options).flatMap((option) => [
        h('dt', { class: 'fw-semibold', text: option.label }),
        h('dd', { class: 'mb-1', text: option.hint })
      ])))))
  const policyLimits = h('p', { class: 'small text-body-secondary mt-3 mb-0 smr-authz-limits' })
  const policyForm = h('form', { class: 'smr-authz-policies', attrs: { novalidate: true } },
    policyGrid,
    h('div', { class: 'd-flex flex-wrap gap-2 mt-3' }, saveBtn),
    policyHelp,
    policyLimits)
  const policyError = h('div', { hidden: true })
  const policiesCard = card('Criteri di accesso', {
    class: 'smr-authz-policies-card',
    hint: '«Predefinito» usa il valore della configurazione (variabili ACCESS_*): cambia se cambia la configurazione.'
  }, policyForm, policyError)

  function optionMeta (field, value) {
    return has(field.def.options, value) ? field.def.options[value] : { label: String(value || '—'), hint: '' }
  }

  function renderPolicyHint (field) {
    const value = field.select.value
    if (value === 'default') {
      const meta = optionMeta(field, field.defaultValue)
      field.hint.textContent = 'Predefinito: ' + meta.label + '. ' + meta.hint
    } else {
      field.hint.textContent = optionMeta(field, value).hint
    }
  }

  function storedValue (name) {
    return policies && policies.sources && policies.sources[name] === 'database' ? policies[name] : 'default'
  }

  function renderPolicies () {
    if (!policies) return
    for (const name of POLICY_NAMES) {
      const field = policyFields[name]
      const fallback = (policies.defaults && policies.defaults[name]) || null
      if (field.defaultValue !== fallback || !field.select.options.length) {
        const keep = field.select.value
        field.defaultValue = fallback
        field.select.replaceChildren(
          h('option', { value: 'default', text: 'Predefinito (' + optionMeta(field, fallback).label + ')' }),
          ...Object.entries(field.def.options).map(([value, option]) => h('option', { value, text: option.label })))
        if (field.dirty && keep) field.select.value = keep
      }
      if (!field.dirty) field.select.value = storedValue(name)
      renderPolicyHint(field)
      const current = optionMeta(field, policies[name]).label
      const updated = policies.updated && policies.updated[name]
      if (policies.sources && policies.sources[name] === 'database' && updated) {
        const by = updated.by ? actorNode(decidedByLabel(updated.by)) : h('span', { text: 'sconosciuto' })
        field.source.replaceChildren('In uso: ' + current + ' · impostato da ', by, updated.at ? ' il ' + fmtDate(updated.at) : '')
      } else {
        field.source.replaceChildren('In uso: ' + current + ' · predefinito della configurazione (' + field.def.setting + ')')
      }
    }
  }

  function renderLimits () {
    const parts = []
    if (limits.request_cooldown_seconds) parts.push('Chi viene rifiutato può chiedere di nuovo dopo ' + fmtWindow(limits.request_cooldown_seconds) + '.')
    if (limits.notify_limit_per_hour) parts.push('Agli amministratori arrivano al massimo ' + fmtNumber(limits.notify_limit_per_hour) + ' messaggi di richiesta all\'ora: le altre richieste compaiono solo qui e in /richieste.')
    policyLimits.textContent = parts.join(' ')
    policyLimits.hidden = !parts.length
    const cooldown = Number(limits.request_cooldown_seconds) || 86400
    if (pendingHint) pendingHint.textContent = 'Rifiutato: può chiedere di nuovo dopo ' + fmtWindow(cooldown) + '. Bloccato: il bot lo ignora per sempre, senza rispondere.'
  }

  policyForm.addEventListener('submit', async (event) => {
    event.preventDefault()
    if (!policies) return
    const changes = {}
    for (const name of POLICY_NAMES) {
      const value = policyFields[name].select.value
      if (value && value !== storedValue(name)) changes[name] = value
    }
    if (!Object.keys(changes).length) {
      for (const name of POLICY_NAMES) policyFields[name].dirty = false
      toast('Nessuna modifica da salvare', { tone: 'info' })
      return
    }
    const res = await runAction(saveBtn, () => api.post('api/access/policies', changes), {
      busyText: 'Salvataggio dei criteri…',
      success: () => 'Criteri di accesso salvati'
    })
    if (!res) return
    for (const name of POLICY_NAMES) policyFields[name].dirty = false
    if (res.policies) {
      policies = res.policies
      renderPolicies()
    }
    overview.load({ force: true })
  })

  // -------------------------------------------------------- resources
  const overview = ctx.resource(async (signal) => {
    const started = Date.now()
    const data = await api.get('api/access', null, { signal, quiet: true })
    return { data, started }
  }, {
    name: 'access-overview',
    primary: true,
    reloadOn: EVENTS.overview,
    onData: ({ data, started }) => {
      counts = data.counts || {}
      policies = data.policies || null
      limits = data.limits || {}
      summaryError.hidden = true
      kpiRow.hidden = false
      policyError.hidden = true
      policyForm.hidden = false
      renderSummary()
      renderPolicies()
      renderLimits()
      syncPairing(data.pairing, started)
      ctx.setNavBadge('authorization', Number(counts.pending) || null, 'warning')
    },
    onError: (error) => {
      const retry = () => overview.load({ force: true })
      summaryError.replaceChildren(errorState(error, retry))
      summaryError.hidden = false
      if (!counts) kpiRow.hidden = true
      if (!policies) {
        policyForm.hidden = true
        policyError.replaceChildren(errorState(error, retry))
        policyError.hidden = false
      }
    }
  })

  const requests = ctx.resource((signal) => api.get('api/access/requests', null, { signal, quiet: true }), {
    name: 'access-requests',
    primary: true,
    reloadOn: EVENTS.requests,
    onLoading: (busy) => {
      if (!busy) return
      pendingUsersTable.setLoading()
      pendingChatsTable.setLoading()
    },
    onData: renderRequests,
    onError: (error) => {
      const retry = () => requests.load({ force: true })
      pendingEmpty.hidden = true
      pendingUsersBox.hidden = false
      pendingChatsBox.hidden = true
      pendingUsersTable.setError(error, retry)
    }
  })

  const admins = ctx.resource((signal) => api.get('api/access/users', { admins: true, limit: ADMINS_MAX }, { signal, quiet: true }), {
    name: 'access-admins',
    primary: true,
    reloadOn: EVENTS.admins,
    onLoading: (busy) => { if (busy) adminsTable.setLoading() },
    onData: (data) => {
      // a stable order: the switch must not move its row
      const items = (Array.isArray(data && data.items) ? data.items : []).slice().sort((a, b) =>
        (a.admin_source === 'config' ? 0 : 1) - (b.admin_source === 'config' ? 0 : 1) || a.user_id - b.user_id)
      adminsTable.setRows(items)
    },
    onError: (error) => adminsTable.setError(error, () => admins.load({ force: true }))
  })

  function listKey (state) {
    return JSON.stringify([state.status, state.q, state.offset, state.limit])
  }

  function listLoader (path, state) {
    return async (signal) => {
      const limit = pageSize()
      state.limit = limit
      const key = listKey(state)
      const data = await api.get(path, { status: state.status || null, q: state.q || null, limit, offset: state.offset }, { signal, quiet: true })
      return { key, data, limit }
    }
  }

  function listData (o) {
    return ({ key, data, limit }) => {
      // the filters changed while it loaded: the next load is on its way
      if (key !== listKey(o.state)) return
      const items = Array.isArray(data && data.items) ? data.items : []
      const total = Number(data && data.total) || 0
      if (!items.length && o.state.offset > 0 && total > 0) {
        o.state.offset = Math.max(0, Math.floor((total - 1) / limit) * limit)
        o.resource().load({ force: true })
        return
      }
      const filtered = Boolean(o.state.status || o.state.q)
      Object.assign(o.empty, filtered ? o.emptyFiltered : o.emptyAll)
      o.table.setRows(items)
      o.pager.update({ total, offset: o.state.offset, limit })
      o.pager.el.hidden = total <= limit
      o.summary.textContent = filtered ? plural(total, o.one + ' trovato', o.many + ' trovati') : plural(total, o.one, o.many)
    }
  }

  const users = ctx.resource(listLoader('api/access/users', usersState), {
    name: 'access-users',
    primary: true,
    reloadOn: EVENTS.users,
    onLoading: (busy) => { if (busy) usersTable.setLoading() },
    onData: listData({
      state: usersState,
      resource: () => users,
      table: usersTable,
      pager: usersPager,
      summary: usersSummary,
      empty: usersEmpty,
      emptyAll: { icon: 'people', title: 'Nessun utente', text: 'Gli utenti compaiono qui quando scrivono al bot o aggiungono il bot a un gruppo.' },
      emptyFiltered: { icon: 'search', title: 'Nessun utente corrisponde ai filtri', text: 'Cambia lo stato o la ricerca.' },
      one: 'utente',
      many: 'utenti'
    }),
    onError: (error) => usersTable.setError(error, () => users.load({ force: true }))
  })

  const chats = ctx.resource(listLoader('api/access/chats', chatsState), {
    name: 'access-chats',
    primary: true,
    reloadOn: EVENTS.chats,
    onLoading: (busy) => { if (busy) chatsTable.setLoading() },
    onData: listData({
      state: chatsState,
      resource: () => chats,
      table: chatsTable,
      pager: chatsPager,
      summary: chatsSummary,
      empty: chatsEmpty,
      emptyAll: { icon: 'people', title: 'Nessun gruppo', text: 'Un gruppo o un canale compare qui, con il suo ID, appena qualcuno aggiunge il bot.' },
      emptyFiltered: { icon: 'search', title: 'Nessun gruppo corrisponde ai filtri', text: 'Cambia lo stato o la ricerca.' },
      one: 'gruppo',
      many: 'gruppi'
    }),
    onError: (error) => chatsTable.setError(error, () => chats.load({ force: true }))
  })

  renderPairing()
  ctx.root.append(summaryCard, pendingCard, adminsCard, usersCard, chatsCard, policiesCard)

  return {
    show () {
      const size = pageSize()
      // the page size of the other views changed meanwhile
      for (const [state, resource] of [[usersState, users], [chatsState, chats]]) {
        if (state.limit && state.limit !== size) {
          state.offset = 0
          resource.load({ force: true })
        }
      }
    },
    dispose () {
      shownCode = null
    }
  }
}

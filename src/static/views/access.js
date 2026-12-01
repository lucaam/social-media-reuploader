/*
 * Accessi (#/access): your session, every console session, and the users
 * with a role.
 *
 * - "La tua sessione" reads api/me from the store (me.session when the
 *   server sends it, else the current row of api/sessions).
 * - Sessioni: "Termina…" (confirm), "Termina tutte le altre…" (typed
 *   TERMINA), "Mostra anche le sessioni concluse" (include_ended=1).
 * - Utenti: search (q), pager, role changes always confirmed (typed CONFERMO
 *   to demote or delete yourself), "Aggiungi utente"; server errors (409:
 *   the last administrator, a duplicate e-mail) are shown inside the dialog.
 */
import { runAction } from '../core/actions.js'
import * as api from '../core/api.js'
import { displayName, logout } from '../core/auth.js'
import { authBadge, roleBadge, toneBadge } from '../core/badges.js'
import { confirmDialog, formDialog } from '../core/dialog.js'
import { h, icon, loadStylesheet, pii, timeEl } from '../core/dom.js'
import { searchField, switchField } from '../core/filters.js'
import { fmtAgo, fmtDate, fmtNumber, fmtWindow, shortUserAgent } from '../core/format.js'
import { ROLE } from '../core/labels.js'
import { pager } from '../core/pager.js'
import { setQuery } from '../core/router.js'
import * as store from '../core/state.js'
import { dataTable } from '../core/table.js'
import { getPref } from '../core/theme.js'
import { toast } from '../core/toast.js'

loadStylesheet('static/views/access.css')

const SESSION_EVENTS = ['gui_login', 'gui_logout', 'gui_sessions_revoked']
const EMAIL_PATTERN = '[^@\\s]{1,64}@[^@\\s]{1,255}'
const SELF_WARNING = "Perderai l'accesso alla console se non sei amministratore tramite gruppo o token."
const CONFIRM_WORD = 'CONFERMO'
const PAGE_SIZES = [25, 50, 100]

let counter = 0
const nextId = (prefix) => 'smr-access-' + prefix + '-' + (++counter)

function plural (n, one, many) {
  const value = Number(n) || 0
  return fmtNumber(value) + ' ' + (value === 1 ? one : many)
}

function pageSize () {
  const value = Number(getPref('page-size', '25'))
  return PAGE_SIZES.includes(value) ? value : 25
}

function card (title, opts, ...body) {
  const o = opts || {}
  const titleId = nextId('title')
  return h('section', { class: ['card smr-card smr-section', o.class], aria: { labelledby: titleId } },
    h('div', { class: 'card-body' },
      h('div', { class: 'smr-access-card-head' },
        h('h2', { id: titleId, class: 'smr-card-title mb-0', text: title }),
        o.actions ? h('div', { class: 'smr-access-card-actions' }, ...o.actions) : null),
      o.subtitle || null,
      ...body))
}

function personal (text, opts) {
  const o = opts || {}
  return pii(h('span', { class: o.class, text: String(text) }))
}

function who (session) {
  const name = session.who || '—'
  return session.auth === 'oauth' || String(name).includes('@') ? personal(name, { class: 'smr-access-who' }) : h('span', { class: 'smr-access-who', text: name })
}

/**
 * A confirmation that shows server errors inline (formDialog): resolves true
 * when o.run() succeeded. o: { title, message, submitLabel, tone, typed,
 * warning, run }.
 */
function actionDialog (o) {
  const tone = o.tone === 'danger' ? 'danger' : 'primary'
  const parts = [h('p', { class: 'smr-dialog-message', text: o.message })]
  if (o.warning) {
    parts.push(h('div', { class: 'smr-access-warning tone-warning' }, icon('exclamation-triangle'), h('span', { text: o.warning })))
  }
  let input = null
  if (o.typed) {
    const inputId = nextId('typed')
    input = h('input', {
      id: inputId,
      name: 'confirmation',
      type: 'text',
      class: 'form-control smr-mono',
      attrs: { autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', required: true }
    })
    parts.push(h('div', { class: 'smr-dialog-typed' },
      h('label', { class: 'form-label', for: inputId }, 'Per confermare scrivi ', h('strong', { class: 'smr-mono', text: o.typed })),
      input))
  }
  const body = h('div', { class: 'smr-access-dialog' }, ...parts)
  const done = formDialog({
    title: o.title,
    body,
    submitLabel: o.submitLabel,
    tone,
    onSubmit: async () => {
      if (input && input.value !== o.typed) return 'Scrivi ' + o.typed + ' per confermare'
      try {
        await o.run()
        return true
      } catch (error) {
        return (error && (error.detail || error.message)) || 'Operazione non riuscita'
      }
    }
  })
  // the dialog is open now: typed confirmation keeps the button disabled,
  // destructive confirmations focus the cancel button
  const form = body.closest('form')
  if (form) {
    const submit = form.querySelector('button[type=submit]')
    const cancel = form.querySelector('.smr-dialog-footer > button')
    if (input && submit) {
      submit.disabled = true
      input.addEventListener('input', () => { submit.disabled = input.value !== o.typed })
    } else if (tone === 'danger' && cancel) {
      cancel.focus()
    }
  }
  return done
}

export default function createView (ctx) {
  let includeEnded = false
  let usersQuery = ''
  let sessionsOffset = 0
  let usersOffset = 0
  let currentSessions = null
  let otherSessions = 0

  ctx.header({
    title: 'Accessi',
    description: 'La tua sessione, le sessioni aperte nella console e gli utenti con un ruolo.'
  })

  // ------------------------------------------------------- your session
  const selfBody = h('div', { class: 'smr-access-self' })
  const logoutBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-secondary' }, icon('box-arrow-right'), ' Esci')
  logoutBtn.addEventListener('click', () => runAction(logoutBtn, () => logout()))
  const selfCard = card('La tua sessione', { actions: [logoutBtn], class: 'smr-access-self-card' }, selfBody)

  function currentRow () {
    const items = currentSessions && Array.isArray(currentSessions.items) ? currentSessions.items : []
    return items.find((item) => item.current) || null
  }

  function renderSelf () {
    const me = store.get('me') || {}
    const method = me.auth
    if (method === 'bearer') {
      selfBody.replaceChildren(h('p', { class: 'mb-0', text: 'Accesso con token Bearer (nessuna sessione)' }))
      return
    }
    const session = me.session || currentRow()
    const name = displayName(me.user) || 'Amministratore'
    const email = me.user && me.user.email && me.user.email !== name ? me.user.email : null
    const rows = [
      ['Metodo', h('span', null, authBadge(method), h('span', { class: 'ms-2', text: method === 'oauth' ? 'Accesso con OAuth' : 'Accesso con token' }))],
      ['Chi', h('span', null, method === 'oauth' ? personal(name) : h('span', { text: name }), email ? h('span', { class: 'text-body-secondary ms-2' }, personal(email)) : null)],
      ['Iniziata', session && session.created_at ? timeEl(session.created_at) : h('span', { text: '—' })],
      ['Scade', session && session.expires_at ? h('time', { attrs: { datetime: session.expires_at }, text: fmtDate(session.expires_at) }) : h('span', { text: '—' })]
    ]
    const idle = me.session && Number(me.session.idle_timeout_seconds) > 0
      ? h('p', { class: 'smr-access-idle text-body-secondary' },
        icon('hourglass-split', { class: 'me-1' }),
        'Scadenza per inattività: dopo ' + fmtWindow(Number(me.session.idle_timeout_seconds)) + ' senza attività')
      : null
    const list = h('dl', { class: 'smr-access-facts' }, ...rows.map(([label, value]) => h('div', { class: 'smr-access-fact' }, h('dt', { text: label }), h('dd', null, value))))
    selfBody.replaceChildren(...[list, idle].filter(Boolean))
  }
  const offMe = store.subscribe('me', () => renderSelf())

  // ----------------------------------------------------------- sessions
  const revokeOthersBtn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger', disabled: true }, icon('people'), ' Termina tutte le altre…')
  const endedSwitch = switchField({
    label: 'Mostra anche le sessioni concluse',
    checked: false,
    onChange: (checked) => setQuery({ include_ended: checked ? '1' : null })
  })
  const sessionsSummary = h('p', { class: 'smr-access-summary text-body-secondary' })

  function revokeButton (session) {
    // the visible text starts the accessible name (label in name)
    const btn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger' },
      'Termina…', h('span', { class: 'visually-hidden', text: ' la sessione di ' + (session.who || session.id) }))
    btn.addEventListener('click', async () => {
      const ok = await confirmDialog({
        title: 'Terminare la sessione di ' + (session.who || 'sessione ' + session.id) + '?',
        message: 'Chi la usa dovrà accedere di nuovo. Il cookie copiato altrove smette subito di funzionare.',
        confirmLabel: 'Termina',
        tone: 'danger'
      })
      if (!ok) return
      const result = await runAction(btn, () => api.post('api/sessions/' + encodeURIComponent(session.id) + '/revoke', {}), {
        success: () => 'Sessione terminata: ' + (session.who || session.id)
      })
      if (result) sessions.load({ force: true })
    })
    return btn
  }

  function endedBadge (session) {
    if (session.revoked_at) {
      const by = session.revoked_by ? ' da ' + session.revoked_by : ''
      const badge = toneBadge('Terminata ' + fmtAgo(session.revoked_at) + by, 'secondary', 'x-circle')
      badge.title = 'Terminata il ' + fmtDate(session.revoked_at) + by
      return String(by).includes('@') ? pii(badge) : badge
    }
    return toneBadge('Scaduta', 'secondary', 'clock-history')
  }

  function clientCell (session) {
    const ua = session.user_agent
    const parts = [session.client ? personal(session.client, { class: 'smr-mono smr-access-client' }) : h('span', { class: 'text-body-secondary', text: 'indirizzo sconosciuto' })]
    if (ua) {
      parts.push(h('details', { class: 'smr-access-ua' },
        h('summary', null, personal(shortUserAgent(ua))),
        personal(ua, { class: 'smr-mono smr-access-ua-full' })))
    } else {
      parts.push(h('span', { class: 'smr-access-ua text-body-secondary', text: 'browser sconosciuto' }))
    }
    return h('div', { class: 'smr-access-client-cell' }, ...parts)
  }

  const sessionsTable = dataTable({
    caption: 'Sessioni della console',
    columns: [
      {
        key: 'who',
        label: 'Chi',
        render: (s) => h('div', { class: 'smr-access-who-cell' },
          who(s),
          s.name && s.name !== s.who ? h('span', { class: 'smr-access-sub' }, personal(s.name)) : null,
          s.groups && s.groups.length ? h('span', { class: 'smr-access-sub', text: 'gruppi: ' + s.groups.join(', ') }) : null)
      },
      { key: 'auth', label: 'Metodo', render: (s) => authBadge(s.auth) },
      { key: 'client', label: 'Indirizzo e browser', render: clientCell },
      { key: 'created_at', label: 'Iniziata', render: (s) => timeEl(s.created_at) },
      { key: 'last_seen_at', label: 'Ultima attività', render: (s) => timeEl(s.last_seen_at) },
      {
        key: 'expires_at',
        label: 'Scade',
        render: (s) => s.ended ? endedBadge(s) : h('time', { attrs: { datetime: s.expires_at || '' }, title: fmtAgo(s.expires_at), text: fmtDate(s.expires_at) })
      },
      {
        key: 'actions',
        label: '',
        render: (s) => {
          if (s.current) return toneBadge('Questa sessione', 'success', 'check2-circle')
          if (s.ended) return h('span', { class: 'visually-hidden', text: 'Nessuna azione' })
          return revokeButton(s)
        }
      }
    ],
    rowKey: (s) => s.id,
    empty: { icon: 'person-x', title: 'Nessuna sessione aperta', text: 'Chi accede alla console crea una sessione: apparirà qui.' }
  })
  sessionsTable.el.classList.add('smr-access-sessions')
  const sessionsPager = pager({ label: 'Pagine delle sessioni', onChange: (offset) => { sessionsOffset = offset; sessions.load({ force: true }) } })

  revokeOthersBtn.addEventListener('click', async () => {
    const n = otherSessions
    const ok = await confirmDialog({
      title: 'Terminare tutte le altre sessioni?',
      message: (n === 1 ? "Un'altra sessione verrà terminata" : fmtNumber(n) + ' altre sessioni verranno terminate') +
        ': chi le usa dovrà accedere di nuovo. La tua sessione resta aperta.',
      confirmLabel: 'Termina le altre sessioni',
      tone: 'danger',
      typedConfirmation: 'TERMINA'
    })
    if (!ok) return
    const result = await runAction(revokeOthersBtn, () => api.post('api/sessions/revoke_others', {}), {
      success: (res) => {
        const count = Array.isArray(res && res.revoked) ? res.revoked.length : 0
        return count ? (count === 1 ? 'Terminata 1 sessione' : 'Terminate ' + fmtNumber(count) + ' sessioni') : 'Nessuna sessione da terminare'
      }
    })
    if (result) sessions.load({ force: true })
  })

  const sessionsCard = card('Sessioni', {
    actions: [revokeOthersBtn],
    subtitle: h('p', { class: 'smr-access-hint text-body-secondary', text: "Ogni accesso crea una sessione sul server: terminarla da qui chiude davvero l'accesso, anche se il cookie fosse stato copiato altrove." })
  }, h('div', { class: 'smr-access-toolbar' }, endedSwitch, sessionsSummary), sessionsTable.el, sessionsPager.el)

  const sessions = ctx.resource(async (signal) => {
    const limit = pageSize()
    const [list, active] = await Promise.all([
      api.get('api/sessions', { include_ended: includeEnded ? 1 : null, limit, offset: sessionsOffset }, { signal }),
      includeEnded ? api.get('api/sessions', { limit: 1 }, { signal }) : Promise.resolve(null)
    ])
    return { list, activeTotal: active ? Number(active.total) || 0 : Number(list.total) || 0, limit }
  }, {
    name: 'sessions',
    primary: true,
    reloadOn: SESSION_EVENTS,
    onLoading: (busy) => { if (busy) sessionsTable.setLoading() },
    onData: ({ list, activeTotal, limit }) => {
      const items = Array.isArray(list.items) ? list.items : []
      if (!items.length && sessionsOffset > 0 && Number(list.total) > 0) {
        sessionsOffset = Math.max(0, Math.floor((Number(list.total) - 1) / limit) * limit)
        sessions.load({ force: true })
        return
      }
      currentSessions = list
      otherSessions = Math.max(0, activeTotal - (list.current_session_id ? 1 : 0))
      sessionsTable.setRows(items)
      sessionsPager.update({ total: list.total, offset: sessionsOffset, limit })
      sessionsPager.el.hidden = Number(list.total) <= limit
      revokeOthersBtn.disabled = otherSessions === 0
      revokeOthersBtn.title = otherSessions === 0 ? 'Non ci sono altre sessioni aperte' : ''
      sessionsSummary.textContent = plural(activeTotal, 'sessione aperta', 'sessioni aperte') +
        (otherSessions ? ' · ' + plural(otherSessions, 'altra oltre alla tua', 'altre oltre alla tua') : '')
      renderSelf()
    },
    onError: (error) => sessionsTable.setError(error, () => sessions.load({ force: true }))
  })

  // -------------------------------------------------------------- users
  const usersSummary = h('p', { class: 'smr-access-summary text-body-secondary' })
  const searchUsers = searchField({
    label: 'Cerca utenti',
    placeholder: 'E-mail o nome utente',
    maxLength: 128,
    onInput: (value) => setQuery({ q: value || null })
  })
  const addBtn = h('button', { type: 'button', class: 'btn btn-sm btn-primary' }, icon('person-plus'), ' Aggiungi utente')
  addBtn.addEventListener('click', () => addUser())

  function roleButton (user) {
    const toAdmin = user.role !== 'admin'
    const btn = h('button', {
      type: 'button',
      class: ['btn', 'btn-sm', toAdmin ? 'btn-outline-primary' : 'btn-outline-secondary']
    }, icon(toAdmin ? 'shield-plus' : 'shield-minus'), toAdmin ? ' Rendi amministratore' : ' Rendi utente')
    btn.addEventListener('click', () => changeRole(user, toAdmin ? 'admin' : 'user'))
    return btn
  }

  function deleteButton (user) {
    const btn = h('button', { type: 'button', class: 'btn btn-sm btn-outline-danger' },
      icon('trash'), ' Elimina…', h('span', { class: 'visually-hidden', text: ' ' + (user.email || 'utente ' + user.id) }))
    btn.addEventListener('click', () => deleteUser(user))
    return btn
  }

  const usersTable = dataTable({
    caption: 'Utenti con un ruolo',
    columns: [
      {
        key: 'email',
        label: 'E-mail',
        render: (u) => h('span', { class: 'smr-access-email' },
          personal(u.email || '—'),
          u.is_self ? toneBadge('Tu', 'info', 'person-check') : null)
      },
      { key: 'username', label: 'Nome utente', render: (u) => u.username || null },
      { key: 'role', label: 'Ruolo', render: (u) => roleBadge(u.role) },
      { key: 'created_at', label: 'Creato', render: (u) => timeEl(u.created_at) },
      { key: 'actions', label: '', render: (u) => h('div', { class: 'smr-access-actions' }, roleButton(u), deleteButton(u)) }
    ],
    rowKey: (u) => u.id,
    // read at every render: the text depends on the search
    empty: {
      get icon () { return usersQuery ? 'search' : 'people' },
      get title () { return usersQuery ? 'Nessun utente corrisponde alla ricerca' : 'Nessun utente registrato' },
      get text () { return usersQuery ? '' : 'Aggiungi chi accede con OAuth e il suo ruolo.' }
    }
  })
  usersTable.el.classList.add('smr-access-users')
  const usersPager = pager({ label: 'Pagine degli utenti', onChange: (offset) => { usersOffset = offset; users.load({ force: true }) } })

  const help = h('details', { class: 'smr-access-help' },
    h('summary', null, icon('question-circle', { class: 'me-1' }), 'Come funzionano ruoli e gruppi'),
    h('ul', { class: 'smr-access-help-list' },
      h('li', { text: 'Chi accede con OAuth è amministratore se la sua e-mail, verificata dal provider, corrisponde a un utente con ruolo "Amministratore", oppure se appartiene a un gruppo indicato in OAUTH_ADMIN_GROUPS.' }),
      h('li', { text: 'Le e-mail di provider che non dichiarano la verifica (es. GitHub) contano solo con OAUTH_ASSUME_EMAIL_VERIFIED=true.' }),
      h('li', { text: "Il ruolo è ricontrollato a ogni richiesta; i gruppi invece sono quelli comunicati dal provider all'accesso, quindi un cambio di gruppo vale dal login successivo (o termina la sessione qui sopra)." }),
      h('li', { text: 'Chi accede con il token amministratore è sempre amministratore. Cambiare SECRET_KEY chiude subito tutte le sessioni.' })))

  const usersCard = card('Utenti', { actions: [addBtn] },
    h('div', { class: 'smr-access-toolbar' }, searchUsers, usersSummary),
    usersTable.el, usersPager.el, help)

  const users = ctx.resource((signal) => {
    const limit = pageSize()
    return api.get('api/users', { q: usersQuery || null, limit, offset: usersOffset }, { signal }).then((data) => ({ data, limit }))
  }, {
    name: 'users',
    primary: true,
    onLoading: (busy) => { if (busy) usersTable.setLoading() },
    onData: ({ data, limit }) => {
      const items = Array.isArray(data.items) ? data.items : []
      if (!items.length && usersOffset > 0 && Number(data.total) > 0) {
        usersOffset = Math.max(0, Math.floor((Number(data.total) - 1) / limit) * limit)
        users.load({ force: true })
        return
      }
      usersTable.setRows(items)
      usersPager.update({ total: data.total, offset: usersOffset, limit })
      usersPager.el.hidden = Number(data.total) <= limit
      usersSummary.textContent = (usersQuery ? plural(data.total, 'utente trovato', 'utenti trovati') : plural(data.total, 'utente', 'utenti')) +
        ' · ' + plural(data.admins, 'amministratore', 'amministratori') + ' in totale'
    },
    onError: (error) => usersTable.setError(error, () => users.load({ force: true }))
  })

  async function changeRole (user, role) {
    const self = Boolean(user.is_self)
    const email = user.email || 'utente ' + user.id
    const demote = role !== 'admin'
    const saved = await actionDialog({
      title: demote ? 'Rendere ' + email + ' utente?' : 'Rendere ' + email + ' amministratore?',
      message: demote
        ? (self
            ? 'Stai per togliere il ruolo di amministratore al tuo utente.'
            : 'Non potrà più usare la console, a meno che non sia amministratore tramite un gruppo OAuth.')
        : 'Potrà usare la console accedendo con OAuth con questa e-mail, se verificata dal provider.',
      submitLabel: demote ? 'Rendi utente' : 'Rendi amministratore',
      tone: demote ? 'danger' : 'primary',
      typed: self && demote ? CONFIRM_WORD : null,
      warning: self && demote ? SELF_WARNING : null,
      run: () => api.put('api/users/' + encodeURIComponent(user.id) + '/role', { role }, { quiet: true })
    })
    if (!saved) return
    toast('Ruolo aggiornato: ' + email + ' ora è ' + (ROLE[role] || role), { tone: 'success' })
    users.load({ force: true })
  }

  async function deleteUser (user) {
    const self = Boolean(user.is_self)
    const email = user.email || 'utente ' + user.id
    const deleted = await actionDialog({
      title: "Eliminare l'utente " + email + '?',
      message: 'Il ruolo assegnato qui viene rimosso: con OAuth resta amministratore solo chi appartiene a un gruppo amministratore.',
      submitLabel: 'Elimina',
      tone: 'danger',
      typed: self ? CONFIRM_WORD : null,
      warning: self ? SELF_WARNING : null,
      run: () => api.del('api/users/' + encodeURIComponent(user.id), { quiet: true })
    })
    if (!deleted) return
    toast('Utente eliminato: ' + email, { tone: 'success' })
    users.load({ force: true })
  }

  function addUser () {
    const emailId = nextId('email')
    const emailFeedback = emailId + '-feedback'
    const emailHint = emailId + '-hint'
    const email = h('input', {
      id: emailId,
      name: 'email',
      type: 'text',
      class: 'form-control',
      attrs: {
        required: true,
        maxlength: 320,
        pattern: EMAIL_PATTERN,
        inputmode: 'email',
        autocomplete: 'off',
        autocapitalize: 'off',
        spellcheck: 'false',
        'aria-describedby': emailHint + ' ' + emailFeedback
      }
    })
    const feedback = h('div', { id: emailFeedback, class: 'invalid-feedback' })
    email.addEventListener('invalid', () => {
      email.classList.add('is-invalid')
      email.setAttribute('aria-invalid', 'true')
      feedback.textContent = email.validity.valueMissing ? "Inserisci l'e-mail" : 'Indirizzo e-mail non valido'
    })
    email.addEventListener('input', () => {
      if (email.validity.valid) {
        email.classList.remove('is-invalid')
        email.removeAttribute('aria-invalid')
      }
    })
    const usernameId = nextId('username')
    const username = h('input', { id: usernameId, name: 'username', type: 'text', class: 'form-control', attrs: { maxlength: 128, autocomplete: 'off' } })
    const radio = (value, label, text, checked) => {
      const id = nextId('role-' + value)
      const hint = id + '-hint'
      return h('div', { class: 'form-check smr-access-role' },
        h('input', { id, type: 'radio', name: 'role', value, class: 'form-check-input', checked, attrs: { 'aria-describedby': hint } }),
        h('label', { class: 'form-check-label', for: id, text: label }),
        h('div', { id: hint, class: 'form-text mt-0', text }))
    }
    const body = h('div', { class: 'smr-access-form' },
      h('div', { class: 'mb-3' },
        h('label', { class: 'form-label', for: emailId, text: 'E-mail' }),
        email,
        h('div', { id: emailHint, class: 'form-text', text: "L'e-mail con cui la persona accede con OAuth." }),
        feedback),
      h('div', { class: 'mb-3' },
        h('label', { class: 'form-label', for: usernameId, text: 'Nome utente (facoltativo)' }),
        username),
      h('fieldset', { class: 'mb-1' },
        h('legend', { class: 'form-label smr-access-legend', text: 'Ruolo' }),
        radio('user', ROLE.user, "Può accedere con OAuth ma non amministra la console.", true),
        radio('admin', ROLE.admin, "Può usare tutta la console, se l'e-mail è verificata dal provider.", false)))
    formDialog({
      title: 'Aggiungi utente',
      body,
      submitLabel: 'Aggiungi',
      onSubmit: async (form) => {
        const role = form.querySelector('input[name=role]:checked')
        const payload = {
          email: email.value.trim(),
          username: username.value.trim() || null,
          role: role ? role.value : 'user'
        }
        try {
          await api.post('api/users', payload, { quiet: true })
        } catch (error) {
          return (error && (error.detail || error.message)) || 'Operazione non riuscita'
        }
        toast('Utente aggiunto: ' + payload.email, { tone: 'success' })
        users.load({ force: true })
        return true
      }
    })
  }

  ctx.root.append(selfCard, sessionsCard, usersCard)
  renderSelf()

  return {
    show (route) {
      const ended = route.query.get('include_ended') === '1'
      const q = String(route.query.get('q') || '').trim().slice(0, 128)
      endedSwitch.setValue(ended)
      if (document.activeElement !== searchUsers.input) searchUsers.setValue(q)
      if (ended !== includeEnded) {
        includeEnded = ended
        sessionsOffset = 0
        if (sessions.loaded || sessions.loading) sessions.load({ force: true })
      }
      if (q !== usersQuery) {
        usersQuery = q
        usersOffset = 0
        if (users.loaded || users.loading) users.load({ force: true })
      }
      renderSelf()
    },
    dispose () {
      offMe()
    }
  }
}

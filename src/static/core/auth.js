/*
 * Who is using the console: boot (config + api/me), the login screen (token
 * form and/or OAuth button), the not-admin screen, logout and the reaction
 * to 401/403 responses.
 */
import { ApiError, closeSession, get, openSession, post } from './api.js'
import { startShell, stopShell } from './shell.js'
import * as store from './state.js'
import { toast } from './toast.js'
import { refreshCurrent } from './views.js'

const SCREENS = ['boot', 'loginScreen', 'notAdminScreen', 'app']
const BOOT_RETRY_MS = 10000
let bound = false
let bootTimer = null

const $ = (id) => document.getElementById(id)

function showScreen (id) {
  for (const name of SCREENS) {
    const node = $(name)
    if (node) node.hidden = name !== id
  }
}

export function displayName (user) {
  if (!user) return ''
  return user.name || user.username || user.email || user.sub || ''
}

function bindOnce () {
  if (bound) return
  bound = true
  $('tokenForm').addEventListener('submit', submitToken)
  $('tokenToggle').addEventListener('click', () => {
    const input = $('tokenInput')
    const show = input.type === 'password'
    input.type = show ? 'text' : 'password'
    $('tokenToggle').textContent = show ? 'Nascondi' : 'Mostra'
    $('tokenToggle').setAttribute('aria-pressed', show ? 'true' : 'false')
  })
  $('recheckBtn').addEventListener('click', () => { recheck() })
  $('notAdminLogoutBtn').addEventListener('click', () => { logout() })
}

async function loadIdentity () {
  const [config, me] = await Promise.all([
    get('config', null, { quiet: true, authHandling: false }),
    get('api/me', null, { quiet: true, authHandling: false })
  ])
  store.set('publicConfig', config)
  store.set('me', me)
  return me
}

function route (me) {
  if (me && me.is_admin) {
    startShell(me)
    return 'admin'
  }
  if (me && me.authenticated) {
    showNotAdmin()
    return 'not-admin'
  }
  showLogin()
  return 'login'
}

/** config + api/me, then the console, the login screen or the not-admin screen. */
export async function boot () {
  bindOnce()
  clearTimeout(bootTimer)
  let me
  try {
    me = await loadIdentity()
  } catch (error) {
    showScreen('boot')
    $('bootText').textContent = 'Impossibile contattare il server della console: nuovo tentativo tra 10 secondi.'
    bootTimer = setTimeout(boot, BOOT_RETRY_MS)
    return
  }
  route(me)
}

/** The login screen (the console is stopped first). */
export function showLogin (message) {
  stopShell()
  store.set('me', null)
  showScreen('loginScreen')
  const cfg = store.get('publicConfig') || {}
  $('oauthLoginBtn').hidden = !cfg.oauth_configured
  $('tokenForm').hidden = !cfg.admin_token_set
  $('noLoginMethod').hidden = Boolean(cfg.oauth_configured || cfg.admin_token_set)
  $('tokenError').hidden = true
  const note = $('loginMessage')
  note.textContent = message || ''
  note.hidden = !message
  if (cfg.admin_token_set) $('tokenInput').focus()
  else if (cfg.oauth_configured) $('oauthLoginBtn').focus()
}

export function showNotAdmin () {
  stopShell()
  showScreen('notAdminScreen')
  const name = displayName(store.get('me') && store.get('me').user)
  $('notAdminText').textContent = name
    ? 'Sei autenticato come ' + name + ' ma non sei amministratore.'
    : 'Sei autenticato ma non sei amministratore.'
  $('recheckBtn').focus()
}

let rechecking = null

/**
 * Ask the server who we are and switch screen accordingly. On a network
 * error nothing changes (the answer is then the current state).
 */
export function recheck (opts) {
  const background = Boolean(opts && opts.background)
  if (!rechecking) rechecking = askServer(background).finally(() => { rechecking = null })
  return rechecking
}

async function askServer (background) {
  let me
  try {
    me = await get('api/me', null, { quiet: true, authHandling: false, background })
  } catch (error) {
    const current = store.get('me')
    if (current && current.is_admin) return 'admin'
    return current && current.authenticated ? 'not-admin' : 'login'
  }
  const running = !$('app').hidden
  store.set('me', me)
  if (me && me.is_admin) {
    if (!running) startShell(me)
    return 'admin'
  }
  if (me && me.authenticated) {
    showNotAdmin()
    return 'not-admin'
  }
  showLogin('La sessione è scaduta o è stata terminata: accedi di nuovo.')
  return 'login'
}

export async function logout () {
  // Stop the reads of the views first: one answered after the server ended
  // the session would be a 401 (and a console error) for nothing.
  const aborted = closeSession()
  try {
    await post('logout', {}, { quiet: true, authHandling: false })
  } catch (error) {
    openSession()
    if (aborted) refreshCurrent()
    toast('Uscita non riuscita: ' + ((error && error.detail) || 'errore'), { tone: 'danger' })
    return
  }
  showLogin()
}

/** Called by api.request() for 401 and 403 responses. */
export function handleAuthError (status, err) {
  if (status === 401) {
    showLogin('La sessione è scaduta o è stata terminata: accedi di nuovo.')
    return
  }
  // A 403 is a lost privilege or a refused action: ask the server.
  recheck().then((result) => {
    if (result === 'admin' && err) toast(err.detail, { tone: 'danger' })
  })
}

async function submitToken (event) {
  event.preventDefault()
  const input = $('tokenInput')
  const errorEl = $('tokenError')
  const submit = $('tokenSubmit')
  const token = input.value.trim()
  if (!token) {
    errorEl.textContent = 'Inserisci il token'
    errorEl.hidden = false
    input.focus()
    return
  }
  submit.disabled = true
  errorEl.hidden = true
  try {
    await post('login', { token }, { quiet: true, authHandling: false })
    input.value = ''
    const me = await loadIdentity()
    if (me && !me.authenticated) {
      // The token was right, but the next request carried no session cookie.
      showScreen('loginScreen')
      errorEl.textContent = 'Token corretto, ma il browser non ha salvato il cookie di sessione. ' +
        'Con SESSION_COOKIE_SECURE=true la console va aperta in HTTPS; controlla anche che il browser accetti i cookie di questo sito.'
      errorEl.hidden = false
      return
    }
    route(me)
  } catch (error) {
    errorEl.textContent = error instanceof ApiError ? error.detail : 'Errore imprevisto'
    errorEl.hidden = false
    input.focus()
  } finally {
    submit.disabled = false
  }
}

export { showScreen }

/*
 * Sistema (#/system): state, configuration warnings, access settings, the
 * effective limits, the bot settings with Italian labels and units, the
 * preferences of this browser, and the history clean-up (typed ELIMINA).
 *
 * Data: GET api/config (primary; also stored as 'runtimeConfig' so the
 * banner and the nav badge follow) and GET health (quiet: a database error
 * is shown in the Stato card, not as a view error).
 *
 * The bot settings and their warnings are the ones the bot published in its
 * heartbeat (settings_source 'bot'): the console runs in another container,
 * without the bot's cookies, proxy or webhook variables. Until the bot has
 * published them, the console's own values are shown, marked as such.
 */
import { runAction } from '../core/actions.js'
import * as api from '../core/api.js'
import { toneBadge } from '../core/badges.js'
import { confirmDialog } from '../core/dialog.js'
import { emptyState, errorState, h, icon, loadStylesheet, timeEl } from '../core/dom.js'
import { switchField } from '../core/filters.js'
import { fmtNumber, fmtRateLimit, fmtSetting, fmtWindow } from '../core/format.js'
import { LIMIT_SOURCE, SETTINGS, SETTINGS_SOURCE, WORKER_STATE } from '../core/labels.js'
import { pageSizeSelect } from '../core/pager.js'
import * as store from '../core/state.js'
import { getPref, getPreference, getPrivacy, setPref, setPreference, setPrivacy } from '../core/theme.js'
import { resyncAll } from '../core/views.js'

loadStylesheet('static/views/system.css')

const EPHEMERAL_TEXT = 'SECRET_KEY non impostata: le sessioni non sopravvivono a un riavvio'
const THEMES = [
  { value: 'light', label: 'Chiaro', icon: 'sun' },
  { value: 'dark', label: 'Scuro', icon: 'moon-stars' },
  { value: 'auto', label: 'Automatico (sistema)', icon: 'circle-half' }
]
const PAGE_SIZES = [25, 50, 100]
let counter = 0
const nextId = (prefix) => 'smr-system-' + prefix + '-' + (++counter)

function plural (n, one, many) {
  const value = Number(n) || 0
  return fmtNumber(value) + ' ' + (value === 1 ? one : many)
}

function has (value) {
  return value !== null && value !== undefined && value !== ''
}

function card (title, opts, ...body) {
  const o = opts || {}
  const titleId = nextId('title')
  return h('section', { class: ['card smr-card smr-system-card', o.class], aria: { labelledby: titleId } },
    h('div', { class: 'card-body' },
      h('h2', { id: titleId, class: ['smr-card-title', o.titleClass] }, o.icon ? icon(o.icon, { class: 'me-2' }) : null, title),
      ...body))
}

function facts (rows) {
  return h('dl', { class: 'smr-system-facts' }, ...rows.filter(Boolean).map(([label, value, key]) =>
    h('div', { class: 'smr-system-fact', data: key ? { fact: key } : null },
      h('dt', { text: label }),
      h('dd', null, value instanceof Node ? value : h('span', { text: has(value) ? String(value) : '—' })))))
}

function mono (text) {
  return h('span', { class: 'smr-mono text-break', text: has(text) ? String(text) : '—' })
}

function yesNo (value) {
  return value ? 'sì' : 'no'
}

function chips (values, emptyText) {
  const list = (values || []).filter(has)
  if (!list.length) return h('span', { class: 'text-body-secondary', text: emptyText })
  return h('span', { class: 'smr-system-chips' }, ...list.map((value) => toneBadge(String(value), 'secondary')))
}

const NO_RATE_LIMIT = fmtRateLimit(null) // the dash of an incomplete item

function rateLimitText (item) {
  const text = fmtRateLimit(item)
  return text === NO_RATE_LIMIT ? null : text
}

/** The limit sentences of "Chat e limiti" (§1.2.5). */
export function limitSentences (limits) {
  const l = limits || {}
  const lines = []
  for (const item of l.rate_limits || []) {
    const text = rateLimitText(item)
    if (text) lines.push('Al massimo ' + text + ' per chat')
  }
  if (!lines.length) lines.push('Nessun limite di frequenza per chat')
  if (Number(l.max_pending_per_chat) > 0) {
    lines.push('Al massimo ' + plural(l.max_pending_per_chat, 'richiesta', 'richieste') + ' in attesa per chat')
  }
  if (Number(l.duplicate_window_seconds) > 0) lines.push('Duplicati rifiutati per ' + fmtWindow(l.duplicate_window_seconds))
  else if (has(l.duplicate_window_seconds)) lines.push('Controllo dei duplicati disattivato')
  if (Number(l.max_defer_seconds) > 0) lines.push('Ritardo massimo ' + fmtWindow(l.max_defer_seconds))
  return lines
}

/** "degli ultimi 90 minuti", "delle ultime 2 ore", "dell'ultimo giorno". */
function lastWindow (seconds) {
  const text = fmtWindow(seconds)
  const match = /^(\S+) (\S+)$/.exec(text)
  if (!match) return 'degli ultimi ' + text
  const [, n, unit] = match
  const singular = { giorno: "dell'ultimo giorno", ora: "dell'ultima ora", minuto: "dell'ultimo minuto", secondo: "dell'ultimo secondo" }
  if (n === '1' && singular[unit]) return singular[unit]
  return (unit === 'ore' ? 'delle ultime ' : 'degli ultimi ') + text
}

/** What a history clear keeps besides the active requests (same text as before). */
export function keptByClear (gui) {
  const g = gui || {}
  const keep = g.history_keep_seconds
  const recent = g.history_recent_seconds
  const parts = ['le richieste in coda o in corso']
  if (recent) parts.push('tutte quelle ' + lastWindow(recent) + ' (servono a riconoscere i duplicati e le modifiche ai messaggi)')
  if (keep) parts.push('le completate o fallite ' + lastWindow(keep) + ' (servono ai limiti di frequenza)')
  else if (keep === null || keep === undefined) parts.push('le richieste recenti che servono ai limiti di frequenza e ai duplicati')
  parts.push('gli utenti e i limiti delle chat')
  return 'Restano ' + parts.join(', ') + '.'
}

function clearedText (result) {
  const d = (result && result.deleted) || {}
  return 'Storico eliminato: ' + plural(d.requests, 'richiesta', 'richieste') + ', ' + plural(d.updates, 'evento', 'eventi') + '. ' +
    plural(d.requests_kept, 'richiesta conservata', 'richieste conservate') + '.'
}

function settingValue (key, value) {
  const meta = Object.prototype.hasOwnProperty.call(SETTINGS, key) ? SETTINGS[key] : null
  const text = fmtSetting(key, value)
  if (Array.isArray(text)) return chips(text, 'nessuno')
  // a raw text value is code-like; a labelled one (meta.values) is prose
  const labelled = meta && meta.values && Object.prototype.hasOwnProperty.call(meta.values, value)
  if (meta && meta.unit === 'text' && !labelled && has(value)) return mono(text)
  return h('span', { text })
}

export default function createView (ctx) {
  let config = null
  let health = null
  let worker = null

  const clearBtn = h('button', { type: 'button', class: 'btn btn-outline-danger' }, icon('trash'), ' Pulisci lo storico…')
  ctx.header({
    title: 'Sistema',
    description: 'Stato del servizio, configurazione effettiva e preferenze di questo browser.'
  })

  // ---------------------------------------------------------- the cards
  // placeholders until api/config answers
  const skeleton = (lines) => Array.from({ length: lines }, () => h('span', { class: 'smr-skeleton smr-system-skeleton', aria: { hidden: 'true' } }))
  const statusBody = h('div', null, ...skeleton(6))
  const warningsBody = h('div', null, ...skeleton(2))
  const accessBody = h('div', null, ...skeleton(8))
  const limitsBody = h('div', null, ...skeleton(4))
  const settingsBody = h('div', { class: 'smr-system-settings' }, ...skeleton(10))

  const statusCard = card('Stato', { icon: 'activity' }, statusBody)
  const warningsCard = card('Avvisi', { icon: 'exclamation-triangle' }, warningsBody)
  const accessCard = card('Accesso', { icon: 'shield-lock' }, accessBody)
  const limitsCard = card('Limiti effettivi', { icon: 'speedometer' }, limitsBody)
  const settingsNote = h('p', { class: 'smr-system-note text-body-secondary', data: { field: 'settings-source' } })
  const settingsCard = card('Impostazioni del bot', { icon: 'sliders', class: 'smr-system-wide' },
    settingsNote,
    settingsBody)

  // --------------------------------------------------------- preferences
  const themeName = nextId('theme')
  const themeInputs = THEMES.map((theme) => {
    const id = nextId('theme-' + theme.value)
    const input = h('input', { id, type: 'radio', name: themeName, value: theme.value, class: 'btn-check', attrs: { autocomplete: 'off' } })
    input.addEventListener('change', () => { if (input.checked) setPreference(theme.value) })
    return { input, label: h('label', { class: 'btn btn-sm btn-outline-primary', for: id }, icon(theme.icon), h('span', { class: 'ms-1', text: theme.label })) }
  })
  const themeLegendId = nextId('theme-legend')
  const themeGroup = h('div', { class: 'smr-system-pref' },
    h('span', { id: themeLegendId, class: 'form-label d-block', text: 'Tema' }),
    h('div', { class: 'btn-group flex-wrap', role: 'radiogroup', aria: { labelledby: themeLegendId } },
      ...themeInputs.flatMap((item) => [item.input, item.label])))
  const privacySwitch = switchField({ label: 'Modalità riservata', checked: getPrivacy(), onChange: (on) => setPrivacy(on) })
  const privacyHintId = nextId('privacy-hint')
  privacySwitch.input.setAttribute('aria-describedby', privacyHintId)
  const pageSize = pageSizeSelect({
    value: PAGE_SIZES.includes(Number(getPref('page-size', '25'))) ? Number(getPref('page-size', '25')) : 25,
    options: PAGE_SIZES,
    onChange: (n) => setPref('page-size', String(n))
  })
  const prefsCard = card('Preferenze della console', { icon: 'person-gear' },
    h('p', { class: 'smr-system-note text-body-secondary', text: 'Salvate solo in questo browser.' }),
    themeGroup,
    h('div', { class: 'smr-system-pref' },
      privacySwitch,
      h('div', { id: privacyHintId, class: 'form-text', text: 'Sfoca e-mail, indirizzi, link e messaggi quando condividi lo schermo. Non è un controllo di sicurezza.' })),
    h('div', { class: 'smr-system-pref' }, pageSize))

  function syncPrefs () {
    const pref = getPreference()
    for (const item of themeInputs) item.input.checked = item.input.value === pref
    privacySwitch.setValue(getPrivacy())
  }
  ctx.onThemeChange(() => syncPrefs())
  const onPrivacy = () => privacySwitch.setValue(getPrivacy())
  document.addEventListener('smr-privacy', onPrivacy)

  // --------------------------------------------------------- maintenance
  const keptText = h('p', { class: 'smr-system-note' })
  const maintenanceCard = card('Manutenzione', { icon: 'tools', class: 'border-danger-subtle smr-system-danger', titleClass: 'text-danger-emphasis' },
    h('p', { class: 'mb-2', text: 'Elimina le richieste concluse (completate, fallite, rifiutate, annullate) con i loro eventi e svuota il registro eventi.' }),
    keptText,
    clearBtn)

  clearBtn.addEventListener('click', async () => {
    const gui = (config && config.gui) || {}
    const message = h('div', { class: 'smr-system-clear' },
      h('p', { text: 'Verranno eliminate definitivamente le richieste concluse con i loro eventi e il registro eventi.' }),
      h('p', { class: 'mb-0', text: keptByClear(gui) }))
    const ok = await confirmDialog({
      title: 'Pulire lo storico?',
      message,
      confirmLabel: 'Elimina lo storico',
      tone: 'danger',
      typedConfirmation: 'ELIMINA'
    })
    if (!ok) return
    const result = await runAction(clearBtn, () => api.post('api/history/clear', {}), { success: clearedText })
    if (result) resyncAll()
  })

  const layout = h('div', { class: 'smr-system-grid' },
    statusCard, warningsCard, accessCard, limitsCard, prefsCard, maintenanceCard, settingsCard)
  const errorBox = h('div', { class: 'smr-system-error', hidden: true })
  ctx.root.append(errorBox, layout)

  // ------------------------------------------------------------ rendering
  function renderStatus () {
    if (!config) return
    const gui = config.gui || {}
    const w = worker || config.worker || null
    const db = health
      ? (health.db === 'ok' ? toneBadge('raggiungibile', 'success', 'database-check') : toneBadge('errore', 'danger', 'database-x'))
      : h('span', { class: 'text-body-secondary', text: 'verifica…' })
    const workerVersion = w && w.version
    const versionCell = h('span', { class: 'smr-system-inline' },
      mono(workerVersion || '—'),
      workerVersion && config.version && workerVersion !== config.version ? toneBadge('versione diversa', 'warning', 'exclamation-triangle') : null)
    // a badge, not the top-bar pill (whose text is hidden on phones)
    const state = w && Object.prototype.hasOwnProperty.call(WORKER_STATE, w.state) ? w.state : 'unknown'
    const workerBadge = toneBadge(WORKER_STATE[state].label, WORKER_STATE[state].tone, WORKER_STATE[state].icon)
    workerBadge.dataset.state = state
    const workerCell = h('span', { class: 'smr-system-inline' },
      workerBadge,
      w && w.heartbeat_at ? timeEl(w.heartbeat_at, { prefix: 'ultimo segnale ' }) : null)
    statusBody.replaceChildren(facts([
      ['Database', db, 'db'],
      ['Worker', workerCell, 'worker'],
      ['Versione della console', mono(config.version), 'version'],
      ['Versione del worker', versionCell, 'worker-version'],
      ['Versione dei file della console', mono(gui.asset_version), 'asset-version'],
      ['Client in tempo reale', has(gui.ws_clients) ? fmtNumber(gui.ws_clients) : '—', 'ws-clients'],
      ['Ultimo evento letto', has(gui.last_event_id) ? mono('n. ' + gui.last_event_id) : 'nessuno', 'last-event']
    ]))
  }

  /** [{ text, source: 'gui' | 'bot', kind }] (older consoles: warnings only). */
  function warningItems () {
    if (Array.isArray(config.warning_items)) return config.warning_items.filter((item) => item && item.text)
    const source = config.settings_source === 'bot' ? 'bot' : 'gui'
    return (Array.isArray(config.warnings) ? config.warnings : []).map((text) => ({ text: String(text), source, kind: 'config' }))
  }

  function sourceBadge (item) {
    if (item.kind === 'gui') return toneBadge('console', 'secondary', 'window')
    return item.source === 'bot' ? toneBadge('dal bot', 'info', 'robot') : toneBadge('valori della GUI', 'secondary', 'window')
  }

  function renderWarnings () {
    const auth = config.auth || {}
    const list = warningItems()
    if (auth.secret_key_ephemeral) list.push({ text: EPHEMERAL_TEXT, source: 'gui', kind: 'gui' })
    if (!list.length) {
      warningsBody.replaceChildren(emptyState({ icon: 'check2-circle', title: 'Nessun avviso' }))
      return
    }
    warningsBody.replaceChildren(
      h('p', { class: 'smr-system-note text-body-secondary', text: plural(list.length, 'avviso di configurazione', 'avvisi di configurazione') }),
      h('ul', { class: 'smr-system-warnings' }, ...list.map((item) => h('li', { class: 'tone-warning', data: { kind: item.kind || 'config', source: item.source || 'gui' } },
        icon(item.kind === 'privacy' ? 'eye-slash' : 'exclamation-triangle'),
        h('span', { class: 'smr-system-warning-text', text: String(item.text) }),
        sourceBadge(item)))))
  }

  function renderAccess () {
    const auth = config.auth || {}
    const gui = config.gui || {}
    const secure = auth.session_cookie_secure
    const requeue = Number(gui.requeue_max_age_seconds)
    accessBody.replaceChildren(facts([
      ['Token', yesNo(auth.token), 'token'],
      ['OAuth', yesNo(auth.oauth), 'oauth'],
      ['Gruppi amministratori', chips(auth.oauth_admin_groups, 'nessuno'), 'admin-groups'],
      ['E-mail considerate verificate', auth.oauth_assume_email_verified
        ? 'tutte (OAUTH_ASSUME_EMAIL_VERIFIED=true)'
        : 'solo quelle verificate dal provider', 'assume-verified'],
      ['Redirect URI', auth.oauth_redirect_uri ? mono(auth.oauth_redirect_uri) : h('span', { class: 'text-body-secondary', text: auth.oauth ? 'ricavato dalla richiesta' : '—' }), 'redirect-uri'],
      ['Cookie solo HTTPS', secure === 'auto' ? 'automatico (solo su HTTPS)' : yesNo(secure === true), 'cookie-secure'],
      ['Durata massima della sessione', has(auth.session_max_age_seconds) ? fmtWindow(auth.session_max_age_seconds) : '—', 'session-max-age'],
      ['Scadenza per inattività', !has(auth.session_idle_timeout_seconds)
        ? '—'
        : Number(auth.session_idle_timeout_seconds) > 0
          ? 'dopo ' + fmtWindow(auth.session_idle_timeout_seconds) + ' senza attività'
          : 'disattivata (SESSION_IDLE_TIMEOUT_SECONDS = 0)', 'session-idle-timeout'],
      ['Origini attendibili', chips(auth.trusted_origins, 'nessuna'), 'trusted-origins'],
      ['Intervallo di lettura eventi', has(gui.db_poll_seconds) ? fmtWindow(gui.db_poll_seconds) : '—', 'db-poll'],
      ['Rimessa in coda dopo sblocco: richieste più recenti di', requeue > 0
        ? fmtWindow(requeue)
        : 'disattivato (GUI_REQUEUE_MAX_AGE_SECONDS = 0)', 'requeue-max-age']
    ]))
  }

  function renderLimits () {
    const limits = config.limits || {}
    const source = limits.source
    limitsBody.replaceChildren(
      h('ul', { class: 'smr-system-limits' }, ...limitSentences(limits).map((text) => h('li', { text }))),
      h('p', { class: 'smr-system-source' },
        h('span', { class: 'text-body-secondary', text: 'Fonte: ' }),
        toneBadge(LIMIT_SOURCE[source] || String(source || 'sconosciuta'), source === 'worker' ? 'success' : source === 'worker_last_seen' ? 'warning' : 'secondary', 'info-circle')))
  }

  function renderSettings () {
    const source = config.settings_source === 'bot' ? 'bot' : 'gui'
    const bot = config.bot || {}
    settingsNote.replaceChildren(
      toneBadge(source === 'bot' ? 'Dal bot' : 'Dalla console', source === 'bot' ? 'info' : 'warning', source === 'bot' ? 'robot' : 'window'),
      ' ',
      source === 'bot'
        ? 'Pubblicate dal bot' + (bot.username ? ' (@' + bot.username + ')' : '') + ' con il suo ultimo segnale: sono quelle che usa davvero.'
        : SETTINGS_SOURCE.gui + ': le variabili del bot (cookie, proxy, webhook) possono essere diverse da quelle della console.')
    settingsNote.dataset.source = source
    const settings = config.settings && typeof config.settings === 'object' ? config.settings : {}
    const known = Object.keys(SETTINGS).filter((key) => Object.prototype.hasOwnProperty.call(settings, key))
    const unknown = Object.keys(settings).filter((key) => !Object.prototype.hasOwnProperty.call(SETTINGS, key)).sort()
    const keys = [...known, ...unknown]
    if (!keys.length) {
      settingsBody.replaceChildren(emptyState({ icon: 'sliders', title: 'Nessuna impostazione disponibile' }))
      return
    }
    settingsBody.replaceChildren(h('div', { class: 'table-responsive smr-table-wrap' },
      h('table', { class: 'table table-sm align-middle smr-table smr-system-settings-table' },
        h('caption', { class: 'visually-hidden', text: 'Impostazioni del bot' }),
        h('thead', null, h('tr', null,
          h('th', { attrs: { scope: 'col' }, text: 'Impostazione' }),
          h('th', { attrs: { scope: 'col' }, text: 'Valore' }))),
        h('tbody', null, ...keys.map((key) => {
          const meta = Object.prototype.hasOwnProperty.call(SETTINGS, key) ? SETTINGS[key] : null
          return h('tr', { data: { key } },
            h('th', { attrs: { scope: 'row' }, data: { label: '' }, class: 'smr-system-setting' },
              h('span', { class: 'smr-system-setting-label', text: meta ? meta.label : key }),
              meta ? h('span', { class: 'smr-system-setting-key smr-mono', text: key }) : null),
            h('td', { data: { label: 'Valore', col: 'value' } }, settingValue(key, settings[key])))
        })))))
  }

  function renderAll () {
    if (!config) return
    errorBox.hidden = true
    layout.hidden = false
    renderStatus()
    renderWarnings()
    renderAccess()
    renderLimits()
    renderSettings()
    keptText.textContent = keptByClear(config.gui)
    syncPrefs()
  }

  // ---------------------------------------------------------------- data
  const configResource = ctx.resource((signal) => api.get('api/config', null, { signal }), {
    name: 'config',
    primary: true,
    reloadOn: ['history_cleared', 'history_pruned'],
    onData: (data) => {
      config = data || {}
      worker = null
      store.set('runtimeConfig', config)
      renderAll()
    },
    onError: (error) => {
      if (config) return // keep the last data (the toast already told)
      layout.hidden = true
      errorBox.hidden = false
      errorBox.replaceChildren(errorState(error, () => {
        configResource.load({ force: true })
        healthResource.load({ force: true })
      }))
    }
  })
  const healthResource = ctx.resource(async (signal) => {
    try {
      return await api.get('health', null, { signal, quiet: true, authHandling: false })
    } catch (error) {
      if (signal.aborted) throw error
      return { ok: false, db: 'error' }
    }
  }, {
    name: 'health',
    onData: (data) => {
      health = data
      renderStatus()
    }
  })

  ctx.onWorker((summary) => {
    worker = summary
    renderStatus()
  })

  syncPrefs()

  return {
    show () {
      syncPrefs()
    },
    dispose () {
      document.removeEventListener('smr-privacy', onPrivacy)
    }
  }
}

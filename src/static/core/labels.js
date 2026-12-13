/*
 * Italian labels of every value the console shows (frozen tables).
 *
 * Icons are Bootstrap Icons names WITHOUT the "bi-" prefix (use dom.icon()).
 * Tones are Bootstrap theme colours: primary, secondary, success, danger,
 * warning, info (used as .smr-badge.tone-<tone>).
 */

const freeze = (table) => Object.freeze(Object.fromEntries(
  Object.entries(table).map(([key, value]) => [key, Object.freeze(value)])
))

/** Request statuses (plus the pseudo-status "deferred" and "unknown"). */
export const STATUS = freeze({
  queued: { label: 'In coda', tone: 'primary', icon: 'clock' },
  deferred: { label: 'Differita', tone: 'info', icon: 'calendar-event' },
  processing: { label: 'In elaborazione', tone: 'primary', icon: 'gear-wide-connected' },
  sending: { label: 'In invio', tone: 'primary', icon: 'send' },
  done: { label: 'Completata', tone: 'success', icon: 'check-circle' },
  failed: { label: 'Fallita', tone: 'danger', icon: 'x-octagon' },
  rate_limited: { label: 'Rifiutata (limite)', tone: 'warning', icon: 'speedometer' },
  duplicate: { label: 'Duplicato', tone: 'secondary', icon: 'files' },
  cancelled: { label: 'Annullata', tone: 'secondary', icon: 'slash-circle' },
  aborted: { label: 'Interrotta', tone: 'secondary', icon: 'stop-circle' },
  pending: { label: 'In attesa (stato legacy)', tone: 'secondary', icon: 'hourglass' },
  unlimited: { label: 'Sbloccata (stato legacy)', tone: 'secondary', icon: 'unlock' },
  unknown: { label: 'Sconosciuto', tone: 'secondary', icon: 'question-circle' }
})

/** STATUS entry of a status, falling back to "unknown". */
export function statusMeta (status) {
  return Object.prototype.hasOwnProperty.call(STATUS, status) ? STATUS[status] : STATUS.unknown
}

/** Same list as db.REQUEUEABLE_STATUSES. */
export const REQUEUEABLE = Object.freeze(['rate_limited', 'failed', 'cancelled', 'aborted', 'duplicate', 'unlimited', 'pending'])
export const ACTIVE = Object.freeze(['queued', 'processing', 'sending'])
export const REFUSED = Object.freeze(['rate_limited', 'duplicate'])
/** Statuses written only by older versions (v0.8.x). */
export const LEGACY = Object.freeze(['pending', 'unlimited'])

/**
 * Status chips of the Richieste filter bar. A group with `onlyWithData` is
 * shown only when the facets report one of its statuses.
 */
export const STATUS_GROUPS = Object.freeze([
  Object.freeze({ id: 'active', label: 'Attive', statuses: Object.freeze(['queued', 'processing', 'sending']) }),
  Object.freeze({ id: 'finished', label: 'Concluse', statuses: Object.freeze(['done', 'failed', 'cancelled', 'aborted']) }),
  Object.freeze({ id: 'refused', label: 'Rifiutate', statuses: Object.freeze(['rate_limited', 'duplicate']) }),
  Object.freeze({ id: 'legacy', label: 'Stato legacy', statuses: LEGACY, onlyWithData: true })
])

/**
 * Error codes: label, explanation (hint) and the suggested action:
 * 'requeue' (Rimetti in coda), 'unlimit' (Sblocca la chat), 'config' (Vedi
 * Sistema) or 'none'.
 */
export const ERROR = freeze({
  failed: { label: 'Errore generico', hint: "Errore imprevisto durante l'elaborazione: controlla il messaggio e riprova.", action: 'requeue' },
  unsupported: { label: 'Link non supportato', hint: 'Il sito o il tipo di link non è supportato.', action: 'none' },
  blocked: { label: "Sito disattivato dall'amministratore", hint: 'Il sito è disattivato da ALLOWED_PROVIDERS / BLOCKED_PROVIDERS.', action: 'config' },
  auth_required: { label: 'Accesso o cookie richiesti', hint: 'Il sito richiede un accesso: configura i cookie di yt-dlp.', action: 'config' },
  unavailable: { label: 'Contenuto non disponibile', hint: 'Il contenuto è privato, rimosso o non raggiungibile.', action: 'none' },
  geo_blocked: { label: 'Bloccato nel paese del server', hint: 'Il contenuto non è disponibile nel paese del server: valuta un proxy.', action: 'config' },
  live: { label: 'Diretta in corso', hint: 'È una diretta: riprova quando sarà terminata.', action: 'requeue' },
  too_long: { label: 'Contenuto troppo lungo', hint: 'La durata supera MAX_DURATION_SECONDS.', action: 'config' },
  too_large: { label: 'File troppo grande', hint: 'Il file supera MAX_DOWNLOAD_BYTES o il limite di Telegram.', action: 'config' },
  no_media: { label: 'Nessun contenuto multimediale (video, audio o foto)', hint: 'Il link non contiene video, audio o foto scaricabili.', action: 'none' },
  timeout: { label: 'Tempo scaduto', hint: 'Il download ha impiegato troppo: riprova.', action: 'requeue' },
  conversion_failed: { label: 'Conversione fallita', hint: 'ffmpeg non è riuscito a convertire il file.', action: 'requeue' },
  conversion_timeout: { label: 'Conversione troppo lenta', hint: 'La conversione ha superato il tempo massimo: riprova o riduci il carico.', action: 'requeue' },
  rate_limited: { label: 'Troppi link in poco tempo', hint: 'La chat ha inviato troppi link in poco tempo: sbloccala se è legittima.', action: 'unlimit' },
  pending_cap: { label: 'Troppe richieste in attesa', hint: 'La chat ha troppe richieste in attesa.', action: 'unlimit' },
  duplicate: { label: 'Link già inviato di recente', hint: 'Lo stesso link è stato inviato di recente in questa chat.', action: 'none' },
  interrupted: { label: 'Interrotta da un riavvio', hint: "Il worker si è riavviato durante l'elaborazione: rimettila in coda.", action: 'requeue' },
  interrupted_while_sending: { label: "Interrotta durante l'invio", hint: "Interrotta durante l'invio: verifica in chat prima di riprovare.", action: 'requeue' },
  send_failed: { label: 'Invio a Telegram non riuscito', hint: "Telegram ha rifiutato l'invio: riprova.", action: 'requeue' },
  forbidden: { label: 'Il bot non può scrivere nella chat', hint: 'Il bot non può scrivere nella chat (rimosso o senza permessi).', action: 'none' },
  invalid_request: { label: 'Richiesta non valida (chat o link mancante)', hint: 'La richiesta non ha chat o link validi.', action: 'none' },
  // the failures recorded without a code (versions before v0.9.0): error_code=none
  none: { label: 'Senza codice (versione precedente)', hint: "Registrata da una versione precedente, che non salvava il codice dell'errore.", action: 'requeue' }
})

/**
 * The hint of an "interrupted" request that used every attempt: each
 * attempt ended with the bot restarting, so the content itself probably
 * crashed it.
 */
export const CRASH_HINT = 'Il bot si è riavviato a ogni tentativo mentre elaborava questo contenuto: probabilmente è stato il contenuto a bloccarlo (memoria o tempo di elaborazione). Controllalo prima di rimetterlo in coda.'

/** Refusal reasons (dashboard refusal_reasons, chat refusal_reasons). */
export const REFUSAL = Object.freeze({
  rate_limited: 'Limite di frequenza',
  pending_cap: 'Troppe richieste in attesa',
  duplicate: 'Duplicati'
})

export function refusalLabel (reason) {
  if (Object.prototype.hasOwnProperty.call(REFUSAL, reason)) return REFUSAL[reason]
  return errorMeta(reason) ? errorMeta(reason).label : String(reason || '')
}

/** The methods that serve a request (requests.backend). */
export const BACKEND = freeze({
  'yt-dlp': { label: 'yt-dlp', short: 'yt-dlp' },
  tiktok_player: { label: 'API del player TikTok (senza cookie)', short: 'Player TikTok' },
  instagram_page: { label: 'Pagina del post Instagram (senza cookie)', short: 'Pagina Instagram' },
  instagram_embed: { label: 'Pagina embed Instagram (senza cookie)', short: 'Embed Instagram' }
})
export const NO_BACKEND = 'Non registrato'

export function backendMeta (backend) {
  if (backend === null || backend === undefined || backend === '' || backend === 'none') return { label: NO_BACKEND, short: NO_BACKEND }
  if (Object.prototype.hasOwnProperty.call(BACKEND, backend)) return BACKEND[backend]
  return { label: String(backend), short: String(backend) }
}

/** A version as shown ("v0.13.0"); null for a missing one. */
export function versionLabel (version) {
  if (version === null || version === undefined || version === '' || version === 'none') return null
  const text = String(version)
  return /^\d/.test(text) ? 'v' + text : text
}
export const NO_VERSION = 'versione non registrata'

/** ERROR entry of a code; unknown codes get the raw code as label. */
export function errorMeta (code) {
  if (!code) return null
  if (Object.prototype.hasOwnProperty.call(ERROR, code)) return ERROR[code]
  return Object.freeze({ label: String(code), hint: '', action: 'none' })
}

/** Pipeline stages of a running job (worker heartbeat). */
export const STAGE = Object.freeze({
  starting: 'avvio',
  extracting: 'analisi del link',
  server_fetch: 'download da parte di Telegram',
  downloading: 'download',
  converting: 'conversione',
  sending: 'invio a Telegram',
  finishing: 'completamento'
})
/** The stepper of a running job; server_fetch takes the place of downloading. */
export const STAGE_STEPS = Object.freeze(['extracting', 'downloading', 'converting', 'sending', 'finishing'])
export const STAGE_STEP_LABELS = Object.freeze({
  extracting: 'Analisi',
  downloading: 'Download',
  server_fetch: 'Download da Telegram',
  converting: 'Conversione',
  sending: 'Invio',
  finishing: 'Completamento'
})

/**
 * Index of a stage in STAGE_STEPS: -1 for "starting" (before the first
 * step) and for unknown stages; server_fetch counts as downloading.
 */
export function stageStep (stage) {
  if (stage === 'server_fetch') return STAGE_STEPS.indexOf('downloading')
  return STAGE_STEPS.indexOf(stage)
}

/**
 * Request history entries that are not statuses (the others use STATUS),
 * the kinds written by older versions (v0.8.x) included.
 */
export const HISTORY = Object.freeze({
  requeued: 'Rimessa in coda',
  interrupted: 'Interrotta da un riavvio',
  created: 'Richiesta creata',
  error: 'Errore',
  compress: 'Compressione',
  redownload: 'Nuovo download',
  aborted_on_startup: "Interrotta all'avvio",
  auth_required: 'Accesso richiesto dal sito'
})
export const HISTORY_ICON = Object.freeze({
  requeued: 'arrow-counterclockwise',
  interrupted: 'arrow-repeat',
  created: 'plus-circle',
  error: 'exclamation-triangle',
  compress: 'file-zip',
  redownload: 'cloud-download',
  aborted_on_startup: 'stop-circle',
  auth_required: 'key'
})

export function historyLabel (type) {
  if (Object.prototype.hasOwnProperty.call(HISTORY, type)) return HISTORY[type]
  if (Object.prototype.hasOwnProperty.call(STATUS, type)) return STATUS[type].label
  return type ? String(type) : ''
}

/** Event-log types: label, icon and category (request, limit, maintenance, access, admin). */
export const EVENT = freeze({
  request_created: { label: 'Richiesta creata', icon: 'plus-circle', category: 'request' },
  request_status: { label: 'Cambio di stato', icon: 'arrow-left-right', category: 'request' },
  request_updated: { label: 'Richiesta aggiornata', icon: 'pencil-square', category: 'request' },
  request_event: { label: 'Evento della richiesta', icon: 'activity', category: 'request' },
  queue_cleared: { label: 'Coda annullata', icon: 'x-circle', category: 'maintenance' },
  rate_limit_changed: { label: 'Limite della chat', icon: 'speedometer', category: 'limit' },
  chat_unlimited: { label: 'Chat sbloccata', icon: 'unlock', category: 'limit' },
  chat_unlimited_all: { label: 'Tutte le chat sbloccate', icon: 'unlock-fill', category: 'limit' },
  history_cleared: { label: 'Storico eliminato', icon: 'trash', category: 'maintenance' },
  history_pruned: { label: 'Pulizia automatica', icon: 'recycle', category: 'maintenance' },
  gui_login: { label: 'Accesso alla console', icon: 'box-arrow-in-right', category: 'access' },
  gui_logout: { label: 'Uscita dalla console', icon: 'box-arrow-right', category: 'access' },
  gui_sessions_revoked: { label: 'Sessioni terminate', icon: 'person-x', category: 'access' },
  update_created: { label: 'Riga non strutturata', icon: 'file-earmark-text', category: 'maintenance' },
  gui_export: { label: 'Esportazione dati', icon: 'download', category: 'admin' },
  // access control of the bot (src/access.py, view Autorizzazioni)
  access_requested: { label: 'Richiesta di accesso al bot', icon: 'person-raised-hand', category: 'admin' },
  access_decided: { label: 'Decisione di accesso al bot', icon: 'shield-check', category: 'admin' },
  access_admin_changed: { label: 'Amministratori del bot modificati', icon: 'person-gear', category: 'admin' },
  access_policy_changed: { label: 'Criteri di accesso modificati', icon: 'sliders', category: 'admin' },
  access_pairing: { label: 'Codice di abbinamento', icon: 'key', category: 'admin' },
  // written by older versions (v0.8.x): labelled, not offered as filters
  request_started: { label: 'Elaborazione avviata', icon: 'gear-wide-connected', category: 'request', legacy: true },
  request_finished: { label: 'Elaborazione terminata', icon: 'flag', category: 'request', legacy: true },
  unlimited: { label: 'Chat sbloccata', icon: 'unlock', category: 'limit', legacy: true },
  unlimited_all: { label: 'Tutte le chat sbloccate', icon: 'unlock-fill', category: 'limit', legacy: true },
  db_cleared: { label: 'Storico eliminato', icon: 'trash', category: 'maintenance', legacy: true }
})

export function eventMeta (type) {
  if (Object.prototype.hasOwnProperty.call(EVENT, type)) return EVENT[type]
  return Object.freeze({ label: type ? String(type) : 'Evento', icon: 'dot', category: 'other' })
}

/** Request fields changed by request_updated events. */
export const FIELD = Object.freeze({
  original_size: 'dimensione originale',
  final_size: 'dimensione finale',
  compressed: 'compressione',
  provider: 'estrattore',
  site: 'sito',
  media_type: 'tipo di media',
  error_code: 'codice errore',
  error_message: 'messaggio di errore',
  sent_message_id: 'messaggio inviato',
  backend: 'metodo di download'
})

/** Field names of 422 validation errors ("Dati non validi: <campo>"). */
export const FIELD_NAMES = Object.freeze({
  q: 'ricerca',
  status: 'stato',
  chat_id: 'ID chat',
  limit: 'righe',
  offset: 'pagina',
  email: 'e-mail',
  username: 'nome utente',
  role: 'ruolo',
  ids: 'selezione',
  created_from: 'data iniziale',
  created_to: 'data finale',
  request_id: 'ID richiesta',
  actor: 'autore',
  type: 'tipo',
  user_id: 'ID utente',
  decision: 'decisione',
  admins: 'amministratori',
  auto_approve_groups: 'gruppi senza conferma',
  private: 'uso in privato',
  groups: 'gruppi e canali',
  pending_groups: 'gruppi in attesa'
})

/**
 * Media types; the key "null" is the label of a missing type, "historical"
 * the delivered requests recorded before the type was stored.
 */
export const MEDIA = Object.freeze({
  video: 'Video',
  audio: 'Audio',
  photo: 'Foto',
  image: 'Immagine',
  album: 'Album',
  historical: 'Non registrato',
  null: 'Sconosciuto'
})
export const MEDIA_ICON = Object.freeze({
  video: 'camera-video',
  audio: 'music-note-beamed',
  photo: 'image',
  image: 'image',
  album: 'images',
  historical: 'clock-history',
  null: 'question-square'
})

export function mediaMeta (type) {
  const key = type === null || type === undefined || type === '' || type === 'none' ? 'null' : String(type)
  return {
    label: Object.prototype.hasOwnProperty.call(MEDIA, key) ? MEDIA[key] : key,
    icon: Object.prototype.hasOwnProperty.call(MEDIA_ICON, key) ? MEDIA_ICON[key] : 'file-earmark'
  }
}

export const CHAT_TYPE = Object.freeze({
  private: 'privata',
  group: 'gruppo',
  supergroup: 'supergruppo',
  channel: 'canale'
})
export const CHAT_TYPE_ICON = Object.freeze({
  private: 'person',
  group: 'people',
  supergroup: 'people',
  channel: 'megaphone'
})

// ---------------------------------------------------------------------------
// Access control of the bot (src/access.py): view Autorizzazioni
// ---------------------------------------------------------------------------
/** Telegram users (private chats). */
export const TG_USER_STATUS = freeze({
  none: { label: 'Nessuna richiesta', tone: 'secondary', icon: 'dash-circle' },
  pending: { label: 'In attesa', tone: 'warning', icon: 'hourglass-split' },
  allowed: { label: 'Autorizzato', tone: 'success', icon: 'check-circle' },
  refused: { label: 'Rifiutato', tone: 'secondary', icon: 'x-circle' },
  blocked: { label: 'Bloccato', tone: 'danger', icon: 'slash-circle' }
})

/** Groups, supergroups and channels. */
export const TG_CHAT_STATUS = freeze({
  pending: { label: 'In attesa', tone: 'warning', icon: 'hourglass-split' },
  allowed: { label: 'Approvato', tone: 'success', icon: 'check-circle' },
  refused: { label: 'Rifiutato', tone: 'secondary', icon: 'x-circle' },
  blocked: { label: 'Bloccato', tone: 'danger', icon: 'slash-circle' }
})

export const TG_CHAT_TYPE = Object.freeze({
  group: 'Gruppo',
  supergroup: 'Supergruppo',
  channel: 'Canale'
})

/** Where an administrator of the bot comes from (tg_users.admin_source). */
export const ADMIN_SOURCE = Object.freeze({
  config: 'BOT_ADMIN_IDS',
  gui: 'Console',
  bot: 'Bot',
  pairing: 'Codice di abbinamento'
})

export const PREEXISTING_HINT = "Autorizzato automaticamente dall'aggiornamento perché usava già il bot: puoi rivederlo."

const DECIDED_BY = Object.freeze({
  'policy:open': 'Criterio di accesso',
  'policy:admins': 'Criterio di accesso',
  'policy:blocked_user': 'Criterio di accesso',
  migration: 'Aggiornamento',
  config: 'Configurazione'
})

/** Who took a decision (decided_by): "Admin Telegram 123", a console actor as is. */
export function decidedByLabel (value) {
  if (value === null || value === undefined || value === '') return null
  const text = String(value)
  if (Object.prototype.hasOwnProperty.call(DECIDED_BY, text)) return DECIDED_BY[text]
  const telegram = /^telegram:(\d+)$/.exec(text)
  return telegram ? 'Admin Telegram ' + telegram[1] : text
}

/**
 * The access policies (src/access.py policies()): the options of each one
 * with their meaning; `setting` is the configuration of the default.
 */
export const ACCESS_POLICY = Object.freeze({
  private: Object.freeze({
    label: 'Uso in privato',
    setting: 'ACCESS_PRIVATE_POLICY',
    options: freeze({
      open: { label: 'Aperto', hint: 'Chiunque può usare il bot in privato.' },
      approval: { label: 'Approvazione', hint: "Chi scrive al bot la prima volta chiede l'accesso agli amministratori." },
      closed: { label: 'Chiuso', hint: 'Solo utenti autorizzati; gli altri ricevono il loro ID da comunicare a un amministratore.' }
    })
  }),
  groups: Object.freeze({
    label: 'Gruppi e canali',
    setting: 'ACCESS_GROUP_POLICY',
    options: freeze({
      open: { label: 'Aperto', hint: 'Chiunque può aggiungere il bot.' },
      approval: { label: 'Approvazione', hint: 'Ogni gruppo va approvato; gli admin con "senza conferma" lo approvano aggiungendolo.' },
      admins: { label: 'Solo amministratori', hint: 'Se lo aggiunge qualcun altro il bot esce subito.' }
    })
  }),
  pending_groups: Object.freeze({
    label: 'Gruppi in attesa di approvazione',
    setting: 'ACCESS_PENDING_GROUPS',
    options: freeze({
      stay: { label: 'Resta in attesa', hint: 'Il bot resta nel gruppo e non legge i messaggi finché non viene approvato.' },
      leave: { label: 'Esce', hint: 'Il bot esce; una volta approvato il gruppo può essere aggiunto di nuovo.' }
    })
  })
})

/** Worker states of the heartbeat summary (gui_queries.worker_summary). */
export const WORKER_STATE = freeze({
  online: { label: 'Worker attivo', short: 'attivo', tone: 'success', icon: 'cpu' },
  offline: { label: 'Worker non raggiungibile', short: 'non raggiungibile', tone: 'danger', icon: 'exclamation-octagon' },
  stopped: { label: 'Worker fermo', short: 'fermo', tone: 'secondary', icon: 'pause-circle' },
  unknown: { label: 'Worker mai visto', short: 'mai visto', tone: 'warning', icon: 'question-diamond' }
})

/** What the worker itself reports (worker.reported_state). */
export const REPORTED_STATE = Object.freeze({
  running: 'in esecuzione',
  stopping: 'in arresto',
  stopped: 'fermo'
})

/** Live-update connection (core/live.js). */
export const LIVE_STATE = freeze({
  online: { label: 'In tempo reale', tone: 'success', icon: 'broadcast', title: 'Aggiornamenti in tempo reale attivi' },
  connecting: { label: 'Connessione…', tone: 'secondary', icon: 'arrow-repeat', title: 'Connessione agli aggiornamenti in corso' },
  offline: { label: 'Non in tempo reale', tone: 'warning', icon: 'wifi-off', title: 'Connessione persa: aggiornamento periodico finché non si riconnette' }
})

/** Where the effective limits come from (gui_queries.effective_limits). */
export const LIMIT_SOURCE = Object.freeze({
  worker: 'riportati dal worker',
  worker_last_seen: 'ultimo heartbeat del worker',
  gui_config: 'configurazione della console (worker non disponibile)'
})

export const AUTH_METHOD = Object.freeze({
  token: 'Token',
  oauth: 'OAuth',
  bearer: 'Token Bearer'
})

export const ROLE = Object.freeze({
  admin: 'Amministratore',
  user: 'Utente'
})

/**
 * Bot settings (config.summary()): Italian label and unit, used by
 * format.fmtSetting(). Units: bytes, seconds, bool, list, count, text,
 * rate_limits. `values` labels the string values of a 'text' setting.
 */
export const SETTINGS = freeze({
  mode: { label: 'Modalità', unit: 'text', values: { polling: 'polling', webhook: 'webhook' } },
  webhook_configured: { label: 'Webhook configurato', unit: 'bool' },
  workers: { label: 'Worker paralleli', unit: 'count' },
  telegram_max_file_size: { label: 'Dimensione massima per Telegram', unit: 'bytes' },
  telegram_server_fetch: { label: 'Download diretto da Telegram', unit: 'bool' },
  max_download_bytes: { label: 'Dimensione massima del download', unit: 'bytes' },
  max_duration_seconds: { label: 'Durata massima', unit: 'seconds' },
  max_items_per_link: { label: 'Elementi massimi per link', unit: 'count' },
  max_pending_per_chat: { label: 'Richieste in attesa per chat', unit: 'count' },
  rate_limits: { label: 'Limiti di frequenza', unit: 'rate_limits' },
  rate_limit_max_defer_seconds: { label: 'Ritardo massimo', unit: 'seconds' },
  duplicate_window_seconds: { label: 'Finestra dei duplicati', unit: 'seconds' },
  allowed_providers: { label: 'Siti consentiti', unit: 'list' },
  blocked_providers: { label: 'Siti bloccati', unit: 'list' },
  allow_collection_links: { label: 'Link a raccolte consentiti', unit: 'bool' },
  local_bot_api: { label: 'Bot API locale', unit: 'bool' },
  unsupported_link_reply: {
    label: 'Risposta ai link non supportati',
    unit: 'text',
    values: { private: 'solo nelle chat private', always: 'sempre', never: 'mai' }
  },
  generate_thumbnail: { label: 'Genera miniature', unit: 'bool' },
  simple_ytdlp_only: { label: 'Solo yt-dlp semplice', unit: 'bool' },
  keep_downloaded_files: { label: 'Conserva i file scaricati', unit: 'bool' },
  transcode_concurrency: { label: 'Conversioni in parallelo', unit: 'count' },
  transcode_threads: { label: 'Thread di conversione', unit: 'count' },
  worker_poll_seconds: { label: 'Intervallo di controllo della coda', unit: 'seconds' },
  sqlite_journal_mode: { label: 'Journal di SQLite', unit: 'text' },
  cookies_configured: { label: 'Cookie di yt-dlp', unit: 'bool' },
  proxy_configured: { label: 'Proxy di yt-dlp', unit: 'bool' },
  tiktok_fallback: { label: 'TikTok senza cookie (API del player)', unit: 'bool' },
  instagram_fallback: { label: 'Instagram senza cookie (pagina del post)', unit: 'bool' },
  fallback_with_cookies: { label: 'Metodi senza cookie anche con i cookie', unit: 'bool' },
  fallback_timeout: { label: 'Tempo massimo dei metodi senza cookie', unit: 'seconds' },
  fallback_rate_limit: { label: 'Richieste al minuto dei metodi senza cookie', unit: 'count' },
  bot_admins_configured: { label: 'Amministratori del bot in BOT_ADMIN_IDS', unit: 'count' },
  access_private_policy_default: { label: 'Criterio predefinito delle chat private', unit: 'text', values: { open: 'aperto', approval: 'approvazione', closed: 'chiuso' } },
  access_group_policy_default: { label: 'Criterio predefinito dei gruppi', unit: 'text', values: { open: 'aperto', approval: 'approvazione', admins: 'solo amministratori' } },
  access_pending_groups_default: { label: 'Gruppi in attesa (predefinito)', unit: 'text', values: { stay: 'il bot resta', leave: 'il bot esce' } }
})

/** Where the bot settings and warnings of Sistema come from (api/config settings_source). */
export const SETTINGS_SOURCE = Object.freeze({
  bot: 'dal bot',
  gui: 'valori della GUI (il bot non ha ancora pubblicato i suoi)'
})

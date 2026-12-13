# Social Media Reuploader Bot

[![Release](https://img.shields.io/github/v/release/lucaam/social-media-reuploader?label=release)](https://github.com/lucaam/social-media-reuploader/releases/latest) [![GHCR Image Version](https://img.shields.io/docker/v/ghcr.io/lucaam/social-media-reuploader?label=ghcr.io&sort=semver)](https://github.com/lucaam/social-media-reuploader/pkgs/container/social-media-reuploader)

Bot Telegram che, quando in una chat viene incollato il link di un post social,
scarica il media con [yt-dlp](https://github.com/yt-dlp/yt-dlp) e lo ripubblica
nella chat come video, audio, foto o album, così nessuno deve aprire l'app
esterna.

- **Tutti i siti supportati da yt-dlp**: YouTube (anche Shorts), TikTok,
  Instagram, Facebook, X (Twitter), Reddit, Vimeo, Twitch, Dailymotion,
  SoundCloud, Bilibili e oltre 800 altri siti (più di 1700 estrattori).
  L'estrattore generico di yt-dlp non viene mai usato: un link è accettato solo
  se un estrattore dedicato lo riconosce.
- **Pronto per Telegram**: sceglie il formato H.264/AAC MP4 che entra nel limite
  di upload, altrimenti converte o comprime con ffmpeg; post con più media
  diventano un album.
- **Foto e caroselli di Instagram**: i post di sole foto vengono pubblicati come
  foto, i caroselli come album con foto e video insieme.
- **Limiti per chat**: rate limit, coda e duplicati.
- **GUI di amministrazione** (FastAPI, tema chiaro e scuro, usabile anche da
  telefono): stato del servizio con grafici del periodo, coda in tempo reale,
  ricerca, azioni di massa ed esportazione delle richieste, chat e limiti,
  registro delle attività, utenti e sessioni. Nessuna risorsa esterna (CSP
  `'self'` con Trusted Types) e sessioni lato server che scadono anche per
  inattività.
- Immagine Docker multi-arch (amd64/arm64) e chart Helm.

Documentazione completa: <https://lucaam.github.io/social-media-reuploader/>
(sorgenti in [`docs/`](docs/)).

> Rispetta il copyright e i termini d'uso dei siti: ripubblica solo contenuti
> che hai il diritto di condividere.

## Come funziona

1. Il bot legge testo e didascalie dei messaggi (anche link "nascosti" nel
   testo, link senza `https://` e link seguiti da punteggiatura) e scarta i
   duplicati nello stesso messaggio.
2. Per ogni link trova l'estrattore yt-dlp che lo gestisce. I link di TikTok e
   Instagram valgono anche senza `www.` o con `m.`. I link brevi di
   condivisione (`vm.tiktok.com`, `vt.tiktok.com`, `tiktok.com/t/`,
   `fb.watch`, `v.redd.it`, `pin.it`, `/share/` di Facebook e Instagram,
   `snapchat.com/t/`, shortener come `bit.ly`, ...) vengono risolti, e uno che
   non porta a nessun contenuto (scaduto o rimosso) viene rifiutato; i link
   "incartati" (risultati di Google, link di Messenger, Instagram e Threads,
   Outlook, ...) e i mirror per le anteprime (`fxtwitter.com`,
   `kkinstagram.com`, Nitter, ...) riportati al link originale; i link a
   Telegram vengono ignorati; profili, canali e playlist sono rifiutati (si
   accetta il link al singolo post) a meno di `ALLOW_COLLECTION_LINKS=true`.
3. La richiesta entra nella coda (salvata nel database SQLite): il bot mette la
   reazione 👀 sul messaggio, estrae i metadati, scarica, converte se serve e
   invia il media in risposta al messaggio originale. Al termine la reazione
   diventa 🏆 (fatto) o 🍌 (errore); con più link nello stesso messaggio, 🏆 se
   almeno uno è stato inviato e 🍌 solo se nessuno. Se di un post arriva solo
   una parte degli elementi, la didascalia lo dice ("Inviati N di M
   elementi").
4. I file piccoli e progressivi possono essere scaricati direttamente dai server
   di Telegram (`TELEGRAM_SERVER_FETCH`), senza passare dal bot.

### Chat private e gruppi

Ogni link riceve una reazione, in qualsiasi chat: 👀 accettato (in lavorazione,
oppure differito dal rate limit: la riceve subito), 😴 rifiutato per il rate
limit o perché la chat ha troppi link in coda, 👌 già condiviso di recente (non
viene ripubblicato), 🏆 inviato, 🍌 errore, 🤷 riavvio durante l'invio (non
viene reinviato), 👎 link non supportato o non valido (solo dove il bot
risponde ai rifiuti, vedi la tabella). Un link rifiutato non cambia la
reazione se un altro link dello stesso messaggio è in coda, in lavorazione o
inviato.

| | Chat privata | Gruppo / supergruppo / canale |
|---|---|---|
| Link non supportato | risposta che nomina l'host del link (`example.com: questo sito non è supportato. Posso scaricare da ...`; per una pagina di un sito supportato che non è un post, una frase su cosa si può scaricare da quel sito) e la reazione 👎 con `UNSUPPORTED_LINK_REPLY=private`, default | nessuna risposta (salvo `UNSUPPORTED_LINK_REPLY=always`, o una richiesta esplicita con `/scarica` o una menzione del bot) |
| Link differito dal rate limit | 👀 e tra quanto verrà elaborato | solo 👀 |
| Link rifiutato (rate limit, troppi link in coda, duplicato) | 😴 o 👌 e un messaggio con il motivo e quando riprovare (avvisi limitati da `NOTIFY_*_THROTTLE_SECONDS`: la reazione resta anche quando l'avviso viene saltato) | solo 😴 o 👌, nessun messaggio |
| Errore (contenuto privato, rimosso, troppo lungo, live, troppi riavvii del bot durante il lavoro, ...) | 🍌 e un messaggio con il motivo | solo la reazione 🍌 |
| Errore "troppo grande" (vedi [Limiti](#limiti)) | messaggio con il motivo e il link originale | uguale |
| Richiesta annullata dalla GUI (o rimasta in coda a un riavvio con `WORKER_REHYDRATE_ON_START=false`) | reazione tolta e "Richiesta annullata dall'amministratore del bot." | reazione tolta |
| Successo | media in risposta al messaggio, reazione 🏆 | uguale |

Se Telegram rifiuta le reazioni (reazioni disattivate o limitate nella chat,
messaggio originale già cancellato), il bot risponde al link con "In lavorazione
👀", anche nei gruppi: il messaggio viene cancellato quando il media arriva e
diventa la spiegazione dell'errore se la richiesta fallisce. Dopo un rifiuto il
bot non riprova le reazioni in quella chat per `REACTION_DISABLE_SECONDS`.

Se il bot si riavvia (o va in crash) mentre lavora a un link, la richiesta
torna in coda dopo un'attesa e viene ripresa da sola, senza altre in parallelo:
se è quel contenuto a far cadere il bot, consuma solo i propri tentativi
(`WORKER_MAX_ATTEMPTS`), poi fallisce con 🍌.

I testi per gli utenti sono in italiano. Se un messaggio viene modificato,
vengono elaborati solo i link nuovi. Nei gruppi `/help@nomebot` risponde con le
istruzioni per i gruppi e `/scarica` (o una menzione del bot) inviato in
risposta a un messaggio con un link scarica quel link (anche con la privacy
mode attiva); gli inoltri automatici dal canale collegato vengono ignorati. In
privato un messaggio senza link riceve un breve suggerimento (al massimo uno
ogni 10 minuti). I menu dei comandi vengono registrati all'avvio.

**Gruppi e privacy mode**: con le impostazioni predefinite di BotFather un bot
non riceve i normali messaggi dei gruppi. Disattiva la privacy mode
(`/setprivacy` → *Disable* in @BotFather, poi rimuovi e riaggiungi il bot ai
gruppi esistenti) oppure rendi il bot amministratore del gruppo.

### Accesso al bot

Per default non tutti possono usare il bot. Chi gli scrive in privato la prima
volta chiede l'accesso agli **amministratori del bot**; quando qualcuno lo
aggiunge a un gruppo o a un canale, il bot chiede di approvarlo. Gli
amministratori sono utenti Telegram e decidono in due modi:

- **sul bot**: con i pulsanti ✅ Approva, ❌ Rifiuta e 🚫 Blocca del messaggio di
  richiesta, o con i comandi `/admin`, `/richieste`, `/autorizza`, `/blocca`,
  `/promuovi`, `/criteri`;
- **dalla console**: vista *Autorizzazioni*.

Finché un gruppo è in attesa, il bot resta nel gruppo senza leggere i
messaggi, oppure esce (`ACCESS_PENDING_GROUPS=leave`). Con
`ACCESS_GROUP_POLICY=admins` solo gli amministratori possono aggiungerlo. Per
ogni amministratore si sceglie se i gruppi a cui aggiunge il bot sono approvati
subito o richiedono comunque una conferma. Il primo amministratore si nomina
in uno di questi modi:

- con `BOT_ADMIN_IDS`;
- dalla console, con l'ID Telegram;
- con un codice di abbinamento generato nella console e mandato al bot con
  `/abbina`.

All'aggiornamento i gruppi e gli utenti che usavano già il bot restano
autorizzati (marcati "preesistente" nella console). Dettagli in
[docs/usage.md](docs/usage.md#accesso-al-bot).

### Limiti

- **Dimensione**: l'API cloud di Telegram accetta upload fino a 50 MB
  (`TELEGRAM_MAX_FILE_SIZE`). I file più grandi vengono compressi (risoluzione
  ridotta solo se necessario); se non si riesce a stare nel limite la richiesta
  fallisce con "troppo grande". Con un [Bot API server locale](https://github.com/tdlib/telegram-bot-api)
  (`TELEGRAM_API_BASE`) si arriva a 2 GB.
- **Download**: al massimo `MAX_DOWNLOAD_BYTES` (500 MB) prima della
  compressione e `MAX_DURATION_SECONDS` (1 ora) di durata; le dirette non sono
  supportate. Un post con più media produce un album di al massimo
  `MAX_ITEMS_PER_LINK` (10) elementi; fanno eccezione gli slideshow di foto di
  TikTok, pubblicati per intero (fino a 35 foto in album da 10, più la musica)
  qualunque sia `MAX_ITEMS_PER_LINK`. Le foto (post e caroselli di Instagram)
  vengono inviate come foto se rispettano i limiti di Telegram (10 MB,
  larghezza + altezza fino a 10000 px); altrimenti, e per i formati diversi
  da JPEG e PNG, vengono convertite in JPEG. Se Telegram rifiuta ancora la
  foto, la manda come documento.
- **Rate limit per chat** (`RATE_LIMITS`, default `1/10,3/60,5/3600,20/30d`):
  1 link ogni 10 secondi, 3 al minuto, 5 all'ora, 20 ogni 30 giorni. Se il
  prossimo slot libero arriva entro `RATE_LIMIT_MAX_DEFER_SECONDS` (2 minuti) il
  link viene accettato e elaborato automaticamente più tardi; altrimenti è
  rifiutato con l'indicazione di quando riprovare.
- **Coda per chat**: al massimo `MAX_PENDING_PER_CHAT` (3) richieste in coda o in
  lavorazione; i link in più vengono rifiutati.
- **Duplicati**: lo stesso link (normalizzato: `youtu.be/ID`, `shorts/ID` e
  `watch?v=ID` sono lo stesso video) nella stessa chat entro
  `DUPLICATE_WINDOW_SECONDS` (90 minuti) non viene ripubblicato.
- I link rifiutati non consumano quota e non bloccano gli altri link della chat.
  Non consumano quota nemmeno i fallimenti che l'utente non può evitare: il
  sito chiede un account (`auth_required`), il bot si è riavviato
  (`interrupted`, `interrupted_while_sending`), conversione o invio a Telegram
  non riusciti (`conversion_failed`, `conversion_timeout`, `send_failed`),
  download scaduto (`timeout`) o errore generico (`failed`); per
  `auth_required` e `timeout`, che un utente può provocare a piacere, solo i
  primi 3 di ogni ora per chat (gli altri contano). Contano i link
  accettati e i fallimenti che dipendono dal link (non supportato, troppo
  lungo o grande, diretta, nessun media, rimosso, bloccato). Dalla GUI si
  possono azzerare i limiti di una chat e rimettere in coda o annullare le
  richieste, una alla volta o in blocco.
- Contenuti che richiedono il login funzionano solo con un file di cookie
  (`YTDLP_COOKIES_PATH`, vedi [Deploy](docs/deploy.md#cookie-per-i-siti-con-login)).
  Instagram scarica i post pubblici anche senza, ma non quelli visibili solo da
  loggati; **Reddit** e **TikTok** (e spesso Facebook) da molti IP di server
  rifiutano i download anonimi ("TikTok is requiring login"). Per TikTok e
  Instagram, quando yt-dlp senza cookie non riesce, il bot prova da solo le
  pagine pubbliche del sito (vedi
  [Fallback senza cookie](#fallback-senza-cookie-tiktok-e-instagram));
  per gli altri siti serve il file. Esporta il `cookies.txt` (formato
  Netscape) da un browser loggato con un account secondario: i cookie danno
  accesso all'account e i siti possono limitare gli account usati da script.
  Senza cookie, quando il sito chiede l'accesso, il bot risponde che quel sito
  richiede un account e che il bot non ne ha uno configurato, e lo segnala nei
  log una volta per sito.

## Avvio rapido

### Docker Compose (bot + GUI)

```bash
cp examples/docker-compose.env.example .env   # inserisci BOT_TOKEN, SECRET_KEY, ADMIN_TOKEN
docker compose up -d --build
```

Il bot gira in polling; la GUI è su <http://127.0.0.1:8081> (login con
`ADMIN_TOKEN`). I due container condividono il database nel volume `data`.

### Python (sviluppo)

Servono Python 3.15 (va anche la 3.14) e ffmpeg (`deno`, `curl_cffi` e `yt-dlp-ejs` arrivano con
`requirements.txt`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN="<token>"            # MODE=polling è il default
python -m src.bot                     # bot: /health e /metrics su :8080
# in un altro terminale
export SECRET_KEY="$(openssl rand -hex 32)" ADMIN_TOKEN="$(openssl rand -hex 24)"
export SESSION_COOKIE_SECURE=false
uvicorn src.gui:app --host 127.0.0.1 --port 8081 --no-server-header --ws-max-size 65536
```

Bot e GUI devono usare lo stesso `REQUESTS_DB` (default `data/requests.db`
nella cartella corrente).

### Kubernetes (Helm)

```bash
kubectl create secret generic smr-bot --from-literal=BOT_TOKEN='<token>'
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> --set secret.name=smr-bot
```

Il chart è pubblicato su GHCR a ogni [release](https://github.com/lucaam/social-media-reuploader/releases)
con la stessa versione dell'immagine, che installa (`<versione>`, es. `0.9.0`;
senza `--version` l'ultima). Crea il PVC del database, la GUI sullo stesso
nodo del bot e un Secret con `SECRET_KEY` e `ADMIN_TOKEN` generati (vedi le
note mostrate da Helm). Tutti i dettagli in [docs/deploy.md](docs/deploy.md).

Il chart nella cartella `charts/` del repository è solo per lo sviluppo: ha
la versione segnaposto `0.0.0` e va installato con
`--set image.tag=<versione>`.

### Versioni e release

Le release sono automatiche: ogni merge su `main` con una correzione o una
funzionalità ([Conventional Commits](https://www.conventionalcommits.org/))
pubblica la versione successiva `vX.Y.Z`, cioè l'immagine
`ghcr.io/lucaam/social-media-reuploader:X.Y.Z` (amd64/arm64, anche
`:latest`) e il chart `X.Y.Z`, firmati con cosign e con attestazione di
provenienza ([come verificarli](docs/ghcr.md)). L'immagine riceve la versione
in fase di build (`SMR_VERSION`): compare nei log di avvio e in `/health`
con `HEALTH_DEBUG=true`; un'immagine costruita in locale riporta
`0.0.0-dev`. Dettagli in [RELEASE.md](RELEASE.md).

Ogni richiesta registra la versione che l'ha ricevuta e quella che l'ha
elaborata (l'ultimo tentativo), e anche la riga di log di una richiesta fallita
riporta la versione: nella console gli errori delle versioni precedenti sono
segnalati a parte, perché una versione più recente può supportare quel
contenuto (conviene riprovare). Le richieste registrate prima di questa
funzione non hanno versione.

## Configurazione

Tutte le impostazioni sono variabili d'ambiente. I valori non validi non
bloccano l'avvio: viene usato il default e il problema compare nei log
all'avvio. Nel chart Helm le impostazioni dell'applicazione si passano con la
mappa `env` di `values.yaml` (numeri e booleani vengono resi come stringhe).

<!-- section:configurazione:start -->
#### Telegram e processo del bot

| Variabile | Default | Descrizione |
|---|---|---|
| `BOT_TOKEN` | obbligatorio | Token del bot fornito da @BotFather. Serve solo al processo del bot. |
| `MODE` | `polling` | `polling` oppure `webhook`. In webhook serve `WEBHOOK_URL`; senza, il bot torna in polling con un avviso. In polling il webhook eventualmente registrato viene rimosso. |
| `WEBHOOK_URL` | – | URL pubblico HTTPS a cui Telegram invia gli update, es. `https://bot.example.com/webhook`. Non mettere il token nell'URL. |
| `WEBHOOK_PATH` | `/webhook` | Percorso servito dal bot per gli update in modalità webhook: l'URL pubblico deve arrivare qui. |
| `WEBHOOK_SECRET` | derivato da `BOT_TOKEN` | Secret verificato nell'header `X-Telegram-Bot-Api-Secret-Token` (1-256 caratteri `A-Z`, `a-z`, `0-9`, `_`, `-`). Se manca viene derivato in modo stabile dal token. |
| `HOST` | `0.0.0.0` | Indirizzo di ascolto del server HTTP del bot. |
| `PORT` | `8080` | Porta del server HTTP del bot: `/health`, `/metrics` e, in webhook, `WEBHOOK_PATH`. |
| `WORKERS` | `2` | Richieste elaborate in parallelo (1-32). |
| `TELEGRAM_MAX_FILE_SIZE` | `52428800` (50 MB) | Dimensione massima di un upload. Oltre 50 MB solo con un Bot API server locale (`TELEGRAM_API_BASE`). |
| `TELEGRAM_URL_FETCH_MAX_SIZE` | `20971520` (20 MB) | Dimensione massima dei file che Telegram scarica direttamente dall'URL. |
| `TELEGRAM_SERVER_FETCH` | `true` | Prova prima a far scaricare a Telegram i file piccoli e progressivi (risparmia banda e CPU; mai per YouTube). |
| `TELEGRAM_API_TIMEOUT` | `60` | Timeout in secondi delle chiamate alla Bot API. |
| `TELEGRAM_UPLOAD_TIMEOUT` | `300` | Timeout in secondi degli upload. |
| `TELEGRAM_MAX_RETRIES` | `3` | Tentativi automatici su 429 (flood wait) ed errori di rete (0-10). Gli invii di media non vengono mai ripetuti dopo un timeout, per evitare doppi post. |
| `REACTION_DISABLE_SECONDS` | `300` | Secondi per cui le reazioni restano disattivate in una chat dopo un rifiuto di Telegram. |
| `TELEGRAM_API_BASE` | – | URL di un Bot API server locale (upload fino a 2 GB). |

#### Accesso al bot

| Variabile | Default | Descrizione |
|---|---|---|
| `BOT_ADMIN_IDS` | – | ID Telegram (separati da virgole) degli amministratori del bot: ricevono le richieste di accesso e approvano utenti e gruppi. Altri amministratori si nominano dalla console o con `/promuovi`; questi non si possono rimuovere da lì. Senza la console è l'unico modo per avere un amministratore. |
| `ACCESS_PRIVATE_POLICY` | `approval` | Chat private: `open` (chiunque), `approval` (chi scrive la prima volta chiede l'accesso agli amministratori), `closed` (solo utenti autorizzati). È il valore predefinito: la console e `/criteri` lo cambiano (salvato nel database). |
| `ACCESS_GROUP_POLICY` | `approval` | Gruppi e canali: `open` (chiunque può aggiungere il bot), `approval` (ogni gruppo va approvato), `admins` (solo gli amministratori del bot possono aggiungerlo, altrimenti esce subito). Predefinito come sopra. |
| `ACCESS_PENDING_GROUPS` | `stay` | Gruppo in attesa di approvazione: `stay` (il bot resta e non legge i messaggi), `leave` (esce; una volta approvato può essere aggiunto di nuovo). Predefinito come sopra. |

#### Log e health check

| Variabile | Default | Descrizione |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Livello dei log: `DEBUG`, `INFO`, `WARNING`, `ERROR` o `CRITICAL`. Il token del bot viene oscurato nei log. |
| `LOG_TO_FILE` | `false` | Scrive i log anche su `LOG_FILE`. |
| `LOG_FILE` | `data/telegram_downloader.log` | File di log, relativo alla cartella di lavoro (nel container `/app`, quindi sul volume dati). |
| `LOG_MAX_BYTES` | `5242880` (5 MB) | Dimensione oltre cui il file di log ruota. |
| `LOG_BACKUP_COUNT` | `5` | File di log ruotati conservati. |
| `HEALTH_DEBUG` | `false` | Aggiunge dettagli diagnostici a `/health`. Da lasciare spento in produzione. |

#### Download (yt-dlp)

| Variabile | Default | Descrizione |
|---|---|---|
| `TMP_DIR` | `/tmp/telegram_downloader` | Cartella delle directory di lavoro di ogni richiesta (cancellate a fine richiesta; quelle vecchie vengono ripulite periodicamente). |
| `KEEP_DOWNLOADED_FILES` | `false` | Non cancella le directory di lavoro (debug). |
| `SIMPLE_YTDLP_ONLY` | `false` | Invia l'output di yt-dlp così com'è, senza conversioni (debug). |
| `EXTRACT_TIMEOUT` | `60` | Timeout in secondi dell'estrazione dei metadati (min 5). |
| `DOWNLOAD_TIMEOUT` | `300` | Timeout in secondi del download di ogni media (min 10). |
| `MAX_DOWNLOAD_BYTES` | `524288000` (500 MB) | Dimensione massima scaricata prima della compressione. |
| `MAX_DURATION_SECONDS` | `3600` | Rifiuta i media più lunghi (0 = nessun limite). |
| `MAX_ITEMS_PER_LINK` | `10` | Media massimi pubblicati per un post multiplo o album (1-10). Non vale per gli slideshow di foto di TikTok, sempre pubblicati per intero: fino a 35 foto, in album da 10, più la musica. |
| `YTDLP_FORMAT` | – | Selezione del formato di yt-dlp (`-f`) al posto di quella predefinita (MP4 H.264/AAC che entra nel limite di upload, altrimenti i flussi migliori da convertire). |
| `YTDLP_FORMAT_SORT` | – | Ordinamento dei formati di yt-dlp (`-S`). |
| `YTDLP_USER_AGENT` | – | User-Agent usato da yt-dlp. |
| `YTDLP_COOKIES_PATH` | – | File `cookies.txt` (formato Netscape) per i contenuti che richiedono il login. Il file non viene mai modificato: yt-dlp lavora su una copia. Nome legacy: `YTDLP_COOKIES`. |
| `YTDLP_COOKIES_FROM_BROWSER` | – | Opzione `--cookies-from-browser` di yt-dlp; richiede un profilo del browser nel container, meglio `YTDLP_COOKIES_PATH`. |
| `YTDLP_HEADERS` | – | Header HTTP aggiuntivi nel formato `Header: Valore`; più header si separano con una barra verticale. |
| `YTDLP_IMPERSONATE` | – | Target di `--impersonate` (es. `chrome`); curl_cffi è già installato. |
| `YTDLP_PROXY` | – | Proxy per yt-dlp, es. `socks5://host:1080`. Se non è impostato, yt-dlp usa `HTTPS_PROXY`/`ALL_PROXY` dell'ambiente, e così il resto del bot. La risoluzione degli share link (es. `pin.it`, `fb.watch`) usa quel proxy solo se è `http(s)`; con un proxy SOCKS quelle richieste partono dirette (avviso all'avvio). |

#### Fallback senza cookie (TikTok e Instagram)

Quando yt-dlp senza cookie non riesce (muro di login, nessun media) il bot prova da solo le pagine pubbliche del
sito: per TikTok l'API del player, per Instagram la pagina del post e poi la pagina embed. Il fallback non invia mai
cookie e non salva gli URL firmati dei media. Gli slideshow di TikTok passano sempre dal fallback (yt-dlp non li
scarica). Il dettaglio di una richiesta nella console dice chi l'ha servita ("Servita da") e la metrica
`telegram_downloader_fallback_attempts_total` conta i tentativi per piattaforma, metodo ed esito.
Il fallback esce dallo stesso proxy di yt-dlp (`YTDLP_PROXY` o, senza, `HTTPS_PROXY`/`ALL_PROXY`) se è `http(s)`; con un proxy SOCKS il fallback resta
spento, per non collegarsi senza proxy. Dopo un muro di login di TikTok senza cookie, per 30 minuti i link TikTok
vanno subito all'API del player senza provare yt-dlp.

| Variabile | Default | Descrizione |
|---|---|---|
| `TIKTOK_FALLBACK` | `true` | Usa l'API del player di TikTok quando yt-dlp senza cookie non riesce, e per gli slideshow di foto (pubblicati come album, più la musica come audio separato). Video solo H.264, di solito tra 540p e 720p (il profilo H.264 più grande entro i limiti; niente HEVC). |
| `INSTAGRAM_FALLBACK` | `true` | Usa la pagina del post di Instagram, poi la pagina embed, quando yt-dlp senza cookie non riesce. |
| `FALLBACK_WITH_COOKIES` | `false` | Prova il fallback anche quando i cookie sono configurati e yt-dlp non riesce (il fallback non invia mai i cookie). Gli slideshow di TikTok lo usano sempre. |
| `FALLBACK_TIMEOUT` | `20` | Tempo massimo in secondi del fallback per un link (min 5; ogni richiesta HTTP al massimo 10 s). |
| `FALLBACK_RATE_LIMIT` | `30` | Richieste massime del fallback al minuto per piattaforma (min 1); oltre il limite il fallback non viene provato. |

#### Provider

| Variabile | Default | Descrizione |
|---|---|---|
| `ALLOWED_PROVIDERS` | tutti | Provider ammessi, separati da virgola: nomi degli estrattori di yt-dlp (`youtube`, `tiktok`, `instagram`, `twitter`, `reddit`, ...) o domini (`vimeo.com`). Il dominio di un sito vale per tutto il sito e i suoi altri domini (`youtube.com` copre anche `youtu.be`, `x.com` anche `twitter.com`); un sottodominio (es. `vm.tiktok.com`) vale solo per quell'host. Vuoto = tutti i siti supportati da yt-dlp. |
| `BLOCKED_PROVIDERS` | – | Provider esclusi, stesso formato. |
| `ALLOW_COLLECTION_LINKS` | `false` | Accetta anche link a profili, canali, playlist e album (vengono pubblicati i primi `MAX_ITEMS_PER_LINK` elementi). |
| `UNSUPPORTED_LINK_REPLY` | `private` | Quando rispondere ai link che il bot non può gestire: `private` (solo chat private), `always`, `never`. |
| `MAX_LINKS_PER_MESSAGE` | `10` | Link massimi di un singolo messaggio che vengono controllati e messi in coda (1-50); gli altri vengono ignorati. |

#### Conversione (ffmpeg)

| Variabile | Default | Descrizione |
|---|---|---|
| `WORKER_GENERATE_THUMBNAIL` | `true` | Genera la miniatura dei video. |
| `TRANSCODE_PRESET` | `veryfast` | Preset di x264: `ultrafast`, `superfast`, `veryfast`, `faster`, `fast`, `medium`, `slow`, `slower`, `veryslow` o `placebo` (più lento = file più piccoli, più CPU). |
| `TRANSCODE_TIMEOUT` | `900` | Timeout in secondi di una conversione completa (min 30). |
| `TRANSCODE_CONCURRENCY` | `1` | Conversioni ffmpeg contemporanee (1-8): sono il lavoro più pesante per la CPU. |
| `TRANSCODE_THREADS` | `0` | Thread di ogni conversione (decoder, filtri e x264). `0` = automatico: le CPU utilizzabili, limitate dal limite CPU del container (cgroup), divise per `TRANSCODE_CONCURRENCY`, da 1 a 16. Altrimenti ffmpeg conterebbe tutti i core del nodo. |
| `TRANSCODE_MAX_SIDE` | `1280` | Lato lungo in pixel quando la compressione richiede di ridurre la risoluzione (min 240). |

#### Coda, rate limit e duplicati

| Variabile | Default | Descrizione |
|---|---|---|
| `MAX_PENDING_PER_CHAT` | `3` | Richieste in coda o in lavorazione per chat; oltre, il nuovo link viene rifiutato (la chat non viene bloccata). |
| `RATE_LIMITS` | `1/10,3/60,5/3600,20/30d` | Finestre scorrevoli per chat nel formato `massimo/finestra`, finestra in secondi o con suffisso `s`, `m`, `h`, `d`. Una stringa vuota disattiva il rate limit. |
| `RATE_LIMIT_MAX_DEFER_SECONDS` | `120` | Se il prossimo slot libero arriva entro questo tempo, il link viene accettato ed elaborato più tardi in automatico; altrimenti viene rifiutato con l'indicazione di quando riprovare. |
| `DUPLICATE_WINDOW_SECONDS` | `5400` (90 min) | Lo stesso link (normalizzato) nella stessa chat entro questa finestra è un duplicato. |
| `NOTIFY_RATE_THROTTLE_SECONDS` | `60` | Intervallo minimo tra due avvisi di rate limit alla stessa chat. |
| `NOTIFY_DUPLICATE_THROTTLE_SECONDS` | `600` | Intervallo minimo tra due avvisi di duplicato alla stessa chat. |
| `WORKER_REHYDRATE_ON_START` | `true` | All'avvio riprende le richieste rimaste in coda; con `false` le segna come `aborted` (il bot toglie la loro reazione e lo dice nelle chat private). |
| `WORKER_POLL_SECONDS` | `2` | Ogni quanto il worker controlla la coda nel database, ad esempio per le richieste rimesse in coda o annullate dalla GUI (min 0.2). Nome legacy: `WORKER_PERIODIC_REHYDRATE_SECONDS`. |
| `WORKER_HEARTBEAT_SECONDS` | `5` | Ogni quanto il worker pubblica il proprio stato per la GUI. |
| `WORKER_SHUTDOWN_TIMEOUT` | `30` | Secondi concessi alle richieste in corso allo spegnimento prima di annullarle (il chart usa il grace period del pod meno 45 secondi). Docker deve concedere al container almeno questo valore più 45 secondi prima di ucciderlo (`stop_grace_period: 75s` in `docker-compose.yml`, `--stop-timeout` con `docker run`). |
| `WORKER_MAX_ATTEMPTS` | `3` | Tentativi massimi di una richiesta: ogni presa in carico da parte del worker conta come un tentativo, anche se viene interrotta da uno spegnimento. Arrivati a questo numero gli errori temporanei non vengono più ritentati e una richiesta interrotta da un crash viene segnata come fallita all'avvio successivo (🍌 e, in privato, un messaggio). Prima di allora una richiesta interrotta torna in coda dopo il backoff di `WORKER_RETRY_BACKOFF_SECONDS` e viene ripresa da sola, senza altre in parallelo. "Rimetti in coda" dalla GUI azzera il conteggio. |
| `WORKER_RETRY_BACKOFF_SECONDS` | `30` | Base del backoff esponenziale per gli errori temporanei (30, 60, 120 s, ... fino a 15 minuti, mai meno del `retry_after` di Telegram). |

#### Database e retention

| Variabile | Default | Descrizione |
|---|---|---|
| `REQUESTS_DB` | `data/requests.db` | File SQLite condiviso da bot e GUI (nel container `/app/data/requests.db`). In modalità WAL (default) deve stare su un filesystem locale; su NFS/SMB imposta `SQLITE_JOURNAL_MODE=delete`. `:memory:` solo per i test. |
| `SQLITE_JOURNAL_MODE` | `wal` | Journal di SQLite: `wal` (filesystem locale) oppure `delete` / `truncate` (rollback journal con `synchronous=FULL`) per un database su NFS/SMB, dove l'indice del WAL in memoria condivisa non è affidabile. Bot e GUI devono usare lo stesso valore. Un database già in WAL passa al rollback journal appena nessun'altra connessione è aperta. |
| `UPDATES_RETENTION_DAYS` | `14` | Giorni di log degli eventi conservati (0 = per sempre). |
| `REQUESTS_RETENTION_DAYS` | `0` | Giorni di richieste concluse conservati (0 = per sempre). Le richieste che contano ancora per `RATE_LIMITS` non vengono mai cancellate. |
| `TMP_RETENTION_HOURS` | `24` | Con `KEEP_DOWNLOADED_FILES` attivo, ore dopo cui le directory di lavoro vengono comunque rimosse dalla pulizia periodica di `TMP_DIR` (senza, le directory orfane vengono rimosse dopo 1 ora). |

#### GUI di amministrazione

| Variabile | Default | Descrizione |
|---|---|---|
| `SECRET_KEY` | obbligatorio | Chiave che firma i cookie di sessione: almeno 32 caratteri casuali (`openssl rand -hex 32`). Cambiarla chiude tutte le sessioni. |
| `ADMIN_TOKEN` | – | Token di accesso amministratore (login con token o header `Authorization: Bearer`). Necessario se OAuth non è configurato. |
| `SESSION_COOKIE_SECURE` | `auto` | `auto`: il cookie di sessione è `Secure` quando la richiesta arriva in HTTPS (direttamente o da un reverse proxy fidato, vedi `FORWARDED_ALLOW_IPS`); `true`/`false` lo forzano. |
| `SESSION_MAX_AGE_SECONDS` | `43200` (12 h) | Durata massima di una sessione della GUI (300-604800). |
| `SESSION_IDLE_TIMEOUT_SECONDS` | `7200` (2 h) | Dopo quanto tempo senza attività una sessione della GUI scade (0 = mai; 300 fino a `SESSION_MAX_AGE_SECONDS`). |
| `GUI_TRUSTED_ORIGINS` | – | Origin aggiuntive (separate da virgola, es. `https://admin.example.com`) accettate per le richieste che modificano dati e per il WebSocket, quando un proxy riscrive l'header `Host`. |
| `OAUTH_CLIENT_ID` | – | Client ID OAuth2 / OpenID Connect. |
| `OAUTH_CLIENT_SECRET` | – | Client secret OAuth2. |
| `OAUTH_SERVER_METADATA_URL` | – | URL di discovery OpenID (`.../.well-known/openid-configuration`): consigliato, ricava endpoint e JWKS. |
| `OAUTH_AUTHORIZE_URL` | – | Endpoint di autorizzazione, per provider senza discovery (es. GitHub). |
| `OAUTH_TOKEN_URL` | – | Endpoint del token. |
| `OAUTH_USERINFO_URL` | – | Endpoint userinfo. |
| `OAUTH_JWKS_URI` | – | JWKS per verificare l'id_token, se non arriva dalla discovery. |
| `OAUTH_SCOPE` | `openid profile email` | Scope richiesti al provider. |
| `OAUTH_REDIRECT_URI` | derivato dalla richiesta | URL pubblico di callback, es. `https://admin.example.com/auth`: impostalo quando la GUI è dietro un reverse proxy (senza, la console mostra un avviso di configurazione). |
| `OAUTH_ADMIN_GROUPS` | – | Gruppi del provider (separati da virgola) i cui membri sono amministratori. |
| `OAUTH_ISSUER` | – | `iss` atteso nell'id_token quando non si usa la discovery. |
| `OAUTH_ASSUME_EMAIL_VERIFIED` | `false` | Il ruolo amministratore registrato nella GUI vale solo per e-mail con `email_verified=true`. Impostalo a `true` solo per provider che non inviano quel claim ma restituiscono esclusivamente e-mail verificate (es. GitHub). Non usarlo con Microsoft Entra ID, dove il claim `email` non è verificato: lì usa `OAUTH_ADMIN_GROUPS`. |
| `OAUTH_TIMEOUT_SECONDS` | `10` | Timeout delle chiamate HTTP verso il provider OAuth (1-60). |
| `GUI_DB_POLL_SECONDS` | `1` | Ogni quanto la GUI legge il log degli eventi dal database per gli aggiornamenti live (min 0.2). |
| `GUI_REQUEUE_MAX_AGE_SECONDS` | `86400` (24 h) | "Sblocca e rimetti in coda" rimette in coda solo i link rifiutati più recenti di così. |
<!-- section:configurazione:end -->

## Note di deploy

- **Un solo processo bot per token.** Telegram consegna gli update a un solo
  consumatore (polling) o a un solo webhook, e il bot è l'unico worker della
  coda: non avviare mai due repliche. Il chart Helm rifiuta
  `replicaCount > 1` e aggiorna il bot con la strategia `Recreate`.
- **Database condiviso sullo stesso nodo.** Bot e GUI comunicano solo tramite il
  file SQLite (`REQUESTS_DB`): devono vedere lo stesso file. Con Docker Compose
  è il volume `data`; con Helm è un PVC `ReadWriteOnce` e la GUI viene
  schedulata sullo stesso nodo del bot (`podAffinity` obbligatoria su
  `kubernetes.io/hostname`). In modalità WAL (default) serve un filesystem
  locale; su NFS imposta `SQLITE_JOURNAL_MODE=delete`.
- **Accesso alla GUI.** La GUI richiede una `SECRET_KEY` robusta (chi la conosce
  può firmare sessioni da amministratore) e `ADMIN_TOKEN` oppure OAuth per il
  login. Esponila solo in HTTPS dietro un reverse proxy fidato da uvicorn
  (il cookie di sessione diventa `Secure` da solo; `SESSION_COOKIE_SECURE=true`
  lo forza); con OAuth imposta `OAUTH_REDIRECT_URI`. Le sessioni sono salvate
  nel database: l'uscita e il pulsante "Termina…" nella vista Accessi le
  chiudono davvero, anche se il cookie fosse stato copiato, e una sessione
  scade dopo `SESSION_IDLE_TIMEOUT_SECONDS` (2 ore) senza attività. Docker
  Compose pubblica le porte solo su `127.0.0.1`. Header, limiti alle
  richieste e flag di uvicorn sono descritti in
  [Sicurezza della GUI](docs/deploy.md#sicurezza-della-gui).
- **Health e metriche.** Il bot espone `/health` e `/metrics` (Prometheus) su
  `PORT` sia in polling sia in webhook; la GUI espone `/health`. Non pubblicare
  `/metrics` su Internet: in webhook instrada verso il bot solo `WEBHOOK_PATH`.
- **Webhook.** `MODE=webhook` con `WEBHOOK_URL` HTTPS pubblico che arriva al
  servizio del bot su `WEBHOOK_PATH`; Telegram autentica le richieste con
  `WEBHOOK_SECRET`. In tutti gli altri casi il polling è più semplice.
- **yt-dlp aggiornato.** I siti cambiano spesso: aggiorna l'immagine quando esce
  una nuova versione di yt-dlp (Renovate apre le PR in automatico).
- **Uscita da una VPN (opzionale).** Il chart (`vpn.enabled`) e due file di
  Compose aggiungono un sidecar WireGuard (ad esempio ProtonVPN Free) perché i
  download non partano dall'indirizzo del cluster: in modalità `proxy` passano
  dalla VPN solo i download, in modalità `full` tutto il traffico del bot con
  kill switch. Guida in [docs/vpn.md](docs/vpn.md).

Altre guide: [utilizzo](docs/usage.md), [deploy](docs/deploy.md),
[OAuth](docs/oauth.md), [sviluppo e test in locale](docs/local-testing.md),
[immagini e release](docs/ghcr.md), [VPN in uscita](docs/vpn.md),
[contribuire](CONTRIBUTING.md).

## Sviluppo

```bash
pip install -r requirements.txt -r requirements-dev.txt
npm ci                                # facoltativo: commitlint per l'hook commit-msg
pre-commit install && pre-commit install --hook-type pre-push --hook-type commit-msg
REQUESTS_DB=/tmp/smr-tests/requests.db python -m pytest -q   # i test dei media richiedono ffmpeg
```

Commit nel formato [Conventional Commits](https://www.conventionalcommits.org/);
dettagli in [CONTRIBUTING.md](CONTRIBUTING.md).

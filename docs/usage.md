# Utilizzo

## Preparare il bot

1. Crea il bot con [@BotFather](https://t.me/BotFather) (`/newbot`) e copia il
   token: è il valore di `BOT_TOKEN`.
2. Per usarlo nei gruppi disattiva la **privacy mode** (`/setprivacy` →
   *Disable*): con la privacy mode attiva un bot non riceve i normali messaggi
   dei gruppi. Dopo averla cambiata, rimuovi e riaggiungi il bot ai gruppi in
   cui era già presente. In alternativa rendi il bot amministratore del gruppo.
3. Avvia il bot (vedi [Deploy](deploy.md)): in polling non serve esporre nulla
   su Internet.

## Cosa fa con un link

Il bot guarda il testo e le didascalie di ogni messaggio:

- riconosce i link scritti nel testo, quelli "nascosti" dietro una parola
  (text link), quelli senza `https://` (`youtu.be/...`) e ignora la
  punteggiatura finale (`guarda https://youtu.be/ID.`);
- elimina i duplicati nello stesso messaggio (`youtu.be/ID` e
  `youtube.com/watch?v=ID` sono lo stesso video);
- ignora i link a Telegram;
- risolve i link brevi di condivisione (`fb.watch`, `v.redd.it`, link
  `/share/` di Facebook e Instagram, link `/s/` di Reddit, `pin.it`,
  `snapchat.com/t/`, `on.soundcloud.com`, `b23.tv`, `v.douyin.com`,
  `xhslink.com`, `t.co`, `lnkd.in`) e gli shortener generici (`bit.ly`,
  `tinyurl.com`, `is.gd`, `t.ly`, `cutt.ly`, `ow.ly`, `buff.ly`, `rebrand.ly`,
  `shorturl.at`). Il bot contatta solo il servizio del link breve e mai il
  sito di destinazione, che viene controllato come ogni altro link;
- estrae il link vero da quelli "incartati": risultati di Google
  (`google.com/url?q=`), link nelle descrizioni di YouTube, link esterni di
  Facebook, Messenger, Instagram e Threads, Reddit, VK, Tumblr, LinkedIn,
  DuckDuckGo e le Safe Links di Outlook;
- riporta al sito originale i mirror usati per le anteprime (`fxtwitter.com`,
  `vxtwitter.com`, `fixupx.com`, `xcancel.com` e Nitter, `kkinstagram.com`,
  `ddinstagram.com`, `vxtiktok.com`, `rxddit.com`, `fxbsky.app`, ...) e i
  vecchi formati di TikTok (`m.tiktok.com/v/<id>.html`, `/embed/v2/<id>`);
- accetta il link solo se un estrattore dedicato di yt-dlp lo riconosce, quindi
  ogni sito supportato da yt-dlp funziona (con i limiti del sito stesso);
- rifiuta profili, canali e playlist: va mandato il link del singolo post
  (`ALLOW_COLLECTION_LINKS=true` li accetta, pubblicando i primi
  `MAX_ITEMS_PER_LINK` elementi);
- rifiuta i siti esclusi dall'amministratore (`ALLOWED_PROVIDERS`,
  `BLOCKED_PROVIDERS`) e quelli che yt-dlp segnala come non funzionanti.

Se un messaggio viene modificato vengono elaborati solo i link nuovi.

Per ogni link accettato il bot mette la reazione 👀 sul messaggio, scarica il
media, lo converte se serve (MP4 H.264/AAC entro `TELEGRAM_MAX_FILE_SIZE`) e lo
invia in risposta al messaggio: video, audio, foto, oppure un album per i
post con più media. Di Instagram si scaricano anche i post di sole foto e i
caroselli: una foto viene inviata come foto, un carosello come album con foto e
video insieme (al massimo 10 elementi per album, `MAX_ITEMS_PER_LINK` in tutto).
Le foto restano nel formato originale se sono JPEG o PNG ed entrano nei limiti
di Telegram (10 MB, larghezza + altezza fino a 10000 px). Altrimenti vengono
convertite in JPEG. Se Telegram rifiuta ancora la foto, la manda come
documento. La reazione diventa 🏆 a lavoro finito o 🍌 in caso di errore. Se il
messaggio originale è stato cancellato nel frattempo, il media viene inviato lo
stesso.

## Chat private e gruppi

Nelle **chat private** il bot spiega sempre cosa succede (in italiano):

- link non supportato: risposta con l'elenco dei principali siti supportati
  (configurabile con `UNSUPPORTED_LINK_REPLY`);
- link rifiutato per rate limit, per troppe richieste in coda o perché
  duplicato: messaggio con il motivo e, per il rate limit, quando riprovare;
- errore: contenuto privato o che richiede il login, rimosso, bloccato nel
  paese, diretta, troppo lungo, troppo grande, nessun video nel post, ...

Nei **gruppi e nei canali** il bot scrive il meno possibile, per non
disturbare:

- i link non supportati vengono ignorati (salvo
  `UNSUPPORTED_LINK_REPLY=always`) e i link rifiutati (rate limit, coda,
  duplicati) non ricevono messaggi;
- gli errori sono indicati dalla reazione 🍌, tranne "troppo grande" (vedi
  [Limiti](#limiti)): il bot risponde con il motivo e il link originale, così
  il contenuto si può aprire lo stesso.

Se Telegram rifiuta le reazioni (reazioni disattivate o limitate nella chat,
messaggio originale già cancellato), in qualsiasi chat, gruppi compresi, il bot
risponde al link con "In lavorazione 👀": il messaggio viene cancellato quando
il media arriva e diventa la spiegazione dell'errore se la richiesta fallisce.
Dopo un rifiuto il bot non riprova le reazioni in quella chat per
`REACTION_DISABLE_SECONDS` (5 minuti).

Gli avvisi ripetuti alla stessa chat sono limitati
(`NOTIFY_RATE_THROTTLE_SECONDS`, `NOTIFY_DUPLICATE_THROTTLE_SECONDS`).

## Limiti

| Limite | Default | Variabile |
|---|---|---|
| Dimensione di un upload | 50 MB (fino a 2 GB con un Bot API server locale) | `TELEGRAM_MAX_FILE_SIZE`, `TELEGRAM_API_BASE` |
| Dimensione scaricata prima della compressione | 500 MB | `MAX_DOWNLOAD_BYTES` |
| Durata | 1 ora (le dirette non sono supportate) | `MAX_DURATION_SECONDS` |
| Media per post multiplo | 10 (un album) | `MAX_ITEMS_PER_LINK` |
| Rate limit per chat | 1 ogni 10 s, 3 al minuto, 5 all'ora, 20 ogni 30 giorni | `RATE_LIMITS` |
| Attesa massima di un link accodato per rate limit | 2 minuti | `RATE_LIMIT_MAX_DEFER_SECONDS` |
| Richieste in coda o in lavorazione per chat | 3 | `MAX_PENDING_PER_CHAT` |
| Finestra anti-duplicati (stessa chat, stesso link) | 90 minuti | `DUPLICATE_WINDOW_SECONDS` |

Come funziona il rate limit: quando un link arriva e le finestre della chat sono
piene, il bot calcola il prossimo momento libero. Se è entro
`RATE_LIMIT_MAX_DEFER_SECONDS` il link viene accettato e messo in coda per quel
momento (verrà elaborato da solo); altrimenti viene rifiutato con l'indicazione
di quando riprovare. I link rifiutati non consumano quota e non bloccano gli
altri link della chat. Gli amministratori possono azzerare i limiti di una chat
dalla GUI.

Alcuni contenuti funzionano solo con un account: per quelli serve un file di
cookie esportato dal browser (`YTDLP_COOKIES_PATH`, vedi [Deploy](deploy.md)).
Con yt-dlp 2026.11.23 non sono supportati, ad esempio, Threads e i post di sole
foto di TikTok. Le foto dei post degli altri siti (per esempio X) non vengono
pubblicate: yt-dlp ne fornisce solo i video.

## GUI di amministrazione

La console ha una barra in alto (ricerca, stato del worker e degli
aggiornamenti in tempo reale, aggiorna, tema, modalità riservata, utente), un
menu laterale (un pannello a scomparsa sul telefono) e queste sezioni:

| Sezione | A cosa serve |
|---|---|
| **Panoramica** | Lo stato del servizio (worker, coda, chat bloccate, connessione), l'elenco "Da controllare" e i numeri del periodo (24 ore, 7 o 30 giorni) con il confronto con il periodo precedente, i grafici e la durata mediana. |
| **Coda** | I job in esecuzione con la fase (analisi, download, conversione, invio), le richieste in coda e differite (annullabili una per una o in blocco) e quelle da riprovare. |
| **Richieste** | Tutte le richieste, con filtri per stato, sito, tipo di contenuto, errore, chat e date (conservati nell'indirizzo, che si può condividere), ordinamento, selezione multipla per rimettere in coda o annullare ed esportazione CSV/JSON. |
| **Chat e limiti** | Ogni chat con i suoi numeri e lo stato del limite di frequenza; sblocco di una chat o di tutte, con o senza rimessa in coda dei link rifiutati. |
| **Attività** | Il registro: chi ha fatto cosa e quando (azioni amministrative, accessi, richieste, limiti, manutenzione). |
| **Accessi** | La tua sessione, le sessioni attive (anche quelle concluse) da terminare, gli utenti e i loro ruoli. |
| **Sistema** | Versioni, avvisi di configurazione, impostazioni di accesso, limiti effettivi, impostazioni del bot, preferenze della console e pulizia dello storico. |

Grafici, filtro "Sito", dettaglio delle chat ed esportazione raggruppano le
richieste per **sito**: tutti i link di un sito contano insieme, qualunque
estrattore di yt-dlp li abbia riconosciuti (per esempio TikTok e i link
`vm.tiktok.com`, YouTube, gli Shorts, `youtu.be` e le clip). Un sito che yt-dlp
non conosce compare con il suo dominio (`example.com`), un link non valido come
"Sito non riconosciuto". Le richieste registrate dalle versioni precedenti alla
v0.9.0 ricevono il sito all'avvio del bot e della console (in background, una
volta sola). Il grafico "Tipi di contenuto" conta solo le richieste consegnate;
quelle consegnate da versioni che non registravano il tipo sono "Non
registrato". Il dettaglio di una richiesta mostra anche l'estrattore usato.

Il dettaglio di una richiesta (con il motivo di un errore, l'azione consigliata e
la cronologia) e quello di una chat si aprono in un pannello laterale e hanno un
indirizzo proprio (per esempio `#/requests?request=123`).

Scorciatoie: `/` porta alla ricerca (accetta `#123` per una richiesta,
`chat:-100…` o un id negativo per una chat, qualsiasi altro testo cerca tra le
richieste); `Esc` chiude pannelli, finestre e menu. Il tema (chiaro, scuro o
automatico) e la modalità riservata (sfoca i dati personali quando condividi lo
schermo; non è una protezione) restano salvati nel browser.

Le azioni distruttive chiedono conferma (per le più pericolose bisogna scrivere
una parola, per esempio `ELIMINA`). Ogni azione è una scrittura nel database: il
bot la vede al controllo successivo della coda (`WORKER_POLL_SECONDS`).

Accesso:

- **token**: imposta `ADMIN_TOKEN` e accedi con il token dalla pagina di login;
  negli script usa l'header `Authorization: Bearer <token>` per le API della
  GUI. Non mettere mai il token negli URL (finirebbe nei log e nella
  cronologia del browser).
- **OAuth2 / OpenID Connect**: vedi [OAuth](oauth.md).

La GUI richiede sempre una `SECRET_KEY` robusta (firma i cookie di sessione).
Servita in HTTPS il cookie diventa `Secure` da solo (`SESSION_COOKIE_SECURE=auto`,
il default, quando uvicorn si fida del reverse proxy); `true` lo forza.
Le sessioni sono salvate nel database: l'uscita le termina davvero e dalla
sezione Accessi puoi vedere le sessioni attive e chiuderle (anche tutte tranne
la tua).

Tutti i file della console (Bootstrap, Bootstrap Icons, Chart.js compresi) sono
serviti dalla GUI stessa: il browser non contatta nessun altro sito.

## Health check e metriche

- `GET /health` sul bot (porta `PORT`, default 8080) e sulla GUI.
- `GET /metrics` sul bot: metriche Prometheus (prefisso
  `telegram_downloader_`: link elaborati, download falliti, file inviati, file
  troppo grandi, ...). Va raccolto all'interno della rete, non esposto su
  Internet (il chart offre un `ServiceMonitor`).

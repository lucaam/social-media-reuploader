# Configurazione

Tutte le impostazioni sono variabili d'ambiente, lette una sola volta
all'avvio da `src/config.py` (le credenziali della GUI dal processo della GUI).
Un valore non valido non blocca l'avvio: viene usato il default e il problema
compare nei log all'avvio.

- **Docker / Docker Compose**: variabili del container (`environment:` o file
  `.env`, vedi `examples/docker-compose.env.example`).
- **Helm**: mappa `env` di `values.yaml`, passata sia al bot sia alla GUI;
  numeri, booleani e liste vengono resi come stringhe (`52428800`, `true`,
  `youtube,tiktok`). `null` significa "default dell'applicazione". Il chart
  imposta da solo `PORT` e `REQUESTS_DB` e prende i segreti (`BOT_TOKEN`,
  `WEBHOOK_SECRET`, `SECRET_KEY`, `ADMIN_TOKEN`, `OAUTH_CLIENT_SECRET`) dai
  Secret: vedi [Deploy](deploy.md).

<!-- readme-section: configurazione -->

## Fallback senza cookie: come funziona

Molti server ricevono da TikTok e da Instagram un muro di login anche per i
contenuti pubblici. Senza cookie il bot prova allora le pagine pubbliche del
sito (`TIKTOK_FALLBACK`, `INSTAGRAM_FALLBACK`, attivi di default):

- **TikTok**: l'API del player (`/player/api/v1/items`), la stessa del player
  incorporabile. I link brevi (`vm.tiktok.com`, `vt.tiktok.com`,
  `tiktok.com/t/`) vengono risolti leggendo il redirect, solo verso tiktok.com.
- **Instagram**: la pagina del post, poi la pagina embed del post.

Quando entra in gioco:

- yt-dlp senza cookie si ferma su un muro di login ("login required",
  "rate-limit reached or login required") o non trova media;
- gli **slideshow di foto di TikTok**, che yt-dlp non sa scaricare (vede solo
  la musica): il fallback li usa sempre, anche con i cookie configurati,
  perché non invia mai cookie. Le foto (fino a 35, anche con
  `MAX_ITEMS_PER_LINK` più basso: il limite non vale per gli slideshow) vengono
  pubblicate in album consecutivi da 10, poi la musica come audio separato;
- dopo un muro di login di TikTok il bot va direttamente al fallback per 30
  minuti, senza riprovare yt-dlp a ogni link (solo TikTok).

Non entra in gioco per contenuti rimossi, bloccati nel paese, dirette, troppo
lunghi o troppo grandi, siti disattivati e timeout; con i cookie configurati
solo se `FALLBACK_WITH_COOKIES=true`. Se il fallback non riesce resta l'errore
di yt-dlp. Nella console la richiesta dice quale metodo l'ha servita
("Servita da"), e i log riportano una riga
`Fallback for <url>: yt-dlp=<codice>, backend=<nome>, outcome=<esito>`; la
metrica `telegram_downloader_fallback_attempts_total` conta i tentativi per
piattaforma, metodo ed esito.

Limiti:

- TikTok: solo video H.264, di solito tra 540p e 720p (il profilo H.264 più
  grande entro i limiti di dimensione e `TRANSCODE_MAX_SIDE`; niente HEVC, che
  Telegram non riproduce ovunque).
- Instagram: i post riservati agli utenti registrati (privati, con limiti di
  età, di account bloccati) restano inaccessibili senza cookie.
- Al massimo `FALLBACK_RATE_LIMIT` richieste al minuto per piattaforma e
  `FALLBACK_TIMEOUT` secondi per link: oltre il limite il fallback non viene
  provato e resta l'errore di yt-dlp.
- Le pagine dei siti cambiano senza preavviso: un metodo può smettere di
  funzionare finché il bot non viene aggiornato (la metrica e la console lo
  mostrano).

Termini d'uso e privacy: il fallback legge le stesse pagine pubbliche che un
browser senza account riceve, senza cookie né credenziali, con lo user agent di
yt-dlp (`YTDLP_USER_AGENT`) o di un browser e lo stesso proxy di yt-dlp
(`YTDLP_PROXY` o, senza, `HTTPS_PROXY`/`ALL_PROXY`; se è SOCKS il fallback
resta spento). Gli URL firmati dei media non vengono mai salvati nel database.
Le condizioni d'uso di TikTok e Instagram non permettono lo scraping
automatizzato: valuta se usarlo e, in caso, disattivalo con
`TIKTOK_FALLBACK=false` / `INSTAGRAM_FALLBACK=false`. Ripubblica solo contenuti
che hai il diritto di condividere.

# Deploy

Un'unica immagine contiene bot e GUI:
`ghcr.io/lucaam/social-media-reuploader:<versione>` (linux/amd64 e
linux/arm64). Comprende ffmpeg/ffprobe, yt-dlp con `curl_cffi`
(impersonation), `yt-dlp-ejs` e il runtime JavaScript `deno` usato per
YouTube. Gira come utente non privilegiato (uid/gid 1000) e funziona anche con
il filesystem root in sola lettura: le uniche cartelle scritte sono `/app/data`
(database) e `/tmp` (download e cache).

| Processo | Comando | Porta |
|---|---|---|
| bot | `python -m src.bot` (default dell'immagine) | `PORT`, default 8080: `/health`, `/metrics`, in webhook `WEBHOOK_PATH` |
| GUI | `uvicorn src.gui:app --host 0.0.0.0 --port 8081 --no-server-header --ws-max-size 65536` | 8081: GUI e `/health` |

Regole valide per ogni deploy:

1. **Un solo bot per token**: mai due repliche o due container del bot con lo
   stesso `BOT_TOKEN`.
2. **Bot e GUI condividono lo stesso file SQLite** (`REQUESTS_DB`) sullo stesso
   host/nodo. In modalità WAL (default) serve un filesystem locale: l'indice
   del WAL in memoria condivisa non è affidabile su NFS o SMB. Se il database
   sta su NFS/SMB imposta `SQLITE_JOURNAL_MODE=delete` (rollback journal); un
   database già in WAL passa al rollback journal appena nessun'altra
   connessione è aperta.
3. **La GUI va protetta**: `SECRET_KEY` robusta, `ADMIN_TOKEN` o OAuth, HTTPS
   (il resto lo fa la GUI: vedi [Sicurezza della GUI](#sicurezza-della-gui)).

## Docker

```bash
docker volume create smr-data
docker run -d --name smr-bot --restart unless-stopped --stop-timeout 75 \
  -e BOT_TOKEN="$BOT_TOKEN" \
  -v smr-data:/app/data \
  -p 127.0.0.1:8080:8080 \
  ghcr.io/lucaam/social-media-reuploader:latest

docker run -d --name smr-gui --restart unless-stopped \
  -e SECRET_KEY="$(openssl rand -hex 32)" -e ADMIN_TOKEN="$ADMIN_TOKEN" \
  -e SESSION_COOKIE_SECURE=false -e PORT=8081 \
  -v smr-data:/app/data \
  -p 127.0.0.1:8081:8081 \
  ghcr.io/lucaam/social-media-reuploader:latest \
  uvicorn src.gui:app --host 0.0.0.0 --port 8081 --no-server-header --ws-max-size 65536
```

`PORT=8081` serve solo all'HEALTHCHECK dell'immagine, che controlla `$PORT`.
I due flag finali tolgono l'header `server` e limitano i messaggi WebSocket a
64 KiB (vedi [Flag di uvicorn](#flag-di-uvicorn)).
Per una versione precisa sostituisci `latest` con il numero di release.

`--stop-timeout 75`: allo stop Docker manda SIGTERM e, dopo 10 secondi se non
indicato, SIGKILL. Il bot aspetta fino a `WORKER_SHUTDOWN_TIMEOUT` (30 s) le
richieste in corso e poi concede 15 secondi a quelle annullate per tornare in
coda; un upload interrotto da SIGKILL viene segnato come fallito e non viene
più inviato. Tieni il timeout ad almeno `WORKER_SHUTDOWN_TIMEOUT` + 45 secondi.
Dietro un reverse proxy aggiungi alla GUI `-e FORWARDED_ALLOW_IPS=<indirizzo del
proxy>` (vedi sotto).

## Docker Compose

`docker-compose.yml` avvia bot e GUI con il volume `data` condiviso e
`REQUESTS_DB=/app/data/requests.db` in entrambi:

```bash
cp examples/docker-compose.env.example .env   # BOT_TOKEN, SECRET_KEY, ADMIN_TOKEN
docker compose up -d --build
docker compose logs -f bot
```

- `BOT_TOKEN` e `SECRET_KEY` sono obbligatorie: senza, Compose non parte. La
  GUI si ferma all'avvio anche senza `ADMIN_TOKEN` o una configurazione OAuth
  completa.
- Le porte sono pubblicate solo su `127.0.0.1` (`BIND_ADDRESS` per cambiarlo):
  per esporre la GUI usa un reverse proxy con HTTPS (con `FORWARDED_ALLOW_IPS`
  il cookie di sessione diventa `Secure` da solo; `SESSION_COOKIE_SECURE=true`
  lo forza).
- Dietro il reverse proxy imposta nel file `.env` anche `FORWARDED_ALLOW_IPS`
  con l'indirizzo da cui il proxy si collega alla GUI (è quello che compare nei
  log di accesso della GUI; con il proxy sullo stesso host e le porte su
  `127.0.0.1` è il gateway della rete di Compose:
  `docker network inspect social-media-reuploader_default --format '{{(index .IPAM.Config 0).Gateway}}'`).
  Senza, uvicorn ignora gli header `X-Forwarded-*` e tutti i client sembrano il
  proxy: dieci token sbagliati in 5 minuti, inviati da chiunque, bloccano il
  login con token per tutti. Evita `*`, che si fida anche di un
  `X-Forwarded-For` scritto dal client.
- Il bot ha `stop_grace_period: 75s`: allo stop (`docker compose down`,
  `restart`, `up -d` dopo una build) le richieste in corso possono finire. Se
  aggiungi `WORKER_SHUTDOWN_TIMEOUT` all'`environment`, tieni
  `stop_grace_period` ad almeno quel valore + 45 secondi.
- Le altre impostazioni (tabella in [Configurazione](configuration.md)) si
  aggiungono nel file `.env`; quelle non elencate in `docker-compose.yml` vanno
  aggiunte anche alla sezione `environment`.
- Cookie per i siti che richiedono il login: monta il file in sola lettura e
  imposta `YTDLP_COOKIES_PATH` (esempio commentato nel file).
- Per far uscire i download da una VPN WireGuard ci sono
  `docker-compose.vpn-proxy.yml` (solo i download) e
  `docker-compose.vpn-full.yml` (tutto il traffico del bot): vedi
  [VPN in uscita](vpn.md#docker-compose).

## Kubernetes con Helm

Ogni release pubblica il chart su GHCR come artefatto OCI, con la stessa
versione dell'immagine: il chart `X.Y.Z` installa l'immagine `X.Y.Z`
(`image.tag` vuoto vuol dire `appVersion`).

```bash
kubectl create namespace smr
kubectl -n smr create secret generic smr-bot --from-literal=BOT_TOKEN='<token>'
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --set secret.name=smr-bot
```

- `<versione>` è una [release](https://github.com/lucaam/social-media-reuploader/releases)
  (ad esempio `0.9.0`): fissala per deploy riproducibili; senza `--version`
  Helm installa l'ultima.
- `helm show values oci://ghcr.io/lucaam/charts/social-media-reuploader --version <versione>`
  mostra tutti i valori con i loro commenti.
- Il `.tgz` allegato a ogni release GitHub è lo stesso chart. Firme e
  provenienza si verificano come in [Immagini e release](ghcr.md#verificare-firme-e-provenienza).
- Il chart nella cartella `charts/` del repository serve solo per sviluppo e
  test: ha la versione segnaposto `0.0.0` (le versioni le assegna il workflow
  di release) e nessuna immagine `0.0.0` esiste, quindi va installato con
  un'immagine esplicita, ad esempio
  `helm upgrade --install smr charts/social-media-reuploader --set image.tag=<versione> ...`
  (le note di Helm lo ricordano). Il chart di `main` può richiedere funzioni
  di un'immagine non ancora pubblicata.

Cosa viene creato:

- **Deployment del bot**: 1 replica (il chart rifiuta `replicaCount > 1`;
  `0` ferma il bot), strategia `Recreate` (il vecchio pod si ferma prima che
  parta il nuovo), probe di avvio e liveness su `/health` e di readiness su
  `/ready`, `WORKER_SHUTDOWN_TIMEOUT` pari al grace
  period meno 45 secondi (minimo 0: small 60 → 15, medium 180 → 135, large
  300 → 255), emptyDir con `sizeLimit` su `/tmp` per download e conversioni.
  I 45 secondi servono al resto dell'arresto dopo quel timeout: smettere di
  ricevere gli aggiornamenti, attendere gli handler in corso (10 s), lasciare
  alle richieste annullate 15 secondi per tornare in coda, inviare gli avvisi
  e fermare i task in background, come la regola dello stop timeout di Docker.
- **PVC del database** (`<release>-social-media-reuploader-data`,
  `ReadWriteOnce`, 1Gi): abilitato di default e conservato da `helm uninstall`
  (`helm.sh/resource-policy: keep`).
- **Deployment della GUI** sullo stesso nodo del bot (`podAffinity`
  obbligatoria su `kubernetes.io/hostname`, perché il volume è
  `ReadWriteOnce`), con uvicorn dietro proxy (`--proxy-headers`,
  `--forwarded-allow-ips` da `gui.forwardedAllowIps`) e con
  `--no-server-header --ws-max-size 65536`; `gui.extraArgs` aggiunge altri
  argomenti.
- **Secret della GUI** (`<release>-social-media-reuploader-gui-secret`) con
  `SECRET_KEY` e, senza OAuth, `ADMIN_TOKEN` generati una volta e mantenuti
  agli upgrade:

  ```bash
  kubectl -n smr get secret smr-social-media-reuploader-gui-secret \
    -o jsonpath='{.data.ADMIN_TOKEN}' | base64 -d; echo
  kubectl -n smr port-forward svc/smr-social-media-reuploader-gui 8081:8081
  ```

- Service del bot (porta 80 → `http`) e della GUI (porta `gui.port`),
  ServiceAccount senza token dell'API montato.

Tutti i container girano come uid 1000, senza capability, con
`readOnlyRootFilesystem` e profilo seccomp `RuntimeDefault`.

!!! note "GitOps con `helm template` (Argo CD)"
    I valori generati usano `lookup`, che con `helm template` non vede il
    cluster: a ogni render cambierebbero. Imposta `gui.secrets.secretKey` e
    `gui.secrets.adminToken` oppure usa `gui.existingSecret`. Flux usa
    l'SDK di Helm e non ha questo problema.

### Segreti

- **Token del bot**: `secret.name` punta a un Secret esistente (chiave
  `secret.botTokenKey`, default `BOT_TOKEN`; facoltativa la chiave
  `secret.webhookSecretKey`, default `WEBHOOK_SECRET`). In alternativa
  `--set-string secret.botToken=...` fa creare il Secret al chart (il valore
  resta comunque nei dati della release Helm). Il token non finisce mai in
  chiaro nello spec del pod.
- **GUI**: `gui.existingSecret` per un Secret già presente (gestito con
  SealedSecrets, External Secrets, SOPS...) con le chiavi `SECRET_KEY`,
  `ADMIN_TOKEN`, `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, ... caricate con
  `envFrom`; altrimenti i valori di `gui.secrets.*` finiscono nel Secret creato
  dal chart.

```bash
kubectl -n smr create secret generic smr-gui \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=OAUTH_CLIENT_ID='<client-id>' \
  --from-literal=OAUTH_CLIENT_SECRET='<client-secret>' \
  --from-literal=OAUTH_SERVER_METADATA_URL='https://idp.example.com/.well-known/openid-configuration' \
  --from-literal=OAUTH_REDIRECT_URI='https://admin.example.com/auth' \
  --from-literal=OAUTH_ADMIN_GROUPS='admins'
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --set secret.name=smr-bot --set gui.existingSecret=smr-gui
```

Impostazioni della GUI che non sono segreti (es. `SESSION_COOKIE_SECURE`) vanno
in `gui.env`. Il chart rifiuta segreti in chiaro in `env` e `gui.env`.

### Impostazioni

La mappa `env` di `values.yaml` elenca tutte le impostazioni con il loro
default; viene passata al bot e alla GUI:

```yaml
env:
  MODE: polling
  MAX_PENDING_PER_CHAT: 3
  RATE_LIMITS: "1/10,3/60,5/3600,20/30d"
  ALLOWED_PROVIDERS: [youtube, tiktok, instagram]
  UNSUPPORTED_LINK_REPLY: private
```

Numeri, booleani e liste diventano stringhe (`TELEGRAM_MAX_FILE_SIZE: 52428800`
diventa `"52428800"`); `null` lascia il default dell'applicazione. Per variabili
con `valueFrom` usa `extraEnv`, per interi Secret o ConfigMap `extraEnvFrom`.

### Esporre la GUI

Ingress (o Gateway API) instradano verso la GUI:

```yaml
ingress:
  enabled: true
  className: nginx
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt
  hosts:
    - host: admin.example.com
      paths:
        - path: /
          service: gui
  tls:
    - secretName: admin-example-tls
      hosts: [admin.example.com]
gui:
  env:
    SESSION_COOKIE_SECURE: true
```

Con Gateway API:

```yaml
gatewayApi:
  enabled: true
  gatewayName: shared-gateway
  gatewayNamespace: gateway-system
  sectionName: https
  hosts: [admin.example.com]
  paths:
    - path: /
      service: gui
```

`gui.forwardedAllowIps` (default `"*"`) indica a uvicorn da quali indirizzi
fidarsi degli header `X-Forwarded-*`: va bene finché il Service della GUI è
raggiungibile solo dentro il cluster; altrimenti limitalo agli indirizzi
dell'ingress controller.

### Modalità webhook

```yaml
env:
  MODE: webhook
  WEBHOOK_URL: https://bot.example.com/webhook
  WEBHOOK_PATH: /webhook
ingress:
  enabled: true
  hosts:
    - host: bot.example.com
      paths:
        - path: /webhook
          service: bot
```

Instrada verso il bot solo `WEBHOOK_PATH`, mai `/` (esporrebbe `/metrics`). Il
chart rifiuta `MODE=webhook` senza `WEBHOOK_URL`. Telegram autentica le
richieste con `WEBHOOK_SECRET` (dal Secret del bot, oppure derivato dal token).

### Cookie per i siti con login

Molti siti rifiutano i download anonimi da gran parte degli IP dei server,
anche per contenuti pubblici: **Reddit**, **TikTok** e spesso **Facebook**
richiedono i cookie come Instagram. Senza cookie il bot risponde che il sito
richiede l'accesso con un account e che il bot non ne ha uno configurato (con
i cookie configurati: che il contenuto è privato o richiede l'accesso). Per
TikTok e Instagram il bot prova prima il fallback senza cookie (vedi
[Configurazione](configuration.md#fallback-senza-cookie-come-funziona)), che
però non apre i post privati o con limiti di età e per TikTok si ferma a video
H.264, di solito tra 540p e 720p.

```bash
kubectl -n smr create secret generic smr-cookies --from-file=cookies.txt
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --reuse-values --set ytdlpCookies.existingSecret=smr-cookies
```

Il file viene montato in sola lettura in
`/etc/social-media-reuploader/cookies/cookies.txt` e `YTDLP_COOKIES_PATH` punta
lì; yt-dlp lavora su una copia per ogni richiesta. Per montaggi diversi ci sono
`extraVolumes` / `extraVolumeMounts`.

#### Ottenere il `cookies.txt` (es. TikTok)

yt-dlp non fa il login con utente e password: usa i cookie di una sessione già
aperta in un browser. Esempio con TikTok:

1.  Crea un profilo del browser dedicato al bot e accedi a tiktok.com con un
    **account secondario**. Chi ha il file controlla l'account, e TikTok può
    limitare gli account usati da script. Nello stesso profilo accedi anche agli
    altri siti che servono (Instagram, ...): il file è uno solo per tutti.
2.  Esporta i cookie in formato Netscape con un'estensione che lavora in locale,
    «Get cookies.txt LOCALLY» (Chrome/Firefox) o «cookies.txt» (Firefox), dalla
    pagina di tiktok.com. In alternativa usa yt-dlp sul PC: esporta tutti i
    cookie del profilo, quindi usa il profilo dedicato. Su Windows yt-dlp non
    riesce a leggere i cookie di Chrome: usa Firefox.

    ```bash
    yt-dlp --cookies-from-browser "firefox:<profilo>" --cookies cookies.txt \
      --skip-download "https://www.tiktok.com/@<utente>/video/<id>"
    ```

3.  Chiudi la finestra **senza fare logout**: il logout invalida la sessione e
    quindi anche il file.
4.  Prova il file con l'immagine del bot (yt-dlp riscrive il file per
    aggiornare i cookie, quindi la cartella non è montata in sola lettura):

    ```bash
    docker run --rm --user "$(id -u)" -v "$PWD:/w" -w /w --entrypoint yt-dlp \
      ghcr.io/lucaam/social-media-reuploader:<versione> --cookies cookies.txt \
      --simulate "https://www.tiktok.com/@<utente>/video/<id>"
    ```

5.  Crea il Secret come sopra (con Docker Compose, il mount commentato in
    `docker-compose.yml`). Quando la sessione scade, il bot risponde che il
    contenuto richiede l'accesso e lo scrive nei log: esporta di nuovo il file.
    Con Kubernetes basta aggiornare il Secret: il kubelet aggiorna il file
    montato entro un paio di minuti e il bot lo rilegge a ogni richiesta. Con
    Docker Compose esegui `docker compose restart bot`: il bind mount di un
    singolo file sostituito mostra ancora quello vecchio.

Il file dà accesso all'account: tienilo con permessi `600` e fuori dai commit
(`cookies.txt` è in `.gitignore`).

### Amministratori del bot e accessi

Per default il bot chiede l'approvazione per ogni nuovo utente e ogni nuovo
gruppo ([Accesso al bot](usage.md#accesso-al-bot)). Le richieste si gestiscono
dalla console (vista *Autorizzazioni*) o da Telegram, dagli amministratori del
bot. Per averne uno subito, metti il tuo ID Telegram (lo scrive il bot a chi
non è autorizzato) nella mappa `env`:

```yaml
env:
  BOT_ADMIN_IDS: "123456789"
  # facoltativi, sono i default: la console e /criteri li cambiano
  ACCESS_PRIVATE_POLICY: approval
  ACCESS_GROUP_POLICY: approval
  ACCESS_PENDING_GROUPS: stay
```

In alternativa genera dalla console un codice di abbinamento e manda
`/abbina <codice>` al bot in privato. Gli amministratori ricevono le richieste
solo se hanno avviato una chat con il bot.

### Uscita da una VPN

Con `vpn.enabled: true` il pod del bot ha un sidecar WireGuard e i download
escono dall'indirizzo del server VPN (ad esempio ProtonVPN Free) invece che da
quello del cluster. `vpn.mode: proxy` (default) fa passare dalla VPN solo
yt-dlp, il fallback senza cookie e la risoluzione dei link, senza privilegi;
`vpn.mode: full` usa gluetun e fa passare tutto il traffico del bot con kill
switch, ma richiede Pod Security `privileged`. La configurazione WireGuard sta
in un Secret che crei tu. Passi, verifiche e problemi frequenti in
[VPN in uscita](vpn.md).

### Persistenza e scheduling

- Il PVC è `ReadWriteOnce`: lo usano due pod, quindi devono stare sullo stesso
  nodo. La GUI ha una `podAffinity` obbligatoria verso il bot; il bot preferisce
  il nodo della GUI, così dopo un riavvio il volume resta collegabile.
- Se il bot ha `replicaCount: 0`, la GUI resta `Pending` (non c'è un bot
  accanto a cui partire).
- `db.pvc.existingClaim` usa un PVC già esistente; `db.pvc.storageClass` sceglie
  la StorageClass (`"-"` per nessuna). Con local-path (k3s) il volume vincola
  già entrambi i pod al nodo.
- Senza GUI (`gui.enabled: false`) si può disattivare il PVC
  (`db.pvc.enabled: false`): il database finisce in un emptyDir e si perde con
  il pod. Con la GUI abilitata il PVC è obbligatorio.

### Risorse

`resourceProfile` sceglie richieste e limiti del bot:

| Profilo | CPU req/limit | Memoria req/limit | Ephemeral storage req/limit | `/tmp` (sizeLimit) | Grace period | Uso |
|---|---|---|---|---|---|---|
| `small` | 100m / 300m | 256Mi / 512Mi | 512Mi / 3Gi | 2Gi | 60 s | clip brevi |
| `medium` (default) | 200m / 1000m | 512Mi / 1Gi | 1Gi / 5Gi | 4Gi | 180 s | video fino a ~100 MB |
| `large` | 500m / 2000m | 1Gi / 2Gi | 2Gi / 10Gi | 8Gi | 300 s | video fino a 500 MB, compressioni pesanti |

`resources`, `terminationGracePeriodSeconds` e `tmpVolume.sizeLimit` scavalcano
il profilo. La GUI usa `guiResources`.

Le conversioni ffmpeg leggono il limite CPU del container (cgroup) e dividono
quella quota fra le `TRANSCODE_CONCURRENCY` conversioni contemporanee
(`TRANSCODE_THREADS=0`, il default). Con `small` e `medium` ogni conversione
usa quindi un thread per decoder, filtri e x264, con `large` due. Senza questo
calcolo ffmpeg conterebbe tutti i core del nodo: in un pod da una CPU
partirebbero decine di thread che esauriscono la quota, rallentano anche il bot
e occupano memoria. Per conversioni più rapide alza `limits.cpu`. Alza
`TRANSCODE_CONCURRENCY` solo quando le CPU sono più di una.

### Metriche

`metrics.serviceMonitor.enabled: true` crea un `ServiceMonitor` (Prometheus
Operator) che legge `/metrics` dal Service del bot.

### Aggiornare dal chart 0.1.x (release fino a v0.8.1)

Fino a v0.8.1 il chart si installava dalla cartella `charts/` di un tag Git
e aveva una propria numerazione (0.1.x). Dalle release successive il chart si
installa da `oci://ghcr.io/lucaam/charts/social-media-reuploader` e ha la
stessa versione dell'immagine: passa a quel riferimento con
`helm upgrade <release> oci://ghcr.io/lucaam/charts/social-media-reuploader --version <versione>`
(è una versione più alta di 0.1.x, quindi un normale upgrade) e togli
`image.tag` dai tuoi valori, a meno di voler fissare un'altra immagine.

!!! warning "Database su PVC (`db.pvc.enabled=true` con il chart 0.1.x)"
    Il chart 0.1.x creava il PVC `social-media-reuploader-data` (oppure
    `<fullnameOverride>-data`; controlla con `kubectl get pvc`) senza
    l'annotazione `helm.sh/resource-policy: keep`. `helm upgrade` cancella le
    risorse che spariscono dal manifest: se il PVC cambia nome (i nuovi nomi
    delle risorse, qui sotto) o viene sostituito da `db.pvc.existingClaim`, il
    vecchio PVC viene cancellato e con lui, con la reclaim policy `Delete`, il
    database. Prima dell'upgrade proteggilo:

    ```bash
    kubectl -n <namespace> annotate pvc social-media-reuploader-data \
      helm.sh/resource-policy=keep
    ```

    Poi aggiorna con `fullnameOverride: social-media-reuploader` (o il
    `fullnameOverride` che usavi) e con gli stessi `db.pvc.size` e
    `db.pvc.storageClass` di prima: il PVC resta lo stesso e il nuovo chart lo
    tiene con `keep`. In alternativa, con i nuovi nomi, usa
    `db.pvc.existingClaim: social-media-reuploader-data`: il PVC protetto resta
    fuori dalla release (da cancellare a mano quando non serve più). Non usare
    `db.pvc.existingClaim` senza aver aggiunto l'annotazione.

- I nomi delle risorse sono ora `<release>-social-media-reuploader`, oppure
  solo `<release>` se il nome della release contiene già
  `social-media-reuploader`. Per mantenere i nomi precedenti imposta
  `fullnameOverride: social-media-reuploader`.
- Il PVC del database è attivo di default. Se usavi già `db.pvc.enabled=true`,
  segui l'avviso qui sopra prima dell'upgrade.
- `env.MODE` è `polling` di default; `TELEGRAM_MAX_FILE_SIZE` e gli altri
  numeri sono resi correttamente (prima `5.24288e+07` bloccava l'avvio).
- Le credenziali della GUI stanno sempre in un Secret: `gui.useSecret` non
  serve più, `gui.secretName` vale come `gui.existingSecret`.
- Ingress e HTTPRoute puntano alla GUI; `gatewayApi.servicePort` è ignorato
  (si usa `gatewayApi.paths[].service`).
- `WORKER_REHYDRATE_ON_UNLIMIT` non esiste più;
  `WORKER_PERIODIC_REHYDRATE_SECONDS` è il vecchio nome di
  `WORKER_POLL_SECONDS`.

## Sicurezza della GUI

La GUI va esposta solo in HTTPS, dietro un reverse proxy fidato da uvicorn.
Oltre al login (token o OAuth) applica da sola queste protezioni; l'unica
impostazione è `SESSION_IDLE_TIMEOUT_SECONDS`.

### Header e Content Security Policy

Ogni risposta della GUI, compresi errori e file statici, ha questi header:

| Header | Valore |
|---|---|
| `Content-Security-Policy` | vedi sotto |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |
| `Referrer-Policy` | `same-origin` |
| `Cross-Origin-Opener-Policy` | `same-origin` |
| `Cross-Origin-Resource-Policy` | `same-origin` |
| `Cross-Origin-Embedder-Policy` | `require-corp` |
| `Origin-Agent-Cluster` | `?1` |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), hid=(), midi=(), display-capture=(), sync-xhr=()` |
| `Strict-Transport-Security` | `max-age=31536000`, solo sulle richieste arrivate in HTTPS (dietro un proxy: con `X-Forwarded-Proto` da un proxy fidato) |
| `Cache-Control` | `no-store` per pagine e API; per i file statici `public, max-age=31536000, immutable` con la versione corrente nell'URL (`?v=`), altrimenti `no-cache` |

La Content Security Policy è:

```text
default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'
```

- Il browser carica solo file della GUI stessa: Bootstrap, Bootstrap Icons e
  Chart.js sono copiati nell'immagine (`src/static/vendor/`), senza CDN né
  altre richieste a terzi. Niente script o stili inline.
- `require-trusted-types-for 'script'` con `trusted-types 'none'` (Trusted
  Types): il browser rifiuta ogni HTML assegnato come testo (`innerHTML` e
  simili). Un dato del database (un link, la didascalia di un messaggio) non
  può diventare markup: la console costruisce le pagine solo con nodi e testo.
- Il reverse proxy può aggiungere header ma non deve sostituire questi.
  `includeSubDomains` e `preload` di HSTS valgono per tutto il dominio: se
  servono, impostali sul proxy.

### Sessioni e scadenza per inattività

- La sessione è salvata nel database; il cookie `smr_session` (`HttpOnly`,
  `SameSite=Lax`, `Secure` in HTTPS) contiene solo un identificativo casuale.
  L'uscita e "Termina…" nella vista Accessi la chiudono davvero.
- Una sessione dura al massimo `SESSION_MAX_AGE_SECONDS` (12 ore) e scade dopo
  `SESSION_IDLE_TIMEOUT_SECONDS` (2 ore) senza attività. `0` disattiva la
  scadenza per inattività; gli altri valori vanno da 300 secondi alla durata
  massima (fuori da questo intervallo vengono corretti, con un avviso in
  Sistema).
- Conta come attività ogni richiesta HTTP della sessione (l'ultimo accesso è
  salvato al più una volta al minuto), tranne quelle che la console fa da sola:
  gli aggiornamenti automatici (eventi in tempo reale, timer, ritorno sulla
  scheda, riconnessione) hanno l'header `X-SMR-Background: 1` e non contano.
  Una scheda nascosta non ricarica nulla finché non torna visibile. Nemmeno il
  canale in tempo reale (WebSocket) conta: anche una console lasciata aperta,
  in primo piano o in una scheda in background, si chiude, e al ritorno chiede
  di accedere di nuovo. La sessione scaduta per inattività viene terminata con
  autore `gui:idle`, visibile in Attività.
- `GET /api/me` riporta per la sessione corrente l'inizio, l'ultima attività,
  la scadenza (`session.expires_at`) e la scadenza per inattività
  (`session.idle_expires_at`); con il token Bearer `session` è `null`.
- Il WebSocket è autenticato prima di essere accettato, controlla l'origine e
  ricontrolla l'autorizzazione ogni 30 secondi: una sessione terminata o
  scaduta lo chiude (codice 1008).

### Limiti alle richieste

- **Dimensione**: il corpo delle richieste che modificano dati (`POST`, `PUT`,
  `DELETE`, ...) può essere al massimo di 64 KiB, anche con il token Bearer;
  oltre, la risposta è `413` "Richiesta troppo grande" prima che il JSON venga
  letto. Il login con il token accetta al massimo 4 KiB.
- **Frequenza**, per indirizzo del client, in una finestra mobile di 60 secondi:
    - al massimo 120 richieste che modificano dati senza il token Bearer (la
      console nel browser);
    - al massimo 30 aperture di `/login` e `/auth` (inizio e ritorno del login
      OAuth, che contattano il provider), per qualunque client, e 300 da tutti
      gli indirizzi insieme;
    - oltre, la risposta è `429` "Troppe richieste: riprova tra N secondi" con
      l'header `Retry-After`.

    Le richieste con `Authorization: Bearer <ADMIN_TOKEN>` (script) non hanno
    limiti di frequenza; i token sbagliati sono frenati a parte (10 tentativi
    falliti in 5 minuti per indirizzo, 100 da tutti gli indirizzi insieme). I
    contatori stanno nella memoria del processo e ripartono a ogni riavvio.
- **Tempo reale**: al massimo 50 connessioni WebSocket contemporanee; le altre
  ricevono il codice 1013 e il browser riprova più tardi, intanto la console
  si aggiorna ogni 15 secondi. Ogni connessione riceve un `ping` ogni 25
  secondi, così il proxy non la chiude per inattività: tieni il timeout di
  lettura del proxy sopra i 25 secondi (i 60 secondi di default di nginx vanno
  bene).
- Le richieste rifiutate finiscono nei log della GUI (per dimensione e
  frequenza al più un messaggio al minuto per tipo).

L'indirizzo del client è quello che uvicorn ricava dagli header del proxy
solo se il proxy è fidato (`FORWARDED_ALLOW_IPS`, `gui.forwardedAllowIps`).
Senza, tutti i client hanno l'indirizzo del proxy e condividono gli stessi
limiti; con `*` e un proxy che aggiunge l'indirizzo a `X-Forwarded-For`, un
client può sceglierne uno a piacere: uvicorn prende il primo indirizzo
dell'header, quello scritto dal client. Così aggira i limiti per indirizzo
(restano i tetti comuni a tutti gli indirizzi: 300 aperture di `/login` e
`/auth` al minuto, 100 token sbagliati in 5 minuti) e può far bloccare per un
minuto l'indirizzo di un altro client. Con gli indirizzi dell'ingress
controller (o la sua rete, ad esempio `10.0.0.0/8`) al posto di `*`, uvicorn
prende l'ultimo indirizzo aggiunto da un proxy non fidato, cioè quello vero.
Il default resta `*` perché gli indirizzi dei pod dell'ingress cambiano da un
cluster all'altro, e un valore sbagliato darebbe a tutti i client lo stesso
indirizzo (e gli stessi limiti).

### Flag di uvicorn

Il chart, `docker-compose.yml`, `scripts/run-dev.sh` e lo smoke test
dell'immagine avviano la GUI così:

```bash
uvicorn src.gui:app --host 0.0.0.0 --port 8081 --no-server-header --ws-max-size 65536
```

- `--no-server-header`: nessun header `server: uvicorn`, che rivelerebbe il
  software del server;
- `--ws-max-size 65536`: messaggi WebSocket fino a 64 KiB invece di 16 MiB (la
  console sul WebSocket riceve soltanto);
- dietro un proxy servono anche `--proxy-headers` (attivo di default) e
  `--forwarded-allow-ips` (o la variabile `FORWARDED_ALLOW_IPS`) con
  l'indirizzo del proxy: il chart li imposta da `gui.forwardedAllowIps`.

Con un comando personalizzato (`gui.command` nel chart, un altro
orchestratore, `docker run`) aggiungi gli stessi flag.

### Scelte che restano così

- **Nessun prefisso `__Host-` per il cookie**: richiede `Secure` anche con
  `SESSION_COOKIE_SECURE=auto`, quindi il login in HTTP in locale smetterebbe
  di funzionare, e cambierebbe il nome del cookie, chiudendo tutte le sessioni.
- **Nessun `Clear-Site-Data` all'uscita**: `"cookies"` cancella i cookie di
  tutto il dominio registrabile, anche quelli di altri servizi; l'uscita revoca
  già la sessione nel database.
- **Nessun token CSRF in un header dedicato**: il controllo dell'origine
  (`Sec-Fetch-Site`, `Origin` o `Referer`) protegge già i browser, e cambierebbe
  i codici di risposta su cui contano test e script.
- **I tentativi falliti con il token non si azzerano dopo un accesso
  riuscito**: altrimenti ogni login da un indirizzo condiviso (NAT, stessa
  rete) ridarebbe tentativi a chi prova a indovinare il token da lì.

## Flux

`examples/flux/` contiene un `OCIRepository` e una `HelmRelease` di esempio
(Flux 2.8 o successivo): il chart OCI viene preso dalle release
(`ref.semver`, oppure `ref.tag` per fissare una versione) e accettato solo se
firmato dal workflow di release di questo repository (`spec.verify` con
cosign keyless); il token arriva dal Secret `smr-bot`, le credenziali della
GUI dal Secret `smr-gui` (da creare con SealedSecrets, External Secrets o
SOPS: mai segreti nel repository). Non usare un `GitRepository`: il chart del
repository ha la versione segnaposto `0.0.0`.

```bash
kubectl apply -f examples/flux/ocirepository.yaml
kubectl apply -f examples/flux/helmrelease.yaml
flux get sources oci -n smr
flux get helmreleases -n smr
```

Altre note in [DEPLOYMENT.md](https://github.com/lucaam/social-media-reuploader/blob/main/DEPLOYMENT.md).

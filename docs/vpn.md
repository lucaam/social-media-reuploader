# VPN in uscita

Il bot può scaricare i media passando da una VPN WireGuard, ad esempio
ProtonVPN Free. La VPN riguarda solo il bot: la GUI non scarica nulla e resta
com'è.

## Quando serve

- **Uscire da un'altra rete**: alcuni siti (TikTok, Instagram, Facebook,
  Reddit, ...) limitano o rifiutano i download anonimi dagli indirizzi dei
  datacenter e di molti provider. Con la VPN le richieste arrivano
  dall'indirizzo del server VPN invece che da quello del cluster o di casa.
- **Non è una garanzia**: anche gli indirizzi delle VPN hanno una
  reputazione. Alcuni siti li bloccano più di quelli del cluster, altri meno;
  i server gratuiti sono condivisi da molti utenti. Prova i siti che ti
  interessano (vedi [Verificare](#verificare)) prima di affidarti alla VPN, e
  cambia server o paese se un sito chiede il login o rifiuta i download.
- Per i contenuti che richiedono un account la VPN non basta: servono i
  [cookie](deploy.md#cookie-per-i-siti-con-login).

## Le due modalità

| | `proxy` (default) | `full` |
|---|---|---|
| Cosa passa dalla VPN | yt-dlp, il fallback senza cookie e la risoluzione dei link di condivisione (`fb.watch`, `pin.it`, ...) | tutto il traffico in uscita del pod del bot, Telegram compreso |
| Cosa resta diretto | le chiamate all'API di Telegram | niente: il firewall di gluetun (kill switch) blocca tutto quello che non passa dal tunnel |
| Sidecar | [wireproxy](https://github.com/windtf/wireproxy) (ISC): WireGuard in user space, proxy HTTP su `127.0.0.1:8888` (`YTDLP_PROXY`) | [gluetun](https://github.com/qdm12/gluetun) (MIT) v3.41.3 |
| Privilegi | nessuno: utente non root, nessuna capability, filesystem in sola lettura | root con `NET_ADMIN`, `NET_BIND_SERVICE`, `CHOWN`, `DAC_OVERRIDE` e `/dev/net/tun` del nodo |
| Pod Security del namespace | `restricted` va bene | serve `privileged`, meglio in un [namespace dedicato](#pod-security-privileged) |
| DNS | i nomi si risolvono nel tunnel, con il `DNS` del file WireGuard | quello di gluetun (default) o quello del cluster |
| Configurazione | il file WireGuard intero, in un Secret | provider e chiave come variabili d'ambiente, in un Secret |

Entrambe le immagini sono fissate per digest (`vpn.proxy.image`,
`vpn.full.image`, e le stesse nei file Compose; vedi
[Aggiornare le immagini](#aggiornare-le-immagini)).

Requisiti del cluster:

- **Kubernetes 1.29 o successivo** per il sidecar nativo (`vpn.nativeSidecar:
  true`, default): un init container con `restartPolicy: Always` che parte
  prima del bot (il bot parte solo dopo la startup probe della VPN) e si ferma
  dopo di lui. Tutte le versioni di Kubernetes ancora supportate lo hanno.
    - Modalità `full`: il sidecar nativo è **obbligatorio** e il chart rifiuta
      `vpn.nativeSidecar: false`. Come container normale gluetun non può
      trattenere il bot, che partirebbe e uscirebbe in rete prima che il
      firewall di gluetun sia attivo (o senza firewall, se gluetun non parte
      per un Secret mancante o un'impostazione sbagliata).
    - Modalità `proxy`: `vpn.nativeSidecar: false` resta possibile su cluster
      più vecchi; wireproxy diventa un container normale elencato prima del
      bot e finché non è pronto i download falliscono (non escono fuori dalla
      VPN: `YTDLP_PROXY` punta comunque al proxy).
- Modalità `full`: il namespace con Pod Security `privileged`, nodi con
  `/dev/net/tun` (o con il modulo WireGuard del kernel, vedi
  [Problemi](#dev-net-tun-non-disponibile)) e un runtime che permette a un
  container con `NET_ADMIN` di aprire `/dev/net/tun`.

Il chart rifiuta le configurazioni incoerenti con un messaggio chiaro: la
modalità `proxy` senza `vpn.proxy.existingSecret` o con `env.YTDLP_PROXY` (o
`YTDLP_PROXY` in `extraEnv`) già impostato, la modalità `full` senza
`vpn.full.existingSecret` o senza sidecar nativo, nomi di Secret o di chiavi
non validi, reti di `vpn.full.outboundSubnets` che non sono CIDR
(`10.96.0.10/32`, non `10.96.0.10`), porte fuori da 1-65535, chiavi di
`vpn.full.env` che non sono nomi di variabili (`A-Z`, `0-9`, `_`), segreti in
chiaro in `vpn.full.env`, impostazioni di gluetun che il chart gestisce
([elenco](#cosa-fa-il-chart-in-modalita-full)), porte che si sovrappongono
nel pod.

## ProtonVPN Free passo passo

### 1. Account e configurazione WireGuard

1. Crea un account su [protonvpn.com](https://protonvpn.com/) con il piano
   **Free** (basta un indirizzo e-mail). Il piano gratuito ha pochi paesi e
   server più carichi, e di norma una sola connessione alla volta: se usi lo
   stesso account anche su altri dispositivi, la VPN del bot può essere
   rifiutata (verifica le condizioni attuali del piano).
2. Accedi ad [account.protonvpn.com](https://account.protonvpn.com/) e apri
   **Downloads → WireGuard configuration**.
3. Compila il modulo:
    - **nome** della configurazione, ad esempio `smr-bot`;
    - **piattaforma**: GNU/Linux;
    - **opzioni VPN**: con il piano Free c'è solo VPN Accelerator, lascialo
      attivo;
    - **server**: uno gratuito (`XX-FREE#n`, ad esempio `NL-FREE#1`) dalla
      lista, oppure quello consigliato.
4. Premi **Create** e poi **Download**: ottieni un file `.conf` (formato
   wg-quick, come [examples/vpn/wg0.conf.example](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/wg0.conf.example)).
   Copialo con permessi `600` (`install -m 600 ~/Scaricati/<file>.conf
   proton.conf`): contiene la chiave privata. Nella cartella del repository
   git ignora `wg0.conf`, `proton*.conf`, ogni `.conf` e `.env` nella radice e
   `vpn-full.env`, così non finiscono in un commit per sbaglio.

Cosa serve del file:

- modalità `proxy`: **tutto il file** (`[Interface]` con `PrivateKey`,
  `Address`, `DNS`; `[Peer]` con `PublicKey`, `AllowedIPs`, `Endpoint`);
- modalità `full`: **solo il valore di `PrivateKey`**. gluetun conosce da
  solo i server di ProtonVPN e la chiave vale per tutti i server del piano;
  l'indirizzo `10.2.0.2/32` del tunnel è quello che gluetun usa di default
  per ProtonVPN.

Se un giorno la VPN smette di connettersi (chiave revocata o scaduta),
genera una nuova configurazione e aggiorna il Secret.

### 2a. Modalità proxy (Kubernetes)

```bash
kubectl -n smr create secret generic smr-vpn --from-file=wg0.conf=./proton.conf
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --reuse-values \
  --set vpn.enabled=true --set vpn.mode=proxy --set vpn.proxy.existingSecret=smr-vpn
```

Gli stessi valori sono in
[examples/vpn/values-proxy.yaml](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/values-proxy.yaml)
(`-f examples/vpn/values-proxy.yaml`):

```yaml
vpn:
  enabled: true
  mode: proxy
  proxy:
    existingSecret: smr-vpn
    key: wg0.conf        # chiave del Secret con il file
```

Cosa crea il chart nel pod del bot:

- l'init container `vpn-config` (immagine del bot) controlla che il file del
  Secret abbia `[Interface]`, `[Peer]`, `PrivateKey`, `Endpoint` e `DNS`, poi
  lo copia in un volume in memoria aggiungendo `CheckAlive = 1.1.1.1` alla
  sezione `[Interface]` (lo script è `files/vpn-render.sh` del chart, lo
  stesso del controllo di Docker Compose);
- il sidecar `vpn` (wireproxy) legge quel file più la ConfigMap
  `<release>-social-media-reuploader-vpn` (`WGConfig` e la sezione `[http]`
  su `127.0.0.1:8888`) e fa il ping di `1.1.1.1` nel tunnel ogni 10 secondi:
  `/readyz` sulla porta `9080` del pod (startup, liveness e readiness probe)
  fallisce se le risposte si fermano. `/metrics` sulla stessa porta mostra i
  dati di `wg show` con la chiave privata oscurata;
- `YTDLP_PROXY=http://127.0.0.1:8888` nel container del bot.

Il proxy ascolta solo sull'interfaccia di loopback del pod: nessun altro pod
può usarlo. La porta `9080` invece è sull'indirizzo del pod (le probe del
kubelet arrivano lì): vedi [Cosa è raggiungibile dagli altri
pod](#cosa-e-raggiungibile-dagli-altri-pod). Se il provider non risponde al
ping, imposta `vpn.proxy.checkAlive: []` (le probe controllano allora solo
che wireproxy sia in esecuzione) oppure un altro indirizzo.

### 2b. Modalità full (Kubernetes)

Le credenziali vanno nel Secret da un file di variabili con permessi `600`,
mai scrivendo la chiave sulla riga di comando (`--from-literal`): lì finisce
nella cronologia della shell ed è visibile agli altri utenti della macchina
nell'elenco dei processi.

```bash
# file di variabili (ignorato da git), con permessi 600 fin dalla creazione
install -m 600 examples/vpn/vpn-full.env.example vpn-full.env
"${EDITOR:-nano}" vpn-full.env     # la PrivateKey dopo WIREGUARD_PRIVATE_KEY=
kubectl -n smr create secret generic smr-vpn-full --from-env-file=vpn-full.env
rm vpn-full.env                    # o conservalo fuori dal repository, sempre 600

# Pod Security (vedi sotto: meglio un namespace dedicato)
kubectl label namespace smr pod-security.kubernetes.io/enforce=privileged \
  pod-security.kubernetes.io/warn=restricted pod-security.kubernetes.io/audit=restricted --overwrite

helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --reuse-values -f examples/vpn/values-full.yaml
```

[examples/vpn/vpn-full.env.example](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/vpn-full.env.example)
contiene `VPN_SERVICE_PROVIDER=protonvpn`, `VPN_TYPE=wireguard` e
`WIREGUARD_PRIVATE_KEY=` da completare.
[examples/vpn/values-full.yaml](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/values-full.yaml):

```yaml
vpn:
  enabled: true
  mode: full
  full:
    existingSecret: smr-vpn-full
    env:
      FREE_ONLY: "on"                 # solo i server del piano Free
      SERVER_COUNTRIES: Netherlands   # uno o più paesi, separati da virgole
    outboundSubnets: []               # reti del cluster raggiunte fuori dal tunnel (CIDR)
  networkPolicy:                      # difesa in profondità, vedi sotto
    ingress:
      enabled: true
    egress:
      enabled: true
```

- `SERVER_COUNTRIES`: un paese con server gratuiti. Nell'elenco dei server
  di gluetun v3.41.3 i server Free con WireGuard sono in Canada, Japan,
  Mexico, Netherlands, Norway, Poland, Romania, Singapore, Switzerland e
  United States; gluetun ne sceglie uno a caso tra quelli del filtro (non per
  forza quello scelto nel pannello di Proton) e ne prova un altro quando la
  connessione non supera i suoi controlli.
- Le altre impostazioni di gluetun che non sono segreti vanno in
  `vpn.full.env` (ad esempio `WIREGUARD_IMPLEMENTATION`, `LOG_LEVEL`,
  `TZ`); chiavi e password vanno nel Secret, che il chart carica con
  `envFrom`. Altri provider: la
  [wiki di gluetun](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers).

#### Pod Security "privileged" {#pod-security-privileged}

`pod-security.kubernetes.io/enforce=privileged` toglie **ogni** controllo di
Pod Security al namespace, non solo al bot: qualunque pod creato lì, da
questo chart o da chiunque possa creare pod nel namespace, può girare come
root, con tutte le capability, `privileged: true`, `hostPath`,
`hostNetwork` e così via. Per questo:

- installa il bot in un **namespace dedicato** (ad esempio `smr`) in cui non
  gira altro e in cui solo chi amministra il bot può creare pod;
- tieni `warn` e `audit` a `restricted` (come nel comando sopra): ogni pod
  che non rispetta `restricted` produce un avviso a `kubectl apply` e una
  voce nel log di audit. Il pod del bot lo fa di sicuro (root, `NET_ADMIN`,
  `hostPath`); un pod privilegiato inatteso si nota.

La modalità `proxy` non ha bisogno di nulla di tutto questo.

#### Cosa fa il chart in modalità full {#cosa-fa-il-chart-in-modalita-full}

- il sidecar `vpn` (gluetun) con le credenziali del Secret, root con le sole
  capability che servono e `/dev/net/tun` del nodo (hostPath `CharDevice`;
  `vpn.full.tunDevice: false` lo toglie). Il bot parte solo quando gluetun
  supera la startup probe, cioè con il tunnel attivo;
- `runAsNonRoot` passa dal pod al container del bot, che mantiene tutte le
  sue restrizioni (utente 1000, nessuna capability, filesystem in sola
  lettura);
- imposta nel container queste variabili, che valgono anche se il Secret
  contiene le stesse chiavi (le `env` del pod vincono su `envFrom`) e che
  per questo `vpn.full.env` non accetta:
    - `FIREWALL_ENABLED_DISABLING_IT_SHOOTS_YOU_IN_YOUR_FOOT=on`: il kill
      switch è sempre attivo;
    - `FIREWALL_INPUT_PORTS` con la porta del bot (`containerPort`, più
      `vpn.full.inputPorts`): probe, `/metrics` e webhook continuano a
      funzionare;
    - `FIREWALL_OUTBOUND_SUBNETS` da `vpn.full.outboundSubnets` (vuoto di
      default) ed `EXTRA_SUBNETS` (il suo vecchio nome) vuoto;
    - `FIREWALL_VPN_INPUT_PORTS` vuoto: nessuna porta aperta verso il lato
      VPN;
    - `DNS_KEEP_NAMESERVER` da `vpn.full.dns`;
    - `HEALTH_SERVER_ADDRESS=127.0.0.1:9999` (quello delle probe) e
      `HTTP_CONTROL_SERVER_ADDRESS=127.0.0.1:8000`: entrambi solo dentro al
      pod;
- `vpn.full.env` rifiuta anche `HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE` e
  `HTTP_CONTROL_SERVER_AUTH_CONFIG_FILEPATH`: il server di controllo di
  gluetun (che il container del bot raggiunge su `127.0.0.1:8000`) risponde
  `401` a ogni richiesta. Lo script di avvio (`files/vpn-gluetun-start.sh`
  del chart, lo stesso di Docker Compose) genera a ogni avvio una chiave API
  casuale che non viene salvata né scritta nei log e la passa solo al
  processo di gluetun; le probe (`gluetun-entrypoint healthcheck`) usano il
  server di salute e non ne hanno bisogno. Nessuno può quindi fermare la VPN
  o cambiarne il DNS dal bot;
- DNS del pod verso gluetun (`dnsPolicy: None`, nameserver `127.0.0.1`):
  gluetun risolve i nomi con DNS over TLS dentro il tunnel;
- lo stesso script, prima di avviare gluetun, toglie le regole di routing
  lasciate da un gluetun precedente nello stesso pod (`ip rule del table
  51820`, vedi [Problemi](#adding-ipv4-rule-file-exists)); le probe usano
  `gluetun-entrypoint healthcheck`.

Il kill switch di gluetun lascia uscire fuori dal tunnel solo la connessione
al server VPN, le reti di `vpn.full.outboundSubnets` e la sottorete
dell'interfaccia del pod. In una prova con un server WireGuard locale le
connessioni del bot verso Internet restano bloccate sia con il tunnel giù
sia togliendo a mano la regola di routing del tunnel; con il processo di
gluetun terminato le regole del firewall restano nel pod e il traffico passa
ancora solo dal tunnel, o non passa.

**DNS del cluster**: con `vpn.full.dns: gluetun` (default) i nomi del cluster
(`*.svc.cluster.local`), quelli senza punto e i domini locali (`.local`,
`.lan`, `.internal`) non si risolvono: per un Bot API locale usa l'indirizzo
del Service in `TELEGRAM_API_BASE` e aggiungi la rete in
`vpn.full.outboundSubnets`. In alternativa `vpn.full.dns: cluster` tiene il
DNS del cluster (`DNS_KEEP_NAMESERVER=on`): i nomi del cluster funzionano, ma
le richieste DNS escono fuori dal tunnel e il Service DNS deve stare in
`outboundSubnets` (ad esempio `10.96.0.10/32`, o tutta la rete dei Service).

## Cosa è raggiungibile dagli altri pod {#cosa-e-raggiungibile-dagli-altri-pod}

Senza NetworkPolicy ogni pod del cluster può aprire connessioni verso
l'indirizzo del pod del bot. Oltre alla porta del bot (`/health`,
`/metrics`, webhook):

- modalità `proxy`: il server di salute di wireproxy su `vpn.proxy.healthPort`
  (`9080`), con `/readyz` e `/metrics` (chiave pubblica e indirizzo del
  server VPN, contatori del traffico, ultimo handshake; la chiave privata è
  oscurata). Il proxy HTTP invece è solo su `127.0.0.1`;
- modalità `full`: gluetun accetta sull'interfaccia del pod le porte di
  `FIREWALL_INPUT_PORTS` da qualunque indirizzo e **tutto** il traffico che
  arriva dalla sottorete dell'interfaccia del pod, che con alcuni CNI (ad
  esempio flannel, usato da k3s e kind) è la rete dei pod dell'intero nodo.
  Da lì si raggiunge il server DNS di gluetun sulla porta `53` (un resolver
  che risponde attraverso la VPN: in una prova locale un altro host della
  sottorete ha ottenuto risposte) e i proxy HTTP o Shadowsocks di gluetun, se
  li attivi in `vpn.full.env`. Il server di controllo e quello di salute
  ascoltano solo su `127.0.0.1`.

Per limitare l'accesso c'è una NetworkPolicy opzionale (serve un CNI che le
applica, ad esempio Calico o Cilium; con flannel da solo non hanno effetto).

### NetworkPolicy in ingresso

```yaml
vpn:
  networkPolicy:
    ingress:
      enabled: true
      from: []        # vuoto: da qualunque sorgente, solo sulla porta del bot
      # from:         # oppure solo da alcuni namespace (ingress controller, Prometheus)
      #   - namespaceSelector:
      #       matchLabels:
      #         kubernetes.io/metadata.name: ingress-nginx
```

`vpn.networkPolicy.ingress.enabled: true` lascia entrare solo la porta del
bot (`containerPort`, TCP: health, `/metrics` del ServiceMonitor e webhook;
in modalità `full` anche `vpn.full.inputPorts`) dai peer di `from`. La porta
di wireproxy, il DNS di gluetun e tutto il resto sull'indirizzo del pod
restano chiusi. Le probe del kubelet arrivano dal nodo e non sono toccate
dalle NetworkPolicy.

### NetworkPolicy in uscita (solo full)

```yaml
vpn:
  networkPolicy:
    egress:
      enabled: true
      vpnPorts:                # porte dei server VPN
        - protocol: UDP
          port: 51820          # WireGuard (ProtonVPN); OpenVPN: es. UDP 1194 o TCP 443
      vpnServers: []           # CIDR dei server VPN (vuoto: qualunque indirizzo)
      extraRules: []           # altre regole di uscita (NetworkPolicyEgressRule)
```

`vpn.networkPolicy.egress.enabled: true` è una seconda barriera oltre al
kill switch: il pod può uscire solo verso le porte della VPN (`vpnPorts`, se
indicati solo verso `vpnServers`), verso le reti di
`vpn.full.outboundSubnets` e, con `vpn.full.dns: cluster`, verso i pod del
DNS del cluster (`vpn.networkPolicy.egress.dnsTo`, di default i pod con
`k8s-app: kube-dns` di qualunque namespace). Se gluetun non attivasse il suo
firewall, il bot non potrebbe comunque uscire in chiaro (tranne verso quelle
porte). In modalità `proxy` il chart la rifiuta: lì il bot parla direttamente
con Telegram.

Una NetworkPolicy vede il pod dietro un Service, non l'indirizzo del Service,
e con alcuni CNI le regole `ipBlock` non valgono per i pod: per un Bot API
locale nel cluster aggiungi in `extraRules` una regola con `podSelector` /
`namespaceSelector` e la sua porta.

## Verificare

Stato del pod: con il sidecar nativo `kubectl get pod` mostra `2/2` pronti
(bot e VPN); i log della VPN sono nel container `vpn` (in modalità proxy
anche `vpn-config`):

```bash
kubectl -n smr get pod -l app.kubernetes.io/component=bot
kubectl -n smr logs deploy/smr-social-media-reuploader -c vpn
kubectl -n smr logs deploy/smr-social-media-reuploader -c vpn-config   # solo proxy
```

### Modalità proxy

```bash
# indirizzo in uscita attraverso la VPN, poi quello diretto (di Telegram):
# devono essere diversi
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  python -c "import os, urllib.request as u; p = os.environ['YTDLP_PROXY']; print(u.build_opener(u.ProxyHandler({'https': p})).open('https://api.ipify.org').read().decode())"
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  python -c "import urllib.request as u; print(u.urlopen('https://api.ipify.org').read().decode())"

# yt-dlp attraverso la VPN, senza scaricare
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  sh -c 'yt-dlp --proxy "$YTDLP_PROXY" --simulate --print "%(extractor)s %(id)s %(title)s" "https://www.instagram.com/reel/<id>/"'
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  sh -c 'yt-dlp --proxy "$YTDLP_PROXY" --simulate --print "%(extractor)s %(id)s %(title)s" "https://www.tiktok.com/@<utente>/video/<id>"'
```

### Modalità full

```bash
# indirizzo in uscita del bot: è quello del server VPN (lo stesso che
# gluetun scrive nei log, "Public IP address is ...")
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  python -c "import urllib.request as u; print(u.urlopen('https://api.ipify.org').read().decode())"
kubectl -n smr logs deploy/smr-social-media-reuploader -c vpn | grep "Public IP"

# il server di controllo di gluetun non accetta comandi dal bot: 401
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  python -c "import urllib.request as u, urllib.error as e
try: u.urlopen('http://127.0.0.1:8000/v1/vpn/status')
except e.HTTPError as x: print(x.code)"

# yt-dlp: nessun --proxy, tutto passa dalla VPN
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  yt-dlp --simulate --print "%(extractor)s %(id)s %(title)s" "https://www.instagram.com/reel/<id>/"
kubectl -n smr exec deploy/smr-social-media-reuploader -c social-media-reuploader -- \
  yt-dlp --simulate --print "%(extractor)s %(id)s %(title)s" "https://www.tiktok.com/@<utente>/video/<id>"
```

Se TikTok o Instagram rispondono che serve il login, il sito rifiuta
quell'indirizzo: prova un altro paese o server, oppure usa i cookie.

## Docker Compose

Due file da usare insieme a `docker-compose.yml`; le variabili vanno nel file
`.env` (esempio in
[examples/vpn/compose-vpn.env.example](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/compose-vpn.env.example)),
che contiene chiavi: tienilo con permessi `600` (`chmod 600 .env`).

### Modalità proxy

```bash
install -m 600 ~/Scaricati/proton.conf wg0.conf   # il file WireGuard, accanto a .env
echo "VPN_USER=$(id -u):$(id -g)" >> .env         # il proprietario del file
docker compose -f docker-compose.yml -f docker-compose.vpn-proxy.yml up -d
```

- Il servizio `vpn` (wireproxy, filesystem in sola lettura, nessuna
  capability) legge `wg0.conf` (`VPN_WIREGUARD_CONF` per un altro percorso)
  e `examples/vpn/wireproxy.conf` (proxy HTTP sulla porta 8888); il bot
  riceve `YTDLP_PROXY=http://vpn:8888`, che sostituisce `YTDLP_PROXY` del
  file `.env`.
- `VPN_USER` è obbligatorio: wireproxy (e il controllo qui sotto) girano con
  l'utente proprietario del file, che così resta con permessi `600`. Senza,
  Compose si ferma con un messaggio.
- Il proxy non è pubblicato sull'host: lo raggiungono solo i container del
  progetto.

!!! warning "DNS fuori dal tunnel senza la riga `DNS =`"
    wireproxy risolve i nomi dentro il tunnel solo con la riga `DNS =` del
    file WireGuard; senza, li chiede al DNS di Docker, **fuori dalla VPN**: i
    siti visitati si vedrebbero dalla rete locale e dal provider. Il servizio
    `vpn-check` (immagine del bot, senza rete né privilegi) controlla il file
    prima di avviare wireproxy, con lo stesso script dell'init container del
    chart (`charts/social-media-reuploader/files/vpn-render.sh --check`): se
    mancano `DNS`, `PrivateKey`, `Endpoint`, `[Interface]` o `[Peer]` si ferma
    con un errore (`docker compose ... logs vpn-check`) e wireproxy non parte.
    Dopo aver cambiato il file usa `docker compose -f docker-compose.yml -f
    docker-compose.vpn-proxy.yml up -d --force-recreate vpn`, che ripete il
    controllo; `restart vpn` non lo ripete.

### Modalità full

Nel file `.env` (permessi `600`):

```bash
VPN_SERVICE_PROVIDER=protonvpn
VPN_TYPE=wireguard
WIREGUARD_PRIVATE_KEY=<PrivateKey del file>
FREE_ONLY=on
SERVER_COUNTRIES=Netherlands
```

```bash
docker compose -f docker-compose.yml -f docker-compose.vpn-full.yml up -d
docker compose -f docker-compose.yml -f docker-compose.vpn-full.yml logs vpn | grep "Public IP"
docker compose -f docker-compose.yml -f docker-compose.vpn-full.yml exec bot \
  python -c "import urllib.request as u; print(u.urlopen('https://api.ipify.org').read().decode())"
```

- Il bot usa la rete del servizio `vpn` (`network_mode: service:vpn`) e parte
  quando gluetun è sano; la porta 8080 del bot è pubblicata dal servizio
  `vpn`. Serve Docker Compose 2.24.4 o successivo (`!reset` sulle porte del
  bot).
- gluetun parte con lo script del chart
  (`charts/social-media-reuploader/files/vpn-gluetun-start.sh`): il server di
  controllo risponde `401` a ogni richiesta, anche dal bot, e il kill switch
  è impostato esplicitamente (`FIREWALL_ENABLED_DISABLING_IT_SHOOTS_YOU_IN_YOUR_FOOT=on`).
- `VPN_OUTBOUND_SUBNETS` elenca le reti raggiunte fuori dal tunnel (ad
  esempio un Bot API locale); le altre impostazioni di gluetun si aggiungono
  all'`environment` del servizio `vpn`.
- Se il container `vpn` si riavvia da solo (crash, `docker restart`), il bot
  resta senza rete: riavvialo con `docker compose ... restart bot`.
  `docker compose ... restart vpn` riavvia anche il bot.

## Cosa finisce nei log

- **gluetun** all'avvio stampa le sue impostazioni, compresa la chiave
  privata WireGuard ridotta ai primi e agli ultimi 3 caratteri
  (`Private key: abc...xyz`): sono 6 caratteri della chiave privata. Non
  bastano a ricostruirla, ma tratta i log del container `vpn` come dati
  riservati (chi può leggere i log del namespace o del sistema che li
  raccoglie li vede). La chiave del server di controllo non compare mai nei
  log.
- **wireproxy** scrive una riga per ogni richiesta al suo server di salute
  (`Health metric request: /readyz`), quindi per ogni probe: con i valori di
  default (startup ogni 2 secondi all'avvio, readiness ogni 10, liveness ogni
  30) sono circa 8 righe al minuto. Se danno fastidio filtrale nel sistema
  che raccoglie i log, oppure allunga `vpn.proxy.probes.*.periodSeconds`.

## Aggiornare le immagini {#aggiornare-le-immagini}

gluetun e wireproxy fanno parte del chart e sono fissati per tag e digest due
volte: in `values.yaml` (`vpn.full.image`, `vpn.proxy.image`) e nei file
Compose; `tests/test_compose_vpn.py` controlla che coincidano. Renovate li
aggiorna insieme, ovunque, in una pull request settimanale `fix(deps)` (una
release patch, come le altre dipendenze dell'immagine).

wireproxy però pubblica solo un tag per commit (e `latest`), che Renovate non
sa ordinare: si aggiorna a mano. Non ha una firma cosign; ha la provenance
SLSA scritta da BuildKit, che dice da quale repository, commit e workflow è
stata costruita l'immagine:

```bash
# il digest di latest
docker buildx imagetools inspect ghcr.io/windtf/wireproxy:latest --format '{{ .Manifest.Digest }}'
# repository e commit da cui è costruita: "source" deve essere
# https://github.com/windtf/wireproxy e "revision" il commit del tag
docker buildx imagetools inspect ghcr.io/windtf/wireproxy@sha256:<digest> \
  --format '{{ json (index .Provenance "linux/amd64").SLSA.runDetails.metadata.buildkit_metadata.vcs }}'
# il workflow: windtf/wireproxy/.github/workflows/container.yml@refs/heads/master
docker buildx imagetools inspect ghcr.io/windtf/wireproxy@sha256:<digest> \
  --format '{{ (index .Provenance "linux/amd64").SLSA.buildDefinition.internalParameters.github_workflow_ref }}'
```

La provenance non è firmata: vale quanto la fiducia nell'account `windtf` su
GitHub e su ghcr.io. Guarda le modifiche del commit su GitHub rispetto a
quello attuale, poi aggiorna `vpn.proxy.image.tag` (il commit) e
`vpn.proxy.image.digest` in `values.yaml` e l'immagine di
`docker-compose.vpn-proxy.yml` nello stesso commit. Il digest garantisce che
gira proprio l'immagine controllata.

## Problemi

### `adding IPv4 rule ... file exists` {#adding-ipv4-rule-file-exists}

gluetun aggiunge regole di routing (tabella 51820, IPv4 e IPv6) nella rete
del pod, che sopravvivono al container: se gluetun si chiude in modo brusco e
riparte nello stesso pod, le regole ci sono già e la VPN non parte. Lo
script di avvio del chart le toglie prima di avviare gluetun, quindi senza
rischiare di togliere quelle del gluetun appena partito (wiki di gluetun,
pagina "Kubernetes"; il chart usa anche la strategia `Recreate`). Se
l'errore resta, cancella il pod (`kubectl -n smr delete pod -l
app.kubernetes.io/component=bot`): il nuovo pod ha una rete pulita.

### DNS

- Modalità full, nomi del cluster che non si risolvono: è il comportamento di
  `vpn.full.dns: gluetun`; usa indirizzi IP o `vpn.full.dns: cluster` (vedi
  sopra).
- Modalità full, log di gluetun con errori verso `1.1.1.1:853`: la rete
  blocca il DNS over TLS. Imposta `vpn.full.env.DNS_UPSTREAM_RESOLVER_TYPE: doh`
  (DNS over HTTPS, porta 443).
- Modalità proxy, `vpn-config` (o `vpn-check` con Compose) fallisce con "no
  DNS line": il file WireGuard non ha `DNS =`; aggiungi quello del provider
  (ProtonVPN: `10.2.0.1`).
- Modalità proxy, connessioni lente o che falliscono con un file che ha anche
  indirizzi IPv6 (`Address`, `AllowedIPs`, `DNS`): se il server non instrada
  IPv6, togli le voci IPv6 dal file.

### Errori di Pod Security

`violates PodSecurity "restricted:latest"` (o `baseline`) sugli eventi del
ReplicaSet (`kubectl -n smr get events`):

- modalità full: è atteso (root, `NET_ADMIN`, hostPath); etichetta il
  namespace con `pod-security.kubernetes.io/enforce=privileged` (vedi
  [Pod Security "privileged"](#pod-security-privileged)). Con
  `warn=restricted` l'avviso resta a ogni `helm upgrade`: è voluto;
- modalità proxy: il pod rispetta `restricted`; se l'errore riguarda il
  container `vpn` o `vpn-config`, controlla `securityContext` e
  `podSecurityContext` nei tuoi valori (il sidecar usa gli stessi del bot).

### `/dev/net/tun` non disponibile {#dev-net-tun-non-disponibile}

Log di gluetun come `TUN device is not available: open /dev/net/tun:
operation not permitted` (o `no such file or directory`): il runtime non
lascia aprire il dispositivo al container. Se i nodi hanno WireGuard nel
kernel (Linux 5.6 o successivo, quasi sempre) usa l'implementazione del
kernel, che non usa TUN: `vpn.full.env.WIREGUARD_IMPLEMENTATION: kernelspace`
e `vpn.full.tunDevice: false`. Altrimenti serve un device plugin che esponga
`/dev/net/tun`.

### La VPN non parte e il bot resta in attesa

Con il sidecar nativo il bot parte solo dopo la startup probe della VPN
(`vpn.proxy.probes.startup`, `vpn.full.probes.startup`): guarda i log di
`vpn` (e `vpn-config`). Cause tipiche: chiave sbagliata o revocata, server
non raggiungibile (la porta UDP 51820 in uscita deve essere aperta, anche
nella NetworkPolicy in uscita se l'hai attivata), in modalità proxy un
provider che non risponde al ping di `CheckAlive`. Su Kubernetes più vecchio
di 1.29 il campo `restartPolicy` degli init container non esiste: in
modalità proxy usa `vpn.nativeSidecar: false`; la modalità full richiede un
cluster più recente.

### Dopo aver cambiato il Secret

Il file e le credenziali vengono letti all'avvio del pod:

```bash
kubectl -n smr rollout restart deploy/smr-social-media-reuploader
```

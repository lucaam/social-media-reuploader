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
| Pod Security del namespace | `restricted` va bene | serve `privileged` |
| DNS | i nomi si risolvono nel tunnel, con il `DNS` del file WireGuard | quello di gluetun (default) o quello del cluster |
| Configurazione | il file WireGuard intero, in un Secret | provider e chiave come variabili d'ambiente, in un Secret |

Entrambe le immagini sono fissate per digest (`vpn.proxy.image`,
`vpn.full.image`, e lo stesso nei file Compose).

Requisiti del cluster:

- **Kubernetes 1.29 o successivo** per il sidecar nativo (default,
  `vpn.nativeSidecar: true`): un init container con `restartPolicy: Always`
  che parte prima del bot (il bot parte solo dopo la startup probe della VPN)
  e si ferma dopo di lui. Su cluster più vecchi usa `vpn.nativeSidecar: false`:
  la VPN diventa un container normale elencato prima del bot; in modalità
  `full` un hook `postStart` trattiene l'avvio del bot finché gluetun non è
  sano (al massimo `vpn.full.classicStartTimeoutSeconds`, 120 secondi).
- Modalità `full`: il namespace con Pod Security `privileged`, nodi con
  `/dev/net/tun` (o con il modulo WireGuard del kernel, vedi
  [Problemi](#dev-net-tun-non-disponibile)) e un runtime che permette a un
  container con `NET_ADMIN` di aprire `/dev/net/tun`.

Il chart rifiuta le configurazioni incoerenti con un messaggio chiaro: la
modalità `proxy` senza `vpn.proxy.existingSecret` o con `env.YTDLP_PROXY` (o
`YTDLP_PROXY` in `extraEnv`) già impostato, la modalità `full` senza
`vpn.full.existingSecret`, segreti in chiaro in `vpn.full.env`, porte che si
sovrappongono nel pod.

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
   Salvalo come `proton.conf` con permessi `600` e tienilo fuori da git:
   contiene la chiave privata.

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

- l'init container `vpn-config` (immagine del bot) copia il file del Secret
  in un volume in memoria, aggiungendo `CheckAlive = 1.1.1.1` alla sezione
  `[Interface]`, e controlla che il file abbia `[Interface]`, `[Peer]`,
  `PrivateKey`, `Endpoint` e `DNS`;
- il sidecar `vpn` (wireproxy) legge quel file più la ConfigMap
  `<release>-social-media-reuploader-vpn` (`WGConfig` e la sezione `[http]`
  su `127.0.0.1:8888`) e fa il ping di `1.1.1.1` nel tunnel ogni 10 secondi:
  `/readyz` sulla porta `9080` del pod (startup, liveness e readiness probe)
  fallisce se le risposte si fermano. `/metrics` sulla stessa porta mostra i
  dati di `wg show` con le chiavi oscurate;
- `YTDLP_PROXY=http://127.0.0.1:8888` nel container del bot.

Il proxy ascolta solo sull'interfaccia di loopback del pod: nessun altro pod
può usarlo. Se il provider non risponde al ping, imposta
`vpn.proxy.checkAlive: []` (le probe controllano allora solo che wireproxy
sia in esecuzione) oppure un altro indirizzo.

### 2b. Modalità full (Kubernetes)

```bash
kubectl -n smr create secret generic smr-vpn-full \
  --from-literal=VPN_SERVICE_PROVIDER=protonvpn \
  --from-literal=VPN_TYPE=wireguard \
  --from-literal=WIREGUARD_PRIVATE_KEY='<PrivateKey del file>'
kubectl label namespace smr pod-security.kubernetes.io/enforce=privileged --overwrite
helm upgrade --install smr oci://ghcr.io/lucaam/charts/social-media-reuploader \
  --version <versione> -n smr --reuse-values \
  --set vpn.enabled=true --set vpn.mode=full --set vpn.full.existingSecret=smr-vpn-full \
  --set-string vpn.full.env.FREE_ONLY=on --set vpn.full.env.SERVER_COUNTRIES=Netherlands
```

Gli stessi valori sono in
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
    outboundSubnets: []               # reti del cluster raggiunte fuori dal tunnel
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

Cosa fa il chart nel pod del bot:

- il sidecar `vpn` (gluetun) con le credenziali del Secret, root con le sole
  capability che servono e `/dev/net/tun` del nodo (hostPath `CharDevice`;
  `vpn.full.tunDevice: false` lo toglie);
- `runAsNonRoot` passa dal pod al container del bot, che mantiene tutte le
  sue restrizioni (utente 1000, nessuna capability, filesystem in sola
  lettura);
- `FIREWALL_INPUT_PORTS` con la porta del bot (`containerPort`, più
  `vpn.full.inputPorts`): probe, `/metrics` e webhook continuano a
  funzionare; `FIREWALL_OUTBOUND_SUBNETS` da `vpn.full.outboundSubnets`;
- il server di controllo di gluetun solo su `127.0.0.1:8000`, mai esposto
  fuori dal pod;
- DNS del pod verso gluetun (`dnsPolicy: None`, nameserver `127.0.0.1`):
  gluetun risolve i nomi con DNS over TLS dentro il tunnel;
- un hook `postStart` che toglie la regola di routing lasciata da un gluetun
  precedente (`ip rule del table 51820`, vedi
  [Problemi](#adding-ipv4-rule-file-exists)) e le probe con
  `gluetun-entrypoint healthcheck`.

Il kill switch di gluetun lascia passare fuori dal tunnel solo il server VPN,
le reti di `vpn.full.outboundSubnets`, le porte in ingresso indicate e la
sottorete dell'interfaccia del pod (con alcuni CNI, ad esempio flannel, i pod
dello stesso nodo).

**DNS del cluster**: con `vpn.full.dns: gluetun` (default) i nomi del cluster
(`*.svc.cluster.local`), quelli senza punto e i domini locali (`.local`,
`.lan`, `.internal`) non si risolvono: per un Bot API locale usa l'indirizzo
del Service in `TELEGRAM_API_BASE` e aggiungi la rete in
`vpn.full.outboundSubnets`. In alternativa `vpn.full.dns: cluster` tiene il
DNS del cluster (`DNS_KEEP_NAMESERVER=on`): i nomi del cluster funzionano, ma
le richieste DNS escono fuori dal tunnel e il Service DNS deve stare in
`outboundSubnets` (ad esempio `10.96.0.10/32`, o tutta la rete dei Service).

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
[examples/vpn/compose-vpn.env.example](https://github.com/lucaam/social-media-reuploader/blob/main/examples/vpn/compose-vpn.env.example)).

### Modalità proxy

```bash
cp ~/Scaricati/proton.conf wg0.conf      # il file WireGuard, accanto a .env
docker compose -f docker-compose.yml -f docker-compose.vpn-proxy.yml up -d
```

- Il servizio `vpn` (wireproxy, utente 65532, filesystem in sola lettura,
  nessuna capability) legge `wg0.conf` (`VPN_WIREGUARD_CONF` per un altro
  percorso) e `examples/vpn/wireproxy.conf` (proxy HTTP sulla porta 8888);
  il bot riceve `YTDLP_PROXY=http://vpn:8888`, che sostituisce
  `YTDLP_PROXY` del file `.env`.
- Il proxy non è pubblicato sull'host: lo raggiungono solo i container del
  progetto.
- wireproxy deve poter leggere il file: con permessi `600` imposta nel `.env`
  `VPN_USER` con il suo proprietario (`VPN_USER=1000:1000`, vedi `id -u` e
  `id -g`); altrimenti il file deve essere leggibile da tutti (`644`).

### Modalità full

Nel file `.env`:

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
- `VPN_OUTBOUND_SUBNETS` elenca le reti raggiunte fuori dal tunnel (ad
  esempio un Bot API locale); le altre impostazioni di gluetun si aggiungono
  all'`environment` del servizio `vpn`.
- Se il container `vpn` si riavvia da solo (crash, `docker restart`), il bot
  resta senza rete: riavvialo con `docker compose ... restart bot`.
  `docker compose ... restart vpn` riavvia anche il bot.

## Problemi

### `adding IPv4 rule ... file exists` {#adding-ipv4-rule-file-exists}

gluetun aggiunge una regola di routing (tabella 51820) nella rete del pod,
che sopravvive al container: se gluetun si chiude in modo brusco e riparte
nello stesso pod, la regola c'è già e la VPN non parte. Il chart la toglie con
l'hook `postStart` del container `vpn` e usa la strategia `Recreate` (wiki di
gluetun, pagina "Kubernetes"). Se l'errore resta, cancella il pod
(`kubectl -n smr delete pod -l app.kubernetes.io/component=bot`): il nuovo pod
ha una rete pulita.

### DNS

- Modalità full, nomi del cluster che non si risolvono: è il comportamento di
  `vpn.full.dns: gluetun`; usa indirizzi IP o `vpn.full.dns: cluster` (vedi
  sopra).
- Modalità full, log di gluetun con errori verso `1.1.1.1:853`: la rete
  blocca il DNS over TLS. Imposta `vpn.full.env.DNS_UPSTREAM_RESOLVER_TYPE: doh`
  (DNS over HTTPS, porta 443).
- Modalità proxy, `vpn-config` fallisce con "no DNS line": il file WireGuard
  non ha `DNS =`; aggiungi quello del provider (ProtonVPN: `10.2.0.1`).
- Modalità proxy, connessioni lente o che falliscono con un file che ha anche
  indirizzi IPv6 (`Address`, `AllowedIPs`, `DNS`): se il server non instrada
  IPv6, togli le voci IPv6 dal file.

### Errori di Pod Security

`violates PodSecurity "restricted:latest"` (o `baseline`) sugli eventi del
ReplicaSet (`kubectl -n smr get events`):

- modalità full: è atteso (root, `NET_ADMIN`, hostPath); etichetta il
  namespace con `pod-security.kubernetes.io/enforce=privileged`;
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
non raggiungibile (la porta UDP 51820 in uscita deve essere aperta), in
modalità proxy un provider che non risponde al ping di `CheckAlive`. Su
Kubernetes più vecchio di 1.29 il campo `restartPolicy` degli init container
non esiste: usa `vpn.nativeSidecar: false`.

### Dopo aver cambiato il Secret

Il file e le credenziali vengono letti all'avvio del pod:

```bash
kubectl -n smr rollout restart deploy/smr-social-media-reuploader
```

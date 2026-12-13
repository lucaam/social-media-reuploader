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
- accetta i link di TikTok e Instagram anche senza `www.` o con `m.`
  (`tiktok.com/@utente/video/ID`, `m.instagram.com/reel/ID/`);
- risolve i link brevi di condivisione (`vm.tiktok.com`, `vt.tiktok.com` e
  `tiktok.com/t/` di TikTok, `fb.watch`, `v.redd.it`, link `/share/` di
  Facebook e Instagram, link `/s/` di Reddit, `pin.it`, `snapchat.com/t/`,
  `on.soundcloud.com`, `b23.tv`, `v.douyin.com`, `xhslink.com`, `t.co`,
  `lnkd.in`) e gli shortener generici (`bit.ly`, `tinyurl.com`, `is.gd`,
  `t.ly`, `cutt.ly`, `ow.ly`, `buff.ly`, `rebrand.ly`, `shorturl.at`). Il bot
  contatta solo il servizio del link breve e mai il sito di destinazione, che
  viene controllato come ogni altro link: così un video condiviso con il link
  breve e con quello completo è lo stesso link (e il secondo è un
  duplicato). Un link di condivisione che non porta a nessun contenuto (per
  esempio rimanda alla home del sito) viene rifiutato: probabilmente è
  scaduto o il contenuto è stato rimosso;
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
Le presentazioni di foto di TikTok (slideshow) diventano uno o più album di
foto, seguiti dalla musica come audio separato (con il fallback di TikTok,
vedi [Configurazione](configuration.md)).
Le foto restano nel formato originale se sono JPEG o PNG ed entrano nei limiti
di Telegram (10 MB, larghezza + altezza fino a 10000 px). Altrimenti vengono
convertite in JPEG. Se Telegram rifiuta ancora la foto, la manda come
documento. La reazione diventa 🏆 a lavoro finito o 🍌 in caso di errore. Se il
messaggio originale è stato cancellato nel frattempo, il media viene inviato lo
stesso. Se di un post arriva solo una parte degli elementi (oltre
`MAX_ITEMS_PER_LINK`, o perché alcuni non si possono scaricare o convertire),
la didascalia lo dice, per esempio "Inviati 8 di 12 elementi".

Un messaggio con più link produce una richiesta per link, ma il bot ha una
sola reazione per messaggio: resta 👀 finché c'è un link in lavorazione, poi
diventa 🏆 se almeno un link è stato inviato e 🍌 solo se non ne è arrivato
nessuno. Nelle chat private ogni link che fallisce ha comunque la sua
spiegazione.

Comandi: `/start` e `/help` spiegano come usare il bot. Nei gruppi rispondono
quando sono rivolti al bot (`/help@nomebot`), con le istruzioni per i gruppi.
Per far scaricare un link già presente nel gruppo, rispondi al messaggio che lo
contiene con `/scarica` (anche `/scarica@nomebot`) o menzionando il bot: il link
del messaggio originale viene elaborato come se fosse appena arrivato, con
reazione e risposta su quel messaggio; funziona anche con la privacy mode
attiva, perché il bot riceve i comandi e le menzioni. Le richieste esplicite
(`/scarica` o una menzione) ricevono la spiegazione dei link rifiutati anche nei
gruppi. Gli inoltri automatici dei post di un canale nel suo gruppo di
discussione vengono ignorati. In privato, un messaggio senza link riceve un
breve suggerimento su cosa mandare (al massimo uno ogni 10 minuti). I menu dei
comandi (`/start`, `/help` in privato; `/scarica`, `/help` nei gruppi) vengono
registrati all'avvio.

## Chat private e gruppi

Il bot segna sempre con una reazione che ha visto il link, in qualsiasi chat:

| Reazione | Significato |
|---|---|
| 👀 | Link accettato: in lavorazione, in coda per il rate limit (differito) o in attesa di un nuovo tentativo dopo un errore temporaneo. Un link differito la riceve subito, non quando arriva il suo turno. |
| 😴 | Link rifiutato: troppi link in poco tempo (rate limit) o troppi link della chat già in coda (`MAX_PENDING_PER_CHAT`). |
| 👌 | Link già condiviso di recente nella chat: non viene ripubblicato. |
| 🏆 | Media inviato. |
| 🍌 | Errore, anche quando il bot si è riavviato troppe volte mentre lavorava al link. |
| 🤷 | Il bot si è riavviato durante l'invio: il media potrebbe essere arrivato e non viene reinviato. |
| 👎 | Link rifiutato prima di entrare in coda: sito non supportato, profilo o playlist, link non valido, share link scaduto o rimosso. Solo dove il bot risponde ai rifiuti (chat private, `/scarica` o una menzione nei gruppi, vedi `UNSUPPORTED_LINK_REPLY`) e solo se nessun altro link del messaggio è stato accettato. |

Un link rifiutato non cambia la reazione del messaggio se un altro link dello
stesso messaggio è in coda, in lavorazione o già inviato.

Nelle **chat private** il bot spiega anche a parole cosa succede (in italiano):

- link non supportato: risposta che inizia con l'host del link, per esempio
  "example.com: questo sito non è supportato. Posso scaricare da ...", con
  l'elenco dei principali siti supportati; per una pagina di un sito supportato
  che non è un singolo post (un profilo, una ricerca) la frase dice cosa si può
  scaricare da quel sito, e un link di condivisione scaduto viene rifiutato come
  rimosso (configurabile con `UNSUPPORTED_LINK_REPLY`);
- link differito per il rate limit: tra quanto verrà elaborato;
- link rifiutato per rate limit, per troppe richieste in coda o perché
  duplicato: messaggio con il motivo e, per il rate limit, quando riprovare.
  Gli avvisi ripetuti alla stessa chat sono limitati
  (`NOTIFY_RATE_THROTTLE_SECONDS`, `NOTIFY_DUPLICATE_THROTTLE_SECONDS`): quando
  l'avviso viene saltato resta la reazione 😴 o 👌;
- errore: contenuto privato o che richiede il login, rimosso, bloccato nel
  paese, diretta, troppo lungo, troppo grande, nessun video nel post, troppi
  riavvii del bot durante il lavoro, ...;
- richiesta annullata dall'amministratore (vedi
  [Riavvii e richieste annullate](#riavvii-e-richieste-annullate)).

Nei **gruppi e nei canali** il bot scrive il meno possibile, per non
disturbare:

- i link non supportati vengono ignorati (salvo
  `UNSUPPORTED_LINK_REPLY=always`); i link differiti e rifiutati (rate limit,
  coda, duplicati) ricevono solo la reazione (👀, 😴 o 👌), nessun messaggio;
- gli errori sono indicati dalla reazione 🍌, tranne "troppo grande" (vedi
  [Limiti](#limiti)): il bot risponde con il motivo e il link originale, così
  il contenuto si può aprire lo stesso.

Se Telegram rifiuta le reazioni (reazioni disattivate o limitate nella chat,
messaggio originale già cancellato), in qualsiasi chat, gruppi compresi, il bot
risponde al link con "In lavorazione 👀": il messaggio viene cancellato quando
il media arriva e diventa la spiegazione dell'errore se la richiesta fallisce.
Dopo un rifiuto il bot non riprova le reazioni in quella chat per
`REACTION_DISABLE_SECONDS` (5 minuti). I link differiti o rifiutati in un
gruppo che non accetta le reazioni restano senza segno: il bot non scrive nel
gruppo per i rifiuti.

### Riavvii e richieste annullate

- **Riavvio o crash durante il lavoro.** La richiesta torna in coda dopo
  un'attesa, come un errore temporaneo (`WORKER_RETRY_BACKOFF_SECONDS`), così
  gli altri link passano prima, e viene ripresa **da sola**, senza altre
  richieste in parallelo: se è proprio quel contenuto a far cadere il bot (per
  esempio una conversione che esaurisce la memoria), consuma solo i propri
  tentativi. Dopo `WORKER_MAX_ATTEMPTS` tentativi la richiesta fallisce: 🍌 e,
  nelle chat private (o se la reazione viene rifiutata), un messaggio che
  spiega che il bot si è riavviato più volte durante il lavoro.
- **Riavvio durante l'invio.** Il media non viene mai reinviato (potrebbe
  essere già arrivato): 🤷 e, nelle chat private, come ottenerlo comunque.
- **Richiesta annullata dalla GUI**, anche una in attesa di un nuovo
  tentativo, o rimasta in coda a un riavvio con
  `WORKER_REHYDRATE_ON_START=false`: entro `WORKER_POLL_SECONDS` il bot toglie
  la reazione dal messaggio (o mette 🏆/🍌 se un altro link dello stesso
  messaggio è già stato elaborato) e nelle chat private risponde "Richiesta
  annullata dall'amministratore del bot.".

## Accesso al bot

Il bot decide chi può usarlo con tre criteri. Ognuno ha un valore predefinito
nella configurazione (`ACCESS_PRIVATE_POLICY`, `ACCESS_GROUP_POLICY`,
`ACCESS_PENDING_GROUPS`) e un amministratore può cambiarlo dalla console o con
`/criteri`. La scelta resta salvata nel database.

| Criterio | Valori | Cosa succede |
|---|---|---|
| Chat private (`privati`) | `approval` (default) | Chi scrive al bot la prima volta riceve "accesso riservato" con il proprio ID Telegram e la richiesta arriva agli amministratori. Finché è in attesa, i suoi link non vengono scaricati. |
| | `closed` | Nessuna richiesta: chi non è autorizzato riceve il proprio ID da comunicare a un amministratore. |
| | `open` | Chiunque può usare il bot (come prima di questa funzione). |
| Gruppi e canali (`gruppi`) | `approval` (default) | Quando qualcuno aggiunge il bot, il bot chiede l'approvazione agli amministratori. |
| | `admins` | Solo gli amministratori del bot possono aggiungerlo. Se lo aggiunge qualcun altro, esce subito e avvisa gli amministratori, che possono autorizzare il gruppo con un pulsante. |
| | `open` | Chiunque può aggiungere il bot. |
| Gruppi in attesa (`attesa`) | `stay` (default) | Il bot resta nel gruppo e scrive che aspetta l'approvazione. Fino ad allora non legge i messaggi; a un `/help@bot` risponde che il gruppo è in attesa. Quando il gruppo viene approvato, il bot lo saluta e comincia a funzionare. |
| | `leave` | Il bot esce subito. Quando il gruppo viene approvato, chi l'aveva aggiunto riceve un messaggio in privato e può aggiungerlo di nuovo, questa volta senza attesa. |

**Decisioni.** Ogni richiesta ha tre possibili risposte:

- **Approva / Autorizza**;
- **Rifiuta**: l'utente viene avvisato; da un gruppo il bot esce. Si può chiedere
  di nuovo dopo 24 ore; prima, il bot risponde che la richiesta è stata
  rifiutata, oppure esce dal gruppo appena viene aggiunto;
- **Blocca**: il bot ignora l'utente in silenzio, anche nei gruppi approvati,
  ed esce dal gruppo ogni volta che viene aggiunto. Un canale bloccato
  (ID negativo) non viene ascoltato nemmeno quando qualcuno scrive "a nome del
  canale" in un gruppo approvato.

Rifiutando o bloccando, i link di quell'utente o di quel gruppo ancora in coda
(anche quelli differiti dal rate limit) vengono annullati; quelli già in
lavorazione finiscono.

Un gruppo o un utente si può anche autorizzare in anticipo con il suo ID: i
gruppi hanno ID negativi, gli utenti positivi. Quando un gruppo diventa
supergruppo e cambia ID, l'approvazione passa al nuovo ID.

**Amministratori del bot.** Sono utenti Telegram e ricevono in privato un
messaggio con i pulsanti per ogni richiesta. Questi messaggi, compresi gli
avvisi "ha provato ad aggiungermi", sono al massimo 20 all'ora: oltre, le
richieste restano solo in `/richieste` e nella console. Il messaggio
viene aggiornato con l'esito della decisione, chiunque l'abbia presa. Un
amministratore deve aver avviato una chat con il bot, altrimenti Telegram non
gli consegna i messaggi. Si nominano in tre modi:

- `BOT_ADMIN_IDS` nella configurazione: questi non si rimuovono dalla console
  né dal bot;
- dalla console o con `/promuovi <id>`;
- con un **codice di abbinamento**: la console lo genera e lo mostra una volta
  sola. Chi manda `/abbina <codice>` al bot in privato entro 10 minuti diventa
  amministratore. Il bot cancella il messaggio con il codice, e il codice vale
  una volta sola. Dopo 10 tentativi sbagliati viene annullato, e ogni utente
  ha al massimo 5 tentativi all'ora. Se il codice viene scritto per sbaglio in
  un gruppo, il bot cancella il messaggio e annulla il codice.

Per ogni amministratore si sceglie se **aggiunge il bot ai gruppi senza
conferma**. Se l'opzione è attiva, i gruppi a cui lo aggiunge sono approvati
subito; se è spenta (il default), arriva comunque la richiesta da confermare.
L'opzione si cambia dalla console o con `/autoapprova`.

**Comandi da amministratore** (solo in privato; Telegram li mostra nel menu
degli amministratori):

| Comando | Cosa fa |
|---|---|
| `/admin` | Riepilogo, criteri attuali e comandi |
| `/richieste` | Le richieste in attesa, con i pulsanti |
| `/utenti [attesa\|autorizzati\|rifiutati\|bloccati]`, `/gruppi [...]` | Elenchi con ID e stato |
| `/autorizza <id>`, `/rifiuta <id>`, `/blocca <id>` | Decide su un utente (ID positivo) o un gruppo (ID negativo) |
| `/promuovi <id> [si\|no]`, `/rimuovi_admin <id>`, `/admins` | Amministratori (il secondo argomento: gruppi senza conferma) |
| `/autoapprova [<id>] si\|no` | Gruppi senza conferma per sé o per un altro amministratore |
| `/criteri [privati\|gruppi\|attesa <valore>]` | Mostra o cambia i criteri. I valori sono `aperto`, `approvazione`, `chiuso`, `solo_admin`, `resta`, `esci`; `predefinito` torna alla configurazione. |

**Aggiornamento da una versione precedente.** I gruppi e i canali in cui il
bot ha già scaricato qualcosa, e gli utenti che l'hanno usato in privato,
restano autorizzati: la console li marca "preesistente", così puoi
rivederli. Un gruppo in cui il bot era già entrato ma non ha mai scaricato
nulla diventa una richiesta al primo messaggio. Senza amministratori le
richieste si gestiscono solo dalla console: il bot lo scrive nei log
all'avvio.

## Limiti

| Limite | Default | Variabile |
|---|---|---|
| Dimensione di un upload | 50 MB (fino a 2 GB con un Bot API server locale) | `TELEGRAM_MAX_FILE_SIZE`, `TELEGRAM_API_BASE` |
| Dimensione scaricata prima della compressione | 500 MB | `MAX_DOWNLOAD_BYTES` |
| Durata | 1 ora (le dirette non sono supportate) | `MAX_DURATION_SECONDS` |
| Media per post multiplo | 10 (un album); slideshow di TikTok: fino a 35 foto più la musica, qualunque sia `MAX_ITEMS_PER_LINK` | `MAX_ITEMS_PER_LINK` |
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

Quali richieste consumano quota:

- sì: i link accettati (in coda, differiti, in lavorazione, inviati) e quelli
  falliti per un motivo che dipende dal link o dal contenuto (non supportato,
  troppo lungo, troppo grande, diretta, nessun media, rimosso, bloccato o non
  disponibile nel paese) o senza un motivo registrato;
- no: i link rifiutati (rate limit, troppi in coda, duplicati) e i fallimenti
  che l'utente non può evitare: il sito chiede un account (`auth_required`, per
  esempio il muro di login di Instagram), il bot si è riavviato
  (`interrupted`, `interrupted_while_sending`), la conversione o l'invio a
  Telegram non sono riusciti (`conversion_failed`, `conversion_timeout`,
  `send_failed`), il download è scaduto (`timeout`) o è fallito per un errore
  generico (`failed`). Così un gruppo i cui link di Instagram trovano il muro
  di login non esaurisce la quota oraria e mensile senza ricevere nulla.
  `auth_required` e `timeout` però dipendono anche dal link (un post privato,
  un video con limite d'età), quindi non consumano quota solo i primi 3 di ogni
  ora per chat: dal quarto contano come gli altri, così chi invia di continuo
  link privati non ottiene download illimitati.

Alcuni contenuti funzionano solo con un account: per quelli serve un file di
cookie esportato dal browser (`YTDLP_COOKIES_PATH`, vedi [Deploy](deploy.md)).
Senza cookie, quando il sito chiede l'accesso il bot risponde che quel sito
richiede un account e che il bot non ne ha uno configurato. Reddit e TikTok (e
spesso Facebook) rifiutano i download anonimi da molti IP di server, come
Instagram per i contenuti visibili solo da loggati. Per TikTok e Instagram,
quando yt-dlp senza cookie non riesce, il bot prova da solo le pagine pubbliche
del sito (`TIKTOK_FALLBACK`, `INSTAGRAM_FALLBACK`, vedi
[Configurazione](configuration.md)): i video di TikTok arrivano così in H.264,
di solito tra 540p e 720p. L'errore di Instagram "rate-limit reached or login required"
senza cookie è spesso un blocco temporaneo dell'IP del bot: la richiesta viene
riprovata dopo almeno 5 minuti prima di fallire come contenuto che richiede un
account. Con yt-dlp 2026.11.23 non è supportato, ad esempio, Threads. Le
foto dei post degli altri siti (per esempio X) non vengono pubblicate: yt-dlp
ne fornisce solo i video.

## GUI di amministrazione

La console ha una barra in alto (ricerca, stato del worker e degli
aggiornamenti in tempo reale, aggiorna, tema, modalità riservata, utente), un
menu laterale (un pannello a scomparsa sul telefono) e queste sezioni:

| Sezione | A cosa serve |
|---|---|
| **Panoramica** | Lo stato del servizio (worker, coda, chat bloccate, connessione), l'elenco "Da controllare" e i numeri del periodo (24 ore, 7 o 30 giorni) con il confronto con il periodo precedente, i grafici e la durata mediana. |
| **Coda** | I job in esecuzione con la fase (analisi, download, conversione, invio), le richieste in coda e differite (annullabili una per una o in blocco) e quelle da riprovare. |
| **Richieste** | Tutte le richieste, con filtri per stato, sito, tipo di contenuto, errore, versione, backend, chat e date (conservati nell'indirizzo, che si può condividere), ordinamento, selezione multipla per rimettere in coda o annullare ed esportazione CSV/JSON. |
| **Chat e limiti** | Ogni chat con i suoi numeri e lo stato del limite di frequenza; sblocco di una chat o di tutte, con o senza rimessa in coda dei link rifiutati. |
| **Attività** | Il registro: chi ha fatto cosa e quando (azioni amministrative, accessi, richieste, limiti, manutenzione). |
| **Autorizzazioni** | Chi può usare il bot su Telegram (vedi [Accesso al bot](#accesso-al-bot)): le richieste in attesa da approvare, rifiutare o bloccare; gli amministratori del bot, con l'opzione "senza conferma" e il codice di abbinamento; gli utenti e i gruppi con il loro stato, anche da autorizzare in anticipo per ID; i criteri di accesso. |
| **Accessi** | La tua sessione, le sessioni attive (anche quelle concluse) da terminare, gli utenti della console e i loro ruoli. |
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
registrato". Il dettaglio di una richiesta mostra anche l'estrattore usato e
chi ha servito il contenuto ("Servita da": yt-dlp oppure uno dei fallback senza
cookie di TikTok e Instagram); Richieste ha un filtro per backend e
Panoramica mostra richieste ed errori del periodo per backend, così un metodo
che smette di funzionare si vede subito. Anche un errore di estrazione conta per
il metodo che l'ha deciso: yt-dlp, oppure il fallback quando è lui a dire che il
post è stato rimosso (se il fallback non riesce resta l'errore di yt-dlp).

**Versioni.** Ogni richiesta registra la versione del bot che l'ha ricevuta e
quella che l'ha elaborata (l'ultimo tentativo: un nuovo tentativo con una
versione più recente la sostituisce). Il dettaglio le mostra ("Ricevuta con",
"Elaborata con"); le richieste registrate prima di questa funzione non ne hanno
una ("versione non registrata"). Un errore di una versione precedente è
segnalato come tale, perché le versioni più recenti supportano più contenuti:
conviene riprovarlo. I rifiuti (limite, duplicato) non lo sono: non dipendono
da cosa supporta la versione. Gli stati delle versioni 0.8.x (in attesa,
sbloccata) compaiono come "stato legacy". Panoramica conta a parte gli errori delle versioni
precedenti ("N da versioni precedenti", con un elemento in "Da controllare"),
Richieste ha il filtro "Versione" e il filtro rapido "Errori di versioni
precedenti", e la cronologia di una richiesta dice quale versione ha fatto cosa.
Anche nei log del bot la riga di una richiesta fallita riporta la versione.

Il filtro rapido "Differite" mostra solo le richieste in coda con un orario di
inizio futuro (rate limit o attesa prima di un nuovo tentativo), non tutta la
coda. La sezione **Sistema** mostra le impostazioni e gli avvisi di
configurazione **del bot**, pubblicati dal bot insieme al suo stato: cookie,
proxy e modalità sono quelli del processo del bot, anche quando la GUI ha un
ambiente diverso (per esempio nel chart, dove i cookie sono montati solo nel
bot). Finché il bot non li ha pubblicati la sezione mostra i valori della GUI,
indicandolo. Se la privacy mode del bot è attiva, Sistema e Panoramica lo
segnalano: nei gruppi il bot vede i link solo dove è amministratore.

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
  `telegram_downloader_`, tabella sotto). Va raccolto all'interno della rete,
  non esposto su Internet (il chart offre un `ServiceMonitor`).

| Metrica | Etichette |
|---|---|
| `links_received_total` | `site` |
| `links_accepted_total` | `outcome` (`queued`, `deferred`), `site` |
| `links_refused_total` | `reason` (`duplicate`, `rate_limited`, `pending_cap`, `ignored`, `closed` e i rifiuti dei controlli sui link: `unsupported`, `invalid`, `broken`, `collection`, `blocked`, `unresolved`, `removed`), `site` |
| `processed_links_total` | `outcome` (`done`, `failed`, `retry`, `skipped`, `interrupted`, `crashed`), `site` |
| `downloads_failed_total` | `code` (il codice di errore), `site` |
| `uploads_failed_total` | `code`, `site` |
| `downloads_ok_total` | `method` (`local`, `server_fetch`) |
| `files_sent_total` | `media_type` (`video`, `audio`, `photo`, `document`) |
| `bytes_sent_total`, `files_too_large_total` | – |
| `processing_duration_seconds` (istogramma) | `outcome` |
| `queue_depth` (gauge) | `state` (`queued`, `deferred`, `running`) |
| `fallback_attempts_total` | `platform`, `backend`, `outcome` (`ok`, `unavailable`, `failed`, `budget`, `disabled`) |

L'etichetta `site` divide traffico ed errori per sito con pochi valori fissi:
`youtube`, `instagram`, `tiktok`, `facebook`, `twitter`, `reddit`, `other` per
tutti gli altri siti e `unknown` quando il sito non è noto (per esempio un link
rifiutato prima di riconoscerlo). Tutte le combinazioni note esistono da subito
con valore 0. Per esempio
`sum by (site) (rate(telegram_downloader_downloads_failed_total[1h]))` mostra
gli errori di download per sito; le query che sommano senza `by` continuano a
funzionare come prima.

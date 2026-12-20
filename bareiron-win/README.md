# bareiron-win — Microcraft come server Windows nativo

Ri-adattamento di `sectersion/microcraft` (schema ESP32-C3) e del firmware
`p2r3/bareiron` a **server nativo Windows** (`.exe`), da usare all'inizio come
esperimento su PC e in seguito esposto **online via tunnel TCP** (porta 25565).

## Goal — MVP online completo

`bareiron-win` è completo quando un client vanilla Minecraft 1.21.8 entra
nell'`.exe` Windows **attraverso il tunnel online**, cammina e scava con
chunk fantasma e lookahead a 30 s senza buchi visibili, e ritrova le proprie
modifiche al rientro (delta persistenti).

- [x] **M1** — bareiron C compilato nativo Windows + `registries.h` generato
  dal server JAR vanilla 1.21.8. Build MSVC: registries da
  `build_registries.js`, patch `win_compat.h` (`ssize_t`, `close`→`closesocket`),
  `htonll` di Winsock, `GetTickCount64` per il clock. Smoke: handshake+status
  TCP su 127.0.0.1:25565 → JSON `{"name":"1.21.8","protocol":772}`.
  Comando: `cl /O2 /utf-8 /I vendor\bareiron\include vendor\bareiron\src\*.c
  ws2_32.lib` con vcvarsall VS18 x64 → `dist\bareiron.exe`
- [x] **M2** — chunk fantasma collegato a `packets.c`: `buildChunkSection`
  usa `phantom_bridge_visible()` (FFI `phantom_get_block` con palette host),
  `getBlockAt` usa la realtà fantasma, `makeBlockChange` inoltra scavi a
  `phantom_dig_updates()` e broadcast-a i vicini materializzati, tick chiama
  `phantom_expire_updates()`. Verifica: `smoke/bot.py` (client protocollo
  772 offline) verde — chunk spawn con 512 blocchi non-aria e 0 pietra
  (bareiron classico: >10000), scavo con 11 BlockUpdate corretti, lookahead
  tornato aria a +31 s dallo scavo, strato esposto mai scaduto.
  Nota MSVC: `setvbuf(stdout,...)` + lib Rust linkata = crash `0xC0000409`
  all'avvio; rimosso. Build: come M1 + `target\release\phantom_core.lib`
  e lib di sistema Rust (`ntdll userenv advapi32 bcrypt synchronization`).
- [x] **M3** — persistenza delta binaria: `phantom.bin` in cwd (magic `PHD1`,
  count u32 LE, record 14 B: x/y/z i32 + blocco u16 spazio host; scrittura
  temporaneo+rename via `phantom_save_deltas`). Il bridge salva a ogni
  scavo/piazzamento in `makeBlockChange` e ricarica all'init
  (`phantom_load_deltas`, file assente = mondo vergine); `load_chunk` è
  delta-aware (superficie effettiva: al rientro precarica il lookahead
  sotto lo strato esposto). Verifica: fase [4] di `smoke/bot.py` — riavvio
  server nella stessa workdir, blocco scavato ancora aria, esposto e
  lookahead ricaricato presenti, sotto aria. `cargo test` 5/5.
- [ ] **M4** — tunnel TCP online + whitelist + timeout/keepalive tarati per WAN.
  Fatti: whitelist per nome (`whitelist.txt` nella cwd del server, un nome
  per riga, `#` commenti, confronto case-insensitive; file assente = tutti
  ammessi; nome non elencato = Login Disconnected e chiusura) — verifica
  `smoke/whitelist_test.py` verde (ammesso, rifiutato, senza file). Tuning
  WAN: `NETWORK_TIMEOUT_TIME` 15 s → 30 s per le singole recv/send.
  Resta: il tunnel vero e proprio (playit.gg/ngrok/zrok → TCP 25565), che
  richiede un account/agente esterno da creare lato utente. NB: il server
  è offline-mode (nessuna autenticazione Mojang), quindi la whitelist per
  nome è un filtro MVP, non un'autenticazione.
- [x] **M5** — misure: RAM del processo e banda per chunk vs baseline
  bareiron classico (stesso exe, `PHANTOM_DISABLE=1`), script
  `smoke/measure.py`. **Nessun tetto RAM imposto a priori:** prima si
  misura, il tetto si fissa dopo aver visto i numeri.

Criterio di successo: smoke test automatico (connessione client + scavo +
scadenza lookahead + rientro con delta) verde, e tabella misure M5 nel README.

## Misure (M5, 2026-12-19, questa macchina)

`python smoke/measure.py` — 1 client, pacchetto Chunk Data di spawn (0,0),
fantasma **ON** vs baseline bareiron (stesso exe con `PHANTOM_DISABLE=1`):

| Misura (1 client, chunk spawn) | Fantasma ON | Baseline OFF |
|---|---|---|
| Pacchetto Chunk Data (0,0) | 76420 B | 145120 B |
| Blocchi non-aria nel chunk | 5044 | 14469 |
| Pietra nel chunk | 3985 | 13240 |
| Sezioni tutta-aria single-valued (su 20) | 15 | 0 |
| Working set a riposo (0 client) | 4.7 MiB | 4.7 MiB |
| Working set dopo spawn (media 3) | 4.9 MiB | 4.7 MiB |
| Private usage dopo spawn (media 3) | 1.1 MiB | 1.0 MiB |
| phantom.bin su disco (delta, a spawn) | 0 B | 0 B |

Lettura onesta dei numeri:

- **Banda: −47,3% per chunk di spawn** (145120 → 76420 B). Il trucco è
  protocollare, non magico: in modalità fantasma 15 sezioni su 20 sono
  tutta aria visibile e vengono inviate in formato single-valued (6 B)
  invece del formato palette fisso upstream (~4,6 KB/sezione). Il
  pacchetto è cresciuto rispetto alla prima misura (62679 B, −56,8%)
  perché le grotte espongono facce di pietra e il lookahead materializza
  gli scavi: è il prezzo di un mondo più ricco, non una regressione.
- **Stato mondo: 5044 blocchi non-aria nel chunk spawn vs 14469** (pietra
  3985 vs 13240): è qui il risparmio "fantasma" — il resto si rigenera
  dal seed a ogni accesso, senza occupare disco (phantom.bin a spawn: 0 B).
- **RAM del processo: nessuna differenza misurabile allo spawn** (~5 MiB
  di working set in entrambi i casi, ~1 MiB di private usage): bareiron è
  già procedurale e il footprint è dominato dalle allocazioni statiche
  upstream. Il costo fantasma vero cresce con delta+lookahead in gioco
  (contatori FFI `phantom_delta_count`/`phantom_lookahead_count` già
  esposti per misure a regime con scavi ripetuti).

## Ottimizzazioni (2026-12-20): misure prima/dopo

Stesso PC, stesso seed, 1 client (`smoke/bench_login.py`, `smoke/dig_bench.py`,
`cargo run --release --example bench`). "Prima" = exe delle 00:34 (433 664 B),
"Dopo" = exe delle 02:46 (453 632 B, quello attivo sul live).

| Metrica | Prima | Dopo |
|---|---|---|
| CPU server login 4225 chunk (user+kernel) | 12,28 s (4,97 + 7,78) | **1,25–1,53 s** (1,08–1,38 + 0,17) |
| Burst login (server → client) | 12,4 s | **1,2–1,5 s** |
| Tempo totale bench login | 13,56 s | **2,63–2,84 s** |
| CPU processo a riposo con client connesso | 99,2% di un core | **0,0–0,5%** (picco 1 s 6,2% allo scadere di 1 M lookahead) |
| Working set dopo login | 68,1 MiB | 65,7 MiB |
| Scritture swap durante il login | ~330 MB (stesso file, ~4200 cicli open/fwrite/fflush/fclose) | **0 MB** |
| Latenza scavo (20 scavi, protocollo) | p50 1,87 ms, max 68,2 ms | **p50 1,20 ms**, max 2,33 ms |
| CPU server per 20 scavi | 0,141 s | **0,016 s** |
| Phantom ON vs OFF (CPU login, stesso exe) | ON più lento di OFF | **ON 1,25–1,53 s vs OFF 1,88 s** |

Su 36 s con client connesso (inclusa la scadenza di ~1 M lookahead) la CPU
media è 0,3% con picco 1 s al 6,2% e nessun lag percepibile. La suite di
regressione parallela (`run_suite.py 4 8`: 8 iterazioni × 6 test + 8 `cargo
test`) è verde 8/8 con iterazioni da ~180 s (prima ~285 s).

Micro-bench Rust (`cargo run --release --example bench`): `load_chunk` 168 → 72 µs/chunk,
`fill_chunk` 520 → 237 µs/chunk, scadenza di 1,02 M lookahead 0,46 → 0,38 s.

Cosa è cambiato (tutto misurato e verificato con `cargo test` 11/11 e gli
smoke test: `bot.py` completo due volte, `gamemode_sync_test`, `op_test`,
`diag_perms`, `diag_creative`, `diag_throw`, `diag_kb2`, `vanilla_cmd_test`):

- **Rust `phantom-core`**:
  - chiavi posizione compresse in u64 (x26|z26|y12) + hasher FxHash al posto
    di `(i32,i32,i32)` con SipHash; indice dei delta per chunk (niente scan di
    tutta la mappa in `load_chunk`/`fill_chunk`);
  - scadenze lookahead su min-heap (prima: copia e scan di TUTTI i lookahead a
    ogni tick) e `expire_batch` a lotti: con il login veloce ~1 M di voci
    scadono insieme, il vecchio cap di 8192 le scartava perdendo anche gli
    aggiornamenti recenti; ora il resto resta in heap per i tick successivi;
  - `fill_chunk`: lattice dei corner del noise grotte (celle 6) e delle tasche
    di ghiaia (celle 3) precalcolati per chunk, piani x-interpolati riusati per
    i 6 y della cella (stesse operazioni di `noise3`: risultati bit-identici);
    minerali/ghiaia/pietra risolti solo per i blocchi visibili; buffer alberi
    per chunk; visibilità lookahead via bitset per chunk (niente hash lookup
    per ogni blocco nascosto); `phantom_fill_chunk_net_u8` scrive direttamente
    i byte in ordine di rete (gruppi di 8 invertiti) filtrando le torce, senza
    buffer u16 + conversione in C;
  - `load_chunk`: percorso rapido per colonne senza delta né alberi in cima
    (pendenza max 1 blocco: il blocco sotto la superficie è sempre solido e
    mai esposto), percorso esatto per delta/alberi/vicinanze; `is_exposed`
    economico per la fascia superficiale (grotta solo da h-8);
  - `save_deltas`: rename atomico diretto (niente remove+rename).
- **C (`vendor/bareiron`)**:
  - `main.c`: ciclo guidato da `select()` (prima busy-spin al 100% di un core
    con un client connesso; `recv_all`/`send_all` giravano a vuoto perché
    `task_yield()` è vuota fuori da ESP); tick e scadenze lookahead girano in
    base al tempo anche senza client connessi;
  - uscita bufferizzata per client (1 MiB) + `SO_SNDBUF` 1 MiB: una `send()`
    per campo (fino a ~200 syscall per pacchetto chunk) → ~1 flush per chunk;
  - cache chunk M6: file swap tenuto aperto con buffer 256 KiB, controllo
    `fwrite`/`fread` corretto (prima sommava elementi e byte e falliva sempre:
    lo swap-in su disco non è mai avvenuto), vittime scritte su disco solo se
    già riusate almeno una volta (0 MB al login), hit/miss inviati direttamente
    dalla entry senza copie intermedie, invalidazione mirata del solo chunk
    toccato (prima ogni blocco rotto svuotava cache RAM 6,5 MB e file swap);
  - `buildChunkSectionTo`: percorso fantasma senza precompute upstream di
    anchor/feature/altezze; `sc_chunkDataAndUpdateLight` su miss chiama una
    sola FFI bulk (`phantom_bridge_fill_chunk_net`) che scrive tutto il chunk
    in ordine di rete direttamente nella entry; niente overlay `block_changes`
    per sezione in modalità fantasma (i delta Rust sono la fonte unica);
    luci precompilate (26 array da 2050 B pronti);
  - hardening da issue upstream `p2r3/bareiron`: #208 (Click Container con
    slot 255: guardia `slot != 255` anche nel ramo item e nel re-sync mode 4)
    e #209 (click su `window_id == 2` rifiutato se la chest non è aperta;
    `releaseChestViewers` azzera `craft_items`/flag 0x80 ai giocatori che
    avevano la chest aperta quando i dati vengono liberati o riusati).
    Verifica: `smoke/exploit_click_test.py`.

## Decisioni di design (fissate)

1. **Rust solo dove serve.** Il core scritto in Rust (`phantom-core`) copre
   protocollo minimale (VarInt senza allocazioni), materializzazione dei chunk
   e delta. Tick di gioco, pacchetti e networking restano nel C originale di
   bareiron — niente riscrittura totale, niente ORM/librerie inutili.
2. **Chunk fantasma.** Il server invia/memorizza solo i blocchi **esposti
   all'aria** (superficie, caverne, gallerie). Tutto il resto è aria: il
   terreno vero viene rigenerato dal seed al bisogno. Altezze da value
   noise multi-ottava smoothstep (celle 14/6/3, quote 60..74): funzione pura
   del seed, continua ai bordi chunk e alle coordinate negative; il mondo è
   proceduralmente infinito come in vanilla (per design).
3. **Lookahead a strati con timer 30 s.** Scavando un blocco, il server
   materializza subito lo strato esposto (Y−1) e precarica quello sotto
   (Y−2). Se Y−2 non viene esposto entro **30 s dal caricamento**, torna aria
   e la RAM viene liberata; dal client non si vede differenza. Se viene
   scavato in tempo, diventa il nuovo strato esposto (non scade mai) e un
   nuovo lookahead parte sotto di esso.
4. **Delta permanenti.** Solo i blocchi rotti/piazzati dai player vengono
   salvati (su disco, formato binario `PHD1` in `phantom.bin`, 14 B/delta);
   alla rigenerazione da seed vengono riapplicati sullo strato fantasma.
5. **Obiettivo primario: RAM e CPU del server.** In memoria restano delta,
   lookahead recenti (30 s) e una cache chunk per player (10 chunk in RAM,
   swap su disco condiviso tenuto aperto; le vittime mai riusate non vengono
   scritte). Il budget tipo 400 KB dell'ESP32 è qui una disciplina misurabile
   (contatori `delta_count`/`lookahead_count`), non un limite fisico; le
   misure prima/dopo sono nella sezione Ottimizzazioni.
6. **OP (`ops.txt`) e permessi granulari.** Se non c'è nessun OP
   configurato, il primo login diventa OP in automatico (nome salvato in
   `ops.txt` nella cwd del server). `PermsServer.java` (JVM figlia)
   gestisce livelli 0..4 e ricarica `ops.txt`/`ops.json` da disco quando
   cambiano (`name` o `name:level`); dopo `/deop` di tutti gli OP l'auto-OP
   non si riattiva. Gli OP hanno i comandi in chat, sia con prefisso `!`
   (pacchetto chat 0x09) sia vanilla con `/` (pacchetti comando 0x07/0x08):
   `gamemode <mode> [player]`, `op <player>`, `deop <player>`, `help`, `msg`.
   `Declare Commands 0x10` è granulare per livello: `0..1` → `help`, `msg`;
   `2` → +`gamemode`; `3..4` → +`op`, `deop`. In offline-mode il nome è
   dichiarato dal client: filtro MVP, non autenticazione.

7. **Sincronizzazione gamemode (niente "finta creative").** Al login (prima
   del burst dei chunk) e a ogni Respawn (`0x4B`) il server invia per `self`
   `Player Abilities 0x39`, `Entity Event 0x1E (24..28)` e `Player Info
   Update 0x3F (add_player | update_game_mode)`: elimina la finestra di 14 s
   a `permissionLevel=0` (F3+N / F3+F4) e lo scarto di `update_game_mode`
   per UUID ignoto. Il `gamemode` è persistito in `world.bin` e preservato
   al reconnect. Ogni cambio gamemode manda la sequenza vanilla: Game Event
   3 (`change_game_mode`), Player Abilities, `Player Info Update 0x3F`
   action `update_game_mode` (0x04) con UUID + gamemode, Game Event 3,
   Player Abilities; anche `add_player` (0x05 = add + update_game_mode)
   include il gamemode. Dopo `op`/`deop` il target riceve l'Entity Event
   24..28 e un nuovo Declare Commands coerente col livello.
   Creative/Spectator lato server completi: `0x37 set_creative_mode_slot`
   (`DataComponentPatch` length-prefixed), `0x23 pick_item_from_block`,
   `0x27 player_abilities` (volo senza danno da caduta), stack infiniti in
   creative, guardie Spectator + rollback autorevole `0x08 sc_blockUpdate`
   prima di `0x04 block_changed_ack`, e gravità per-tick dei mob quando
   viene scavato il blocco sotto i loro piedi.

### Smoke test

- `smoke/perms_login_respawn_test.py` — login/permessi/respawn/gamemode:
  burst pre-chunk, livelli granulari 0..4, hot-reload `ops.txt` (`name:level`),
  `/deop` totale senza auto-OP.
- `smoke/true_creative_mob_test.py` — creative/spettatore lato server:
  `set_creative_mode_slot`, `pick_item_from_block`, volo, stack infiniti,
  rollback spectatore, gravità mob.
- `smoke/gamemode_sync_test.py` — sincronizzazione gamemode (`0x39`, `0x3F`,
  Game Event 3, persistenza/reconnect).
- `smoke/bot.py` (chunk fantasma, scavo, lookahead, delta),
  `smoke/op_test.py`, `smoke/vanilla_cmd_test.py`,
  `smoke/exploit_click_test.py`, `smoke/whitelist_test.py`,
  `smoke/measure.py`, `smoke/bench_login.py`, `smoke/dig_bench.py`.

## Struttura

```
bareiron-win/
  Cargo.toml              workspace Rust
  phantom-core/           core Rust selettivo (lib + staticlib/cdylib per FFI)
    src/lib.rs            PhantomWorld: terreno da seed, esposizione, lookahead, delta, VarInt
    include/phantom_core.h
    examples/bench.rs     micro-bench: load_chunk / fill_chunk / scadenza
    examples/sim.rs       demo nativa con orologio simulato
  c-host/main.c           host C minimale che usa phantom-core via FFI (skeleton)
  vendor/bareiron/        sorgente C originale di bareiron (GPL-3.0), base da integrare
```

## Stato

Skeleton verificato: `cargo test` 11/11 (superficie visibile/profondo nascosto,
scavo + scadenza lookahead a 30 s, persistenza delta dopo rigenerazione,
rientro dopo scavo con lookahead sotto la nuova superficie, coerenza
`fill_chunk`/`visible_block`, acque/biomi/minerali/alberi, roundtrip VarInt),
più demo nativa `cargo run --example sim`, micro-bench
`cargo run --release --example bench` e host C compilato e linkato con MSVC
(`c-host/phantom-host.exe`) che chiama il core via FFI.

### Roadmap (prossimi passi, in ordine)

1. **Integrare bareiron in C per Windows**: generare `registries.h` dal JAR
   vanilla 1.21.8, compilare con MSVC/MinGW già previsto da `build.sh` upstream.
2. **Collegare il fantasma a `packets.c`**: quando il C costruisce un chunk,
   chiede ogni blocco a `phantom_get_block()` invece che al worldgen pieno;
   gli scavi passano da `phantom_dig()` e generano BlockUpdate.
3. **Persistenza delta reale**: formato binario su disco al posto del testo skeleton.
4. **Tunnel online (resta da fare)**: esporre la 25565 via tunnel TCP
   (playit.gg/ngrok/zrok — Cloudflare Tunnel non adatto a TCP arbitrario);
   serve un account/agente esterno lato utente. Whitelist e tuning WAN
   (timeout 30 s) sono già implementati (vedi M4).

Nota licenza: bareiron è GPL-3.0; questo progetto ne eredita i vincoli.

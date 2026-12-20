#include <stdio.h>
#include <string.h>

#ifdef ESP_PLATFORM
  #include "lwip/sockets.h"
  #include "lwip/netdb.h"
  #include "esp_task_wdt.h"
#else
  #ifdef _WIN32
    #include <winsock2.h>
    #include <ws2tcpip.h>
  #else
    #include <arpa/inet.h>
  #endif
  #include "win_compat.h"
#endif

#include "globals.h"
#include "tools.h"
#include "varnum.h"
#include "registries.h"
#include "worldgen.h"
#include "phantom_bridge.h"
#include "crafting.h"
#include "procedures.h"
#include "packets.h"
#include "perms.h"
#include "serialize.h"

// S->C Status Response (server list ping)
int sc_statusResponse (int client_fd) {

  char header[] = "{"
    "\"version\":{\"name\":\"1.21.8\",\"protocol\":772},"
    "\"description\":{\"text\":\"";
  char footer[] = "\"}}";

  uint16_t string_len = sizeof(header) + sizeof(footer) + motd_len - 2;

  writeVarInt(client_fd, 1 + string_len + sizeVarInt(string_len));
  writeByte(client_fd, 0x00);

  writeVarInt(client_fd, string_len);
  send_all(client_fd, header, sizeof(header) - 1);
  send_all(client_fd, motd, motd_len);
  send_all(client_fd, footer, sizeof(footer) - 1);

  return 0;
}

// C->S Handshake
int cs_handshake (int client_fd) {
  printf("Received Handshake:\n");

  printf("  Protocol version: %d\n", (int)readVarInt(client_fd));
  readString(client_fd);
  if (recv_count == -1) return 1;
  printf("  Server address: %s\n", recv_buffer);
  printf("  Server port: %u\n", readUint16(client_fd));
  int intent = readVarInt(client_fd);
  if (intent == VARNUM_ERROR) return 1;
  printf("  Intent: %d\n\n", intent);
  setClientState(client_fd, intent);

  return 0;
}

// C->S Login Start
int cs_loginStart (int client_fd, uint8_t *uuid, char *name) {
  printf("Received Login Start:\n");

  readString(client_fd);
  if (recv_count == -1) return 1;
  strncpy(name, (char *)recv_buffer, 16 - 1);
  name[16 - 1] = '\0';
  // Sanitizza il nome: spazi/controlli (<= ' ') diventano '_' per evitare
  // iniezioni nel protocollo PermsServer e nomi non validi lato client.
  for (int i = 0; i < 16 - 1 && name[i] != '\0'; i++) {
    unsigned char c = (unsigned char)name[i];
    if (c <= ' ') name[i] = '_';
  }
  if (name[0] == '\0') strcpy(name, "Player");
  printf("  Player name: %s\n", name);
  recv_count = recv_all(client_fd, recv_buffer, 16, false);
  if (recv_count == -1) return 1;
  memcpy(uuid, recv_buffer, 16);
  printf("  Player UUID: ");
  for (int i = 0; i < 16; i ++) printf("%x", uuid[i]);
  printf("\n\n");

  return 0;
}

static int name_equal_ignore_case (const char *a, const char *b) {
  while (*a && *b) {
    char ca = *a, cb = *b;
    if (ca >= 'A' && ca <= 'Z') ca += 32;
    if (cb >= 'A' && cb <= 'Z') cb += 32;
    if (ca != cb) return 0;
    a++; b++;
  }
  return *a == *b;
}

// Cerca un player_data per nome (case-insensitive), anche se offline.
// Le entry non allocate hanno UUID tutto a zero e vengono ignorate.
static PlayerData *find_player_data_by_name (const char *name) {
  static const uint8_t zero_uuid[16] = {0};
  for (int i = 0; i < MAX_PLAYERS; i++) {
    if (memcmp(player_data[i].uuid, zero_uuid, 16) == 0) continue;
    if (name_equal_ignore_case(player_data[i].name, name)) return &player_data[i];
  }
  return NULL;
}

// Permessi nativi Java: abilities e gate dei comandi li decide PermsServer.
// Fallback (JVM assente) con le stesse regole vanilla.
static uint8_t perm_abilities (int gm) {
  int flags = perms_abilities(gm);
  if (flags >= 0) return (uint8_t)flags;
  if (gm == 1) return 0x0D; // creativo
  if (gm == 3) return 0x07; // spettatore
  return 0x00;
}

static int perm_allows (const PlayerData *p, const char *action) {
  int r = perms_can((int)p->is_op, action);
  if (r >= 0) return r;
  int req = 2;
  if (!strcmp(action, "op") || !strcmp(action, "deop")) req = 3;
  else if (!strcmp(action, "help") || !strcmp(action, "msg")) req = 0;
  return ((int)p->is_op >= req) ? 1 : 0;
}

// Whitelist (M4): whitelist.txt nella working directory del server, un nome
// giocatore per riga; righe vuote e '#...' sono ignorate, confronto
// case-insensitive. File assente = nessuna whitelist (tutti ammessi, come
// upstream); file presente (anche vuoto) = solo i nomi elencati.
// NB: il server e' offline-mode, quindi il nome e' dichiarato dal client:
// la whitelist per nome e' un filtro MVP, non un'autenticazione.
int whitelist_allows (const char *name) {
  FILE *f = fopen("whitelist.txt", "r");
  if (!f) return 1;
  char line[64];
  int allowed = 0;
  while (fgets(line, sizeof(line), f)) {
    char *s = line;
    while (*s == ' ' || *s == '\t') s++;
    char *e = s + strlen(s);
    while (e > s && (e[-1] == '\n' || e[-1] == '\r' || e[-1] == ' ' || e[-1] == '\t')) {
      *--e = '\0';
    }
    if (!*s || *s == '#') continue;
    if (name_equal_ignore_case(s, name)) { allowed = 1; break; }
  }
  fclose(f);
  return allowed;
}

int ops_set (const char *name, int make_op) {
  if (make_op) {
    FILE *f = fopen("ops.txt", "a");
    if (!f) return 1;
    fprintf(f, "%s\n", name);
    fclose(f);
    return 0;
  }
  FILE *f = fopen("ops.txt", "r");
  if (!f) return 0;
  char kept[2048];
  size_t kept_len = 0;
  kept[0] = '\0';
  char line[64];
  while (fgets(line, sizeof(line), f)) {
    char *s = line;
    while (*s == ' ' || *s == '\t') s++;
    char *e = s + strlen(s);
    while (e > s && (e[-1] == '\n' || e[-1] == '\r' || e[-1] == ' ' || e[-1] == '\t')) {
      *--e = '\0';
    }
    if (!*s || *s == '#' || name_equal_ignore_case(s, name)) continue;
    size_t len = strlen(s) + 1;
    if (kept_len + len < sizeof(kept)) {
      memcpy(kept + kept_len, s, len - 1);
      kept_len += len - 1;
      kept[kept_len++] = '\n';
      kept[kept_len] = '\0';
    }
  }
  fclose(f);
  remove("ops.txt");
  f = fopen("ops.txt", "w");
  if (!f) return 1;
  fputs(kept, f);
  fclose(f);
  return 0;
}

// OP: ops.txt nella working directory del server, un nome per riga (stesso
// formato della whitelist). Se nessun OP e' configurato, il primo giocatore
// che entra diventa OP e il suo nome viene scritto in ops.txt.
int ops_allows (const char *name) {
  FILE *f = fopen("ops.txt", "r");
  int any = 0, allowed = 0;
  if (f) {
    char line[64];
    while (fgets(line, sizeof(line), f)) {
      char *s = line;
      while (*s == ' ' || *s == '\t') s++;
      char *e = s + strlen(s);
      while (e > s && (e[-1] == '\n' || e[-1] == '\r' || e[-1] == ' ' || e[-1] == '\t')) {
        *--e = '\0';
      }
      if (!*s || *s == '#') continue;
      any = 1;
      if (name_equal_ignore_case(s, name)) { allowed = 1; break; }
    }
    fclose(f);
  }
  if (!allowed && !any) {
    ops_set(name, 1);
    printf("OP: %s e' il primo OP (aggiunto a ops.txt)\n\n", name);
    return 1;
  }
  return allowed;
}

// S->C Login Disconnected (stato LOGIN, packet id 0x00: componente JSON)
int sc_loginDisconnected (int client_fd, const char *reason) {
  char json[256];
  snprintf(json, sizeof(json), "{\"text\":\"%s\"}", reason);
  int len = strlen(json);
  writeVarInt(client_fd, 1 + sizeVarInt(len) + len);
  writeByte(client_fd, 0x00);
  writeVarInt(client_fd, len);
  send_all(client_fd, json, len);
  return 0;
}

// S->C Login Success
int sc_loginSuccess (int client_fd, uint8_t *uuid, char *name) {
  printf("Sending Login Success...\n\n");

  uint8_t name_length = strlen(name);
  writeVarInt(client_fd, 1 + 16 + sizeVarInt(name_length) + name_length + 1);
  writeVarInt(client_fd, 0x02);
  send_all(client_fd, uuid, 16);
  writeVarInt(client_fd, name_length);
  send_all(client_fd, name, name_length);
  writeVarInt(client_fd, 0);

  return 0;
}

int cs_clientInformation (int client_fd) {
  int tmp;
  printf("Received Client Information:\n");
  readString(client_fd);
  if (recv_count == -1) return 1;
  printf("  Locale: %s\n", recv_buffer);
  tmp = readByte(client_fd);
  if (recv_count == -1) return 1;
  printf("  View distance: %d\n", tmp);
  tmp = readVarInt(client_fd);
  if (recv_count == -1) return 1;
  printf("  Chat mode: %d\n", tmp);
  tmp = readByte(client_fd);
  if (recv_count == -1) return 1;
  if (tmp) printf("  Chat colors: on\n");
  else printf("  Chat colors: off\n");
  tmp = readByte(client_fd);
  if (recv_count == -1) return 1;
  printf("  Skin parts: %d\n", tmp);
  tmp = readVarInt(client_fd);
  if (recv_count == -1) return 1;
  if (tmp) printf("  Main hand: right\n");
  else printf("  Main hand: left\n");
  tmp = readByte(client_fd);
  if (recv_count == -1) return 1;
  if (tmp) printf("  Text filtering: on\n");
  else printf("  Text filtering: off\n");
  tmp = readByte(client_fd);
  if (recv_count == -1) return 1;
  if (tmp) printf("  Allow listing: on\n");
  else printf("  Allow listing: off\n");
  tmp = readVarInt(client_fd);
  if (recv_count == -1) return 1;
  printf("  Particles: %d\n\n", tmp);
  return 0;
}

// S->C Clientbound Known Packs
int sc_knownPacks (int client_fd) {
  printf("Sending Server's Known Packs\n\n");
  char known_packs[] = {
    0x0e, 0x01, 0x09, 0x6d, 0x69, 0x6e,
    0x65, 0x63, 0x72, 0x61, 0x66, 0x74, 0x04, 0x63,
    0x6f, 0x72, 0x65, 0x06, 0x31, 0x2e, 0x32, 0x31,
    0x2e, 0x38
  };
  writeVarInt(client_fd, 24);
  send_all(client_fd, &known_packs, 24);
  return 0;
}

// C->S Serverbound Plugin Message
int cs_pluginMessage (int client_fd) {
  printf("Received Plugin Message:\n");
  readString(client_fd);
  if (recv_count == -1) return 1;
  printf("  Channel: \"%s\"\n", recv_buffer);
  if (strcmp((char *)recv_buffer, "minecraft:brand") == 0) {
    readString(client_fd);
    if (recv_count == -1) return 1;
    printf("  Brand: \"%s\"\n", recv_buffer);
  }
  printf("\n");
  return 0;
}

// S->C Clientbound Plugin Message
int sc_sendPluginMessage (int client_fd, const char *channel, const uint8_t *data, size_t data_len) {
  printf("Sending Plugin Message\n\n");
  int channel_len = (int)strlen(channel);

  writeVarInt(client_fd, 1 + sizeVarInt(channel_len) + channel_len + sizeVarInt(data_len) + data_len);
  writeByte(client_fd, 0x01);

  writeVarInt(client_fd, channel_len);
  send_all(client_fd, channel, channel_len);

  writeVarInt(client_fd, data_len);
  send_all(client_fd, data, data_len);

  return 0;
}

// S->C Finish Configuration
int sc_finishConfiguration (int client_fd) {
  writeVarInt(client_fd, 1);
  writeVarInt(client_fd, 0x03);
  return 0;
}

// S->C Login (play)
int sc_loginPlay (int client_fd) {

  writeVarInt(client_fd, 47 + sizeVarInt(MAX_PLAYERS) + sizeVarInt(VIEW_DISTANCE) * 2);
  writeByte(client_fd, 0x2B);
  // entity id
  writeUint32(client_fd, client_fd);
  // hardcore
  writeByte(client_fd, false);
  // dimensions
  writeVarInt(client_fd, 1);
  writeVarInt(client_fd, 9);
  const char *dimension = "overworld";
  send_all(client_fd, dimension, 9);
  // maxplayers
  writeVarInt(client_fd, MAX_PLAYERS);
  // view distance
  writeVarInt(client_fd, VIEW_DISTANCE);
  // sim distance
  writeVarInt(client_fd, VIEW_DISTANCE);
  // reduced debug info
  writeByte(client_fd, 0);
  // respawn screen
  writeByte(client_fd, true);
  // limited crafting
  writeByte(client_fd, false);
  // dimension id (from server-sent registries)
  // the server only sends "overworld"
  writeVarInt(client_fd, 0);
  // dimension name
  writeVarInt(client_fd, 9);
  send_all(client_fd, dimension, 9);
  // hashed seed
  writeUint64(client_fd, 0x0123456789ABCDEF);
  // gamemode (per-player; defaults to the GAMEMODE macro)
  PlayerData *login_player;
  writeByte(client_fd, getPlayerData(client_fd, &login_player) ? GAMEMODE : login_player->gamemode);
  // previous gamemode
  writeByte(client_fd, 0xFF);
  // is debug
  writeByte(client_fd, 0);
  // is flat
  writeByte(client_fd, 0);
  // has death location
  writeByte(client_fd, 0);
  // portal cooldown
  writeVarInt(client_fd, 0);
  // sea level
  writeVarInt(client_fd, 63);
  // secure chat
  writeByte(client_fd, 0);
  // Declare Commands: senza questo pacchetto il client vanilla non
  // conosce nessun comando "/..." (albero completo solo per gli OP)
  sc_declareCommands(client_fd, !getPlayerData(client_fd, &login_player) ? (int)login_player->is_op : 0);

  return 0;

}

// S->C Synchronize Player Position
int sc_synchronizePlayerPosition (int client_fd, double x, double y, double z, float yaw, float pitch) {

  writeVarInt(client_fd, 61 + sizeVarInt(-1));
  writeByte(client_fd, 0x41);

  // Teleport ID
  writeVarInt(client_fd, -1);

  // Position
  writeDouble(client_fd, x);
  writeDouble(client_fd, y);
  writeDouble(client_fd, z);

  // Velocity
  writeDouble(client_fd, 0);
  writeDouble(client_fd, 0);
  writeDouble(client_fd, 0);

  // Angles (Yaw/Pitch)
  writeFloat(client_fd, yaw);
  writeFloat(client_fd, pitch);

  // Flags
  writeUint32(client_fd, 0);

  return 0;

}

// S->C Set Default Spawn Position
int sc_setDefaultSpawnPosition (int client_fd, int64_t x, int64_t y, int64_t z) {

  writeVarInt(client_fd, sizeVarInt(0x5A) + 12);
  writeVarInt(client_fd, 0x5A);

  writeUint64(client_fd, ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF));
  writeFloat(client_fd, 0);

  return 0;
}

// S->C Player Abilities (clientbound)
int sc_playerAbilities (int client_fd, uint8_t flags) {

  writeVarInt(client_fd, 10);
  writeByte(client_fd, 0x39);

  writeByte(client_fd, flags);
  writeFloat(client_fd, 0.05f);
  writeFloat(client_fd, 0.1f);

  return 0;
}

// S->C Update Time
int sc_updateTime (int client_fd, uint64_t ticks) {

  writeVarInt(client_fd, 18);
  writeVarInt(client_fd, 0x6A);

  uint64_t world_age = get_program_time() / 50000;
  writeUint64(client_fd, world_age);
  writeUint64(client_fd, ticks);
  writeByte(client_fd, true);

  return 0;
}

// S->C Game Event 13 (Start waiting for level chunks)
// S->C Game Event (0x22): event u8 (mapper) + value f32.
// Event 3 = change_game_mode: il client cambia gamemode all'istante, senza
// respawn ne' ricarica dei chunk (essenziale con VIEW_DISTANCE alto).
int sc_gameEvent (int client_fd, uint8_t event, float value) {
  writeVarInt(client_fd, 6);
  writeByte(client_fd, 0x22);
  writeByte(client_fd, event);
  writeFloat(client_fd, value);
  return 0;
}

int sc_startWaitingForChunks (int client_fd) {
  writeVarInt(client_fd, 6);
  writeByte(client_fd, 0x22);
  writeByte(client_fd, 13);
  writeUint32(client_fd, 0);
  return 0;
}

// S->C Set Center Chunk
int sc_setCenterChunk (int client_fd, int x, int y) {
  writeVarInt(client_fd, 1 + sizeVarInt(x) + sizeVarInt(y));
  writeByte(client_fd, 0x57);
  writeVarInt(client_fd, x);
  writeVarInt(client_fd, y);
  return 0;
}

/* bareiron-win (M6): cache RAM per-player degli ultimi 10 chunk (sezioni)
 * inviati, con swap su disco per le entry espulse (LRU). Chiave player =
 * client_fd. Attiva solo con il ponte fantasma abilitato: a ponte spento
 * il percorso upstream resta identico (nessuna cache). */
#define CHUNK_CACHE_SLOTS 10
#define CHUNK_CACHE_PLAYERS 8
#define CHUNK_SWAP_MAX 4096
#define CHUNK_SWAP_BYTES (8 + 20 + 20 + 20 * 4096) // cx, cz, biome, is_air, sezioni

typedef struct {
  int cx, cz;
  int valid;
  unsigned long long stamp;
    /// Scene di swap: la vecchia entry finisce su disco solo se e' gia' stata
    /// riusata almeno una volta (hit): i chunk del burst di login, mai
    /// richiesti due volte, non vengono scritti inutilmente (0 MB invece di ~330).
    uint8_t reusable;
    uint8_t biome[20];
    uint8_t is_air[20];
    uint8_t sections[20][4096];
} chunk_cache_entry;

typedef struct {
  int fd; // 0 = slot player libero
  chunk_cache_entry entries[CHUNK_CACHE_SLOTS];
} chunk_cache_player;

static chunk_cache_player chunk_cache[CHUNK_CACHE_PLAYERS];
static unsigned long long chunk_cache_stamp = 0;
static chunk_cache_entry *chunk_cache_last = NULL; // ultima entry trovata/caricata

typedef struct {
  int used;
  int player_fd;
  int cx, cz;
  long offset;
  uint32_t len;
} chunk_swap_rec;

static chunk_swap_rec chunk_swap_index[CHUNK_SWAP_MAX];
static long chunk_swap_end = 0;
static int chunk_swap_started = 0;

static unsigned long chunk_cache_hits = 0;
static unsigned long chunk_cache_swaps = 0;
static unsigned long chunk_cache_stores = 0;

// File di swap tenuto aperto con buffer grande: prima ogni vittima faceva
// fopen/fseek/fwrite/fflush/fclose (centinaia di MB e migliaia di open al login).
static FILE *chunk_swap_fp = NULL;
static char chunk_swap_iobuf[262144];

static void chunk_swap_close (void) {
  if (chunk_swap_fp) {
    fflush(chunk_swap_fp);
    fclose(chunk_swap_fp);
    chunk_swap_fp = NULL;
  }
}

static FILE *chunk_swap_open (void) {
  if (chunk_swap_fp) return chunk_swap_fp;
  FILE *f = fopen("chunkswap.bin", "r+b");
  if (!f) f = fopen("chunkswap.bin", "wb+");
  if (!f) return NULL;
  setvbuf(f, chunk_swap_iobuf, _IOFBF, sizeof(chunk_swap_iobuf));
  chunk_swap_fp = f;
  return f;
}

// scrive una entry espulsa in append sul file di swap e la indicizza
static void chunk_swap_write (int player_fd, chunk_cache_entry *e) {
  if (!e || !e->valid) return;
  if (!e->reusable) return; // mai riusata: non vale la pena scriverla su disco
  int idx = -1;
  for (int i = 0; i < CHUNK_SWAP_MAX; i++) {
    if (!chunk_swap_index[i].used) { idx = i; break; }
  }
  if (idx < 0) return; // indice pieno: si salta la scrittura

  if (!chunk_swap_started) {
    // prima scrittura della run: tronca l'eventuale file precedente
    chunk_swap_started = 1;
    chunk_swap_end = 0;
    chunk_swap_close();
    FILE *t = fopen("chunkswap.bin", "wb");
    if (t) fclose(t);
  }

  FILE *f = chunk_swap_open();
  if (!f) return;
  if (fseek(f, (long)chunk_swap_end, SEEK_SET) != 0) return;

  // Ogni fwrite ritorna il numero di elementi scritti (non byte): verifica
  // per chiamata (prima si sommavano elementi e byte e il controllo falliva
  // sempre, quindi lo swap su disco non veniva mai indicizzato).
  int32_t cx = e->cx, cz = e->cz;
  int ok = 1;
  ok &= (fwrite(&cx, sizeof(cx), 1, f) == 1);
  ok &= (fwrite(&cz, sizeof(cz), 1, f) == 1);
  ok &= (fwrite(e->biome, 1, sizeof(e->biome), f) == sizeof(e->biome));
  ok &= (fwrite(e->is_air, 1, sizeof(e->is_air), f) == sizeof(e->is_air));
  ok &= (fwrite(e->sections, 1, sizeof(e->sections), f) == sizeof(e->sections));
  if (!ok) return; // scrittura incompleta

  chunk_swap_index[idx].used = 1;
  chunk_swap_index[idx].player_fd = player_fd;
  chunk_swap_index[idx].cx = e->cx;
  chunk_swap_index[idx].cz = e->cz;
  chunk_swap_index[idx].offset = chunk_swap_end;
  chunk_swap_index[idx].len = CHUNK_SWAP_BYTES;
  chunk_swap_end += CHUNK_SWAP_BYTES;
}

// swap-in: cerca (player, cx, cz) nell'indice e legge i dati in dst
static int chunk_swap_read (int player_fd, int cx, int cz, chunk_cache_entry *dst) {
  if (!dst) return 0;
  dst->valid = 0; // in caso di lettura fallita la vittima resta invalida
  if (!chunk_swap_started) return 0;
  for (int i = 0; i < CHUNK_SWAP_MAX; i++) {
    chunk_swap_rec *r = &chunk_swap_index[i];
    if (!r->used || r->player_fd != player_fd || r->cx != cx || r->cz != cz) continue;

    FILE *f = chunk_swap_fp;
    if (!f) return 0;
    fflush(f); // rende visibili alla lettura le scritture nel buffer
    if (fseek(f, r->offset, SEEK_SET) != 0) return 0;
    int32_t fx = 0, fz = 0;
    int ok = 1;
    ok &= (fread(&fx, sizeof(fx), 1, f) == 1);
    ok &= (fread(&fz, sizeof(fz), 1, f) == 1);
    ok &= (fread(dst->biome, 1, sizeof(dst->biome), f) == sizeof(dst->biome));
    ok &= (fread(dst->is_air, 1, sizeof(dst->is_air), f) == sizeof(dst->is_air));
    ok &= (fread(dst->sections, 1, sizeof(dst->sections), f) == sizeof(dst->sections));
    if (!ok) return 0;
    (void)fx; (void)fz; // coordinate ridondanti: la chiave e' l'indice

    dst->cx = cx;
    dst->cz = cz;
    dst->valid = 1;
    dst->reusable = 1;
    dst->stamp = ++chunk_cache_stamp;
    r->used = 0; // niente doppioni: il record viene rimosso dopo lo swap-in
    chunk_cache_swaps++;
    return 1;
  }
  return 0;
}

// elimina tutti i record swap di un player (fd riusato/uscito)
static void chunk_swap_drop_player (int player_fd) {
  for (int i = 0; i < CHUNK_SWAP_MAX; i++) {
    if (chunk_swap_index[i].used && chunk_swap_index[i].player_fd == player_fd) {
      chunk_swap_index[i].used = 0;
    }
  }
}

// slot cache del player; se tutti occupati riusa quello piu' vecchio
static chunk_cache_player *chunk_cache_player_slot (int client_fd) {
  int free_idx = -1;
  for (int i = 0; i < CHUNK_CACHE_PLAYERS; i++) {
    if (chunk_cache[i].fd == client_fd) return &chunk_cache[i];
    if (chunk_cache[i].fd == 0 && free_idx < 0) free_idx = i;
  }
  if (free_idx < 0) {
    // nessuno slot libero: prendi il player con la entry piu' vecchia
    free_idx = 0;
    unsigned long long best = ~0ULL;
    for (int i = 0; i < CHUNK_CACHE_PLAYERS; i++) {
      unsigned long long mx = 0;
      for (int j = 0; j < CHUNK_CACHE_SLOTS; j++) {
        if (chunk_cache[i].entries[j].valid && chunk_cache[i].entries[j].stamp > mx) {
          mx = chunk_cache[i].entries[j].stamp;
        }
      }
      if (mx < best) { best = mx; free_idx = i; }
    }
  }
  chunk_swap_drop_player(chunk_cache[free_idx].fd);
  memset(&chunk_cache[free_idx], 0, sizeof(chunk_cache[free_idx]));
  chunk_cache[free_idx].fd = client_fd;
  return &chunk_cache[free_idx];
}

static chunk_cache_entry *chunk_cache_entry_find (chunk_cache_player *p, int cx, int cz) {
  for (int i = 0; i < CHUNK_CACHE_SLOTS; i++) {
    if (p->entries[i].valid && p->entries[i].cx == cx && p->entries[i].cz == cz) {
      return &p->entries[i];
    }
  }
  return NULL;
}

// slot libero del player o vittima LRU (minor stamp)
static chunk_cache_entry *chunk_cache_entry_free_or_victim (chunk_cache_player *p) {
  for (int i = 0; i < CHUNK_CACHE_SLOTS; i++) {
    if (!p->entries[i].valid) return &p->entries[i];
  }
  chunk_cache_entry *victim = &p->entries[0];
  for (int i = 1; i < CHUNK_CACHE_SLOTS; i++) {
    if (p->entries[i].stamp < victim->stamp) victim = &p->entries[i];
  }
  return victim;
}

/* 1 = entry in RAM valida per (player, cx, cz) dopo la chiamata (hit RAM o
 * swap-in riuscito, in chunk_cache_last); 0 = miss: il chiamante rigenera. */
static int chunk_cache_find_or_load (int client_fd, int cx, int cz) {
  chunk_cache_player *p = chunk_cache_player_slot(client_fd);
  if (!p) return 0;

  chunk_cache_entry *e = chunk_cache_entry_find(p, cx, cz);
  if (e) {
    e->stamp = ++chunk_cache_stamp;
    e->reusable = 1;
    chunk_cache_last = e;
    chunk_cache_hits++;
    return 1;
  }

  // miss RAM: prova lo swap su disco nella vittima LRU
  chunk_cache_entry *victim = chunk_cache_entry_free_or_victim(p);
  if (victim->valid) chunk_swap_write(client_fd, victim);
  if (chunk_swap_read(client_fd, cx, cz, victim)) {
    chunk_cache_last = victim;
    return 1;
  }
  return 0;
}

static void chunk_cache_store (int client_fd, int cx, int cz,
                               const uint8_t biome[20], const uint8_t is_air[20],
                               const uint8_t sections[20][4096]) {
  chunk_cache_player *p = chunk_cache_player_slot(client_fd);
  if (!p) return;

  chunk_cache_entry *e = chunk_cache_entry_find(p, cx, cz);
  if (!e) {
    e = chunk_cache_entry_free_or_victim(p);
    // la vittima espulsa finisce su disco prima di essere sovrascritta
    if (e->valid) chunk_swap_write(client_fd, e);
  }
  e->cx = cx;
  e->cz = cz;
  e->valid = 1;
  e->reusable = 0;
  e->stamp = ++chunk_cache_stamp;
  memcpy(e->biome, biome, sizeof(e->biome));
  memcpy(e->is_air, is_air, sizeof(e->is_air));
  memcpy(e->sections, sections, sizeof(e->sections));
  chunk_cache_last = e;
  chunk_cache_stores++;
}

// Miss: riserva una entry (la vittima LRU e' gia' stata salvata da
// chunk_cache_find_or_load) pronta per essere riempita dal chiamante.
static chunk_cache_entry *chunk_cache_reserve_miss (int client_fd, int cx, int cz) {
  chunk_cache_player *p = chunk_cache_player_slot(client_fd);
  if (!p) return NULL;
  chunk_cache_entry *e = chunk_cache_entry_free_or_victim(p);
  if (e->valid) {
    chunk_swap_write(client_fd, e);
    e->valid = 0;
  }
  e->cx = cx;
  e->cz = cz;
  e->reusable = 0;
  e->stamp = 0;
  return e;
}

// svuota cache RAM e indice swap, rimuove il file di swap
void chunk_cache_invalidate_all (void) {
  for (int i = 0; i < CHUNK_CACHE_PLAYERS; i++) {
    chunk_cache[i].fd = 0;
    for (int j = 0; j < CHUNK_CACHE_SLOTS; j++) chunk_cache[i].entries[j].valid = 0;
  }
  chunk_cache_last = NULL;
  memset(chunk_swap_index, 0, sizeof(chunk_swap_index));
  chunk_swap_end = 0;
  chunk_swap_started = 0;
  chunk_swap_close();
  remove("chunkswap.bin");
}

// Invalida solo le entry RAM e i record swap del chunk (cx,cz): un block
// change o la materializzazione di un vicino tocca al piu' pochi chunk.
void chunk_cache_invalidate_chunk (int cx, int cz) {
  for (int i = 0; i < CHUNK_CACHE_PLAYERS; i++) {
    for (int j = 0; j < CHUNK_CACHE_SLOTS; j++) {
      chunk_cache_entry *e = &chunk_cache[i].entries[j];
      if (e->valid && e->cx == cx && e->cz == cz) {
        if (chunk_cache_last == e) chunk_cache_last = NULL;
        e->valid = 0;
      }
    }
  }
  for (int i = 0; i < CHUNK_SWAP_MAX; i++) {
    chunk_swap_rec *r = &chunk_swap_index[i];
    if (r->used && r->cx == cx && r->cz == cz) r->used = 0;
  }
}

void chunk_cache_stats (unsigned long *hits, unsigned long *swaps, unsigned long *stores) {
  if (hits) *hits = chunk_cache_hits;
  if (swaps) *swaps = chunk_cache_swaps;
  if (stores) *stores = chunk_cache_stores;
}

// S->C Chunk Data and Update Light
int sc_chunkDataAndUpdateLight (int client_fd, int _x, int _z) {

  /* bareiron-win (M5): in modalita' fantasma quasi tutte le sezioni sotto
   * la superficie sono tutta aria visibile. Invece del formato palette
   * fisso upstream (4101+ byte/sezione) le mandiamo in formato
   * single-valued (6 byte), come gia' avviene per le 8 sezioni alte.
   * La dimensione del pacchetto va scritta nell'header, quindi le 20
   * sezioni vengono costruite prima (in cache statica) e marcate
   * tutta-aria; il percorso upstream resta identico a ponte spento. */
  static uint8_t cached_sections[20][4096];
  uint8_t cached_biome[20];
  uint8_t section_is_air[20];
  int air_sections = 0;
  const int use_cache = phantom_bridge_enabled();

  int x = _x * 16, z = _z * 16, y;

  // bareiron-win: precarica i lookahead sotto la superficie di questo chunk
  // prima di costruirne le sezioni (il timer parte ora).
  phantom_bridge_chunk_loaded(_x, _z);

  /* hit RAM / swap-in: si invia direttamente dalla entry (nessuna copia);
   * miss: si genera direttamente dentro la entry riservata (niente doppi
   * memcpy da 80 KB). La vittima LRU e' gia' stata salvata su disco da
   * chunk_cache_find_or_load. */
  chunk_cache_entry *ce = NULL;
  if (use_cache) {
    if (chunk_cache_find_or_load(client_fd, _x, _z) && chunk_cache_last) {
      ce = chunk_cache_last;
    } else {
      ce = chunk_cache_reserve_miss(client_fd, _x, _z);
    }
    if (ce) {
      air_sections = 0;
      if (ce->valid) {
        for (int i = 0; i < 20; i++) {
          if (ce->is_air[i]) air_sections++;
        }
      } else {
        // Genera direttamente nella entry con una sola chiamata bulk Rust
        // (niente copia da chunk_section ne' 20 chiamate per sezione).
        phantom_bridge_fill_chunk_net(_x, _z, &ce->sections[0][0]);
        uint8_t biome = getChunkBiome((short)(x / CHUNK_SIZE), (short)(z / CHUNK_SIZE));
        for (int i = 0; i < 20; i++) {
          ce->biome[i] = biome;
          uint8_t is_air = 1;
          const uint8_t *sec = ce->sections[i];
          for (int j = 0; j < 4096; j++) {
            if (sec[j] != B_air) { is_air = 0; break; }
          }
          ce->is_air[i] = is_air;
          if (is_air) air_sections++;
        }
        ce->cx = _x;
        ce->cz = _z;
        ce->valid = 1;
        ce->reusable = 0;
        ce->stamp = ++chunk_cache_stamp;
        chunk_cache_last = ce;
        chunk_cache_stores++;
      }
    } else {
      // Fallback (nessuno slot player): genera in cached_sections come prima.
      phantom_bridge_fill_chunk_net(_x, _z, &cached_sections[0][0]);
      uint8_t biome = getChunkBiome((short)(x / CHUNK_SIZE), (short)(z / CHUNK_SIZE));
      for (int i = 0; i < 20; i++) {
        cached_biome[i] = biome;
        section_is_air[i] = 1;
        const uint8_t *sec = cached_sections[i];
        for (int j = 0; j < 4096; j++) {
          if (sec[j] != B_air) { section_is_air[i] = 0; break; }
        }
        if (section_is_air[i]) air_sections++;
      }
      chunk_cache_store(client_fd, _x, _z, cached_biome, section_is_air, cached_sections);
    }
  }

  const uint8_t (*sec_src)[4096] = ce ? ce->sections : cached_sections;
  const uint8_t *biome_src = ce ? ce->biome : cached_biome;
  const uint8_t *is_air_src = ce ? ce->is_air : section_is_air;

  const int palette_section_size = 4101 + sizeVarInt(256) + sizeof(network_block_palette);
  const int chunk_data_size = use_cache
    ? palette_section_size * (20 - air_sections) + 6 * (12 + air_sections)
    : palette_section_size * 20 + 6 * 12;
  const int light_data_size = 14 + (sizeVarInt(2048) + 2048) * 26;

  writeVarInt(client_fd, 11 + sizeVarInt(chunk_data_size) + chunk_data_size + light_data_size);
  writeByte(client_fd, 0x27);

  writeUint32(client_fd, _x);
  writeUint32(client_fd, _z);

  writeVarInt(client_fd, 0); // omit heightmaps

  writeVarInt(client_fd, chunk_data_size);

  // send 4 chunk sections (up to Y=0) with no blocks
  for (int i = 0; i < 4; i ++) {
    writeUint16(client_fd, 4096); // block count
    writeByte(client_fd, 0); // block bits
    writeVarInt(client_fd, 85); // block palette (bedrock)
    writeByte(client_fd, 0); // biome bits
    writeByte(client_fd, 0); // biome palette
  }
  // yield to idle task
  task_yield();

  // send chunk sections
  for (int i = 0; i < 20; i ++) {
    y = i * 16;
    if (use_cache && is_air_src[i]) {
      // sezione tutta aria visibile: formato single-valued (6 byte)
      writeUint16(client_fd, 4096); // block count
      writeByte(client_fd, 0); // block bits
      writeVarInt(client_fd, 0); // block palette (air)
      writeByte(client_fd, 0); // biome bits
      writeByte(client_fd, biome_src[i]); // biome palette
    } else {
      writeUint16(client_fd, 4096); // block count
      writeByte(client_fd, 8); // bits per entry
      writeVarInt(client_fd, 256); // block palette length
      // block palette as varint buffer
      send_all(client_fd, network_block_palette, sizeof(network_block_palette));
      // chunk section buffer
      uint8_t biome;
      if (use_cache) {
        biome = biome_src[i];
        send_all(client_fd, sec_src[i], 4096);
      } else {
        biome = buildChunkSection(x, y, z);
        send_all(client_fd, chunk_section, 4096);
      }
      // biome data
      writeByte(client_fd, 0); // bits per entry
      writeByte(client_fd, biome); // biome palette
    }
    // yield to idle task
    task_yield();
  }

  // send 8 chunk sections (up to Y=192) with no blocks
  for (int i = 0; i < 8; i ++) {
    writeUint16(client_fd, 4096); // block count
    writeByte(client_fd, 0); // block bits
    writeVarInt(client_fd, 0); // block palette (air)
    writeByte(client_fd, 0); // biome bits
    writeByte(client_fd, 0); // biome palette
  }
  // yield to idle task
  task_yield();

  writeVarInt(client_fd, 0); // omit block entities

  // light data
  writeVarInt(client_fd, 1);
  writeUint64(client_fd, 0b11111111111111111111111111);
  writeVarInt(client_fd, 0);
  writeVarInt(client_fd, 0);
  writeVarInt(client_fd, 0);

  // sky light array: 8 sezioni vuote (0x00) + 18 piene (0xFF), con il
  // prefisso varint 2048 gia' pronto (evita 26 writeVarInt + memset per chunk).
  writeVarInt(client_fd, 26);
  static uint8_t light_sections[26][2 + 2048];
  static int light_sections_ready = 0;
  if (!light_sections_ready) {
    for (int i = 0; i < 26; i++) {
      light_sections[i][0] = 0x80; // varint 2048: 0x80 0x10
      light_sections[i][1] = 0x10;
      memset(light_sections[i] + 2, i < 8 ? 0x00 : 0xFF, 2048);
    }
    light_sections_ready = 1;
  }
  for (int i = 0; i < 26; i++) {
    send_all(client_fd, light_sections[i], sizeof(light_sections[i]));
  }
  // don't send block light
  writeVarInt(client_fd, 0);

  // Sending block updates changes light prediciton on the client.
  // Light-emitting blocks are omitted from chunk data so that they can
  // be overlayed here. This seems to be cheaper than sending actual
  // block light data.
  for (int i = 0; i < block_changes_count; i ++) {
    #ifdef ALLOW_CHESTS
      if (block_changes[i].block != B_torch && block_changes[i].block != B_chest) continue;
    #else
      if (block_changes[i].block != B_torch) continue;
    #endif
    if (block_changes[i].x < x || block_changes[i].x >= x + 16) continue;
    if (block_changes[i].z < z || block_changes[i].z >= z + 16) continue;
    sc_blockUpdate(client_fd, block_changes[i].x, block_changes[i].y, block_changes[i].z, block_changes[i].block);
  }

  return 0;

}

// S->C Clientbound Keep Alive (play)
int sc_keepAlive (int client_fd) {

  writeVarInt(client_fd, 9);
  writeByte(client_fd, 0x26);

  writeUint64(client_fd, 0);

  return 0;
}

// S->C Set Container Slot
int sc_setContainerSlot (int client_fd, int window_id, uint16_t slot, uint8_t count, uint16_t item) {

  writeVarInt(client_fd,
    1 +
    sizeVarInt(window_id) +
    1 + 2 +
    sizeVarInt(count) +
    (count > 0 ? sizeVarInt(item) + 2 : 0)
  );
  writeByte(client_fd, 0x14);

  writeVarInt(client_fd, window_id);
  writeVarInt(client_fd, 0);
  writeUint16(client_fd, slot);

  writeVarInt(client_fd, count);
  if (count > 0) {
    writeVarInt(client_fd, item);
    writeVarInt(client_fd, 0);
    writeVarInt(client_fd, 0);
  }

  return 0;

}

// S->C Block Update
int sc_blockUpdate (int client_fd, int64_t x, int64_t y, int64_t z, uint8_t block) {
  writeVarInt(client_fd, 9 + sizeVarInt(block_palette[block]));
  writeByte(client_fd, 0x08);
  writeUint64(client_fd, ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF));
  writeVarInt(client_fd, block_palette[block]);
  return 0;
}

// S->C Acknowledge Block Change
int sc_acknowledgeBlockChange (int client_fd, int sequence) {
  writeVarInt(client_fd, 1 + sizeVarInt(sequence));
  writeByte(client_fd, 0x04);
  writeVarInt(client_fd, sequence);
  return 0;
}

// C->S Player Action
int cs_playerAction (int client_fd) {

  uint8_t action = readByte(client_fd);

  int64_t pos = readInt64(client_fd);
  int x = pos >> 38;
  int y = pos << 52 >> 52;
  int z = pos << 26 >> 38;

  readByte(client_fd); // ignore face

  int sequence = readVarInt(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  handlePlayerAction(player, action, x, y, z);
  sc_acknowledgeBlockChange(client_fd, sequence);

  return 0;

}

// S->C Open Screen
int sc_openScreen (int client_fd, uint8_t window, const char *title, uint16_t length) {

  writeVarInt(client_fd, 1 + 2 * sizeVarInt(window) + 1 + 2 + length);
  writeByte(client_fd, 0x34);

  writeVarInt(client_fd, window);
  writeVarInt(client_fd, window);

  writeByte(client_fd, 8); // string nbt tag
  writeUint16(client_fd, length); // string length
  send_all(client_fd, title, length);

  return 0;
}

// C->S Use Item
int cs_useItem (int client_fd) {

  uint8_t hand = readByte(client_fd);
  int sequence = readVarInt(client_fd);

  // Ignore yaw/pitch
  recv_all(client_fd, recv_buffer, 8, false);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  handlePlayerUseItem(player, 0, 0, 0, 255);
  sc_acknowledgeBlockChange(client_fd, sequence);

  return 0;
}

// C->S Use Item On
int cs_useItemOn (int client_fd) {

  uint8_t hand = readByte(client_fd);

  int64_t pos = readInt64(client_fd);
  int x = pos >> 38;
  int y = pos << 52 >> 52;
  int z = pos << 26 >> 38;

  uint8_t face = readByte(client_fd);

  // ignore cursor position
  readUint32(client_fd);
  readUint32(client_fd);
  readUint32(client_fd);

  // ignore "inside block" and "world border hit"
  readByte(client_fd);
  readByte(client_fd);

  int sequence = readVarInt(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  handlePlayerUseItem(player, x, y, z, face);
  sc_acknowledgeBlockChange(client_fd, sequence);

  return 0;
}

// C->S Click Container
int cs_clickContainer (int client_fd) {

  int window_id = readVarInt(client_fd);

  readVarInt(client_fd); // ignore state id

  int16_t clicked_slot = readInt16(client_fd);
  uint8_t button = readByte(client_fd);
  uint8_t mode = readVarInt(client_fd);

  int changes_count = readVarInt(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  #ifdef ALLOW_CHESTS
  // La UI chest e' valida solo se il player l'ha aperta (flag 0x80 e
  // puntatore in craft_items): un click su window_id 2 senza chest aperta
  // scriverebbe su NULL o su dati stantii (issue upstream #209).
  if (window_id == 2 && !(player->flags & 0x80)) return 1;
  #endif

  uint8_t apply_changes = true;
  // prevent dropping items
  if (mode == 4 && clicked_slot != -999) {
    // when using drop button, re-sync the respective slot
    uint8_t slot = clientSlotToServerSlot(window_id, clicked_slot);
    if (slot != 255) {
      sc_setContainerSlot(client_fd, window_id, clicked_slot, player->inventory_count[slot], player->inventory_items[slot]);
    } else {
      sc_setContainerSlot(client_fd, window_id, clicked_slot, 0, 0);
    }
    apply_changes = false;
  } else if (mode == 0 && clicked_slot == -999) {
    // when clicking outside inventory, return the dropped item to the player
    if (button == 0) {
      givePlayerItem(player, player->flagval_16, player->flagval_8);
      player->flagval_16 = 0;
      player->flagval_8 = 0;
    } else {
      givePlayerItem(player, player->flagval_16, 1);
      player->flagval_8 -= 1;
      if (player->flagval_8 == 0) player->flagval_16 = 0;
    }
    apply_changes = false;
  }

  uint8_t slot, count, craft = false;
  uint16_t item;
  int tmp;

  uint16_t *p_item;
  uint8_t *p_count;

  #ifdef ALLOW_CHESTS
  // See the handlePlayerUseItem function for more info on this hack
  uint8_t *storage_ptr;
  memcpy(&storage_ptr, player->craft_items, sizeof(storage_ptr));
  #endif

  for (int i = 0; i < changes_count; i ++) {

    slot = clientSlotToServerSlot(window_id, readUint16(client_fd));
    // slots outside of the inventory overflow into the crafting buffer
    if (slot > 40 && apply_changes) craft = true;

    #ifdef ALLOW_CHESTS
    if (window_id == 2 && slot > 40) {
      // Get item pointers from the player's storage pointer
      // See the handlePlayerUseItem function for more info on this hack
      p_item = (uint16_t *)(storage_ptr + (slot - 41) * 3);
      p_count = storage_ptr + (slot - 41) * 3 + 2;
    } else
    #endif
    {
      // Prevent accessing crafting-related slots when craft_items is locked
      if (slot > 40 && player->flags & 0x80) return 1;
      p_item = &player->inventory_items[slot];
      p_count = &player->inventory_count[slot];
    }

    if (!readByte(client_fd)) { // no item?
      if (slot != 255 && apply_changes) {
        *p_item = 0;
        *p_count = 0;
        #ifdef ALLOW_CHESTS
        if (window_id == 2 && slot > 40) {
          broadcastChestUpdate(client_fd, storage_ptr, 0, 0, slot - 41);
        }
        #endif
      }
      continue;
    }

    item = readVarInt(client_fd);
    count = (uint8_t)readVarInt(client_fd);

    // ignore components
    readLengthPrefixedData(client_fd);
    readLengthPrefixedData(client_fd);

    if (count > 0 && apply_changes && slot != 255) {
      *p_item = item;
      *p_count = count;
      #ifdef ALLOW_CHESTS
      if (window_id == 2 && slot > 40) {
        broadcastChestUpdate(client_fd, storage_ptr, item, count, slot - 41);
      }
      #endif
    }

  }

  // window 0 is player inventory, window 12 is crafting table
  if (craft && (window_id == 0 || window_id == 12)) {
    getCraftingOutput(player, &count, &item);
    sc_setContainerSlot(client_fd, window_id, 0, count, item);
  } else if (window_id == 14) { // furnace
    getSmeltingOutput(player);
    for (int i = 0; i < 3; i ++) {
      sc_setContainerSlot(client_fd, window_id, i, player->craft_count[i], player->craft_items[i]);
    }
  }

  // assign cursor-carried item slot
  if (readByte(client_fd)) {
    player->flagval_16 = readVarInt(client_fd);
    player->flagval_8 = readVarInt(client_fd);
    // ignore components
    readLengthPrefixedData(client_fd);
    readLengthPrefixedData(client_fd);
  } else {
    player->flagval_16 = 0;
    player->flagval_8 = 0;
  }

  return 0;

}

// S->C Set Cursor Item
int sc_setCursorItem (int client_fd, uint16_t item, uint8_t count) {

  writeVarInt(client_fd, 1 + sizeVarInt(count) + (count != 0 ? sizeVarInt(item) + 2 : 0));
  writeByte(client_fd, 0x59);

  writeVarInt(client_fd, count);
  if (count == 0) return 0;

  writeVarInt(client_fd, item);

  // Skip components
  writeByte(client_fd, 0);
  writeByte(client_fd, 0);

  return 0;
}

// C->S Set Player Position And Rotation
int cs_setPlayerPositionAndRotation (int client_fd, double *x, double *y, double *z, float *yaw, float *pitch, uint8_t *on_ground) {

  *x = readDouble(client_fd);
  *y = readDouble(client_fd);
  *z = readDouble(client_fd);

  *yaw = readFloat(client_fd);
  *pitch = readFloat(client_fd);

  *on_ground = readByte(client_fd) & 0x01;

  return 0;
}

// C->S Set Player Position
int cs_setPlayerPosition (int client_fd, double *x, double *y, double *z, uint8_t *on_ground) {

  *x = readDouble(client_fd);
  *y = readDouble(client_fd);
  *z = readDouble(client_fd);

  *on_ground = readByte(client_fd) & 0x01;

  return 0;
}

// C->S Set Player Rotation
int cs_setPlayerRotation (int client_fd, float *yaw, float *pitch, uint8_t *on_ground) {

  *yaw = readFloat(client_fd);
  *pitch = readFloat(client_fd);

  *on_ground = readByte(client_fd) & 0x01;

  return 0;
}

int cs_setPlayerMovementFlags (int client_fd, uint8_t *on_ground) {

  *on_ground = readByte(client_fd) & 0x01;

  PlayerData *player;
  if (!getPlayerData(client_fd, &player))
    broadcastPlayerMetadata(player);

  return 0;
}

// C->S Swing Arm (serverbound)
int cs_swingArm (int client_fd) {

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  uint8_t hand = readVarInt(client_fd);

  uint8_t animation = 255;
  switch (hand) {
    case 0: {
      animation = 0;
      break;
    }
    case 1: {
      animation = 2;
      break;
    }
  }

  if (animation == 255)
    return 1;

  // Forward animation to all connected players
  for (int i = 0; i < MAX_PLAYERS; i ++) {
    PlayerData* other_player = &player_data[i];

    if (other_player->client_fd == -1) continue;
    if (other_player->client_fd == player->client_fd) continue;
    if (other_player->flags & 0x20) continue;

    sc_entityAnimation(other_player->client_fd, player->client_fd, animation);
  }

  return 0;
}

// C->S Set Held Item (serverbound)
int cs_setHeldItem (int client_fd) {

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  uint8_t slot = readUint16(client_fd);
  if (slot >= 9) return 1;

  player->hotbar = slot;

  return 0;
}

// S->C Set Held Item (clientbound)
int sc_setHeldItem (int client_fd, uint8_t slot) {

  writeVarInt(client_fd, sizeVarInt(0x62) + 1);
  writeVarInt(client_fd, 0x62);

  writeByte(client_fd, slot);

  return 0;
}

// C->S Close Container (serverbound)
int cs_closeContainer (int client_fd) {

  uint8_t window_id = readVarInt(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  // return all items in crafting slots to the player
  // or, in the case of chests, simply clear the storage pointer
  for (uint8_t i = 0; i < 9; i ++) {
    if (window_id != 2) {
      givePlayerItem(player, player->craft_items[i], player->craft_count[i]);
      uint8_t client_slot = serverSlotToClientSlot(window_id, 41 + i);
      if (client_slot != 255) sc_setContainerSlot(player->client_fd, window_id, client_slot, 0, 0);
    }
    player->craft_items[i] = 0;
    player->craft_count[i] = 0;
    // Unlock craft_items
    player->flags &= ~0x80;
  }

  givePlayerItem(player, player->flagval_16, player->flagval_8);
  sc_setCursorItem(client_fd, 0, 0);
  player->flagval_16 = 0;
  player->flagval_8 = 0;

  return 0;
}

// S->C Player Info Update, "Add Player" action
// S->C Player Info Update, "Add Player" + "Update Game Mode" actions.
// L'entry PlayerInfo del client (anche quella del giocatore stesso) deve
// portare il gamemode autorevole: e' quella che il client usa per
// isCreative()/isSpectator() (volo, noclip, rottura istantanea).
int sc_playerInfoUpdateAddPlayer (int client_fd, PlayerData player) {

  writeVarInt(client_fd, 22 + strlen(player.name)); // Packet length
  writeByte(client_fd, 0x3F); // Packet ID

  writeByte(client_fd, 0x05); // EnumSet: Add Player | Update Game Mode
  writeByte(client_fd, 1); // Player count (1 per packet)

  // Player UUID
  send_all(client_fd, player.uuid, 16);
  // Player name
  writeByte(client_fd, strlen(player.name));
  send_all(client_fd, player.name, strlen(player.name));
  // Properties (don't send any)
  writeByte(client_fd, 0);
  // Game mode
  writeVarInt(client_fd, (int)player.gamemode);

  return 0;
}

// S->C Player Info Update, "Update Game Mode" action (bit 0x04).
// Da solo il Game Event 3 aggiorna solo la prediction locale del client:
// senza questo pacchetto il player resta in survival lato client
// (creative "finta": blocchi rotti solo in locale; spettatore senza noclip).
int sc_playerInfoUpdateGameMode (int client_fd, PlayerData *player) {

  writeVarInt(client_fd, 19 + sizeVarInt((int)player->gamemode));
  writeByte(client_fd, 0x3F); // Packet ID

  writeByte(client_fd, 0x04); // EnumSet: Update Game Mode
  writeByte(client_fd, 1); // Player count (1 per packet)

  // Player UUID
  send_all(client_fd, player->uuid, 16);
  // Game mode
  writeVarInt(client_fd, (int)player->gamemode);

  return 0;
}

// Broadcast del cambio gamemode a tutti i client attivi: aggiorna l'entry
// PlayerInfo di ciascuno (lo stesso client del giocatore deve riceverlo).
void broadcastPlayerGameMode (PlayerData *player) {
  for (int i = 0; i < MAX_PLAYERS; i ++) {
    if (player_data[i].client_fd == -1) continue;
    if (getClientState(player_data[i].client_fd) != STATE_PLAY) continue;
    sc_playerInfoUpdateGameMode(player_data[i].client_fd, player);
  }
}

// Applica un cambio gamemode con la sequenza vanilla completa e salva subito
// su disco (world.bin).
static void apply_gamemode_change (PlayerData *target, int gm) {
  target->gamemode = (uint8_t)gm;
  if (gm == 3) {
    setPlayerFlying(target, 1);
    target->grounded_y = target->y;
  } else if (gm == 0 || gm == 2) {
    setPlayerFlying(target, 0);
    target->grounded_y = target->y;
  } else if (gm == 1) {
    target->grounded_y = target->y;
  }
  uint8_t ab = (uint8_t)perm_abilities(gm) | (getPlayerFlying(target) ? 0x02 : 0);
  if (target->client_fd != -1 && getClientState(target->client_fd) == STATE_PLAY) {
    sc_playerAbilities(target->client_fd, ab);
    broadcastPlayerGameMode(target);
    sc_gameEvent(target->client_fd, 3, (float)gm);
    sc_playerAbilities(target->client_fd, ab);
    sc_entityEvent(target->client_fd, target->client_fd, (uint8_t)(24 + (target->is_op & 7)));
  }
  writePlayerDataToDisk();
}

// S->C Spawn Entity
int sc_spawnEntity (
  int client_fd,
  int id, uint8_t *uuid, int type,
  double x, double y, double z,
  uint8_t yaw, uint8_t pitch
) {

  writeVarInt(client_fd, 51 + sizeVarInt(id) + sizeVarInt(type));
  writeByte(client_fd, 0x01);

  writeVarInt(client_fd, id); // Entity ID
  send_all(client_fd, uuid, 16); // Entity UUID
  writeVarInt(client_fd, type); // Entity type

  // Position
  writeDouble(client_fd, x);
  writeDouble(client_fd, y);
  writeDouble(client_fd, z);

  // Angles
  writeByte(client_fd, pitch);
  writeByte(client_fd, yaw);
  writeByte(client_fd, yaw);

  // Data - mostly unused
  writeByte(client_fd, 0);

  // Velocity
  writeUint16(client_fd, 0);
  writeUint16(client_fd, 0);
  writeUint16(client_fd, 0);

  return 0;
}

// S->C Set Entity Metadata
int sc_setEntityMetadata (int client_fd, int id, EntityData *metadata, size_t length) {
  int entity_metadata_size = sizeEntityMetadata(metadata, length);
  if (entity_metadata_size == -1) return 1;

  writeVarInt(client_fd, 2 + sizeVarInt(id) + entity_metadata_size);
  writeByte(client_fd, 0x5C);

  writeVarInt(client_fd, id); // Entity ID

  for (size_t i = 0; i < length; i ++) {
    EntityData *data = &metadata[i];
    writeEntityData(client_fd, data);
  }

  writeByte(client_fd, 0xFF); // End

  return 0;
}

// S->C Spawn Entity (from PlayerData)
int sc_spawnEntityPlayer (int client_fd, PlayerData player) {
  return sc_spawnEntity(
    client_fd,
    player.client_fd, player.uuid, 149,
    player.x > 0 ? (double)player.x + 0.5 : (double)player.x - 0.5,
    player.y,
    player.z > 0 ? (double)player.z + 0.5 : (float)player.z - 0.5,
    player.yaw, player.pitch
  );
}

// S->C Entity Animation
int sc_entityAnimation (int client_fd, int id, uint8_t animation) {
  writeVarInt(client_fd, 2 + sizeVarInt(id));
  writeByte(client_fd, 0x02);

  writeVarInt(client_fd, id); // Entity ID
  writeByte(client_fd, animation); // Animation

  return 0;
}

// S->C Teleport Entity
int sc_teleportEntity (
  int client_fd, int id,
  double x, double y, double z,
  float yaw, float pitch
) {

  // Packet length and ID
  writeVarInt(client_fd, 58 + sizeVarInt(id));
  writeByte(client_fd, 0x1F);

  // Entity ID
  writeVarInt(client_fd, id);
  // Position
  writeDouble(client_fd, x);
  writeDouble(client_fd, y);
  writeDouble(client_fd, z);
  // Velocity
  writeUint64(client_fd, 0);
  writeUint64(client_fd, 0);
  writeUint64(client_fd, 0);
  // Angles
  writeFloat(client_fd, yaw);
  writeFloat(client_fd, pitch);
  // On ground flag
  writeByte(client_fd, 1);

  return 0;
}

// S->C Relative Entity Move (rel_entity_move 0x2E in 1.21.8:
// varint id + 3x i16 in 1/4096 di blocco + onGround). Usato per lo
// scivolamento fluido dei mob tra una cella e l'altra dell'AI a griglia
// e per la caduta degli item droppati, invece dei teleport a scatto.
int sc_entityRelativeMove (int client_fd, int id, double dx, double dy, double dz) {

  writeVarInt(client_fd, 1 + sizeVarInt(id) + 7);
  writeByte(client_fd, 0x2E);

  writeVarInt(client_fd, id);
  writeUint16(client_fd, (uint16_t)(int16_t)(dx * 4096.0));
  writeUint16(client_fd, (uint16_t)(int16_t)(dy * 4096.0));
  writeUint16(client_fd, (uint16_t)(int16_t)(dz * 4096.0));
  writeByte(client_fd, 1);

  return 0;
}

// S->C Relative Entity Move + Look (entity_move_look 0x2F in 1.21.8:
// varint id + 3x i16 in 1/4096 di blocco + yaw + pitch + onGround).
// Come sopra, ma aggiorna anche il body yaw del mob.
int sc_entityRelativeMoveLook (
  int client_fd, int id, double dx, double dy, double dz, uint8_t yaw
) {

  writeVarInt(client_fd, 1 + sizeVarInt(id) + 9);
  writeByte(client_fd, 0x2F);

  writeVarInt(client_fd, id);
  writeUint16(client_fd, (uint16_t)(int16_t)(dx * 4096.0));
  writeUint16(client_fd, (uint16_t)(int16_t)(dy * 4096.0));
  writeUint16(client_fd, (uint16_t)(int16_t)(dz * 4096.0));
  writeByte(client_fd, yaw);
  writeByte(client_fd, 0); // pitch
  writeByte(client_fd, 1); // onGround

  return 0;
}

// S->C Set Head Rotation
int sc_setHeadRotation (int client_fd, int id, uint8_t yaw) {

  // Packet length and ID
  writeByte(client_fd, 2 + sizeVarInt(id));
  writeByte(client_fd, 0x4C);
  // Entity ID
  writeVarInt(client_fd, id);
  // Head yaw
  writeByte(client_fd, yaw);

  return 0;
}

// S->C Set Head Rotation
int sc_updateEntityRotation (int client_fd, int id, uint8_t yaw, uint8_t pitch) {

  // Packet length and ID
  writeByte(client_fd, 4 + sizeVarInt(id));
  writeByte(client_fd, 0x31);
  // Entity ID
  writeVarInt(client_fd, id);
  // Angles
  writeByte(client_fd, yaw);
  writeByte(client_fd, pitch);
  // "On ground" flag
  writeByte(client_fd, 1);

  return 0;
}

// S->C Damage Event
int sc_damageEvent (int client_fd, int entity_id, int type) {

  writeVarInt(client_fd, 4 + sizeVarInt(entity_id) + sizeVarInt(type));
  writeByte(client_fd, 0x19);

  writeVarInt(client_fd, entity_id);
  writeVarInt(client_fd, type);
  writeByte(client_fd, 0);
  writeByte(client_fd, 0);
  writeByte(client_fd, false);

  return 0;
}

// S->C Set Health
int sc_setHealth (int client_fd, uint8_t health, uint8_t food, uint16_t saturation) {

  writeVarInt(client_fd, 9 + sizeVarInt(food));
  writeByte(client_fd, 0x61);

  writeFloat(client_fd, (float)health);
  writeVarInt(client_fd, food);
  writeFloat(client_fd, (float)(saturation - 200) / 500.0f);

  return 0;
}

// S->C Respawn
int sc_respawn (int client_fd) {

  writeVarInt(client_fd, 28);
  writeByte(client_fd, 0x4B);

  // dimension id (from server-sent registries)
  writeVarInt(client_fd, 0);
  // dimension name
  const char *dimension = "overworld";
  writeVarInt(client_fd, 9);
  send_all(client_fd, dimension, 9);
  // hashed seed
  writeUint64(client_fd, 0x0123456789ABCDEF);
  // gamemode (per-player; defaults to the GAMEMODE macro)
  PlayerData *respawn_player;
  writeByte(client_fd, getPlayerData(client_fd, &respawn_player) ? GAMEMODE : respawn_player->gamemode);
  // previous gamemode
  writeByte(client_fd, 0xFF);
  // is debug
  writeByte(client_fd, 0);
  // is flat
  writeByte(client_fd, 0);
  // has death location
  writeByte(client_fd, 0);
  // portal cooldown
  writeVarInt(client_fd, 0);
  // sea level
  writeVarInt(client_fd, 63);
  // data kept
  writeByte(client_fd, 0);

  return 0;
}

// C->S Client Status
int cs_clientStatus (int client_fd) {

  uint8_t id = readByte(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  if (id == 0) {
    sc_respawn(client_fd);
    resetPlayerData(player);
    // Il client 1.21.8 ricrea un nuovo LocalPlayer (permissionLevel=0)
    // dopo il Respawn: risincronizza permessi/abilita' e gamemode prima
    // di rispedire i chunk.
    syncPlayerPermsAndAbilities(player);
    sc_playerInfoUpdateGameMode(client_fd, player);
    flushOutput();
    spawnPlayer(player);
    flushOutput();
  }

  return 0;
}

// S->C System Chat
int sc_systemChat (int client_fd, char* message, uint16_t len) {

  writeVarInt(client_fd, 5 + len);
  writeByte(client_fd, 0x72);

  // String NBT tag
  writeByte(client_fd, 8);
  writeUint16(client_fd, len);
  send_all(client_fd, message, len);

  // Is action bar message?
  writeByte(client_fd, false);

  return 0;
}

// Shared chat-string handling for cs_chat (PLAY 0x09, with trailer) and
// cs_chatCommand (PLAY 0x07/0x08, no trailer): "/xyz" in chat text is
// normalized to the "!xyz" command form.
static int handle_chat_string (int client_fd, PlayerData *player, size_t message_len) {

  if (recv_buffer[0] == '/') recv_buffer[0] = '!';

  uint8_t name_len = strlen(player->name);

  if (recv_buffer[0] != '!') { // Standard chat message

    // Shift message contents forward to make space for player name tag
    memmove(recv_buffer + name_len + 3, recv_buffer, message_len + 1);
    // Copy player name to index 1
    memcpy(recv_buffer + 1, player->name, name_len);
    // Surround player name with brackets and a space
    recv_buffer[0] = '<';
    recv_buffer[name_len + 1] = '>';
    recv_buffer[name_len + 2] = ' ';

    // Forward message to all connected players
    for (int i = 0; i < MAX_PLAYERS; i ++) {
      if (player_data[i].client_fd == -1) continue;
      if (player_data[i].flags & 0x20) continue;
      sc_systemChat(player_data[i].client_fd, (char *)recv_buffer, message_len + name_len + 3);
    }

    goto cleanup;
  }

  // Handle chat commands

  if (!strncmp((char *)recv_buffer, "!msg", 4)) {

    int target_offset = 5;
    int target_end_offset = 0;
    int text_offset = 0;

    // Skip spaces after "!msg"
    while (recv_buffer[target_offset] == ' ') target_offset++;
    target_end_offset = target_offset;
    // Extract target name
    while (recv_buffer[target_end_offset] != ' ' && recv_buffer[target_end_offset] != '\0' && target_end_offset < 21) target_end_offset++;
    text_offset = target_end_offset;
    // Skip spaces before message
    while (recv_buffer[text_offset] == ' ') text_offset++;

    // Send usage guide if arguments are missing
    if (target_offset == target_end_offset || target_end_offset == text_offset) {
      sc_systemChat(client_fd, "§7Usage: !msg <player> <message>", 33);
      goto cleanup;
    }

    // Query the target player
    PlayerData *target = getPlayerByName(target_offset, target_end_offset, recv_buffer);
    if (target == NULL) {
      sc_systemChat(client_fd, "Player not found", 16);
      goto cleanup;
    }

    // Format output as a vanilla whisper
    int name_len = strlen(player->name);
    int text_len = message_len - text_offset;
    memmove(recv_buffer + name_len + 24, recv_buffer + text_offset, text_len);
    snprintf((char *)recv_buffer, sizeof(recv_buffer), "§7§o%s whispers to you:", player->name);
    recv_buffer[name_len + 23] = ' ';
    // Send message to target player
    sc_systemChat(target->client_fd, (char *)recv_buffer, (uint16_t)(name_len + 24 + text_len));

    // Format output for sending player
    int target_len = target_end_offset - target_offset;
    memmove(recv_buffer + target_len + 23, recv_buffer + name_len + 24, text_len);
    snprintf((char *)recv_buffer, sizeof(recv_buffer), "§7§oYou whisper to %s:", target->name);
    recv_buffer[target_len + 22] = ' ';
    // Report back to sending player
    sc_systemChat(client_fd, (char *)recv_buffer, (uint16_t)(target_len + 23 + text_len));

    goto cleanup;
  }

  if (!strncmp((char *)recv_buffer, "!help", 5)) {
    // Send command guide
    const char help_msg[] = "§7Commands:\n"
    "  !msg <player> <message> - Send a private message\n"
    "  !help - Show this help message\n"
    "  !gamemode <mode> [player] - OP only\n"
    "  !op <player> - OP only, grant OP\n"
    "  !deop <player> - OP only, revoke OP";
    sc_systemChat(client_fd, (char *)help_msg, (uint16_t)sizeof(help_msg) - 1);
    goto cleanup;
  }

  if (perm_allows(player, "gamemode") && !strncmp((char *)recv_buffer, "!gamemode ", 10)) {

    // !gamemode <0|1|2|3|creative|survival|adventure|spectator> [player]
    // (also reached as /gamemode ... via the command packet, normalized to '!')
    int gm = -1;
    int off = 10;
    if (recv_buffer[off] >= '0' && recv_buffer[off] <= '3') {
      gm = recv_buffer[off] - '0';
      off++;
      if (recv_buffer[off] != ' ' && recv_buffer[off] != '\0') gm = -1;
    } else {
      static const struct { const char *word; int gm; } modes[] = {
        { "creative", 1 }, { "survival", 0 }, { "adventure", 2 }, { "spectator", 3 }
      };
      for (int mi = 0; mi < 4; mi++) {
        int wlen = strlen(modes[mi].word);
        if (!strncmp((char *)recv_buffer + off, modes[mi].word, wlen)
            && (recv_buffer[off + wlen] == ' ' || recv_buffer[off + wlen] == '\0')) {
          gm = modes[mi].gm;
          off += wlen;
          break;
        }
      }
    }
    if (gm < 0) {
      const char usage[] = "§7Usage: !gamemode <mode> [player]";
      sc_systemChat(client_fd, (char *)usage, (uint16_t)sizeof(usage) - 1);
      goto cleanup;
    }
    PlayerData *target = player;
    while (recv_buffer[off] == ' ') off++;
    if (recv_buffer[off] != '\0') {
      int end = off;
      while (recv_buffer[end] != ' ' && recv_buffer[end] != '\0' && end < 256) end++;
      target = getPlayerByName(off, end, recv_buffer);
      if (target == NULL) {
        sc_systemChat(client_fd, "Player not found", 16);
        goto cleanup;
      }
    }
    // Sequenza vanilla completa (abilities, Player Info Update, game event,
    // abilities, entity event), sync volo, persistenza su world.bin e log.
    apply_gamemode_change(target, gm);
    char reply[64];
    int rlen = snprintf(reply, sizeof(reply), "§7Gamemode %d for %s", gm, target->name);
    sc_systemChat(client_fd, reply, (uint16_t)rlen);
    goto cleanup;
  }

  if (perm_allows(player, "op") && (!strncmp((char *)recv_buffer, "!op ", 4) || !strncmp((char *)recv_buffer, "!deop ", 6))) {

    // !op <player> / !deop <player> (persisted in ops.txt)
    int make_op = recv_buffer[1] != 'd';
    int off = make_op ? 4 : 6;
    while (recv_buffer[off] == ' ') off++;
    int end = off;
    while (recv_buffer[end] != ' ' && recv_buffer[end] != '\0' && end < off + 16) end++;
    if (end == off) {
      sc_systemChat(client_fd, make_op ? "§7Usage: !op <player>" : "§7Usage: !deop <player>", 24);
      goto cleanup;
    }
    char target_name[17];
    int tlen = end - off;
    memcpy(target_name, recv_buffer + off, tlen);
    target_name[tlen] = '\0';
    // Cerca il target in player_data anche se offline (per UUID e is_op).
    PlayerData *target = find_player_data_by_name(target_name);
    static const uint8_t zero_uuid[16] = {0};
    if (perms_set_op(target_name, target ? target->uuid : zero_uuid, make_op ? 4 : 0) < 0) {
      ops_set(target_name, make_op);
    }
    if (target) {
      // Livello nativo 4 (owner) quando si concede OP, 0 quando lo si toglie.
      target->is_op = make_op ? 4 : 0;
      if (target->client_fd != -1 && getClientState(target->client_fd) == STATE_PLAY) {
        // Aggiorna subito il permission level del client (24..28 = livello 0..4)
        sc_entityEvent(target->client_fd, target->client_fd, (uint8_t)(24 + (target->is_op & 7)));
        // Rigenera l'albero comandi sul client: senza questo dopo !deop il
        // client continua a suggerire comandi che il server rifiuta, e dopo
        // !op non li suggerisce finche' il giocatore non rientra.
        sc_declareCommands(target->client_fd, (int)target->is_op);
      }
    }
    writePlayerDataToDisk();
    char reply[64];
    int rlen = snprintf(reply, sizeof(reply), make_op ? "§7%s is now OP" : "§7%s is no longer OP", target_name);
    sc_systemChat(client_fd, reply, (uint16_t)rlen);
    goto cleanup;
  }

  // Handle fall-through case
  sc_systemChat(client_fd, "§7Unknown command", 18);

cleanup:
  return 0;
}

// C->S Change Game Mode (PLAY 0x04, scorciatoia debug F3+F4):
// varint mode 0..3. Effetto identico a !gamemode su se stessi, ma solo per OP.
int cs_changeGamemode (int client_fd) {
  int gm = readVarInt(client_fd);
  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 0;
  if (!perm_allows(player, "change_gamemode") || gm < 0 || gm > 3) return 0;
  // Come !gamemode: abilities, Player Info Update update_game_mode, game
  // event 3, abilities, entity event, sync volo, persistenza e log.
  apply_gamemode_change(player, gm);
  char reply[64];
  int rlen = snprintf(reply, sizeof(reply), "§7Gamemode %d for %s", gm, player->name);
  sc_systemChat(client_fd, reply, (uint16_t)rlen);
  return 0;
}

// C->S Chat Message (PLAY 0x09): string + trailer (timestamp, salt, ...)
int cs_chat (int client_fd) {

  // To be safe, cap messages to 32 bytes before the buffer length
  readStringN(client_fd, 224);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) goto cleanup;

  handle_chat_string(client_fd, player, strlen((char *)recv_buffer));

cleanup:
  readUint64(client_fd); // Ignore timestamp
  readUint64(client_fd); // Ignore salt
  // Ignore signature (if any)
  uint8_t has_signature = readByte(client_fd);
  if (has_signature) recv_all(client_fd, recv_buffer, 256, false);
  readVarInt(client_fd); // Ignore message count
  // Ignore acknowledgement bitmask and checksum
  recv_all(client_fd, recv_buffer, 4, false);

  return 0;
}

// Vanilla slash commands arrive WITHOUT the '!' prefix, as packet 0x07
// (unsigned) or 0x08 (signed). Both start with the command string; the
// signed variant's trailing bytes are simply left unread here and dropped
// by the packet loop (which discards under-read remainders).
int cs_chatCommand (int client_fd) {
  readStringN(client_fd, 224);
  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;
  size_t len = strlen((char *)recv_buffer);
  memmove(recv_buffer + 1, recv_buffer, len + 1);
  recv_buffer[0] = '!';
  handle_chat_string(client_fd, player, len + 1);
  return 0;
}

// ---- Declare Commands (clientbound PLAY 0x10) ----------------------------
// A vanilla client only accepts "/" commands the server declares here.
// OP players get the full tree matching our chat handlers; everyone else
// gets an empty root, so unknown commands stay unknown client-side.
// Node flags byte: bits7-6 unused, bit5 allows_restricted,
// bit4 has_custom_suggestions, bit3 has_redirect, bit2 has_command,
// bits1-0 node type (0 root, 1 literal, 2 argument).
static uint8_t dc_buf[1024];
static int dc_pos;

static void dc_varint (int value) {
  uint32_t v = (uint32_t)value;
  do {
    uint8_t b = v & 0x7F;
    v >>= 7;
    if (v) b |= 0x80;
    dc_buf[dc_pos++] = b;
  } while (v);
}

static void dc_string (const char *s) {
  int len = strlen(s);
  dc_varint(len);
  memcpy(dc_buf + dc_pos, s, len);
  dc_pos += len;
}

// One command node: flags, children, then type-specific data.
// parser_id >= 0 marks an argument node (-1 = literal/root data).
static void dc_node (uint8_t type, int has_command, int parser_id, const char *name, const int *children, int n_children) {
  dc_buf[dc_pos++] = type | (has_command ? 0x04 : 0x00);
  dc_varint(n_children);
  for (int i = 0; i < n_children; i++) dc_varint(children[i]);
  if (type == 1) { // literal
    dc_string(name);
  } else if (type == 2) { // argument
    dc_string(name);
    dc_varint(parser_id);
    if (parser_id == 5) dc_varint(2); // brigadier:string GREEDY_PHRASE
  }
}

int sc_declareCommands (int client_fd, int op_level) {
  dc_pos = 0;
  if (op_level < 2) {
    // Solo help e msg: nessuna stringa gamemode/op/deop nel pacchetto.
    static const int c_root[] = {1, 2};
    static const int c_msg[] = {3};
    static const int c_msg_target[] = {4};
    dc_varint(5); // node count
    dc_node(0, 0, -1, NULL, c_root, 2);          // 0 root
    dc_node(1, 1, -1, "help", NULL, 0);          // 1 literal
    dc_node(1, 1, -1, "msg", c_msg, 1);          // 2 literal
    dc_node(2, 1, 7, "target", c_msg_target, 1); // 3 argument
    dc_node(2, 1, 5, "message", NULL, 0);        // 4 argument
    dc_varint(0); // root index
  } else if (op_level == 2) {
    // gamemode, help, msg: nessun literal op/deop (richiedono livello >= 3).
    static const int c_root[] = {1, 4, 5};
    static const int c_gamemode[] = {2};
    static const int c_mode[] = {3};
    static const int c_msg[] = {6};
    static const int c_msg_target[] = {7};
    dc_varint(8); // node count
    dc_node(0, 0, -1, NULL, c_root, 3);           // 0 root
    dc_node(1, 1, -1, "gamemode", c_gamemode, 1); // 1 literal
    dc_node(2, 1, 42, "mode", c_mode, 1);         // 2 argument
    dc_node(2, 1, 7, "target", NULL, 0);          // 3 argument
    dc_node(1, 1, -1, "help", NULL, 0);           // 4 literal
    dc_node(1, 1, -1, "msg", c_msg, 1);           // 5 literal
    dc_node(2, 1, 7, "target", c_msg_target, 1);  // 6 argument
    dc_node(2, 1, 5, "message", NULL, 0);         // 7 argument
    dc_varint(0); // root index
  } else {
    // Albero completo: gamemode, op, deop, help, msg.
    // parsers: 42 = minecraft:gamemode, 7 = minecraft:game_profile,
    // 5 = brigadier:string
    static const int c_root[] = {1, 4, 6, 8, 9};
    static const int c_gamemode[] = {2};
    static const int c_mode[] = {3};
    static const int c_op[] = {5};
    static const int c_deop[] = {7};
    static const int c_msg[] = {10};
    static const int c_msg_target[] = {11};
    dc_varint(12); // node count
    dc_node(0, 0, -1, NULL, c_root, 5);            // 0 root
    dc_node(1, 1, -1, "gamemode", c_gamemode, 1);  // 1 literal
    dc_node(2, 1, 42, "mode", c_mode, 1);          // 2 argument
    dc_node(2, 1, 7, "target", NULL, 0);           // 3 argument
    dc_node(1, 1, -1, "op", c_op, 1);              // 4 literal
    dc_node(2, 1, 7, "target", NULL, 0);           // 5 argument
    dc_node(1, 1, -1, "deop", c_deop, 1);          // 6 literal
    dc_node(2, 1, 7, "target", NULL, 0);           // 7 argument
    dc_node(1, 1, -1, "help", NULL, 0);            // 8 literal
    dc_node(1, 1, -1, "msg", c_msg, 1);            // 9 literal
    dc_node(2, 1, 7, "target", c_msg_target, 1);   // 10 argument
    dc_node(2, 1, 5, "message", NULL, 0);          // 11 argument
    dc_varint(0); // root index
  }
  writeVarInt(client_fd, dc_pos + 1);
  writeByte(client_fd, 0x10);
  send_all(client_fd, dc_buf, dc_pos);
  return 0;
}

// C->S Interact
int cs_interact (int client_fd) {

  int entity_id = readVarInt(client_fd);
  uint8_t type = readByte(client_fd);

  if (type == 2) {
    // Ignore target coordinates
    recv_all(client_fd, recv_buffer, 12, false);
  }
  if (type != 1) {
    // Ignore hand
    recv_all(client_fd, recv_buffer, 1, false);
  }

  // Ignore sneaking flag
  recv_all(client_fd, recv_buffer, 1, false);

  // In Spectator (gm=3) interazioni e attacchi non hanno effetto lato server.
  PlayerData *player;
  if (!getPlayerData(client_fd, &player) && player->gamemode == 3) return 0;

  if (type == 0) { // Interact
    interactEntity(entity_id, client_fd);
  } else if (type == 1) { // Attack
    hurtEntity(entity_id, client_fd, D_generic, 1);
  }

  return 0;
}

// S->C Entity Event
int sc_entityEvent (int client_fd, int entity_id, uint8_t status) {

  writeVarInt(client_fd, 6);
  writeByte(client_fd, 0x1E);

  writeUint32(client_fd, entity_id);
  writeByte(client_fd, status);

  return 0;
}

// S->C Remove Entities, but for only one entity per packet
int sc_removeEntity (int client_fd, int entity_id) {

  writeVarInt(client_fd, 2 + sizeVarInt(entity_id));
  writeByte(client_fd, 0x46);

  writeByte(client_fd, 1);
  writeVarInt(client_fd, entity_id);

  return 0;
}

// C->S Player Input
int cs_playerInput (int client_fd) {

  uint8_t flags = readByte(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  // Set or clear sneaking flag
  if (flags & 0x20) player->flags |= 0x04;
  else player->flags &= ~0x04;

  broadcastPlayerMetadata(player);

  return 0;
}

// C->S Player Command
int cs_playerCommand (int client_fd) {

  readVarInt(client_fd); // Ignore entity ID
  uint8_t action = readByte(client_fd);
  readVarInt(client_fd); // Ignore "Jump Boost" value

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  // Handle sprinting
  if (action == 1) player->flags |= 0x08;
  else if (action == 2) player->flags &= ~0x08;

  broadcastPlayerMetadata(player);

  return 0;
}

// S->C Pickup Item (take_item_entity)
int sc_pickupItem (int client_fd, int collected, int collector, uint8_t count) {

  writeVarInt(client_fd, 1 + sizeVarInt(collected) + sizeVarInt(collector) + sizeVarInt(count));
  writeByte(client_fd, 0x75);

  writeVarInt(client_fd, collected);
  writeVarInt(client_fd, collector);
  writeVarInt(client_fd, count);

  return 0;
}

// C->S Player Loaded
int cs_playerLoaded (int client_fd) {

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  // Idempotente: il join (broadcast, ADD_PLAYER, clear flag 0x20) avviene
  // solo alla prima notifica di player_loaded.
  if ((player->flags & 0x20) != 0) handlePlayerJoin(player);

  return 0;
}

// C->S Accept Teleportation (PLAY 0x00)
int cs_acceptTeleportation (int client_fd) {
  readVarInt(client_fd); // teleport id
  return 0;
}

// C->S Set Creative Mode Slot (PLAY 0x37)
int cs_setCreativeModeSlot (int client_fd) {
  int16_t slot = (int16_t)readUint16(client_fd);
  int count = readVarInt(client_fd);
  uint16_t item_id = 0;
  if (count > 0) {
    item_id = (uint16_t)readVarInt(client_fd);
    int add_comp = readVarInt(client_fd);
    int rem_comp = readVarInt(client_fd);
    if (add_comp < 0 || add_comp > 256 || rem_comp < 0 || rem_comp > 256) return 1;
    for (int i = 0; i < add_comp; i++) {
      readVarInt(client_fd); // component type id
      int comp_len = readVarInt(client_fd); // length-prefixed byte[] in DELIMITED_STREAM_CODEC
      if (comp_len < 0 || comp_len > 65536) return 1;
      if (comp_len > 0) discard_all(client_fd, (size_t)comp_len, false);
    }
    for (int i = 0; i < rem_comp; i++) {
      readVarInt(client_fd); // removed component type id
    }
  }

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  if (player->gamemode != 1) {
    if (slot >= 5 && slot <= 45) {
      uint8_t ss = clientSlotToServerSlot(0, (uint8_t)slot);
      if (ss < 41) sc_setContainerSlot(client_fd, 0, (uint16_t)slot, player->inventory_count[ss], player->inventory_items[ss]);
    }
    return 0;
  }

  uint8_t ccount = (count <= 0 || item_id == 0) ? 0 : (count > 64 ? 64 : (uint8_t)count);
  if (ccount == 0) item_id = 0;

  if (slot == -1) {
    if (ccount > 0 && item_id > 0) spawnDroppedItem(player, item_id, ccount);
    return 0;
  }

  if (slot >= 5 && slot <= 45) {
    uint8_t ss = clientSlotToServerSlot(0, (uint8_t)slot);
    if (ss < 41) { // mai in craft_items
      player->inventory_items[ss] = item_id;
      player->inventory_count[ss] = ccount;
      sc_setContainerSlot(client_fd, 0, (uint16_t)slot, ccount, item_id);
    }
  }

  return 0;
}

// C->S Pick Item From Block (PLAY 0x23)
int cs_pickItemFromBlock (int client_fd) {
  int64_t pos = readInt64(client_fd);
  uint8_t include_data = readByte(client_fd);
  (void)include_data;

  int x = pos >> 38;
  int y = pos << 52 >> 52;
  int z = pos << 26 >> 38;

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;
  if (player->gamemode == 3 || y < 0 || y >= 256) return 0;

  uint8_t block = getBlockAt(x, y, z);
  uint16_t item = B_to_I[block];
  if (item == 0) return 0;

  // Gia' in hotbar: selezionala.
  for (int s = 0; s < 9; s++) {
    if (player->inventory_count[s] > 0 && player->inventory_items[s] == item) {
      player->hotbar = (uint8_t)s;
      sc_setHeldItem(client_fd, (uint8_t)s);
      return 0;
    }
  }

  // Nell'inventario principale: scambia con lo slot hotbar corrente.
  for (int s = 9; s <= 35; s++) {
    if (player->inventory_count[s] > 0 && player->inventory_items[s] == item) {
      uint8_t hb = player->hotbar;
      uint16_t tmp_item = player->inventory_items[hb];
      uint8_t tmp_count = player->inventory_count[hb];
      player->inventory_items[hb] = player->inventory_items[s];
      player->inventory_count[hb] = player->inventory_count[s];
      player->inventory_items[s] = tmp_item;
      player->inventory_count[s] = tmp_count;
      sc_setContainerSlot(client_fd, 0, (uint16_t)(36 + hb), player->inventory_count[hb], player->inventory_items[hb]);
      sc_setContainerSlot(client_fd, 0, (uint16_t)s, player->inventory_count[s], player->inventory_items[s]);
      sc_setHeldItem(client_fd, hb);
      return 0;
    }
  }

  // Solo in Creative: mette l'item nella hotbar (slot vuoto se disponibile).
  if (player->gamemode == 1) {
    uint8_t hb = player->hotbar;
    if (player->inventory_count[hb] != 0) {
      for (int e = 0; e < 9; e++) {
        if (player->inventory_count[e] == 0) {
          hb = (uint8_t)e;
          player->hotbar = hb;
          break;
        }
      }
    }
    player->inventory_items[hb] = item;
    player->inventory_count[hb] = 1;
    sc_setContainerSlot(client_fd, 0, (uint16_t)(36 + hb), 1, item);
    sc_setHeldItem(client_fd, hb);
  }

  return 0;
}

// C->S Pick Item From Entity (PLAY 0x24)
int cs_pickItemFromEntity (int client_fd) {
  readVarInt(client_fd); // entity id
  readByte(client_fd);   // include data
  return 0;
}

// C->S Player Abilities (PLAY 0x27)
int cs_playerAbilities (int client_fd) {
  uint8_t flags = readByte(client_fd);

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;

  uint8_t want_fly = (flags & 0x02) ? 1 : 0;
  if (player->gamemode == 1 || player->gamemode == 3) {
    setPlayerFlying(player, player->gamemode == 3 ? 1 : want_fly);
    player->grounded_y = player->y;
  } else {
    // Survival/Adventure: il volo non e' consentito, risincronizza il client.
    setPlayerFlying(player, 0);
    sc_playerAbilities(client_fd, perm_abilities(player->gamemode));
  }

  return 0;
}

// C->S Teleport To Entity (PLAY 0x3D): lo spettatore si teletrasporta sul target.
int cs_teleportToEntity (int client_fd) {
  uint8_t target_uuid[16];
  if (recv_all(client_fd, target_uuid, 16, false) != 16) return 1;

  PlayerData *player;
  if (getPlayerData(client_fd, &player)) return 1;
  if (player->gamemode != 3) return 0;

  for (int i = 0; i < MAX_PLAYERS; i++) {
    if (player_data[i].client_fd == -1) continue;
    if (getClientState(player_data[i].client_fd) != STATE_PLAY) continue;
    if (memcmp(player_data[i].uuid, target_uuid, 16) != 0) continue;
    player->x = player_data[i].x;
    player->y = player_data[i].y;
    player->z = player_data[i].z;
    player->grounded_y = player->y;
    sc_synchronizePlayerPosition(
      client_fd,
      (double)player->x + 0.5,
      (double)player->y,
      (double)player->z + 0.5,
      (float)player->yaw,
      (float)player->pitch
    );
    break;
  }

  return 0;
}

// S->C Registry Data (multiple packets) and Update Tags (configuration, multiple packets)
int sc_registries (int client_fd) {

  printf("Sending Registries\n\n");
  send_all(client_fd, registries_bin, sizeof(registries_bin));

  printf("Sending Tags\n\n");
  send_all(client_fd, tags_bin, sizeof(tags_bin));

  return 0;

}

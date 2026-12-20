/* Ponte C <-> phantom-core (Rust) per bareiron-win.
 * Incolla il mondo fantasma nel server upstream senza toccarne la logica:
 * - getBlockAt (fisica)      -> phantom_bridge_effective
 * - buildChunkSection       -> phantom_bridge_visible
 * - makeBlockChange         -> phantom_bridge_on_block_change
 * - tick di gioco           -> phantom_bridge_expire_tick
 * - invio chunk (packets.c) -> phantom_bridge_chunk_loaded
 * Se il ponte non è inizializzato, i chiamanti usano il percorso upstream. */

#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "win_compat.h"
#include "globals.h"
#include "registries.h"
#include "packets.h"
#include "procedures.h"
#include "phantom_core.h"
#include "phantom_bridge.h"

static PhantomWorld *phantom_world = NULL;

/* Delta persistenti (M3): salvati nella working directory del server a ogni
 * scavo/piazzamento e ricaricati all'avvio. Il salvataggio a ogni cambio è
 * la scelta MVP (conteggi piccoli); l'eventuale batching si decide con le
 * misure M5. */
#define PHANTOM_DELTAS_PATH "phantom.bin"

static void save_deltas_quiet (void) {
  if (phantom_save_deltas(phantom_world, PHANTOM_DELTAS_PATH) < 0) {
    printf("phantom: salvataggio delta FALLITO (%s)\n", PHANTOM_DELTAS_PATH);
  }
}

void phantom_bridge_init (uint32_t seed) {
  if (phantom_world) return;
  /* PHANTOM_DISABLE=1: baseline upstream per le misure M5 (stesso exe). */
  if (getenv("PHANTOM_DISABLE")) {
    printf("Phantom world DISABLED (PHANTOM_DISABLE set)\n");
    return;
  }
  /* Palette skeleton->host, 18 voci nell'ordine del contratto con phantom-core. */
  phantom_world = phantom_new_pal(
    (uint64_t)seed,
    B_air, B_grass_block, B_dirt, B_stone, B_bedrock, B_gravel,
    B_water, B_sand, B_sandstone, B_coal_ore, B_iron_ore, B_gold_ore,
    B_redstone_ore, B_diamond_ore, B_copper_ore, B_snowy_grass_block,
    B_oak_log, B_oak_leaves);
  if (phantom_world) {
    int32_t loaded = phantom_load_deltas(phantom_world, PHANTOM_DELTAS_PATH);
    printf("Phantom world enabled (seed %08X, delta caricati: %d)\n",
           (unsigned int)seed, (int)loaded);
  } else {
    printf("Phantom world DISABLED (init failed)\n");
  }
}

int phantom_bridge_enabled (void) {
  return phantom_world != NULL;
}

uint64_t phantom_bridge_now_ms (void) {
#ifdef _WIN32
  return (uint64_t)GetTickCount64();
#else
  return (uint64_t)get_program_time() / 1000;
#endif
}

uint8_t phantom_bridge_visible (int x, int y, int z) {
  if (!phantom_world) return B_air;
  uint16_t b = phantom_get_block(phantom_world, x, y, z, phantom_bridge_now_ms());
  /* Le torce nei dati chunk falsano la predizione di luce del client
   * (nota upstream in packets.c): aria qui, BlockUpdate dopo il chunk. */
  if (b == B_torch) return B_air;
  return (uint8_t)b;
}

/* Cache dell'ultimo chunk riempito: buildChunkSection chiama questa funzione
 * 20 volte per lo stesso (cx,cz), ma il riempimento veloce lavora per chunk
 * intero. Invalidata a ogni cambio blocco / scadenza lookahead / caricamento
 * chunk (la visibilita' dipende da delta e lookahead). */
static uint8_t chunk_fill_cache[20 * 4096];
static int chunk_fill_cx = 0, chunk_fill_cz = 0, chunk_fill_valid = 0;

static void chunk_fill_invalidate (void) {
  chunk_fill_valid = 0;
}

int phantom_bridge_fill_section (int cx, int cy, int cz, uint8_t *out) {
  if (!phantom_world || !out) return 0;
  if (!chunk_fill_valid || chunk_fill_cx != cx || chunk_fill_cz != cz) {
    /* Il core Rust scrive direttamente i 20x4096 byte in ordine di rete
     * (gruppi di 8 invertiti) e filtra le torce in aria: niente buffer u16
     * ne' conversione/inversione in C. La cache contiene i byte pronti. */
    if (!phantom_fill_chunk_net_u8(phantom_world, cx, cz,
                                   phantom_bridge_now_ms(), B_torch,
                                   chunk_fill_cache)) return 0;
    chunk_fill_cx = cx; chunk_fill_cz = cz; chunk_fill_valid = 1;
  }
  int sec = cy / 16;
  if (sec < 0 || sec >= 20) { memset(out, 0, 4096); return 1; }
  memcpy(out, chunk_fill_cache + sec * 4096, 4096);
  return 1;
}

int phantom_bridge_fill_chunk_net (int cx_chunk, int cz_chunk, uint8_t *out) {
  if (!phantom_world || !out) return 0;
  return phantom_fill_chunk_net_u8(phantom_world, cx_chunk, cz_chunk,
                                   phantom_bridge_now_ms(), B_torch, out);
}

uint8_t phantom_bridge_effective (int x, int y, int z) {
  if (!phantom_world) return B_air;
  return (uint8_t)phantom_get_effective(phantom_world, x, y, z);
}

uint8_t phantom_bridge_terrain (int x, int y, int z) {
  if (!phantom_world) return B_air;
  return (uint8_t)phantom_terrain(phantom_world, x, y, z);
}

void phantom_bridge_chunk_loaded (int cx, int cz) {
  if (!phantom_world) return;
  chunk_fill_invalidate();
  phantom_load_chunk(phantom_world, cx, cz, phantom_bridge_now_ms());
}

static void broadcast_block_update (int x, int y, int z, uint8_t block) {
  for (int i = 0; i < MAX_PLAYERS; i++) {
    if (player_data[i].client_fd == -1) continue;
    if (getClientState(player_data[i].client_fd) != STATE_PLAY) continue;
    sc_blockUpdate(player_data[i].client_fd, x, y, z, block);
  }
}

void phantom_bridge_on_block_change (int x, int y, int z, uint8_t block) {
  if (!phantom_world) return;
  chunk_fill_invalidate();
  // Invalida nella cache chunk solo il chunk toccato (e quelli dei vicini
  // materializzati), non tutta la cache RAM/swap.
  chunk_cache_invalidate_chunk(x >> 4, z >> 4);
  if (block == B_air) {
    /* Scavo: delta permanente + vicini appena esposti da materializzare.
     * L'update [0] è il blocco scavato stesso: lo manda makeBlockChange. */
    int32_t xyz[3 * 64];
    uint16_t blocks[64];
    int32_t n = phantom_dig_updates(
      phantom_world, x, y, z, phantom_bridge_now_ms(), xyz, blocks, 64);
    for (int32_t i = 1; i < n && i < 64; i++) {
      int ux = xyz[i * 3], uz = xyz[i * 3 + 2];
      chunk_cache_invalidate_chunk(ux >> 4, uz >> 4);
      broadcast_block_update(ux, xyz[i * 3 + 1], uz, (uint8_t)blocks[i]);
    }
    save_deltas_quiet();
  } else {
    phantom_set_block(phantom_world, x, y, z, block, phantom_bridge_now_ms());
    save_deltas_quiet();
  }
}

void phantom_bridge_expire_tick (void) {
  if (!phantom_world) return;
  chunk_fill_invalidate();
  static int32_t xyz[3 * 8192];
  uint16_t air = phantom_air_id(phantom_world);
  int32_t total = 0;
  int last_cx = 0, last_cz = 0, have_last = 0;
  // Fino a 4 lotti da 8192 per tick (~32k aggiornamenti): le voci oltre il
  // budget restano in heap e vengono servite ai tick successivi, senza
  // perdere nessuna scadenza (prima il cap per tick scartava il resto).
  for (int round = 0; round < 4; round++) {
    int32_t n = phantom_expire_batch(
      phantom_world, phantom_bridge_now_ms(), xyz, 8192);
    if (n <= 0) break;
    for (int32_t i = 0; i < n; i++) {
      int bx = xyz[i * 3], bz = xyz[i * 3 + 2];
      int cx = bx >> 4, cz = bz >> 4;
      if (!have_last || cx != last_cx || cz != last_cz) {
        chunk_cache_invalidate_chunk(cx, cz);
        last_cx = cx; last_cz = cz; have_last = 1;
      }
      broadcast_block_update(bx, xyz[i * 3 + 1], bz, (uint8_t)air);
    }
    total += n;
    if (n < 8192) break;
  }
  if (total > 0) {
    printf("phantom: %d lookahead scaduti -> aria (delta %u, lookahead %u rimasti)\n",
           (int)total, phantom_delta_count(phantom_world),
           phantom_lookahead_count(phantom_world));
  }
}

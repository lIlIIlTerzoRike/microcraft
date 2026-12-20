#ifndef H_PHANTOM_BRIDGE
#define H_PHANTOM_BRIDGE

/* Ponte bareiron (C) <-> phantom-core (Rust): mondo fantasma.
 * Attivo solo se phantom_bridge_init() ha creato il mondo; tutti i chiamanti
 * devono poter funzionare anche con il ponte disabilitato (fallback upstream). */

#include <stdint.h>

void phantom_bridge_init (uint32_t seed);
int phantom_bridge_enabled (void);
uint64_t phantom_bridge_now_ms (void);

/* Blocco da inviare al client (palette index): reale se esposto o lookahead
 * non scaduto, altrimenti aria. Le torce sono forzate ad aria qui: vengono
 * inviate dopo il chunk come BlockUpdate dalla coda esistente di packets.c. */
uint8_t phantom_bridge_visible (int x, int y, int z);
/* Riempie una sezione 16x16x16 in ordine naturale (dy<<8)|(dz<<4)|dx con i
 * blocchi visibili (torce filtrate come phantom_bridge_visible). Ritorna 1 se
 * il mondo fantasma e' attivo, 0 altrimenti (out non toccato). */
int phantom_bridge_fill_section (int cx, int cy, int cz, uint8_t *out);
/* Riempie un intero chunk (20*4096 byte, ordine di rete: gruppi di 8 invertiti,
 * torce filtrate in aria) in una sola chiamata FFI. cx/cz = coordinate chunk. */
int phantom_bridge_fill_chunk_net (int cx_chunk, int cz_chunk, uint8_t *out);

/* Realtà del mondo senza filtro visibilità (fisica/collisioni). */
uint8_t phantom_bridge_effective (int x, int y, int z);

/* Terreno rigenerato dal seed, senza delta. */
uint8_t phantom_bridge_terrain (int x, int y, int z);

/* Da chiamare quando un chunk viene inviato: precarica il lookahead. */
void phantom_bridge_chunk_loaded (int cx, int cz);

/* Da chiamare a ogni cambio blocco (makeBlockChange): scavo/piazzamento nel
 * mondo fantasma + broadcast degli update materializzati ai client in PLAY.
 * L'update del blocco principale lo manda già makeBlockChange. */
void phantom_bridge_on_block_change (int x, int y, int z, uint8_t block);

/* Da chiamare a ogni tick di gioco: fa scadere i lookahead e rimanda aria
 * ai client per le posizioni scadute. */
void phantom_bridge_expire_tick (void);

#endif

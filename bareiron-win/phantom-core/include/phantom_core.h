#ifndef PHANTOM_CORE_H
#define PHANTOM_CORE_H

#include <stdint.h>

/* Skeleton FFI: il C host (bareiron) chiede a Rust quale blocco inviare al
 * client per una posizione, applica lo scavo e fa scadere i lookahead.
 * now_ms = orologio monotono in millisecondi (scelta dell'host). */

#ifdef __cplusplus
extern "C" {
#endif

typedef struct PhantomWorld PhantomWorld;

/* Id blocchi skeleton (la mappatura ai registries Minecraft 1.21.x
 * avviene nel layer pacchetti C, non qui). */
enum {
    PHANTOM_AIR = 0,
    PHANTOM_GRASS = 1,
    PHANTOM_DIRT = 2,
    PHANTOM_STONE = 3,
    PHANTOM_BEDROCK = 4,
    PHANTOM_GRAVEL = 5,
    PHANTOM_WATER = 6,
    PHANTOM_SAND = 7,
    PHANTOM_SANDSTONE = 8,
    PHANTOM_COAL_ORE = 9,
    PHANTOM_IRON_ORE = 10,
    PHANTOM_GOLD_ORE = 11,
    PHANTOM_REDSTONE_ORE = 12,
    PHANTOM_DIAMOND_ORE = 13,
    PHANTOM_COPPER_ORE = 14,
    PHANTOM_SNOWY_GRASS = 15,
    PHANTOM_OAK_LOG = 16,
    PHANTOM_OAK_LEAVES = 17
};

PhantomWorld *phantom_new(uint64_t seed);

/* Come phantom_new, ma gli id del terreno vengono tradotti nella palette
 * dell'host (18 voci): [aria, erba, terra, pietra, bedrock, ghiaia, acqua,
 * sabbia, arenaria, carbone, ferro, oro, redstone, diamante, rame, erba
 * innevata, tronco quercia, foglie quercia]. I delta piazzati dal client
 * devono già essere nello spazio host. */
PhantomWorld *phantom_new_pal(uint64_t seed,
                              uint16_t p_air, uint16_t p_grass, uint16_t p_dirt,
                              uint16_t p_stone, uint16_t p_bedrock, uint16_t p_gravel,
                              uint16_t p_water, uint16_t p_sand, uint16_t p_sandstone,
                              uint16_t p_coal_ore, uint16_t p_iron_ore, uint16_t p_gold_ore,
                              uint16_t p_redstone_ore, uint16_t p_diamond_ore,
                              uint16_t p_copper_ore, uint16_t p_snowy_grass,
                              uint16_t p_oak_log, uint16_t p_oak_leaves);

void phantom_free(PhantomWorld *world);

/* Id dell'aria nello spazio host. */
uint16_t phantom_air_id(const PhantomWorld *world);

/* Realtà del mondo senza filtro visibilità (delta inclusi): fisica/collisioni. */
uint16_t phantom_get_effective(const PhantomWorld *world, int32_t x, int32_t y, int32_t z);

/* Terreno rigenerato dal seed, senza delta. */
uint16_t phantom_terrain(const PhantomWorld *world, int32_t x, int32_t y, int32_t z);

/* Registra i lookahead sotto la superficie del chunk (cx, cz). */
void phantom_load_chunk(PhantomWorld *world, int32_t cx, int32_t cz, uint64_t now_ms);

/* Blocco da inviare al client: terreno vero se esposto o lookahead non scaduto,
 * altrimenti aria. */
uint16_t phantom_get_block(const PhantomWorld *world, int32_t x, int32_t y, int32_t z, uint64_t now_ms);
/* Riempie una sezione 16x16x16 (cy = Y in blocchi, out[4096] in ordine
 * naturale (dy<<8)|(dz<<4)|dx, id host). Una FFI per sezione. Ritorna 1. */
int32_t phantom_fill_section(const PhantomWorld *world, int32_t cx, int32_t cy, int32_t cz, uint64_t now_ms, uint16_t *out);
int32_t phantom_fill_chunk(const PhantomWorld *world, int32_t cx, int32_t cz, uint64_t now_ms, uint16_t *out);
int32_t phantom_fill_chunk_net_u8(const PhantomWorld *world, int32_t cx, int32_t cz, uint64_t now_ms, uint16_t torch_id, uint8_t *out);

/* Scava un blocco: salva il delta e materializza gli strati esposti + lookahead.
 * Restituisce il numero di blocchi materializzati di conseguenza. */
int32_t phantom_dig(PhantomWorld *world, int32_t x, int32_t y, int32_t z, uint64_t now_ms);

/* Piazza un blocco (delta permanente). */
void phantom_set_block(PhantomWorld *world, int32_t x, int32_t y, int32_t z, uint16_t block, uint64_t now_ms);

/* Fa scadere i lookahead oltre il TTL (default 30 s). Restituisce quanti sono tornati aria. */
uint32_t phantom_expire(PhantomWorld *world, uint64_t now_ms);

/* Scavo con lista update: scrive fino a `cap` aggiornamenti (posizione e blocco)
 * nei buffer; ritorna il totale generato. Il primo update è sempre il blocco scavato. */
int32_t phantom_dig_updates(PhantomWorld *world, int32_t x, int32_t y, int32_t z,
                            uint64_t now_ms, int32_t *out_xyz, uint16_t *out_blocks, int32_t cap);

/* Scadenza lookahead con posizioni: scrive fino a `cap` terne (x,y,z) scadute
 * (da rimandare ai client come aria); ritorna il totale scaduto. */
int32_t phantom_expire_updates(PhantomWorld *world, uint64_t now_ms, int32_t *out_xyz, int32_t cap);
int32_t phantom_expire_batch(PhantomWorld *world, uint64_t now_ms, int32_t *out_xyz, int32_t cap);

uint32_t phantom_delta_count(const PhantomWorld *world);
uint32_t phantom_lookahead_count(const PhantomWorld *world);

/* Persistenza delta binaria (M3, formato PHD1): magic + count + record
 * (x,y,z i32, blocco u16, spazio host). phantom_load_deltas ritorna 0 se il
 * file non esiste (mondo vergine); entrambi -1 su errore/formato invalido. */
int32_t phantom_save_deltas(const PhantomWorld *world, const char *path);
int32_t phantom_load_deltas(PhantomWorld *world, const char *path);

/* Codifica VarInt (formato protocollo Minecraft) in un buffer fisso, zero allocazioni.
 * Restituisce la lunghezza scritta (1..10). */
uint32_t phantom_varnum_encode(int64_t value, uint8_t out[10]);

#ifdef __cplusplus
}
#endif

#endif

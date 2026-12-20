//! Core Rust selettivo per bareiron-win.
//!
//! Contiene SOLO le parti dove Rust paga davvero:
//! - chunk "fantasma": materializzazione pigra dei blocchi esposti + lookahead a tempo,
//! - delta permanenti dei blocchi cambiati dai player (reindustrializzati alla rigenerazione),
//! - VarInt del protocollo senza allocazioni su heap.
//!
//! Tick di gioco, networking e pacchetti restano in C (bareiron originale in `vendor/`).

use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap};
use std::hash::{BuildHasherDefault, Hasher};
use std::path::Path;

pub type BlockId = u16;
pub type Pos = (i32, i32, i32);

/// Hasher non crittografico stile FxHash: le chiavi sono u64 compattate, non
/// serve SipHash (molto piu' lento) per mappe interne di migliaia di voci.
#[derive(Default)]
struct FxHasher {
    hash: u64,
}

impl FxHasher {
    #[inline(always)]
    fn mix(&mut self, word: u64) {
        self.hash = (self.hash.rotate_left(5) ^ word).wrapping_mul(0x517C_C1B7_2722_A9E5);
    }
}

impl Hasher for FxHasher {
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        for chunk in bytes.chunks(8) {
            let mut buf = [0u8; 8];
            buf[..chunk.len()].copy_from_slice(chunk);
            self.mix(u64::from_le_bytes(buf));
        }
    }
    #[inline]
    fn write_u8(&mut self, i: u8) {
        self.mix(i as u64);
    }
    #[inline]
    fn write_u16(&mut self, i: u16) {
        self.mix(i as u64);
    }
    #[inline]
    fn write_u32(&mut self, i: u32) {
        self.mix(i as u64);
    }
    #[inline]
    fn write_u64(&mut self, i: u64) {
        self.mix(i);
    }
    #[inline]
    fn write_usize(&mut self, i: usize) {
        self.mix(i as u64);
    }
    #[inline]
    fn finish(&self) -> u64 {
        self.hash
    }
}

type FxHashMap<K, V> = HashMap<K, V, BuildHasherDefault<FxHasher>>;

/// Posizione compattata in u64: x 26 bit | z 26 bit | y 12 bit (stesso schema
/// del protocollo Minecraft: copre +-33.5M in x/z e -2048..2047 in y).
#[inline(always)]
fn pack_pos(x: i32, y: i32, z: i32) -> u64 {
    (((x as u32 as u64) & 0x03FF_FFFF) << 38)
        | (((z as u32 as u64) & 0x03FF_FFFF) << 12)
        | ((y as u32 as u64) & 0xFFF)
}

#[inline(always)]
fn unpack_pos(k: u64) -> Pos {
    let y = ((k & 0xFFF) as i32) << 20 >> 20;
    let z = (((k >> 12) & 0x03FF_FFFF) as i32) << 6 >> 6;
    let x = ((k >> 38) as i32) << 6 >> 6;
    (x, y, z)
}

/// Chiave della colonna chunk (cx, cz) -> u64.
#[inline(always)]
fn pack_chunk(cx: i32, cz: i32) -> u64 {
    ((cx as u32 as u64) << 32) | (cz as u32 as u64)
}

/// Indici skeleton = ordine del contratto palette (18 voci, condiviso col bridge C).
pub const AIR: BlockId = 0;
pub const GRASS: BlockId = 1;
pub const DIRT: BlockId = 2;
pub const STONE: BlockId = 3;
pub const BEDROCK: BlockId = 4;
pub const GRAVEL: BlockId = 5;
pub const WATER: BlockId = 6;
pub const SAND: BlockId = 7;
pub const SANDSTONE: BlockId = 8;
pub const COAL_ORE: BlockId = 9;
pub const IRON_ORE: BlockId = 10;
pub const GOLD_ORE: BlockId = 11;
pub const REDSTONE_ORE: BlockId = 12;
pub const DIAMOND_ORE: BlockId = 13;
pub const COPPER_ORE: BlockId = 14;
pub const SNOWY_GRASS: BlockId = 15;
pub const OAK_LOG: BlockId = 16;
pub const OAK_LEAVES: BlockId = 17;

/// Numero di voci della palette host.
pub const PALETTE_LEN: usize = 18;

/// Livello del mare: sopra la superficie e fino a qui l'aria diventa acqua
/// (upstream worldgen.c: acqua sotto y=64).
const WATER_LEVEL: i32 = 63;

/// Sale del noise biomi (celle 48) e della soglia deserto.
const BIOME_SALT: u64 = 0x4249_4F4D_4500_0002;
/// Sale del roll minerali.
const ORE_SALT: u64 = 0x4F52_4553_0000_0001;
/// Sale della presenza alberi per cella.
const TREE_CELL_SALT: u64 = 0x5452_4545_0000_0001;
/// Sale del salto d'angolo delle chiome.
const TREE_LEAF_SALT: u64 = 0x4C45_4146_0000_0001;
/// Lato della cella alberi (6x6 blocchi).
const TREE_CELL: i32 = 6;

/// TTL di default dello strato lookahead (ms): decisione di design 30 s.
pub const DEFAULT_LOOKAHEAD_TTL_MS: u64 = 30_000;

fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    x ^ (x >> 31)
}

/// Salts del noise grotte (celle 6) e delle tasche di ghiaia (celle 3).
const CAVE_SALT: u64 = 0xCAFE_1234_5678_9ABC;
const GRAVEL_SALT_BASE: u64 = 0x4741_4C41_4C41_4C41;

/// Lattice dei corner del noise 3D delle grotte: precalcolata una volta per
/// chunk, sostituisce 8 splitmix64 per ogni blocco di pietra. Stessa formula
/// di `PhantomWorld::noise3` (celle 6, smoothstep, trilineare): risultati
/// bit-identici, solo senza ricalcolare gli angoli condivisi.
struct CaveLattice {
    nx: usize,
    nz: usize,
    gx_min: i32,
    gy_min: i32,
    gz_min: i32,
    vals: Vec<f64>,
}

impl CaveLattice {
    fn new(seed: u64, x0: i32, x1: i32, z0: i32, z1: i32, y1: i32) -> Self {
        let gx_min = x0.div_euclid(6);
        let gx_max = x1.div_euclid(6) + 1;
        let gy_min = 0;
        let gy_max = y1.div_euclid(6) + 1;
        let gz_min = z0.div_euclid(6);
        let gz_max = z1.div_euclid(6) + 1;
        let nx = (gx_max - gx_min + 1) as usize;
        let nz = (gz_max - gz_min + 1) as usize;
        let ny = (gy_max - gy_min + 1) as usize;
        let mut vals = Vec::with_capacity(nx * ny * nz);
        for gy in gy_min..=gy_max {
            let cy = (gy as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25);
            for gz in gz_min..=gz_max {
                let cz = (gz as i64 as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F);
                for gx in gx_min..=gx_max {
                    let cx = (gx as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407);
                    let h = splitmix64(seed ^ CAVE_SALT ^ cx ^ cy ^ cz);
                    vals.push(((h >> 11) as f64) / ((1u64 << 53) as f64));
                }
            }
        }
        Self { nx, nz, gx_min, gy_min, gz_min, vals }
    }

    #[inline(always)]
    fn proj_x(&self, x: i32) -> (usize, f64) {
        let g = (x.div_euclid(6) - self.gx_min) as usize;
        let f = x.rem_euclid(6) as f64 / 6.0;
        (g, f * f * (3.0 - 2.0 * f))
    }

    #[inline(always)]
    fn proj_y(&self, y: i32) -> (usize, f64) {
        let g = (y.div_euclid(6) - self.gy_min) as usize;
        let f = y.rem_euclid(6) as f64 / 6.0;
        (g, f * f * (3.0 - 2.0 * f))
    }

    #[inline(always)]
    fn proj_z(&self, z: i32) -> (usize, f64) {
        let g = (z.div_euclid(6) - self.gz_min) as usize;
        let f = z.rem_euclid(6) as f64 / 6.0;
        (g, f * f * (3.0 - 2.0 * f))
    }

    /// I 4 valori x-interpolati di una cella (gx,gy,gz) per la colonna fissa:
    /// (x00,x10,x01,x11) = piano gy e gy+1. Stesse espressioni di noise3, cosi'
    /// ogni y della cella (6 strati) riusa questi senza ricaricare 8 corner.
    #[inline(always)]
    fn planes(&self, gx: usize, gy: usize, gz: usize, sx: f64) -> (f64, f64, f64, f64) {
        let nx = self.nx;
        let nz = self.nz;
        let layer = nx * nz;
        let i = (gy * nz + gz) * nx + gx;
        let v = &self.vals;
        let c000 = v[i];
        let c100 = v[i + 1];
        let c010 = v[i + layer];
        let c110 = v[i + layer + 1];
        let c001 = v[i + nx];
        let c101 = v[i + nx + 1];
        let c011 = v[i + layer + nx];
        let c111 = v[i + layer + nx + 1];
        // Stesso ordine di operazioni di noise3: risultati bit-identici.
        let x00 = c000 + (c100 - c000) * sx;
        let x10 = c010 + (c110 - c010) * sx;
        let x01 = c001 + (c101 - c001) * sx;
        let x11 = c011 + (c111 - c011) * sx;
        (x00, x10, x01, x11)
    }
}

/// Lattice booleana delle tasche di ghiaia (celle 3): un hash per cella
/// invece di uno per blocco di pietra.
struct GravelLattice {
    nx: usize,
    nz: usize,
    gx_min: i32,
    gy_min: i32,
    gz_min: i32,
    hits: Vec<bool>,
}

impl GravelLattice {
    fn new(seed: u64, x0: i32, x1: i32, z0: i32, z1: i32, y1: i32) -> Self {
        let base = seed ^ GRAVEL_SALT_BASE.wrapping_sub(seed);
        let gx_min = x0.div_euclid(3);
        let gx_max = x1.div_euclid(3);
        let gy_min = 0;
        let gy_max = y1.div_euclid(3);
        let gz_min = z0.div_euclid(3);
        let gz_max = z1.div_euclid(3);
        let nx = (gx_max - gx_min + 1) as usize;
        let nz = (gz_max - gz_min + 1) as usize;
        let ny = (gy_max - gy_min + 1) as usize;
        let mut hits = Vec::with_capacity(nx * ny * nz);
        for gy in gy_min..=gy_max {
            let cy = (gy as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25);
            for gz in gz_min..=gz_max {
                let cz = (gz as i64 as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F);
                for gx in gx_min..=gx_max {
                    let cx = (gx as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407);
                    hits.push(splitmix64(base ^ cx ^ cy ^ cz) % 100 < 12);
                }
            }
        }
        Self { nx, nz, gx_min, gy_min, gz_min, hits }
    }

    #[inline(always)]
    fn proj_x(&self, x: i32) -> usize {
        (x.div_euclid(3) - self.gx_min) as usize
    }

    #[inline(always)]
    fn proj_z(&self, z: i32) -> usize {
        (z.div_euclid(3) - self.gz_min) as usize
    }

    #[inline(always)]
    fn proj_y(&self, y: i32) -> usize {
        (y.div_euclid(3) - self.gy_min) as usize
    }

    #[inline(always)]
    fn at_proj(&self, gx: usize, gy: usize, gz: usize) -> bool {
        self.hits[(gy * self.nz + gz) * self.nx + gx]
    }
}

pub mod varnum {
    //! VarInt/VarLong del protocollo Minecraft su buffer fisso: zero allocazioni.

    /// Scrivi `value` in `out` (10 byte bastano per un VarLong). Ritorna i byte scritti.
    pub fn encode(value: i64, out: &mut [u8; 10]) -> usize {
        let mut v = value as u64;
        let mut n = 0;
        loop {
            let mut byte = (v & 0x7F) as u8;
            v >>= 7;
            if v != 0 {
                byte |= 0x80;
            }
            out[n] = byte;
            n += 1;
            if v == 0 {
                return n;
            }
        }
    }

    /// Decodifica dal buffer; restituisce (valore, byte consumati) o None se troncato.
    pub fn decode(buf: &[u8]) -> Option<(i64, usize)> {
        let mut result: u64 = 0;
        let mut shift = 0u32;
        for (i, &byte) in buf.iter().enumerate() {
            result |= ((byte & 0x7F) as u64) << shift;
            if byte & 0x80 == 0 {
                return Some((result as i64, i + 1));
            }
            shift += 7;
            if shift >= 64 {
                return None;
            }
        }
        None
    }
}

/// Mondo "fantasma": il terreno vero esiste solo come funzione del seed;
/// in memoria restano delta (permanenti) e lookahead (temporanei, a scadenza).
pub struct PhantomWorld {
    seed: u64,
    /// Modifiche dei player: posizione compattata -> blocco (AIR = scavato).
    /// Persistente su disco.
    deltas: FxHashMap<u64, BlockId>,
    /// Indice dei delta per chunk (chiave chunk -> posizioni compattate):
    /// fill_chunk e load_chunk toccano solo i chunk vicini, non tutti i delta.
    delta_chunks: FxHashMap<u64, Vec<u64>>,
    /// Strati precaricati sotto i blocchi esposti: posizione -> istante di
    /// caricamento (ms). Se non vengono esposti entro il TTL, tornano aria.
    lookahead: FxHashMap<u64, u64>,
    /// Scadenze lookahead ordinate per istante di caricamento (min-heap):
    /// expire_updates estrae solo le voci scadute invece di scansionare tutto.
    lookahead_expiry: BinaryHeap<Reverse<(u64, u64)>>,
    /// Indice dei lookahead per chunk (chiave chunk -> posizioni): fill_chunk
    /// risolve la visibilita' con un bitset locale invece di una hash lookup
    /// per ogni blocco solido nascosto (fino a ~13k per chunk su 1M voci).
    look_chunks: FxHashMap<u64, Vec<u64>>,
    pub lookahead_ttl_ms: u64,
    /// Mappa skeleton -> id blocco dell'host: indice nell'ordine del contratto
    /// [AIR, GRASS, DIRT, STONE, BEDROCK, GRAVEL, WATER, SAND, SANDSTONE,
    /// COAL_ORE, IRON_ORE, GOLD_ORE, REDSTONE_ORE, DIAMOND_ORE, COPPER_ORE,
    /// SNOWY_GRASS, OAK_LOG, OAK_LEAVES].
    /// L'host C passa gli indici palette di bareiron (B_air, B_grass_block, ...);
    /// i delta invece sono già nello spazio dell'host e vengono conservati tali quali.
    palette: [BlockId; PALETTE_LEN],
}

impl PhantomWorld {
    pub fn new(seed: u64) -> Self {
        Self::with_palette(
            seed,
            [
                AIR, GRASS, DIRT, STONE, BEDROCK, GRAVEL, WATER, SAND, SANDSTONE, COAL_ORE,
                IRON_ORE, GOLD_ORE, REDSTONE_ORE, DIAMOND_ORE, COPPER_ORE, SNOWY_GRASS, OAK_LOG,
                OAK_LEAVES,
            ],
        )
    }

    pub fn with_palette(seed: u64, palette: [BlockId; PALETTE_LEN]) -> Self {
        Self {
            seed,
            deltas: FxHashMap::default(),
            delta_chunks: FxHashMap::default(),
            lookahead: FxHashMap::default(),
            lookahead_expiry: BinaryHeap::new(),
            look_chunks: FxHashMap::default(),
            lookahead_ttl_ms: DEFAULT_LOOKAHEAD_TTL_MS,
            palette,
        }
    }

    /// Registra un delta e lo indicizza nel chunk di appartenenza.
    #[inline]
    fn insert_delta(&mut self, key: u64, block: BlockId) -> Option<BlockId> {
        let prev = self.deltas.insert(key, block);
        if prev.is_none() {
            let (x, _, z) = unpack_pos(key);
            self.delta_chunks
                .entry(pack_chunk(x.div_euclid(16), z.div_euclid(16)))
                .or_default()
                .push(key);
        }
        prev
    }

    /// Id dell'aria nello spazio dell'host.
    pub fn air(&self) -> BlockId {
        self.palette[0]
    }

    pub fn delta_count(&self) -> usize {
        self.deltas.len()
    }

    pub fn lookahead_count(&self) -> usize {
        self.lookahead.len()
    }

    /// Altezza della superficie in una colonna (funzione pura del seed):
    /// value noise a 2 ottave con smoothstep (celle 28/11, pesi .70/.30), quote 61..73.
    /// Derivata max dell'interpolante = 1.5 x variazione angoli (<= 1); pendenza
    /// continua max = 12*1.5*(0.70/28 + 0.30/11) ~= 0.94 < 1 blocco per colonna,
    /// quindi dopo il round |Δh| <= 1 tra colonne adiacenti: niente pareti >1
    /// blocco ne' ottava fine a celle 3.
    pub fn height_at(&self, x: i32, z: i32) -> i32 {
        fn corner01(seed: u64, cx: i32, cz: i32, salt: u64) -> f64 {
            let h = splitmix64(
                seed ^ salt
                    ^ (cx as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407)
                    ^ (cz as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25),
            );
            ((h >> 11) as f64) / ((1u64 << 53) as f64)
        }
        fn octave(seed: u64, x: i32, z: i32, cell: i32, salt: u64) -> f64 {
            let gx = x.div_euclid(cell);
            let gz = z.div_euclid(cell);
            let fx = x.rem_euclid(cell) as f64 / cell as f64;
            let fz = z.rem_euclid(cell) as f64 / cell as f64;
            let sx = fx * fx * (3.0 - 2.0 * fx);
            let sz = fz * fz * (3.0 - 2.0 * fz);
            let v00 = corner01(seed, gx, gz, salt);
            let v10 = corner01(seed, gx + 1, gz, salt);
            let v01 = corner01(seed, gx, gz + 1, salt);
            let v11 = corner01(seed, gx + 1, gz + 1, salt);
            v00 * (1.0 - sx) * (1.0 - sz)
                + v10 * sx * (1.0 - sz)
                + v01 * (1.0 - sx) * sz
                + v11 * sx * sz
        }
        let n = 0.70 * octave(self.seed, x, z, 28, 0x243F_6A88_85A3_08D3)
            + 0.30 * octave(self.seed, x, z, 11, 0x1319_8A2E_0370_7344);
        61 + (12.0 * n.clamp(0.0, 1.0)).round() as i32
    }

    /// Noise 3D value-noise trilineare (celle `cell`, interpolazione smoothstep):
    /// ritorna un valore in [0, 1), funzione pura del seed. Usato per le grotte.
    fn noise3(&self, x: i32, y: i32, z: i32, cell: i32, salt: u64) -> f64 {
        fn corner01(seed: u64, cx: i32, cy: i32, cz: i32, salt: u64) -> f64 {
            let h = splitmix64(
                seed ^ salt
                    ^ (cx as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407)
                    ^ (cy as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25)
                    ^ (cz as i64 as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F),
            );
            ((h >> 11) as f64) / ((1u64 << 53) as f64)
        }
        fn sm(f: f64) -> f64 {
            f * f * (3.0 - 2.0 * f)
        }
        let gx = x.div_euclid(cell);
        let gy = y.div_euclid(cell);
        let gz = z.div_euclid(cell);
        let sx = sm(x.rem_euclid(cell) as f64 / cell as f64);
        let sy = sm(y.rem_euclid(cell) as f64 / cell as f64);
        let sz = sm(z.rem_euclid(cell) as f64 / cell as f64);
        let c000 = corner01(self.seed, gx, gy, gz, salt);
        let c100 = corner01(self.seed, gx + 1, gy, gz, salt);
        let c010 = corner01(self.seed, gx, gy + 1, gz, salt);
        let c110 = corner01(self.seed, gx + 1, gy + 1, gz, salt);
        let c001 = corner01(self.seed, gx, gy, gz + 1, salt);
        let c101 = corner01(self.seed, gx + 1, gy, gz + 1, salt);
        let c011 = corner01(self.seed, gx, gy + 1, gz + 1, salt);
        let c111 = corner01(self.seed, gx + 1, gy + 1, gz + 1, salt);
        let x00 = c000 + (c100 - c000) * sx;
        let x10 = c010 + (c110 - c010) * sx;
        let x01 = c001 + (c101 - c001) * sx;
        let x11 = c011 + (c111 - c011) * sx;
        let y0 = x00 + (x10 - x00) * sy;
        let y1 = x01 + (x11 - x01) * sy;
        y0 + (y1 - y0) * sz
    }

    /// Tasche di ghiaia: hash della cella 3x3x3; ~12% delle celle è ghiaia.
    fn gravel_pocket(&self, x: i32, y: i32, z: i32) -> bool {
        let h = splitmix64(
            self.seed
                ^ 0x4741_4C41_4C41_4C41u64.wrapping_sub(self.seed)
                ^ (x.div_euclid(3) as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407)
                ^ (y.div_euclid(3) as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25)
                ^ (z.div_euclid(3) as i64 as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F),
        );
        h % 100 < 12
    }

    /// Hash 3D deterministico del seed (usato da minerali e alberi).
    fn hash3(&self, x: i32, y: i32, z: i32, salt: u64) -> u64 {
        splitmix64(
            self.seed
                ^ salt
                ^ (x as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407)
                ^ (y as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25)
                ^ (z as i64 as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F),
        )
    }

    /// Value noise 2D in [0, 1) su griglia `cell`, smoothstep (stesso stile di height_at).
    fn value2d(&self, x: i32, z: i32, cell: i32, salt: u64) -> f64 {
        fn corner01(seed: u64, cx: i32, cz: i32, salt: u64) -> f64 {
            let h = splitmix64(
                seed ^ salt
                    ^ (cx as i64 as u64).wrapping_mul(0xA24B_AED4_963E_E407)
                    ^ (cz as i64 as u64).wrapping_mul(0x9FB2_1C65_1E98_DF25),
            );
            ((h >> 11) as f64) / ((1u64 << 53) as f64)
        }
        let gx = x.div_euclid(cell);
        let gz = z.div_euclid(cell);
        let fx = x.rem_euclid(cell) as f64 / cell as f64;
        let fz = z.rem_euclid(cell) as f64 / cell as f64;
        let sx = fx * fx * (3.0 - 2.0 * fx);
        let sz = fz * fz * (3.0 - 2.0 * fz);
        let v00 = corner01(self.seed, gx, gz, salt);
        let v10 = corner01(self.seed, gx + 1, gz, salt);
        let v01 = corner01(self.seed, gx, gz + 1, salt);
        let v11 = corner01(self.seed, gx + 1, gz + 1, salt);
        v00 * (1.0 - sx) * (1.0 - sz)
            + v10 * sx * (1.0 - sz)
            + v01 * (1.0 - sx) * sz
            + v11 * sx * sz
    }

    /// Bioma di colonna (upstream worldgen.c: plains/desert): deserto se il
    /// value noise a celle 48 supera 0.72, altrimenti pianura. Niente oceano:
    /// i bacini nascono dove h < WATER_LEVEL.
    fn is_desert(&self, x: i32, z: i32) -> bool {
        self.value2d(x, z, 48, BIOME_SALT) > 0.72
    }

    /// Zona innevata di pianura: banda di biome noise (sale diverso dal
    /// deserto), indipendente dall'altezza — la neve finisce solo sulla
    /// terra asciutta perche' la riva (h <= 64) e' gestita prima.
    fn is_snowy(&self, x: i32, z: i32) -> bool {
        !self.is_desert(x, z) && self.value2d(x, z, 48, 0x534E_5759_504C_4149) > 0.62
    }

    /// Minerale in un blocco di pietra: un solo roll in [0, 1000), fasce in
    /// cascata dal minerale più raro. Le fasce di profondità seguono l'upstream.
    fn ore_at(&self, x: i32, y: i32, z: i32, h: i32) -> Option<BlockId> {
        // Sopra la fascia di ogni minerale e a ridosso della superficie
        // (y >= h-4): nessuna fascia puo' scattare, evita l'hash.
        if y >= 52 && y >= h - 4 {
            return None;
        }
        let roll = self.hash3(x, y, z, ORE_SALT) % 1000;
        if y < 20 && roll < 3 {
            Some(DIAMOND_ORE)
        } else if y < 24 && roll < 4 {
            Some(REDSTONE_ORE)
        } else if y < 32 && roll < 4 {
            Some(GOLD_ORE)
        } else if y < 52 && roll < 6 {
            Some(COPPER_ORE)
        } else if y < 48 && roll < 8 {
            Some(IRON_ORE)
        } else if y < h - 4 && roll < 12 {
            Some(COAL_ORE)
        } else {
            None
        }
    }

    /// Albero della cella 6x6 (cx, cz) -> (tx, tz, base_y, tronco_h).
    /// ~12% delle celle ha una quercia in posizione hashata dentro la cella;
    /// solo pianura con superficie erbosa, h in 65..71 (mai acqua, deserto, neve).
    fn tree_at_cell(&self, cx: i32, cz: i32) -> Option<(i32, i32, i32, i32)> {
        let h = self.hash3(cx, 0, cz, TREE_CELL_SALT);
        if h % 100 >= 12 {
            return None;
        }
        let tx = cx * TREE_CELL + (splitmix64(h ^ 0x9E37) % TREE_CELL as u64) as i32;
        let tz = cz * TREE_CELL + (splitmix64(h ^ 0x7F4A) % TREE_CELL as u64) as i32;
        let trunk_h = 4 + (splitmix64(h ^ 0x1CE4) % 3) as i32;
        let base_y = self.height_at(tx, tz);
        if !(65..=71).contains(&base_y) || self.is_desert(tx, tz) {
            return None;
        }
        Some((tx, tz, base_y, trunk_h))
    }

    /// Tronco/chioma che copre (x, y, z) se il blocco sarebbe aria.
    /// Guarda le celle candidate nel raggio di ±8 blocchi (al più 4x4): niente
    /// allocazioni, solo hash e height_at per le celle che ospitano un albero.
    fn tree_override(&self, x: i32, y: i32, z: i32) -> Option<BlockId> {
        // Banda utile: base 65..71, tronco <= 6 (fino a 77), chioma +2 (79).
        if !(66..=79).contains(&y) {
            return None;
        }
        let c0x = (x - 8).div_euclid(TREE_CELL);
        let c1x = (x + 8).div_euclid(TREE_CELL);
        let c0z = (z - 8).div_euclid(TREE_CELL);
        let c1z = (z + 8).div_euclid(TREE_CELL);
        for cx in c0x..=c1x {
            for cz in c0z..=c1z {
                let Some((tx, tz, base_y, trunk_h)) = self.tree_at_cell(cx, cz) else {
                    continue;
                };
                let top = base_y + trunk_h;
                if tx == x && tz == z && y > base_y && y <= top {
                    return Some(OAK_LOG);
                }
                if y >= top - 1 && y <= top + 2 {
                    let dx = (x - tx).abs();
                    let dz = (z - tz).abs();
                    // Raggio 2 nei due strati bassi, 1 nei due alti.
                    let r = if y <= top { 2 } else { 1 };
                    if dx.max(dz) <= r {
                        // Angoli dello strato largo: saltati al 50% via hash.
                        let corner = r == 2 && dx == 2 && dz == 2;
                        if !corner || self.hash3(x, y, z, TREE_LEAF_SALT) & 1 == 0 {
                            return Some(OAK_LEAVES);
                        }
                    }
                }
            }
        }
        None
    }

    /// Blocco skeleton del terreno rigenerato dal seed (indice palette).
    ///
    /// Upstream (worldgen.c getTerrainAt) portato nel modello fantasma:
    /// - acqua sopra la superficie fino a WATER_LEVEL (63);
    /// - biomi per colonna: deserto (sabbia/arenaria) o pianura;
    /// - pianura con h <= 64 = riva (sabbia + 2 arenaria), h >= 65 erba,
    ///   h >= 65 erba (innevata nelle zone innevate), 3 strati di terra sotto;
    /// - pietra sotto: grotte (noise 3D, solo y <= h-8), poi minerali, poi
    ///   tasche di ghiaia; bedrock a y <= 0;
    /// - querce in pianura (tronco 4..6, chioma a raggio 2/1), solo su aria.
    fn skeleton_block(&self, x: i32, y: i32, z: i32) -> BlockId {
        if y <= 0 {
            return BEDROCK;
        }
        let h = self.height_at(x, z);
        if y > h {
            if y <= WATER_LEVEL {
                return WATER;
            }
            return self.tree_override(x, y, z).unwrap_or(AIR);
        }
        // Superficie e sottosuolo della colonna secca (y <= h).
        let desert = self.is_desert(x, z);
        let base = if desert {
            // Deserto: 3 strati di sabbia, poi arenaria (y > h-6), poi pietra.
            if y > h - 3 {
                SAND
            } else if y > h - 6 {
                SANDSTONE
            } else {
                STONE
            }
        } else if h <= 64 {
            // Riva: 3 strati di sabbia, 2 di arenaria, poi pietra.
            if y > h - 3 {
                SAND
            } else if y >= h - 5 {
                SANDSTONE
            } else {
                STONE
            }
        } else if y == h {
            // Neve nelle zone innevate (banda di biome noise): patch
            // ampie e coerenti, niente blocchi neve isolati per soglia.
            if self.is_snowy(x, z) {
                SNOWY_GRASS
            } else {
                GRASS
            }
        } else if y > h - 4 {
            DIRT
        } else {
            STONE
        };
        if base != STONE {
            return base;
        }
        // Priorità nella pietra: grotta (aria) > minerale > ghiaia > pietra.
        if y >= 2 && y <= h - 8 && (self.noise3(x, y, z, 6, 0xCAFE_1234_5678_9ABCu64) - 0.5).abs() < 0.045 {
            return AIR;
        }
        if let Some(ore) = self.ore_at(x, y, z, h) {
            return ore;
        }
        if self.gravel_pocket(x, y, z) {
            return GRAVEL;
        }
        STONE
    }

    /// Blocco del terreno rigenerato dal seed, già tradotto nello spazio id
    /// dell'host tramite la palette.
    pub fn terrain_block(&self, x: i32, y: i32, z: i32) -> BlockId {
        self.palette[self.skeleton_block(x, y, z) as usize]
    }

    /// Terreno vero con i delta dei player già applicati (la "realtà" del mondo).
    pub fn effective_block(&self, x: i32, y: i32, z: i32) -> BlockId {
        match self.deltas.get(&pack_pos(x, y, z)) {
            Some(&b) => b,
            None => self.terrain_block(x, y, z),
        }
    }

    /// Esposizione: almeno una faccia vicina è aria nella realtà del mondo.
    pub fn is_exposed(&self, x: i32, y: i32, z: i32) -> bool {
        let air = self.air();
        self.effective_block(x + 1, y, z) == air
            || self.effective_block(x - 1, y, z) == air
            || self.effective_block(x, y + 1, z) == air
            || self.effective_block(x, y - 1, z) == air
            || self.effective_block(x, y, z + 1) == air
            || self.effective_block(x, y, z - 1) == air
    }

    fn register_lookahead_below(&mut self, x: i32, y: i32, z: i32, now_ms: u64) -> bool {
        let by = y - 1;
        if self.effective_block(x, by, z) == self.air() {
            return false;
        }
        if self.is_exposed_cheap(x, by, z) {
            return false; // già esposto: non è un lookahead, è realtà visibile
        }
        let key = pack_pos(x, by, z);
        self.lookahead_record(key, now_ms);
        true
    }

    /// Registra un lookahead (mappa + heap scadenze + indice per chunk).
    #[inline]
    fn lookahead_record(&mut self, key: u64, now_ms: u64) {
        let prev = self.lookahead.insert(key, now_ms);
        self.lookahead_expiry.push(Reverse((now_ms, key)));
        if prev.is_none() {
            let (x, _, z) = unpack_pos(key);
            let ck = pack_chunk(x.div_euclid(16), z.div_euclid(16));
            let list = self.look_chunks.entry(ck).or_default();
            if list.len() >= 768 {
                // compatta: via le voci non piu' vive, senza duplicati
                list.retain(|k| self.lookahead.contains_key(k));
                list.sort_unstable();
                list.dedup();
            }
            list.push(key);
        }
    }

    /// Esposizione con scorciatoia: un blocco nella fascia superficiale
    /// (h-7..h) e' sempre solido (terra/sabbia/erba/arenaria/pietra, le grotte
    /// partono solo a h-8), quindi non serve il terrain_block completo; sopra
    /// la superficie resta il test esatto (acqua/albero/aria). Delta inclusi.
    fn is_exposed_cheap(&self, x: i32, y: i32, z: i32) -> bool {
        let air = self.air();
        const OFF: [(i32, i32, i32); 6] = [
            (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1),
        ];
        for (dx, dy, dz) in OFF {
            let (nx, ny, nz) = (x + dx, y + dy, z + dz);
            if let Some(&d) = self.deltas.get(&pack_pos(nx, ny, nz)) {
                if d == air {
                    return true;
                }
                continue;
            }
            if ny <= 0 {
                continue; // bedrock
            }
            let h = self.height_at(nx, nz);
            if ny > h {
                if ny <= WATER_LEVEL {
                    continue; // acqua
                }
                if self.tree_override(nx, ny, nz).is_none() {
                    return true; // aria
                }
                continue;
            }
            if ny > h - 8 {
                continue; // fascia superficiale sempre solida
            }
            // Profondita' >= 8: possibile grotta/tasca (controllo esatto).
            if self.terrain_block(nx, ny, nz) == air {
                return true;
            }
        }
        false
    }

    /// Alberi candidati che possono coprire il chunk di origine (x0,z0).
    fn chunk_trees(&self, x0: i32, z0: i32) -> Vec<(i32, i32, i32, i32)> {
        let mut trees = Vec::new();
        let c0x = (x0 - 9).div_euclid(TREE_CELL);
        let c1x = (x0 + 16 + 8).div_euclid(TREE_CELL);
        let c0z = (z0 - 9).div_euclid(TREE_CELL);
        let c1z = (z0 + 16 + 8).div_euclid(TREE_CELL);
        for tcx in c0x..=c1x {
            for tcz in c0z..=c1z {
                if let Some(t) = self.tree_at_cell(tcx, tcz) {
                    trees.push(t);
                }
            }
        }
        trees
    }

    /// Buffer degli alberi per le colonne x0-1..=x0+16, z0-1..=z0+16, y 60..=79:
    /// valore = id skeleton + 1 (0 = nessun blocco d'albero). Prima vince
    /// (stesso ordine/priorita' di tree_override_in: tronco prima delle foglie
    /// nello stesso albero, alberi nell'ordine della lista).
    fn build_tree_buf(
        &self,
        trees: &[(i32, i32, i32, i32)],
        x0: i32,
        z0: i32,
        buf: &mut [u16; 20 * 18 * 18],
    ) {
        buf.fill(0);
        const Y0: i32 = 60;
        let lx0 = x0 - 1;
        let lz0 = z0 - 1;
        for &(tx, tz, base_y, trunk_h) in trees {
            let top = base_y + trunk_h;
            if tx >= lx0 && tx < lx0 + 18 && tz >= lz0 && tz < lz0 + 18 {
                let lx = (tx - lx0) as usize;
                let lz = (tz - lz0) as usize;
                for y in (base_y + 1)..=top {
                    if (Y0..=79).contains(&y) {
                        let idx = ((y - Y0) as usize * 18 + lz) * 18 + lx;
                        if buf[idx] == 0 {
                            buf[idx] = OAK_LOG + 1;
                        }
                    }
                }
            }
            for y in (top - 1)..=(top + 2) {
                if !(Y0..=79).contains(&y) || y < 66 {
                    continue;
                }
                let r: i32 = if y <= top { 2 } else { 1 };
                for dx in -r..=r {
                    for dz in -r..=r {
                        let x = tx + dx;
                        let z = tz + dz;
                        if x < lx0 || x >= lx0 + 18 || z < lz0 || z >= lz0 + 18 {
                            continue;
                        }
                        let corner = r == 2 && dx.abs() == 2 && dz.abs() == 2;
                        if corner && (self.hash3(x, y, z, TREE_LEAF_SALT) & 1) != 0 {
                            continue;
                        }
                        let lx = (x - lx0) as usize;
                        let lz = (z - lz0) as usize;
                        let idx = ((y - Y0) as usize * 18 + lz) * 18 + lx;
                        if buf[idx] == 0 {
                            buf[idx] = OAK_LEAVES + 1;
                        }
                    }
                }
            }
        }
    }

    /// Caricamento iniziale di un chunk: precarica il lookahead sotto la superficie.
    /// La superficie è quella *effettiva* (delta inclusi): se il player ha
    /// scavato l'erba, la nuova superficie è la terra esposta e il lookahead
    /// va precaricato sotto di essa (rientro dopo riavvio, M3).
    pub fn load_chunk(&mut self, cx: i32, cz: i32, now_ms: u64) {
        let x0 = cx * 16;
        let z0 = cz * 16;
        // Alberi candidati che possono coprire il chunk (celle 6x6, bordo ±8).
        let trees = self.chunk_trees(x0, z0);
        let mut tree_buf = [0u16; 20 * 18 * 18];
        if !trees.is_empty() {
            self.build_tree_buf(&trees, x0, z0, &mut tree_buf);
        }
        // Delta presenti nel chunk: y massimo per colonna (per lo scan mirato).
        // Solo i delta del chunk (indice per chunk), non l'intera mappa.
        let mut delta_top = [[-1i32; 16]; 16];
        if let Some(keys) = self.delta_chunks.get(&pack_chunk(cx, cz)) {
            for &key in keys {
                let (px, py, pz) = unpack_pos(key);
                if py >= 0 && py < 320 {
                    let di = &mut delta_top[(pz - z0) as usize][(px - x0) as usize];
                    if py > *di {
                        *di = py;
                    }
                }
            }
        }
        // Griglia dei delta nelle 3x3 colonne vicine (±1 dall'area del chunk):
        // solo per le colonne senza delta, per sapere se un vicino ha delta.
        let mut delta_near = [false; 18 * 18];
        let has_any_delta = !self.delta_chunks.is_empty();
        if has_any_delta {
            for dcx in (cx - 1)..=(cx + 1) {
                for dcz in (cz - 1)..=(cz + 1) {
                    if let Some(keys) = self.delta_chunks.get(&pack_chunk(dcx, dcz)) {
                        for &key in keys {
                            let (px, _, pz) = unpack_pos(key);
                            if px >= x0 - 1 && px <= x0 + 16 && pz >= z0 - 1 && pz <= z0 + 16 {
                                delta_near[(pz - (z0 - 1)) as usize * 18 + (px - (x0 - 1)) as usize] = true;
                            }
                        }
                    }
                }
            }
        }
        for x in x0..x0 + 16 {
            for z in z0..z0 + 16 {
                let ci_delta = delta_top[(z - z0) as usize][(x - x0) as usize];
                if ci_delta >= 0 {
                    // Colonna toccata da delta: scan mirato dal delta piu' alto
                    // (o dalla superficie) verso il basso.
                    let h = self.height_at(x, z);
                    let mut start = if h < WATER_LEVEL { WATER_LEVEL } else { h };
                    if ci_delta > start {
                        start = ci_delta;
                    }
                    let mut found = None;
                    for y in (1..=start.min(319)).rev() {
                        if self.effective_block(x, y, z) != self.air() {
                            found = Some(y);
                            break;
                        }
                    }
                    if let Some(y) = found {
                        self.register_lookahead_below(x, y, z, now_ms);
                    }
                    continue;
                }
                // Colonna senza delta: superficine diretta.
                let h = self.height_at(x, z);
                let surface;
                let mut tree_surface = false;
                if h < WATER_LEVEL {
                    surface = WATER_LEVEL;
                } else {
                    surface = h;
                    if h >= 64 && !trees.is_empty() {
                        let lx = (x - (x0 - 1)) as usize;
                        let lz = (z - (z0 - 1)) as usize;
                        let h_col = h;
                        for ty in (h_col + 1..=79).rev() {
                            if ty >= 60
                                && tree_buf[((ty - 60) as usize * 18 + lz) * 18 + lx] != 0
                            {
                                tree_surface = true;
                                break;
                            }
                        }
                        if tree_surface {
                            // Superficie in cima all'albero: percorso esatto.
                            if let Some(ty) = (h_col + 1..=79)
                                .rev()
                                .find(|&ty| {
                                    ty >= 60
                                        && tree_buf[((ty - 60) as usize * 18 + lz) * 18 + lx] != 0
                                })
                            {
                                self.register_lookahead_below(x, ty, z, now_ms);
                            }
                        }
                    }
                }
                if tree_surface {
                    continue;
                }
                // Colonna senza alberi in superficie: il blocco sotto (surface-1)
                // e' sempre solido e mai esposto (pendenza max 1 blocco, grotte
                // solo da h-8, acqua sopra il fondo) salvo delta nelle colonne
                // adiacenti, che forzano il percorso esatto.
                let lx = (x - (x0 - 1)) as usize;
                let lz = (z - (z0 - 1)) as usize;
                let neighbor_delta = has_any_delta
                    && (delta_near[lz * 18 + lx - 1]
                        || delta_near[lz * 18 + lx + 1]
                        || delta_near[(lz - 1) * 18 + lx]
                        || delta_near[(lz + 1) * 18 + lx]);
                if neighbor_delta {
                    self.register_lookahead_below(x, surface, z, now_ms);
                } else {
                    let key = pack_pos(x, surface - 1, z);
                    self.lookahead_record(key, now_ms);
                }
            }
        }
    }

    #[inline]
    fn lookahead_alive_key(&self, key: u64, now_ms: u64) -> bool {
        match self.lookahead.get(&key) {
            Some(&loaded_at) => now_ms.saturating_sub(loaded_at) < self.lookahead_ttl_ms,
            None => false,
        }
    }

    /// Blocco da inviare davvero al client: reale se esposto, oppure lookahead
    /// non scaduto; altrimenti aria (il mondo sotto la superficie non viene inviato).
    pub fn visible_block(&self, x: i32, y: i32, z: i32, now_ms: u64) -> BlockId {
        let b = self.effective_block(x, y, z);
        if b == self.air() {
            return AIR;
        }
        if self.is_exposed(x, y, z) {
            return b;
        }
        if self.lookahead_alive_key(pack_pos(x, y, z), now_ms) {
            return b;
        }
        AIR
    }

    /// Scava `pos`: registra il delta permanente, promuove i vicini appena esposti
    /// e precarica un nuovo lookahead sotto ciascuno di essi (partenza del timer).
    /// Ritorna gli aggiornamenti (posizione, blocco) che l'host deve inviare ai client.
    pub fn dig(&mut self, x: i32, y: i32, z: i32, now_ms: u64) -> Vec<(Pos, BlockId)> {
        let air = self.air();
        self.insert_delta(pack_pos(x, y, z), air);
        self.lookahead.remove(&pack_pos(x, y, z));
        let mut updates = vec![((x, y, z), self.air())];
        const DIRS: [Pos; 6] = [
            (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1),
        ];
        for (dx, dy, dz) in DIRS {
            let (nx, ny, nz) = (x + dx, y + dy, z + dz);
            let b = self.effective_block(nx, ny, nz);
            if b != self.air() && self.is_exposed_cheap(nx, ny, nz) {
                updates.push(((nx, ny, nz), b));
                // Anche lo strato sotto il nuovo esposto va inviato subito:
                // è il lookahead precaricato (design: scavando si vedono
                // subito due strati sotto il buco), con timer da `now_ms`.
                if self.register_lookahead_below(nx, ny, nz, now_ms) {
                    let below = (nx, ny - 1, nz);
                    let bb = self.effective_block(below.0, below.1, below.2);
                    updates.push((below, bb));
                }
            }
        }
        updates
    }

    /// Piazza un blocco: delta permanente, mai soggetto a scadenza.
    pub fn place(&mut self, x: i32, y: i32, z: i32, block: BlockId) {
        self.insert_delta(pack_pos(x, y, z), block);
        self.lookahead.remove(&pack_pos(x, y, z));
    }

    /// Processa al massimo `limit` voci scadute (o promosse perche' esposte):
    /// ritorna le posizioni che tornano aria. Le voci oltre il limite restano
    /// in heap per i tick successivi: niente aggiornamenti persi.
    pub fn expire_batch(&mut self, now_ms: u64, limit: usize) -> Vec<Pos> {
        let mut expired = Vec::new();
        let ttl = self.lookahead_ttl_ms;
        let mut processed = 0usize;
        while processed < limit {
            let Some(&Reverse((loaded_at, key))) = self.lookahead_expiry.peek() else {
                break;
            };
            if now_ms.saturating_sub(loaded_at) < ttl {
                break;
            }
            self.lookahead_expiry.pop();
            processed += 1;
            // Voce stantia: il lookahead e' stato rimosso o ricaricato dopo.
            if self.lookahead.get(&key) != Some(&loaded_at) {
                continue;
            }
            self.lookahead.remove(&key);
            let (x, y, z) = unpack_pos(key);
            if !self.is_exposed_cheap(x, y, z) {
                expired.push((x, y, z));
            }
        }
        // Compatta il heap se accumula troppe voci stantie (rimozioni/piazzamenti).
        if self.lookahead_expiry.len() > self.lookahead.len().saturating_mul(4) + 4096 {
            self.lookahead_expiry.clear();
            for (&key, &loaded_at) in &self.lookahead {
                self.lookahead_expiry.push(Reverse((loaded_at, key)));
            }
        }
        expired
    }

    /// Fa scadere tutti i lookahead con TTL superato (se diventati esposti nel
    /// frattempo, vengono promossi e non contati come scaduti). Ritorna le
    /// posizioni tornate aria: l'host deve mandare un BlockUpdate(aria).
    pub fn expire_updates(&mut self, now_ms: u64) -> Vec<Pos> {
        self.expire_batch(now_ms, usize::MAX)
    }

    /// Come `expire_updates`, ma conta soltanto (compat/sim).
    pub fn expire(&mut self, now_ms: u64) -> usize {
        self.expire_updates(now_ms).len()
    }

    /// Salva i delta in formato binario (M3):
    /// magic `PHD1` + u32 LE count + record da 14 byte
    /// (i32 LE x, y, z + u16 LE blocco, già nello spazio id dell'host).
    /// Scrittura atomica via file temporaneo + rename.
    pub fn save_deltas(&self, path: &Path) -> std::io::Result<()> {
        use std::io::Write;
        let mut items: Vec<(Pos, BlockId)> = self
            .deltas
            .iter()
            .map(|(&k, &b)| (unpack_pos(k), b))
            .collect();
        items.sort_unstable_by_key(|(p, _)| *p);
        let mut buf = Vec::with_capacity(8 + items.len() * 14);
        buf.extend_from_slice(b"PHD1");
        buf.extend_from_slice(&(items.len() as u32).to_le_bytes());
        for ((x, y, z), id) in items {
            buf.extend_from_slice(&x.to_le_bytes());
            buf.extend_from_slice(&y.to_le_bytes());
            buf.extend_from_slice(&z.to_le_bytes());
            buf.extend_from_slice(&id.to_le_bytes());
        }
        let tmp = path.with_extension("tmp");
        {
            let mut f = std::fs::File::create(&tmp)?;
            f.write_all(&buf)?;
            f.sync_all()?;
        }
        std::fs::rename(&tmp, path)
    }

    /// Ricarica i delta salvati: alla rigenerazione da seed vengono riapplicati.
    /// File assente = mondo vergine (0 delta), non un errore.
    pub fn load_deltas(&mut self, path: &Path) -> std::io::Result<usize> {
        let data = match std::fs::read(path) {
            Ok(d) => d,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(0),
            Err(e) => return Err(e),
        };
        let invalid = || std::io::Error::new(std::io::ErrorKind::InvalidData, "phantom.bin");
        if data.len() < 8 || &data[0..4] != b"PHD1" {
            return Err(invalid());
        }
        let count = u32::from_le_bytes([data[4], data[5], data[6], data[7]]) as usize;
        if data.len() < 8 + count * 14 {
            return Err(invalid());
        }
        let mut n = 0;
        for i in 0..count {
            let o = 8 + i * 14;
            let rd = |off: usize| i32::from_le_bytes([data[off], data[off + 1], data[off + 2], data[off + 3]]);
            let (x, y, z) = (rd(o), rd(o + 4), rd(o + 8));
            let id = u16::from_le_bytes([data[o + 12], data[o + 13]]);
            self.insert_delta(pack_pos(x, y, z), id);
            n += 1;
        }
        Ok(n)
    }
}

// ---------------------------------------------------------------------------
// FFI per l'host C (bareiron). Tutti i puntatori null sono gestiti senza panic.
// ---------------------------------------------------------------------------

#[no_mangle]
pub extern "C" fn phantom_new(seed: u64) -> *mut PhantomWorld {
    Box::into_raw(Box::new(PhantomWorld::new(seed)))
}

#[no_mangle]
pub unsafe extern "C" fn phantom_free(world: *mut PhantomWorld) {
    if !world.is_null() {
        drop(Box::from_raw(world));
    }
}

#[no_mangle]
pub unsafe extern "C" fn phantom_load_chunk(world: *mut PhantomWorld, cx: i32, cz: i32, now_ms: u64) {
    if let Some(w) = world.as_mut() {
        w.load_chunk(cx, cz, now_ms);
    }
}

#[no_mangle]
pub unsafe extern "C" fn phantom_get_block(
    world: *const PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
    now_ms: u64,
) -> BlockId {
    match world.as_ref() {
        Some(w) => w.visible_block(x, y, z, now_ms),
        None => AIR,
    }
}

/// Riempie una sezione 16x16x16 (cy = Y in blocchi) con i blocchi visibili
/// per il client in ordine naturale out[(dy<<8)|(dz<<4)|dx] (id host).
/// Una sola chiamata FFI per sezione: sostituisce 4096 phantom_get_block.
#[no_mangle]
pub unsafe extern "C" fn phantom_fill_section(
    world: *const PhantomWorld,
    cx: i32,
    cy: i32,
    cz: i32,
    now_ms: u64,
    out: *mut BlockId,
) -> i32 {
    let Some(w) = world.as_ref() else { return 0 };
    if out.is_null() {
        return 0;
    }
    for dy in 0..16 {
        for dz in 0..16 {
            for dx in 0..16 {
                *out.add(((dy << 8) | (dz << 4) | dx) as usize) =
                    w.visible_block(cx + dx, cy + dy, cz + dz, now_ms);
            }
        }
    }
    1
}

/// Riempie un intero chunk (20 sezioni, out[i*4096 + ((dy<<8)|(dz<<4)|dx)],
/// id host) con i blocchi visibili. Versione veloce del fill a sezioni:
/// - altezza e bioma per colonna calcolati UNA volta (324 colonne con bordo);
/// - buffer locale 18x18x81 dei blocchi skeleton (host id), con i delta
///   sovrapposti: l'esposizione e' un confronto con i 6 vicini nel buffer,
///   niente chiamate per-blocco a height_at/effective_block;
/// - alberi candidati raccolti una volta per le celle 6x6 che toccano il chunk.
/// - blocchi nascosti (non esposti ne' in lookahead) restano aria.
unsafe fn fill_chunk_core<F: FnMut(usize, BlockId)>(
    w: &PhantomWorld,
    cx: i32,
    cz: i32,
    now_ms: u64,
    mut emit: F,
) -> i32 {
    const LX: usize = 18; // colonne con bordo ±1 in x e z
    const LY: usize = 81; // y 0..=80 (oltre: aria, salvo delta sovrapposti sotto)
    const YMAX: usize = 80;
    // Sentinella per la pietra "grezza": minerale/ghiaia/pietra esatti vengono
    // risolti solo per i blocchi visibili, non per tutto il sottosuolo.
    const STONE_PENDING: BlockId = 0xFFFF;
    let air = w.air();
    let x0 = cx * 16;
    let z0 = cz * 16;

    // Altezza e bioma di ogni colonna (con bordo), calcolati una sola volta.
    let mut heights = [0i32; LX * LX];
    let mut deserts = [false; LX * LX];
    let mut snowies = [false; LX * LX];
    for lx in 0..LX {
        for lz in 0..LX {
            let x = x0 + lx as i32 - 1;
            let z = z0 + lz as i32 - 1;
            let h = w.height_at(x, z);
            let d = w.is_desert(x, z);
            let ci = lz * LX + lx;
            heights[ci] = h;
            deserts[ci] = d;
            snowies[ci] = !d && w.value2d(x, z, 48, 0x534E_5759_504C_4149) > 0.62;
        }
    }

    // Alberi candidati + buffer alberi (strati y 60..79): lookup O(1) per cella.
    let trees = w.chunk_trees(x0, z0);
    let mut tree_buf = [0u16; 20 * LX * LX];
    if !trees.is_empty() {
        w.build_tree_buf(&trees, x0, z0, &mut tree_buf);
    }

    // Lattice di grotta e ghiaia del chunk (con bordo) + proiezioni per colonna
    // e per quota: niente div/rem/smoothstep per ogni blocco di pietra.
    let cave = CaveLattice::new(w.seed, x0 - 1, x0 + 16, z0 - 1, z0 + 16, YMAX as i32);
    let gravel = GravelLattice::new(w.seed, x0 - 1, x0 + 16, z0 - 1, z0 + 16, YMAX as i32);
    let mut cgx = [0usize; LX];
    let mut csx = [0f64; LX];
    let mut cgz = [0usize; LX];
    let mut csz = [0f64; LX];
    for i in 0..LX {
        let (g, s) = cave.proj_x(x0 + i as i32 - 1);
        cgx[i] = g;
        csx[i] = s;
        let (g2, s2) = cave.proj_z(z0 + i as i32 - 1);
        cgz[i] = g2;
        csz[i] = s2;
    }
    let mut cgy = [0usize; LY];
    let mut csy = [0f64; LY];
    for y in 0..LY {
        let (g, s) = cave.proj_y(y as i32);
        cgy[y] = g;
        csy[y] = s;
    }
    let mut ggx = [0usize; LX];
    let mut ggz = [0usize; LX];
    for i in 0..LX {
        ggx[i] = gravel.proj_x(x0 + i as i32 - 1);
        ggz[i] = gravel.proj_z(z0 + i as i32 - 1);
    }
    let mut ggy = [0usize; LY];
    for y in 0..LY {
        ggy[y] = gravel.proj_y(y as i32);
    }

    let pal = &w.palette;
    let pal_air = pal[AIR as usize];
    let pal_water = pal[WATER as usize];
    let pal_bedrock = pal[BEDROCK as usize];
    let pal_sand = pal[SAND as usize];
    let pal_sandstone = pal[SANDSTONE as usize];
    let pal_grass = pal[GRASS as usize];
    let pal_snowy = pal[SNOWY_GRASS as usize];
    let pal_dirt = pal[DIRT as usize];

    // Buffer dei blocchi (ordine host; STONE_PENDING = pietra da risolvere).
    // Sopra la superficie (senza alberi) resta pal_air gia' inizializzato.
    // Per la colonna, i 4 valori x-interpolati della cella di grotta (6 strati)
    // si calcolano una volta sola e si riusano per i 6 y della cella.
    let mut buf: Vec<BlockId> = vec![pal_air; LX * LX * LY];
    for lx in 0..LX {
        let sx = csx[lx];
        let gx_c = cgx[lx];
        for lz in 0..LX {
            let sz_c = csz[lz];
            let gz_c = cgz[lz];
            let ci = lz * LX + lx;
            let h = heights[ci];
            let desert = deserts[ci];
            let snowy = snowies[ci];
            let mut max_y = if h < WATER_LEVEL { WATER_LEVEL } else { h };
            if !trees.is_empty() {
                for ty in ((max_y + 1).max(60)..=79).rev() {
                    if tree_buf[((ty - 60) as usize * LX + lz) * LX + lx] != 0 {
                        max_y = ty;
                        break;
                    }
                }
            }
            if max_y > YMAX as i32 {
                max_y = YMAX as i32;
            }
            let mut cur_gy = usize::MAX;
            let (mut x00, mut x10, mut x01, mut x11) = (0.0f64, 0.0f64, 0.0f64, 0.0f64);
            for y in 0..=(max_y as usize) {
                let yi = y as i32;
                let idx = (y * LX + lz) * LX + lx;
                if yi > h {
                    if yi <= WATER_LEVEL {
                        buf[idx] = pal_water;
                        continue;
                    }
                    // Alberi: solo sopra la superficie della colonna (y 66..=79).
                    if !trees.is_empty() && yi >= 66 && yi <= 79 {
                        let tb = tree_buf[((yi - 60) as usize * LX + lz) * LX + lx];
                        if tb != 0 {
                            buf[idx] = pal[(tb - 1) as usize];
                        }
                    }
                    continue;
                }
                let base = if yi <= 0 {
                    BEDROCK
                } else if desert {
                    if yi > h - 3 {
                        SAND
                    } else if yi > h - 6 {
                        SANDSTONE
                    } else {
                        STONE
                    }
                } else if h <= 64 {
                    if yi > h - 3 {
                        SAND
                    } else if yi >= h - 5 {
                        SANDSTONE
                    } else {
                        STONE
                    }
                } else if yi == h {
                    if snowy {
                        SNOWY_GRASS
                    } else {
                        GRASS
                    }
                } else if yi > h - 4 {
                    DIRT
                } else {
                    STONE
                };
                buf[idx] = match base {
                    BEDROCK => pal_bedrock,
                    SAND => pal_sand,
                    SANDSTONE => pal_sandstone,
                    GRASS => pal_grass,
                    SNOWY_GRASS => pal_snowy,
                    DIRT => pal_dirt,
                    _ => {
                        // Pietra: grotta? (solo y 2..=h-8); il resto e' pending.
                        if yi >= 2 && yi <= h - 8 {
                            let gy = cgy[y];
                            if gy != cur_gy {
                                cur_gy = gy;
                                let p = cave.planes(gx_c, gy, gz_c, sx);
                                x00 = p.0;
                                x10 = p.1;
                                x01 = p.2;
                                x11 = p.3;
                            }
                            let sy = csy[y];
                            let y0 = x00 + (x10 - x00) * sy;
                            let y1 = x01 + (x11 - x01) * sy;
                            let n = y0 + (y1 - y0) * sz_c;
                            if (n - 0.5).abs() < 0.045 {
                                pal_air
                            } else {
                                STONE_PENDING
                            }
                        } else {
                            STONE_PENDING
                        }
                    }
                };
            }
        }
    }
    // Sovrappone i delta (gia' host) dentro il buffer: solo i chunk vicini
    // (indice per chunk), non l'intera mappa dei delta.
    for dcx in (cx - 1)..=(cx + 1) {
        for dcz in (cz - 1)..=(cz + 1) {
            let Some(keys) = w.delta_chunks.get(&pack_chunk(dcx, dcz)) else {
                continue;
            };
            for &key in keys {
                let (px, py, pz) = unpack_pos(key);
                if py < 0 || py as usize > YMAX {
                    continue;
                }
                if px < x0 - 1 || px > x0 + 16 || pz < z0 - 1 || pz > z0 + 16 {
                    continue;
                }
                let lx = (px - (x0 - 1)) as usize;
                let lz = (pz - (z0 - 1)) as usize;
                buf[(py as usize * LX + lz) * LX + lx] = w.deltas[&key];
            }
        }
    }

    // Output: visibile se esposto (6 vicini, letto dal buffer) o lookahead vivo.
    // I lookahead del chunk (indice per chunk, al piu' poche centinaia di voci)
    // diventano un bitset 81x16x16: niente hash lookup per ogni blocco nascosto.
    let layer = LX * LX;
    let mut look_bits = [0u64; (81 * 256) / 64];
    if let Some(keys) = w.look_chunks.get(&pack_chunk(cx, cz)) {
        for &key in keys {
            if let Some(&loaded_at) = w.lookahead.get(&key) {
                if now_ms.saturating_sub(loaded_at) < w.lookahead_ttl_ms {
                    let (kx, ky, kz) = unpack_pos(key);
                    let dx = kx - x0;
                    let dz = kz - z0;
                    if dx >= 0 && dx < 16 && dz >= 0 && dz < 16 && ky >= 0 && ky <= YMAX as i32 {
                        let bit = ((ky as usize) << 8) | ((dz as usize) << 4) | (dx as usize);
                        look_bits[bit >> 6] |= 1u64 << (bit & 63);
                    }
                }
            }
        }
    }
    let pal_stone = pal[STONE as usize];
    let pal_gravel = pal[GRAVEL as usize];
    let ore_pal = [
        pal[COAL_ORE as usize],
        pal[IRON_ORE as usize],
        pal[GOLD_ORE as usize],
        pal[REDSTONE_ORE as usize],
        pal[DIAMOND_ORE as usize],
        pal[COPPER_ORE as usize],
    ];
    for i in 0..20usize {
        let cy = (i * 16) as usize;
        if cy > YMAX {
            continue; // tutte le sezioni sopra y=80 restano aria
        }
        for dy in 0..16usize {
            let y = cy + dy;
            if y > YMAX {
                break;
            }
            for dz in 0..16usize {
                for dx in 0..16usize {
                    let lx = dx + 1;
                    let lz = dz + 1;
                    let idx = (y * LX + lz) * LX + lx;
                    let b = buf[idx];
                    if b == air {
                        continue;
                    }
                    let mut exposed = buf[idx - 1] == air
                        || buf[idx + 1] == air
                        || buf[idx - LX] == air
                        || buf[idx + LX] == air;
                    if y > 0 {
                        exposed = exposed || buf[idx - layer] == air;
                    }
                    if y < YMAX {
                        exposed = exposed || buf[idx + layer] == air;
                    } else {
                        // Sopra il buffer: aria, salvo un delta piazzato a y=81.
                        let above_air = match w.deltas.get(&pack_pos(x0 + dx as i32, 81, z0 + dz as i32)) {
                            Some(&nb) => nb == air,
                            None => true,
                        };
                        exposed = exposed || above_air;
                    }
                    let mut visible = exposed;
                    if !visible {
                        let bit = (y << 8) | (dz << 4) | dx;
                        visible = (look_bits[bit >> 6] >> (bit & 63)) & 1 != 0;
                    }
                    if visible {
                        // Minerale/ghiaia/pietra esatti solo per i blocchi visibili.
                        let out_b = if b == STONE_PENDING {
                            let x = x0 + dx as i32;
                            let z = z0 + dz as i32;
                            let yi = y as i32;
                            let h = heights[lz * LX + lx];
                            if let Some(ore) = w.ore_at(x, yi, z, h) {
                                ore_pal[(ore - COAL_ORE) as usize]
                            } else if gravel.at_proj(ggx[lx], ggy[y], ggz[lz]) {
                                pal_gravel
                            } else {
                                pal_stone
                            }
                        } else {
                            b
                        };
                        emit(i * 4096 + ((dy << 8) | (dz << 4) | dx), out_b);
                    }
                }
            }
        }
    }

    // Delta fuori buffer (y >= 81 o y < 0): percorso generico per le poche
    // posizioni, sempre via indice per chunk.
    for dcx in (cx - 1)..=(cx + 1) {
        for dcz in (cz - 1)..=(cz + 1) {
            let Some(keys) = w.delta_chunks.get(&pack_chunk(dcx, dcz)) else {
                continue;
            };
            for &key in keys {
                let (px, py, pz) = unpack_pos(key);
                if py >= 0 && py as usize <= YMAX {
                    continue;
                }
                if px < x0 || px >= x0 + 16 || pz < z0 || pz >= z0 + 16 {
                    continue;
                }
                if py < 0 || py > 319 {
                    continue;
                }
                let sec = (py / 16) as usize;
                if sec >= 20 {
                    continue;
                }
                let ly = (py % 16) as usize;
                let dxl = (px - x0) as usize;
                let dzl = (pz - z0) as usize;
                emit(
                    sec * 4096 + ((ly << 8) | (dzl << 4) | dxl),
                    w.visible_block(px, py, pz, now_ms),
                );
            }
        }
    }
    1
}

/// Riempie un intero chunk con i blocchi visibili in id host naturali
/// (test e compatibilita').
#[no_mangle]
pub unsafe extern "C" fn phantom_fill_chunk(
    world: *const PhantomWorld,
    cx: i32,
    cz: i32,
    now_ms: u64,
    out: *mut BlockId,
) -> i32 {
    let Some(w) = world.as_ref() else { return 0 };
    if out.is_null() {
        return 0;
    }
    let air = w.palette[0];
    for i in 0..(20 * 4096) {
        *out.add(i) = air;
    }
    fill_chunk_core(w, cx, cz, now_ms, |i, v| {
        *out.add(i) = v;
    })
}

/// Variante per il ponte C: scrive direttamente 20x4096 byte in ordine di rete
/// (gruppi di 8 invertiti), con le torce filtrate in aria. Evita in C il buffer
/// u16 da 164 KB, la conversione u16->u8 e l'inversione per ogni chunk.
#[no_mangle]
pub unsafe extern "C" fn phantom_fill_chunk_net_u8(
    world: *const PhantomWorld,
    cx: i32,
    cz: i32,
    now_ms: u64,
    torch_id: u16,
    out: *mut u8,
) -> i32 {
    let Some(w) = world.as_ref() else { return 0 };
    if out.is_null() {
        return 0;
    }
    let air = w.air();
    std::ptr::write_bytes(out, air as u8, 20 * 4096);
    fill_chunk_core(w, cx, cz, now_ms, |i, v| {
        let net = (i & !7usize) | (7 - (i & 7));
        let b = if v == torch_id { air } else { v };
        *out.add(net) = b as u8;
    })
}

#[no_mangle]
pub unsafe extern "C" fn phantom_dig(
    world: *mut PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
    now_ms: u64,
) -> i32 {
    match world.as_mut() {
        Some(w) => w.dig(x, y, z, now_ms).len() as i32,
        None => 0,
    }
}

#[no_mangle]
pub unsafe extern "C" fn phantom_set_block(
    world: *mut PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
    block: BlockId,
    _now_ms: u64,
) {
    if let Some(w) = world.as_mut() {
        w.place(x, y, z, block);
    }
}

/// Scadenza lookahead a lotti: processa al massimo `cap` voci scadute per
/// chiamata e scrive fino a `cap` terne in `out_xyz`. Ritorna il numero di
/// posizioni tornate aria scritte (il resto resta per le chiamate successive).
#[no_mangle]
pub unsafe extern "C" fn phantom_expire_batch(
    world: *mut PhantomWorld,
    now_ms: u64,
    out_xyz: *mut i32,
    cap: i32,
) -> i32 {
    let Some(w) = world.as_mut() else { return 0 };
    if cap <= 0 {
        return 0;
    }
    let expired = w.expire_batch(now_ms, cap as usize);
    let n = expired.len();
    if !out_xyz.is_null() {
        for (i, (ex, ey, ez)) in expired.iter().enumerate() {
            *out_xyz.add(i * 3) = *ex;
            *out_xyz.add(i * 3 + 1) = *ey;
            *out_xyz.add(i * 3 + 2) = *ez;
        }
    }
    n as i32
}

#[no_mangle]
pub unsafe extern "C" fn phantom_expire(world: *mut PhantomWorld, now_ms: u64) -> u32 {
    match world.as_mut() {
        Some(w) => w.expire(now_ms) as u32,
        None => 0,
    }
}

/// Crea il mondo con palette host a 18 voci: [aria, erba, terra, pietra,
/// bedrock, ghiaia, acqua, sabbia, arenaria, carbone, ferro, oro, redstone,
/// diamante, rame, erba innevata, tronco quercia, foglie quercia].
#[no_mangle]
pub extern "C" fn phantom_new_pal(
    seed: u64,
    p_air: BlockId,
    p_grass: BlockId,
    p_dirt: BlockId,
    p_stone: BlockId,
    p_bedrock: BlockId,
    p_gravel: BlockId,
    p_water: BlockId,
    p_sand: BlockId,
    p_sandstone: BlockId,
    p_coal_ore: BlockId,
    p_iron_ore: BlockId,
    p_gold_ore: BlockId,
    p_redstone_ore: BlockId,
    p_diamond_ore: BlockId,
    p_copper_ore: BlockId,
    p_snowy_grass: BlockId,
    p_oak_log: BlockId,
    p_oak_leaves: BlockId,
) -> *mut PhantomWorld {
    Box::into_raw(Box::new(PhantomWorld::with_palette(
        seed,
        [
            p_air,
            p_grass,
            p_dirt,
            p_stone,
            p_bedrock,
            p_gravel,
            p_water,
            p_sand,
            p_sandstone,
            p_coal_ore,
            p_iron_ore,
            p_gold_ore,
            p_redstone_ore,
            p_diamond_ore,
            p_copper_ore,
            p_snowy_grass,
            p_oak_log,
            p_oak_leaves,
        ],
    )))
}

/// Id dell'aria nello spazio host (per i BlockUpdate di scadenza).
#[no_mangle]
pub unsafe extern "C" fn phantom_air_id(world: *const PhantomWorld) -> BlockId {
    match world.as_ref() {
        Some(w) => w.air(),
        None => AIR,
    }
}

/// Realtà del mondo (delta inclusi), senza filtro visibilità: per fisica/collisioni.
#[no_mangle]
pub unsafe extern "C" fn phantom_get_effective(
    world: *const PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
) -> BlockId {
    match world.as_ref() {
        Some(w) => w.effective_block(x, y, z),
        None => AIR,
    }
}

/// Terreno rigenerato dal seed, senza delta: per il confronto "blocco base" in C.
#[no_mangle]
pub unsafe extern "C" fn phantom_terrain(
    world: *const PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
) -> BlockId {
    match world.as_ref() {
        Some(w) => w.terrain_block(x, y, z),
        None => AIR,
    }
}

/// Scavo con lista update: scrive fino a `cap` terne (x,y,z) in `out_xyz`
/// (3*i32 consecutivi) e blocchi in `out_blocks`; ritorna il numero totale di update.
#[no_mangle]
pub unsafe extern "C" fn phantom_dig_updates(
    world: *mut PhantomWorld,
    x: i32,
    y: i32,
    z: i32,
    now_ms: u64,
    out_xyz: *mut i32,
    out_blocks: *mut BlockId,
    cap: i32,
) -> i32 {
    let Some(w) = world.as_mut() else { return 0 };
    let updates = w.dig(x, y, z, now_ms);
    let n = updates.len() as i32;
    if !out_xyz.is_null() && !out_blocks.is_null() && cap > 0 {
        let take = (n.min(cap)) as usize;
        for (i, ((ux, uy, uz), b)) in updates.iter().take(take).enumerate() {
            *out_xyz.add(i * 3) = *ux;
            *out_xyz.add(i * 3 + 1) = *uy;
            *out_xyz.add(i * 3 + 2) = *uz;
            *out_blocks.add(i) = *b;
        }
    }
    n
}

/// Scadenza lookahead con posizioni: scrive fino a `cap` terne in `out_xyz`;
/// ritorna il numero totale di posizioni scadute (da rimandare come aria).
#[no_mangle]
pub unsafe extern "C" fn phantom_expire_updates(
    world: *mut PhantomWorld,
    now_ms: u64,
    out_xyz: *mut i32,
    cap: i32,
) -> i32 {
    let Some(w) = world.as_mut() else { return 0 };
    let expired = w.expire_updates(now_ms);
    let n = expired.len() as i32;
    if !out_xyz.is_null() && cap > 0 {
        for (i, (ex, ey, ez)) in expired.iter().take(cap as usize).enumerate() {
            *out_xyz.add(i * 3) = *ex;
            *out_xyz.add(i * 3 + 1) = *ey;
            *out_xyz.add(i * 3 + 2) = *ez;
        }
    }
    n
}

/// Conteggio delta permanenti (metriche M5).
#[no_mangle]
pub unsafe extern "C" fn phantom_delta_count(world: *const PhantomWorld) -> u32 {
    match world.as_ref() {
        Some(w) => w.delta_count() as u32,
        None => 0,
    }
}

/// Conteggio lookahead attivi (metriche M5).
#[no_mangle]
pub unsafe extern "C" fn phantom_lookahead_count(world: *const PhantomWorld) -> u32 {
    match world.as_ref() {
        Some(w) => w.lookahead_count() as u32,
        None => 0,
    }
}

/// Salva i delta su disco (formato binario PHD1). Ritorna il numero di delta
/// scritti, -1 in caso di errore (mondo nullo, path nullo o I/O fallita).
#[no_mangle]
pub unsafe extern "C" fn phantom_save_deltas(
    world: *const PhantomWorld,
    path: *const std::ffi::c_char,
) -> i32 {
    if world.is_null() || path.is_null() {
        return -1;
    }
    let Ok(path_str) = std::ffi::CStr::from_ptr(path).to_str() else {
        return -1;
    };
    match world.as_ref() {
        Some(w) => match w.save_deltas(Path::new(path_str)) {
            Ok(()) => w.delta_count() as i32,
            Err(_) => -1,
        },
        None => -1,
    }
}

/// Carica i delta da disco (M3). Ritorna quanti ne ha caricati (0 se il file
/// non esiste: mondo vergine), -1 in caso di errore o formato invalido.
#[no_mangle]
pub unsafe extern "C" fn phantom_load_deltas(
    world: *mut PhantomWorld,
    path: *const std::ffi::c_char,
) -> i32 {
    if world.is_null() || path.is_null() {
        return -1;
    }
    let Ok(path_str) = std::ffi::CStr::from_ptr(path).to_str() else {
        return -1;
    };
    match world.as_mut() {
        Some(w) => match w.load_deltas(Path::new(path_str)) {
            Ok(n) => n as i32,
            Err(_) => -1,
        },
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn phantom_varnum_encode(value: i64, out: *mut u8) -> u32 {
    if out.is_null() {
        return 0;
    }
    let mut buf = [0u8; 10];
    let n = varnum::encode(value, &mut buf);
    std::ptr::copy_nonoverlapping(buf.as_ptr(), out, n);
    n as u32
}

#[cfg(test)]
mod tests {
    use super::*;

    fn name(id: BlockId) -> &'static str {
        match id {
            AIR => "aria",
            GRASS => "erba",
            DIRT => "terra",
            STONE => "pietra",
            BEDROCK => "bedrock",
            GRAVEL => "ghiaia",
            _ => "?",
        }
    }

    #[test]
    fn superficie_visibile_profondo_nascosto() {
        let mut w = PhantomWorld::new(42);
        w.load_chunk(0, 0, 0);
        let (x, z) = (5, 5);
        let h = w.height_at(x, z);
        assert_eq!(w.visible_block(x, h, z, 0), GRASS);
        // Sotto la superficie c'è il lookahead precaricato dal caricamento chunk.
        assert_eq!(w.visible_block(x, h - 1, z, 0), DIRT);
        // Sotto i 3 strati di terra ma sopra la fascia grotte (che arriva a
        // h-8): pietra vera e mai esposta, quindi mai inviata, resta aria.
        // (A h-10 la sonda cadrebbe nella fascia grotte, dove una tasca
        // d'aria adiacente esporrebbe legittimamente la pietra.)
        assert_eq!(name(w.visible_block(x, h - 5, z, 0)), "aria");
        // A h-5 (sopra la fascia grotte, sotto i 3 strati di terra) la realtà
        // è pietra o una tasca di ghiaia, mai terra/erba.
        let deep = w.effective_block(x, h - 5, z);
        assert!(deep == STONE || deep == GRAVEL, "h-5 deve essere pietra/ghiaia, e' {deep}");
    }

    #[test]
    fn scavo_materializza_e_lookahead_scatena_timer() {
        let mut w = PhantomWorld::new(42);
        w.load_chunk(0, 0, 0);
        // Colonna di massima locale: i vicini non sono più bassi, così gli strati
        // sotto la superficie non sono esposti di lato e il lookahead può scadere.
        let mut col = (5, 5);
        'trova: for cx in 1..15 {
            for cz in 1..15 {
                let h = w.height_at(cx, cz);
                if [(1, 0), (-1, 0), (0, 1), (0, -1)]
                    .iter()
                    .all(|(dx, dz)| w.height_at(cx + dx, cz + dz) >= h)
                {
                    col = (cx, cz);
                    break 'trova;
                }
            }
        }
        let (x, z) = col;
        let h = w.height_at(x, z);

        // Rompe l'erba a t=1000: la terra sotto diventa esposta,
        // lo strato sotto di essa (ancora terra: la pietra inizia a h-4)
        // è il nuovo lookahead (timer da t=1000).
        let updates = w.dig(x, h, z, 1000);
        assert!(updates.len() >= 2);
        // L'host deve ricevere anche (x,h-2,z): lookahead sotto l'esposto,
        // altrimenti il client vedrebbe uno strato solo.
        assert!(updates.contains(&((x, h - 2, z), DIRT)));
        assert_eq!(w.visible_block(x, h - 1, z, 1000), DIRT);
        assert_eq!(w.visible_block(x, h - 2, z, 1000), DIRT);

        // Entro 30 s il lookahead è vivo; dopo 30 s torna aria, lo strato esposto resta.
        assert_eq!(w.visible_block(x, h - 2, z, 1000 + 29_999), DIRT);
        assert_eq!(w.visible_block(x, h - 2, z, 1000 + 30_000), AIR);
        assert_eq!(w.visible_block(x, h - 1, z, 1000 + 60_000), DIRT);

        let expired = w.expire(1000 + 60_000);
        assert!(expired >= 1, "il lookahead scaduto deve essere ripulito");
    }

    #[test]
    fn delta_persistenti_e_riapplicati_dopo_rigenerazione() {
        let mut w = PhantomWorld::new(7);
        w.load_chunk(0, 0, 0);
        let (x, z) = (3, 3);
        let h = w.height_at(x, z);
        w.dig(x, h, z, 0);
        w.place(x, h, z, STONE);

        let path = std::env::temp_dir().join("phantom-deltas-test.bin");
        w.save_deltas(&path).unwrap();

        // Mondo nuovo, stesso seed: rigenera da zero e riapplica i delta.
        let mut w2 = PhantomWorld::new(7);
        // Scavo + piazzamento sullo stesso blocco = un solo delta finale.
        assert_eq!(w2.load_deltas(&path).unwrap(), 1);
        assert_eq!(w2.effective_block(x, h, z), STONE);
        assert_eq!(w2.effective_block(x, h - 1, z), w.effective_block(x, h - 1, z));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn rientro_dopo_scavo_lookahead_sotto_nuova_superficie() {
        // Colonna di massima locale (come nel test scavo): niente esposizione
        // laterale che falsi la scadenza nell'ultimo assert.
        let probe = PhantomWorld::new(7);
        let mut col = (5, 5);
        'trova: for cx in 1..15 {
            for cz in 1..15 {
                let h = probe.height_at(cx, cz);
                if [(1, 0), (-1, 0), (0, 1), (0, -1)]
                    .iter()
                    .all(|(dx, dz)| probe.height_at(cx + dx, cz + dz) >= h)
                {
                    col = (cx, cz);
                    break 'trova;
                }
            }
        }
        let (x, z) = col;
        let h = probe.height_at(x, z);

        let mut w = PhantomWorld::new(7);
        w.load_chunk(0, 0, 0);
        w.dig(x, h, z, 0);
        let path = std::env::temp_dir().join("phantom-rientro-test.bin");
        w.save_deltas(&path).unwrap();

        // Rientro: mondo nuovo, delta ricaricati, chunk ricaricato.
        let mut w2 = PhantomWorld::new(7);
        assert_eq!(w2.load_deltas(&path).unwrap(), 1);
        let _ = std::fs::remove_file(&path);
        w2.load_chunk(0, 0, 5_000);
        assert_eq!(w2.effective_block(x, h, z), AIR, "lo scavo è un delta: resta");
        assert_eq!(w2.visible_block(x, h - 1, z, 5_000), DIRT, "nuova superficie esposta");
        assert_eq!(w2.visible_block(x, h - 2, z, 5_000), DIRT, "lookahead ricaricato sotto la nuova superficie");
        assert_eq!(w2.visible_block(x, h - 3, z, 5_000), AIR, "sotto il lookahead: aria");
        assert_eq!(w2.visible_block(x, h - 2, z, 5_000 + 30_000), AIR, "il lookahead ricaricato scade di nuovo dopo 30 s");
        assert_eq!(w2.visible_block(x, h - 1, z, 5_000 + 60_000), DIRT, "lo strato esposto non scade mai");
    }

    #[test]
    fn palette_default_ha_18_voci_identita() {
        let atteso = [
            AIR, GRASS, DIRT, STONE, BEDROCK, GRAVEL, WATER, SAND, SANDSTONE, COAL_ORE, IRON_ORE,
            GOLD_ORE, REDSTONE_ORE, DIAMOND_ORE, COPPER_ORE, SNOWY_GRASS, OAK_LOG, OAK_LEAVES,
        ];
        assert_eq!(atteso.len(), PALETTE_LEN);
        for (i, id) in atteso.iter().enumerate() {
            assert_eq!(*id, i as BlockId, "ordine del contratto palette alla voce {i}");
        }
        let w = PhantomWorld::new(42);
        assert_eq!(w.air(), AIR);
        // Una palette host arbitraria viene rimappata voce per voce.
        let mut p = [0u16; PALETTE_LEN];
        for (i, v) in p.iter_mut().enumerate() {
            *v = 1000 + i as u16;
        }
        let w2 = PhantomWorld::with_palette(42, p);
        assert_eq!(w.terrain_block(5, 0, 5), BEDROCK);
        assert_eq!(w2.terrain_block(5, 0, 5), 1000 + BEDROCK);
    }

    #[test]
    fn acqua_sotto_il_livello_del_mare() {
        let w = PhantomWorld::new(42);
        // Cerca una colonna con superficie sotto il livello del mare (bacino).
        let mut trovata = None;
        'cerca: for x in (-256..=256).step_by(8) {
            for z in (-256..=256).step_by(8) {
                if w.height_at(x, z) < WATER_LEVEL {
                    trovata = Some((x, z));
                    break 'cerca;
                }
            }
        }
        let (x, z) = trovata.expect("seed 42 deve avere almeno un bacino");
        let h = w.height_at(x, z);
        assert_eq!(w.terrain_block(x, h, z), SAND, "fondo del bacino: sabbia");
        assert_eq!(w.terrain_block(x, h + 1, z), WATER);
        assert_eq!(w.terrain_block(x, WATER_LEVEL, z), WATER);
        assert_eq!(w.terrain_block(x, WATER_LEVEL + 1, z), AIR);
        assert_eq!(w.terrain_block(x, 0, z), BEDROCK);
    }

    #[test]
    fn neve_e_deserto_coerenti() {
        let w = PhantomWorld::new(42);
        let mut quota = None;
        let mut deserto = None;
        'cerca: for x in (-256..=256).step_by(4) {
            for z in (-256..=256).step_by(4) {
                let h = w.height_at(x, z);
                if quota.is_none() && w.terrain_block(x, h, z) == SNOWY_GRASS {
                    quota = Some((x, z, h));
                }
                if deserto.is_none() && w.is_desert(x, z) && h >= 65 {
                    deserto = Some((x, z, h));
                }
                if quota.is_some() && deserto.is_some() {
                    break 'cerca;
                }
            }
        }
        let (x, z, h) = quota.expect("seed 42 deve avere una colonna h >= 72");
        assert_eq!(w.terrain_block(x, h, z), SNOWY_GRASS);
        assert_eq!(w.terrain_block(x, h - 1, z), DIRT);
        assert_eq!(w.terrain_block(x, h - 4, z), STONE);
        let (x, z, h) = deserto.expect("seed 42 deve avere una colonna di deserto");
        assert_eq!(w.terrain_block(x, h, z), SAND);
        assert_eq!(w.terrain_block(x, h - 2, z), SAND);
        assert_eq!(w.terrain_block(x, h - 3, z), SANDSTONE);
        assert_eq!(w.terrain_block(x, h - 5, z), SANDSTONE);
        assert_eq!(w.terrain_block(x, h - 6, z), STONE);
    }

    #[test]
    fn minerali_solo_in_pietra_e_fasce_rispettate() {
        let w = PhantomWorld::new(42);
        let mut visti = [0usize; 6]; // coal, iron, copper, gold, redstone, diamond
        for x in 0..24 {
            for z in 0..24 {
                let h = w.height_at(x, z);
                for y in 1..h - 6 {
                    let b = w.terrain_block(x, y, z);
                    match b {
                        COAL_ORE => {
                            assert!(y < h - 4);
                            visti[0] += 1;
                        }
                        IRON_ORE => {
                            assert!(y < 48);
                            visti[1] += 1;
                        }
                        COPPER_ORE => {
                            assert!(y < 52);
                            visti[2] += 1;
                        }
                        GOLD_ORE => {
                            assert!(y < 32);
                            visti[3] += 1;
                        }
                        REDSTONE_ORE => {
                            assert!(y < 24);
                            visti[4] += 1;
                        }
                        DIAMOND_ORE => {
                            assert!(y < 20);
                            visti[5] += 1;
                        }
                        STONE | GRAVEL | AIR => {}
                        altro => panic!("blocco inatteso nella pietra: {altro} a ({x},{y},{z})"),
                    }
                }
            }
        }
        assert!(visti[0] > 0 && visti[1] > 0 && visti[5] > 0, "minerali attesi: {visti:?}");
    }

    #[test]
    fn querce_in_pianura_tronco_e_chioma() {
        let w = PhantomWorld::new(42);
        let (mut tronchi, mut foglie) = (0, 0);
        for x in 0..64 {
            for z in 0..64 {
                let h = w.height_at(x, z);
                for y in h + 1..=82 {
                    match w.terrain_block(x, y, z) {
                        OAK_LOG => {
                            tronchi += 1;
                            assert!(y > h && y <= h + 7, "tronco fuori banda a ({x},{y},{z})");
                            let base = w.terrain_block(x, h, z);
                            assert!(base == GRASS || base == SNOWY_GRASS, "tronco solo su erba/neve: {base}");
                        }
                        OAK_LEAVES => {
                            foglie += 1;
                            assert!(y > h, "foglie mai su terreno solido ({x},{y},{z})");
                        }
                        _ => {}
                    }
                }
            }
        }
        assert!(tronchi > 0 && foglie > 0, "servono querce in pianura: {tronchi}/{foglie}");
    }

    #[test]
    fn fill_chunk_coerente_con_visible_block() {
        let mut w = PhantomWorld::new(42);
        let now = 1_000u64;
        w.load_chunk(0, 0, now);
        let h = w.height_at(2, 2);
        w.dig(2, h, 2, now);
        let h3 = w.height_at(7, 9);
        w.dig(7, h3, 9, now);
        let mut out = vec![0u16; 20 * 4096];
        unsafe {
            phantom_fill_chunk(&w as *const PhantomWorld, 0, 0, now + 100, out.as_mut_ptr());
        }
        // Confronto sezioni 0..4 (y 0..79, dentro il buffer veloce).
        let mut diff = 0;
        for i in 0..5usize {
            for dy in 0..16usize {
                for dz in 0..16usize {
                    for dx in 0..16usize {
                        let x = dx as i32;
                        let y = (i * 16 + dy) as i32;
                        let z = dz as i32;
                        let expect = w.visible_block(x, y, z, now + 100);
                        let got = out[i * 4096 + ((dy << 8) | (dz << 4) | dx)];
                        if got != expect {
                            diff += 1;
                            if diff <= 5 {
                                eprintln!("diff ({x},{y},{z}) got {got} expect {expect}");
                            }
                        }
                    }
                }
            }
        }
        assert_eq!(diff, 0, "fill_chunk diverso da visible_block");
        // Sezioni sopra y=80: tutte aria (nessun delta lassu').
        for i in 5..20usize {
            for j in 0..4096usize {
                assert_eq!(out[i * 4096 + j], AIR, "sezione {i} deve essere aria");
            }
        }
    }

    #[test]
    fn varnum_roundtrip() {
        for v in [0i64, 1, 127, 128, 25565, -1, i32::MIN as i64, i64::MAX] {
            let mut buf = [0u8; 10];
            let n = varnum::encode(v, &mut buf);
            let (decoded, used) = varnum::decode(&buf[..n]).unwrap();
            assert_eq!(decoded, v);
            assert_eq!(used, n);
        }
        assert_eq!(varnum::decode(&[0x80]), None);
    }
}

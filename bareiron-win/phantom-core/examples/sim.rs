//! Demo nativa del mondo fantasma: chunk caricato, scavo con lookahead,
//! scadenza del timer a 30 s. Orologio simulato (ms) per non attendere davvero.
use phantom_core::{PhantomWorld, AIR, BEDROCK, DIRT, GRASS, STONE};

fn label(id: u16) -> &'static str {
    match id {
        AIR => "aria   ",
        GRASS => "erba   ",
        DIRT => "terra  ",
        STONE => "pietra ",
        BEDROCK => "bedrock",
        _ => "?      ",
    }
}

fn stampa_colonna(w: &PhantomWorld, x: i32, z: i32, now_ms: u64, titolo: &str) {
    let h = w.height_at(x, z);
    println!("-- {titolo} (t={now_ms} ms) colonna x={x} z={z}, superficie Y={h}");
    for y in (h - 5..=h + 2).rev() {
        let vis = w.visible_block(x, y, z, now_ms);
        let reale = w.effective_block(x, y, z);
        println!("   Y={y:>3}  inviato: {}  (reale: {})", label(vis), label(reale));
    }
}

fn main() {
    let mut w = PhantomWorld::new(0xA103_DE6C);
    w.load_chunk(0, 0, 0);
    let (x, z) = (5, 5);
    let h = w.height_at(x, z);

    stampa_colonna(&w, x, z, 0, "chunk fantasma appena caricato");

    // Il player rompe l'erba a t=1s: terra esposta + pietra lookahead.
    let updates = w.dig(x, h, z, 1_000);
    println!("\nscavo erba a t=1000 ms -> {} aggiornamenti materializzati", updates.len());
    stampa_colonna(&w, x, z, 1_000, "dopo lo scavo");

    // Nessuno scava ancora: a t=31s+ il lookahead torna aria, lo strato esposto resta.
    let scaduti = w.expire(32_000);
    println!("\na t=32000 ms: {scaduti} lookahead scaduti e tornati aria");
    stampa_colonna(&w, x, z, 32_000, "lookahead scaduto, nessun buco visibile");

    println!(
        "\nstato: {} delta permanenti, {} lookahead attivi in RAM",
        w.delta_count(),
        w.lookahead_count()
    );
}

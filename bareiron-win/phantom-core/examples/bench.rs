// Micro-benchmark phantom-core: load_chunk (lookahead) e fill_chunk (20 sezioni).
// Uso: cargo run --release --example bench
use phantom_core::*;
use std::time::Instant;

fn main() {
    let mut w = PhantomWorld::new(0x6932B5DC);
    let now = 1_000u64;
    let mut out = vec![0u16; 20 * 4096];

    // 1) load_chunk su 65x65 chunk (come login view distance 32)
    let t = Instant::now();
    let mut chunks = 0;
    for cx in -32..=32 {
        for cz in -32..=32 {
            w.load_chunk(cx, cz, now);
            chunks += 1;
        }
    }
    let dt_load = t.elapsed();
    println!(
        "load_chunk x{}: {:.3} s ({:.1} us/chunk), lookahead={}",
        chunks,
        dt_load.as_secs_f64(),
        dt_load.as_secs_f64() * 1e6 / chunks as f64,
        w.lookahead_count()
    );

    // 2) fill_chunk su 65x65 chunk (stesso mondo, lookahead popolato)
    let t = Instant::now();
    for cx in -32..=32 {
        for cz in -32..=32 {
            unsafe {
                phantom_fill_chunk(&w as *const PhantomWorld, cx, cz, now, out.as_mut_ptr());
            }
        }
    }
    let dt_fill = t.elapsed();
    println!(
        "fill_chunk x{}: {:.3} s ({:.1} us/chunk) [con lookahead]",
        chunks,
        dt_fill.as_secs_f64(),
        dt_fill.as_secs_f64() * 1e6 / chunks as f64
    );

    // 2b) fill su mondo fresco (senza lookahead caricati)
    let w0 = PhantomWorld::new(0x6932B5DC);
    let t = Instant::now();
    for cx in -32..=32 {
        for cz in -32..=32 {
            unsafe {
                phantom_fill_chunk(&w0 as *const PhantomWorld, cx, cz, now, out.as_mut_ptr());
            }
        }
    }
    let dt_fill0 = t.elapsed();
    println!(
        "fill_chunk x{}: {:.3} s ({:.1} us/chunk) [senza lookahead]",
        chunks,
        dt_fill0.as_secs_f64(),
        dt_fill0.as_secs_f64() * 1e6 / chunks as f64
    );

    // 3) expire_updates a +30 s (tutte le voci scadono)
    let t = Instant::now();
    let mut expired = 0usize;
    for step in 0..=30 {
        let n = w.expire(now + step * 1000);
        expired += n;
    }
    let dt_exp = t.elapsed();
    println!(
        "expire_updates (30 tick): {:.3} s, expired={} rimasti={}",
        dt_exp.as_secs_f64(),
        expired,
        w.lookahead_count()
    );

    // 4) effective_block (fisica) su un campione
    let t = Instant::now();
    let mut acc = 0u32;
    for i in 0..200_000 {
        let x = (i % 1000) as i32 - 500;
        let z = ((i / 1000) % 200) as i32 - 100;
        let y = 60 + (i % 20) as i32;
        acc = acc.wrapping_add(unsafe { phantom_get_effective(&w as *const PhantomWorld, x, y, z) } as u32);
    }
    let dt_eff = t.elapsed();
    println!(
        "effective_block x200000: {:.3} s ({:.0} ns/call) acc={}",
        dt_eff.as_secs_f64(),
        dt_eff.as_secs_f64() * 1e9 / 200_000.0,
        acc
    );
}

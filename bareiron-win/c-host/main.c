/* Host C minimale (Windows): demo standalone del confine FFI con phantom-core.
 * Il server vero e' vendor/bareiron, che usa lo stesso core via phantom_bridge.c.
 *
 * Compilazione (con la staticlib generata da `cargo build --release`):
 *   MSVC (Developer Command Prompt x64; le ultime sono le librerie di sistema
 *   richieste da std Rust nella staticlib):
 *     cl /O2 /I..\phantom-core\include main.c ..\target\release\phantom_core.lib
 *        ws2_32.lib ntdll.lib userenv.lib advapi32.lib bcrypt.lib synchronization.lib
 *   MinGW64:
 *     gcc -O2 -I../phantom-core/include main.c -L../target/release -lphantom_core -o phantom-host.exe
 */
#include <stdio.h>
#include "../phantom-core/include/phantom_core.h"

static const char *label(uint16_t id) {
    switch (id) {
        case PHANTOM_AIR: return "aria   ";
        case PHANTOM_GRASS: return "erba   ";
        case PHANTOM_DIRT: return "terra  ";
        case PHANTOM_STONE: return "pietra ";
        case PHANTOM_BEDROCK: return "bedrock";
        default: return "?      ";
    }
}

static void print_column(PhantomWorld *w, int32_t x, int32_t z, uint64_t now_ms, const char *title) {
    printf("-- %s (t=%llu ms) x=%d z=%d\n", title, (unsigned long long)now_ms, x, z);
    /* altezza superficie sconosciuta all'host C in questa demo:
     * stampiamo una finestra fissa Y=70..58; i blocchi sopra la superficie sono aria. */
    for (int32_t y = 70; y >= 58; y--) {
        printf("   Y=%d  inviato: %s\n", y, label(phantom_get_block(w, x, y, z, now_ms)));
    }
}

int main(void) {
    PhantomWorld *w = phantom_new(0xA103DE6CULL);
    if (!w) return 1;
    phantom_load_chunk(w, 0, 0, 0);

    print_column(w, 5, 5, 0, "chunk fantasma caricato");

    /* Scavo: trova la superficie chiedendo i blocchi all'host come farebbe bareiron. */
    int32_t surf_y = -1;
    for (int32_t y = 80; y >= 50; y--) {
        if (phantom_get_block(w, 5, y, 5, 1000) != PHANTOM_AIR) { surf_y = y; break; }
    }
    int32_t materializzati = phantom_dig(w, 5, surf_y, 5, 1000);
    printf("\nscavo a Y=%d -> %d blocchi materializzati\n", surf_y, materializzati);
    print_column(w, 5, 5, 1000, "dopo lo scavo (lookahead attivo)");

    uint32_t scaduti = phantom_expire(w, 32000);
    printf("\na t=32000 ms: %u lookahead scaduti\n", scaduti);
    print_column(w, 5, 5, 32000, "lookahead tornato aria");

    uint8_t buf[10];
    uint32_t n = phantom_varnum_encode(25565, buf);
    printf("\nVarInt(25565) = %u byte:", n);
    for (uint32_t i = 0; i < n; i++) printf(" %02X", buf[i]);
    printf("\n");

    phantom_free(w);
    return 0;
}

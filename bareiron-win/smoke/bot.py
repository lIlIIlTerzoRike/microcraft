#!/usr/bin/env python3
"""Smoke test protocollo per bareiron-win (mondo fantasma, milestone M2).

Avvia dist/bareiron.exe in una directory temporanea (world.bin isolato),
fa login offline come un client vanilla 1.21.8 (protocollo 772), riceve i
chunk di spawn e verifica:
  1. FANTASMA: nel chunk di spawn ci sono solo superficie + 1 strato di
     lookahead; sotto (h-2, h-3, ...) il client vede aria, non pietra.
  2. SCAVO: rompe l'erba di superficie (Player Action action=2) e si aspetta
     BlockUpdate: aria sul blocco scavato, terra esposta sotto, e il
     lookahead h-2 materializzato subito.
  3. SCADENZA (default, disattivabile con --skip-expire): dopo ~30 s il
     lookahead h-2 torna aria con un BlockUpdate, lo strato esposto resta.
  4. RIENTRO (default, disattivabile con --skip-reconnect): riavvia il server
     nella stessa workdir e verifica che lo scavo sia ancora aria (delta
     persistiti in phantom.bin) con lookahead ricaricato sotto la superficie.

Uso: python smoke/bot.py [--exe PATH] [--skip-expire] [--skip-reconnect] [--port 25565]
Exit code 0 = verde, 1 = fallito (log server in coda all'output).
"""
import argparse
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time

# Indici palette bareiron (include/registries.h): i byte nei dati chunk
# sono indici in network_block_palette, non id globali.
B_AIR, B_GRASS, B_DIRT, B_STONE, B_BEDROCK = 0, 30, 31, 23, 37
B_SNOWY_GRASS = 13  # snowy_grass_block: superficie erbosa innevata

HOST = "127.0.0.1"


def varint(v: int) -> bytes:
    out = bytearray()
    v &= 0xFFFFFFFF
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def mstring(s: str) -> bytes:
    b = s.encode()
    return varint(len(b)) + b


class Reader:
    """Reader su bytes di un singolo pacchetto."""

    def __init__(self, data: bytes):
        self.d = data
        self.i = 0

    def take(self, n: int) -> bytes:
        r = self.d[self.i:self.i + n]
        if len(r) < n:
            raise EOFError("pacchetto troncato")
        self.i += n
        return r

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack(">H", self.take(2))[0]

    def i32(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack(">Q", self.take(8))[0]

    def varint(self) -> int:
        result = 0
        shift = 0
        while True:
            b = self.u8()
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        if result >= 1 << 31:
            result -= 1 << 32
        return result

    def string(self) -> str:
        n = self.varint()
        return self.take(n).decode("utf-8", "replace")

    def done(self) -> bool:
        return self.i == len(self.d)


class Conn:
    def __init__(self, sock: socket.socket):
        self.s = sock
        self.buf = bytearray()

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("connessione chiusa dal server")
            self.buf += chunk
        r = bytes(self.buf[:n])
        del self.buf[:n]
        return r

    def read_varint(self) -> int:
        result = 0
        shift = 0
        while True:
            b = self.read_exact(1)[0]
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        if result >= 1 << 31:
            result -= 1 << 32
        return result

    def read_packet(self):
        length = self.read_varint()
        payload = self.read_exact(length)
        r = Reader(payload)
        pid = r.varint()
        return pid, r

    def send_packet(self, pid: int, payload: bytes = b""):
        body = varint(pid) + payload
        self.s.sendall(varint(len(body)) + body)


def parse_chunk(r: Reader):
    """Decodifica un Chunk Data (0x27) esattamente come lo scrive
    sc_chunkDataAndUpdateLight. Ritorna (cx, cz, sections, palette).

    sections: lista di 32 voci; per le sezioni palette sono i 4096 byte
    dati (indici palette), per le single-valued e' il valore palette.
    """
    cx, cz = r.i32(), r.i32()
    hm_len = r.varint()
    r.take(hm_len)
    data_size = r.varint()
    start = r.i
    sections = []
    palette = None
    for _ in range(32):
        r.u16()  # block count (non verificato: bareiron sbaglia di proposito)
        bits = r.u8()
        if bits == 0:
            sections.append(r.varint())  # singolo valore palette
            r.u8()  # biome bits
            r.u8()  # biome palette
        else:
            pal_len = r.varint()
            pal = [r.varint() for _ in range(pal_len)]
            if palette is None:
                palette = pal
            data = r.take(4096 * bits // 8)
            sections.append(data)
            r.u8()  # biome bits
            r.u8()  # biome palette
    used = r.i - start
    if used != data_size:
        raise ValueError(f"chunk data_size={data_size} ma parsati {used} byte")
    r.varint()  # block entities
    # Luci: 1 maschera + 26 array da 2048 + 0 block light
    r.varint()
    r.u64()
    r.varint(); r.varint(); r.varint()
    n = r.varint()
    for _ in range(n):
        r.take(r.varint())
    r.varint()
    return cx, cz, sections, palette


def unpack_pos(p):
    """Decodifica la pos pacchettata (BlockUpdate / Player Action)."""
    x = (p >> 38) & 0x3FFFFFF
    z = (p >> 12) & 0x3FFFFFF
    y = p & 0xFFF
    if x >= 1 << 25: x -= 1 << 26
    if z >= 1 << 25: z -= 1 << 26
    if y >= 1 << 11: y -= 1 << 12
    return x, y, z


def server_pos(p):
    return struct.pack(">q", p)


def chunk_block(sections_data, cx, cz, x, y, z):
    """Blocchi (indici palette) del chunk come li vede il client in gioco.

    sections_data: i 20 blocchi da 4096 byte delle sezioni palette (y>=0).
    Decodifica l'impaccamento server: gruppi di 8 byte invertiti
    (buildChunkSection scrive chunk_section[j+7-offset]).
    """
    sec = y // 16
    if sec < 0 or sec >= 20:
        return B_BEDROCK if y < 0 else B_AIR
    rx, rz = x - cx * 16, z - cz * 16
    yl = y % 16
    k = yl * 256 + rz * 16 + rx
    p = (k // 8) * 8 + (7 - k % 8)
    return sections_data[sec][p]


def norm_pal_sections(raw):
    """Sezioni palette (y=0..319) normalizzate a bytes da 4096: le sezioni
    single-valued (tutta aria, ottimizzazione banda M5) arrivano come int."""
    return [bytes([s]) * 4096 if isinstance(s, int) else s for s in raw]


class Fail(Exception):
    pass


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise Fail(msg)


def connect_and_login(port, proc, name="SmokeBot", uuid_bytes=None, capture=None):
    """Attende l'ascolto, fa login offline e arriva allo chunk spawn (0,0)
    in PLAY. Ritorna (sock, Conn, spawn_chunk): riusata dalla fase di
    rientro (M3), che riavvia il server e rifà tutto da capo."""
    sock = None
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            sock = socket.create_connection((HOST, port), timeout=2)
            break
        except OSError:
            if proc.poll() is not None:
                raise Fail(f"server uscito subito (exit {proc.returncode})")
            time.sleep(0.2)
    if sock is None:
        raise Fail("server non in ascolto entro 15 s")
    sock.settimeout(20)
    c = Conn(sock)

    # --- Handshake + Login Start ---
    c.send_packet(0x00, varint(772) + mstring(HOST) +
                  struct.pack(">H", port) + varint(2))
    uuid = uuid_bytes if uuid_bytes is not None else bytes(range(16))
    c.send_packet(0x00, mstring(name) + uuid)
    while True:
        pid, r = c.read_packet()
        if pid == 0x02:
            break
    print("login: Login Success ricevuto")

    # --- Login Acknowledged -> CONFIGURATION ---
    c.send_packet(0x03)
    payload = (mstring("en_us") + bytes([2]) + varint(0) + bytes([1, 0x7F]) +
               varint(1) + bytes([0, 0]) + varint(0))
    c.send_packet(0x00, payload)
    while True:
        pid, r = c.read_packet()
        if pid == 0x0E:  # Known Packs (config)
            c.send_packet(0x07, varint(0))
        elif pid == 0x03:  # Finish Configuration
            break
    c.send_packet(0x03)  # ack configurazione -> PLAY
    print("config: Finish Configuration, entro in PLAY")

    # --- PLAY: aspettiamo lo chunk di spawn (0,0) ---
    # Con VIEW_DISTANCE=32 il login manda 65x65=4225 chunk (burst ~322 MB):
    # parse completo SOLO del chunk (0,0), gli altri si drenano contando.
    EXPECTED_CHUNKS = 65 * 65
    spawn_chunk = None
    got_chunks = 0
    t0 = time.time()
    sock.settimeout(30)
    while spawn_chunk is None or got_chunks < EXPECTED_CHUNKS:
        try:
            pid, r = c.read_packet()
        except socket.timeout:
            if spawn_chunk is not None and got_chunks > 0:
                print(f"drain chunk interrotto: {got_chunks} chunk letti")
                break
            raise
        if pid == 0x26:  # keepalive
            c.send_packet(0x1B, struct.pack(">Q", r.u64()))
        elif capture is not None and pid == 0x10:
            capture.append(r.d)  # Declare Commands, per i test comandi vanilla
        elif pid == 0x27:
            # r.d contiene l'intero payload (pid varint incluso): leggiamo
            # cx/cz dalla posizione corrente r.i senza consumarli.
            if len(r.d) - r.i < 8:
                got_chunks += 1
                continue
            cx_ = struct.unpack(">i", r.d[r.i:r.i + 4])[0]
            cz_ = struct.unpack(">i", r.d[r.i + 4:r.i + 8])[0]
            if (cx_, cz_) == (0, 0) and spawn_chunk is None:
                cx2, cz2, sections, palette = parse_chunk(r)
                spawn_chunk = (cx2, cz2, sections, palette, len(r.d))
                print(f"chunk spawn (0,0) ricevuto in {time.time()-t0:.1f} s, "
                      f"{len(r.d)} byte pacchetto")
            got_chunks += 1
    print(f"burst login: {got_chunks} chunk in {time.time()-t0:.1f} s")
    # Player Loaded (serverbound PLAY 0x2B): toglie il flag "client
    # loading" (0x20) senza il quale il server NON broadcast-a i
    # BlockUpdate verso di noi.
    c.send_packet(0x2B)
    return sock, c, spawn_chunk


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.abspath(__file__))
    default_exe = os.path.normpath(os.path.join(here, "..", "dist", "bareiron.exe"))
    ap.add_argument("--exe", default=default_exe)
    ap.add_argument("--port", type=int, default=25565)
    ap.add_argument("--skip-expire", action="store_true",
                    help="non aspettare la scadenza lookahead (~35 s in piu')")
    ap.add_argument("--skip-reconnect", action="store_true",
                    help="non verificare il rientro dopo riavvio server (M3)")
    args = ap.parse_args()

    if not os.path.exists(args.exe):
        print(f"exe non trovato: {args.exe}")
        return 1

    tmpdir = tempfile.mkdtemp(prefix="bareiron-smoke-")
    logpath = os.path.join(tmpdir, "server.log")
    logf = open(logpath, "wb")
    proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT)
    print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}\nlog: {logpath}")
    sock = None
    try:
        sock, c, spawn_chunk = connect_and_login(args.port, proc)
        cx, cz, sections, palette_global, _chunk_len = spawn_chunk
        check(palette_global is not None and len(palette_global) == 256,
              "palette sezioni = 256 voci")
        pal_data = norm_pal_sections(sections[4:24])  # 20 sezioni, y = 0..319
        check(all(len(s) == 4096 for s in pal_data), "20 sezioni palette da 4096 byte")

        # --- 1. Verifica FANTASMA ---
        print("[1] chunk fantasma")
        total_nonair = sum(1 for s in pal_data for b in s if b != B_AIR)
        total_stone = sum(1 for s in pal_data for b in s if b == B_STONE)
        print(f"    blocchi non-aria nel chunk: {total_nonair} (pietra: {total_stone})")
        # Con le grotte sotto la crosta, le pareti di grotta esposte all'aria
        # sono blocchi visibili e vengono inviati: il fantasma manda ancora
        # molto meno del vanilla (>10000), ma non piu' solo ~512 blocchi.
        check(total_nonair < 9000,
              f"chunk fantasma con grotte (vanilla sarebbe >10000)")

        # Trova una colonna con erba in superficie, lontana dai bordi chunk.
        target = None
        for x in range(cx * 16 + 2, cx * 16 + 14):
            for z in range(cz * 16 + 2, cz * 16 + 14):
                for y in range(90, 40, -1):
                    if chunk_block(pal_data, cx, cz, x, y, z) in (B_GRASS, B_SNOWY_GRASS):
                        if (chunk_block(pal_data, cx, cz, x, y - 1, z) == B_DIRT
                                and chunk_block(pal_data, cx, cz, x, y - 2, z) == B_AIR
                                and chunk_block(pal_data, cx, cz, x, y - 3, z) == B_AIR
                                and chunk_block(pal_data, cx, cz, x, y - 10, z) == B_AIR):
                            target = (x, y, z)
                        break
                if target:
                    break
            if target:
                break
        check(target is not None,
              "colonna: erba in superficie, terra sotto (lookahead), aria sotto ancora")
        tx, ty, tz = target
        print(f"    bersaglio scavo: ({tx}, {ty}, {tz})")

        # --- 2. Scavo ---
        print("[2] scavo del blocco di superficie")
        # Ci mettiamo sopra il bersaglio (bareiron non controlla il reach,
        # ma un client vero starebbe qui).
        c.send_packet(0x1D, struct.pack(">ddd", tx + 0.5, ty + 2.0, tz + 0.5) + b"\x01")
        pos = ((tx & 0x3FFFFFF) << 38) | ((tz & 0x3FFFFFF) << 12) | (ty & 0xFFF)
        dig_time = time.time()
        c.send_packet(0x28, bytes([2]) + server_pos(pos) + bytes([1]) + varint(7))

        updates = {}
        seq_ack = None
        sock.settimeout(6)
        end = time.time() + 6
        try:
            while time.time() < end:
                pid, r = c.read_packet()
                if pid == 0x26:
                    c.send_packet(0x1B, struct.pack(">Q", r.u64()))
                elif pid == 0x04:
                    seq_ack = r.varint()
                elif pid == 0x08:
                    p, blk = r.u64(), r.varint()
                    updates[unpack_pos(p)] = blk
                elif pid == 0x27:
                    parse_chunk(r)  # chunk residui di spawn: scartali parsando
        except (socket.timeout, TimeoutError):
            pass

        g_air = palette_global[B_AIR]
        g_dirt = palette_global[B_DIRT]
        print(f"    update ricevuti: {sorted(updates.items())}")
        check(seq_ack == 7, "Acknowledge Block Change (seq 7)")
        check(updates.get((tx, ty, tz)) == g_air,
              f"blocco scavato -> aria (id globale {g_air})")
        check(updates.get((tx, ty - 1, tz)) == g_dirt,
              "terra sotto scavata-esposta materializzata")
        check(updates.get((tx, ty - 2, tz)) == g_dirt,
              "lookahead h-2 materializzato subito dopo lo scavo")
        print(f"    update ricevuti: {len(updates)}")

        # --- 3. Scadenza lookahead ---
        if args.skip_expire:
            print("[3] scadenza lookahead: SALTATA (--skip-expire)")
        else:
            print("[3] attesa scadenza lookahead h-2 (timer 30 s dallo scavo)")
            sock.settimeout(5)
            expired_at = None
            last_pump = time.time()
            deadline = dig_time + 45
            while time.time() < deadline and expired_at is None:
                try:
                    pid, r = c.read_packet()
                except (socket.timeout, TimeoutError):
                    pid = None
                if pid == 0x26:
                    c.send_packet(0x1B, struct.pack(">Q", r.u64()))
                elif pid == 0x08:
                    p, blk = r.u64(), r.varint()
                    if unpack_pos(p) == (tx, ty - 2, tz) and blk == g_air:
                        expired_at = time.time()
                    if unpack_pos(p) == (tx, ty - 1, tz) and blk == g_air:
                        raise Fail("lo strato ESPOSTO non deve mai scadere!")
                elif pid == 0x27:
                    parse_chunk(r)
                # Pompa movimento per non far scadere la sessione
                if time.time() - last_pump > 4:
                    last_pump = time.time()
                    c.send_packet(0x1D, struct.pack(">ddd", tx + 0.5, ty + 2.0, tz + 0.5) + b"\x01")
            check(expired_at is not None,
                  f"a +{expired_at-dig_time:.1f} s lookahead h-2 tornato aria")
            check(expired_at - dig_time >= 28,
                  "scadenza non prima dei 30 s (timer rispettato)")

        # --- 4. Rientro dopo riavvio (M3: delta persistenti su phantom.bin) ---
        if args.skip_reconnect:
            print("[4] rientro: SALTATO (--skip-reconnect)")
        else:
            print("[4] rientro: chiudo client e server, riavvio nella stessa workdir")
            sock.close()
            sock = None
            proc.terminate()
            proc.wait(timeout=5)
            proc = None
            logf.close()
            logf = open(logpath, "ab")
            proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                                    stderr=subprocess.STDOUT)
            sock, c, spawn2 = connect_and_login(args.port, proc)
            cx2, cz2, sections2, _palette2, _plen2 = spawn2
            pal2 = norm_pal_sections(sections2[4:24])
            b_dig = chunk_block(pal2, cx2, cz2, tx, ty, tz)
            b_exp = chunk_block(pal2, cx2, cz2, tx, ty - 1, tz)
            b_look = chunk_block(pal2, cx2, cz2, tx, ty - 2, tz)
            b_deep = chunk_block(pal2, cx2, cz2, tx, ty - 3, tz)
            print(f"    al rientro (indici palette): scavato={b_dig} "
                  f"esposto={b_exp} lookahead={b_look} sotto={b_deep} "
                  f"(aria={B_AIR} terra={B_DIRT})")
            check(b_dig == B_AIR,
                  "rientro: blocco scavato resta aria (delta persistito su disco)")
            check(b_exp == B_DIRT, "rientro: strato esposto presente")
            check(b_look == B_DIRT,
                  "rientro: lookahead ricaricato sotto la nuova superficie")
            check(b_deep == B_AIR,
                  "rientro: sotto il lookahead resta aria (niente pietra)")

        print("\nSMOKE TEST VERDE")
        return 0
    except Fail as e:
        print(f"\nSMOKE TEST FALLITO: {e}")
        return 1
    except Exception as e:
        print(f"\nSMOKE TEST ERRORE: {type(e).__name__}: {e}")
        return 1
    finally:
        try:
            if sock is not None:
                sock.close()
        except OSError:
            pass
        try:
            if proc is not None:
                proc.terminate()
                proc.wait(timeout=5)
        except Exception:
            try:
                if proc is not None:
                    proc.kill()
            except Exception:
                pass
        logf.close()
        try:
            with open(logpath, "rb") as f:
                tail = f.read()[-2000:].decode("utf-8", "replace")
            print("--- coda log server ---")
            print(tail)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())

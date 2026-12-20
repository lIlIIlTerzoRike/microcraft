#!/usr/bin/env python3
"""Bench scavo ripetuto: login, poi N scavi consecutivi lungo una colonna.
Misura latenza send(player_action) -> BlockUpdate del blocco scavato e CPU server.
Uso: python dig_bench.py --exe PATH --port 25780 [--n 20]
"""
import argparse, ctypes, os, struct, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as B  # noqa: E402

k32 = ctypes.windll.kernel32


def cpu_seconds(pid):
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    ft = [ctypes.c_ulonglong() for _ in range(4)]
    ok = k32.GetProcessTimes(h, ctypes.byref(ft[0]), ctypes.byref(ft[1]),
                             ctypes.byref(ft[2]), ctypes.byref(ft[3]))
    k32.CloseHandle(h)
    return (ft[2].value + ft[3].value) / 1e7 if ok else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--port", type=int, default=25780)
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    tmpdir = tempfile.mkdtemp(prefix="dig-bench-")
    env = dict(os.environ, BAREIRON_PORT=str(args.port))
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT, env=env)
    sock = None
    try:
        time.sleep(0.5)
        sock, c, spawn = B.connect_and_login(args.port, proc, name="DigBench")
        cx, cz, sections, palette, _ = spawn
        pal = B.norm_pal_sections(sections[4:24])
        target = None
        for x in range(cx * 16 + 2, cx * 16 + 14):
            for z in range(cz * 16 + 2, cz * 16 + 14):
                for y in range(90, 40, -1):
                    if B.chunk_block(pal, cx, cz, x, y, z) in (B.B_GRASS, B.B_SNOWY_GRASS):
                        if B.chunk_block(pal, cx, cz, x, y - 1, z) == B.B_DIRT:
                            target = (x, y, z)
                        break
                if target:
                    break
            if target:
                break
        tx, ty, tz = target
        c.send_packet(0x1D, struct.pack(">ddd", tx + 0.5, ty + 2.0, tz + 0.5) + b"\x01")
        # drena eventuali pacchetti iniziali residui
        sock.settimeout(0.2)
        try:
            while True:
                c.read_packet()
        except Exception:
            pass
        sock.settimeout(5)
        lats = []
        cpu0 = cpu_seconds(proc.pid)
        for k in range(args.n):
            y = ty - k
            pos = ((tx & 0x3FFFFFF) << 38) | ((tz & 0x3FFFFFF) << 12) | (y & 0xFFF)
            t0 = time.time()
            c.send_packet(0x28, bytes([2]) + B.server_pos(pos) + bytes([1]) + B.varint(100 + k))
            got = False
            deadline = time.time() + 5
            while time.time() < deadline and not got:
                pid, r = c.read_packet()
                if pid == 0x26:
                    c.send_packet(0x1B, struct.pack(">Q", r.u64()))
                elif pid == 0x08:
                    p = r.u64()
                    blk = r.varint()
                    if B.unpack_pos(p) == (tx, y, tz) and blk == palette[B.B_AIR]:
                        got = True
                        lats.append((time.time() - t0) * 1000.0)
                elif pid == 0x04:
                    pass
            if not got:
                lats.append(-1.0)
        cpu1 = cpu_seconds(proc.pid)
        ok = all(l >= 0 for l in lats)
        ls = sorted(l for l in lats if l >= 0)
        print(f"DIGBENCH {args.label}: ok={ok} n={len(ls)} avg_ms={sum(ls)/max(1,len(ls)):.2f} "
              f"p50_ms={ls[len(ls)//2] if ls else -1:.2f} max_ms={max(ls) if ls else -1:.2f} "
              f"cpu_s={cpu1-cpu0:.3f} target=({tx},{ty},{tz}) raw={[round(x,1) for x in lats]}")
    finally:
        try:
            if sock is not None:
                sock.close()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        logf.close()


if __name__ == "__main__":
    main()

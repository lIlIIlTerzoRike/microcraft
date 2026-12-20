#!/usr/bin/env python3
"""Bench login burst bareiron: tempo e CPU server per 4225 chunk (65x65).

Uso: python bench_login.py --exe PATH --port 25720 [--disable] [--wait 0]
Stampa una riga JSON con wall, cpu_srv, cpu_pct, chunk_ms_avg, rss.
"""
import argparse, ctypes, json, os, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

k32 = ctypes.windll.kernel32


def cpu_seconds(pid):
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    ft = [ctypes.c_ulonglong() for _ in range(4)]  # creation, exit, kernel, user
    ok = ctypes.windll.kernel32.GetProcessTimes(
        h, ctypes.byref(ft[0]), ctypes.byref(ft[1]), ctypes.byref(ft[2]), ctypes.byref(ft[3]))
    k32.CloseHandle(h)
    if not ok:
        return None
    return (ft[2].value + ft[3].value) / 1e7


def cpu_kernel_user(pid):
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return (None, None)
    ft = [ctypes.c_ulonglong() for _ in range(4)]
    ok = ctypes.windll.kernel32.GetProcessTimes(
        h, ctypes.byref(ft[0]), ctypes.byref(ft[1]), ctypes.byref(ft[2]), ctypes.byref(ft[3]))
    k32.CloseHandle(h)
    if not ok:
        return (None, None)
    return (ft[2].value / 1e7, ft[3].value / 1e7)


def io_bytes(pid):
    """(read_bytes, write_bytes) del processo, o (None, None)."""
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return (None, None)
    vals = [ctypes.c_ulonglong() for _ in range(6)]  # Read/Write/Other OperationCount, TransferCount
    ok = k32.GetProcessIoCounters(h, ctypes.byref(vals[0]))
    k32.CloseHandle(h)
    # IO_COUNTERS: ReadOperationCount, ReadTransferCount, WriteOperationCount, WriteTransferCount, ...
    if not ok:
        return (None, None)
    return (vals[1].value, vals[3].value)


def rss_mb(pid):
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Process -Id {pid}).WorkingSet64"], text=True).strip()
        return round(int(out) / 1048576, 1)
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--port", type=int, default=25720)
    ap.add_argument("--disable", action="store_true")
    ap.add_argument("--wait", type=float, default=0.0, help="attesa dopo login prima di chiudere")
    ap.add_argument("--label", default="")
    args = ap.parse_args()

    tmpdir = tempfile.mkdtemp(prefix="bench-login-")
    env = dict(os.environ)
    env.pop("PHANTOM_DISABLE", None)
    if args.disable:
        env["PHANTOM_DISABLE"] = "1"
    env["BAREIRON_PORT"] = str(args.port)
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT, env=env)
    sock = None
    try:
        time.sleep(1.0)
        c0 = cpu_seconds(proc.pid)
        ku0 = cpu_kernel_user(proc.pid)
        io0 = io_bytes(proc.pid)
        r0 = rss_mb(proc.pid)
        t0 = time.time()
        sock, c, spawn = bot.connect_and_login(args.port, proc, name="BenchBot")
        t1 = time.time()
        c1 = cpu_seconds(proc.pid)
        ku1 = cpu_kernel_user(proc.pid)
        io1 = io_bytes(proc.pid)
        r1 = rss_mb(proc.pid)
        swap_path = os.path.join(tmpdir, "chunkswap.bin")
        swap_mb = round(os.path.getsize(swap_path) / 1048576, 1) if os.path.exists(swap_path) else 0.0
        # un po' di idle connesso per misurare CPU a riposo (anche burst scadenze)
        if args.wait > 0:
            t2 = time.time()
            c2 = cpu_seconds(proc.pid)
            idle_cpu_pct = round(100.0 * (c2 - c1) / (t2 - t1), 1)
            last_t = time.time()
            last_c = c2
            peak_pct = 0.0
            end_wait = time.time() + args.wait
            while time.time() < end_wait:
                time.sleep(0.5)
                now_t = time.time()
                now_c = cpu_seconds(proc.pid)
                if now_t - last_t >= 1.0:
                    pct = 100.0 * (now_c - last_c) / (now_t - last_t)
                    if pct > peak_pct:
                        peak_pct = pct
                    last_t, last_c = now_t, now_c
            idle_cpu_pct = round(100.0 * (last_c - c2) / (last_t - t2), 1)
            idle_peak_pct = round(peak_pct, 1)
            r2 = rss_mb(proc.pid)
        else:
            idle_cpu_pct = None
            idle_peak_pct = None
            r2 = None
        res = {
            "label": args.label or ("off" if args.disable else "on"),
            "wall_s": round(t1 - t0, 2),
            "cpu_srv_s": round(c1 - c0, 2),
            "cpu_pct_login": round(100.0 * (c1 - c0) / (t1 - t0), 1),
            "chunk_len": spawn[4],
            "rss_idle_mb": r0,
            "rss_after_mb": r1,
            "idle_cpu_pct": idle_cpu_pct,
            "idle_peak_pct": idle_peak_pct,
            "rss_after_wait_mb": r2,
            "cpu_user_s": round(ku1[1] - ku0[1], 2),
            "cpu_kernel_s": round(ku1[0] - ku0[0], 2),
            "io_read_mb": round((io1[0] - io0[0]) / 1048576, 1) if io0[0] is not None else None,
            "io_write_mb": round((io1[1] - io0[1]) / 1048576, 1) if io0[1] is not None else None,
            "swap_mb_mid": swap_mb,
            "tmp": tmpdir,
        }
        print("BENCH " + json.dumps(res))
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

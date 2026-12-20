#!/usr/bin/env python3
"""Misure M5 per bareiron-win: stesso exe, fantasma ON vs baseline OFF
(PHANTOM_DISABLE=1). Per ciascuna modalita', con 1 client al chunk di spawn:
  - byte del pacchetto Chunk Data (0,0);
  - blocchi non-aria e sezioni single-valued nel chunk;
  - working set / private usage del processo server (GetProcessMemoryInfo),
    a riposo e dopo lo spawn del client.
Output: tabella Markdown pronta per il README. Exit 1 se i controlli di
sanita' falliscono (fantasma ~vuoto, baseline piena di pietra).

Uso: python smoke/measure.py [--exe PATH] [--port 25565]
"""
import argparse
import ctypes
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = ([("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32)] +
                [(n, ctypes.c_size_t) for n in (
                    "PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")])


def mem_bytes(pid):
    """(working set, private usage) in byte, o None."""
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    pm = PROCESS_MEMORY_COUNTERS_EX()
    pm.cb = ctypes.sizeof(pm)
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pm), pm.cb)
    k32.CloseHandle(h)
    return (pm.WorkingSetSize, pm.PrivateUsage) if ok else None


def fmt_mb(b):
    return f"{b / 1048576:.1f} MiB" if b else "-"


def run_mode(exe, port, disable):
    tmpdir = tempfile.mkdtemp(prefix="bareiron-measure-")
    env = dict(os.environ)
    env.pop("PHANTOM_DISABLE", None)
    if disable:
        env["PHANTOM_DISABLE"] = "1"
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    proc = subprocess.Popen([exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT, env=env)
    sock = None
    try:
        time.sleep(1.0)
        idle = mem_bytes(proc.pid)
        sock, _c, spawn = bot.connect_and_login(port, proc, name="MeasureBot")
        _cx, _cz, sections, _palette, chunk_len = spawn
        pal = bot.norm_pal_sections(sections[4:24])
        nonair = sum(1 for s in pal for b in s if b != bot.B_AIR)
        stone = sum(1 for s in pal for b in s if b == bot.B_STONE)
        air_single = sum(1 for s in sections[4:24] if isinstance(s, int))
        samples = []
        for _ in range(3):
            m = mem_bytes(proc.pid)
            if m:
                samples.append(m)
            time.sleep(0.4)
        ws = sum(s[0] for s in samples) / len(samples)
        priv = sum(s[1] for s in samples) / len(samples)
        phbin = os.path.join(tmpdir, "phantom.bin")
        return {
            "idle_ws": idle[0] if idle else None,
            "chunk_len": chunk_len,
            "nonair": nonair,
            "stone": stone,
            "air_single": air_single,
            "ws": ws,
            "priv": priv,
            "phantom_bin": os.path.getsize(phbin) if os.path.exists(phbin) else 0,
        }
    finally:
        try:
            if sock is not None:
                sock.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        logf.close()


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--exe", default=os.path.normpath(
        os.path.join(here, "..", "dist", "bareiron.exe")))
    ap.add_argument("--port", type=int, default=25565)
    args = ap.parse_args()
    if not os.path.exists(args.exe):
        print(f"exe non trovato: {args.exe}")
        return 1

    on = run_mode(args.exe, args.port, disable=False)
    off = run_mode(args.exe, args.port, disable=True)

    def row(label, a, b, unit=""):
        print(f"| {label} | {a} | {b} |")

    print("| Misura (1 client, chunk spawn) | Fantasma ON | Baseline OFF |")
    print("|---|---|---|")
    row("Pacchetto Chunk Data (0,0)", f"{on['chunk_len']} B", f"{off['chunk_len']} B")
    row("Blocchi non-aria nel chunk", on["nonair"], off["nonair"])
    row("Pietra nel chunk", on["stone"], off["stone"])
    row("Sezioni tutta-aria single-valued (su 20)", on["air_single"], off["air_single"])
    row("Working set a riposo (0 client)", fmt_mb(on["idle_ws"]), fmt_mb(off["idle_ws"]))
    row("Working set dopo spawn (media 3)", fmt_mb(on["ws"]), fmt_mb(off["ws"]))
    row("Private usage dopo spawn (media 3)", fmt_mb(on["priv"]), fmt_mb(off["priv"]))
    row("phantom.bin su disco", f"{on['phantom_bin']} B", f"{off['phantom_bin']} B")

    saving = 100.0 * (1 - on["chunk_len"] / off["chunk_len"]) if off["chunk_len"] else 0
    print(f"\nRisparmio banda chunk spawn: {saving:.1f}% "
          f"({off['chunk_len']} -> {on['chunk_len']} B)")

    # Con le grotte, le pareti esposte all'aria sono visibili e inviate:
    # il fantasma resta molto sotto il vanilla (off > 10000).
    ok = on["nonair"] < 9000 and off["nonair"] > 10000 and on["nonair"] < off["nonair"]
    print("Controlli sanita': " + ("OK" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

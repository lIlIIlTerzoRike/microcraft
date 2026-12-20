#!/usr/bin/env python3
"""Test whitelist (M4) per bareiron-win.

Avvia il server in workdir temporanee e verifica a livello protocollo:
  A) whitelist.txt presente ("SmokeBot"): login "smokebot" (case diverso)
     -> Login Success 0x02; login "Intruder" -> Login Disconnected 0x00
     con motivo contenente "Whitelist".
  B) whitelist.txt assente: login "Intruder" -> Login Success (upstream).

Uso: python smoke/whitelist_test.py [--exe PATH] [--port 25565]
Exit code 0 = verde, 1 = fallito.
"""
import argparse
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

failures = 0


def check(cond, msg):
    global failures
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        failures += 1


def start_server(exe, port, whitelist_text):
    tmpdir = tempfile.mkdtemp(prefix="bareiron-whitelist-")
    if whitelist_text is not None:
        with open(os.path.join(tmpdir, "whitelist.txt"), "w") as f:
            f.write(whitelist_text)
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    proc = subprocess.Popen([exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            probe = socket.create_connection((bot.HOST, port), timeout=2)
            probe.close()
            return tmpdir, proc, logf
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError(f"server uscito subito (exit {proc.returncode})")
            time.sleep(0.2)
    raise RuntimeError("server non in ascolto entro 15 s")


def first_login_packet(port, name):
    """Handshake + Login Start; ritorna (packet_id, testo se disconnect)."""
    sock = socket.create_connection((bot.HOST, port), timeout=10)
    c = bot.Conn(sock)
    c.send_packet(0x00, bot.varint(772) + bot.mstring(bot.HOST) +
                  struct.pack(">H", port) + bot.varint(2))
    c.send_packet(0x00, bot.mstring(name) + bytes(range(16)))
    pid, r = c.read_packet()
    text = r.string() if pid == 0x00 else ""
    sock.close()
    return pid, text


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

    print("[A] whitelist.txt con 'SmokeBot'")
    tmpdir, proc, logf = start_server(args.exe, args.port, "SmokeBot\n# commento\n\n")
    try:
        pid, _ = first_login_packet(args.port, "smokebot")
        check(pid == 0x02, f"nome in whitelist (case-insensitive) -> Login Success (pid {pid:#x})")
        pid, text = first_login_packet(args.port, "Intruder")
        check(pid == 0x00 and "Whitelist" in text,
              f"nome non in whitelist -> Login Disconnected (pid {pid:#x}, testo: {text!r})")
    finally:
        proc.terminate(); proc.wait(timeout=5); logf.close()

    print("[B] whitelist.txt assente")
    tmpdir, proc, logf = start_server(args.exe, args.port, None)
    try:
        pid, _ = first_login_packet(args.port, "Intruder")
        check(pid == 0x02, f"nessun file whitelist -> Login Success (pid {pid:#x})")
    finally:
        proc.terminate(); proc.wait(timeout=5); logf.close()

    print("\nWHITELIST TEST " + ("VERDE" if failures == 0 else "FALLITO"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

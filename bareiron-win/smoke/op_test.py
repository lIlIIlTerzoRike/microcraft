#!/usr/bin/env python3
"""Test OP per bareiron-win: avvia dist/bareiron.exe in una tmpdir e verifica
con client offline (protocollo 772, helper di bot.py):
  [A] primo login (SmokeBot) -> auto-OP: ops.txt creato con il nome;
      chat "!gamemode 1" -> Respawn (0x4B) con gamemode=1, Player Abilities
      (0x39) con bit creative, System Chat (0x72) di conferma.
  [B] secondo login non-OP (Intruder) -> "!gamemode 1" rifiutato:
      System Chat "Unknown command", nessun Respawn.
  [C] SmokeBot fa "!op Intruder" -> ops.txt aggiornato e Intruder puo'
      usare "!gamemode 1" (Respawn con gamemode=1).
Exit 0 = verde, 1 = fallito.

Uso: python smoke/op_test.py [--exe PATH] [--port 25565]
"""
import argparse
import os
import select
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

failures = []


def check(cond, label):
    print(("  OK   " if cond else "  FAIL ") + label)
    if not cond:
        failures.append(label)


def send_chat(c, text):
    payload = (bot.mstring(text) + struct.pack(">Q", 0) +
               struct.pack(">Q", 0) + bytes([0]) + bot.varint(0) +
               b"\x00" * 4)
    c.send_packet(0x08, payload)  # chat_message 1.21.8 (mapper protocol.json)


def collect(c, seconds):
    """Legge pacchetti per `seconds`, rispondendo ai keepalive.
    Ritorna {'respawn_gm': [...], 'abilities': [...], 'chat': [...]}."""
    c.s.settimeout(10)
    out = {"respawn_gm": [], "abilities": [], "chat": [], "game_event": []}
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not c.buf:
            ready, _, _ = select.select([c.s], [], [], 0.5)
            if not ready:
                continue
        pid, r = c.read_packet()
        if pid == 0x26:  # keepalive
            c.send_packet(0x1B, struct.pack(">Q", r.u64()))
        elif pid == 0x4B:  # Respawn: dim id varint, nome, seed u64, gamemode
            r.varint()
            r.string()
            r.take(8)
            out["respawn_gm"].append(r.u8())
        elif pid == 0x39:  # Player Abilities: flags byte
            out["abilities"].append(r.u8())
        elif pid == 0x22:  # Game Event: event u8 + value f32 (3 = change_game_mode)
            ev_type = r.u8()
            val = struct.unpack(">f", r.take(4))[0]
            out["game_event"].append((ev_type, int(round(val))))
        elif pid == 0x72:  # System Chat: tag 8, len u16, testo
            if r.u8() == 8:
                n = r.u16()
                out["chat"].append(r.take(n).decode("utf-8", "replace"))
    return out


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

    tmpdir = tempfile.mkdtemp(prefix="bareiron-optest-")
    logpath = os.path.join(tmpdir, "server.log")
    logf = open(logpath, "wb")
    proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT)
    print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}")
    socks = []
    try:
        # [A] primo login -> auto-OP + !gamemode 1
        print("[A] primo login SmokeBot (atteso auto-OP)")
        s1, c1, _ = bot.connect_and_login(
            args.port, proc, name="SmokeBot",
            uuid_bytes=bytes([1] * 16))
        socks.append(s1)
        time.sleep(0.5)
        ops_path = os.path.join(tmpdir, "ops.txt")
        ops_text = ""
        if os.path.exists(ops_path):
            with open(ops_path, encoding="utf-8", errors="replace") as f:
                ops_text = f.read()
        check("SmokeBot" in ops_text,
              f"ops.txt creato con SmokeBot (contenuto: {ops_text.strip()!r})")
        send_chat(c1, "!gamemode 1")
        ev = collect(c1, 8)
        print(f"    eventi: {ev}")
        check((3, 1) in ev["game_event"],
              "Game Event change_game_mode=1 dopo !gamemode 1")
        check(any(fl & 0x08 for fl in ev["abilities"]),
              "Player Abilities con bit creative (0x08)")
        check(any("Gamemode 1 for SmokeBot" in t for t in ev["chat"]),
              "System Chat di conferma gamemode")

        # [B] intruso non-OP -> comando rifiutato
        print("[B] login Intruder non-OP")
        s2, c2, _ = bot.connect_and_login(
            args.port, proc, name="Intruder",
            uuid_bytes=bytes([2] * 16))
        socks.append(s2)
        send_chat(c2, "!gamemode 1")
        ev2 = collect(c2, 6)
        print(f"    eventi: {ev2}")
        check(any("Unknown command" in t for t in ev2["chat"]),
              "Intruder: !gamemode rifiutato (Unknown command)")
        check(not ev2["respawn_gm"] and not ev2["game_event"],
              "Intruder: nessun cambio gamemode")

        # [C] !op da SmokeBot, poi Intruder usa !gamemode
        print("[C] SmokeBot concede OP a Intruder")
        send_chat(c1, "!op Intruder")
        ev3 = collect(c1, 6)
        print(f"    eventi SmokeBot: {ev3}")
        check(any("Intruder is now OP" in t for t in ev3["chat"]),
              "!op: conferma in System Chat")
        with open(ops_path, encoding="utf-8", errors="replace") as f:
            ops_text = f.read()
        check("Intruder" in ops_text, "ops.txt aggiornato con Intruder")
        send_chat(c2, "!gamemode 1")
        ev4 = collect(c2, 8)
        print(f"    eventi Intruder: {ev4}")
        check((3, 1) in ev4["game_event"],
              "Intruder ora OP: Game Event change_game_mode=1")
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        logf.close()

    print("--- coda log server ---")
    try:
        with open(logpath, "rb") as f:
            print(f.read()[-2000:].decode("utf-8", "replace"))
    except OSError as e:
        print(f"(log illeggibile: {e})")

    if failures:
        print(f"OP TEST FALLITO ({len(failures)} check)")
        return 1
    print("OP TEST VERDE")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Test comandi vanilla "/" per bareiron-win: avvia dist/bareiron.exe in una
tmpdir e verifica con client offline (protocollo 772, helper di bot.py):
  [A] SmokeBot (auto-OP al primo login):
      - riceve Declare Commands (0x10) contenente "gamemode";
      - packet 0x07 "gamemode creative" -> Respawn gamemode=1;
      - packet 0x09 chat "!gamemode 0" -> Respawn gamemode=0.
  [B] Intruder non-OP:
      - Declare Commands vuoto (nessun byte "gamemode");
      - packet 0x07 "gamemode 1" -> System Chat "Unknown command",
        nessun Respawn.
Exit 0 = verde, 1 = fallito.

Uso: python smoke/vanilla_cmd_test.py [--exe PATH] [--port 25565]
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


def send_command(c, text):
    c.send_packet(0x06, bot.mstring(text))  # chat_command unsigned


def send_command_signed(c, text):
    # chat_command_signed: string + i64 timestamp + i64 salt +
    # varint argSignatures(0) + varint messageCount(0) + 3B ack + u8 checksum
    payload = (bot.mstring(text) + struct.pack(">q", 0) +
               struct.pack(">q", 0) + bot.varint(0) + bot.varint(0) +
               b"\x00" * 3 + bytes([0]))
    c.send_packet(0x07, payload)


def collect(c, seconds):
    """Legge pacchetti per `seconds`, rispondendo ai keepalive.
    Ritorna {'respawn_gm': [...], 'chat': [...]}."""
    c.s.settimeout(10)
    out = {"respawn_gm": [], "chat": [], "game_event": [], "chunks": 0}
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
        elif pid == 0x22:  # Game Event: event u8 + value f32 (3 = change_game_mode)
            ev_type = r.u8()
            val = struct.unpack(">f", r.take(4))[0]
            out["game_event"].append((ev_type, int(round(val))))
        elif pid == 0x27:  # Chunk Data (post-respawn)
            out["chunks"] += 1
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

    tmpdir = tempfile.mkdtemp(prefix="bareiron-cmdtest-")
    logpath = os.path.join(tmpdir, "server.log")
    logf = open(logpath, "wb")
    proc = subprocess.Popen([args.exe], cwd=tmpdir, stdout=logf,
                            stderr=subprocess.STDOUT)
    print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}")
    socks = []
    try:
        # [A] OP: Declare Commands pieni + comando 0x07 + chat 0x09 con parola
        print("[A] primo login SmokeBot (atteso auto-OP)")
        capture = []
        s1, c1, _ = bot.connect_and_login(
            args.port, proc, name="SmokeBot",
            uuid_bytes=bytes([3] * 16), capture=capture)
        socks.append(s1)
        print(f"    declare commands catturati: {len(capture)} pacchetti")
        check(bool(capture), "Declare Commands ricevuto al login (OP)")
        check(any(b"gamemode" in p for p in capture),
              "Declare Commands contiene il comando gamemode")
        send_command(c1, "gamemode creative")
        ev = collect(c1, 8)
        print(f"    eventi: {ev}")
        check((3, 1) in ev["game_event"],
              "0x06 'gamemode creative' -> Game Event change_game_mode=1")
        check(not ev["respawn_gm"] and ev.get("chunks", 0) == 0,
              "cambio gamemode senza Respawn ne' ricarica chunk (Game Event)")
        send_command_signed(c1, "gamemode survival")
        ev = collect(c1, 8)
        print(f"    eventi: {ev}")
        check((3, 0) in ev["game_event"],
              "0x07 signed 'gamemode survival' -> Game Event change_game_mode=0")
        send_command(c1, "gamemode creative SmokeBot")
        ev = collect(c1, 8)
        print(f"    eventi: {ev}")
        check((3, 1) in ev["game_event"],
              "0x06 'gamemode creative SmokeBot' (target) -> Game Event gm=1")
        send_chat(c1, "!gamemode survival")
        ev = collect(c1, 8)
        print(f"    eventi: {ev}")
        check((3, 0) in ev["game_event"],
              "0x08 '!gamemode survival' -> Game Event change_game_mode=0")

        # [B] non-OP: Declare Commands vuoto + comando rifiutato
        print("[B] login Intruder non-OP")
        capture2 = []
        s2, c2, _ = bot.connect_and_login(
            args.port, proc, name="Intruder",
            uuid_bytes=bytes([4] * 16), capture=capture2)
        socks.append(s2)
        print(f"    declare commands catturati: {len(capture2)} pacchetti")
        check(bool(capture2), "Declare Commands ricevuto al login (non-OP)")
        check(not any(b"gamemode" in p for p in capture2),
              "Declare Commands vuoto per non-OP (niente gamemode)")
        send_command(c2, "gamemode 1")
        ev2 = collect(c2, 6)
        print(f"    eventi: {ev2}")
        check(any("Unknown command" in t for t in ev2["chat"]),
              "0x06 da non-OP -> Unknown command")
        check(not ev2["respawn_gm"] and not ev2["game_event"],
              "non-OP: nessun cambio gamemode")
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
        print(f"VANILLA CMD TEST FALLITO ({len(failures)} check)")
        return 1
    print("VANILLA CMD TEST VERDE")
    return 0


if __name__ == "__main__":
    sys.exit(main())

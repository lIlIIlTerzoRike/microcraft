#!/usr/bin/env python3
"""Test sincronizzazione gamemode/permessi lato client (protocollo 772).

Verifica che il server mandi al client tutto ciò che il vanilla usa per
considerare il giocatore davvero in creative/spettatore (non solo il Game
Event 3, che aggiorna la prediction locale):

  [A] login OP (SmokeBot, auto-OP): Player Info Update "add_player" include
      update_game_mode con gamemode 0 (survival).
  [B] /gamemode creative (0x06) e F3+F4 (0x04):
      - Player Info Update 0x3F action 0x04 con uuid del player e gm=1/3
        PRIMA del Game Event;
      - Game Event (3, gm);
      - Player Abilities 0x0D (creative) / 0x07 (spectator) / 0x00 (survival).
  [C] /op e /deop:
      - il target riceve Entity Event 28/24 (permission level 4/0);
      - il target riceve un nuovo Declare Commands coerente (con "gamemode"
        dopo /op, senza dopo /deop);
      - il target può usare /gamemode da OP e viene rifiutato dopo /deop.
  [D] broadcast: il cambio gamemode di SmokeBot arriva come Player Info
      Update update_game_mode anche all'altro client (Intruder).

Uso: python smoke/gamemode_sync_test.py [--exe PATH] [--port 25565]
Exit 0 = verde, 1 = fallito.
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


def send_command(c, text):
    c.send_packet(0x06, bot.mstring(text))


def send_change_gamemode(c, mode):
    c.send_packet(0x04, bot.varint(mode))


def parse_player_info(r):
    """Ritorna (action, [(uuid_hex, gamemode|None), ...]) per i soli campi
    che il nostro server invia (add_player/update_game_mode)."""
    action = r.u8()
    count = r.varint()
    entries = []
    for _ in range(count):
        u = r.take(16).hex()
        gm = None
        if action & 0x01:  # add_player
            r.string()  # name
            nprops = r.varint()
            for _p in range(nprops):
                r.string()
                r.string()
                if r.u8():
                    r.string()
        if action & 0x02:  # initialize_chat
            r.take(16)
            r.take(8)
            r.take(r.varint())
            r.take(r.varint())
        if action & 0x04:  # update_game_mode
            gm = r.varint()
        if action & 0x08:  # update_listed
            r.varint()
        if action & 0x10:  # update_latency
            r.varint()
        if action & 0x20:  # update_display_name
            if r.u8():
                r.string()
        if action & 0x40:  # update_hat
            r.varint()
        if action & 0x80:  # update_list_order
            r.varint()
        entries.append((u, gm))
    return action, entries


def collect(c, seconds):
    """Legge pacchetti per `seconds` e ritorna un dict con gli eventi utili
    e la sequenza ordinata dei pacchetti rilevanti (seq)."""
    c.s.settimeout(10)
    out = {
        "abilities": [], "game_event": [], "player_info": [], "entity_event": [],
        "chat": [], "commands": [], "block_changes": [], "seq": [],
    }
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not c.buf:
            ready, _, _ = select.select([c.s], [], [], 0.3)
            if not ready:
                continue
        pid, r = c.read_packet()
        try:
            if pid == 0x26:  # keepalive
                c.send_packet(0x1B, struct.pack(">Q", r.u64()))
            elif pid == 0x39:  # Player Abilities
                flags = r.u8()
                out["abilities"].append(flags)
                out["seq"].append(("abilities", flags))
            elif pid == 0x22:  # Game Event
                ev = r.u8()
                val = struct.unpack(">f", r.take(4))[0]
                out["game_event"].append((ev, round(val, 2)))
                out["seq"].append(("game_event", ev, round(val, 2)))
            elif pid == 0x3F:  # Player Info Update
                action, entries = parse_player_info(r)
                out["player_info"].append((action, entries))
                for u, gm in entries:
                    out["seq"].append(("player_info", action, u, gm))
            elif pid == 0x1E:  # Entity Event
                eid = struct.unpack(">i", r.take(4))[0]
                st = r.u8()
                out["entity_event"].append((eid, st))
                out["seq"].append(("entity_event", st))
            elif pid == 0x10:  # Declare Commands
                payload = r.d[r.i:]
                out["commands"].append(payload)
                out["seq"].append(("commands", payload))
            elif pid == 0x08:  # Block Update
                pos = r.u64()
                bid = r.varint()
                out["block_changes"].append((pos, bid))
            elif pid == 0x72:  # System Chat
                if r.u8() == 8:
                    n = r.u16()
                    out["chat"].append(r.take(n).decode("utf-8", "replace"))
        except Exception:
            pass
    return out


def gm_updates(ev, uuid_hex):
    """Lista dei gamemode ricevuti per uuid_hex negli update_game_mode."""
    res = []
    for action, entries in ev["player_info"]:
        if action & 0x04:
            for u, gm in entries:
                if u == uuid_hex and gm is not None:
                    res.append(gm)
    return res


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

    tmpdir = tempfile.mkdtemp(prefix="bareiron-gmsync-")
    logpath = os.path.join(tmpdir, "server.log")
    logf = open(logpath, "wb")
    env = dict(os.environ, BAREIRON_PORT=str(args.port))
    proc = subprocess.Popen([args.exe], cwd=tmpdir, env=env, stdout=logf,
                            stderr=subprocess.STDOUT)
    print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}")
    socks = []
    try:
        smoke_uuid = bytes([1] * 16).hex()
        intruder_uuid = bytes([2] * 16).hex()

        # [A] login OP + Player Info Update con gamemode
        print("[A] login SmokeBot (auto-OP)")
        s1, c1, spawn = bot.connect_and_login(
            args.port, proc, name="SmokeBot", uuid_bytes=bytes([1] * 16))
        socks.append(s1)
        ev = collect(c1, 1.5)
        print(f"    player_info: {ev['player_info']}")
        add_entries = [(u, gm) for action, ents in ev["player_info"]
                       if action & 0x01 for u, gm in ents]
        check(any(u == smoke_uuid and gm == 0 for u, gm in add_entries),
              "add_player include update_game_mode (SmokeBot, survival=0)")

        # [B1] /gamemode creative via comando vanilla
        print("[B] /gamemode creative, F3+F4 spectator, /gamemode survival")
        ev = collect(c1, 0.3)
        send_command(c1, "gamemode creative")
        ev = collect(c1, 1.5)
        print(f"    seq: {[(x[0],) + tuple(x[1:3]) for x in ev['seq']]}")
        check(gm_updates(ev, smoke_uuid) == [1],
              "Player Info Update update_game_mode = 1 (creative)")
        check((3, 1.0) in ev["game_event"], "Game Event change_game_mode=1")
        check(any(fl == 0x0D for fl in ev["abilities"]),
              "Player Abilities creative 0x0D")
        idx_pi = next((i for i, x in enumerate(ev["seq"])
                       if x[0] == "player_info" and x[1] & 0x04), 10 ** 9)
        idx_ge = next((i for i, x in enumerate(ev["seq"])
                       if x[0] == "game_event" and x[1] == 3), 10 ** 9)
        check(idx_pi < idx_ge,
              "update_game_mode inviato PRIMA del Game Event (ordine vanilla)")

        # [B2] F3+F4 -> spectator (0x04 varint 3)
        send_change_gamemode(c1, 3)
        ev = collect(c1, 1.5)
        check(gm_updates(ev, smoke_uuid) == [3],
              "F3+F4 spectator: Player Info Update update_game_mode = 3")
        check((3, 3.0) in ev["game_event"], "F3+F4 spectator: Game Event 3")
        check(any(fl == 0x07 for fl in ev["abilities"]),
              "F3+F4 spectator: Player Abilities 0x07 (volo attivo)")

        # [B3] /gamemode survival
        send_command(c1, "gamemode survival")
        ev = collect(c1, 1.5)
        check(gm_updates(ev, smoke_uuid) == [0],
              "ritorno survival: Player Info Update update_game_mode = 0")
        check((3, 0.0) in ev["game_event"], "ritorno survival: Game Event 3")

        # [C] Intruder non-OP, poi /op e /deop
        print("[C] login Intruder non-OP, /op e /deop")
        s2, c2, _ = bot.connect_and_login(
            args.port, proc, name="Intruder", uuid_bytes=bytes([2] * 16))
        socks.append(s2)
        ev2 = collect(c2, 1.2)
        add2 = [(u, gm) for action, ents in ev2["player_info"]
                if action & 0x01 for u, gm in ents]
        check(any(u == intruder_uuid and gm == 0 for u, gm in add2),
              "Intruder: add_player con update_game_mode 0")

        send_command(c1, "op Intruder")
        ev1 = collect(c1, 0.8)
        ev2 = collect(c2, 1.5)
        check((28 in [st for _, st in ev2["entity_event"]]),
              "Intruder dopo /op: Entity Event 28 (permission level 4)")
        check(any(b"gamemode" in p for p in ev2["commands"]),
              "Intruder dopo /op: Declare Commands aggiornato con 'gamemode'")
        check(any("Intruder is now OP" in t for t in ev1["chat"]),
              "/op: conferma in chat a SmokeBot")

        send_command(c2, "gamemode creative")
        ev2 = collect(c2, 1.5)
        check(gm_updates(ev2, intruder_uuid) == [1] and (3, 1.0) in ev2["game_event"],
              "Intruder OP: /gamemode creative sincronizzato (0x3F + Game Event)")

        # [D] broadcast: Intruder vede il cambio gamemode di SmokeBot
        send_command(c1, "gamemode spectator")
        ev1 = collect(c1, 0.8)
        ev2 = collect(c2, 1.5)
        check(3 in gm_updates(ev2, smoke_uuid),
              "Intruder riceve update_game_mode=3 di SmokeBot (broadcast)")

        send_command(c1, "deop Intruder")
        ev1 = collect(c1, 0.8)
        ev2 = collect(c2, 1.5)
        check((24 in [st for _, st in ev2["entity_event"]]),
              "Intruder dopo /deop: Entity Event 24 (permission level 0)")
        check(not any(b"gamemode" in p for p in ev2["commands"]),
              "Intruder dopo /deop: Declare Commands svuotato")
        send_command(c2, "gamemode survival")
        ev2 = collect(c2, 1.5)
        check(any("Unknown command" in t for t in ev2["chat"]),
              "Intruder dopo /deop: /gamemode rifiutato dal server")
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
            print(f.read()[-1500:].decode("utf-8", "replace"))
    except OSError as e:
        print(f"(log illeggibile: {e})")

    if failures:
        print(f"GAMEMODE SYNC TEST FALLITO ({len(failures)} check)")
        return 1
    print("GAMEMODE SYNC TEST VERDE")
    return 0


if __name__ == "__main__":
    sys.exit(main())

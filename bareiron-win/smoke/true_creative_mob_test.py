#!/usr/bin/env python3
"""Test end-to-end VERA Creative mode, Spectator e gravita' mob (protocollo 772).

Avvia dist/bareiron.exe in una TemporaryDirectory(prefix="bareiron-truecre-")
su una porta di test (default 25621, MAI 25565) con BAREIRON_PORT, e verifica:

  [A] Creative Inventory 0x37 (set_creative_mode_slot):
      - stack semplice senza componenti sullo slot client 36 (hotbar 0);
      - stack con DataComponentPatch DELIMITED_STREAM_CODEC 1.21.8
        (length-prefixed) sullo slot client 37, seguito subito da un 0x34
        valido: lo stream TCP non deve desincronizzarsi;
      - 0x14 di conferma per lo slot 36 con I_oak_planks;
      - 3 piazzamenti 0x3F consecutivi (seq 101..103) con count=1: in
        creative il count NON si consuma, 0x08 B_oak_planks PRIMA del 0x04
        ack per ognuno, e ObserverBot vede i 3 blocchi nel chunk (no ghost).
  [B] Middle-click pick block 0x23 (pick_item_from_block) in creative:
      hotbar 4 vuota -> 0x23 su un blocco solido sotto i piedi ->
      0x14 slot 40 con item != 0 (o 0x62 set_held_slot) -> 0x3F piazza
      davvero il blocco lato server (0x08 + ObserverBot).
  [C] Scavo istantaneo creative 0x28 (action=0): 0x08 -> aria PRIMA del
      0x04 ack (seq 201), verificato anche da ObserverBot; volo 0x27 con
      +15 Y e discesa a terra -> nessun danno da caduta in 0x61 dopo il
      passaggio a survival; in survival 0x27 flying viene rifiutato con
      0x39 flags=0x00.
  [D] Restrizioni Spectator (gm=3) lato server: 0x28 action=0/2 e 0x3F
      non modificano il mondo (ObserverBot nessun 0x08), CreativeBot
      riceve comunque 0x04 ack (seq 301..303).
  [E] Gravita' mob: attende/trova un mob (0x01, id -2..-99), scava in
      creative i 2 blocchi sotto i suoi piedi e verifica entro 1.5 s un
      pacchetto di movimento entita' (0x2E/0x2F/0x1F) con dy < 0.
  [F] Mob ostili vs creative: con il solo CreativeBot online in creative
      un mob ostile (zombie) non deve muoversi orizzontalmente verso di
      lui per ~2.8 s; tornato survival deve invece riprendere a inseguire.

Uso: python smoke/true_creative_mob_test.py [--exe PATH] [--port 25621]
Exit 0 = verde, 1 = fallito.
"""
import argparse
import math
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

# Indici palette bareiron (vendor/bareiron/include/registries.h)
B_AIR = 0
B_STONE = 23
B_OAK_PLANKS = 35
B_GLASS = 56
B_DIRT = 31
B_GRASS = 30
B_SNOWY_GRASS = 13
B_SAND = 38
B_GRAVEL = 41
B_OAK_LOG = 47
B_BEDROCK = 37

# Item ID (registries.h): I_stone=1, I_oak_planks=36, I_glass=195
I_STONE = 1
I_OAK_PLANKS = 36
I_GLASS = 195

SOLID_BLOCKS = {
    B_STONE, B_DIRT, B_GRASS, B_SNOWY_GRASS, B_SAND, B_GRAVEL,
    B_OAK_LOG, B_BEDROCK,
}


class Fail(Exception):
    pass


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise Fail(msg)


def pack_pos(x, y, z):
    return ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF)


def send_change_gamemode(peer, mode):
    # serverbound 0x04 Change Game Mode: VarInt mode
    peer.c.send_packet(0x04, bot.varint(mode))


def send_held_slot(peer, slot):
    # serverbound 0x34 Set Held Item (1.21.8 / proto 772): short big-endian
    peer.c.send_packet(0x34, struct.pack(">h", slot))


def send_move(peer, x, y, z, on_ground):
    # serverbound 0x1D Set Player Position: 3x double + bool on_ground
    peer.c.send_packet(0x1D, struct.pack(">dddB", x, y, z, 1 if on_ground else 0))


def send_abilities(peer, flags):
    # serverbound 0x27 Player Abilities: flags byte (flying = 0x02)
    peer.c.send_packet(0x27, bytes([flags]))


def send_player_action(peer, action, x, y, z, sequence, face=1):
    # serverbound 0x28 Player Action: action, packed pos, face, sequence
    payload = (bytes([action]) + struct.pack(">Q", pack_pos(x, y, z))
               + bytes([face]) + bot.varint(sequence))
    peer.c.send_packet(0x28, payload)


def send_use_item_on(peer, sequence, x, y, z, face=1):
    # serverbound 0x3F Use Item On: hand, packed pos, face, cursor 3xf32,
    # inside_block, world_border_hit, sequence
    payload = (b"\x00" + struct.pack(">Q", pack_pos(x, y, z)) + bytes([face])
               + struct.pack(">fff", 0.5, 1.0, 0.5) + b"\x00\x00"
               + bot.varint(sequence))
    peer.c.send_packet(0x3F, payload)


class Peer:
    def __init__(self, sock, conn, label):
        self.s = sock
        self.c = conn
        self.label = label
        self.entities = {}
        self.mobs = {}
        self.slot_updates = []
        self.block_updates = []
        self.acks = []
        self.abilities = []
        self.healths = []
        self.held = []


def parse_packet(peer, pid, r, t):
    if pid == 0x26:  # Keep Alive (clientbound)
        val = r.u64()
        peer.c.send_packet(0x1B, struct.pack(">Q", val))
        return {"kind": "keepalive", "pid": pid, "t": t}
    if pid == 0x08:  # Block Update: packed pos + VarInt global block state
        p = r.u64()
        blk = r.varint()
        ev = {"kind": "block_update", "pid": pid, "t": t,
              "pos": bot.unpack_pos(p), "block": blk, "state": blk}
        peer.block_updates.append(ev)
        return ev
    if pid == 0x04:  # Acknowledge Block Change: VarInt sequence
        seq = r.varint()
        ev = {"kind": "ack", "pid": pid, "t": t, "seq": seq}
        peer.acks.append(ev)
        return ev
    if pid == 0x14:  # Set Container Slot
        window = r.varint()
        state = r.varint()
        slot = r.u16()
        count = r.varint()
        item = 0
        if count > 0:
            item = r.varint()
            try:
                r.varint()  # added components patch
                r.varint()  # removed components patch
            except EOFError:
                pass
        ev = {"kind": "slot", "pid": pid, "t": t, "window": window,
              "state": state, "slot": slot, "count": count, "item": item}
        peer.slot_updates.append(ev)
        return ev
    if pid == 0x62:  # Set Held Item (clientbound)
        slot = r.u8()
        ev = {"kind": "held_slot", "pid": pid, "t": t, "slot": slot}
        peer.held.append(ev)
        return ev
    if pid == 0x39:  # Player Abilities
        flags = r.u8()
        ev = {"kind": "abilities", "pid": pid, "t": t, "flags": flags}
        peer.abilities.append(ev)
        return ev
    if pid == 0x61:  # Set Health: f32 health, VarInt food, f32 saturation
        health = struct.unpack(">f", r.take(4))[0]
        food = r.varint()
        ev = {"kind": "health", "pid": pid, "t": t, "health": health,
              "food": food}
        peer.healths.append(ev)
        return ev
    if pid == 0x01:  # Spawn Entity
        eid = r.varint()
        r.take(16)  # uuid
        etype = r.varint()
        x, y, z = struct.unpack(">ddd", r.take(24))
        ent = {"id": eid, "type": etype, "x": x, "y": y, "z": z}
        if -100 < eid <= -2:
            peer.mobs[eid] = ent
        else:
            peer.entities[eid] = ent
        return {"kind": "spawn", "pid": pid, "t": t, "id": eid,
                "type": etype, "x": x, "y": y, "z": z}
    if pid == 0x1F:  # Teleport Entity: id + pos + velocity + angles + onground
        eid = r.varint()
        x, y, z = struct.unpack(">ddd", r.take(24))
        ent = peer.entities.get(eid) or peer.mobs.get(eid)
        old_y = ent["y"] if ent is not None else None
        if ent is not None:
            ent["x"], ent["y"], ent["z"] = x, y, z
        dy = (y - old_y) if old_y is not None else None
        return {"kind": "entity_teleport", "pid": pid, "t": t, "id": eid,
                "x": x, "y": y, "z": z, "dy": dy}
    if pid in (0x2E, 0x2F):  # Relative Entity Move / + Look
        eid = r.varint()
        dx, dy, dz = struct.unpack(">hhh", r.take(6))
        r.take(3 if pid == 0x2F else 1)  # yaw/pitch/on_ground
        fx, fy, fz = dx / 4096.0, dy / 4096.0, dz / 4096.0
        ent = peer.entities.get(eid) or peer.mobs.get(eid)
        if ent is not None:
            ent["x"] += fx
            ent["y"] += fy
            ent["z"] += fz
        return {
            "kind": "entity_rel_move" if pid == 0x2E else "entity_rel_move_look",
            "pid": pid, "t": t, "id": eid, "dx": fx, "dy": fy, "dz": fz,
        }
    if pid == 0x46:  # Remove Entities
        n = r.varint()
        ids = [r.varint() for _ in range(n)]
        for eid in ids:
            peer.entities.pop(eid, None)
            peer.mobs.pop(eid, None)
        return {"kind": "remove_entities", "pid": pid, "t": t, "ids": ids}
    if pid == 0x27:  # Chunk Data (gia' consumato dal framing: non parsiamo)
        return {"kind": "chunk", "pid": pid, "t": t}
    return {"kind": "other", "pid": pid, "t": t}


def collect(peer, duration, stop=None):
    """Legge pacchetti per `duration` secondi aggiornando lo stato di `peer`.

    Risponde ai keepalive e ritorna gli eventi in ordine di ricezione.
    `stop(events, peer)` puo' interrompere prima della scadenza.
    """
    conn = peer.c
    events = []
    deadline = time.time() + max(0.0, duration)
    while True:
        if time.time() >= deadline:
            break
        if not conn.buf:
            wait = min(0.05, max(0.0, deadline - time.time()))
            try:
                ready, _, _ = select.select([conn.s], [], [], wait)
            except (OSError, ValueError) as e:
                events.append({"kind": "socket_error", "pid": None,
                               "t": time.time(), "error": repr(e)})
                break
            if not ready:
                if stop is not None and stop(events, peer):
                    break
                continue
        try:
            pid, r = conn.read_packet()
        except (EOFError, OSError, socket.timeout) as e:
            events.append({"kind": "socket_error", "pid": None,
                           "t": time.time(), "error": repr(e)})
            break
        t = time.time()
        try:
            ev = parse_packet(peer, pid, r, t)
        except Exception as e:  # il framing length-prefixed resta sincronizzato
            ev = {"kind": "parse_error", "pid": pid, "t": t,
                  "error": f"{type(e).__name__}: {e}"}
        events.append(ev)
        if stop is not None and stop(events, peer):
            break
    return events


def pick_mob(peer):
    if not peer.mobs:
        return None
    return list(peer.mobs.values())[-1]


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--exe", default=os.path.normpath(
        os.path.join(here, "..", "dist", "bareiron.exe")))
    ap.add_argument("--port", type=int, default=25621)
    args = ap.parse_args()

    if args.port == 25565:
        print("RIFIUTO: la porta 25565 e' riservata al server live dell'utente")
        return 1
    if not os.path.exists(args.exe):
        print(f"exe non trovato: {args.exe}")
        return 1

    tmp_obj = tempfile.TemporaryDirectory(prefix="bareiron-truecre-")
    tmpdir = tmp_obj.name
    logpath = os.path.join(tmpdir, "server.log")
    logf = open(logpath, "wb")
    env = {**os.environ, "BAREIRON_PORT": str(args.port)}
    proc = subprocess.Popen([args.exe], cwd=tmpdir, env=env, stdout=logf,
                            stderr=subprocess.STDOUT)
    print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}\nporta: {args.port}")
    peers = []
    rc = 0
    try:
        # ==============================================================
        # [A] Creative Inventory 0x37 + piazzamenti infiniti + ordering
        # ==============================================================
        print("[A] login CreativeBot (auto-OP) e passaggio a creative")
        s1, c1, spawn_c = bot.connect_and_login(
            args.port, proc, name="CreativeBot", uuid_bytes=bytes([0x11] * 16))
        creative = Peer(s1, c1, "CreativeBot")
        peers.append(creative)
        s1.settimeout(5)
        cx, cz, sec_c, palette_c, _ = spawn_c
        check((cx, cz) == (0, 0), "chunk spawn CreativeBot = (0,0)")
        check(palette_c is not None and len(palette_c) == 256,
              "palette chunk = 256 voci")
        pal = palette_c
        g_air = pal[B_AIR]
        g_planks = pal[B_OAK_PLANKS]
        g_stone = pal[B_STONE]
        check(g_air == 0, "id globale aria = 0")
        pal_data = bot.norm_pal_sections(sec_c[4:24])

        sy = None
        for y in range(100, 0, -1):
            if bot.chunk_block(pal_data, 0, 0, 8, y, 8) != B_AIR:
                sy = y
                break
        check(sy is not None, f"superficie colonna spawn (8,8) a y={sy}")
        spawn_y = sy + 1  # spawnPlayer: primo non-aria da y=100 in giu' + 1

        player_cells = {(8, spawn_y, 8), (8, spawn_y + 1, 8)}
        cands = []
        for x in range(2, 14):
            for z in range(2, 14):
                top_y = None
                top_b = None
                for y in range(100, 2, -1):
                    b = bot.chunk_block(pal_data, 0, 0, x, y, z)
                    if b != B_AIR:
                        top_y, top_b = y, b
                        break
                if top_y is None:
                    continue
                a1 = bot.chunk_block(pal_data, 0, 0, x, top_y + 1, z)
                a2 = bot.chunk_block(pal_data, 0, 0, x, top_y + 2, z)
                if (top_b in SOLID_BLOCKS and a1 == B_AIR and a2 == B_AIR
                        and (x, top_y + 1, z) not in player_cells):
                    cands.append((abs(x - 8) + abs(z - 8), x, top_y, z))
        cands.sort()
        targets = [(x, y, z) for _, x, y, z in cands]
        check(len(targets) >= 4,
              f"trovati >=4 blocchi solidi con 2 celle d'aria sopra vicino "
              f"allo spawn (trovati {len(targets)})")
        print(f"    spawn_y={spawn_y}, bersagli piazzamento: {targets[:4]}")

        collect(creative, 0.4)
        send_change_gamemode(creative, 1)
        evs = collect(creative, 1.5)
        check(any(e["kind"] == "abilities" and (e["flags"] & 0x08)
                  for e in evs),
              "0x04 creative: 0x39 Player Abilities con bit creative (0x08)")

        print("  [A1] 0x37: stack semplice (slot 36) + component patch "
              "length-prefixed (slot 37) + probe 0x34")
        slot36_payload = (struct.pack(">h", 36) + bot.varint(1)
                          + bot.varint(I_OAK_PLANKS)
                          + bot.varint(0) + bot.varint(0))
        slot37_payload = (struct.pack(">h", 37) + bot.varint(5)
                          + bot.varint(I_STONE) + bot.varint(1)
                          + bot.varint(0) + bot.varint(3) + bot.varint(4)
                          + b"\xde\xad\xbe\xef")
        creative.c.send_packet(0x37, slot36_payload)
        creative.c.send_packet(0x37, slot37_payload)
        send_held_slot(creative, 0)  # 0x34 valido subito dopo: anti-desync
        evs = collect(creative, 1.0)
        conf36 = [e for e in evs if e["kind"] == "slot" and e["slot"] == 36]
        conf37 = [e for e in evs if e["kind"] == "slot" and e["slot"] == 37]
        print(f"    conferme 0x14 slot36="
              f"{[(e['count'], e['item']) for e in conf36]} slot37="
              f"{[(e['count'], e['item']) for e in conf37]}")
        check(any(e["count"] >= 1 and e["item"] == I_OAK_PLANKS
                  for e in conf36),
              "0x14 conferma slot 36 con I_oak_planks")

        print("  [A2] 3 piazzamenti 0x3F in creative (seq 101..103, "
              "count=1 non si consuma)")
        placed = []
        for i in range(3):
            tx, ty, tz = targets[i]
            ppos = (tx, ty + 1, tz)
            placed.append(ppos)
            seq = 101 + i
            collect(creative, 0.05)
            send_use_item_on(creative, seq, tx, ty, tz, face=1)
            evs = collect(creative, 2.5, stop=lambda evs, p, ppos=ppos, seq=seq: (
                any(e["kind"] == "block_update" and e["pos"] == ppos
                    for e in evs) and
                any(e["kind"] == "ack" and e["seq"] == seq for e in evs)))
            bu_idx = next((j for j, e in enumerate(evs)
                           if e["kind"] == "block_update"
                           and e["pos"] == ppos), None)
            ack_idx = next((j for j, e in enumerate(evs)
                            if e["kind"] == "ack" and e["seq"] == seq), None)
            check(bu_idx is not None,
                  f"piazzamento {i+1} (seq {seq}): 0x08 block_update a {ppos}")
            check(evs[bu_idx]["block"] == g_planks,
                  f"piazzamento {i+1}: 0x08 = B_oak_planks "
                  f"(id globale {g_planks})")
            check(ack_idx is not None,
                  f"piazzamento {i+1}: 0x04 block_changed_ack seq {seq}")
            check(bu_idx < ack_idx,
                  f"piazzamento {i+1}: 0x08 ricevuto PRIMA di 0x04")
            check(not any(e["kind"] == "slot" and e["slot"] == 36
                          and e["count"] == 0 for e in evs),
                  f"piazzamento {i+1}: slot 36 non svuotato "
                  f"(count non consumato)")

        print("  [A3] login ObserverBot: i 3 blocchi sono reali (no ghost)")
        s2, c2, spawn_o = bot.connect_and_login(
            args.port, proc, name="ObserverBot", uuid_bytes=bytes([0x22] * 16))
        observer = Peer(s2, c2, "ObserverBot")
        peers.append(observer)
        s2.settimeout(5)
        ocx, ocz, sec_o, pal_o, _ = spawn_o
        check((ocx, ocz) == (0, 0), "chunk spawn ObserverBot = (0,0)")
        pal_data_o = bot.norm_pal_sections(sec_o[4:24])
        for idx, ppos in enumerate(placed, 1):
            b = bot.chunk_block(pal_data_o, ocx, ocz,
                                ppos[0], ppos[1], ppos[2])
            check(b == B_OAK_PLANKS,
                  f"ObserverBot: blocco {idx} in {ppos} = B_oak_planks "
                  f"nel chunk (no ghost)")
        collect(observer, 0.5)
        collect(creative, 0.1)

        # ==============================================================
        # [B] Middle-click Pick Block 0x23 in Creative
        # ==============================================================
        print("[B] pick block 0x23 in creative")
        pick_pos = None
        for y in range(sy, 0, -1):
            if bot.chunk_block(pal_data, 0, 0, 8, y, 8) in SOLID_BLOCKS:
                pick_pos = (8, y, 8)
                break
        check(pick_pos is not None,
              f"blocco solido noto sotto i piedi: {pick_pos}")
        send_held_slot(creative, 4)  # hotbar 4 -> client slot 40 (vuota)
        collect(creative, 0.3)
        creative.c.send_packet(
            0x23, struct.pack(">Q", pack_pos(*pick_pos)) + b"\x00")
        evs = collect(creative, 1.5)
        slot40 = [e for e in evs if e["kind"] == "slot" and e["slot"] == 40
                  and e["count"] > 0 and e["item"] != 0]
        held_evs = [e for e in evs if e["kind"] == "held_slot"]
        print(f"    pick: 0x14 slot40="
              f"{[(e['count'], e['item']) for e in slot40]} "
              f"0x62={[e['slot'] for e in held_evs]}")
        check(bool(slot40) or bool(held_evs),
              "pick block: hotbar aggiornata (0x14 slot 40 item!=0 "
              "oppure 0x62 set_held_slot)")
        picked_item = slot40[-1]["item"] if slot40 else None
        picked_slot = held_evs[-1]["slot"] if held_evs else 4
        if picked_item is None:
            if picked_slot == 0:
                picked_item = I_OAK_PLANKS
            elif picked_slot == 1:
                picked_item = I_STONE
        print(f"    pick: slot={picked_slot} item={picked_item}")

        tx, ty, tz = targets[3]
        ppos = (tx, ty + 1, tz)
        collect(observer, 0.1)
        send_use_item_on(creative, 150, tx, ty, tz, face=1)
        evs = collect(creative, 2.5, stop=lambda evs, p: (
            any(e["kind"] == "block_update" and e["pos"] == ppos
                and e["block"] != g_air for e in evs) and
            any(e["kind"] == "ack" and e["seq"] == 150 for e in evs)))
        bus = [e for e in evs if e["kind"] == "block_update"
               and e["pos"] == ppos]
        check(bool(bus), f"dopo pick block: 0x08 block_update a {ppos}")
        check(bus[0]["block"] != g_air,
              f"dopo pick block: blocco piazzato lato server "
              f"(id globale {bus[0]['block']})")
        check(any(e["kind"] == "ack" and e["seq"] == 150 for e in evs),
              "dopo pick block: 0x04 ack seq 150")
        exp_global = {I_OAK_PLANKS: pal[B_OAK_PLANKS],
                      I_STONE: pal[B_STONE],
                      I_GLASS: pal[B_GLASS]}.get(picked_item)
        if exp_global is not None:
            check(bus[0]["block"] == exp_global,
                  f"blocco piazzato corrisponde all'item pickato "
                  f"{picked_item}")
        oevs = collect(observer, 1.2, stop=lambda evs, p: any(
            e["kind"] == "block_update" and e["pos"] == ppos
            and e["block"] != g_air for e in evs))
        obus = [e for e in oevs if e["kind"] == "block_update"
                and e["pos"] == ppos]
        check(bool(obus) and obus[0]["block"] != g_air,
              "ObserverBot vede il blocco piazzato dopo pick block")

        # ==============================================================
        # [C] Scavo istantaneo creative + volo + rifiuto volo survival
        # ==============================================================
        print("[C] scavo istantaneo creative + volo + rifiuto volo survival")
        collect(creative, 0.1)
        collect(observer, 0.1)
        dig_pos = placed[0]
        seq = 201
        send_player_action(creative, 0, dig_pos[0], dig_pos[1], dig_pos[2],
                           sequence=seq, face=1)
        evs = collect(creative, 2.5, stop=lambda evs, p: (
            any(e["kind"] == "block_update" and e["pos"] == dig_pos
                and e["block"] == g_air for e in evs) and
            any(e["kind"] == "ack" and e["seq"] == seq for e in evs)))
        bu_idx = next((j for j, e in enumerate(evs)
                       if e["kind"] == "block_update"
                       and e["pos"] == dig_pos and e["block"] == g_air), None)
        ack_idx = next((j for j, e in enumerate(evs)
                        if e["kind"] == "ack" and e["seq"] == seq), None)
        check(bu_idx is not None,
              f"scavo creative: 0x08 block_update {dig_pos} -> aria (0)")
        check(ack_idx is not None, f"scavo creative: 0x04 ack seq {seq}")
        check(bu_idx < ack_idx, "scavo creative: 0x08 ricevuto PRIMA di 0x04")
        oevs = collect(observer, 1.5, stop=lambda evs, p: any(
            e["kind"] == "block_update" and e["pos"] == dig_pos
            and e["block"] == g_air for e in evs))
        check(any(e["kind"] == "block_update" and e["pos"] == dig_pos
                  and e["block"] == g_air for e in oevs),
              "ObserverBot vede lo scavo creativo (0x08 -> aria)")

        collect(creative, 0.2)
        health_mark = len(creative.healths)
        send_abilities(creative, 0x02)  # flying
        collect(creative, 0.2)
        send_move(creative, 8.5, float(spawn_y + 15), 8.5, on_ground=False)
        collect(creative, 0.3)
        send_move(creative, 8.5, float(spawn_y), 8.5, on_ground=True)
        collect(creative, 0.3)
        send_change_gamemode(creative, 0)  # survival
        collect(creative, 0.8)
        # Pacchetto a terra in survival: provoca eventuale danno accumulato
        send_move(creative, 8.5, float(spawn_y), 8.5, on_ground=True)
        collect(creative, 1.0)
        flight_health = [e["health"] for e in creative.healths[health_mark:]]
        check(all(h >= 20.0 - 1e-3 for h in flight_health),
              f"volo creative: nessun danno da caduta in 0x61 dopo il "
              f"passaggio a survival (health={flight_health})")

        collect(creative, 0.2)
        send_abilities(creative, 0x02)  # tentativo di volo in survival
        evs = collect(creative, 1.2, stop=lambda evs, p: any(
            e["kind"] == "abilities" and e["flags"] == 0 for e in evs))
        ab_flags = [e["flags"] for e in evs if e["kind"] == "abilities"]
        check(0 in ab_flags,
              f"survival: 0x27 flying rifiutato, 0x39 risincronizza "
              f"flags=0x00 (ricevuti {ab_flags})")

        # ==============================================================
        # [D] Restrizioni Spectator (gm=3) lato server
        # ==============================================================
        print("[D] restrizioni spectator lato server")
        send_held_slot(creative, 0)  # hotbar 0: oak_planks
        collect(creative, 0.2)
        send_change_gamemode(creative, 3)
        collect(creative, 1.0)
        collect(creative, 0.1)
        collect(observer, 0.1)
        sp_dig = placed[1]
        sp_place_click = targets[0]
        sp_place_pos = placed[0]
        send_player_action(creative, 0, sp_dig[0], sp_dig[1], sp_dig[2],
                           sequence=301, face=1)
        send_player_action(creative, 2, sp_dig[0], sp_dig[1], sp_dig[2],
                           sequence=302, face=1)
        send_use_item_on(creative, 303, sp_place_click[0], sp_place_click[1],
                         sp_place_click[2], face=1)
        cevs = collect(creative, 1.2)
        oevs = collect(observer, 1.2)
        acks = [e["seq"] for e in cevs if e["kind"] == "ack"]
        for s in (301, 302, 303):
            check(s in acks, f"spettatore: CreativeBot riceve 0x04 ack seq {s}")
        watch = {sp_dig, sp_place_pos}
        check(not any(e["kind"] == "socket_error" for e in cevs),
              "spettatore: canale CreativeBot integro")
        # CreativeBot puo' ricevere 0x08 di rollback autorevole col vecchio
        # stato invariato (planks su sp_dig, aria su sp_place_pos), ma non
        # deve mai vedere distrutto sp_dig ne' piazzato sp_place_pos.
        bad_c = [e for e in cevs if e["kind"] == "block_update" and (
            (e["pos"] == sp_dig and e["state"] == 0) or
            (e["pos"] == sp_place_pos and e["state"] != 0))]
        check(not bad_c,
              f"spettatore: nessun 0x08 di distruzione/piazzamento per "
              f"CreativeBot ({bad_c})")
        check(not any(e["kind"] == "socket_error" for e in oevs),
              "spettatore: canale ObserverBot integro")
        bad_o = [e for e in oevs if e["kind"] == "block_update"
                 and e["pos"] in watch]
        check(not bad_o,
              f"spettatore: ObserverBot NON riceve alcun 0x08 di "
              f"distruzione/piazzamento ({bad_o})")

        # ==============================================================
        # [E] Gravita' mob
        # ==============================================================
        print("[E] gravita' mob")
        collect(creative, 0.1)
        send_change_gamemode(creative, 1)  # torna in creative
        collect(creative, 0.8)
        collect(creative, 0.1)

        mob = pick_mob(creative) or pick_mob(observer)
        if mob is None:
            print("    nessun mob presente: mi sposto su chunk nuovi per "
                  "farne spawnare uno...")
            t0 = time.time()
            k = 1
            # In creative, sotto la superficie: spawnMob cerca da cy-8 in su'
            scan_y = 30.0
            while mob is None and time.time() - t0 < 6.0:
                x = 8.5 + k * 16.0
                k += 1
                send_move(creative, x, scan_y, 8.5, on_ground=True)
                collect(creative, 0.8, stop=lambda evs, p: (
                    bool(pick_mob(p)) or
                    sum(1 for e in evs if e["kind"] == "chunk") >= 65))
                collect(observer, 0.01)
                mob = pick_mob(creative) or pick_mob(observer)
        check(mob is not None,
              "almeno un mob (0x01, entity_id -2..-99) spawnato vicino "
              "al player")
        print(f"    mob trovato: id={mob['id']} type={mob['type']} "
              f"pos=({mob['x']:.2f}, {mob['y']:.2f}, {mob['z']:.2f})")
        eid = mob["id"]
        if eid not in creative.mobs and eid not in creative.entities:
            creative.entities[eid] = dict(mob)

        # Dopo piu' passi k possono essere in coda piu' righe di 65 chunk:
        # svuota tutti i chunk pendenti finche' per ~0.2s non ne arrivano
        # altri (tetto 5s) prima di far partire il cronometro della caduta.
        drain_start = time.time()
        last_chunk = drain_start
        while time.time() - drain_start < 5.0:
            if time.time() - last_chunk >= 0.2:
                break
            slice_evs = collect(creative, 0.05)
            now = time.time()
            if any(e["kind"] == "chunk" for e in slice_evs):
                last_chunk = now
            if any(e["kind"] == "socket_error" for e in slice_evs):
                break
        # Coordinate aggiornate DOPO il drain: il mob puo' aver gia' fatto
        # un passo orizzontale o essere salito di +1 Y.
        ent = (creative.entities.get(eid) or creative.mobs.get(eid)
               or dict(mob))
        mx, my, mz = ent["x"], ent["y"], ent["z"]
        bx = int(math.floor(mx))
        by = int(math.floor(my))
        bz = int(math.floor(mz))
        # Buca 3x3 sotto e attorno ai piedi del mob: rimuove il pavimento
        # anche se la cella server si e' spostata di 1 blocco / mezzo gradino.
        pit_cells = [(bx + dx, by + dy, bz + dz)
                     for dx in (-1, 0, 1)
                     for dz in (-1, 0, 1)
                     for dy in (0, -1, -2)
                     if by + dy >= 2]
        print(f"    scavo buca 3x3 sotto il mob {eid}: centro {(bx, by, bz)}, "
              f"{len(pit_cells)} celle")
        t_dig = time.time()
        pit_seq = 401
        for (pcx, pcy, pcz) in pit_cells:
            send_player_action(creative, 0, pcx, pcy, pcz,
                               sequence=pit_seq, face=1)
            pit_seq += 1

        def is_fall_event(e):
            if e.get("id") != eid:
                return False
            if e["kind"] in ("entity_rel_move", "entity_rel_move_look"):
                return e["dy"] < -1e-6
            if e["kind"] == "entity_teleport":
                return e.get("dy") is not None and e["dy"] < -1e-6
            return False

        evs = collect(creative, 1.6, stop=lambda evs, p: any(
            is_fall_event(e) for e in evs))
        mob_evs = [(e["kind"], round(e.get("dy", 0.0), 4))
                   for e in evs if e.get("id") == eid][:6]
        fall = next((e for e in evs if is_fall_event(e)), None)
        check(fall is not None,
              f"mob {eid}: movimento entita' con dy < 0 dopo lo scavo "
              f"(eventi mob: {mob_evs})")
        dt = fall["t"] - t_dig
        check(dt <= 1.5,
              f"mob {eid}: caduta rilevata in {dt:.3f}s (<= 1.5s)")
        print(f"    mob {eid}: {fall['kind']} dy={fall['dy']:.4f} "
              f"in {dt:.3f}s")

        # ==============================================================
        # [F] Mob ostili non inseguono giocatori creative (ne' spectator)
        # ==============================================================
        print("[F] mob ostili vs creative")
        # Chiude ObserverBot: se restasse online in survival, il mob ostile
        # avrebbe un bersaglio legittimo e si muoverebbe comunque.
        try:
            observer.s.close()
        except OSError:
            pass
        send_change_gamemode(creative, 1)  # creative
        collect(creative, 0.6)
        passive_types = {25, 28, 95, 106}  # chicken, cow, pig, sheep

        def pick_hostile(peer):
            hs = [m for m in peer.mobs.values()
                  if m["type"] not in passive_types]
            return hs[-1] if hs else None

        hmob = pick_hostile(creative)
        if hmob is None:
            t0 = time.time()
            k = 20
            while hmob is None and time.time() - t0 < 8.0:
                x = 8.5 + k * 16.0
                k += 1
                send_move(creative, x, 30.0, 8.5, on_ground=True)
                collect(creative, 0.8, stop=lambda evs, p: (
                    bool(pick_hostile(p)) or
                    sum(1 for e in evs if e["kind"] == "chunk") >= 65))
                hmob = pick_hostile(creative)
        check(hmob is not None, "trovato un mob ostile per il test creative")
        heid = hmob["id"]
        # Lascia assestare il mob (eventuale caduta/knockback residuo).
        collect(creative, 1.3)
        hpos0 = creative.mobs.get(heid) or creative.entities.get(heid) or hmob
        hx0, hz0 = hpos0["x"], hpos0["z"]
        print(f"    mob ostile {heid} type={hmob['type']} in creative a "
              f"({hx0:.2f}, {hpos0['y']:.2f}, {hz0:.2f})")
        fevs = collect(creative, 2.8)
        hpos1 = creative.mobs.get(heid) or creative.entities.get(heid)
        check(hpos1 is not None,
              f"mob ostile {heid} ancora presente dopo 2.8s in creative")
        hx1, hz1 = hpos1["x"], hpos1["z"]
        hdelta = max(abs(hx1 - hx0), abs(hz1 - hz0))
        hsevs = [(e["kind"], round(e.get("dx", 0.0), 3),
                  round(e.get("dz", 0.0), 3))
                 for e in fevs if e.get("id") == heid
                 and e["kind"] in ("entity_rel_move", "entity_rel_move_look",
                                   "entity_teleport")]
        check(hdelta < 1e-6,
              f"mob ostile {heid} NON insegue il giocatore creative "
              f"(delta orizzontale {hdelta:.4f}, eventi: {hsevs})")
        print(f"    in creative: delta orizzontale {hdelta:.4f} "
              f"(eventi mob: {hsevs})")

        # In survival invece il mob ostile deve tornare a inseguire.
        send_change_gamemode(creative, 0)  # survival
        collect(creative, 0.4)
        hpos2 = creative.mobs.get(heid) or creative.entities.get(heid)
        hx2, hz2 = (hpos2["x"], hpos2["z"]) if hpos2 else (hx1, hz1)
        sevs = collect(creative, 3.0)
        hpos3 = creative.mobs.get(heid) or creative.entities.get(heid)
        check(hpos3 is not None,
              f"mob ostile {heid} ancora presente dopo 3.0s in survival")
        sdelta = max(abs(hpos3["x"] - hx2), abs(hpos3["z"] - hz2))
        ssevs = [(e["kind"], round(e.get("dx", 0.0), 3),
                  round(e.get("dz", 0.0), 3))
                 for e in sevs if e.get("id") == heid
                 and e["kind"] in ("entity_rel_move", "entity_rel_move_look",
                                   "entity_teleport")]
        check(sdelta >= 0.5,
              f"mob ostile {heid} insegue di nuovo in survival "
              f"(delta orizzontale {sdelta:.4f}, eventi: {ssevs})")
        print(f"    in survival: delta orizzontale {sdelta:.4f} "
              f"(eventi mob: {ssevs})")
        send_change_gamemode(creative, 1)  # torna in creative
        collect(creative, 0.2)

    except Fail as e:
        print(f"\nTRUE CREATIVE MOB TEST FALLITO: {e}")
        rc = 1
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"\nTRUE CREATIVE MOB TEST ERRORE: {type(e).__name__}: {e}")
        rc = 1
    finally:
        for p in peers:
            try:
                p.s.close()
            except OSError:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        logf.close()
        try:
            with open(logpath, "rb") as f:
                tail = f.read()[-2500:].decode("utf-8", "replace")
            print("--- coda log server ---")
            print(tail)
        except OSError:
            pass
        try:
            tmp_obj.cleanup()
        except OSError:
            pass

    if rc == 0:
        print("\nTRUE CREATIVE MOB TEST VERDE")
    return rc


if __name__ == "__main__":
    sys.exit(main())

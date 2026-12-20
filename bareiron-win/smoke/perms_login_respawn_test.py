#!/usr/bin/env python3
"""Test raw login/permessi/respawn/gamemode per bareiron-win (protocollo 772).

Handshake + login + configurazione fatti a mano (senza bot.login_and_drain,
che scarta LoginSuccess, LoginPlay e l'ordine esatto dei pacchetti) e
registrazione dell'ordine di ogni pacchetto PLAY rispetto ai chunk 0x27:

  [A] Login SonOfTest (UUID noto, auto-OP livello 4):
      - Login Success 0x02 restituisce lo stesso UUID di 16 byte;
      - Entity Event 0x1E status 28, Player Abilities 0x39 e Player Info
        Update 0x3F ADD_PLAYER|UPDATE_GAME_MODE per self arrivano PRIMA
        dei chunk (chunks_seen == 0);
      - cs_changeGamemode 0x04 (creative=1) inviato SUBITO dopo Login (play)
        0x2B, prima di 0x2B player_loaded: produce 0x3F update_game_mode=1,
        Game Event 0x22 (3, 1.0), Player Abilities 0x39 flags 0x0D, con
        0x3F ADD_PLAYER gia' ricevuto prima di 0x3F UPDATE_GAME_MODE.
  [B] Chiusura socket, attesa 0.5 s, riconnessione con stesso nome/UUID:
      il secondo login conserva gamemode 1 (0x3F ADD_PLAYER|UPDATE_GAME_MODE
      gm=1, 0x39 abilities flags 0x0D) e non lo resetta a survival.
  [C] cs_clientStatus 0x0B (Perform Respawn): dopo Respawn 0x4B il server
      rimanda Entity Event 0x1E status 28 e Player Abilities 0x39 0x0D.
  [D] Livelli granulari: LvTwoBot:2 scritto a caldo in ops.txt (PermsServer
      ricarica da disco senza riavvio) -> Entity Event status 26 (livello 2),
      Declare Commands 0x10 con gamemode/help/msg ma senza op/deop;
      cs_changeGamemode spectator 3 -> 0x39 flags 0x07; /op Qualcuno
      rifiutato. Poi /deop LvTwoBot e /deop SonOfTest da SonOfTest;
      LateGuest riceve Entity Event status 24 (livello 0, NON 28 auto-OP).

Uso: python smoke/perms_login_respawn_test.py [--exe PATH] [--port 25620]
Exit 0 = verde, 1 = fallito.
"""
import argparse
import os
import re
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

SON_NAME = "SonOfTest"
SON_UUID = bytes.fromhex("c46a8cb4dc404411a62daee0b562d958")
SON_UUID_HEX = SON_UUID.hex()
LV2_NAME = "LvTwoBot"
LV2_UUID = bytes.fromhex("22222222222222222222222222222222")
LV2_UUID_HEX = LV2_UUID.hex()
LATE_NAME = "LateGuest"
LATE_UUID = bytes.fromhex("99999999999999999999999999999999")
LATE_UUID_HEX = LATE_UUID.hex()

failures = []


def check(cond, label):
    print(("  OK   " if cond else "  FAIL ") + label)
    if not cond:
        failures.append(label)
    return bool(cond)


def send_command(c, text):
    c.send_packet(0x06, bot.mstring(text))


def parse_player_info(r):
    """Ritorna (action, [(uuid_hex, gamemode|None), ...]) per i campi
    add_player/update_game_mode (stesso parser di gamemode_sync_test)."""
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


class PlayState:
    """Stato di una sessione PLAY: trace esatto dei pacchetti e eventi
    rilevanti indicizzati con (pkt, chunk visti finora)."""

    def __init__(self, uuid_hex):
        self.uuid_hex = uuid_hex
        self.pkt_count = 0
        self.chunks = 0
        self.first_chunk_pkt = None
        self.login_entity_id = None
        self.login_gamemode = None
        self.events = []
        self.trace = []  # (pkt, packet_id) per OGNI pacchetto PLAY
        self.closed = False

    def add_event(self, kind, **kw):
        ev = {"kind": kind, "pkt": self.pkt_count, "chunks": self.chunks}
        ev.update(kw)
        self.events.append(ev)
        return ev


def handle_play_packet(c, pid, r, st):
    st.pkt_count += 1
    pkt = st.pkt_count
    st.trace.append((pkt, pid))

    if pid == 0x26:  # keepalive
        try:
            c.send_packet(0x1B, struct.pack(">Q", r.u64()))
        except Exception:
            pass
        return
    if pid == 0x27:  # level_chunk_with_light
        if st.first_chunk_pkt is None:
            st.first_chunk_pkt = pkt
        st.chunks += 1
        return

    try:
        if pid == 0x2B:  # Login (play)
            eid = r.i32()
            st.login_entity_id = eid
            ev = st.add_event("login_play", entity_id=eid)
            try:
                r.u8()  # hardcore
                dims = r.varint()
                for _ in range(dims):
                    r.string()
                r.varint()  # max players
                r.varint()  # view distance
                r.varint()  # simulation distance
                r.u8()  # reduced debug info
                r.u8()  # enable respawn screen
                r.u8()  # limited crafting
                r.varint()  # dimension id
                r.string()  # dimension name
                r.u64()  # hashed seed
                gm = r.u8()
                st.login_gamemode = gm
                ev["gamemode"] = gm
            except Exception as e:
                ev["parse_error"] = repr(e)
        elif pid == 0x1E:  # Entity Event
            eid = r.i32()
            status = r.u8()
            st.add_event("entity_event", entity_id=eid, status=status)
        elif pid == 0x39:  # Player Abilities
            flags = r.u8()
            st.add_event("abilities", flags=flags)
        elif pid == 0x3F:  # Player Info Update
            action, entries = parse_player_info(r)
            st.add_event("player_info", action=action, entries=entries)
        elif pid == 0x22:  # Game Event
            ev_id = r.u8()
            val = struct.unpack(">f", r.take(4))[0]
            st.add_event("game_event", event=ev_id, value=round(val, 2))
        elif pid == 0x10:  # Declare Commands
            payload = r.d[r.i:]
            st.add_event("commands", payload=payload)
        elif pid == 0x72:  # System Chat
            text = None
            if r.u8() == 8:
                n = r.u16()
                text = r.take(n).decode("utf-8", "replace")
            st.add_event("chat", text=text)
        elif pid == 0x4B:  # Respawn
            gm = None
            try:
                r.varint()  # dimension id
                r.string()  # dimension name
                r.u64()  # hashed seed
                gm = r.u8()
            except Exception:
                pass
            st.add_event("respawn", gamemode=gm)
        elif pid == 0x41:  # Synchronize Player Position
            st.add_event("sync_pos")
    except Exception as e:
        st.add_event("parse_error", pid=pid, error=repr(e))


def pump(c, st, until, timeout):
    """Legge pacchetti PLAY finche' until(st) e' vero o scade il timeout."""
    deadline = time.time() + timeout
    c.s.settimeout(10)
    while not until(st):
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        if not c.buf:
            try:
                ready, _, _ = select.select([c.s], [], [], min(0.2, remaining))
            except (OSError, ValueError):
                st.closed = True
                return False
            if not ready:
                continue
        try:
            pid, r = c.read_packet()
        except (EOFError, OSError, socket.timeout):
            st.closed = True
            return False
        handle_play_packet(c, pid, r, st)
    return True


def first_event(st, kind, pred=None, after=0):
    for e in st.events:
        if e["kind"] != kind or e["pkt"] <= after:
            continue
        if pred is None or pred(e):
            return e
    return None


def entry_gm(entries, uuid_hex):
    for u, gm in entries:
        if u == uuid_hex:
            return gm
    return None


def self_add_event(st, after=0):
    return first_event(
        st, "player_info",
        lambda e: (e["action"] & 0x01) and (e["action"] & 0x04) and
        entry_gm(e["entries"], st.uuid_hex) is not None,
        after=after)


def has_login_events(st):
    eid = st.login_entity_id
    ee = first_event(st, "entity_event",
                     lambda e: e["entity_id"] == eid and 24 <= e["status"] <= 28)
    ab = first_event(st, "abilities")
    add = self_add_event(st)
    return ee is not None and ab is not None and add is not None


def drain_login(c, st, timeout=30.0):
    """Drena il burst di login (fino al secondo SyncPos dopo i chunk) e
    raccoglie per 1.5 s eventuali pacchetti di coda."""
    pump(c, st,
         lambda s: s.login_entity_id is not None and
         sum(1 for e in s.events if e["kind"] == "sync_pos") >= 2,
         timeout)
    pump(c, st, has_login_events, 1.5)


def connect_with_retry(port, proc):
    deadline = time.time() + 15
    last_err = None
    while time.time() < deadline:
        try:
            return socket.create_connection((bot.HOST, port), timeout=2)
        except OSError as e:
            last_err = e
            if proc.poll() is not None:
                raise bot.Fail(f"server uscito subito (exit {proc.returncode})")
            time.sleep(0.2)
    raise bot.Fail(f"server non in ascolto su {port} entro 15 s ({last_err})")


def raw_login(port, proc, name, uuid_bytes):
    """Handshake + Login Start + CONFIGURATION fino all'ingresso in PLAY.
    Ritorna (sock, Conn, PlayState, info) con l'ordine dei pacchetti di
    LoginSuccess/config in info e il trace PLAY in PlayState.trace."""
    sock = connect_with_retry(port, proc)
    sock.settimeout(20)
    c = bot.Conn(sock)
    c.send_packet(0x00, bot.varint(772) + bot.mstring(bot.HOST) +
                  struct.pack(">H", port) + bot.varint(2))
    c.send_packet(0x00, bot.mstring(name) + uuid_bytes)

    pid, r = c.read_packet()
    if pid == 0x00:  # Login Disconnected
        try:
            reason = r.string()
        except Exception:
            reason = "?"
        sock.close()
        raise bot.Fail(f"login '{name}' rifiutato: {reason}")
    if pid != 0x02:  # Login Success
        sock.close()
        raise bot.Fail(f"login '{name}': atteso Login Success 0x02, ricevuto {pid:#x}")
    got_uuid = r.take(16)
    got_name = r.string()
    nprops = r.varint()

    # Login Acknowledged -> CONFIGURATION
    c.send_packet(0x03)
    client_info = (bot.mstring("en_us") + bytes([2]) + bot.varint(0) +
                   bytes([1, 0x7F]) + bot.varint(1) + bytes([0, 0]) +
                   bot.varint(0))
    c.send_packet(0x00, client_info)
    config_pids = []
    while True:
        pid, r = c.read_packet()
        config_pids.append(pid)
        if pid == 0x0E:  # Known Packs
            c.send_packet(0x07, bot.varint(0))
        elif pid == 0x03:  # Finish Configuration
            break
    c.send_packet(0x03)  # Client Acknowledged Finish Configuration -> PLAY

    st = PlayState(uuid_bytes.hex())
    info = {
        "uuid": got_uuid,
        "name": got_name,
        "nprops": nprops,
        "config_pids": config_pids,
    }
    return sock, c, st, info


def has_cmd_literal(payload, name):
    """Cerca un literal esatto nel Declare Commands senza confondere 'op'
    dentro 'deop' (word boundary ASCII)."""
    pat = (rb"(?<![A-Za-z0-9_])" + re.escape(name.encode("ascii")) +
           rb"(?![A-Za-z0-9_])")
    return re.search(pat, payload) is not None


def command_literals(payload):
    """Parser diagnostico dei nodi literal del Declare Commands (dc_node)."""
    try:
        r = bot.Reader(payload)
        n = r.varint()
        names = []
        for _ in range(n):
            flags = r.u8()
            ntype = flags & 0x03
            nchild = r.varint()
            for _c in range(nchild):
                r.varint()
            if ntype == 1:
                names.append(r.string())
            elif ntype == 2:
                r.string()
                parser = r.varint()
                if parser == 5:  # brigadier:string
                    r.varint()
            if flags & 0x08:
                r.varint()
        r.varint()  # root index
        return names
    except Exception:
        return []


def describe_event(e):
    k = e["kind"]
    if k == "login_play":
        return f"LoginPlay(eid={e.get('entity_id')}, gm={e.get('gamemode')})"
    if k == "entity_event":
        return f"EntityEvent(eid={e.get('entity_id')}, status={e.get('status')})"
    if k == "abilities":
        return f"Abilities(flags=0x{e.get('flags', 0):02X})"
    if k == "player_info":
        return f"PlayerInfo(action=0x{e.get('action', 0):02X}, entries={e.get('entries')})"
    if k == "game_event":
        return f"GameEvent(event={e.get('event')}, val={e.get('value')})"
    if k == "commands":
        return f"DeclareCommands({len(e.get('payload', b''))} B)"
    if k == "chat":
        return f"Chat({e.get('text')!r})"
    if k == "respawn":
        return f"Respawn(gm={e.get('gamemode')})"
    if k == "sync_pos":
        return "SyncPos"
    return k


def print_order(st, max_events=40):
    print("    ordine eventi PLAY (pkt / chunk visti / evento):")
    for e in st.events[:max_events]:
        print(f"      #{e['pkt']:>4} chunks={e['chunks']:<4} {describe_event(e)}")
    if len(st.events) > max_events:
        print(f"      ... ({len(st.events) - max_events} eventi omessi)")


def run_test(port, proc, tmpdir, socks):
    # ================= [A] =================
    print("[A] Login raw SonOfTest: UUID, ordine pre-chunk, F3+F4 immediato")
    s_son, c_son, st_a, info_a = raw_login(port, proc, SON_NAME, SON_UUID)
    socks.append(s_son)
    check(info_a["uuid"] == SON_UUID,
          f"Login Success restituisce lo stesso UUID di 16 byte ({info_a['uuid'].hex()})")
    check(info_a["name"] == SON_NAME,
          f"Login Success nome = {info_a['name']!r}")

    # Attende solo Login (play) 0x2B e invia SUBITO 0x04 creative (prima di 0x2B player_loaded)
    pump(c_son, st_a, lambda s: s.login_entity_id is not None or s.closed, 15.0)
    login_ev = first_event(st_a, "login_play")
    if login_ev is None:
        raise bot.Fail("Login (play) 0x2B non ricevuto")
    check(True, f"Login (play) 0x2B ricevuto (entity_id={st_a.login_entity_id})")
    eid_a = st_a.login_entity_id
    change_pkt = st_a.pkt_count
    c_son.send_packet(0x04, bot.varint(1))  # F3+F4 -> creative, senza player_loaded

    pump(c_son, st_a,
         lambda s: any(e["kind"] == "chat" and e["text"] and "Gamemode 1" in e["text"]
                       for e in s.events if e["pkt"] > change_pkt),
         20.0)
    print_order(st_a)

    # Ordine al login rispetto ai chunk
    op_ev = first_event(st_a, "entity_event",
                        lambda e: e["entity_id"] == eid_a and e["status"] == 28)
    check(op_ev is not None and op_ev["chunks"] == 0,
          "Entity Event 0x1E status 28 (auto-OP livello 4) PRIMA dei chunk "
          f"(chunks_seen={op_ev['chunks'] if op_ev else 'assente'})")

    ab_login = first_event(st_a, "abilities")
    check(ab_login is not None and ab_login["chunks"] == 0,
          "Player Abilities 0x39 presente al login PRIMA dei chunk "
          f"(chunks_seen={ab_login['chunks'] if ab_login else 'assente'}, "
          f"flags={hex(ab_login['flags']) if ab_login else 'assente'})")

    add_self = self_add_event(st_a)
    check(add_self is not None and add_self["chunks"] == 0,
          "Player Info Update 0x3F ADD_PLAYER|UPDATE_GAME_MODE per self PRIMA dei chunk "
          f"(chunks_seen={add_self['chunks'] if add_self else 'assente'})")
    if add_self is not None:
        print(f"    add_player self: action=0x{add_self['action']:02X} "
              f"gm={entry_gm(add_self['entries'], SON_UUID_HEX)}")

    # Risposta a cs_changeGamemode creative
    upd1 = first_event(
        st_a, "player_info",
        lambda e: (e["action"] & 0x04) and
        any(u == SON_UUID_HEX and gm == 1 for u, gm in e["entries"]),
        after=change_pkt)
    check(upd1 is not None,
          "cs_changeGamemode creative: Player Info Update 0x3F (action 0x04, self, gm=1)")
    ge1 = first_event(st_a, "game_event",
                      lambda e: e["event"] == 3 and e["value"] == 1.0,
                      after=change_pkt)
    check(ge1 is not None,
          "cs_changeGamemode creative: Game Event 0x22 event=3 val=1.0")
    ab1 = first_event(st_a, "abilities", lambda e: e["flags"] == 0x0D,
                      after=change_pkt)
    check(ab1 is not None,
          "cs_changeGamemode creative: Player Abilities 0x39 flags=0x0D")
    check(add_self is not None and upd1 is not None and
          add_self["pkt"] < upd1["pkt"],
          "0x3F ADD_PLAYER ricevuto PRIMA di 0x3F UPDATE_GAME_MODE")

    # ================= [B] =================
    print("[B] Riconnessione SonOfTest: persistenza gamemode creative")
    try:
        s_son.close()
    except OSError:
        pass
    time.sleep(0.5)
    s_son2, c_son2, st_b, info_b = raw_login(port, proc, SON_NAME, SON_UUID)
    socks.append(s_son2)
    check(info_b["uuid"] == SON_UUID,
          "secondo login SonOfTest: Login Success stesso UUID")
    drain_login(c_son2, st_b)
    add2 = self_add_event(st_b)
    gm2 = entry_gm(add2["entries"], SON_UUID_HEX) if add2 else None
    check(add2 is not None and gm2 == 1,
          f"secondo login: 0x3F ADD_PLAYER|UPDATE_GAME_MODE gm=1 (trovato {gm2})")
    pre_ab2 = [e for e in st_b.events
               if e["kind"] == "abilities" and e["chunks"] == 0]
    check(bool(pre_ab2) and all(e["flags"] == 0x0D for e in pre_ab2),
          "secondo login: Player Abilities 0x39 flags=0x0D prima dei chunk "
          f"(trovato {[hex(e['flags']) for e in pre_ab2]})")
    print(f"    Login (play) secondo login: gamemode={st_b.login_gamemode}")

    # ================= [C] =================
    print("[C] Respawn (cs_clientStatus Perform Respawn): permessi e abilities mantenuti")
    mark_c = st_b.pkt_count
    c_son2.send_packet(0x0B, bot.varint(0))
    pump(c_son2, st_b,
         lambda s: any(e["kind"] == "respawn" and e["pkt"] > mark_c for e in s.events) and
         sum(1 for e in s.events
             if e["kind"] == "sync_pos" and e["pkt"] > mark_c) >= 2,
         30.0)
    resp = first_event(st_b, "respawn", after=mark_c)
    check(resp is not None,
          "Respawn 0x4B ricevuto dopo cs_clientStatus 0x0B (Perform Respawn)")
    if resp is not None:
        pump(c_son2, st_b,
             lambda s: first_event(
                 s, "entity_event",
                 lambda e: e["entity_id"] == s.login_entity_id and e["status"] == 28,
                 after=resp["pkt"]) is not None and
             first_event(s, "abilities", after=resp["pkt"]) is not None,
             1.5)
    ee_resp = first_event(
        st_b, "entity_event",
        lambda e: e["entity_id"] == st_b.login_entity_id and e["status"] == 28,
        after=(resp["pkt"] if resp else mark_c))
    check(ee_resp is not None,
          "dopo Respawn: Entity Event 0x1E entity_id=self status=28 (permessi OP mantenuti)")
    ab_resp = first_event(st_b, "abilities", lambda e: e["flags"] == 0x0D,
                          after=(resp["pkt"] if resp else mark_c))
    check(ab_resp is not None,
          "dopo Respawn: Player Abilities 0x39 flags=0x0D (coerenti con creative)")

    # ================= [D] =================
    print("[D] LvTwoBot:2 in ops.txt a caldo, Declare Commands, /op rifiutato, /deop")
    ops_path = os.path.join(tmpdir, "ops.txt")
    existing = ""
    if os.path.exists(ops_path):
        with open(ops_path, "r", encoding="utf-8", errors="replace") as f:
            existing = f.read()
    ops_lines = []
    for raw in existing.splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            ops_lines.append(s)
    names_in_ops = {ln.split(":", 1)[0].strip().lower() for ln in ops_lines}
    if SON_NAME.lower() not in names_in_ops:
        ops_lines.append(SON_NAME)
    if LV2_NAME.lower() not in names_in_ops:
        ops_lines.append(f"{LV2_NAME}:2")
    with open(ops_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(ops_lines) + "\n")
    print(f"    ops.txt aggiornato a caldo: {ops_lines!r}")

    s_lv2, c_lv2, st_lv2, info_lv2 = raw_login(port, proc, LV2_NAME, LV2_UUID)
    socks.append(s_lv2)
    check(info_lv2["uuid"] == LV2_UUID, "LvTwoBot: Login Success stesso UUID")
    drain_login(c_lv2, st_lv2)
    eid2 = st_lv2.login_entity_id

    ev26 = first_event(st_lv2, "entity_event",
                       lambda e: e["entity_id"] == eid2 and e["status"] == 26)
    check(ev26 is not None,
          "LvTwoBot dopo reload ops.txt senza riavvio: Entity Event status=26 (livello 2)")
    ev28_lv2 = first_event(st_lv2, "entity_event",
                           lambda e: e["entity_id"] == eid2 and e["status"] == 28)
    check(ev28_lv2 is None,
          "LvTwoBot NON riceve Entity Event status=28 (non auto-OP livello 4)")

    cmd_ev = first_event(st_lv2, "commands")
    check(cmd_ev is not None, "LvTwoBot: Declare Commands 0x10 ricevuto")
    payload = cmd_ev["payload"] if cmd_ev else b""
    lits = command_literals(payload)
    if lits:
        print(f"    Declare Commands literal ({len(lits)}): {lits}")
    check(has_cmd_literal(payload, "gamemode"),
          "Declare Commands LvTwoBot contiene 'gamemode'")
    check(has_cmd_literal(payload, "help"),
          "Declare Commands LvTwoBot contiene 'help'")
    check(has_cmd_literal(payload, "msg"),
          "Declare Commands LvTwoBot contiene 'msg'")
    check(cmd_ev is not None and not has_cmd_literal(payload, "op"),
          "Declare Commands LvTwoBot NON contiene 'op' (richiede livello >= 3)")
    check(cmd_ev is not None and not has_cmd_literal(payload, "deop"),
          "Declare Commands LvTwoBot NON contiene 'deop' (richiede livello >= 3)")

    # F3+F4 spectator (3) consentito a livello 2
    mark_lv2 = st_lv2.pkt_count
    c_lv2.send_packet(0x04, bot.varint(3))
    pump(c_lv2, st_lv2,
         lambda s: any(e["kind"] == "chat" and e["text"] and "Gamemode 3" in e["text"]
                       for e in s.events if e["pkt"] > mark_lv2),
         5.0)
    upd3 = first_event(
        st_lv2, "player_info",
        lambda e: (e["action"] & 0x04) and
        any(u == LV2_UUID_HEX and gm == 3 for u, gm in e["entries"]),
        after=mark_lv2)
    check(upd3 is not None,
          "LvTwoBot (livello 2) cs_changeGamemode 3: 0x3F update_game_mode=3")
    ge3 = first_event(st_lv2, "game_event",
                      lambda e: e["event"] == 3 and e["value"] == 3.0,
                      after=mark_lv2)
    check(ge3 is not None,
          "LvTwoBot cs_changeGamemode 3: Game Event 3 val=3.0")
    ab3 = first_event(st_lv2, "abilities", lambda e: e["flags"] == 0x07,
                      after=mark_lv2)
    check(ab3 is not None,
          "LvTwoBot cs_changeGamemode 3: Player Abilities 0x39 flags=0x07")

    # /op Qualcuno rifiutato per livello 2
    mark_op = st_lv2.pkt_count
    send_command(c_lv2, "op Qualcuno")
    pump(c_lv2, st_lv2,
         lambda s: any(e["kind"] == "chat" and e["text"] and "Unknown command" in e["text"]
                       for e in s.events if e["pkt"] > mark_op),
         5.0)
    refused = first_event(st_lv2, "chat",
                          lambda e: e["text"] and "Unknown command" in e["text"],
                          after=mark_op)
    check(refused is not None,
          "LvTwoBot (livello 2): /op Qualcuno rifiutato (Unknown command)")
    check(not any(e["kind"] == "chat" and e["text"] and "Qualcuno is now OP" in e["text"]
                  for e in st_lv2.events if e["pkt"] > mark_op),
          "LvTwoBot: /op Qualcuno non ha promosso nessuno")
    with open(ops_path, "r", encoding="utf-8", errors="replace") as f:
        ops_after_refuse = f.read()
    check("qualcuno" not in ops_after_refuse.lower(),
          "ops.txt non contiene Qualcuno dopo il rifiuto")

    # /deop LvTwoBot e /deop SonOfTest da SonOfTest (livello 4)
    mark_d1 = st_b.pkt_count
    send_command(c_son2, "deop LvTwoBot")
    pump(c_son2, st_b,
         lambda s: any(e["kind"] == "chat" and e["text"] and
                       "LvTwoBot is no longer OP" in e["text"]
                       for e in s.events if e["pkt"] > mark_d1),
         5.0)
    chat_d1 = first_event(st_b, "chat",
                          lambda e: e["text"] and "LvTwoBot is no longer OP" in e["text"],
                          after=mark_d1)
    check(chat_d1 is not None, "SonOfTest (livello 4): /deop LvTwoBot eseguito")

    mark_d2 = st_b.pkt_count
    send_command(c_son2, "deop SonOfTest")
    pump(c_son2, st_b,
         lambda s: any(e["kind"] == "chat" and e["text"] and
                       "SonOfTest is no longer OP" in e["text"]
                       for e in s.events if e["pkt"] > mark_d2),
         5.0)
    chat_d2 = first_event(st_b, "chat",
                          lambda e: e["text"] and "SonOfTest is no longer OP" in e["text"],
                          after=mark_d2)
    check(chat_d2 is not None,
          "SonOfTest: /deop SonOfTest eseguito (nessun OP rimasto)")
    with open(ops_path, "r", encoding="utf-8", errors="replace") as f:
        ops_after_deop = f.read()
    check("sonoftest" not in ops_after_deop.lower() and
          "lvtowbot" not in ops_after_deop.lower(),
          f"ops.txt senza OP dopo i /deop (contenuto: {ops_after_deop.strip()!r})")

    # LateGuest: dopo OP rimossi deve avere livello 0, non auto-OP 28
    print("[D2] LateGuest dopo rimozione di tutti gli OP: livello 0, nessun auto-OP")
    s_late, c_late, st_late, info_late = raw_login(port, proc, LATE_NAME, LATE_UUID)
    socks.append(s_late)
    check(info_late["uuid"] == LATE_UUID, "LateGuest: Login Success stesso UUID")
    drain_login(c_late, st_late)
    eid_late = st_late.login_entity_id
    ev24 = first_event(st_late, "entity_event",
                       lambda e: e["entity_id"] == eid_late and e["status"] == 24)
    check(ev24 is not None,
          "LateGuest dopo OP rimossi: Entity Event status=24 (livello 0, NON auto-OP)")
    ev28_late = first_event(st_late, "entity_event",
                            lambda e: e["entity_id"] == eid_late and e["status"] == 28)
    check(ev28_late is None,
          "LateGuest NON riceve Entity Event status=28 (nessun auto-OP dopo /deop)")
    with open(ops_path, "r", encoding="utf-8", errors="replace") as f:
        ops_after_late = f.read()
    check("lateguest" not in ops_after_late.lower(),
          "ops.txt non viene ripopolato con LateGuest (nessun auto-OP)")


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--exe", default=os.path.normpath(
        os.path.join(here, "..", "dist", "bareiron.exe")))
    ap.add_argument("--port", type=int, default=25620)
    args = ap.parse_args()

    if args.port == 25565:
        print("Rifiuto: la porta 25565 e' il server live dell'utente; "
              "usare un'altra --port (default 25620).")
        return 1
    if not os.path.exists(args.exe):
        print(f"exe non trovato: {args.exe}")
        return 1

    socks = []
    try:
        with tempfile.TemporaryDirectory(prefix="bareiron-permslr-",
                                         ignore_cleanup_errors=True) as tmpdir:
            logpath = os.path.join(tmpdir, "server.log")
            logf = open(logpath, "wb")
            env = {**os.environ, "BAREIRON_PORT": str(args.port)}
            proc = subprocess.Popen([args.exe], cwd=tmpdir, env=env, stdout=logf,
                                    stderr=subprocess.STDOUT)
            print(f"server: {args.exe}\nworkdir temporaneo: {tmpdir}\n"
                  f"porta: {args.port} (PermsServer ~{args.port + 1000})")
            try:
                run_test(args.port, proc, tmpdir, socks)
            except bot.Fail as e:
                failures.append(str(e))
                print(f"  FAIL {e}")
            except Exception as e:
                import traceback
                traceback.print_exc()
                failures.append(f"eccezione: {e!r}")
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
                # Lascia al watchdog di PermsServer il tempo di uscire.
                time.sleep(0.9)
                logf.close()
                print("--- coda log server ---")
                try:
                    with open(logpath, "rb") as f:
                        print(f.read()[-2000:].decode("utf-8", "replace"))
                except OSError as e:
                    print(f"(log illeggibile: {e})")
    except Exception as e:
        import traceback
        traceback.print_exc()
        failures.append(f"errore avvio: {e!r}")

    if failures:
        print(f"PERMS/LOGIN/RESPAWN TEST FALLITO ({len(failures)} check)")
        return 1
    print("PERMS/LOGIN/RESPAWN TEST VERDE")
    return 0


if __name__ == "__main__":
    sys.exit(main())

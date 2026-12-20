import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

// PermsServer - servizio permessi nativo in Java per bareiron-win.
// Implementa il modello di permessi di Minecraft Java Edition:
//   - ops.json (formato vanilla: uuid, name, level 0..4, bypassesPlayerLimit)
//     + ops.txt legacy ("nome" oppure "nome:livello")
//   - livello di permesso 0..4 per giocatore (match per UUID o nome)
//   - flag abilities canoniche per gamemode (sopravvivenza/creativo/spettatore)
//   - livello minimo per comando (gamemode 2, op/deop 3, help/msg 0)
// Il server C lo avvia come processo figlio e lo interroga via TCP su 127.0.0.1.
// Protocollo (una riga per richiesta):
//   LEVEL <nome> <uuidhex>        -> LEVEL <0..4>
//   SETOP <nome> <uuidhex> <liv>  -> OK
//   ABILITY <gamemode>            -> ABILITY <flags>
//   CAN <livello> <azione>        -> CAN <0|1>
//   LIST                          -> LIST <count> [nome:livello ...]
//   QUIT                          -> BYE
// Watchdog: se il processo padre (pid passato come argv[1]) muore, esce.
public class PermsServer {

  static final class Op {
    String uuid = "";
    String name = "";
    int level = 4;
    boolean bypasses = false;
  }

  static final List<Op> ops = new ArrayList<>();
  static boolean autoDone = false;
  static final Object LOCK = new Object();

  // Stato su disco dell'ultimo caricamento/salvataggio fatto da noi:
  // se ops.txt/ops.json cambiano dall'esterno, reloadIfChanged() li rilegge.
  static boolean lastTxtExists = false;
  static long lastTxtMtime = 0L;
  static long lastTxtLen = -1L;
  static boolean lastJsonExists = false;
  static long lastJsonMtime = 0L;
  static long lastJsonLen = -1L;

  public static void main(String[] args) throws Exception {
    int port = args.length > 0 ? Integer.parseInt(args[0]) : 26565;
    long parent = args.length > 1 ? Long.parseLong(args[1]) : -1;
    loadAll();
    if (parent > 0) {
      Thread watchdog = new Thread(() -> {
        while (true) {
          try {
            Thread.sleep(700);
          } catch (InterruptedException e) {
            return;
          }
          boolean alive = ProcessHandle.of(parent).map(ProcessHandle::isAlive).orElse(false);
          if (!alive) Runtime.getRuntime().halt(0);
        }
      });
      watchdog.setDaemon(true);
      watchdog.start();
    }
    ServerSocket ss = new ServerSocket();
    ss.setReuseAddress(true);
    ss.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), port), 8);
    while (true) {
      final Socket s = ss.accept();
      // Un thread per connessione: il server C tiene aperta la sua per tutta
      // la vita del processo; senza thread una seconda connessione (diagnostica
      // o un client rimasto appeso) resterebbe in coda e bloccherebbe il C.
      Thread t = new Thread(() -> {
        try {
          handleClient(s);
        } catch (Exception e) {
          // connessione chiusa dal server C o errore di lettura: si resta in ascolto
        } finally {
          try { s.close(); } catch (Exception ignored) { }
        }
      });
      t.setDaemon(true);
      t.start();
    }
  }

  static void handleClient(Socket s) throws Exception {
    BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), StandardCharsets.UTF_8));
    PrintWriter out = new PrintWriter(new OutputStreamWriter(s.getOutputStream(), StandardCharsets.UTF_8), true);
    String line;
    while ((line = in.readLine()) != null) {
      line = line.trim();
      if (line.isEmpty()) continue;
      String resp;
      synchronized (LOCK) {
        resp = process(line.split(" "));
      }
      out.println(resp);
      out.flush();
      if (resp.equals("BYE")) break;
    }
  }

  static String process(String[] p) {
    try {
      if (p.length == 0) return "ERR";
      switch (p[0]) {
        case "LEVEL": {
          reloadIfChanged();
          String name = p.length > 1 ? p[1] : "";
          String uuid = p.length > 2 ? p[2] : "";
          Op o = find(uuid, name);
          if (o == null) {
            // Stessa regola del server storico: se non c'e' nessun OP
            // configurato, il primo giocatore che entra diventa OP (livello 4).
            if (!autoDone && ops.isEmpty() && !name.isEmpty()) {
              o = new Op();
              o.uuid = fmtUuid(uuid);
              o.name = name;
              o.level = 4;
              ops.add(o);
              autoDone = true;
              saveAll();
              return "LEVEL 4";
            }
            return "LEVEL 0";
          }
          return "LEVEL " + clamp(o.level);
        }
        case "SETOP": {
          if (p.length < 4) return "ERR";
          reloadIfChanged();
          String name = p[1];
          String uuid = p.length > 2 ? p[2] : "";
          int level = clamp(Integer.parseInt(p[3]));
          // Un SETOP valido (anche /deop a livello 0) disattiva per sempre
          // l'auto-OP del primo giocatore.
          autoDone = true;
          Op o = find(uuid, name);
          if (level <= 0) {
            if (o != null) ops.remove(o);
          } else {
            if (o == null) {
              o = new Op();
              o.uuid = fmtUuid(uuid);
              o.name = name;
              ops.add(o);
            }
            o.level = level;
            if (name != null && !name.isEmpty()) o.name = name;
            String nu = normUuid(uuid);
            if (!nu.isEmpty() && !isZero(nu)) o.uuid = fmtUuid(uuid);
          }
          saveAll();
          return "OK";
        }
        case "ABILITY": {
          int gm = p.length > 1 ? Integer.parseInt(p[1]) : 0;
          return "ABILITY " + abilities(gm);
        }
        case "CAN": {
          reloadIfChanged();
          int lvl = p.length > 1 ? Integer.parseInt(p[1]) : 0;
          String action = p.length > 2 ? p[2] : "";
          return "CAN " + (lvl >= minLevel(action) ? 1 : 0);
        }
        case "LIST": {
          reloadIfChanged();
          StringBuilder sb = new StringBuilder("LIST ").append(ops.size());
          for (Op o : ops) {
            sb.append(' ').append(o.name.isEmpty() ? "_" : o.name).append(':').append(clamp(o.level));
          }
          return sb.toString();
        }
        case "QUIT":
          return "BYE";
        default:
          return "ERR";
      }
    } catch (Exception e) {
      return "ERR";
    }
  }

  static int clamp(int v) {
    return Math.max(0, Math.min(4, v));
  }

  // Livelli minimi come nel server Java vanilla (permission level).
  static int minLevel(String action) {
    switch (action) {
      case "help":
      case "msg":
        return 0;
      case "gamemode":
      case "change_gamemode":
        return 2;
      case "op":
      case "deop":
        return 3;
      default:
        return 2;
    }
  }

  // Flag PlayerAbilities del client vanilla:
  // 0x01 invulnerabile, 0x02 volo attivo, 0x04 volo consentito, 0x08 creativo.
  static int abilities(int gamemode) {
    switch (gamemode) {
      case 1: return 0x0D; // creativo: invulnerabile + volo consentito + creativo
      case 3: return 0x07; // spettatore: invulnerabile + volo attivo + volo consentito
      default: return 0x00; // sopravvivenza / avventura
    }
  }

  static String normUuid(String u) {
    return u == null ? "" : u.replace("-", "").toLowerCase(Locale.ROOT);
  }

  static boolean isZero(String nu) {
    for (int i = 0; i < nu.length(); i++) {
      if (nu.charAt(i) != '0') return false;
    }
    return true;
  }

  static Op find(String uuid, String name) {
    String nu = normUuid(uuid);
    if (!nu.isEmpty() && !isZero(nu)) {
      for (Op o : ops) {
        if (nu.equals(normUuid(o.uuid))) return o;
      }
    }
    if (name != null && !name.isEmpty()) {
      for (Op o : ops) {
        if (o.name.equalsIgnoreCase(name)) return o;
      }
    }
    return null;
  }

  static String fmtUuid(String hex) {
    String h = normUuid(hex);
    if (h.isEmpty() || isZero(h)) return "00000000-0000-0000-0000-000000000000";
    StringBuilder sb = new StringBuilder();
    for (int i = 0; i < 32; i++) {
      if (i == 8 || i == 12 || i == 16 || i == 20) sb.append('-');
      sb.append(i < h.length() ? h.charAt(i) : '0');
    }
    return sb.toString();
  }

  // ---------------- persistenza ----------------

  // Registra lo stato corrente di ops.txt/ops.json su disco, cosi' i nostri
  // stessi salvataggi non vengono scambiati per modifiche esterne.
  static void refreshStamps() {
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.txt");
      lastTxtExists = java.nio.file.Files.exists(p);
      if (lastTxtExists) {
        lastTxtMtime = java.nio.file.Files.getLastModifiedTime(p).toMillis();
        lastTxtLen = java.nio.file.Files.size(p);
      } else {
        lastTxtMtime = 0L;
        lastTxtLen = 0L;
      }
    } catch (Exception ignored) { }
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.json");
      lastJsonExists = java.nio.file.Files.exists(p);
      if (lastJsonExists) {
        lastJsonMtime = java.nio.file.Files.getLastModifiedTime(p).toMillis();
        lastJsonLen = java.nio.file.Files.size(p);
      } else {
        lastJsonMtime = 0L;
        lastJsonLen = 0L;
      }
    } catch (Exception ignored) { }
  }

  // Hot-reload: se ops.txt o ops.json sono stati creati/modificati/cancellati
  // dall'esterno rispetto all'ultimo caricamento/salvataggio, rilegge da disco
  // senza toccare autoDone.
  static synchronized void reloadIfChanged() {
    boolean txtExists = false, jsonExists = false;
    long txtMtime = 0L, txtLen = 0L, jsonMtime = 0L, jsonLen = 0L;
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.txt");
      txtExists = java.nio.file.Files.exists(p);
      if (txtExists) {
        txtMtime = java.nio.file.Files.getLastModifiedTime(p).toMillis();
        txtLen = java.nio.file.Files.size(p);
      }
    } catch (Exception ignored) { }
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.json");
      jsonExists = java.nio.file.Files.exists(p);
      if (jsonExists) {
        jsonMtime = java.nio.file.Files.getLastModifiedTime(p).toMillis();
        jsonLen = java.nio.file.Files.size(p);
      }
    } catch (Exception ignored) { }
    boolean changed = txtExists != lastTxtExists || jsonExists != lastJsonExists
        || (txtExists && (txtMtime != lastTxtMtime || txtLen != lastTxtLen))
        || (jsonExists && (jsonMtime != lastJsonMtime || jsonLen != lastJsonLen));
    if (changed) loadAll();
  }

  static void loadAll() {
    ops.clear();
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.json");
      if (java.nio.file.Files.exists(p)) {
        String text = new String(java.nio.file.Files.readAllBytes(p), StandardCharsets.UTF_8);
        parseJson(text);
      }
    } catch (Exception ignored) { }
    try {
      java.nio.file.Path p = java.nio.file.Paths.get("ops.txt");
      if (java.nio.file.Files.exists(p)) {
        for (String raw : java.nio.file.Files.readAllLines(p, StandardCharsets.UTF_8)) {
          String s = raw.trim();
          if (s.isEmpty() || s.startsWith("#")) continue;
          String name = s;
          int level = 4;
          int colon = s.indexOf(':');
          if (colon >= 0) {
            name = s.substring(0, colon).trim();
            try {
              level = clamp(Integer.parseInt(s.substring(colon + 1).trim()));
            } catch (Exception e) {
              level = 4;
            }
          }
          if (name.isEmpty()) continue;
          if (level <= 0) {
            // name:0 in ops.txt equivale a non essere OP.
            Op ex = find("", name);
            if (ex != null) ops.remove(ex);
            continue;
          }
          if (find("", name) == null) {
            Op o = new Op();
            o.name = name;
            o.level = level;
            ops.add(o);
          }
        }
      }
    } catch (Exception ignored) { }
    // Se esiste gia' almeno un OP configurato, l'auto-OP del primo giocatore
    // non deve piu' scattare. Se ops.txt/ops.json sono vuoti all'avvio,
    // autoDone resta false e il primo login diventa OP livello 4.
    if (!ops.isEmpty()) autoDone = true;
    refreshStamps();
  }

  static void saveAll() {
    try {
      StringBuilder j = new StringBuilder();
      j.append("[\n");
      for (int i = 0; i < ops.size(); i++) {
        Op o = ops.get(i);
        j.append("  {\n");
        j.append("    \"uuid\": \"").append(escape(o.uuid.isEmpty() ? "00000000-0000-0000-0000-000000000000" : o.uuid)).append("\",\n");
        j.append("    \"name\": \"").append(escape(o.name)).append("\",\n");
        j.append("    \"level\": ").append(clamp(o.level)).append(",\n");
        j.append("    \"bypassesPlayerLimit\": ").append(o.bypasses).append("\n");
        j.append("  }").append(i + 1 < ops.size() ? ",\n" : "\n");
      }
      j.append("]\n");
      java.nio.file.Files.write(java.nio.file.Paths.get("ops.json"), j.toString().getBytes(StandardCharsets.UTF_8));
      // Compatibilita': ops.txt legacy (nome per livello 4, nome:livello per 1..3).
      StringBuilder t = new StringBuilder();
      for (Op o : ops) {
        if (o.name.isEmpty()) continue;
        int lv = clamp(o.level);
        if (lv <= 0) continue;
        t.append(lv == 4 ? o.name : o.name + ":" + lv).append("\n");
      }
      java.nio.file.Files.write(java.nio.file.Paths.get("ops.txt"), t.toString().getBytes(StandardCharsets.UTF_8));
    } catch (Exception ignored) { }
    refreshStamps();
  }

  static String escape(String s) {
    if (s == null) return "";
    StringBuilder sb = new StringBuilder();
    for (int i = 0; i < s.length(); i++) {
      char c = s.charAt(i);
      if (c == '"' || c == '\\') sb.append('\\').append(c);
      else if (c < 0x20) sb.append(String.format("\\u%04x", (int) c));
      else sb.append(c);
    }
    return sb.toString();
  }

  static void parseJson(String text) {
    int i = 0;
    int n = text.length();
    while (i < n) {
      int b = text.indexOf('{', i);
      if (b < 0) break;
      int e = text.indexOf('}', b + 1);
      if (e < 0) break;
      String body = text.substring(b + 1, e);
      i = e + 1;
      Op o = new Op();
      int j = 0;
      while (j < body.length()) {
        int q1 = body.indexOf('"', j);
        if (q1 < 0) break;
        String[] ks = readStr(body, q1);
        String key = ks[0];
        j = Integer.parseInt(ks[1]);
        int c = body.indexOf(':', j);
        if (c < 0) break;
        j = c + 1;
        while (j < body.length() && Character.isWhitespace(body.charAt(j))) j++;
        if (j >= body.length()) break;
        if (body.charAt(j) == '"') {
          String[] vs = readStr(body, j);
          String val = vs[0];
          j = Integer.parseInt(vs[1]);
          if (key.equals("uuid")) o.uuid = val;
          else if (key.equals("name")) o.name = val;
        } else {
          int st = j;
          while (j < body.length() && body.charAt(j) != ',' && !Character.isWhitespace(body.charAt(j))) j++;
          String val = body.substring(st, j);
          if (key.equals("level")) {
            try { o.level = clamp(Integer.parseInt(val.trim())); } catch (Exception ignored) { }
          } else if (key.equals("bypassesPlayerLimit")) {
            o.bypasses = val.trim().equals("true");
          }
        }
      }
      if (!o.name.isEmpty() || !isZero(normUuid(o.uuid))) {
        if (o.uuid.isEmpty()) o.uuid = "00000000-0000-0000-0000-000000000000";
        ops.add(o);
      }
    }
  }

  // Legge una stringa JSON a partire da s.charAt(q) == '"'.
  // Ritorna {valore, indice successivo alla chiusura}.
  static String[] readStr(String s, int q) {
    StringBuilder sb = new StringBuilder();
    int j = q + 1;
    while (j < s.length()) {
      char ch = s.charAt(j++);
      if (ch == '"') break;
      if (ch == '\\' && j < s.length()) {
        char e = s.charAt(j++);
        switch (e) {
          case 'n': sb.append('\n'); break;
          case 't': sb.append('\t'); break;
          case 'u':
            if (j + 4 <= s.length()) {
              try { sb.append((char) Integer.parseInt(s.substring(j, j + 4), 16)); } catch (Exception ignored) { }
              j += 4;
            }
            break;
          default: sb.append(e);
        }
      } else {
        sb.append(ch);
      }
    }
    return new String[]{ sb.toString(), String.valueOf(j) };
  }
}

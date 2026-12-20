#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <winsock2.h>
#include <windows.h>
#else
#include <unistd.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#endif

#include "perms.h"

// Permessi nativi in Java (M7): il server C non improvvisa piu' i permessi,
// li delega a PermsServer (JVM figlia) che implementa il modello di Minecraft
// Java Edition: ops.json (uuid/name/level 0..4), ops.txt legacy, flag
// abilities per gamemode e livelli minimi dei comandi.

#ifdef _WIN32
static SOCKET perms_sock = INVALID_SOCKET;
#else
static int perms_sock = -1;
#endif
static int perms_port = 0;
static int perms_ready = 0;

static void perms_close_sock (void) {
  #ifdef _WIN32
  if (perms_sock != INVALID_SOCKET) closesocket(perms_sock);
  perms_sock = INVALID_SOCKET;
  #else
  if (perms_sock >= 0) close(perms_sock);
  perms_sock = -1;
  #endif
  perms_ready = 0;
}

// Copia src in dst sostituendo ogni carattere <= ' ' con '_' (impedisce di
// iniettare newline o argomenti extra nel protocollo TCP verso PermsServer).
// Se src e' NULL o vuoto, dst diventa "_".
static void perms_sanitize (const char *src, char *dst, size_t dsize) {
  if (!dst || dsize == 0) return;
  if (!src) { dst[0] = '\0'; }
  else {
    size_t i = 0;
    for (; src[i] && i + 1 < dsize; i++) {
      unsigned char c = (unsigned char)src[i];
      dst[i] = (c <= ' ') ? '_' : (char)c;
    }
    dst[i] = '\0';
  }
  if (dst[0] == '\0' && dsize >= 2) {
    dst[0] = '_';
    dst[1] = '\0';
  }
}

// Riconnessione rapida a 127.0.0.1:perms_port (usata all'avvio delle query se
// il socket e' caduto e come retry singolo dopo un errore a meta' richiesta).
static int perms_try_connect (void) {
  if (perms_port <= 0 || perms_port > 65535) return 0;
  #ifdef _WIN32
  SOCKET s = socket(AF_INET, SOCK_STREAM, 0);
  if (s == INVALID_SOCKET) return 0;
  struct sockaddr_in addr;
  memset(&addr, 0, sizeof(addr));
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = htons((u_short)perms_port);
  if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
    closesocket(s);
    return 0;
  }
  DWORD tv = 3000;
  setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&tv, sizeof(tv));
  setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&tv, sizeof(tv));
  perms_sock = s;
  perms_ready = 1;
  return 1;
  #else
  int s = socket(AF_INET, SOCK_STREAM, 0);
  if (s < 0) return 0;
  struct sockaddr_in addr;
  memset(&addr, 0, sizeof(addr));
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = htons((u_short)perms_port);
  if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
    close(s);
    return 0;
  }
  struct timeval tv;
  tv.tv_sec = 3;
  tv.tv_usec = 0;
  setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
  setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
  perms_sock = s;
  perms_ready = 1;
  return 1;
  #endif
}

// Invia una riga e legge la risposta (protocollo testuale, una riga).
// Non chiude il socket: in caso di errore ritorna 0 e lascia gestire il retry.
static int perms_request_once (const char *req, char *resp, int rsize) {
  if (send(perms_sock, req, (int)strlen(req), 0) <= 0) return 0;
  int len = 0;
  while (len < rsize - 1) {
    char c;
    int r = recv(perms_sock, &c, 1, 0);
    if (r <= 0) return 0;
    if (c == '\n') break;
    if (c != '\r') resp[len++] = c;
  }
  resp[len] = '\0';
  return 1;
}

// Esegue una richiesta con auto-reconnect: se il socket non e' valido prova a
// riconnettere; se send/recv fallisce a meta', chiude e ritenta una sola volta.
static int perms_request (const char *req, char *resp, int rsize) {
  #ifdef _WIN32
  if (perms_sock == INVALID_SOCKET && perms_port > 0) perms_try_connect();
  if (perms_sock == INVALID_SOCKET) return 0;
  #else
  if (perms_sock < 0 && perms_port > 0) perms_try_connect();
  if (perms_sock < 0) return 0;
  #endif
  if (perms_request_once(req, resp, rsize)) return 1;
  perms_close_sock();
  if (perms_try_connect() && perms_request_once(req, resp, rsize)) return 1;
  perms_close_sock();
  return 0;
}

static void perms_uuid_hex (const uint8_t uuid[16], char hex[33]) {
  static const char digits[] = "0123456789abcdef";
  for (int i = 0; i < 16; i++) {
    hex[i * 2] = digits[(uuid[i] >> 4) & 15];
    hex[i * 2 + 1] = digits[uuid[i] & 15];
  }
  hex[32] = '\0';
}

#ifdef _WIN32
// Una porta e' libera se possiamo fare bind su 127.0.0.1:porta. Un vecchio
// PermsServer (watchdog ~700ms dopo la morte del padre) puo' ancora tenerla
// occupata: non dobbiamo agganciarci a lui, che sta per morire.
static int perms_port_is_free (int port) {
  struct sockaddr_in addr;
  memset(&addr, 0, sizeof(addr));
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = htons((u_short)port);
  // Su Windows SO_REUSEADDR (usato da PermsServer) permette il bind anche
  // se un altro processo e' gia' in ascolto: quindi prima di dichiarare
  // libera la porta proviamo a connetterci. Se connect riesce c'e' un
  // vecchio PermsServer vivo -> porta occupata.
  SOCKET c = socket(AF_INET, SOCK_STREAM, 0);
  if (c != INVALID_SOCKET) {
    int rc = connect(c, (struct sockaddr *)&addr, sizeof(addr));
    closesocket(c);
    if (rc == 0) return 0;
  }
  SOCKET s = socket(AF_INET, SOCK_STREAM, 0);
  if (s == INVALID_SOCKET) return 0;
  int ok = (bind(s, (struct sockaddr *)&addr, sizeof(addr)) == 0);
  closesocket(s);
  return ok;
}
#endif

int perms_start (int server_port) {
  if (perms_ready) return 1;
  const char *envp = getenv("BAREIRON_PERMS_PORT");
  if (envp && atoi(envp) > 0 && atoi(envp) < 65536) perms_port = atoi(envp);
  else perms_port = server_port + 1000;
  if (perms_port > 65535) perms_port = server_port - 1000;
  if (perms_port <= 0 || perms_port > 65535) return 0;

#ifdef _WIN32
  // Scansione verso l'alto finche' troviamo una porta libera: saltiamo
  // eventuali PermsServer stale di un'esecuzione precedente.
  int found_free = 0;
  for (int off = 0; off < 64; off++) {
    int cand = perms_port + off;
    if (cand > 65535) break;
    if (perms_port_is_free(cand)) { perms_port = cand; found_free = 1; break; }
  }
  if (!found_free) {
    printf("Perms: nessuna porta libera per il PermsServer, fallback legacy ops.txt\n");
    return 0;
  }
  // Trova java.exe: JAVA_HOME\bin\java.exe oppure "java" dal PATH.
  char java_exe[MAX_PATH];
  java_exe[0] = '\0';
  const char *jh = getenv("JAVA_HOME");
  if (jh && *jh) {
    snprintf(java_exe, sizeof(java_exe), "%s\\bin\\java.exe", jh);
    if (GetFileAttributesA(java_exe) == INVALID_FILE_ATTRIBUTES) java_exe[0] = '\0';
  }
  if (!java_exe[0]) strcpy(java_exe, "java");

  // Cartella classi: <cartella exe>\perms (dist\perms per dist\bareiron.exe).
  char perms_dir[MAX_PATH];
  char exe_path[MAX_PATH];
  if (GetModuleFileNameA(NULL, exe_path, MAX_PATH) > 0) {
    char *slash = strrchr(exe_path, '\\');
    if (slash) { *slash = '\0'; snprintf(perms_dir, sizeof(perms_dir), "%s\\perms", exe_path); }
    else strcpy(perms_dir, "perms");
  } else strcpy(perms_dir, "perms");

  char cmdline[2048];
  snprintf(cmdline, sizeof(cmdline),
    "\"%s\" -Xms8m -Xmx32m -XX:TieredStopAtLevel=1 -Dfile.encoding=UTF-8 -cp \"%s\" PermsServer %d %lu",
    java_exe, perms_dir, perms_port, (unsigned long)GetCurrentProcessId());

  SECURITY_ATTRIBUTES sa;
  memset(&sa, 0, sizeof(sa));
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;
  HANDLE nul = CreateFileA("NUL", GENERIC_READ | GENERIC_WRITE,
    FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
  STARTUPINFOA si;
  memset(&si, 0, sizeof(si));
  si.cb = sizeof(si);
  si.dwFlags = STARTF_USESTDHANDLES;
  si.hStdInput = nul;
  si.hStdOutput = nul;
  si.hStdError = nul;
  PROCESS_INFORMATION pi;
  memset(&pi, 0, sizeof(pi));
  BOOL created = CreateProcessA(NULL, cmdline, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi);
  if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);
  if (created) {
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
  }

  // Attende che la JVM sia in ascolto (max ~4 secondi).
  for (int attempt = 0; attempt < 250; attempt++) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, 0);
    if (s == INVALID_SOCKET) break;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((u_short)perms_port);
    if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
      DWORD tv = 3000;
      setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&tv, sizeof(tv));
      setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&tv, sizeof(tv));
      perms_sock = s;
      perms_ready = 1;
      char resp[64];
      if (perms_request("CAN 0 help\n", resp, sizeof(resp)) && !strncmp(resp, "CAN ", 4)) {
        printf("Perms: Java PermsServer attivo su 127.0.0.1:%d\n", perms_port);
        return 1;
      }
      break;
    }
    closesocket(s);
    Sleep(16);
  }
#endif

  perms_close_sock();
  printf("Perms: Java PermsServer non disponibile, fallback legacy ops.txt\n");
  return 0;
}

// Confronto nomi case-insensitive (ASCII) per il fallback ops.txt.
static int perms_lower (int c) {
  if (c >= 'A' && c <= 'Z') return c - 'A' + 'a';
  return c;
}

static int perms_name_eq_n (const char *a, size_t alen, const char *b) {
  size_t blen = strlen(b);
  if (alen != blen) return 0;
  for (size_t i = 0; i < alen; i++) {
    if (perms_lower((unsigned char)a[i]) != perms_lower((unsigned char)b[i])) return 0;
  }
  return 1;
}

// Fallback C diretto su ops.txt quando PermsServer non risponde:
// supporta "Nome" (livello 4) e "Nome:livello" (0..4), ignora righe vuote,
// commenti '#' e whitespace. Ritorna -1 se il nome non e' elencato.
static int perms_ops_txt_level (const char *name) {
  if (!name || !*name) return -1;
  FILE *f = fopen("ops.txt", "rb");
  if (!f) return -1;
  char line[256];
  int found = -1;
  while (fgets(line, sizeof(line), f)) {
    char *s = line;
    while (*s == ' ' || *s == '\t' || *s == '\r' || *s == '\n') s++;
    size_t len = strlen(s);
    while (len > 0 && (s[len - 1] == ' ' || s[len - 1] == '\t' || s[len - 1] == '\r' || s[len - 1] == '\n')) {
      s[--len] = '\0';
    }
    if (len == 0 || s[0] == '#') continue;
    char *colon = strchr(s, ':');
    char *name_end = colon ? colon : s + len;
    while (name_end > s && (name_end[-1] == ' ' || name_end[-1] == '\t')) name_end--;
    size_t nlen = (size_t)(name_end - s);
    if (!perms_name_eq_n(s, nlen, name)) continue;
    int level = 4;
    if (colon) {
      char *lv = colon + 1;
      while (*lv == ' ' || *lv == '\t') lv++;
      level = atoi(lv);
      if (level < 0) level = 0;
      if (level > 4) level = 4;
    }
    found = level;
    break;
  }
  fclose(f);
  return found;
}

int perms_level (const char *name, const uint8_t uuid[16]) {
  char hex[33];
  perms_uuid_hex(uuid, hex);
  char sname[64], suuid[40];
  perms_sanitize(name, sname, sizeof(sname));
  perms_sanitize(hex, suuid, sizeof(suuid));
  char req[160], resp[64];
  snprintf(req, sizeof(req), "LEVEL %s %s\n", sname, suuid);
  if (perms_request(req, resp, sizeof(resp))) {
    if (!strncmp(resp, "LEVEL ", 6)) {
      int lvl = atoi(resp + 6);
      if (lvl < 0) lvl = 0;
      if (lvl > 4) lvl = 4;
      return lvl;
    }
  }
  return perms_ops_txt_level(name);
}

int perms_set_op (const char *name, const uint8_t uuid[16], int level) {
  char hex[33];
  perms_uuid_hex(uuid, hex);
  char sname[64], suuid[40];
  perms_sanitize(name, sname, sizeof(sname));
  perms_sanitize(hex, suuid, sizeof(suuid));
  char req[192], resp[64];
  snprintf(req, sizeof(req), "SETOP %s %s %d\n", sname, suuid, level);
  if (!perms_request(req, resp, sizeof(resp))) return -1;
  return strcmp(resp, "OK") == 0 ? 0 : -1;
}

int perms_abilities (int gamemode) {
  char req[64], resp[64];
  snprintf(req, sizeof(req), "ABILITY %d\n", gamemode);
  if (!perms_request(req, resp, sizeof(resp))) return -1;
  if (strncmp(resp, "ABILITY ", 8)) return -1;
  return atoi(resp + 8);
}

int perms_can (int level, const char *action) {
  char saction[64];
  perms_sanitize(action, saction, sizeof(saction));
  char req[128], resp[64];
  snprintf(req, sizeof(req), "CAN %d %s\n", level, saction);
  if (!perms_request(req, resp, sizeof(resp))) return -1;
  if (strncmp(resp, "CAN ", 4)) return -1;
  return atoi(resp + 4);
}

int perms_available (void) {
  return perms_ready;
}

void perms_stop (void) {
  if (perms_ready) {
    char resp[64];
    perms_request("QUIT\n", resp, sizeof(resp));
  }
  perms_close_sock();
}

#ifndef H_PERMS
#define H_PERMS

#include <stdint.h>

// Permessi nativi Java: il server avvia PermsServer (JVM) come figlio e lo
// interroga su 127.0.0.1 (porta server+1000, override BAREIRON_PERMS_PORT).
// Le funzioni ritornano -1 se il servizio non e' disponibile (fallback legacy).
int perms_start (int server_port);
int perms_level (const char *name, const uint8_t uuid[16]);
int perms_set_op (const char *name, const uint8_t uuid[16], int level);
int perms_abilities (int gamemode);
int perms_can (int level, const char *action);
int perms_available (void);
void perms_stop (void);

#endif

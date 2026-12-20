#ifndef H_WIN_COMPAT
#define H_WIN_COMPAT

/* Shim di porting Windows per bareiron-win: sostituisce <unistd.h> fuori da ESP.
 * Su _WIN32 espone Winsock e mappa close() su closesocket(). */
#ifdef _WIN32
  #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
  #endif
  #include <winsock2.h>
  #include <ws2tcpip.h>
  #include <windows.h>
  #define close(fd) closesocket(fd)
  #ifdef _MSC_VER
    typedef SSIZE_T ssize_t;
  #endif
#else
  #include <unistd.h>
#endif

#endif

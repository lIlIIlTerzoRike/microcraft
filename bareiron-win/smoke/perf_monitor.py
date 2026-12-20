#!/usr/bin/env python3
"""Monitor prestazioni per bareiron.exe: campiona RAM, CPU e storage
del processo server a intervalli e li appende a un CSV (flush a ogni riga).

RAM: working set + private usage via psapi.GetProcessMemoryInfo.
CPU: % su un core da GetProcessTimes (kernel+user), delta dall'ultimo campione.
Storage: byte di world.bin + phantom.bin nella cwd del server e spazio libero
sul disco. Si ferma da solo quando il processo server termina.

Uso: python smoke/perf_monitor.py --pid PID [--interval 5]
     [--log perf/perf-log.csv] [--storage-dir .]
"""
import argparse
import ctypes
import csv
import os
import shutil
import sys
import time
from datetime import datetime

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = ([("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32)] +
                [(n, ctypes.c_size_t) for n in (
                    "PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")])


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32),
                ("dwHighDateTime", ctypes.c_uint32)]

    def to_seconds(self):
        return ((self.dwHighDateTime << 32) | self.dwLowDateTime) / 1e7


def mem_bytes(handle):
    pm = PROCESS_MEMORY_COUNTERS_EX()
    pm.cb = ctypes.sizeof(pm)
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(
        handle, ctypes.byref(pm), pm.cb)
    return (pm.WorkingSetSize, pm.PrivateUsage) if ok else (None, None)


def cpu_seconds(handle):
    creation, exit_, kernel, user = (FILETIME(), FILETIME(),
                                     FILETIME(), FILETIME())
    ok = ctypes.windll.kernel32.GetProcessTimes(
        handle, ctypes.byref(creation), ctypes.byref(exit_),
        ctypes.byref(kernel), ctypes.byref(user))
    if not ok:
        return None
    return kernel.to_seconds() + user.to_seconds()


def is_alive(handle):
    code = ctypes.c_uint32()
    if not ctypes.windll.kernel32.GetExitCodeProcess(
            handle, ctypes.byref(code)):
        return False
    return code.value == STILL_ACTIVE


def storage_bytes(directory):
    total = 0
    for name in ("world.bin", "phantom.bin"):
        path = os.path.join(directory, name)
        if os.path.exists(path):
            total += os.path.getsize(path)
    return total


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    default_root = os.path.normpath(os.path.join(here, ".."))
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--log", default=os.path.join(
        default_root, "perf", "perf-log.csv"))
    ap.add_argument("--storage-dir", default=default_root)
    args = ap.parse_args()

    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(
        PROCESS_QUERY_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION,
        False, args.pid)
    if not handle:
        print(f"impossibile aprire il processo {args.pid}")
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(args.log)), exist_ok=True)
    new_file = not os.path.exists(args.log)
    f = open(args.log, "a", newline="")
    w = csv.writer(f)
    if new_file:
        w.writerow(["timestamp", "pid", "cpu_pct_1core", "working_set_mb",
                    "private_mb", "storage_world_mb", "disk_free_gb"])
        f.flush()

    prev_cpu = cpu_seconds(handle)
    prev_t = time.monotonic()
    try:
        while is_alive(handle):
            time.sleep(args.interval)
            now = time.monotonic()
            cur_cpu = cpu_seconds(handle)
            cpu_pct = ""
            if cur_cpu is not None and prev_cpu is not None and now > prev_t:
                cpu_pct = f"{100.0 * (cur_cpu - prev_cpu) / (now - prev_t):.1f}"
            prev_cpu, prev_t = cur_cpu, now
            ws, priv = mem_bytes(handle)
            stored = storage_bytes(args.storage_dir)
            try:
                free_gb = shutil.disk_usage(args.storage_dir).free / 1e9
            except OSError:
                free_gb = ""
            w.writerow([
                datetime.now().isoformat(timespec="seconds"),
                args.pid,
                cpu_pct,
                f"{ws / 1048576:.2f}" if ws else "",
                f"{priv / 1048576:.2f}" if priv else "",
                f"{stored / 1048576:.3f}",
                f"{free_gb:.1f}" if free_gb != "" else "",
            ])
            f.flush()
    finally:
        f.close()
        k32.CloseHandle(handle)
    print("processo server terminato, monitor fermato")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""How long the exe takes to show its start-up picture and its window (2026-11-10).

    python tools/measure_startup.py <exe> [runs=3] [--shot picture.png] [--in-place]

Each run copies the exe into a fresh temp folder with a settings.json beside it (update
check off, Korean), points HTTP(S)_PROXY at a dead port (global rule 8: the real server is
never reached), and sends TEMP/TMP to that folder so a _MEI* left by a kill stays there and
goes with it. A fresh copy is what a person gets right after downloading: Windows Defender
scans the whole 35 MB before it may run, which is most of that first start. --in-place runs
the file where it is (its settings.json is written beside it, so not on the person's own
exe): the second start and later. Only windows of the exe's own process family are looked
at, so a window the person has open does not count.

A visible window without a title bar (WS_CAPTION) is the start-up picture; the window whose
title is the app title in one of the four languages is the program. "Taskbar" counts visible,
unowned, non-tool windows: the picture and the window must never make two.

The window is closed with WM_CLOSE as soon as it is up, while the heavy modules may still be
loading in the background, and the exit code and the time to close are reported.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
user32.SetProcessDPIAware()
GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_CAPTION, WS_EX_TOOLWINDOW = 0x00C00000, 0x00000080
GW_OWNER, WM_CLOSE = 4, 0x0010
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindow.restype = wintypes.HWND
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

TITLES = set()
for _lang in ("ko", "en", "zh-CN", "ja"):
    with open(os.path.join(ROOT, "lang", f"{_lang}.json"), encoding="utf-8") as _f:
        TITLES.add(json.load(_f)["app_title"])


class PE(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def family(root_pid: int) -> set[int]:
    """root_pid and every descendant (a onefile exe runs a child process)."""
    snap = kernel32.CreateToolhelp32Snapshot(2, 0)
    pe = PE()
    pe.dwSize = ctypes.sizeof(PE)
    parents = {}
    ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
    while ok:
        parents[pe.th32ProcessID] = pe.th32ParentProcessID
        ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    kernel32.CloseHandle(snap)
    found = {root_pid}
    grew = True
    while grew:
        grew = False
        for pid, parent in parents.items():
            if parent in found and pid not in found:
                found.add(pid)
                grew = True
    return found


def windows_of(pids: set[int]) -> list[dict]:
    out = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            out.append(dict(hwnd=hwnd, title=buf.value, pid=pid.value,
                            caption=(style & WS_CAPTION) == WS_CAPTION,
                            taskbar=not (ex & WS_EX_TOOLWINDOW) and not user32.GetWindow(hwnd, GW_OWNER),
                            size=(r.right - r.left, r.bottom - r.top)))
        return True

    user32.EnumWindows(cb, 0)
    return out


def shot(hwnd, path: str) -> None:
    """What is really on screen (the picture is a DPI-unaware window, PrintWindow would scale it wrong)."""
    from PIL import ImageGrab

    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    ImageGrab.grab((r.left, r.top, r.right, r.bottom), all_screens=True).save(path)


def offline_env(root: str) -> dict:
    dead = "http://127.0.0.1:9"
    env = dict(os.environ, HTTPS_PROXY=dead, HTTP_PROXY=dead, https_proxy=dead, http_proxy=dead,
               TEMP=os.path.join(root, "tmp"), TMP=os.path.join(root, "tmp"))
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    return env


def measure(exe: str, shot_path: str | None = None, limit: float = 60.0, in_place: bool = False) -> dict:
    """in_place: run the exe where it is (its settings.json is written there) instead of a fresh
    copy, which Windows Defender scans in full on every run; this is the second start and later."""
    root = tempfile.mkdtemp(prefix="ecm_measure_")
    os.makedirs(os.path.join(root, "tmp"))
    if in_place:
        home, local = os.path.dirname(os.path.abspath(exe)), os.path.abspath(exe)
    else:
        home = os.path.join(root, "한글 폴더 with space")
        os.makedirs(home)
        local = os.path.join(home, os.path.basename(exe))
        shutil.copy2(exe, local)
    with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as f:
        json.dump({"lang": "ko", "update_check": False}, f)
    res = dict(splash=None, window=None, splash_gone=None, tasks_max=0, tasks_after=None, leftover=None,
               close_rc=None, close_s=None, mei=None)
    t0 = time.perf_counter()
    proc = subprocess.Popen([local], cwd=root, env=offline_env(root))
    try:
        pids = family(proc.pid)
        last_family = 0.0
        settled = None
        main_hwnd = None
        while time.perf_counter() - t0 < limit:
            now = time.perf_counter() - t0
            if now - last_family > 0.1:
                pids = family(proc.pid)
                last_family = now
            ws = windows_of(pids)
            plain = [w for w in ws if not w["caption"]]
            main = [w for w in ws if w["caption"] and w["title"] in TITLES]
            res["tasks_max"] = max(res["tasks_max"], sum(w["taskbar"] for w in ws))
            if plain and res["splash"] is None:
                res["splash"] = now
                res["splash_info"] = {k: plain[0][k] for k in ("title", "taskbar", "size")}
                if shot_path:
                    time.sleep(0.15)
                    shot(plain[0]["hwnd"], shot_path)
            if main and res["window"] is None:
                res["window"] = now
                settled = now
                main_hwnd = main[0]["hwnd"]
            if res["window"] is not None and not plain and res["splash_gone"] is None:
                res["splash_gone"] = now
            if settled is not None and now - settled > 1.5:        # the state 1.5 s after the window
                res["tasks_after"] = sum(w["taskbar"] for w in ws)
                res["leftover"] = len(plain)
                break
            time.sleep(0.01)
            if proc.poll() is not None:
                break
        if main_hwnd is not None:
            user32.PostMessageW(main_hwnd, WM_CLOSE, 0, 0)
            t1 = time.perf_counter()
            try:
                res["close_rc"] = proc.wait(timeout=20)
                res["close_s"] = time.perf_counter() - t1
            except subprocess.TimeoutExpired:
                res["close_rc"] = "timeout"
    finally:
        if proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        time.sleep(0.8)
        res["mei"] = len([d for d in os.listdir(os.path.join(root, "tmp")) if d.startswith("_MEI")])
        shutil.rmtree(root, ignore_errors=True)
    return res


def fmt(v) -> str:
    return f"{v:.2f}" if isinstance(v, float) else ("-" if v is None else str(v))


def main() -> int:
    args = sys.argv[1:]
    shot_path = None
    in_place = "--in-place" in args
    if in_place:
        args.remove("--in-place")
    if "--shot" in args:
        i = args.index("--shot")
        shot_path = args[i + 1]
        del args[i:i + 2]
    exe = args[0]
    n = int(args[1]) if len(args) > 1 else 3
    print(f"{exe}  ({os.path.getsize(exe) / 1024 / 1024:.1f} MB)  {'in place' if in_place else 'fresh copy each run'}")
    print("run | picture (s) | window (s) | picture gone (s) | taskbar max | taskbar after | picture left | close rc | close (s) | _MEI")
    rows = []
    for k in range(1, n + 1):
        r = measure(exe, shot_path if k == 1 else None, in_place=in_place)
        rows.append(r)
        print(f"{k} | {fmt(r['splash'])} | {fmt(r['window'])} | {fmt(r['splash_gone'])} | {r['tasks_max']} | "
              f"{fmt(r['tasks_after'])} | {fmt(r['leftover'])} | {fmt(r['close_rc'])} | {fmt(r['close_s'])} | {r['mei']}",
              flush=True)
        if r.get("splash_info"):
            print("   picture window:", r["splash_info"], flush=True)
    win = [r["window"] for r in rows if r["window"]]
    spl = [r["splash"] for r in rows if r["splash"]]
    if win:
        print(f"average: window {sum(win) / len(win):.2f} s" + (f" · picture {sum(spl) / len(spl):.2f} s" if spl else ""))
    bad = [r for r in rows if r["window"] is None or r["close_rc"] != 0 or r["mei"] or r["leftover"]
           or (r["tasks_max"] or 0) > 1]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

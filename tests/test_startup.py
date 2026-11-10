"""Start-up (2026-11-10): Pillow is loaded after the window, the start-up picture is closed once
the window is up, and a save made before Pillow has arrived waits for it.

Every test runs its probe in a fresh process: in this process Pillow is already imported (helpers
imports it), so "not loaded yet" cannot be seen here. A slow load is made with a finder in front
of sys.meta_path that sleeps on PIL.Image. The picture is a fake pyi_splash module, since only the
exe has the real one. Settings go to a temp folder (helpers), the network to a dead proxy.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

import helpers  # noqa: F401  (must come first)

HEAD = r'''
import json, os, sys, threading, time, types
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)
# not helpers: it imports Pillow itself, which would hide what is being measured here.
# The two things it does for every test are done by hand: settings in a temp folder,
# the new-version check answered offline (the network is also a dead proxy).
import i18n, update_check
i18n.SETTINGS_PATH = os.path.join(TMP, "settings.json")
update_check.fetch = lambda *a, **k: None
import render


def heavy():
    return {"pil": "PIL.Image" in sys.modules, "loaded": render._heavy_loaded}


def out(**kw):
    print("RESULT " + json.dumps(kw, ensure_ascii=False), flush=True)


def fake_splash():
    mod = types.ModuleType("pyi_splash")
    mod.calls = []
    mod.close = lambda: mod.calls.append(1)
    sys.modules["pyi_splash"] = mod
    return mod


class Slow:
    """Makes the first import of PIL.Image take SLOW seconds (and counts the attempts)."""
    count = 0

    def find_spec(self, name, path=None, target=None):
        if name == "PIL.Image":
            Slow.count += 1
            time.sleep(SLOW)
        return None
'''

APP_WRAP = r'''
import tkinter as tk
import gui
splash = fake_splash()
seen = {}
Real = gui.App


class App(Real):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        seen["root"] = self.root
        seen["app"] = self
        seen["heavy_at_built"] = heavy()
        self.root.after(20000, self.root.destroy)     # a safety net so a failed test still ends


gui.App = App
state = {}


def on_close():
    root = seen["root"]
    try:
        state["viewable"] = bool(root.winfo_viewable())
    except Exception as e:
        state["error"] = repr(e)
    state["heavy_at_close"] = heavy()
    splash.calls.append(1)
    root.after(CLOSE_AFTER, root.destroy)       # scheduled here, not in __init__: the first update() must finish


splash.close = on_close
'''


def run(body: str, timeout: float = 120, **values) -> dict:
    tmp = tempfile.mkdtemp(prefix="ecm_startup_")
    try:
        script = os.path.join(tmp, "probe.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(f"ROOT = {helpers.ROOT!r}\nTESTS = {helpers.TESTS!r}\nTMP = {tmp!r}\n")
            for k, v in values.items():
                f.write(f"{k} = {v!r}\n")
            f.write(HEAD + body)
        dead = "http://127.0.0.1:9"
        env = dict(os.environ, PYTHONIOENCODING="utf-8", HTTPS_PROXY=dead, HTTP_PROXY=dead,
                   https_proxy=dead, http_proxy=dead)
        env.pop("NO_PROXY", None)
        env.pop("no_proxy", None)
        p = subprocess.run([sys.executable, script], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=timeout, cwd=tmp)
    finally:
        pass
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")]
    assert lines, f"no result rc={p.returncode}\n{p.stdout[-800:]}\n{p.stderr[-1500:]}"
    assert p.returncode == 0, f"rc={p.returncode}\n{p.stderr[-1500:]}"
    return json.loads(lines[-1][7:])


class DeferredPillow(unittest.TestCase):
    def test_importing_the_program_does_not_import_pillow(self):
        r = run(r'''
import epub_insert, main, gui
out(**heavy(), opts=render.Options(title="t").validated().title)
''')
        self.assertEqual(r, {"pil": False, "loaded": False, "opts": "t"})

    def test_first_use_loads_pillow_and_renders(self):
        r = run(r'''
before = heavy()
res = render.render(render.Options(title="제목", author="저자", publisher="출판사").validated())
out(before=before, after=heavy(), size=list(res.image.size), same=render.Image is sys.modules["PIL.Image"])
''')
        self.assertEqual(r, {"before": {"pil": False, "loaded": False}, "after": {"pil": True, "loaded": True},
                             "size": [800, 1200], "same": True})

    def test_many_threads_at_once_load_it_once_and_all_go_on(self):
        r = run(r'''
sys.meta_path.insert(0, Slow())
done = []
def use():
    img = render.Image.new("RGB", (2, 2))
    done.append(img.size)
ts = [threading.Thread(target=use) for _ in range(8)]
t0 = time.perf_counter()
for t in ts: t.start()
for t in ts: t.join(30)
out(done=len(done), attempts=Slow.count, alive=sum(t.is_alive() for t in ts), waited=time.perf_counter() - t0 >= SLOW)
''', SLOW=1.0)
        self.assertEqual(r, {"done": 8, "attempts": 1, "alive": 0, "waited": True})

    def test_a_failed_preload_is_quiet_and_the_real_use_reports_it(self):
        r = run(r'''
class Broken:
    def find_spec(self, name, path=None, target=None):
        if name == "PIL.Image":
            raise ImportError("boom PIL")
        return None
sys.meta_path.insert(0, Broken())
render.preload_heavy()                      # swallows the error
try:
    render.Image.new("RGB", (1, 1))
    kind = "none"
except ImportError:
    kind = "ImportError"
out(kind=kind, loaded=render._heavy_loaded)
''')
        self.assertEqual(r, {"kind": "ImportError", "loaded": False})


class Splash(unittest.TestCase):
    def test_launch_closes_the_picture_once_after_the_window_is_up(self):
        r = run("CLOSE_AFTER = 300\n" + APP_WRAP + r'''
gui.launch()
out(calls=len(splash.calls), heavy_at_built=seen["heavy_at_built"], **state)
''')
        self.assertEqual(r, {"calls": 1, "viewable": True,
                             "heavy_at_built": {"pil": False, "loaded": False},
                             "heavy_at_close": r["heavy_at_close"]})

    def test_launch_preloads_pillow_in_the_background(self):
        r = run("CLOSE_AFTER = 8000\n" + APP_WRAP + r'''
App._refresh_preview = lambda self: None      # no preview: only the preload may load it
def check():
    if heavy()["loaded"]:
        state["loaded"] = True
        seen["root"].destroy()
    else:
        seen["root"].after(50, check)
real_close = splash.close
def close_then_check():
    real_close()
    seen["root"].after(50, check)
splash.close = close_then_check
gui.launch()
out(loaded=state.get("loaded", False), calls=len(splash.calls))
''')
        self.assertEqual(r, {"loaded": True, "calls": 1})

    def test_the_picture_is_closed_when_the_window_cannot_be_made(self):
        r = run(r'''
import gui
splash = fake_splash()
class Bad:
    def __init__(self, *a, **k):
        raise RuntimeError("no window")
gui.App = Bad
try:
    gui.launch()
    kind = "none"
except RuntimeError:
    kind = "RuntimeError"
out(kind=kind, calls=len(splash.calls))
''')
        self.assertEqual(r, {"kind": "RuntimeError", "calls": 1})

    def test_close_splash_is_silent_without_pyinstaller_and_swallows_errors(self):
        r = run(r'''
import gui
gui.close_splash()                           # no pyi_splash at all
splash = fake_splash()
def boom():
    splash.calls.append(1)
    raise RuntimeError("already gone")
splash.close = boom
gui.close_splash()
out(calls=len(splash.calls))
''')
        self.assertEqual(r, {"calls": 1})


class SaveBeforePillowArrives(unittest.TestCase):
    def test_a_save_right_after_the_window_waits_for_the_load_and_succeeds(self):
        """Pillow takes SLOW seconds to arrive; Save is pressed 100 ms after the window. The cover
        must be written (800x1200 JPEG), with no error dialog, after waiting for the load."""
        r = run("CLOSE_AFTER = 20000\n" + APP_WRAP + r'''
sys.meta_path.insert(0, Slow())
App._refresh_preview = lambda self: None
target = os.path.join(TMP, "out", "표지.jpg")
gui.filedialog.asksaveasfilename = lambda *a, **k: target
errors = []
gui.messagebox.showerror = lambda *a, **k: errors.append(a)
def press_save():
    app = seen["app"]
    app.var_title.set("별을 세는 밤")
    app.var_author.set("저자")
    app.var_publisher.set("유페이퍼")
    t0 = time.perf_counter()
    state["heavy_before_save"] = heavy()
    state["opts"] = app.options()            # read now: the window is gone when the check runs
    app._save()
    state["save_took"] = time.perf_counter() - t0
    state["heavy_after_save"] = heavy()
    seen["root"].after(50, seen["root"].destroy)
real_close = splash.close
def close_then_save():
    real_close()
    seen["root"].after(100, press_save)
splash.close = close_then_save
gui.launch()
import hashlib
from PIL import Image
with Image.open(target) as im:
    size, fmt = list(im.size), im.format
# the same cover drawn now, with Pillow long loaded, must be the same bytes
later = render.save_cover(render.render(state["opts"]).image, os.path.join(TMP, "later.jpg"), "jpg")
same = hashlib.sha256(open(target, "rb").read()).digest() == hashlib.sha256(open(later, "rb").read()).digest()
out(size=size, fmt=fmt, errors=len(errors), loaded=state["heavy_after_save"]["loaded"],
    waited=state["save_took"] >= SLOW * 0.8, attempts=Slow.count, same=same)
''', SLOW=1.5)
        self.assertEqual(r, {"size": [800, 1200], "fmt": "JPEG", "errors": 0, "loaded": True, "waited": True,
                             "attempts": 1, "same": True})


if __name__ == "__main__":
    unittest.main()

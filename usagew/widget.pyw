#!/usr/bin/env python3
"""usagew widget: a small always-on-top panel with Claude / Codex subscription usage and the
agent sessions running right now.

Run with pythonw on Windows (no console):  pythonw usagew\\widget.pyw
Data comes from collector.py, run in-process for this machine and, on Windows, streamed in
from each running WSL distro (`wsl.exe -e python3 ...`, source piped over stdin, so nothing
has to be installed inside WSL).

Controls: drag to move, double-click to show/hide sessions, right-click for the menu,
hover anything for details.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import collector as C  # noqa: E402

import tkinter as tk  # noqa: E402
import tkinter.font as tkfont  # noqa: E402

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
DEMO = "--demo" in sys.argv[1:]
APP = "usagew-demo" if DEMO else "usagew"   # the demo keeps its own settings and instance lock

if IS_WIN:
    import ctypes
    from ctypes import wintypes
    import winreg

# --------------------------------------------------------------------------- settings

if IS_WIN:
    SETTINGS_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP)
else:
    SETTINGS_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), APP)
SETTINGS_FILE = os.path.join(SETTINGS_DIR, "settings.json")

DEFAULTS = {
    "x": None, "y_edge": None, "anchor": "bottom",   # position; grows away from the anchored edge
    "topmost": True,
    "show_sessions": True,
    "hide_idle": False,
    "pace_marker": False,        # vertical tick on each bar: how much of the window has passed
    "idle_collapse": 2,          # more idle sessions than this per provider fold into one row
    "theme": "auto",             # auto | light | dark
    "text_size": "normal",       # small | normal | large
    "opacity": 1.0,
    "width": 290,                # logical pixels at 100% scaling
    "wsl": "auto",               # "auto" = every running distro, "off", or a list of names
    "claude_poll_s": [60, 180],  # usage endpoint interval while busy / idle
    "codex_poll_s": [60, 300],
}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            s.update({k: v for k, v in data.items() if k in DEFAULTS and setting_ok(k, v)})
    except (OSError, ValueError):
        pass
    return s


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def setting_ok(k, v):
    d = DEFAULTS[k]
    if k in ("x", "y_edge"):
        return v is None or _is_num(v)
    if k.endswith("_poll_s"):
        return isinstance(v, list) and len(v) == 2 and all(_is_num(n) and n > 0 for n in v)
    if k == "wsl":
        return v in ("auto", "off") or (isinstance(v, list) and all(isinstance(n, str) for n in v))
    if isinstance(d, bool):
        return isinstance(v, bool)
    if _is_num(d):
        return _is_num(v) and v > 0
    return isinstance(v, str)


def save_settings(s):
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(s, fh, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except OSError:
        log.warning("could not save settings")


def setup_log():
    lg = logging.getLogger(APP)
    lg.setLevel(logging.INFO)
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(os.path.join(SETTINGS_DIR, "widget.log"),
                                                 maxBytes=200000, backupCount=1, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        lg.addHandler(h)
    except OSError:
        lg.addHandler(logging.NullHandler())
    return lg


log = setup_log()

# --------------------------------------------------------------------------- themes

THEMES = {
    "light": {
        "bg": "#f3f3f3", "border": "#cfcfcf", "sep": "#e0e0e0", "text": "#1b1b1b", "dim": "#5c5c5c",
        "faint": "#8f8f8f", "track": "#dddddd", "fill": "#3d6fd1", "tick": "#3b3b3b",
        "warn": "#b86e00", "crit": "#c42b1c", "ok": "#0f7b0f", "hover": "#e8e8e8",
        "claude": "#b85a37", "codex": "#0e7a6a", "tip_bg": "#ffffff", "tip_fg": "#1b1b1b",
    },
    "dark": {
        "bg": "#202020", "border": "#3d3d3d", "sep": "#333333", "text": "#ececec", "dim": "#a8a8a8",
        "faint": "#727272", "track": "#3a3a3a", "fill": "#6f9df2", "tick": "#e8e8e8",
        "warn": "#e6a23c", "crit": "#f0625a", "ok": "#4cc35a", "hover": "#2b2b2b",
        "claude": "#e5896a", "codex": "#56c7b3", "tip_bg": "#2b2b2b", "tip_fg": "#ececec",
    },
}

PROVIDERS = [("claude", "Claude"), ("codex", "Codex")]
STATE_TEXT = {"working": "working", "waiting": "needs you", "idle": "idle"}
STATE_RANK = {"waiting": 0, "working": 1, "idle": 3}
TEXT_SIZES = {"small": 8, "normal": 9, "large": 10}


def system_theme():
    if IS_WIN:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")  # the taskbar's theme
            return "light" if val else "dark"
        except OSError:
            return "light"
    return "dark"


# --------------------------------------------------------------------------- formatting

def fmt_dur(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return "%ds" % s
    m = s // 60
    if m < 60:
        return "%dm" % m
    h, m = divmod(m, 60)
    if h < 24:
        return ("%dh %dm" % (h, m)) if (m and h < 10) else ("%dh" % h)
    d, h = divmod(h, 24)
    return ("%dd %dh" % (d, h)) if h else ("%dd" % d)


def fmt_clock(ts):
    lt = time.localtime(ts)
    hour = lt.tm_hour % 12 or 12
    out = "%d:%02d %s" % (hour, lt.tm_min, "AM" if lt.tm_hour < 12 else "PM")
    if time.strftime("%Y%m%d", lt) != time.strftime("%Y%m%d", time.localtime()):
        out = time.strftime("%a %b ", lt) + str(lt.tm_mday) + ", " + out
    return out


def pace(row, now):
    """Where this window stands in time, and whether the current pace runs out before reset."""
    ws, ra, pct = row.get("window_s"), row.get("resets_at"), row.get("pct") or 0.0
    if not ws or not ra:
        return None
    left = ra - now
    elapsed = ws - left
    if left <= 0 or elapsed <= 0:
        return None
    frac = min(1.0, elapsed / ws)
    out = {"elapsed_frac": frac, "left": left}
    if frac >= 0.03 and pct > 0:
        rate = pct / elapsed
        out["projected"] = pct / frac
        out["eta"] = 0.0 if pct >= 100 else (100.0 - pct) / rate
        out["runs_out"] = out["eta"] < left
    return out


def severity_color(row, th):
    sev = (row.get("severity") or "").lower()
    pct = row.get("pct") or 0.0
    if pct >= 100 or sev in ("critical", "error", "exhausted", "blocked"):
        return th["crit"]
    if sev == "warning":
        return th["warn"]
    if not sev:  # meters without a server-side reading (Codex): plain thresholds
        if pct >= 90:
            return th["crit"]
        if pct >= 75:
            return th["warn"]
    return None


def system_exe(*parts):
    """Full path of a Windows system program, so a same-named file in the current folder
    can't stand in for it."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    for sub in ("System32", "Sysnative"):  # Sysnative: the real System32, seen from 32-bit Python
        path = os.path.join(root, sub, *parts)
        if os.path.exists(path):
            return path
    return parts[-1]


WSL_EXE = system_exe("wsl.exe") if IS_WIN else "wsl.exe"
POWERSHELL_EXE = system_exe("WindowsPowerShell", "v1.0", "powershell.exe") if IS_WIN else "powershell.exe"


def safe_folder(host, cwd):
    """A session's folder as a local path, only if it plainly is an existing folder. The path
    comes from session files, and a click must never run a file, a URL or a remote share."""
    if not isinstance(cwd, str) or not cwd or "\0" in cwd or len(cwd) > 1024:
        return None
    if IS_WIN and host.startswith("WSL "):
        distro = host[4:]
        if not re.fullmatch(r"[\w.-]+", distro) or not cwd.startswith("/") or "\\" in cwd \
                or ".." in cwd.split("/"):
            return None
        path = "\\\\wsl.localhost\\" + distro + cwd.replace("/", "\\")
    elif IS_WIN:
        if not re.match(r"[A-Za-z]:[\\/]", cwd) or ".." in re.split(r"[\\/]", cwd):
            return None  # drive paths only: no UNC shares, URLs or relative paths
        path = cwd
    else:
        if not cwd.startswith("/"):
            return None
        path = cwd
    return path if os.path.isdir(path) else None


# --------------------------------------------------------------------------- data sources

MAX_LINE = 1 << 20  # one snapshot per line; real ones are a few KB

BOOT = ("import sys;n=int(sys.stdin.buffer.readline());"
        "exec(compile(sys.stdin.buffer.read(n),'usagew-collector','exec'),{'__name__':'__main__'})")


class LocalSource:
    key = "local"

    def __init__(self, q, settings):
        cp, xp = settings["claude_poll_s"], settings["codex_poll_s"]
        self.col = C.Collector(busy_interval=max(30, cp[0]), idle_interval=max(60, cp[1]),
                               codex_busy=max(30, xp[0]), codex_idle=max(60, xp[1]))
        self.q = q
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        last, last_put = None, 0.0
        while True:
            try:
                snap = self.col.tick()
                stable = C._stable(snap)
                if stable != last or time.time() - last_put >= C.HEARTBEAT_S:
                    self.q.put((self.key, snap))
                    last, last_put = stable, time.time()
            except Exception:
                log.exception("local collector tick failed")
            self.col.wake.wait(C.TICK_S)
            self.col.wake.clear()

    def refresh(self):
        self.col.refresh()

    def alive(self):
        return True


class WslSource:
    """One collector inside a WSL distro, streaming snapshots over stdout."""

    def __init__(self, q, distro, settings):
        self.q, self.distro = q, distro
        self.key = "wsl:" + distro
        self.proc = None
        self.started = 0.0
        self.ready = False       # the collector source has been handed over; commands may follow
        self.lock = threading.Lock()
        cp, xp = settings["claude_poll_s"], settings["codex_poll_s"]
        self.args = ["--stream", "--control-stdin", "--exit-when-idle", "900",
                     "--claude-interval", str(cp[0]), str(cp[1]),
                     "--codex-interval", str(xp[0]), str(xp[1])]

    def start(self):
        try:
            with open(os.path.join(HERE, "collector.py"), "rb") as fh:
                src = fh.read()
        except OSError:
            log.exception("cannot read collector.py")
            return False
        cmd = [WSL_EXE, "-d", self.distro, "--cd", "~", "-e", "python3", "-I", "-u", "-c", BOOT] + self.args
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, creationflags=C.NO_WINDOW)
        except OSError:
            log.exception("failed to start WSL collector for %s", self.distro)
            self.proc = None
            return False
        self.started = time.time()
        self.ready = False
        log.info("started WSL collector for %s (pid %s)", self.distro, self.proc.pid)
        # the source goes in from the reader thread: the write blocks until WSL has booted
        threading.Thread(target=self._read, args=(self.proc, src), daemon=True).start()
        return True

    def _read(self, proc, src):
        try:
            proc.stdin.write(str(len(src)).encode() + b"\n" + src)
            proc.stdin.flush()
            self.ready = True
        except OSError:
            pass
        try:
            while True:
                raw = proc.stdout.readline(MAX_LINE)
                if not raw:
                    break
                if not raw.endswith(b"\n"):  # far bigger than any real snapshot: skip it
                    while raw and not raw.endswith(b"\n"):
                        raw = proc.stdout.readline(MAX_LINE)
                    continue
                try:
                    snap = json.loads(raw.decode("utf-8", "replace"))
                except Exception:  # deep nesting raises RecursionError, not ValueError
                    continue
                if isinstance(snap, dict):
                    self.q.put((self.key, snap))
        except (OSError, ValueError):
            pass
        code = proc.wait()
        log.info("WSL collector for %s exited (%s)", self.distro, code)
        self.q.put((self.key, None))

    def send(self, obj):
        if not self.ready:
            return  # still handing over the source; a command now would corrupt it
        with self.lock:
            p = self.proc
            if not p or p.poll() is not None:
                return
            try:
                p.stdin.write((json.dumps(obj) + "\n").encode())
                p.stdin.flush()
            except OSError:
                pass

    def refresh(self):
        self.send({"cmd": "refresh"})

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.terminate()
            except OSError:
                pass


def running_wsl_distros():
    """Names of WSL distros that are already running (never boots one)."""
    try:
        out = subprocess.run([WSL_EXE, "-l", "--running", "-q"], capture_output=True, timeout=15,
                             creationflags=C.NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    text = out.decode("utf-16le", "replace") if b"\x00" in out else out.decode("utf-8", "replace")
    names = [ln.strip().strip("\x00") for ln in text.splitlines()]
    return [n for n in names if n and not n.lower().startswith("docker-desktop")]


class WslManager:
    """Keeps one collector per running distro; restarts with backoff; never wakes a stopped one."""

    CHECK_EVERY_S = 180

    def __init__(self, q, settings):
        self.q, self.settings = q, settings
        self.sources = {}
        self.retry_at = {}
        self.failures = {}
        self.running = []
        self.checking = False
        self.last_check = 0.0
        self.exited_at = {}

    def poll(self):
        now = time.time()
        # a collector that ended needs a fresh list before it is restarted: starting one in a
        # distro that has shut down meanwhile would boot it again
        recheck = any(t >= self.last_check and now >= self.retry_at.get(d, 0) for d, t in self.exited_at.items())
        if not self.checking and (now - self.last_check > self.CHECK_EVERY_S or recheck):
            self.checking = True
            threading.Thread(target=self._check, daemon=True).start()
        mode = self.settings.get("wsl", "auto")
        if mode == "off":
            wanted = []
        elif isinstance(mode, list):
            wanted = [d for d in mode if d in self.running]
        else:
            wanted = list(self.running)
        for d in wanted:
            src = self.sources.get(d)
            if src and src.alive():
                continue
            if src and src.proc is not None:          # it exited: back off before restarting
                code = src.proc.returncode
                if code == 3:
                    self.retry_at[d] = now + 600      # nothing to watch in this distro
                    self.failures[d] = 0
                elif code == 4:
                    self.retry_at[d] = now + 120      # idle: give WSL a chance to shut down
                    self.failures[d] = 0
                else:
                    self.failures[d] = 0 if now - src.started > 120 else self.failures.get(d, 0) + 1
                    self.retry_at[d] = now + min(600, 10 * (2 ** self.failures[d]))
                src.proc = None
                self.exited_at[d] = now
            if now < self.retry_at.get(d, 0) or self.exited_at.get(d, -1) >= self.last_check:
                continue
            src = src or WslSource(self.q, d, self.settings)
            self.sources[d] = src
            if not src.start():
                self.retry_at[d] = now + 300
        for d, src in self.sources.items():
            if d not in wanted and src.alive():
                src.stop()

    def _check(self):
        try:
            self.running = running_wsl_distros()
        finally:
            self.last_check = time.time()
            self.checking = False

    def all(self):
        return [s for s in self.sources.values() if s.alive()]

    def stop(self):
        for s in self.sources.values():
            s.stop()


# --------------------------------------------------------------------------- merged model

AGENT_TTL_S = 120  # agents from a source we haven't heard from in this long are dropped
LOCAL_HOST = C.host_label()


def source_host(key):
    """Which machine a source is: decided here, never taken from what the source says."""
    if key == "local":
        return LOCAL_HOST
    if key.startswith("wsl:"):
        return "WSL " + key[4:]
    return key.capitalize()


def _txt(v, cap=200):
    if isinstance(v, str):
        return v[:cap]
    if _is_num(v):
        return str(v)
    return None


def _clean_row(r, prov):
    if not isinstance(r, dict) or not isinstance(r.get("key"), str) or C.num(r.get("pct")) is None:
        return None
    return {"provider": prov, "key": r["key"][:120], "label": _txt(r.get("label"), 60) or "?",
            "pct": max(0.0, min(C.num(r["pct"]), 999.0)), "resets_at": C.num(r.get("resets_at")),
            "window_s": C.num(r.get("window_s")), "severity": _txt(r.get("severity"), 20),
            "kind": _txt(r.get("kind"), 40), "scope": _txt(r.get("scope"), 60),
            "as_of": C.num(r.get("as_of")) or 0.0, "source": _txt(r.get("source"), 20),
            "order": C.num(r.get("order")) or 0.0}


def _clean_sub(sa):
    return {"desc": _txt(sa.get("desc")) or "subagent", "type": _txt(sa.get("type"), 60),
            "model": _txt(sa.get("model"), 60), "since": C.num(sa.get("since"))}


def _count(v):
    return int(max(0, min(C.num(v) or 0, 99999)))


def _clean_flow(w):
    agents = w.get("agents") if isinstance(w.get("agents"), list) else []
    return {"name": _txt(w.get("name"), 120) or "workflow", "done": _count(w.get("done")),
            "total": _count(w.get("total")), "since": C.num(w.get("since")),
            "phase": _txt(w.get("phase"), 60), "agents": [_clean_sub(x) for x in agents[:50] if isinstance(x, dict)]}


def _list(v):
    return v if isinstance(v, list) else []


def _clean_agent(a):
    if not isinstance(a, dict) or a.get("provider") not in ("claude", "codex"):
        return None
    return {"provider": a["provider"], "id": _txt(a.get("id"), 160), "pid": C.num(a.get("pid")),
            "name": _txt(a.get("name"), 80) or "session", "title": _txt(a.get("title")),
            "cwd": _txt(a.get("cwd"), 1024), "state": _txt(a.get("state"), 20),
            "detail": _txt(a.get("detail"), 60), "since": C.num(a.get("since")),
            "started": C.num(a.get("started")), "kind": _txt(a.get("kind"), 20),
            "entry": _txt(a.get("entry"), 20), "remote": a.get("remote") is True,
            "subagents": [_clean_sub(sa) for sa in _list(a.get("subagents"))[:50] if isinstance(sa, dict)],
            "workflows": [_clean_flow(w) for w in _list(a.get("workflows"))[:10] if isinstance(w, dict)]}


def clean_snapshot(snap):
    """Keep only well-formed fields of the expected types, with sane sizes. Snapshots come from
    session files and other programs' output, so nothing in them is trusted to be well formed."""
    if not isinstance(snap, dict):
        return None
    if snap.get("empty") is True:
        return {"empty": True}
    present = snap.get("present") if isinstance(snap.get("present"), dict) else {}
    providers = {}
    for prov, _ in PROVIDERS:
        p = (snap.get("providers") or {}).get(prov) if isinstance(snap.get("providers"), dict) else None
        if not isinstance(p, dict):
            continue
        rows = p.get("rows") if isinstance(p.get("rows"), list) else []
        providers[prov] = {
            "ok": p.get("ok") if p.get("ok") in (True, False) else None, "msg": _txt(p.get("msg"), 160),
            "quiet": p.get("quiet") is True, "last_ok": C.num(p.get("last_ok")),
            "source": _txt(p.get("source"), 20), "plan": _txt(p.get("plan"), 40), "note": _txt(p.get("note"), 120),
            "rows": [r for r in (_clean_row(r, prov) for r in rows[:20]) if r]}
    agents = snap.get("agents") if isinstance(snap.get("agents"), list) else []
    return {"present": {prov: present.get(prov) is True for prov, _ in PROVIDERS}, "providers": providers,
            "agents": [a for a in (_clean_agent(a) for a in agents[:300]) if a]}


def merge_snapshots(snaps, now):
    providers = {}
    for prov, _ in PROVIDERS:
        store = C.RowStore()
        info = {"present": False, "last_ok": None, "errors": [], "plan": None, "note": None,
                "source": None}
        for key, (snap, seen) in snaps.items():
            p = (snap.get("providers") or {}).get(prov)
            if not isinstance(p, dict):
                continue
            # installed here and either working or still on its first poll
            if (snap.get("present") or {}).get(prov) and (p.get("ok") is not False or not p.get("quiet")):
                info["present"] = True
            for r in p.get("rows") or []:
                store.apply([r], False, r.get("as_of", 0), now)
            lo = p.get("last_ok")
            if lo and (info["last_ok"] is None or lo > info["last_ok"]):
                info["last_ok"], info["source"] = lo, p.get("source")
            if p.get("ok") is False and not p.get("quiet") and p.get("msg"):
                info["errors"].append((source_host(key), p["msg"]))
            info["plan"] = info["plan"] or p.get("plan")
            info["note"] = info["note"] or p.get("note")
        info["rows"] = store.list()
        if info["rows"]:
            info["present"] = True
        providers[prov] = info
    agents = []
    hosts = set()
    for key, (snap, seen) in snaps.items():
        if now - seen > AGENT_TTL_S:
            continue
        for a in snap.get("agents") or []:
            a = dict(a)
            a["host"] = source_host(key)
            agents.append(a)
            hosts.add(a["host"])
    agents.sort(key=lambda a: (STATE_RANK.get(a.get("state"), 2), -(a.get("since") or 0)))
    for a in agents:
        if a["provider"] in providers:
            providers[a["provider"]]["present"] = True
    return providers, agents, len(hosts) > 1


# --------------------------------------------------------------------------- the widget

class Widget:
    def __init__(self):
        self.settings = load_settings()
        self.q = queue.Queue()
        self.snaps = {}
        self.providers, self.agents, self.multi_host = {}, [], False
        self.expanded_idle = set()
        self.rows = []           # hit-test list: (y0, y1, kind, payload)
        self.hover = None
        self.tip = None
        self.tip_job = None
        self.drag = None
        self.size = (0, 0)
        self.hwnd = None
        self.sent_back = False   # behind other windows until 'Bring to front' in the menu

        if IS_WIN:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except (AttributeError, OSError):
                try:
                    ctypes.windll.user32.SetProcessDPIAware()
                except (AttributeError, OSError):
                    pass

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP)
        self.root.overrideredirect(True)
        self.S = self.root.winfo_fpixels("1i") / 96.0
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bd=0, cursor="arrow")
        self.canvas.pack(fill="both", expand=True)
        self.theme_name = None
        self.apply_theme()
        self.make_fonts()

        c = self.canvas
        c.bind("<Motion>", self.on_motion)
        c.bind("<Leave>", self.on_leave)
        c.bind("<ButtonPress-1>", self.on_press)
        c.bind("<B1-Motion>", self.on_drag)
        c.bind("<ButtonRelease-1>", self.on_release)
        c.bind("<Double-Button-1>", self.on_double)
        c.bind("<Button-3>", self.on_menu)
        if IS_MAC:
            c.bind("<Button-2>", self.on_menu)

        if DEMO:
            import demo
            self.local, self.wsl = demo.DemoSource(self.q, many="--many" in sys.argv[1:]), None
        else:
            self.local = LocalSource(self.q, self.settings)
            self.wsl = WslManager(self.q, self.settings) if IS_WIN else None

        self.render()
        self.root.deiconify()
        self.root.update_idletasks()
        self.setup_native_window()
        self.apply_window_flags()
        self.root.after(200, self.pump)
        self.root.after(1000, self.periodic)

    # ---- appearance ----------------------------------------------------------------------

    def apply_theme(self):
        name = self.settings["theme"]
        if name not in THEMES:
            name = system_theme()
        if name != self.theme_name:
            self.theme_name = name
            self.th = THEMES[name]
            self.canvas.configure(bg=self.th["bg"])
            self.root.configure(bg=self.th["bg"])
            self.set_border_color()
            return True
        return False

    def make_fonts(self):
        size = TEXT_SIZES.get(self.settings["text_size"], 9)
        families = set(tkfont.families(self.root))
        if IS_WIN:
            fam = "Segoe UI"
            bold_fam = "Segoe UI Semibold" if "Segoe UI Semibold" in families else "Segoe UI"
            bold_weight = "normal" if bold_fam != fam else "bold"
        else:
            fam = tkfont.nametofont("TkDefaultFont").actual("family")
            bold_fam, bold_weight = fam, "bold"
        self.f = tkfont.Font(root=self.root, family=fam, size=size)
        self.fb = tkfont.Font(root=self.root, family=bold_fam, size=size, weight=bold_weight)
        self.fs = tkfont.Font(root=self.root, family=fam, size=max(7, size - 1))
        self.line = self.f.metrics("linespace")
        self.sline = self.fs.metrics("linespace")
        self._widths = {}

    def tw(self, font, text):
        """Width of text in font, cached."""
        key = (str(font), text)
        w = self._widths.get(key)
        if w is None:
            if len(self._widths) > 5000:
                self._widths.clear()
            w = self._widths[key] = font.measure(text)
        return w

    def px(self, v):
        return int(round(v * self.S))

    def setup_native_window(self):
        if not IS_WIN:
            return
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            self.hwnd = hwnd
            dwm = ctypes.windll.dwmapi
            pref = ctypes.c_int(2)  # DWMWCP_ROUND
            dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 33, ctypes.byref(pref), ctypes.sizeof(pref))
            self.set_border_color()
        except (AttributeError, OSError):
            log.info("rounded corners not available")

    def set_border_color(self):
        if not (IS_WIN and self.hwnd):
            return
        try:
            hexc = self.th["border"].lstrip("#")
            r, g, b = int(hexc[0:2], 16), int(hexc[2:4], 16), int(hexc[4:6], 16)
            color = ctypes.c_uint(r | (g << 8) | (b << 16))
            ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(self.hwnd), 34,
                                                       ctypes.byref(color), ctypes.sizeof(color))
        except (AttributeError, OSError):
            pass

    def apply_window_flags(self):
        self.root.attributes("-topmost", bool(self.settings["topmost"]) and not self.sent_back)
        try:
            self.root.attributes("-alpha", float(self.settings["opacity"]))
        except (tk.TclError, ValueError):
            pass

    def keep_on_top(self):
        if IS_WIN and self.hwnd and self.settings["topmost"] and not self.sent_back:
            # HWND_TOPMOST, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE: stay above the taskbar
            # without stealing focus
            ctypes.windll.user32.SetWindowPos(wintypes.HWND(self.hwnd), wintypes.HWND(-1),
                                              0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    # ---- send to back --------------------------------------------------------------------

    def send_back(self):
        """Let other windows cover the widget. It stays on the desktop, and 'Bring to front' in the
        menu puts it back on top. The saved 'Always on top' choice is unchanged."""
        self.sent_back = True
        self.hide_tip()
        self.apply_window_flags()
        if IS_WIN and self.hwnd:
            # HWND_BOTTOM; Windows keeps the desktop itself below it, so it still shows there
            ctypes.windll.user32.SetWindowPos(wintypes.HWND(self.hwnd), wintypes.HWND(1),
                                              0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        else:
            self.root.lower()
        log.info("sent to back")

    def bring_front(self):
        self.sent_back = False
        self.apply_window_flags()
        if IS_WIN and self.hwnd:
            # top of everything without taking focus, then out of the always-on-top band again
            # if that is switched off
            user32, hwnd = ctypes.windll.user32, wintypes.HWND(self.hwnd)
            user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            if not self.settings["topmost"]:
                user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        else:
            self.root.lift()
        log.info("brought to front")

    # ---- screen geometry -----------------------------------------------------------------

    def work_area(self):
        if IS_WIN:
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return rect.left, rect.top, rect.right, rect.bottom
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def virtual_screen(self):
        if IS_WIN:
            gsm = ctypes.windll.user32.GetSystemMetrics
            x, y, w, h = gsm(76), gsm(77), gsm(78), gsm(79)
            if w and h:
                return x, y, x + w, y + h
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def place(self, w, h):
        s = self.settings
        wl, wt, wr, wb = self.work_area()
        margin = self.px(12)
        if s["x"] is None or s["y_edge"] is None:
            x, anchor, edge = wr - w - margin, "bottom", wb - margin
        else:
            x, anchor, edge = int(s["x"]), s.get("anchor", "bottom"), int(s["y_edge"])
        y = edge - h if anchor == "bottom" else edge
        vl, vt, vr, vb = self.virtual_screen()
        x = max(vl, min(x, vr - w))
        y = max(vt, min(y, vb - h))
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        log.info("geometry %dx%d+%d+%d scale %.2f", w, h, x, y, self.S)

    def remember_position(self):
        x, y = self.root.winfo_x(), self.root.winfo_y()
        w, h = self.size
        wl, wt, wr, wb = self.work_area()
        anchor = "bottom" if (y + h / 2.0) > (wt + wb) / 2.0 else "top"
        self.settings.update(x=x, anchor=anchor, y_edge=(y + h) if anchor == "bottom" else y)
        save_settings(self.settings)

    def move_to_corner(self):
        self.settings.update(x=None, y_edge=None, anchor="bottom")
        save_settings(self.settings)
        self.size = (0, 0)
        self.render()

    # ---- data ----------------------------------------------------------------------------

    def pump(self):
        changed = False
        try:
            while True:
                key, snap = self.q.get_nowait()
                if snap is not None:
                    snap = clean_snapshot(snap)
                    if snap is None:
                        continue
                if snap is None:
                    old = self.snaps.get(key)
                    if old:  # keep its limit readings, forget its agents
                        self.snaps[key] = (dict(old[0], agents=[]), old[1])
                elif snap.get("empty"):
                    self.snaps.pop(key, None)
                else:
                    self.snaps[key] = (snap, time.time())
                changed = True
        except queue.Empty:
            pass
        try:
            if changed:
                self.recompute()
                self.render()
        except Exception:
            log.exception("update failed")
        self.root.after(250, self.pump)

    def recompute(self):
        now = time.time()
        self.providers, self.agents, self.multi_host = merge_snapshots(self.snaps, now)

    def sources(self):
        out = [self.local]
        if self.wsl:
            out += self.wsl.all()
        return out

    def refresh_now(self):
        for src in self.sources():
            src.refresh()

    def periodic(self):
        try:
            if self.wsl:
                self.wsl.poll()
            if self.settings["theme"] == "auto":
                self.apply_theme()
            self.recompute()
            self.render()
            self.keep_on_top()
        except Exception:
            log.exception("periodic update failed")
        self.root.after(5000, self.periodic)

    # ---- layout + drawing ----------------------------------------------------------------

    def fit(self, font, text, width):
        text = text or ""
        if width <= 0:
            return ""
        if self.tw(font, text) <= width:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.tw(font, text[:mid].rstrip() + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo].rstrip() + "…") if lo else "…"

    def plan_rows(self, now):
        """Decide what to show, top to bottom: [(kind, payload)]."""
        out = []
        groups = []
        for prov, title in PROVIDERS:
            info = self.providers.get(prov)
            if not info or not info["present"]:
                continue
            groups.append((prov, title, info))
        if not groups:
            return [("message", {"text": "Looking for Claude Code / Codex usage…"})]
        for gi, (prov, title, info) in enumerate(groups):
            if gi:
                out.append(("sep", None))
            stale = info["last_ok"] is None or now - info["last_ok"] > 15 * 60
            err = None
            if info["errors"] and stale:
                host, msg = info["errors"][0]
                err = ("%s: %s" % (host, msg)) if self.multi_host or len(self.snaps) > 1 else msg
            if info["rows"]:
                for i, r in enumerate(info["rows"]):
                    out.append(("limit", {"prov": prov, "title": title if i == 0 else "", "row": r,
                                          "stale": bool(err), "info": info}))
                if err:
                    out.append(("note", {"prov": prov, "text": err, "warn": True}))
            else:
                out.append(("limit_msg", {"prov": prov, "title": title,
                                          "text": err or "waiting for first reading…", "warn": bool(err)}))
            if not self.settings["show_sessions"]:
                continue
            mine = [a for a in self.agents if a["provider"] == prov]
            active = [a for a in mine if a.get("state") != "idle"]
            idle = [a for a in mine if a.get("state") == "idle"]
            for a in active:
                out.append(("agent", a))
                out.extend(self.sub_rows(a))
            if self.settings["hide_idle"] or not idle:
                continue
            if len(idle) <= self.settings["idle_collapse"] or prov in self.expanded_idle:
                for a in idle:
                    out.append(("agent", a))
                if len(idle) > self.settings["idle_collapse"]:
                    out.append(("idle_toggle", {"prov": prov, "n": len(idle), "open": True}))
            else:
                out.append(("idle_toggle", {"prov": prov, "n": len(idle), "open": False}))
        return out

    @staticmethod
    def sub_rows(a, max_agents=4):
        """Rows under a session: its subagents, then each workflow with its running agents
        indented under it. Every workflow gets its row; at most 4 agent rows show, then "+N more"."""
        rows, hidden = [], 0
        items = [(sa, False) for sa in a.get("subagents") or []]
        for wf in a.get("workflows") or []:
            items.append((wf, None))
            items += [(sa, True) for sa in wf.get("agents") or []]
        for x, nested in items:
            if nested is None:
                rows.append(("wf", {"agent": a, "wf": x}))
            elif max_agents:
                rows.append(("sub", {"agent": a, "sub": x, "nested": nested}))
                max_agents -= 1
            else:
                hidden += 1
        if hidden:
            rows.append(("sub_more", {"agent": a, "n": hidden}))
        return rows

    @staticmethod
    def row_provider(kind, p):
        if kind == "agent":
            return p.get("provider")
        if kind in ("sub", "sub_more", "wf"):
            return p["agent"].get("provider")
        return p.get("prov") if isinstance(p, dict) else None

    def fit_plan(self, plan, budget):
        """Keep the widget on screen when there are too many sessions: subagent and workflow rows
        go first (they stay in the session's tooltip), then sessions from whichever provider shows the
        most, bottom (idle) first. Limit rows always stay; each provider says how many it hid."""
        h = self.row_height
        if sum(h(k) for k, _ in plan) <= budget:
            return plan
        plan = [(k, p) for k, p in plan if k not in ("sub", "sub_more", "wf")]
        total = sum(h(k) for k, _ in plan)
        hidden = {}
        while total > budget:
            rows = {}
            for i, (k, p) in enumerate(plan):
                if k == "agent":
                    rows.setdefault(p.get("provider"), []).append(i)
            if not rows:
                break
            prov = max(rows, key=lambda q: len(rows[q]))
            plan.pop(rows[prov][-1])
            total -= h("agent") - (0 if prov in hidden else h("note"))
            hidden[prov] = hidden.get(prov, 0) + 1
        for prov, n in hidden.items():  # right under that provider's last visible session
            mine = [i for i, (k, p) in enumerate(plan) if self.row_provider(k, p) == prov]
            last = max([i for i in mine if plan[i][0] == "agent"] or mine)
            plan.insert(last + 1, ("note", {"prov": prov, "warn": False,
                                            "text": "+%d more session%s" % (n, "" if n == 1 else "s")}))
        return plan

    def row_height(self, kind):
        if kind in ("limit", "limit_msg", "agent", "message"):
            return self.line + self.px(7)
        if kind in ("sub", "sub_more", "wf", "note", "idle_toggle"):
            return self.sline + self.px(4)
        if kind == "sep":
            return self.px(9)
        return self.line

    def render(self):
        now = time.time()
        th = self.th
        c = self.canvas
        c.delete("all")
        plan = self.plan_rows(now)
        W = self.px(self.settings["width"])
        padx, pady = self.px(10), self.px(7)

        # column geometry for limit rows
        limit_rows = [p for k, p in plan if k == "limit"]
        titles = [t for _, t in PROVIDERS]
        prov_w = max(self.tw(self.fb, t) for t in titles) + self.px(10)
        label_w = max([self.tw(self.f, p["row"]["label"]) for p in limit_rows] + [self.tw(self.f, "Week")]) + self.px(10)
        pct_w = self.tw(self.fb, "100%")
        resets = [self.reset_text(p["row"], now) for p in limit_rows]
        reset_w = max([self.tw(self.f, t) for t in resets] + [self.tw(self.f, "6d 23h")])
        min_bar = self.px(56)
        need = padx * 2 + prov_w + label_w + min_bar + self.px(8) + pct_w + self.px(10) + reset_w
        W = max(W, need)
        x_reset = W - padx
        x_pct = x_reset - reset_w - self.px(10)
        bar0 = padx + prov_w + label_w
        bar1 = x_pct - pct_w - self.px(8)

        wl, wt, wr, wb = self.work_area()
        plan = self.fit_plan(plan, int((wb - wt) * 0.9) - pady * 2)
        heights = [self.row_height(k) for k, _ in plan]
        H = pady * 2 + sum(heights)

        self.rows = []
        y = pady
        for (kind, p), h in zip(plan, heights):
            yc = y + h / 2.0
            if self.hover is not None and self.hover[0] == y and kind in ("agent", "idle_toggle", "limit"):
                c.create_rectangle(self.px(3), y, W - self.px(3), y + h, fill=th["hover"], width=0)
            draw = getattr(self, "draw_" + kind, None)
            try:
                if draw:
                    draw(p, y, yc, h, W, padx, now, dict(prov_w=prov_w, label_w=label_w, bar0=bar0,
                                                           bar1=bar1, x_pct=x_pct, x_reset=x_reset))
            except Exception:  # one odd row must not blank the rest
                log.exception("could not draw a %s row", kind)
            self.rows.append((y, y + h, kind, p))
            y += h

        if not IS_WIN or not self.hwnd:
            c.create_rectangle(0, 0, W - 1, H - 1, outline=th["border"])
        dragging = bool(self.drag and self.drag.get("moved"))
        if (W, H) != self.size and not dragging:
            self.size = (W, H)
            self.place(W, H)

    def reset_text(self, row, now):
        ra = row.get("resets_at")
        if not ra:
            return "not started" if (row.get("pct") or 0) == 0 else ""
        if ra <= now:
            return "reset"
        return fmt_dur(ra - now)

    # each draw_* gets (payload, y, y_center, height, width, padx, now, columns)

    def draw_message(self, p, y, yc, h, W, padx, now, cols):
        self.canvas.create_text(padx, yc, text=self.fit(self.f, p["text"], W - 2 * padx), anchor="w",
                                font=self.f, fill=self.th["dim"])

    def draw_sep(self, p, y, yc, h, W, padx, now, cols):
        self.canvas.create_line(padx, int(yc), W - padx, int(yc), fill=self.th["sep"])

    def draw_limit(self, p, y, yc, h, W, padx, now, cols):
        th, c, r = self.th, self.canvas, p["row"]
        if p["title"]:
            c.create_text(padx, yc, text=p["title"], anchor="w", font=self.fb, fill=th[p["prov"]])
        c.create_text(padx + cols["prov_w"], yc, anchor="w", font=self.f, fill=th["dim"],
                      text=self.fit(self.f, r["label"], cols["label_w"] - self.px(6)))
        expired = r.get("resets_at") and r["resets_at"] <= now
        pct = 0.0 if expired else float(r.get("pct") or 0.0)
        bt = max(4, self.px(6))
        x0, x1 = cols["bar0"] + bt / 2.0, cols["bar1"] - bt / 2.0
        c.create_line(x0, yc, x1, yc, width=bt, capstyle="round", fill=th["track"])
        color = severity_color(r, th) or th["fill"]
        if p["stale"]:
            color = th["faint"]
        if pct > 0:
            xf = x0 + (x1 - x0) * min(1.0, pct / 100.0)
            c.create_line(x0, yc, max(x0 + 0.5, xf), yc, width=bt, capstyle="round", fill=color)
        pc = pace(r, now) if (self.settings["pace_marker"] and not expired) else None
        if pc:
            xt = x0 + (x1 - x0) * pc["elapsed_frac"]
            c.create_line(xt, yc - bt * 0.95, xt, yc + bt * 0.95, width=max(1, self.px(1.5)), fill=th["tick"])
        pct_color = th["faint"] if p["stale"] else (severity_color(r, th) or th["text"])
        c.create_text(cols["x_pct"], yc, text="%d%%" % int(round(pct)), anchor="e", font=self.fb, fill=pct_color)
        rt = self.reset_text(r, now)
        c.create_text(cols["x_reset"], yc, text=rt, anchor="e", font=self.f,
                      fill=th["crit"] if pct >= 100 and not expired else th["dim"])

    def draw_limit_msg(self, p, y, yc, h, W, padx, now, cols):
        th, c = self.th, self.canvas
        c.create_text(padx, yc, text=p["title"], anchor="w", font=self.fb, fill=th[p["prov"]])
        x = padx + cols["prov_w"]
        c.create_text(x, yc, anchor="w", font=self.f, fill=th["warn"] if p["warn"] else th["faint"],
                      text=self.fit(self.f, p["text"], W - padx - x))

    def draw_note(self, p, y, yc, h, W, padx, now, cols):
        x = padx + (cols["prov_w"] if p.get("prov") else 0)
        self.canvas.create_text(x, yc, anchor="w", font=self.fs,
                                fill=self.th["warn"] if p.get("warn") else self.th["faint"],
                                text=self.fit(self.fs, ("⚠ " if p.get("warn") else "") + p["text"], W - padx - x))

    def agent_right_text(self, a, now):
        state = a.get("state") or "idle"
        label = STATE_TEXT.get(state, state)
        since = a.get("since")
        if since:
            label += " " + fmt_dur(now - since)
        return label

    def draw_agent(self, a, y, yc, h, W, padx, now, cols):
        th, c = self.th, self.canvas
        state = a.get("state") or "idle"
        r = max(3, self.px(3.5))
        x = padx + self.px(4)
        if state == "working":
            c.create_oval(x, yc - r, x + 2 * r, yc + r, fill=th["ok"], outline=th["ok"])
        elif state == "waiting":
            c.create_oval(x, yc - r, x + 2 * r, yc + r, fill=th["warn"], outline=th["warn"])
        else:
            c.create_oval(x, yc - r, x + 2 * r, yc + r, outline=th["faint"], width=max(1, self.px(1.2)))
        right = self.agent_right_text(a, now)
        rcolor = th["warn"] if state == "waiting" else (th["faint"] if state == "idle" else th["dim"])
        c.create_text(W - padx, yc, text=right, anchor="e", font=self.f, fill=rcolor)
        nx = x + 2 * r + self.px(7)
        avail = W - padx - self.tw(self.f, right) - self.px(10) - nx
        name = a.get("name") or "session"
        if a.get("kind") in ("exec", "headless"):
            name += " (exec)" if a["provider"] == "codex" else " (-p)"
        elif a.get("kind") == "app":
            name += " (app)"
        ncolor = th["faint"] if state == "idle" else th["text"]
        # the session's title lives in the tooltip: there is no room for it to be readable here
        c.create_text(nx, yc, text=self.fit(self.f, name, avail), anchor="w", font=self.f, fill=ncolor)

    def sub_x(self, padx, nested=False):
        """Where a row under a session starts: below the session's name, one step further in
        for a workflow's agents."""
        return padx + self.px(4) + 2 * max(3, self.px(3.5)) + self.px(7) + (self.px(12) if nested else 0)

    def draw_small_row(self, text, right, yc, W, padx, x):
        th, c = self.th, self.canvas
        c.create_text(W - padx, yc, text=right, anchor="e", font=self.fs, fill=th["faint"])
        avail = W - padx - self.tw(self.fs, right) - self.px(10) - x
        c.create_text(x, yc, anchor="w", font=self.fs, fill=th["dim"], text=self.fit(self.fs, "↳ " + text, avail))

    def draw_sub(self, p, y, yc, h, W, padx, now, cols):
        sa = p["sub"]
        right = " · ".join(t for t in (sa.get("model"), fmt_dur(now - (sa.get("since") or now))) if t)
        self.draw_small_row(sa.get("desc") or "subagent", right, yc, W, padx, self.sub_x(padx, p.get("nested")))

    @staticmethod
    def flow_progress(wf):
        return "%d/%d done" % (wf["done"], wf["total"]) if wf.get("total") else "starting"

    def draw_wf(self, p, y, yc, h, W, padx, now, cols):
        wf = p["wf"]
        right = self.flow_progress(wf) + " · " + fmt_dur(now - (wf.get("since") or now))
        self.draw_small_row(wf.get("name") or "workflow", right, yc, W, padx, self.sub_x(padx))

    def draw_sub_more(self, p, y, yc, h, W, padx, now, cols):
        self.canvas.create_text(self.sub_x(padx), yc, anchor="w", font=self.fs, fill=self.th["faint"],
                                text="↳ +%d more agent%s" % (p["n"], "" if p["n"] == 1 else "s"))

    def draw_idle_toggle(self, p, y, yc, h, W, padx, now, cols):
        x = padx + self.px(4)
        text = ("▾ hide %d idle sessions" if p["open"] else "▸ %d idle sessions") % p["n"]
        self.canvas.create_text(x, yc, anchor="w", font=self.fs, fill=self.th["faint"], text=text)

    # ---- tooltips ------------------------------------------------------------------------

    def tip_text(self, kind, p, now):
        if kind == "limit":
            r, info = p["row"], p["info"]
            prov = dict(PROVIDERS)[p["prov"]]
            lines = ["%s · %s" % (prov, self.long_label(r))]
            expired = r.get("resets_at") and r["resets_at"] <= now
            if expired:
                lines.append("This window has reset; waiting for a new reading.")
            else:
                lines.append("%d%% used" % round(r.get("pct") or 0))
                if r.get("resets_at"):
                    lines.append("Resets %s (in %s)" % (fmt_clock(r["resets_at"]), fmt_dur(r["resets_at"] - now)))
                pc = pace(r, now)
                if pc and "projected" in pc:
                    if pc.get("runs_out") and (r.get("pct") or 0) < 100:
                        lines.append("At this pace you'll hit the limit in ~%s, %s before it resets."
                                     % (fmt_dur(pc["eta"]), fmt_dur(pc["left"] - pc["eta"])))
                    else:
                        lines.append("At this pace: about %d%% by reset." % min(999, round(pc["projected"])))
                if pc and self.settings["pace_marker"]:
                    lines.append("Tick mark = how much of the window has passed (%d%%)."
                                 % round(pc["elapsed_frac"] * 100))
            src = {"statusline": "Claude Code status line", "api": "usage endpoint",
                   "rollout": "Codex session log"}.get(r.get("source"), r.get("source"))
            if r.get("as_of"):
                lines.append("Updated %s ago from %s." % (fmt_dur(now - r["as_of"]), src))
            if info.get("note"):
                lines.append(info["note"] + ".")
            if p.get("stale"):
                for host, msg in info.get("errors") or []:
                    lines.append("%s: %s" % (host, msg))
            return "\n".join(lines)
        if kind == "agent":
            a = p
            head = a.get("name") or "session"
            if a.get("title"):
                head += " — " + a["title"]
            lines = [head]
            state = a.get("state") or "idle"
            st = {"working": "Working", "waiting": "Waiting for you", "idle": "Idle"}.get(state, state)
            if a.get("detail"):
                st += " (%s)" % a["detail"]
            if a.get("since"):
                st += " for " + fmt_dur(now - a["since"])
            lines.append(st)
            if a.get("started"):
                lines.append("Started " + fmt_clock(a["started"]))
            if a.get("cwd"):
                lines.append(a["cwd"])
            bits = [dict(PROVIDERS).get(a["provider"], a["provider"]), a.get("host")]
            entry = {"cli": "terminal", "claude-vscode": "VS Code", "tui": "terminal"}.get(a.get("entry"), a.get("entry"))
            if entry:
                bits.append(entry)
            if a.get("remote"):
                bits.append("remote control")
            lines.append(" · ".join(b for b in bits if b))
            subs = a.get("subagents") or []
            if subs:
                lines.append("%d subagent%s running" % (len(subs), "" if len(subs) == 1 else "s"))
            for wf in a.get("workflows") or []:
                lines.append("Workflow %s: %s" % (wf.get("name") or "workflow", self.flow_progress(wf)))
            return "\n".join(lines)
        if kind in ("sub",):
            sa = p["sub"]
            bits = [sa.get("desc") or "subagent"]
            meta = " · ".join(b for b in (sa.get("type"), sa.get("model")) if b)
            if meta:
                bits.append(meta)
            bits.append("Running for " + fmt_dur(now - (sa.get("since") or now)))
            return "\n".join(bits)
        if kind == "wf":
            wf = p["wf"]
            lines = ["Workflow " + (wf.get("name") or ""),
                     ("%d of %d agents done" % (wf["done"], wf["total"]) if wf.get("total") else "Starting")
                     + (" · phase " + wf["phase"] if wf.get("phase") else ""),
                     "Running for " + fmt_dur(now - (wf.get("since") or now))]
            agents = wf.get("agents") or []
            for sa in agents[:8]:
                lines.append("  ↳ " + " · ".join(b for b in (sa.get("desc"), sa.get("model"),
                                                               fmt_dur(now - (sa.get("since") or now))) if b))
            if len(agents) > 8:
                lines.append("  +%d more" % (len(agents) - 8))
            return "\n".join(lines)
        if kind == "idle_toggle":
            return "Click to %s idle sessions" % ("hide" if p["open"] else "show")
        if kind in ("limit_msg", "note"):
            return p.get("text")
        return None

    def long_label(self, r):
        lab = r.get("label") or ""
        if lab.startswith("5h"):
            lab = "5-hour session" + lab[2:]
        elif lab.startswith("Week"):
            lab = "Weekly" + (lab[4:] if len(lab) > 4 else " (all models)")
        return lab

    def show_tip(self, text, x_root, y_root):
        self.hide_tip()
        if not text:
            return
        th = self.th
        tw = tk.Toplevel(self.root)
        tw.overrideredirect(True)
        tw.attributes("-topmost", True)
        lab = tk.Label(tw, text=text, justify="left", font=self.fs, bg=th["tip_bg"], fg=th["tip_fg"],
                       padx=self.px(8), pady=self.px(5), wraplength=self.px(340),
                       highlightthickness=1, highlightbackground=th["border"])
        lab.pack()
        tw.update_idletasks()
        w, h = tw.winfo_reqwidth(), tw.winfo_reqheight()
        vl, vt, vr, vb = self.virtual_screen()
        x = min(max(vl, x_root - w // 2), vr - w)
        y = y_root - h - self.px(14)
        if y < vt:
            y = y_root + self.px(18)
        tw.geometry("+%d+%d" % (x, y))
        self.tip = tw

    def hide_tip(self):
        if self.tip_job:
            self.root.after_cancel(self.tip_job)
            self.tip_job = None
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None

    # ---- input ---------------------------------------------------------------------------

    def row_at(self, y):
        for row in self.rows:
            if row[0] <= y < row[1]:
                return row
        return None

    def on_motion(self, ev):
        if self.drag:
            return
        row = self.row_at(ev.y)
        key = (row[0], row[2]) if row else None
        if key != self.hover:
            self.hover = key
            self.hide_tip()
            self.render()
            if row:
                text = self.tip_text(row[2], row[3], time.time())
                if text:
                    xr, yr = ev.x_root, ev.y_root
                    self.tip_job = self.root.after(450, lambda: self.show_tip(text, xr, yr))

    def on_leave(self, ev):
        self.hover = None
        self.hide_tip()
        self.render()

    def on_press(self, ev):
        self.hide_tip()
        self.drag = {"x": ev.x_root, "y": ev.y_root, "wx": self.root.winfo_x(), "wy": self.root.winfo_y(),
                     "moved": False, "row": self.row_at(ev.y)}

    def on_drag(self, ev):
        d = self.drag
        if not d:
            return
        dx, dy = ev.x_root - d["x"], ev.y_root - d["y"]
        if not d["moved"] and abs(dx) + abs(dy) < self.px(4):
            return
        d["moved"] = True
        x, y = d["wx"] + dx, d["wy"] + dy
        # snap to the work-area edges
        wl, wt, wr, wb = self.work_area()
        w, h = self.size
        snap = self.px(14)
        for edge, val in ((wl, x), (wr - w, x)):
            if abs(val - edge) < snap:
                x = edge
        for edge, val in ((wt, y), (wb - h, y)):
            if abs(val - edge) < snap:
                y = edge
        self.root.geometry("+%d+%d" % (x, y))

    def on_release(self, ev):
        d, self.drag = self.drag, None
        if not d:
            return
        if d["moved"]:
            self.remember_position()
            self.render()  # apply any size change that waited for the drag to end
            return
        row = d["row"]
        if row and row[2] == "idle_toggle":
            prov = row[3]["prov"]
            if prov in self.expanded_idle:
                self.expanded_idle.discard(prov)
            else:
                self.expanded_idle.add(prov)
            self.render()

    def on_double(self, ev):
        row = self.row_at(ev.y)
        if row and row[2] == "idle_toggle":
            return
        self.toggle("show_sessions")

    def toggle(self, key):
        self.settings[key] = not self.settings[key]
        save_settings(self.settings)
        if key == "topmost":
            self.sent_back = False
        self.apply_window_flags()
        self.render()

    def set_value(self, key, value):
        self.settings[key] = value
        save_settings(self.settings)
        if key == "theme":
            self.apply_theme()
        if key == "text_size":
            self.make_fonts()
        self.apply_window_flags()
        self.render()

    def on_menu(self, ev):
        self.hide_tip()
        row = self.row_at(ev.y)
        s = self.settings
        if getattr(self, "_menu", None) is not None:
            self._menu.destroy()
        m = self._menu = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Refresh now", command=self.refresh_now)
        if row and row[2] == "agent" and row[3].get("cwd"):
            a = row[3]
            m.add_command(label="Open folder: %s" % (a.get("name") or "session"),
                          command=lambda: self.open_folder(a))
        if self.sent_back:
            m.add_command(label="Bring to front", command=self.bring_front)
        else:
            m.add_command(label="Send to back", command=self.send_back)
        m.add_separator()
        self._vars = {}
        for key, label in (("show_sessions", "Show sessions"), ("hide_idle", "Hide idle sessions"),
                           ("pace_marker", "Show pace marker"), ("topmost", "Always on top")):
            v = tk.BooleanVar(value=bool(s[key]))
            self._vars[key] = v
            m.add_checkbutton(label=label, variable=v, command=lambda k=key: self.toggle(k))
        for key, label, options in (
                ("theme", "Theme", [("auto", "Match taskbar"), ("light", "Light"), ("dark", "Dark")]),
                ("text_size", "Text size", [("small", "Small"), ("normal", "Normal"), ("large", "Large")]),
                ("opacity", "Opacity", [(1.0, "100%"), (0.97, "97%"), (0.9, "90%"), (0.8, "80%"), (0.7, "70%")])):
            sub = tk.Menu(m, tearoff=0)
            v = tk.StringVar(value=str(s[key]))
            self._vars[key] = v
            for val, text in options:
                sub.add_radiobutton(label=text, variable=v, value=str(val),
                                    command=lambda k=key, x=val: self.set_value(k, x))
            m.add_cascade(label=label, menu=sub)
        m.add_command(label="Move to bottom-right corner", command=self.move_to_corner)
        if IS_WIN:
            v = tk.BooleanVar(value=self.startup_enabled())
            self._vars["startup"] = v
            m.add_checkbutton(label="Start with Windows", variable=v, command=self.toggle_startup)
        m.add_separator()
        m.add_command(label="Quit", command=self.quit)
        try:
            m.tk_popup(ev.x_root, ev.y_root)
        finally:
            m.grab_release()

    def open_folder(self, a):
        path = safe_folder(a.get("host") or "", a.get("cwd"))
        if not path:
            log.info("not opening the session folder: not a plain local folder")
            return
        try:
            if IS_WIN:
                os.startfile(path, "explore")  # noqa: S606 - Explorer on a folder checked above
            elif IS_MAC:
                subprocess.Popen(["open", "-R", path])  # reveal; "open" would launch an .app folder
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError:
            log.info("could not open folder")

    # ---- start with Windows --------------------------------------------------------------

    def startup_link(self):
        return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu",
                            "Programs", "Startup", "usagew.lnk")

    def startup_enabled(self):
        return os.path.exists(self.startup_link())

    def toggle_startup(self):
        link = self.startup_link()
        if os.path.exists(link):
            try:
                os.remove(link)
            except OSError:
                log.info("could not remove startup shortcut")
            return
        exe = sys.executable
        if exe.lower().endswith("python.exe"):
            exe = exe[:-len("python.exe")] + "pythonw.exe"
        env = dict(os.environ, USAGEW_LNK=link, USAGEW_TARGET=exe,
                   USAGEW_ARGS='"%s"' % os.path.abspath(__file__), USAGEW_WD=HERE)
        ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:USAGEW_LNK);"
              "$s.TargetPath=$env:USAGEW_TARGET;$s.Arguments=$env:USAGEW_ARGS;"
              "$s.WorkingDirectory=$env:USAGEW_WD;$s.Description='usagew usage widget';$s.Save()")
        try:
            subprocess.run([POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                           creationflags=C.NO_WINDOW, timeout=30, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            log.info("could not create startup shortcut")

    # ---- lifecycle -----------------------------------------------------------------------

    def quit(self):
        if self.wsl:
            self.wsl.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()
        if self.wsl:
            self.wsl.stop()


def single_instance():
    """Return a handle that must stay alive, or None if another widget is already running."""
    if IS_WIN:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        h = k32.CreateMutexW(None, False, "Local\\%s-widget" % APP)
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return h
    import fcntl
    os.makedirs(SETTINGS_DIR, exist_ok=True)
    fh = open(os.path.join(SETTINGS_DIR, "widget.lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return fh


def main():
    lock = single_instance()
    if lock is None:
        return 0
    log.info("usagew widget %s starting", C.VERSION)
    try:
        Widget().run()
    except Exception:
        log.exception("widget crashed")
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())

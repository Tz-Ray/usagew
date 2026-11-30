#!/usr/bin/env python3
"""usagew collector: subscription usage limits and live agent sessions for one machine.

Reads what Claude Code and the Codex CLI already keep on disk, plus each tool's own usage
endpoint, and prints JSON snapshots. Standard library only; runs on Python 3.8+ on Linux
(including WSL), macOS and Windows.

    python3 collector.py --once      print one snapshot (pretty) and exit
    python3 collector.py --stream    print one JSON line per change (plus a heartbeat)

Data sources, freshest first:
  Claude  ~/.claude/usagew/rate_limits.json   written by the optional status line tap on
                                              every status line refresh (see statusline_tap.py)
          GET api.anthropic.com/api/oauth/usage  the endpoint Claude Code's /usage uses,
                                              called with the local Claude Code login
  Codex   ~/.codex/sessions/**/rollout-*.jsonl  rate limits logged after every Codex turn
          `codex app-server` account/rateLimits/read
  Agents  ~/.claude/sessions/<pid>.json         Claude Code's live-session registry
          ~/.claude/projects/*/<session>/subagents/*.meta.json
          ~/.claude/projects/*/<session>/subagents/workflows/<run>/journal.jsonl (workflows)
          running `codex` processes + their rollout files

Credentials are only read to make the usage request; they are never printed, logged, cached
or refreshed here (refreshing would rotate the token under Claude Code's feet).
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

VERSION = "0.1.0"
SCHEMA = 1

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
TAP_FILE = os.path.join(CLAUDE_DIR, "usagew", "rate_limits.json")

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USER_AGENT = "usagew/" + VERSION

CHILD_MARKER = "USAGEW_CHILD"      # env var set on processes we spawn, so we never list them
SUBAGENT_STALE_S = 20 * 60         # an unfinished subagent with no writes for this long is dead
CODEX_BUSY_STALE_S = 30 * 60       # an open Codex turn with no writes for this long is idle
TICK_S = 2.0
HEARTBEAT_S = 30.0
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: no console flash under pythonw


# --------------------------------------------------------------------------- small helpers

def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def num(v):
    """A finite float, or None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            return None
    else:
        return None
    return f if math.isfinite(f) else None


_FRACTION = re.compile(r"^(.*T[0-9:]+)\.(\d+)(.*)$")


def parse_ts(v):
    """ISO-8601 text, epoch seconds or epoch milliseconds -> epoch seconds (float) or None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if not math.isfinite(v) or v <= 0:
            return None
        return v / 1000.0 if v > 1e11 else float(v)
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    try:
        return parse_ts(float(s))
    except ValueError:
        pass
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    m = _FRACTION.match(s)
    if m:  # Python 3.8's fromisoformat wants exactly 6 fraction digits
        s = m.group(1) + "." + (m.group(2) + "000000")[:6] + m.group(3)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def host_label():
    distro = os.environ.get("WSL_DISTRO_NAME")
    if distro:
        return "WSL " + distro
    if IS_WIN:
        return "Windows"
    if IS_MAC:
        return "macOS"
    return "Linux"


def base_name(path):
    if not path:
        return None
    return os.path.basename(str(path).rstrip("/\\")) or str(path)


# --------------------------------------------------------------------------- processes

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FILETIME)] * 4
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p,
                                                 ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    def _win_open(pid):
        return _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION

    def win_creation_filetime(pid):
        """Process creation time as a FILETIME integer, or None if the process is gone."""
        h = _win_open(pid)
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            if _k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:  # STILL_ACTIVE
                return None
            c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if not _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return None
            return (c.hi << 32) | c.lo
        finally:
            _k32.CloseHandle(h)

    def win_cmdline(pid):
        h = _win_open(pid)
        if not h:
            return None
        try:
            size = 1 << 16
            buf = ctypes.create_string_buffer(size)
            ret = ctypes.c_ulong()
            # 60 = ProcessCommandLineInformation (Windows 8.1+); buffer starts with a UNICODE_STRING
            if _ntdll.NtQueryInformationProcess(h, 60, buf, size, ctypes.byref(ret)) != 0:
                return None
            length = ctypes.c_ushort.from_buffer(buf, 0).value
            ptr = ctypes.c_void_p.from_buffer(buf, ctypes.sizeof(ctypes.c_void_p)).value
            return ctypes.wstring_at(ptr, length // 2) if ptr else None
        finally:
            _k32.CloseHandle(h)

    def win_processes():
        """[(pid, ppid, exe_name)] for every process."""
        out = []
        snap = _k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == _INVALID_HANDLE:
            return out
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                out.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
                ok = _k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            _k32.CloseHandle(snap)
        return out


def filetime_to_epoch(ft):
    return (ft - 116444736000000000) / 1e7


_LINUX_BOOT = None
_CLK_TCK = None


def _linux_boot_and_tck():
    global _LINUX_BOOT, _CLK_TCK
    if _LINUX_BOOT is None:
        try:
            with open("/proc/stat") as fh:
                for line in fh:
                    if line.startswith("btime"):
                        _LINUX_BOOT = int(line.split()[1])
                        break
        except OSError:
            _LINUX_BOOT = 0
        try:
            _CLK_TCK = os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError, AttributeError):
            _CLK_TCK = 100
    return _LINUX_BOOT or 0, _CLK_TCK or 100


def linux_stat(pid):
    """Fields of /proc/<pid>/stat after the command name: [state, ppid, ..., starttime@19]."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        return raw.rsplit(")", 1)[1].split()
    except IndexError:
        return None


def linux_start_epoch(stat_fields):
    boot, tck = _linux_boot_and_tck()
    try:
        return boot + int(stat_fields[19]) / float(tck)
    except (IndexError, ValueError):
        return None


def linux_pid_namespace():
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def pid_alive(pid, proc_start=None, pid_domain=None):
    """True if `pid` is running and (when known) is the same process that registered."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if IS_LINUX:
        if pid_domain and "pid:[" in str(pid_domain):
            ns = linux_pid_namespace()
            if ns and not str(pid_domain).endswith(ns):
                return False  # registered in another pid namespace (e.g. before a WSL restart)
        st = linux_stat(pid)
        if st is None or st[0] in ("Z", "X"):
            return False
        return proc_start is None or str(proc_start) == st[19]
    if IS_WIN:
        ft = win_creation_filetime(pid)
        if ft is None:
            return False
        if proc_start is None:
            return True
        try:
            return abs(int(proc_start) - ft) < 20000000  # within 2 s
        except (TypeError, ValueError):
            return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def process_table():
    """{pid: {"ppid", "name"}} for the local machine (Linux and Windows only)."""
    table = {}
    if IS_LINUX:
        try:
            names = os.listdir("/proc")
        except OSError:
            return table
        for n in names:
            if not n.isdigit():
                continue
            try:
                fd = os.open("/proc/%s/comm" % n, os.O_RDONLY)
                try:
                    comm = os.read(fd, 64)
                finally:
                    os.close(fd)
            except OSError:
                continue
            table[int(n)] = {"name": comm.decode("utf-8", "replace").strip(), "ppid": None}
        return table
    if IS_WIN:
        for pid, ppid, exe in win_processes():
            table[pid] = {"name": exe.lower(), "ppid": ppid}
    return table


def linux_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def linux_rollout_fds(pid):
    """Codex rollout logs a process has open."""
    out = []
    try:
        fds = os.listdir("/proc/%d/fd" % pid)
    except OSError:
        return out
    for fd in fds:
        try:
            target = os.readlink("/proc/%d/fd/%s" % (pid, fd))
        except OSError:
            continue
        if "/rollout-" in target and target.endswith(".jsonl"):
            out.append(target)
    return out


def linux_has_marker(pid):
    try:
        with open("/proc/%d/environ" % pid, "rb") as fh:
            return (CHILD_MARKER.encode() + b"=") in fh.read()
    except OSError:
        return False


# --------------------------------------------------------------------------- limit rows

def window_label(mins):
    if not mins:
        return "Limit"
    mins = int(round(mins))
    if mins == 300:
        return "5h"
    if mins == 10080:
        return "Week"
    if mins == 1440:
        return "Day"
    if mins % 1440 == 0:
        return "%dd" % (mins // 1440)
    if mins % 60 == 0:
        return "%dh" % (mins // 60)
    return "%dm" % mins


_CLAUDE_GROUP_WINDOWS = {"session": 5 * 3600, "five_hour": 5 * 3600, "weekly": 7 * 86400,
                         "daily": 86400}


def claude_label(kind, group, scope_name):
    k, g = (kind or "").lower(), (group or "").lower()
    if k in ("session", "five_hour") or g in ("session", "five_hour"):
        base = "5h"
    elif g == "weekly" or k.startswith("weekly") or k.startswith("seven_day"):
        base = "Week"
    elif g == "daily":
        base = "Day"
    elif g == "monthly":
        base = "Month"
    else:
        base = (kind or group or "Limit").replace("_", " ").strip().capitalize()
    return base + (" · " + scope_name if scope_name else "")


def claude_window_s(kind, group):
    k, g = (kind or "").lower(), (group or "").lower()
    if k in _CLAUDE_GROUP_WINDOWS:
        return _CLAUDE_GROUP_WINDOWS[k]
    if g in _CLAUDE_GROUP_WINDOWS:
        return _CLAUDE_GROUP_WINDOWS[g]
    if k.startswith("weekly") or k.startswith("seven_day"):
        return 7 * 86400
    return None


def claude_rank(kind, group):
    """Fixed display order: the 5-hour session window (Pro/Max) first, then the all-models
    week, then any per-model or per-surface weekly meter, then anything newer."""
    k, g = (kind or "").lower(), (group or "").lower()
    if k in ("session", "five_hour") or g in ("session", "five_hour"):
        return 0
    if k in ("weekly_all", "seven_day"):
        return 1
    if g == "weekly" or k.startswith("weekly") or k.startswith("seven_day"):
        return 2
    return 3


def _make_row(provider, key, label, pct, resets_at, window_s, as_of, source, order,
              severity=None, kind=None, scope=None):
    return {"provider": provider, "key": key, "label": label, "pct": round(float(pct), 2),
            "resets_at": resets_at, "window_s": window_s, "severity": severity, "kind": kind,
            "scope": scope, "as_of": as_of, "source": source, "order": order}


def claude_rows_from_limits(limits, as_of, source):
    """Rows from the server's `limits[]` list (usage endpoint body or status line payload)."""
    rows = []
    for i, item in enumerate(limits or []):
        if not isinstance(item, dict):
            continue
        pct = num(item.get("percent"))
        if pct is None:
            continue
        kind = str(item.get("kind") or "limit")
        group = str(item.get("group") or "")
        scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
        scope_name = None
        for part in ("model", "surface"):
            val = scope.get(part)
            if isinstance(val, dict) and val.get("display_name"):
                scope_name = str(val["display_name"])
                break
        key = "claude:" + kind + (":" + str(scope_name).lower() if scope_name else "")
        rows.append(_make_row("claude", key, claude_label(kind, group, scope_name), pct,
                              parse_ts(item.get("resets_at")), claude_window_s(kind, group),
                              as_of, source, claude_rank(kind, group) * 100 + i,
                              severity=item.get("severity"), kind=kind, scope=scope_name))
    return rows


# legacy top-level buckets -> (kind, scope display name)
_LEGACY_BUCKETS = [("five_hour", "session", None), ("seven_day", "weekly_all", None),
                   ("seven_day_opus", "weekly_scoped", "Opus"),
                   ("seven_day_sonnet", "weekly_scoped", "Sonnet")]


def claude_rows_from_legacy(obj, as_of, source):
    """Rows from five_hour / seven_day / seven_day_<model> objects (endpoint or status line)."""
    rows = []
    known = {b[0] for b in _LEGACY_BUCKETS}
    buckets = list(_LEGACY_BUCKETS)
    for name, val in (obj or {}).items():  # any other seven_day_<x> bucket with data
        if name not in known and name.startswith("seven_day_") and isinstance(val, dict) \
                and ("utilization" in val or "used_percentage" in val):
            buckets.append((name, "weekly_scoped", name[len("seven_day_"):].replace("_", " ").title()))
    for i, (name, kind, scope_name) in enumerate(buckets):
        val = (obj or {}).get(name)
        if not isinstance(val, dict):
            continue
        pct = num(val.get("used_percentage"))
        if pct is None:
            pct = num(val.get("utilization"))
        if pct is None:
            continue
        group = "session" if kind == "session" else "weekly"
        key = "claude:" + kind + (":" + scope_name.lower() if scope_name else "")
        rows.append(_make_row("claude", key, claude_label(kind, group, scope_name), pct,
                              parse_ts(val.get("resets_at")), claude_window_s(kind, group),
                              as_of, source, claude_rank(kind, group) * 100 + 50 + i,
                              kind=kind, scope=scope_name))
    return rows


def claude_rows(payload, as_of, source):
    """(rows, full) from a usage endpoint body or a status line `rate_limits` object.

    `full` means the payload carried the server's complete list of meters, so meters missing
    from it no longer apply. The legacy buckets come from rate-limit response headers in the
    status line payload, which can be newer than the cached `limits[]`, so they are merged in.
    """
    if not isinstance(payload, dict):
        return [], False
    legacy = claude_rows_from_legacy(payload, as_of, source)
    limits = payload.get("limits")
    if not isinstance(limits, list):
        return legacy, False
    rows = claude_rows_from_limits(limits, as_of, source)
    by_key = {r["key"]: r for r in rows}
    for lr in legacy:  # keep the server's row (label, order, severity); take the fresher reading
        base = by_key.get(lr["key"])
        if base is not None:
            merged = merge_row(base, lr)
            base["pct"], base["resets_at"] = merged["pct"], merged["resets_at"]
    return rows, True


def codex_rows(by_id, as_of, source):
    """Rows from Codex rate limits: {limit_id: {primary, secondary, ...}} in either the
    app-server (camelCase) or rollout-log (snake_case) shape."""
    rows = []
    for idx, (lid, rl) in enumerate((by_id or {}).items()):
        if not isinstance(rl, dict):
            continue
        lid = lid or rl.get("limitId") or rl.get("limit_id") or "codex"
        lname = rl.get("limitName") or rl.get("limit_name")
        for slot in ("primary", "secondary"):
            w = rl.get(slot)
            if not isinstance(w, dict):
                continue
            pct = num(w.get("usedPercent", w.get("used_percent")))
            if pct is None:
                continue
            mins = num(w.get("windowDurationMins", w.get("window_minutes")))
            resets = parse_ts(w.get("resetsAt", w.get("resets_at")))
            if resets is None and num(w.get("resets_in_seconds")) is not None:
                resets = as_of + num(w.get("resets_in_seconds"))
            label = window_label(mins)
            if lid != "codex":
                label = (lname or str(lid).replace("_", " ").title()) + " · " + label
            key = "codex:%s:%s" % (lid, int(mins) if mins else slot)
            order = idx * 100000 + (int(mins) if mins else (1 if slot == "primary" else 2))
            rows.append(_make_row("codex", key, label, pct, resets, mins * 60 if mins else None,
                                  as_of, source, order, kind=str(lid)))
    return rows


SAME_WINDOW_SLACK_S = 180


def merge_row(cur, new, now=None):
    """Combine two readings of one meter. Usage only grows inside a window, so a lower
    reading of the same window is older news; a later reset time means a newer window."""
    if cur is None:
        return dict(new)
    now = time.time() if now is None else now
    ca, na = cur.get("resets_at"), new.get("resets_at")
    if ca is not None and ca <= now and (na is None or na > now):
        return dict(new)                         # current window already reset
    if na is not None and na <= now and (ca is None or ca > now):
        return dict(cur)                         # new reading is from an expired window
    if ca is not None and na is not None and abs(ca - na) > SAME_WINDOW_SLACK_S:
        return dict(new) if na > ca else dict(cur)
    newer, older = (new, cur) if new.get("as_of", 0) >= cur.get("as_of", 0) else (cur, new)
    out = dict(newer)
    if older["pct"] > out["pct"]:
        out["pct"] = older["pct"]
        if older.get("severity"):
            out["severity"] = older["severity"]
    if out.get("resets_at") is None:
        out["resets_at"] = older.get("resets_at")
    out["as_of"] = max(cur.get("as_of", 0), new.get("as_of", 0))
    return out


class RowStore:
    """The best current reading of each meter for one provider."""

    def __init__(self):
        self.rows = {}

    def apply(self, rows, full, as_of, now=None):
        changed = False
        keys = set()
        for r in rows:
            keys.add(r["key"])
            cur = self.rows.get(r["key"])
            merged = merge_row(cur, r, now)
            if cur is not None and not full:
                # a partial reading (e.g. the status line's legacy buckets) updates the number,
                # not the server's ordering; its missing severity only stands if nothing changed
                merged["order"] = cur.get("order", merged.get("order"))
                if not merged.get("severity") and merged["pct"] == cur["pct"]:
                    merged["severity"] = cur.get("severity")
            if merged != self.rows.get(r["key"]):
                self.rows[r["key"]] = merged
                changed = True
        if full:
            for k in list(self.rows):
                if k not in keys and self.rows[k].get("as_of", 0) <= as_of:
                    del self.rows[k]
                    changed = True
            for r in rows:  # the server's order wins
                if r["key"] in self.rows:
                    self.rows[r["key"]]["order"] = r["order"]
        return changed

    def list(self):
        return sorted(self.rows.values(), key=lambda r: (r.get("order", 0), r["key"]))


# --------------------------------------------------------------------------- credentials

def claude_access_token():
    """(token, expires_at_epoch) from the local Claude Code login, or (None, None)."""
    data = None
    path = os.path.join(CLAUDE_DIR, ".credentials.json")
    if os.path.exists(path):
        data = read_json(path)
    elif IS_MAC:
        try:
            out = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0:
                data = json.loads(out.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            data = None
    oauth = (data or {}).get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        return None, None
    return oauth["accessToken"], parse_ts(oauth.get("expiresAt"))


def claude_login_mtime():
    return mtime(os.path.join(CLAUDE_DIR, ".credentials.json"))


class PollError(Exception):
    def __init__(self, msg, retry_s, quiet=False):
        Exception.__init__(self, msg)
        self.msg = msg
        self.retry_s = retry_s
        self.quiet = quiet  # "nothing to do on this machine", not a problem worth showing


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the login token goes to the usage endpoint and nowhere else


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch_claude_usage():
    token, expires = claude_access_token()
    if not token:
        raise PollError("No Claude Code login on this machine", 300, quiet=True)
    if expires and expires < time.time() + 30:
        raise PollError("Claude login expired; it renews next time Claude Code runs", 60)
    req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
        "Authorization": "Bearer " + token,
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    try:
        with _OPENER.open(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise PollError("Claude login rejected (%d); open Claude Code to renew it" % e.code, 600)
        if e.code == 429:
            retry = num(e.headers.get("Retry-After")) if e.headers else None
            raise PollError("Claude usage endpoint is rate limiting; retrying later",
                            max(120, retry or 300))
        raise PollError("Claude usage endpoint error %d" % e.code, 180)
    except (urllib.error.URLError, OSError, ValueError):
        raise PollError("Can't reach Claude usage endpoint", 90)


# --------------------------------------------------------------------------- Codex binary

def _codex_candidates():
    names = ["codex.exe", "codex.cmd", "codex"] if IS_WIN else ["codex"]
    found = []
    for n in names:
        p = shutil.which(n)
        if p:
            found.append(p)
    dirs = [os.path.join(HOME, ".npm-global", "bin"), os.path.join(HOME, ".local", "bin"),
            "/usr/local/bin", "/opt/homebrew/bin", os.path.join(HOME, ".bun", "bin"),
            os.path.join(HOME, ".volta", "bin")]
    dirs += sorted(glob.glob(os.path.join(HOME, ".nvm", "versions", "node", "*", "bin")), reverse=True)
    if IS_WIN:
        appdata = os.environ.get("APPDATA")
        if appdata:
            dirs.insert(0, os.path.join(appdata, "npm"))
    for d in dirs:
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                found.append(p)
    return found


def _native_codex_near(path):
    """The platform binary bundled inside the npm package, so node isn't needed."""
    real = os.path.realpath(path)
    roots = []
    if real.endswith(".js"):
        roots.append(os.path.dirname(os.path.dirname(real)))          # .../@openai/codex
    if IS_WIN:
        roots.append(os.path.join(os.path.dirname(real), "node_modules", "@openai", "codex"))
    exe = "codex.exe" if IS_WIN else "codex"
    for root in roots:
        for pattern in ("node_modules/@openai/codex-*/vendor/*/bin/" + exe,
                        "node_modules/@openai/codex-*/vendor/*/codex/" + exe,
                        "vendor/*/bin/" + exe, "vendor/*/codex/" + exe):
            hits = sorted(glob.glob(os.path.join(root, pattern)))
            if hits:
                return hits[0]
    return None


def _is_script(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return True


def find_codex_command():
    override = os.environ.get("USAGEW_CODEX_BIN")
    if override:
        return [override]
    cands = _codex_candidates()
    if not IS_WIN:  # inside WSL, PATH also lists Windows folders whose shims can't run here
        cands = [c for c in cands if not os.path.realpath(c).startswith("/mnt/")]
    for cand in cands:
        native = _native_codex_near(cand)
        if native:
            return [native]
    for cand in cands:
        real = os.path.realpath(cand)
        if IS_WIN:
            if real.lower().endswith(".exe"):
                return [real]
        elif not _is_script(real):
            return [real]
    if cands and not IS_WIN:  # last resort: a node shim (we add node's folder to PATH when running it)
        return [cands[0]]
    return None


def _child_env(extra_path=None):
    env = dict(os.environ)
    env[CHILD_MARKER] = "1"
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        env.pop(k, None)  # never let a child fall back to pay-per-token API billing
    if extra_path:
        env["PATH"] = os.pathsep.join(extra_path + [env.get("PATH", "")])
    return env


# --------------------------------------------------------------------------- Codex rollouts

class RolloutFile:
    __slots__ = ("path", "offset", "partial", "meta", "turn_open", "waiting", "last_event")

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.partial = b""
        self.meta = {}
        self.turn_open = False
        self.waiting = False
        self.last_event = None


_TS_PREFIX = re.compile(rb'\s*\{\s*"timestamp"\s*:\s*"([^"]{10,40})"')


class RolloutWatcher:
    """Tails recently written Codex rollout logs: turn state and the rate limits each turn logs."""

    FIRST_READ_TAIL = 512 * 1024
    LIST_EVERY_S = 15     # how often to look for new (or resumed) logs in the day folders
    FRESH_S = 6 * 3600    # logs untouched for longer are ignored unless a running codex holds them

    def __init__(self, codex_home):
        self.home = codex_home
        self.files = {}
        self.listed_at = 0.0
        self.index_mtime = None
        self.thread_names = {}

    def _recent_dirs(self):
        base = os.path.join(self.home, "sessions")
        days = set()
        now = datetime.now()
        for delta in (0, 1, 2):
            for d in (now - timedelta(days=delta), datetime.now(timezone.utc) - timedelta(days=delta)):
                days.add(os.path.join(base, d.strftime("%Y"), d.strftime("%m"), d.strftime("%d")))
        return [d for d in days if os.path.isdir(d)]

    def scan(self, extra_paths=(), now=None):
        """Read new lines. Returns the list of (ts, rate_limits) found, oldest first."""
        now = time.time() if now is None else now
        found = []
        held = set(extra_paths)
        for p in held:
            if p not in self.files:
                self.files[p] = RolloutFile(p)
        if now - self.listed_at >= self.LIST_EVERY_S:
            self.listed_at = now
            for d in self._recent_dirs():
                try:
                    names = os.listdir(d)
                except OSError:
                    continue
                for name in names:
                    p = os.path.join(d, name)
                    if p in self.files or not (name.startswith("rollout-") and name.endswith(".jsonl")):
                        continue
                    mt = mtime(p)
                    if mt is not None and now - mt <= self.FRESH_S:
                        self.files[p] = RolloutFile(p)
        for p, rf in list(self.files.items()):
            try:
                st = os.stat(p)
            except OSError:
                del self.files[p]
                continue
            if now - st.st_mtime > 86400 and p not in held:  # nobody wrote to it for a day
                del self.files[p]
                continue
            found.extend(self._read(rf, st.st_size))
        found.sort(key=lambda x: x[0])
        return found

    def _read(self, rf, size):
        if size < rf.offset:  # truncated / replaced
            rf.offset, rf.partial = 0, b""
        if size == rf.offset:
            return []
        out = []
        try:
            with open(rf.path, "rb") as fh:
                if rf.offset == 0:
                    first = fh.readline()
                    self._event(rf, first, out)
                    start = max(fh.tell(), size - self.FIRST_READ_TAIL)
                    if start > fh.tell():
                        fh.seek(start)
                        fh.readline()  # drop the partial line we landed in
                else:
                    fh.seek(rf.offset)
                data = rf.partial + fh.read(max(0, size - fh.tell()))
                rf.offset = fh.tell()
        except OSError:
            return []
        lines = data.split(b"\n")
        rf.partial = lines.pop() if lines else b""
        for line in lines:
            self._event(rf, line, out)
        return out

    def _event(self, rf, line, out):
        if b'"event_msg"' not in line and b'"session_meta"' not in line:
            # model output and tool results: big, and all we need from them is the time
            m = _TS_PREFIX.match(line)
            ts = parse_ts(m.group(1).decode("ascii", "replace")) if m else None
            if ts:
                rf.last_event = ts
            return
        line = line.strip()
        if not line:
            return
        try:
            o = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        ts = parse_ts(o.get("timestamp"))
        typ = o.get("type")
        p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
        if typ == "session_meta":
            rf.meta = {"id": p.get("id"), "cwd": p.get("cwd"), "source": p.get("source"),
                       "originator": p.get("originator"), "ts": parse_ts(p.get("timestamp")) or ts}
            return
        if ts:
            rf.last_event = ts
        if typ != "event_msg":
            return
        pt = str(p.get("type") or "")
        if pt == "task_started" or pt == "turn_started":
            rf.turn_open, rf.waiting = True, False
        elif pt in ("task_complete", "turn_complete", "turn_aborted", "task_aborted", "shutdown_complete"):
            rf.turn_open, rf.waiting = False, False
        elif "approval_request" in pt or pt in ("request_user_input", "elicitation_request"):
            rf.waiting = True
        elif pt in ("exec_command_begin", "agent_message", "agent_reasoning", "patch_apply_begin"):
            rf.waiting = False
        if pt == "token_count" and isinstance(p.get("rate_limits"), dict):
            out.append((ts or time.time(), p["rate_limits"]))

    def thread_name(self, thread_id):
        if not thread_id:
            return None
        path = os.path.join(self.home, "session_index.jsonl")
        mt = mtime(path)
        if mt and mt != self.index_mtime:
            self.index_mtime = mt
            names = {}
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            o = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(o, dict) and o.get("id") and o.get("thread_name"):
                            names[o["id"]] = o["thread_name"]
            except OSError:
                pass
            self.thread_names = names
        return self.thread_names.get(thread_id)


# --------------------------------------------------------------------------- Claude sessions

# "shell" is what Claude Code writes for an idle session whose prompt is in shell (!) mode
_CLAUDE_IDLE_STATUSES = ("idle", "shell", "")
_SID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_WF_RUN_RE = re.compile(r"wf_[A-Za-z0-9_-]{1,64}")
_AGENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
# a background task's end, as Claude Code queues it for the session; for a subagent the task id is
# its agent id. A stopped subagent is never marked finished in its meta, so this is how we know.
# Only the timestamped "enqueue" line counts: request copies in the transcript repeat old notices.
_TASK_END_RE = re.compile(rb"<task-id>([A-Za-z0-9_-]{1,64})</task-id>(?:(?!<task-id>).){0,800}?"
                          rb"<status>(completed|failed|killed|stopped)</status>", re.S)
STOP_SLACK_S = 5   # a stopped subagent's last write lands just after its stop notice
_WF_RUN_IN_TEXT_RE = re.compile(r"\b(wf_[A-Za-z0-9_-]{1,64})")
_META_NAME_RE = re.compile(r"""\bname\s*:\s*['"]([^'"\n]{1,120})['"]""")

def _text(v):
    return v if isinstance(v, str) and v else None


def _before(t, proc_started, slack=2.0):
    """True when something last wrote before the current session process started: a subagent or
    workflow left over from an earlier run of the same session (killed, then resumed)."""
    return proc_started is not None and t < proc_started - slack


class ClaudeSessions:
    """Live Claude Code sessions from the session registry, with titles and running subagents.

    Everything is cached between ticks, so the cost per tick stays small with many sessions:
    a session file is parsed again only when it changes, a transcript is read only where it
    grew, and a subagent folder is fully listed only when it changes (or every 15 s)."""

    LOCATE_EVERY_S, GLOB_EVERY_S = 10, 60
    SUB_FULL_EVERY_S = 15
    TITLE_HEAD = TITLE_TAIL = 256 * 1024
    TITLE_STEP_MAX = 1024 * 1024
    DEEP_TAIL = 4 * 1024 * 1024

    def __init__(self, claude_dir):
        self.dir = claude_dir
        self.files = {}  # session file -> ((mtime, size), parsed)
        self.state = {}  # session id -> dict of what we've learned about it

    def _locate(self, s, sid, cwd, now):
        if s.get("transcript") or now - s.get("located_at", -1e9) < self.LOCATE_EVERY_S:
            return s.get("transcript")
        s["located_at"] = now
        proj = os.path.join(self.dir, "projects")
        tr = None
        if cwd:  # Claude Code names the project folder after the cwd, non-alphanumerics as "-"
            guess = os.path.join(proj, re.sub(r"[^A-Za-z0-9]", "-", str(cwd)), sid + ".jsonl")
            tr = guess if os.path.isfile(guess) else None
        if tr is None and now - s.get("globbed_at", -1e9) >= self.GLOB_EVERY_S:
            s["globbed_at"] = now
            found = glob.glob(os.path.join(proj, "*", sid + ".jsonl"))
            tr = found[0] if found else None
        s["transcript"] = tr
        return tr

    def _title(self, s, transcript):
        """The session's title, from what was appended to its transcript since last time (plus,
        on the first look, its start and end). Task-end notices are picked up on the way."""
        try:
            size = os.path.getsize(transcript)
        except OSError:
            s["transcript"] = None  # moved or deleted: look for it again
            return s.get("custom") or s.get("ai")
        off = s.get("title_off")
        if off == size:
            return s.get("custom") or s.get("ai")
        if off is None or size < off:  # first look, or replaced: its start (titles are written
            spans = [(0, min(size, self.TITLE_HEAD))]  # early) and its end (renames are appended)
            if size > self.TITLE_HEAD:
                spans.append((max(self.TITLE_HEAD, size - self.TITLE_TAIL), size))
        else:  # only what was appended since last time
            spans = [(max(off, size - self.TITLE_STEP_MAX), size)]
            if spans[0][0] > off:
                s["deep_done"] = False  # a burst was skipped: a stop notice may be in it
        try:
            with open(transcript, "rb") as fh:
                for a, b in spans:
                    fh.seek(a)
                    chunk = fh.read(b - a)
                    cut = chunk.rfind(b"\n") + 1
                    if b == size:
                        s["title_off"] = a + cut  # an unfinished last line is read again next time
                    for line in chunk[:cut].split(b"\n"):
                        if b'-title"' in line:
                            self._title_line(s, line)
                        self._transcript_events(s, line)
        except OSError:
            pass
        return s.get("custom") or s.get("ai")

    def _deep_ends(self, s, transcript):
        """Task ends and workflow launches from further back (the last 4 MB, well over 20 minutes
        of a busy session), read once per session and only when a subagent looks unfinished or a
        running workflow has no name yet: the first look at a transcript covers just its start
        and end, so an earlier stop or launch would be missed."""
        s["deep_done"] = True
        try:
            with open(transcript, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - self.DEEP_TAIL))
                chunk = fh.read(self.DEEP_TAIL)
        except OSError:
            return
        for line in chunk.split(b"\n"):
            self._transcript_events(s, line)

    def _transcript_events(self, s, line):
        if b'"api-request-blob"' in line:  # copies of whole requests: nothing new in them
            return
        if b"<task-id>" in line and b'"enqueue"' in line:
            self._task_ends(s, line)
        if b'"Workflow"' in line or b"Workflow launched" in line:
            self._workflow_launch(s, line)

    @staticmethod
    def _workflow_launch(s, line):
        """A workflow started from a saved script or by name has no named copy of its script, so
        its name comes from the call that started it; the call's result names the run."""
        try:
            o = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        msg = o.get("message") if isinstance(o, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            return
        calls = s.setdefault("wf_calls", {})
        for x in content:
            if not isinstance(x, dict):
                continue
            if x.get("type") == "tool_use" and x.get("name") == "Workflow" and isinstance(x.get("input"), dict):
                i, name = x["input"], _text(x["input"].get("name"))
                if not name and isinstance(i.get("script"), str):
                    m = _META_NAME_RE.search(i["script"])
                    name = m.group(1) if m else None
                if not name and isinstance(i.get("scriptPath"), str):
                    base = re.split(r"[\\/]", i["scriptPath"])[-1]
                    name = re.sub(r"(-wf_[A-Za-z0-9_-]+)?\.[A-Za-z]+$", "", base) or None
                if name and isinstance(x.get("id"), str):
                    calls[x["id"]] = name
                    if len(calls) > 50:
                        calls.pop(next(iter(calls)))
            elif x.get("type") == "tool_result" and x.get("tool_use_id") in calls:
                m = _WF_RUN_IN_TEXT_RE.search(json.dumps(x.get("content"))[:20000])
                if m:
                    names = s.setdefault("wf_names", {})
                    names[m.group(1)] = (calls.pop(x["tool_use_id"]), parse_ts(o.get("timestamp")))
                    if len(names) > 200:
                        names.pop(next(iter(names)))

    @staticmethod
    def _task_ends(s, line):
        try:
            o = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(o, dict) or o.get("type") != "queue-operation" or o.get("operation") != "enqueue":
            return
        when = parse_ts(o.get("timestamp"))
        if when is None:
            return
        ends = s.setdefault("task_ends", {})
        for tid, _status in _TASK_END_RE.findall(line):
            ends[tid.decode("ascii")] = when
        if len(ends) > 1000:  # keep the newest half
            s["task_ends"] = dict(sorted(ends.items(), key=lambda kv: kv[1])[500:])

    @staticmethod
    def _title_line(s, line):
        try:
            o = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        if o.get("type") == "custom-title":
            s["custom"] = o.get("customTitle") or o.get("title") or s.get("custom")
        elif o.get("type") == "ai-title":
            s["ai"] = o.get("aiTitle") or o.get("title") or s.get("ai")

    def _subagents(self, s, transcript, sid, now, proc_started=None):
        if not transcript:
            return []
        subdir = os.path.join(os.path.dirname(transcript), sid, "subagents")
        try:
            dir_mt = os.stat(subdir).st_mtime
        except OSError:
            return []
        if dir_mt != s.get("sub_dir_mt") or now - s.get("sub_full_at", -1e9) >= self.SUB_FULL_EVERY_S:
            # new files (or a long while): look at every subagent; otherwise only the running ones
            try:
                names = os.listdir(subdir)
            except OSError:
                return []
            s["sub_dir_mt"], s["sub_full_at"], s["sub_names"] = dir_mt, now, set(names)
            check = [n for n in names if n.endswith(".jsonl")]
        else:
            check = s.get("sub_live", [])
        metas, fresh, live, out = s.get("sub_meta", {}), [], [], []
        for name in check:
            mt = mtime(os.path.join(subdir, name))
            if mt is None or now - mt > SUBAGENT_STALE_S or _before(mt, proc_started):
                continue
            fresh.append(name)
            meta_name = name[:-len(".jsonl")] + ".meta.json"
            meta_mt = mtime(os.path.join(subdir, meta_name)) if meta_name in s["sub_names"] else None
            cached = metas.get(name)
            if cached and cached[0] == meta_mt:
                meta = cached[1]
            else:
                meta = read_json(os.path.join(subdir, meta_name)) if meta_mt else {}
                metas[name] = (meta_mt, meta)
            if not isinstance(meta, dict) or meta.get("finished") is True:
                continue
            aid = name[len("agent-"):-len(".jsonl")]
            if aid not in s.get("task_ends", {}) and not s.get("deep_done"):
                self._deep_ends(s, transcript)  # looks unfinished: was it stopped before we started?
            ended = s.get("task_ends", {}).get(aid)
            if ended is not None and mt <= ended + STOP_SLACK_S:
                continue  # stopped or failed (unless it was resumed and wrote again since)
            live.append(name)
            out.append({"desc": _text(meta.get("description")) or _text(meta.get("agentType")) or "subagent",
                        "type": _text(meta.get("agentType")), "model": _text(meta.get("model")), "since": meta_mt or mt})
        s["sub_live"] = live
        s["sub_meta"] = {n: metas[n] for n in fresh}  # only what we may need again soon
        out.sort(key=lambda a: a["since"])
        return out

    def _workflows(self, s, transcript, sid, now, proc_started=None):
        """Running workflows of a session. A run keeps a journal of "started"/"result" events and
        its agents' logs in <sid>/subagents/workflows/<run>/; <sid>/workflows/<run>.json appears
        when it ends (completed, failed or killed). A run that stopped writing before the session's
        process started was cut off by a restart (no end file then). Ended runs aren't read again."""
        if not transcript:
            return []
        base = os.path.join(os.path.dirname(transcript), sid)
        runs_dir = os.path.join(base, "subagents", "workflows")
        runs, ended = s.setdefault("wf_runs", {}), s.setdefault("wf_ended", set())
        dir_mt = mtime(runs_dir)
        if dir_mt is None and not runs:
            return []
        if dir_mt != s.get("wf_dir_mt") or now - s.get("wf_full_at", -1e9) >= self.SUB_FULL_EVERY_S:
            s["wf_dir_mt"], s["wf_full_at"] = dir_mt, now  # a run started, or a while passed
            try:
                names = set(n for n in os.listdir(runs_dir) if _WF_RUN_RE.fullmatch(n))
            except OSError:
                names = set()
            ended &= names
            for n in list(runs):
                if n not in names:
                    del runs[n]
            for n in names - ended - set(runs):
                if os.path.exists(os.path.join(base, "workflows", n + ".json")):
                    ended.add(n)
                else:
                    runs[n] = {"off": 0, "started": {}, "done": set(), "models": {}, "phase": None,
                               "name": self._workflow_name(base, n), "first_seen": now}
        out = []
        for n, r in sorted(runs.items()):
            if r["name"][0] is None and s["wf_full_at"] == now:  # its script may land a bit later
                r["name"] = self._workflow_name(base, n)
            if os.path.exists(os.path.join(base, "workflows", n + ".json")):
                ended.add(n)
                del runs[n]
                continue
            rdir = os.path.join(runs_dir, n)
            last = self._read_journal(r, os.path.join(rdir, "journal.jsonl"))
            agents = []
            for aid, (label, _phase) in r["started"].items():
                if aid in r["done"]:
                    continue
                mt = mtime(os.path.join(rdir, "agent-%s.jsonl" % aid))
                if mt is None or now - mt > SUBAGENT_STALE_S:
                    continue  # never wrote, or died without a result
                last = max(last or 0, mt)
                if aid not in r["models"]:
                    meta_path = os.path.join(rdir, "agent-%s.meta.json" % aid)
                    meta = read_json(meta_path)
                    r["models"][aid] = (_text(meta.get("model")) if isinstance(meta, dict) else None,
                                        mtime(meta_path) or mt)
                model, since = r["models"][aid]
                agents.append({"desc": label or "agent", "type": "workflow", "model": model, "since": since})
            if last is None or now - last > SUBAGENT_STALE_S or _before(last, proc_started):
                ended.add(n)  # abandoned: its session was closed, killed or restarted mid-run
                del runs[n]
                continue
            agents.sort(key=lambda a: a["since"])
            if r["name"][0] is None and n not in s.get("wf_names", {}) and not s.get("deep_done"):
                self._deep_ends(s, transcript)  # its launch may be further back than we've read
            name, since = r["name"] if r["name"][0] else s.get("wf_names", {}).get(n, (None, None))
            out.append({"name": name or "workflow", "since": since or r["first_seen"],
                        "done": len(r["done"] & set(r["started"])), "total": len(r["started"]),
                        "phase": r["phase"], "agents": agents})
        return out

    @staticmethod
    def _workflow_name(base, run):
        """(name, launch time) from the script saved at launch: workflows/scripts/<name>-<run>.js"""
        sdir = os.path.join(base, "workflows", "scripts")
        try:
            for f in os.listdir(sdir):
                if f.endswith("-%s.js" % run):
                    return f[:-len("-%s.js" % run)], mtime(os.path.join(sdir, f))
        except OSError:
            pass
        return None, None

    @staticmethod
    def _read_journal(r, path):
        """Read what was appended to a run's journal; returns its mtime (None if it's gone)."""
        try:
            st = os.stat(path)
            if st.st_size < r["off"]:  # replaced: start over
                r.update(off=0, started={}, done=set())
            if st.st_size > r["off"]:
                with open(path, "rb") as fh:
                    fh.seek(r["off"])
                    chunk = fh.read(st.st_size - r["off"])
                cut = chunk.rfind(b"\n") + 1  # an unfinished last line is read again next time
                r["off"] += cut
                for line in chunk[:cut].split(b"\n"):
                    try:
                        o = json.loads(line.decode("utf-8", "replace")) if line.strip() else None
                    except ValueError:
                        continue
                    if not isinstance(o, dict) or not isinstance(o.get("agentId"), str):
                        continue
                    aid = o["agentId"]
                    if not _AGENT_ID_RE.fullmatch(aid):  # it becomes part of a file name
                        continue
                    if o.get("type") == "started":
                        label, phase = o.get("label"), o.get("phase")
                        r["started"][aid] = (label if isinstance(label, str) else None,
                                             phase if isinstance(phase, str) else None)
                        r["phase"] = r["started"][aid][1] or r["phase"]
                    elif o.get("type") == "result":
                        r["done"].add(aid)
            return st.st_mtime
        except OSError:
            return None

    def _read_session(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (st.st_mtime, st.st_size)
        cached = self.files.get(path)
        if cached and cached[0] == key:
            return cached[1]
        o = read_json(path)
        self.files[path] = (key, o)
        return o

    def scan(self, now):
        agents, pids, seen_files, seen_ids = [], set(), set(), set()
        for path in glob.glob(os.path.join(self.dir, "sessions", "*.json")):
            seen_files.add(path)
            o = self._read_session(path)
            if not isinstance(o, dict) or o.get("spare") is True:
                continue
            pid = o.get("pid")
            if not pid_alive(pid, o.get("procStart"), o.get("pidDomain")):
                continue
            pids.add(pid)
            sid = str(o.get("sessionId") or pid)
            seen_ids.add(sid)
            s = self.state.setdefault(sid, {})
            # the id becomes part of file paths: only plain ids are looked up
            transcript = self._locate(s, sid, o.get("cwd"), now) if _SID_RE.fullmatch(sid) else None
            status = str(o.get("status") or "")
            waiting = o.get("waitingFor")
            detail = waiting if isinstance(waiting, str) else None
            if waiting:
                state = "waiting"
            elif status in _CLAUDE_IDLE_STATUSES:
                state = "idle"
            else:  # "busy", or a newer active state we don't know by name
                state = "working"
                if status != "busy":
                    detail = status
            proc_started = parse_ts(o.get("startedAt"))  # this process; a resumed session has a new one
            title = self._title(s, transcript) if transcript else None  # also reads task ends
            subs = self._subagents(s, transcript, sid, now, proc_started)
            flows = self._workflows(s, transcript, sid, now, proc_started)
            since = parse_ts(o.get("statusUpdatedAt") or o.get("updatedAt") or o.get("startedAt"))
            if state == "idle" and (subs or flows):  # at the prompt, but agents still run for it
                state, detail = "working", "background"
                since = min([x["since"] for x in subs + flows if x.get("since")] or [since])
            agents.append({
                "provider": "claude", "id": "claude:" + sid, "pid": pid,
                "name": base_name(o.get("cwd")) or o.get("name") or sid[:8],
                "title": title, "cwd": o.get("cwd"),
                "state": state, "detail": detail,
                "since": since, "started": proc_started,
                "kind": o.get("kind"), "entry": o.get("entrypoint"),
                "remote": bool(o.get("bridgeSessionId")),
                "subagents": subs, "workflows": flows,
            })
        for path in [p for p in self.files if p not in seen_files]:
            del self.files[path]
        for sid in [k for k in self.state if k not in seen_ids]:
            del self.state[sid]
        return agents, pids


# --------------------------------------------------------------------------- collector

_CODEX_SKIP_SUBCOMMANDS = {"login", "logout", "completion", "debug", "apply", "a", "sandbox",
                           "features", "help", "mcp", "--version", "-V", "--help", "-h",
                           "generate-ts", "generate-json-schema", "responses-api-proxy",
                           "stdio-to-uds"}
_CODEX_FLAGS_WITH_VALUE = {"-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox",
                           "-a", "--ask-for-approval", "-C", "--cd", "-i", "--image",
                           "--enable", "--disable", "--add-dir", "--local-provider"}


def codex_subcommand(args):
    """First positional argument of a codex command line, skipping options."""
    i, n = 1, len(args)
    while i < n:
        a = args[i]
        if a in _CODEX_FLAGS_WITH_VALUE:
            i += 2
            continue
        if a.startswith("-") and a not in ("--version", "-V", "--help", "-h"):
            i += 1
            continue
        return a
    return None


class Collector:
    def __init__(self, busy_interval=60.0, idle_interval=180.0, codex_busy=60.0, codex_idle=300.0,
                 claude_api=True, codex_api=True):
        self.host = host_label()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.claude = RowStore()
        self.codex = RowStore()
        self.claude_sessions = ClaudeSessions(CLAUDE_DIR)
        self.rollouts = RolloutWatcher(CODEX_HOME)
        self.tap_mtime = None
        self.codex_cmd = None
        self.codex_cmd_checked = 0.0
        self.own_pids = set()
        self.procs = {}  # (pid, start) -> facts about a codex/claude process that don't change
        self.pushed_at = {"claude": None, "codex": None}  # last full reading pushed to us (tap/rollout)
        self.status = {"claude": {"ok": None, "msg": None, "quiet": True, "last_ok": None,
                                  "source": None},
                       "codex": {"ok": None, "msg": None, "quiet": True, "last_ok": None,
                                 "source": None, "plan": None, "note": None}}
        self.intervals = {"claude": (busy_interval, idle_interval), "codex": (codex_busy, codex_idle)}
        self.enabled = {"claude": claude_api, "codex": codex_api}
        self.poll = {p: {"last": 0.0, "until": 0.0, "inflight": False, "force": False,
                         "login_mtime": None} for p in ("claude", "codex")}
        self.agents = []

    # ---- sources -------------------------------------------------------------------------

    def _read_tap(self):
        mt = mtime(TAP_FILE)
        if mt is None or mt == self.tap_mtime:
            return False
        self.tap_mtime = mt
        o = read_json(TAP_FILE)
        if not isinstance(o, dict):
            return False
        as_of = parse_ts(o.get("saved_at")) or mt
        rows, full = claude_rows(o.get("rate_limits"), as_of, "statusline")
        if not rows:
            return False
        with self.lock:
            changed = self.claude.apply(rows, full, as_of)
            if self.status["claude"]["last_ok"] is None or as_of > self.status["claude"]["last_ok"]:
                self.status["claude"].update(last_ok=as_of, source="statusline")
        if full:  # it carried every meter, so the endpoint has nothing to add for a while
            self.pushed_at["claude"] = as_of
        return changed

    def _codex_agents(self, now, table):
        agents, rollout_paths = [], []
        if not table:
            return agents, rollout_paths
        exe_names = ("codex.exe",) if IS_WIN else ("codex",)
        own = set(self.own_pids)
        for pid, info in table.items():
            if info["name"] not in exe_names or pid in own:
                continue
            ppid = info.get("ppid")
            if IS_LINUX:
                st = linux_stat(pid)
                if st is None:
                    continue
                ppid = int(st[1])
                key = (pid, st[19])
            else:
                key = (pid, win_creation_filetime(pid))
            c = self._proc_facts(key, now)
            if IS_LINUX and now - c["fds_at"] >= 10:  # the open log changes only with a new thread
                c["fds_at"], c["fds"] = now, linux_rollout_fds(pid)
            rollout_paths.extend((pid, path) for path in c.get("fds", ()))
            args, started, cwd = c["args"], c["started"], c["cwd"]
            if ppid in own or (ppid in table and table[ppid]["name"] in exe_names):
                continue  # helper spawned by another codex process, or by us
            sub = codex_subcommand(args)
            if sub in _CODEX_SKIP_SUBCOMMANDS:
                continue
            if sub == "app-server" and c["marker"]:
                continue
            kind = {"exec": "exec", "e": "exec", "app-server": "app", "mcp-server": "mcp",
                    "review": "review", "cloud": "cloud"}.get(sub, "interactive")
            agents.append({"provider": "codex", "id": "codex:%d" % pid, "pid": pid, "cwd": cwd,
                           "name": base_name(cwd) or "codex", "title": None, "state": None,
                           "detail": None, "since": started, "started": started, "kind": kind,
                           "entry": sub or "tui", "remote": False, "subagents": []})
        return agents, rollout_paths

    def _proc_facts(self, key, now):
        c = self.procs.get(key)
        if c is None:
            pid = key[0]
            if IS_LINUX:
                st = linux_stat(pid)
                try:
                    cwd = os.readlink("/proc/%d/cwd" % pid)
                except OSError:
                    cwd = None
                c = {"args": linux_cmdline(pid) or [], "started": linux_start_epoch(st) if st else None,
                     "cwd": cwd, "marker": linux_has_marker(pid), "fds_at": -1e9}
            else:
                c = {"args": _split_win_cmdline(win_cmdline(pid) or ""), "cwd": None, "marker": False,
                     "started": filetime_to_epoch(key[1]) if key[1] else None, "fds_at": -1e9}
            self.procs[key] = c
        c["seen"] = now
        return c

    def _attach_rollouts(self, agents, fd_paths, now):
        by_pid = {}
        for pid, path in fd_paths:
            by_pid.setdefault(pid, []).append(path)
        files = self.rollouts.files
        used = set()
        agents = sorted(agents, key=lambda a: a.get("started") or 0)
        for a in agents:
            rf = None
            for path in by_pid.get(a["pid"], []):
                cand = files.get(path)
                if cand and (rf is None or (cand.last_event or 0) > (rf.last_event or 0)):
                    rf = cand
            if rf is None and a["cwd"]:  # no open handle: newest log from this cwd and lifetime
                best = None
                for cand in files.values():
                    if cand.path in used or not cand.meta or cand.meta.get("cwd") != a["cwd"]:
                        continue
                    if a["started"] and (cand.last_event or 0) < a["started"] - 5:
                        continue
                    if best is None or (cand.last_event or 0) > (best.last_event or 0):
                        best = cand
                rf = best
            elif rf is None and a["started"]:
                # no cwd either (Windows): the first log this process could have started
                best = None
                for cand in files.values():
                    start = cand.meta.get("ts") if cand.meta else None
                    if cand.path in used or not start or start < a["started"] - 10:
                        continue
                    if best is None or start < best.meta["ts"]:
                        best = cand
                rf = best
            if rf is not None:
                used.add(rf.path)
                fresh = rf.last_event and now - rf.last_event < CODEX_BUSY_STALE_S
                if rf.turn_open and fresh:
                    a["state"] = "waiting" if rf.waiting else "working"
                else:
                    a["state"] = "idle"
                a["since"] = rf.last_event or a["since"]
                a["cwd"] = a["cwd"] or rf.meta.get("cwd")
                a["name"] = base_name(a["cwd"]) or a["name"]
                a["title"] = self.rollouts.thread_name(rf.meta.get("id"))
            else:
                a["state"] = "working" if a["kind"] == "exec" else "idle"

    def _claude_headless(self, table, registered):
        """`claude -p` runs that don't register a session file (Linux only)."""
        out = []
        if not IS_LINUX:
            return out
        for pid, info in table.items():
            if info["name"] != "claude" or pid in registered:
                continue
            st = linux_stat(pid)
            if st is None:
                continue
            c = self._proc_facts((pid, st[19]), time.time())
            if not any(a in ("-p", "--print") for a in c["args"][1:]):
                continue
            if int(st[1]) in registered:
                continue
            if int(st[1]) in table and table[int(st[1])]["name"] == "claude":
                continue
            started, cwd = c["started"], c["cwd"]
            out.append({"provider": "claude", "id": "claude:pid:%d" % pid, "pid": pid,
                        "name": base_name(cwd) or "claude -p", "title": None, "cwd": cwd,
                        "state": "working", "detail": None, "since": started, "started": started,
                        "kind": "headless", "entry": "print", "remote": False, "subagents": []})
        return out

    # ---- polling -------------------------------------------------------------------------

    def _active(self, provider):
        return any(a["provider"] == provider and a["state"] in ("working", "waiting") for a in list(self.agents))

    def _due(self, provider, now):
        st = self.poll[provider]
        if not self.enabled[provider] or st["inflight"]:
            return False
        if now < st["until"]:
            # a login that changed since a failure deserves a retry right away
            if provider == "claude" and st["login_mtime"] is not None \
                    and claude_login_mtime() != st["login_mtime"]:
                return now - st["last"] > 10
            return False
        if provider == "codex" and any(a["provider"] == "codex" for a in list(self.agents)):
            # your own Codex is running: its logs carry the limits, and a second client starting
            # up could race it if the CLI refreshes its login at that moment
            return False
        if st["force"]:
            return now - st["last"] > 10
        busy, idle = self.intervals[provider]
        pushed = self.pushed_at[provider]  # the status line / rollouts already keep us current
        interval = busy if self._active(provider) and not (pushed and now - pushed < busy) else idle
        if now - st["last"] >= interval:
            return True
        store = self.claude if provider == "claude" else self.codex
        with self.lock:
            resets = [r.get("resets_at") for r in store.rows.values()]
        for ra in resets:  # a window just reset: fetch the new one soon after
            if ra and st["last"] < ra + 20 <= now:
                return True
        return False

    def _start_poll(self, provider):
        st = self.poll[provider]
        st["inflight"], st["force"], st["last"] = True, False, time.time()
        target = self._poll_claude if provider == "claude" else self._poll_codex
        threading.Thread(target=self._run_poll, args=(provider, target), daemon=True).start()

    def _run_poll(self, provider, target):
        st = self.poll[provider]
        try:
            target()
            with self.lock:
                self.status[provider].update(ok=True, msg=None, quiet=False)
            st["until"] = 0.0
        except PollError as e:
            with self.lock:
                self.status[provider].update(ok=False, msg=e.msg, quiet=e.quiet)
            st["until"] = time.time() + e.retry_s
            if provider == "claude":
                st["login_mtime"] = claude_login_mtime()
        except Exception as e:  # never let a parsing surprise kill the collector
            with self.lock:
                self.status[provider].update(ok=False, msg="%s poll failed: %s" % (provider, type(e).__name__),
                                             quiet=False)
            st["until"] = time.time() + 300
        finally:
            st["inflight"] = False
            self.wake.set()

    def _poll_claude(self):
        body = fetch_claude_usage()
        now = time.time()
        rows, full = claude_rows(body, now, "api")
        with self.lock:
            self.claude.apply(rows, full, now)
            self.status["claude"].update(last_ok=now, source="api")

    def _poll_codex(self):
        if not os.path.exists(os.path.join(CODEX_HOME, "auth.json")):
            raise PollError("No Codex login on this machine", 600, quiet=True)
        now = time.time()
        if self.codex_cmd is None or now - self.codex_cmd_checked > 3600:
            self.codex_cmd, self.codex_cmd_checked = find_codex_command(), now
        if not self.codex_cmd:
            raise PollError("Codex CLI not found", 3600, quiet=True)
        result = self._codex_rpc(self.codex_cmd)
        now = time.time()
        by_id = result.get("rateLimitsByLimitId")
        if not isinstance(by_id, dict) or not by_id:
            single = result.get("rateLimits")
            by_id = {(single or {}).get("limitId") or "codex": single} if isinstance(single, dict) else {}
        rows = codex_rows(by_id, now, "api")
        plan = None
        for rl in by_id.values():
            if isinstance(rl, dict) and rl.get("planType"):
                plan = rl["planType"]
        credits = ((result.get("rateLimitResetCredits") or {}).get("availableCount")
                   if isinstance(result.get("rateLimitResetCredits"), dict) else None)
        note = ("%d free limit reset%s available" % (credits, "" if credits == 1 else "s")) if credits else None
        with self.lock:
            self.codex.apply(rows, True, now)
            self.status["codex"].update(last_ok=now, source="api", plan=plan, note=note)

    def _codex_rpc(self, cmd):
        extra = [os.path.dirname(cmd[0])] + sorted(
            glob.glob(os.path.join(HOME, ".nvm", "versions", "node", "*", "bin")), reverse=True)
        try:
            proc = subprocess.Popen(cmd + ["app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=_child_env(extra),
                                    creationflags=NO_WINDOW, cwd=HOME, start_new_session=not IS_WIN)
        except OSError:
            raise PollError("Couldn't start Codex", 1800)
        self.own_pids.add(proc.pid)
        lines = queue.Queue()

        def reader():
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        threading.Thread(target=reader, daemon=True).start()
        try:
            def send(obj):
                proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                proc.stdin.flush()

            send({"method": "initialize", "id": 0,
                  "params": {"clientInfo": {"name": "usagew", "title": "usagew", "version": VERSION}}})
            send({"method": "initialized"})
            send({"method": "account/rateLimits/read", "id": 1})
            deadline = time.time() + 25
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise PollError("Codex didn't answer the usage request", 180)
                try:
                    raw = lines.get(timeout=left)
                except queue.Empty:
                    raise PollError("Codex didn't answer the usage request", 180)
                if raw is None:
                    raise PollError("Codex exited before reporting usage", 300)
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict) or msg.get("id") != 1:
                    continue
                if msg.get("error"):
                    err = msg["error"].get("message") if isinstance(msg["error"], dict) else msg["error"]
                    text = str(err or "error")
                    if "auth" in text.lower() or "login" in text.lower():
                        raise PollError("Codex login needed (run `codex login`)", 900)
                    raise PollError("Codex usage request failed", 300)
                return msg.get("result") or {}
        except (OSError, ValueError):
            raise PollError("Codex usage request failed", 300)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            _stop_tree(proc)
            self.own_pids.discard(proc.pid)

    # ---- main tick -----------------------------------------------------------------------

    def refresh(self):
        for st in self.poll.values():
            st["force"] = True
            if st["until"] and st["until"] - time.time() < 600:
                st["until"] = 0.0  # a manual refresh overrides short backoffs, not rate limits
        self.wake.set()

    def tick(self):
        now = time.time()
        self._read_tap()
        table = process_table()
        claude_agents, claude_pids = self.claude_sessions.scan(now)
        claude_agents += self._claude_headless(table, claude_pids)
        codex_agents, fd_paths = self._codex_agents(now, table)
        for ts, rl in self.rollouts.scan(extra_paths=[p for _, p in fd_paths], now=now):
            lid = rl.get("limit_id") or "codex"
            rows = codex_rows({lid: rl}, ts, "rollout")
            if rows:
                with self.lock:
                    self.codex.apply(rows, False, ts, now)
                    if self.status["codex"]["last_ok"] is None or ts > self.status["codex"]["last_ok"]:
                        self.status["codex"].update(last_ok=ts, source="rollout")
                self.pushed_at["codex"] = max(self.pushed_at["codex"] or 0, ts)
        self._attach_rollouts(codex_agents, fd_paths, now)
        for key in [k for k, c in self.procs.items() if c["seen"] != now and now - c["seen"] > 5]:
            del self.procs[key]  # process is gone
        self.agents = claude_agents + codex_agents
        for provider in ("claude", "codex"):
            if self._due(provider, now):
                self._start_poll(provider)
        return self.snapshot(now)

    def snapshot(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            providers = {}
            for name, store in (("claude", self.claude), ("codex", self.codex)):
                st = dict(self.status[name])
                providers[name] = dict(st, rows=store.list())
        return {"v": SCHEMA, "collector": VERSION, "host": self.host, "ts": round(now, 3),
                "present": {"claude": os.path.isdir(CLAUDE_DIR), "codex": os.path.isdir(CODEX_HOME)},
                "providers": providers, "agents": self.agents}

    def pending(self):
        return any(st["inflight"] for st in self.poll.values())


def _stop_tree(proc):
    """Terminate a child we started (and, on POSIX, its whole process group), then reap it."""
    for sig_kill in (False, True):
        try:
            if IS_WIN:
                proc.kill() if sig_kill else proc.terminate()
            else:
                import signal
                os.killpg(proc.pid, signal.SIGKILL if sig_kill else signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            continue


def _split_win_cmdline(cl):
    """Good-enough split of a Windows command line for finding a subcommand."""
    out, cur, quoted = [], "", False
    for ch in cl:
        if ch == '"':
            quoted = not quoted
        elif ch.isspace() and not quoted:
            if cur:
                out.append(cur)
                cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


# --------------------------------------------------------------------------- entry points

def _stable(snap):
    s = dict(snap)
    s.pop("ts", None)
    return json.dumps(s, sort_keys=True)


def run_stream(col, control_stdin, exit_when_idle=0):
    if control_stdin:
        def control():
            try:
                for line in sys.stdin:
                    try:
                        cmd = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(cmd, dict):
                        continue
                    if cmd.get("cmd") == "refresh":
                        col.refresh()
            except (OSError, ValueError):
                pass
            os._exit(0)  # the widget went away: so do we

        threading.Thread(target=control, daemon=True).start()
    last, last_emit = None, 0.0
    idle_since = time.time()
    while True:
        try:
            snap = col.tick()
        except Exception as e:  # report and carry on; a crash loop helps nobody
            snap = col.snapshot()
            snap["error"] = "collector tick failed: %s" % type(e).__name__
        stable = _stable(snap)
        now = time.time()
        if snap.get("agents"):
            idle_since = now
        elif exit_when_idle and now - idle_since > exit_when_idle:
            return 4  # nothing running here for a while: let WSL idle out; the widget re-attaches later
        if stable != last or now - last_emit >= HEARTBEAT_S:
            try:
                sys.stdout.write(json.dumps(snap, separators=(",", ":")) + "\n")
                sys.stdout.flush()
            except (OSError, ValueError):
                os._exit(0)
            last, last_emit = stable, now
        col.wake.wait(TICK_S)
        col.wake.clear()


def main(argv=None):
    ap = argparse.ArgumentParser(description="usagew collector: subscription usage + live agent sessions")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="print one snapshot and exit (default)")
    mode.add_argument("--stream", action="store_true", help="print a JSON line whenever something changes")
    ap.add_argument("--control-stdin", action="store_true", help="read commands on stdin; exit at EOF")
    ap.add_argument("--no-api", action="store_true", help="don't call any usage endpoint")
    ap.add_argument("--exit-when-idle", type=float, default=0, metavar="SECONDS",
                    help="with --stream: exit (code 4) after this long with no agent sessions")
    ap.add_argument("--claude-interval", type=float, nargs=2, default=(60.0, 180.0), metavar=("BUSY", "IDLE"))
    ap.add_argument("--codex-interval", type=float, nargs=2, default=(60.0, 300.0), metavar=("BUSY", "IDLE"))
    args = ap.parse_args(argv)

    if not os.path.isdir(CLAUDE_DIR) and not os.path.isdir(CODEX_HOME):
        print(json.dumps({"v": SCHEMA, "collector": VERSION, "host": host_label(), "ts": time.time(),
                          "empty": True, "providers": {}, "agents": []}))
        sys.stdout.flush()
        return 3

    col = Collector(busy_interval=max(30.0, args.claude_interval[0]),
                    idle_interval=max(60.0, args.claude_interval[1]),
                    codex_busy=max(30.0, args.codex_interval[0]),
                    codex_idle=max(60.0, args.codex_interval[1]),
                    claude_api=not args.no_api, codex_api=not args.no_api)
    if args.stream:
        return run_stream(col, args.control_stdin, args.exit_when_idle)
    try:
        col.tick()
    except Exception as e:
        print(json.dumps({"error": "collector tick failed: %s" % type(e).__name__}))
        return 1
    deadline = time.time() + 30
    while col.pending() and time.time() < deadline:
        time.sleep(0.2)
    print(json.dumps(col.snapshot(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

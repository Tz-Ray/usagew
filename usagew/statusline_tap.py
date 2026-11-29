#!/usr/bin/env python3
"""Claude Code status line tap for usagew: instant usage updates, no extra network calls.

Claude Code sends its status line command a JSON payload after every response. That payload
includes `rate_limits` (the same meters /usage shows). This script saves just that part to
~/.claude/usagew/rate_limits.json, where the usagew collector picks it up within seconds, so
the widget moves with every 1% instead of waiting for its next poll.

Only `rate_limits` and a timestamp are written: no prompts, paths, session ids or tokens.

Use it one of three ways in ~/.claude/settings.json:

  1. No status line yet - the tap prints a short usage line itself:
       "statusLine": {"type": "command", "command": "python3 /path/to/statusline_tap.py"}

  2. Keep your current status line - wrap it (everything after -- is your old command):
       "statusLine": {"type": "command",
                      "command": "python3 /path/to/statusline_tap.py -- python3 ~/.claude/statusline.py"}

  3. Your status line is already Python - call save() from it:
       sys.path.insert(0, "/path/to/usagew"); import statusline_tap
       statusline_tap.save(payload)  # payload = the parsed JSON your script read from stdin
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
TAP_FILE = os.path.join(CLAUDE_DIR, "usagew", "rate_limits.json")


def save(payload):
    """Write payload["rate_limits"] for the collector. Never raises."""
    try:
        limits = payload.get("rate_limits") if isinstance(payload, dict) else None
        if not isinstance(limits, dict) or not limits:
            return False
        os.makedirs(os.path.dirname(TAP_FILE), exist_ok=True)
        tmp = "%s.%d.tmp" % (TAP_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"saved_at": time.time(), "rate_limits": limits}, fh)
        os.replace(tmp, TAP_FILE)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _fmt_left(resets_at):
    try:
        if isinstance(resets_at, str):
            from datetime import datetime
            s = resets_at.replace("Z", "+00:00")
            m = re.match(r"^(.*T[0-9:]+)\.(\d+)(.*)$", s)
            if m:  # Python 3.8 needs exactly 6 fraction digits
                s = m.group(1) + "." + (m.group(2) + "000000")[:6] + m.group(3)
            resets_at = datetime.fromisoformat(s).timestamp()
        left = int(float(resets_at) - time.time())
    except (TypeError, ValueError):
        return ""
    if left <= 0:
        return ""
    d, rem = divmod(left, 86400)
    h, rem = divmod(rem, 3600)
    return ("%dd%dh" % (d, h)) if d else ("%dh%dm" % (h, rem // 60)) if h else "%dm" % (rem // 60)


def default_line(payload):
    """A short status line for people who had none: model and each usage meter."""
    parts = []
    model = ((payload.get("model") or {}).get("display_name")) if isinstance(payload, dict) else None
    if model:
        parts.append(model)
    limits = (payload.get("rate_limits") or {}) if isinstance(payload, dict) else {}
    rows = limits.get("limits") if isinstance(limits.get("limits"), list) else None
    if rows:
        for r in rows:
            if not isinstance(r, dict) or r.get("percent") is None:
                continue
            kind, group = str(r.get("kind") or ""), str(r.get("group") or "")
            scope = ((r.get("scope") or {}).get("model") or {}).get("display_name") if isinstance(r.get("scope"), dict) else None
            label = "5h" if "session" in (kind, group) else ("wk" if group == "weekly" else kind)
            if scope:
                label += " " + scope
            left = _fmt_left(r.get("resets_at"))
            parts.append("%s %d%%%s" % (label, round(float(r["percent"])), (" " + left) if left else ""))
    else:
        for key, label in (("five_hour", "5h"), ("seven_day", "wk")):
            w = limits.get(key)
            if isinstance(w, dict) and w.get("used_percentage") is not None:
                left = _fmt_left(w.get("resets_at"))
                parts.append("%s %d%%%s" % (label, round(float(w["used_percentage"])), (" " + left) if left else ""))
    return " · ".join(parts)


def main(argv):
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        payload = None
    save(payload)
    if "--" in argv:
        cmd = argv[argv.index("--") + 1:]
        if cmd:
            try:
                out = subprocess.run(cmd, input=raw, stdout=subprocess.PIPE, timeout=10).stdout
                sys.stdout.buffer.write(out)
            except (OSError, subprocess.SubprocessError):
                pass
            return 0
    if payload is not None:
        sys.stdout.write(default_line(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

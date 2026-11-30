"""Made-up data for screenshots and layout checks: `widget.pyw --demo`, or `--demo --many` to
see how dozens of concurrent sessions fit on screen. Nothing here looks at the real machine."""
import threading
import time

import collector as C


class DemoSource:
    """Made-up data for screenshots and layout checks (`widget.pyw --demo`): a Pro/Max-style
    account (5-hour window, then the week) and sessions in every state."""
    key = "demo"

    def __init__(self, q, many=False):
        self.q, self.many = q, many
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        t0 = time.time()
        while True:
            self.q.put((self.key, self.snapshot(time.time(), t0, self.many)))
            time.sleep(2)

    @staticmethod
    def snapshot(now, t0, many=False):
        grow = min(30.0, (now - t0) / 6.0)  # the 5h meter creeps up so live updates are visible

        def row(prov, key, label, pct, left_s, window_s, sev=None, order=0):
            return {"provider": prov, "key": key, "label": label, "pct": pct, "resets_at": now + left_s,
                    "window_s": window_s, "severity": sev, "as_of": now, "source": "api", "order": order}

        five = 58.0 + grow
        claude_rows = [
            row("claude", "claude:session", "5h", five, 2 * 3600 + 14 * 60, 5 * 3600,
                "critical" if five >= 90 else "warning" if five >= 75 else "normal", 0),
            row("claude", "claude:weekly_all", "Week", 31.0, 4 * 86400 + 3 * 3600, 7 * 86400, "normal", 100),
        ]
        codex_rows = [
            row("codex", "codex:codex:300", "5h", 12.0, 3 * 3600 + 40 * 60, 5 * 3600, None, 300),
            row("codex", "codex:codex:10080", "Week", 81.0, 2 * 86400 + 5 * 3600, 7 * 86400, None, 10080),
        ]

        def agent(prov, name, state, since_s, subs=(), kind="interactive", flows=()):
            return {"provider": prov, "id": "%s:%s" % (prov, name), "name": name, "title": None,
                    "cwd": "/home/demo/" + name, "state": state, "detail": None, "since": now - since_s,
                    "started": now - since_s - 600, "kind": kind, "entry": "cli", "remote": False,
                    "subagents": [{"desc": d, "type": "general-purpose", "model": m, "since": now - s, "last": now}
                                  for d, m, s in subs],
                    "workflows": [{"name": n, "done": done, "total": total, "since": now - s, "phase": phase,
                                   "agents": [{"desc": d, "type": "workflow", "model": m, "since": now - t}
                                              for d, m, t in fa]} for n, done, total, s, phase, fa in flows]}

        agents = [
            agent("claude", "api-server", "working", 760, [("Review auth middleware", "sonnet", 95),
                                                           ("Find flaky tests", "haiku", 40)]),
            agent("claude", "docs-site", "waiting", 75),
            agent("claude", "research", "working", 410, flows=[
                ("compare-vendors", 3, 5, 410, "Verify", [("verify:pricing", "opus", 130), ("verify:support", "opus", 25)])]),
            agent("claude", "mobile-app", "idle", 2 * 3600),
            agent("claude", "infra", "idle", 5 * 3600),
            agent("claude", "notebooks", "idle", 26 * 3600),
            agent("codex", "data-pipeline", "working", 310),
            agent("codex", "scripts", "working", 45, kind="exec"),
        ]
        if many:  # a busy day: more sessions than fit on a screen
            agents += [agent("claude", "service-%02d" % i, "waiting" if i % 7 == 0 else "working", 60 * (i + 1),
                             [("Subtask %d" % i, "sonnet", 30)] if i % 3 == 0 else ()) for i in range(36)]
            agents += [agent("codex", "job-%02d" % i, "working", 30 * (i + 1), kind="exec") for i in range(10)]
            agents += [agent("claude", "old-%02d" % i, "idle", 3600 * (i + 1)) for i in range(8)]
        status = {"ok": True, "msg": None, "quiet": False, "last_ok": now, "source": "api"}
        return {"v": C.SCHEMA, "host": "Demo", "ts": now, "present": {"claude": True, "codex": True},
                "providers": {"claude": dict(status, rows=claude_rows),
                              "codex": dict(status, rows=codex_rows, plan=None, note=None)},
                "agents": agents}

    def refresh(self):
        pass

    def alive(self):
        return True

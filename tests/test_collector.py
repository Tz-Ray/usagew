"""Unit tests for usagew. Synthetic data only. Run: python3 -m unittest discover -s tests"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "usagew"))

import collector as C  # noqa: E402
import statusline_tap as T  # noqa: E402

FUTURE = time.time() + 3 * 86400


def iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class ParseTs(unittest.TestCase):
    def test_formats(self):
        self.assertAlmostEqual(C.parse_ts("2030-01-01T00:00:00Z"), 1893456000.0)
        self.assertAlmostEqual(C.parse_ts("2030-01-01T00:00:00.131928+00:00"), 1893456000.131928, places=5)
        self.assertAlmostEqual(C.parse_ts("2030-01-01T00:00:00.94036853Z"), 1893456000.940368, places=5)
        self.assertAlmostEqual(C.parse_ts("2030-01-01T00:00:00.5Z"), 1893456000.5)
        self.assertEqual(C.parse_ts(1893456000), 1893456000.0)
        self.assertEqual(C.parse_ts(1893456000000), 1893456000.0)
        self.assertEqual(C.parse_ts("1893456000"), 1893456000.0)
        for bad in (None, "", "nope", True, 0, -5):
            self.assertIsNone(C.parse_ts(bad))


class ClaudeRows(unittest.TestCase):
    def endpoint_body(self, with_session=True):
        limits = []
        if with_session:
            limits.append({"kind": "session", "group": "session", "percent": 42, "resets_at": iso(FUTURE - 2 * 86400),
                           "severity": "normal", "scope": None, "is_active": True})
        limits += [
            {"kind": "weekly_all", "group": "weekly", "percent": 8, "resets_at": iso(FUTURE),
             "severity": "normal", "scope": None, "is_active": False},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 0, "resets_at": iso(FUTURE),
             "severity": "normal", "scope": {"model": {"id": None, "display_name": "Opus"}}, "is_active": False},
        ]
        return {"five_hour": None, "seven_day": {"utilization": 8.0, "resets_at": iso(FUTURE)}, "limits": limits}

    def test_pro_max_has_5h_row_first(self):
        rows, full = C.claude_rows(self.endpoint_body(), 100.0, "api")
        self.assertTrue(full)
        self.assertEqual([r["label"] for r in rows], ["5h", "Week", "Week · Opus"])
        self.assertEqual(rows[0]["window_s"], 5 * 3600)
        self.assertEqual(rows[1]["window_s"], 7 * 86400)
        self.assertEqual(rows[0]["pct"], 42)

    def test_plan_without_5h_window_shows_none(self):
        rows, _ = C.claude_rows(self.endpoint_body(with_session=False), 100.0, "api")
        self.assertNotIn("5h", [r["label"] for r in rows])

    def test_order_is_5h_then_week_then_scoped_whatever_the_server_order(self):
        body = self.endpoint_body()
        body["limits"].reverse()  # server lists the scoped row first
        st = C.RowStore()
        rows, full = C.claude_rows(body, 100.0, "api")
        st.apply(rows, full, 100.0, now=100.0)
        self.assertEqual([r["label"] for r in st.list()], ["5h", "Week", "Week · Opus"])
        ultra = self.endpoint_body(with_session=False)
        ultra["limits"].reverse()
        rows, _ = C.claude_rows(ultra, 100.0, "api")
        self.assertEqual([r["label"] for r in sorted(rows, key=lambda r: r["order"])][0], "Week")

    def test_legacy_only_payload(self):
        payload = {"five_hour": {"used_percentage": 12, "resets_at": FUTURE - 2 * 86400},
                   "seven_day": {"used_percentage": 3, "resets_at": FUTURE}}
        rows, full = C.claude_rows(payload, 100.0, "statusline")
        self.assertFalse(full)
        self.assertEqual({r["key"]: r["pct"] for r in rows}, {"claude:session": 12, "claude:weekly_all": 3})

    def test_fresher_legacy_reading_merges_into_server_row(self):
        body = self.endpoint_body()
        body["five_hour"] = {"used_percentage": 45, "resets_at": body["limits"][0]["resets_at"]}
        rows, _ = C.claude_rows(body, 100.0, "statusline")
        session = rows[0]
        self.assertEqual((session["label"], session["pct"]), ("5h", 45))
        self.assertEqual(min(r["order"] for r in rows), session["order"])

    def test_not_a_dict(self):
        self.assertEqual(C.claude_rows(None, 1, "api"), ([], False))


class CodexRows(unittest.TestCase):
    def test_app_server_shape(self):
        by_id = {"codex": {"limitId": "codex", "primary": {"usedPercent": 7, "windowDurationMins": 10080,
                                                          "resetsAt": FUTURE},
                           "secondary": {"usedPercent": 30, "windowDurationMins": 300, "resetsAt": FUTURE - 86400}}}
        rows = sorted(C.codex_rows(by_id, 100.0, "api"), key=lambda r: r["order"])
        self.assertEqual([(r["label"], r["pct"]) for r in rows], [("5h", 30), ("Week", 7)])

    def test_rollout_shape_and_null_windows(self):
        rl = {"limit_id": "codex", "primary": {"used_percent": 97.0, "window_minutes": 10080, "resets_at": FUTURE},
              "secondary": None}
        rows = C.codex_rows({"codex": rl}, 100.0, "rollout")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "codex:codex:10080")
        self.assertEqual(C.codex_rows({"premium": {"primary": None, "secondary": None}}, 1, "rollout"), [])

    def test_other_limit_ids_are_labelled(self):
        rows = C.codex_rows({"gpt_pro": {"limitName": "Pro model", "primary": {
            "usedPercent": 5, "windowDurationMins": 10080, "resetsAt": FUTURE}}}, 1, "api")
        self.assertEqual(rows[0]["label"], "Pro model · Week")


class Merge(unittest.TestCase):
    def r(self, pct, resets, as_of, order=0, sev=None):
        return {"key": "k", "pct": pct, "resets_at": resets, "as_of": as_of, "order": order, "severity": sev}

    def test_same_window_keeps_higher_reading(self):
        out = C.merge_row(self.r(12, FUTURE, 100), self.r(10, FUTURE, 200), now=150)
        self.assertEqual(out["pct"], 12)
        self.assertEqual(out["as_of"], 200)

    def test_newer_window_wins_even_if_lower(self):
        out = C.merge_row(self.r(90, FUTURE, 100), self.r(2, FUTURE + 7 * 86400, 50), now=150)
        self.assertEqual(out["pct"], 2)

    def test_expired_window_is_replaced(self):
        out = C.merge_row(self.r(90, 140, 100), self.r(0, None, 160), now=150)
        self.assertEqual(out["pct"], 0)

    def test_store_full_set_removes_missing_and_partial_keeps_order(self):
        st = C.RowStore()
        a = dict(self.r(5, FUTURE, 100, order=0), key="a")
        b = dict(self.r(5, FUTURE, 100, order=1), key="b")
        st.apply([a, b], True, 100, now=100)
        st.apply([dict(self.r(9, FUTURE, 110, order=101), key="b")], False, 110, now=110)
        self.assertEqual([r["key"] for r in st.list()], ["a", "b"])
        self.assertEqual(st.rows["b"]["pct"], 9)
        st.apply([dict(a, as_of=120)], True, 120, now=120)
        self.assertEqual(list(st.rows), ["a"])


class CodexArgs(unittest.TestCase):
    def test_subcommands(self):
        self.assertIsNone(C.codex_subcommand(["codex"]))
        self.assertEqual(C.codex_subcommand(["codex", "-m", "gpt-5", "exec", "hi"]), "exec")
        self.assertEqual(C.codex_subcommand(["codex", "--yolo", "app-server"]), "app-server")
        self.assertEqual(C.codex_subcommand(["codex", "-c", "x=1", "fix the bug"]), "fix the bug")
        self.assertEqual(C._split_win_cmdline('"C:\\a b\\codex.exe" exec "do it"'),
                         ["C:\\a b\\codex.exe", "exec", "do it"])


class _SessionDir(unittest.TestCase):
    """A temporary ~/.claude whose sessions point at this (live) test process."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        os.makedirs(os.path.join(self.dir, "sessions"))
        self.proc_start = C.linux_stat(os.getpid())[19]

    def tearDown(self):
        self.tmp.cleanup()

    def write_session(self, name, **extra):
        o = {"pid": os.getpid(), "procStart": self.proc_start, "sessionId": "sid-" + name,
             "cwd": "/work/" + name, "name": name + "-1a", "kind": "interactive", "entrypoint": "cli",
             "startedAt": int(time.time() * 1000) - 60000, "statusUpdatedAt": int(time.time() * 1000)}
        o.update(extra)
        with open(os.path.join(self.dir, "sessions", name + ".json"), "w") as fh:
            json.dump(o, fh)


@unittest.skipUnless(C.IS_LINUX, "uses /proc to fake a live session")
class ClaudeSessionScan(_SessionDir):
    def test_states(self):
        self.write_session("busyone", status="busy")
        self.write_session("idleone", status="idle")
        self.write_session("shellone", status="shell")
        self.write_session("askone", status="busy", waitingFor="permission")
        self.write_session("newstate", status="compacting")
        self.write_session("spareone", status="idle", spare=True)
        self.write_session("deadone", status="busy", procStart="1")
        agents, _ = C.ClaudeSessions(self.dir).scan(time.time())
        got = {a["name"]: (a["state"], a["detail"]) for a in agents}
        self.assertEqual(got, {"busyone": ("working", None), "idleone": ("idle", None),
                               "shellone": ("idle", None), "askone": ("waiting", "permission"),
                               "newstate": ("working", "compacting")})

    def test_title_and_subagents(self):
        self.write_session("proj", status="busy")
        proj = os.path.join(self.dir, "projects", "-work-proj")
        sub = os.path.join(proj, "sid-proj", "subagents")
        os.makedirs(sub)
        with open(os.path.join(proj, "sid-proj.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "message": {}}) + "\n")
            fh.write(json.dumps({"type": "ai-title", "aiTitle": "Fix the parser"}) + "\n")
        for aid, finished in (("a1", None), ("a2", True)):
            open(os.path.join(sub, "agent-%s.jsonl" % aid), "w").close()
            meta = {"agentType": "general-purpose", "description": "Task " + aid, "model": "sonnet"}
            if finished:
                meta["finished"] = True
            with open(os.path.join(sub, "agent-%s.meta.json" % aid), "w") as fh:
                json.dump(meta, fh)
        agents, _ = C.ClaudeSessions(self.dir).scan(time.time())
        self.assertEqual(agents[0]["title"], "Fix the parser")
        self.assertEqual([s["desc"] for s in agents[0]["subagents"]], ["Task a1"])


@unittest.skipUnless(C.IS_LINUX, "uses /proc to fake a live session")
class ClaudeSessionCaching(_SessionDir):
    def test_title_in_long_transcript_and_later_rename(self):
        self.write_session("long", status="busy")
        tr = os.path.join(self.dir, "projects", "-work-long", "sid-long.jsonl")
        os.makedirs(os.path.dirname(tr))
        with open(tr, "w") as fh:
            fh.write(json.dumps({"type": "ai-title", "aiTitle": "Early title"}) + "\n")
            for _ in range(400):  # ~1.6 MB after the title
                fh.write(json.dumps({"type": "assistant", "message": {"content": "x" * 4000}}) + "\n")
        cs = C.ClaudeSessions(self.dir)
        self.assertEqual(cs.scan(time.time())[0][0]["title"], "Early title")
        with open(tr, "a") as fh:  # a rename lands in two writes; the half line must not be lost
            line = json.dumps({"type": "custom-title", "customTitle": "Renamed"}) + "\n"
            fh.write(line[:10])
            fh.flush()
            self.assertEqual(cs.scan(time.time())[0][0]["title"], "Early title")
            fh.write(line[10:])
        self.assertEqual(cs.scan(time.time())[0][0]["title"], "Renamed")

    def test_stopped_subagent_hides_until_it_is_resumed(self):
        # a stopped subagent is never marked finished; the session's transcript gets the stop notice
        self.write_session("stop", status="idle")
        proj = os.path.join(self.dir, "projects", "-work-stop")
        sub = os.path.join(proj, "sid-stop", "subagents")
        os.makedirs(sub)
        tr = os.path.join(proj, "sid-stop.jsonl")
        log = os.path.join(sub, "agent-a7.jsonl")
        open(log, "w").close()
        with open(os.path.join(sub, "agent-a7.meta.json"), "w") as fh:
            json.dump({"agentType": "general-purpose", "description": "probe"}, fh)
        cs = C.ClaudeSessions(self.dir)
        open(tr, "w").close()
        self.assertEqual([x["desc"] for x in cs.scan(time.time())[0][0]["subagents"]], ["probe"])
        stop = time.time()
        notice = ("<task-notification>\n<task-id>a7</task-id>\n<tool-use-id>t</tool-use-id>\n"
                  "<status>killed</status>\n<summary>stopped</summary>\n</task-notification>")
        with open(tr, "a") as fh:
            fh.write(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                 "timestamp": C.time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(stop)),
                                 "content": notice}) + "\n")
        a = cs.scan(time.time())[0][0]
        self.assertEqual((a["state"], a["subagents"]), ("idle", []))
        os.utime(log, (stop + 30, stop + 30))  # resumed: it writes again well after the stop
        with open(tr, "a") as fh:  # request copies repeat the old notice, without a timestamp
            fh.write(json.dumps({"type": "api-request-blob", "body": notice}) + "\n")
        self.assertEqual(cs.scan(time.time())[0][0]["subagents"], [])  # same files: seen at the next full listing
        a = cs.scan(time.time() + cs.SUB_FULL_EVERY_S)[0][0]
        self.assertEqual((a["state"], [x["desc"] for x in a["subagents"]]), ("working", ["probe"]))

    def test_stop_from_before_the_widget_started_is_found(self):
        # the stop notice sits further back than the first look at the transcript reads
        self.write_session("deep", status="idle")
        proj = os.path.join(self.dir, "projects", "-work-deep")
        sub = os.path.join(proj, "sid-deep", "subagents")
        os.makedirs(sub)
        open(os.path.join(sub, "agent-a9.jsonl"), "w").close()
        with open(os.path.join(sub, "agent-a9.meta.json"), "w") as fh:
            json.dump({"description": "stopped earlier"}, fh)
        stop = time.time() - 5
        filler = json.dumps({"type": "assistant", "message": {"content": "x" * 3000}}) + "\n"
        with open(os.path.join(proj, "sid-deep.jsonl"), "w") as fh:
            fh.write(filler * 120)  # ~360 KB before and after: outside the first look's 256 KB at each end
            fh.write(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                 "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(stop)),
                                 "content": "<task-id>a9</task-id>\n<status>stopped</status>"}) + "\n")
            fh.write(filler * 120)
        os.utime(os.path.join(sub, "agent-a9.jsonl"), (stop, stop))
        a = C.ClaudeSessions(self.dir).scan(time.time())[0][0]
        self.assertEqual((a["state"], a["subagents"]), ("idle", []))
        blind = C.ClaudeSessions(self.dir)
        blind.DEEP_TAIL = 0  # control: without the deeper look the stop is missed
        self.assertEqual(len(blind.scan(time.time())[0][0]["subagents"]), 1)

    def test_subagents_come_and_go_between_full_listings(self):
        self.write_session("subs", status="busy")
        proj = os.path.join(self.dir, "projects", "-work-subs")
        sub = os.path.join(proj, "sid-subs", "subagents")
        os.makedirs(sub)
        open(os.path.join(proj, "sid-subs.jsonl"), "w").close()

        def add(aid, finished=False):
            open(os.path.join(sub, "agent-%s.jsonl" % aid), "w").close()
            meta = {"description": aid}
            if finished:
                meta["finished"] = True
            with open(os.path.join(sub, "agent-%s.meta.json" % aid), "w") as fh:
                json.dump(meta, fh)

        cs = C.ClaudeSessions(self.dir)
        now = time.time()
        names = lambda t: [x["desc"] for x in cs.scan(t)[0][0]["subagents"]]
        add("one")
        self.assertEqual(names(now), ["one"])
        add("two")
        os.utime(sub, (now + 1, now + 1))  # make sure the folder's mtime moves even on coarse clocks
        self.assertEqual(names(now + 1), ["one", "two"])
        add("one", finished=True)  # marked finished: gone on the next tick, without a full listing
        self.assertEqual(names(now + 2), ["two"])

    def test_forgets_ended_sessions(self):
        self.write_session("gone", status="busy")
        cs = C.ClaudeSessions(self.dir)
        cs.scan(time.time())
        self.assertIn("sid-gone", cs.state)
        os.remove(os.path.join(self.dir, "sessions", "gone.json"))
        cs.scan(time.time())
        self.assertEqual((cs.state, cs.files), ({}, {}))


@unittest.skipUnless(C.IS_LINUX, "uses /proc to fake a live session")
class ClaudeWorkflows(_SessionDir):
    """A workflow runs in the background: its session sits idle at the prompt meanwhile."""

    def make_run(self, run, events, agents, name="my-flow", age=0):
        base = os.path.join(self.dir, "projects", "-work-wf", "sid-wf")
        rdir = os.path.join(base, "subagents", "workflows", run)
        os.makedirs(rdir)
        os.makedirs(os.path.join(base, "workflows", "scripts"), exist_ok=True)
        open(os.path.join(base, "workflows", "scripts", "%s-%s.js" % (name, run)), "w").close()
        for aid, model in agents:
            open(os.path.join(rdir, "agent-%s.jsonl" % aid), "w").close()
            with open(os.path.join(rdir, "agent-%s.meta.json" % aid), "w") as fh:
                json.dump({"agentType": "workflow-subagent", "model": model}, fh)
        self.journal(run, events)
        if age:
            old = time.time() - age
            for f in os.listdir(rdir):
                os.utime(os.path.join(rdir, f), (old, old))
        return base

    def journal(self, run, events):
        path = os.path.join(self.dir, "projects", "-work-wf", "sid-wf", "subagents", "workflows", run, "journal.jsonl")
        with open(path, "a") as fh:
            for e in events:
                fh.write(json.dumps(e) + "\n")

    def test_running_workflow_shows_until_it_ends(self):
        self.write_session("wf", status="idle")
        os.makedirs(os.path.join(self.dir, "projects", "-work-wf"))
        open(os.path.join(self.dir, "projects", "-work-wf", "sid-wf.jsonl"), "w").close()
        base = self.make_run("wf_abc-123", [
            {"type": "launched"},
            {"type": "started", "agentId": "a1", "label": "discover", "phase": "Discover"},
            {"type": "started", "agentId": "a2", "label": "extract:x", "phase": "Extract"},
            {"type": "started", "agentId": "../../evil", "label": "bad id", "phase": "Extract"},
            {"type": "result", "agentId": "a1", "result": {"ok": True}}], [("a1", "sonnet"), ("a2", "opus")])
        cs = C.ClaudeSessions(self.dir)
        a = cs.scan(time.time())[0][0]
        self.assertEqual((a["state"], a["detail"]), ("working", "background"))
        wf, = a["workflows"]
        self.assertEqual((wf["name"], wf["done"], wf["total"], wf["phase"]), ("my-flow", 1, 2, "Extract"))  # the bad id is ignored
        self.assertEqual([(x["desc"], x["model"]) for x in wf["agents"]], [("extract:x", "opus")])
        self.journal("wf_abc-123", [{"type": "result", "agentId": "a2"}])
        wf, = cs.scan(time.time())[0][0]["workflows"]
        self.assertEqual((wf["done"], wf["agents"]), (2, []))
        with open(os.path.join(base, "workflows", "wf_abc-123.json"), "w") as fh:
            json.dump({"status": "completed"}, fh)
        a = cs.scan(time.time())[0][0]
        self.assertEqual((a["state"], a["workflows"]), ("idle", []))

    def test_leftovers_from_before_a_restart_are_not_shown(self):
        # killed mid-run and resumed two minutes later: same session id, new process
        self.write_session("wf", status="idle", startedAt=int(time.time() * 1000))
        os.makedirs(os.path.join(self.dir, "projects", "-work-wf", "sid-wf", "subagents"))
        open(os.path.join(self.dir, "projects", "-work-wf", "sid-wf.jsonl"), "w").close()
        self.make_run("wf_cut", [{"type": "started", "agentId": "a1", "label": "x"}], [("a1", "sonnet")], age=120)
        sub = os.path.join(self.dir, "projects", "-work-wf", "sid-wf", "subagents", "agent-s1")
        open(sub + ".jsonl", "w").close()
        with open(sub + ".meta.json", "w") as fh:
            json.dump({"agentType": "general-purpose"}, fh)  # never marked finished
        old = time.time() - 120
        os.utime(sub + ".jsonl", (old, old))
        a = C.ClaudeSessions(self.dir).scan(time.time())[0][0]
        self.assertEqual((a["state"], a["subagents"], a["workflows"]), ("idle", [], []))

    def test_run_started_from_a_saved_script_is_named_from_the_call(self):
        self.write_session("wf", status="busy")
        os.makedirs(os.path.join(self.dir, "projects", "-work-wf"))
        tr = os.path.join(self.dir, "projects", "-work-wf", "sid-wf.jsonl")
        self.make_run("wf_new", [{"type": "started", "agentId": "a1", "label": "x"}], [("a1", "sonnet")], name="other")
        os.remove(os.path.join(self.dir, "projects", "-work-wf", "sid-wf", "workflows", "scripts", "other-wf_new.js"))
        with open(tr, "w") as fh:  # the call names a script saved by an earlier run; its result names the new run
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tu1", "name": "Workflow",
                 "input": {"scriptPath": "/x/workflows/scripts/nightly-sweep-wf_old.js"}}]}}) + "\n")
            fh.write(json.dumps({"type": "user", "timestamp": "2030-01-01T00:00:00Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu1",
                 "content": "Workflow launched in background. Transcript dir: /x/subagents/workflows/wf_new"}]}}) + "\n")
        wf, = C.ClaudeSessions(self.dir).scan(time.time())[0][0]["workflows"]
        self.assertEqual(wf["name"], "nightly-sweep")

    def test_abandoned_run_is_not_shown(self):
        self.write_session("wf", status="busy")
        os.makedirs(os.path.join(self.dir, "projects", "-work-wf"))
        open(os.path.join(self.dir, "projects", "-work-wf", "sid-wf.jsonl"), "w").close()
        self.make_run("wf_old", [{"type": "started", "agentId": "a1", "label": "x"}], [("a1", "sonnet")],
                      age=C.SUBAGENT_STALE_S + 60)
        self.assertEqual(C.ClaudeSessions(self.dir).scan(time.time())[0][0]["workflows"], [])


class Polling(unittest.TestCase):
    def test_busy_polling_stops_while_readings_are_pushed(self):
        col = C.Collector(claude_api=True, codex_api=True)
        col.agents = [{"provider": "claude", "state": "working"}]
        now = 10000.0
        col.poll["claude"]["last"] = now - 90  # busy interval 60 s has passed, idle 180 s hasn't
        self.assertTrue(col._due("claude", now))
        col.pushed_at["claude"] = now - 5  # a full status-line reading just arrived
        self.assertFalse(col._due("claude", now))
        col.poll["claude"]["last"] = now - 200  # but the idle interval still applies
        self.assertTrue(col._due("claude", now))


class CodexPolling(unittest.TestCase):
    def test_no_app_server_while_your_codex_runs(self):
        col = C.Collector(claude_api=False, codex_api=True)
        now = 10000.0
        col.poll["codex"]["last"] = now - 3600
        self.assertTrue(col._due("codex", now))
        col.agents = [{"provider": "codex", "state": "idle"}]
        self.assertFalse(col._due("codex", now))
        col.refresh()
        self.assertFalse(col._due("codex", now))


class TokenNeverFollowsRedirects(unittest.TestCase):
    def test_redirect_is_refused(self):
        import http.server
        import threading
        import urllib.error
        import urllib.request
        seen = []

        class Catch(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        catch = http.server.HTTPServer(("127.0.0.1", 0), Catch)

        class Bounce(Catch):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/steal" % catch.server_port)
                self.end_headers()

        bounce = http.server.HTTPServer(("127.0.0.1", 0), Bounce)
        for srv in (catch, bounce):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/" % bounce.server_port,
                                         headers={"Authorization": "Bearer test-not-a-token"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                C._OPENER.open(req, timeout=5)
            self.assertEqual(cm.exception.code, 302)
            cm.exception.close()
            self.assertEqual(seen, [])
        finally:
            for srv in (catch, bounce):
                srv.shutdown()
                srv.server_close()


class Rollouts(unittest.TestCase):
    def test_turn_state_and_limits(self):
        with tempfile.TemporaryDirectory() as home:
            day = time.strftime("%Y/%m/%d")
            d = os.path.join(home, "sessions", *day.split("/"))
            os.makedirs(d)
            path = os.path.join(d, "rollout-x.jsonl")
            now = iso(time.time())
            lines = [
                {"type": "session_meta", "payload": {"id": "t1", "cwd": "/w", "timestamp": now}},
                {"type": "event_msg", "timestamp": now, "payload": {"type": "task_started"}},
                {"type": "event_msg", "timestamp": now, "payload": {"type": "token_count", "rate_limits": {
                    "limit_id": "codex", "primary": {"used_percent": 11, "window_minutes": 10080,
                                                     "resets_at": FUTURE}}}},
            ]
            with open(path, "w") as fh:
                fh.write("\n".join(json.dumps(x) for x in lines) + "\n")
            w = C.RolloutWatcher(home)
            found = w.scan()
            self.assertEqual(len(found), 1)
            self.assertTrue(w.files[path].turn_open)
            with open(path, "a") as fh:
                fh.write(json.dumps({"type": "event_msg", "timestamp": now,
                                     "payload": {"type": "task_complete"}}) + "\n")
            self.assertEqual(w.scan(), [])
            self.assertFalse(w.files[path].turn_open)
            # big output lines aren't parsed, but still count as activity
            later = time.time() + 30
            with open(path, "a") as fh:
                fh.write(json.dumps({"timestamp": iso(later), "type": "response_item",
                                     "payload": {"content": "y" * 50000}}) + "\n")
            w.scan()
            self.assertAlmostEqual(w.files[path].last_event, later, places=3)
            # a new log is found at the next folder listing
            path2 = os.path.join(d, "rollout-y.jsonl")
            with open(path2, "w") as fh:
                fh.write(json.dumps(lines[0]) + "\n")
            w.scan()
            self.assertNotIn(path2, w.files)
            w.listed_at = 0
            w.scan()
            self.assertIn(path2, w.files)


class Tap(unittest.TestCase):
    def test_saves_only_rate_limits(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "usagew", "rate_limits.json")
            with mock.patch.object(T, "TAP_FILE", target):
                payload = {"cwd": "/private", "session_id": "s", "transcript_path": "/x",
                           "rate_limits": {"seven_day": {"used_percentage": 3, "resets_at": FUTURE}}}
                self.assertTrue(T.save(payload))
                with open(target) as fh:
                    saved = json.load(fh)
                self.assertEqual(set(saved), {"saved_at", "rate_limits"})
                self.assertFalse(T.save({"rate_limits": None}))

    def test_default_line(self):
        line = T.default_line({"model": {"display_name": "Opus"}, "rate_limits": {"limits": [
            {"kind": "session", "group": "session", "percent": 42, "resets_at": iso(time.time() + 3700)}]}})
        self.assertTrue(line.startswith("Opus · 5h 42% 1h"), line)


if __name__ == "__main__":
    unittest.main()

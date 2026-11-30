"""Widget logic that doesn't need a window. Synthetic data only. Needs tkinter (skipped without)."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "usagew")
sys.path.insert(0, SRC)

try:
    import tkinter  # noqa: F401
    loader = importlib.machinery.SourceFileLoader("usagew_widget", os.path.join(SRC, "widget.pyw"))
    spec = importlib.util.spec_from_loader("usagew_widget", loader)
    W = importlib.util.module_from_spec(spec)
    loader.exec_module(W)
except ImportError:
    W = None


@unittest.skipIf(W is None, "tkinter not available")
class Snapshots(unittest.TestCase):
    def test_bad_types_are_dropped_or_coerced(self):
        snap = {"host": "Windows", "present": {"claude": True, "codex": "yes"},
                "providers": {"claude": {"ok": True, "rows": [
                    {"key": "claude:weekly_all", "label": "Week", "pct": 12, "severity": {"x": 1}, "as_of": 5},
                    {"key": 7, "pct": 1}, "junk", {"key": "k2", "pct": "nan"}]}},
                "agents": [{"provider": "claude", "name": ["x"], "cwd": "/w", "state": "working",
                            "subagents": [{"desc": "d", "model": {"id": 1}}, 5]},
                           {"provider": "other"}, None]}
        c = W.clean_snapshot(snap)
        self.assertEqual(c["present"], {"claude": True, "codex": False})
        rows = c["providers"]["claude"]["rows"]
        self.assertEqual([(r["key"], r["severity"]) for r in rows], [("claude:weekly_all", None)])
        self.assertEqual(len(c["agents"]), 1)
        a = c["agents"][0]
        self.assertEqual((a["name"], a["subagents"]), ("session", [{"desc": "d", "type": None, "model": None,
                                                                     "since": None}]))
        self.assertIsNone(W.clean_snapshot([1, 2]))

    def test_host_comes_from_the_source_not_the_snapshot(self):
        snap = W.clean_snapshot({"host": "Windows", "present": {"claude": True},
                                 "agents": [{"provider": "claude", "name": "s", "cwd": "/x", "state": "idle"}]})
        _, agents, _ = W.merge_snapshots({"wsl:Ubuntu": (snap, 100.0)}, 100.0)
        self.assertEqual(agents[0]["host"], "WSL Ubuntu")

    def test_size_caps(self):
        snap = {"agents": [{"provider": "codex", "name": "n" * 5000}] * 1000}
        c = W.clean_snapshot(snap)
        self.assertEqual(len(c["agents"]), 300)
        self.assertEqual(len(c["agents"][0]["name"]), 80)


@unittest.skipIf(W is None, "tkinter not available")
class OpenFolder(unittest.TestCase):
    def test_only_plain_existing_folders(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "run.bat")
            open(f, "w").close()
            local = "Windows" if W.IS_WIN else "Linux"
            self.assertEqual(W.safe_folder(local, d), d)
            for bad in (f, os.path.join(d, "missing"), "\\\\evil\\share\\x", "https://example.invalid/",
                        "ms-settings:", "relative\\dir", d + "\\..\\..", None, 5, "", "C:\\x\0y"):
                self.assertIsNone(W.safe_folder(local, bad), bad)
        if W.IS_WIN:
            self.assertIsNone(W.safe_folder("WSL bad name!", "/tmp"))
            for bad in ("/tmp/../etc", "/a\\b", "relative", "C:\\Windows"):
                self.assertIsNone(W.safe_folder("WSL Ubuntu", bad), bad)


@unittest.skipIf(W is None, "tkinter not available")
class Settings(unittest.TestCase):
    def test_types(self):
        ok, bad = W.setting_ok, lambda k, v: not W.setting_ok(k, v)
        self.assertTrue(ok("width", 320) and ok("x", None) and ok("x", -5) and ok("wsl", ["Ubuntu"]))
        self.assertTrue(ok("claude_poll_s", [60, 180]) and ok("topmost", False) and ok("theme", "dark"))
        for k, v in (("width", "wide"), ("width", True), ("width", 0), ("claude_poll_s", [60]),
                     ("claude_poll_s", "60"), ("topmost", 1), ("wsl", 3), ("wsl", [1]), ("idle_collapse", None)):
            self.assertTrue(bad(k, v), (k, v))


@unittest.skipIf(W is None, "tkinter not available")
class FitPlan(unittest.TestCase):
    class Stub:
        row_provider = staticmethod(W.Widget.row_provider) if W else None

        def row_height(self, kind):
            return 10

    def test_trims_the_bigger_provider_and_keeps_limits(self):
        claude = [{"provider": "claude", "name": "c%d" % i} for i in range(30)]
        codex = [{"provider": "codex", "name": "x%d" % i} for i in range(4)]
        plan = ([("limit", {"prov": "claude"}), ("limit", {"prov": "claude"})] +
                [("agent", a) for a in claude] + [("sub", {"agent": claude[0]})] +
                [("idle_toggle", {"prov": "claude", "n": 5, "open": False}), ("sep", None),
                 ("limit", {"prov": "codex"})] + [("agent", a) for a in codex])
        out = W.Widget.fit_plan(self.Stub(), plan, 200)
        kinds = [k for k, _ in out]
        self.assertLessEqual(len(out) * 10, 200)
        self.assertEqual(kinds.count("limit"), 3)
        self.assertNotIn("sub", kinds)
        self.assertEqual(sum(1 for k, p in out if k == "agent" and p["provider"] == "codex"), 4)
        notes = [(i, p["text"]) for i, (k, p) in enumerate(out) if k == "note"]
        self.assertEqual(len(notes), 1)
        i, text = notes[0]
        self.assertEqual(out[i - 1][0], "agent")  # right under the last visible session
        shown = sum(1 for k, p in out if k == "agent" and p["provider"] == "claude")
        self.assertEqual(text, "+%d more sessions" % (30 - shown))


@unittest.skipIf(W is None, "tkinter not available")
class Workflows(unittest.TestCase):
    def test_cleaned(self):
        a = W.clean_snapshot({"agents": [{"provider": "claude", "workflows": [
            {"name": "flow", "done": "3", "total": float("inf"), "agents": [{"desc": "x"}, 4]}, "junk"]}]})["agents"][0]
        wf, = a["workflows"]
        self.assertEqual((wf["name"], wf["done"], wf["total"], len(wf["agents"])), ("flow", 3, 0, 1))  # numeric text is accepted, inf is not

    def test_rows_under_a_session(self):
        a = {"provider": "claude", "subagents": [{"desc": "s1"}],
             "workflows": [{"name": "f1", "agents": [{"desc": "w%d" % i} for i in range(5)]},
                           {"name": "f2", "agents": [{"desc": "z"}]}]}
        rows = [(k, (p.get("sub") or p.get("wf") or {}).get("desc") or (p.get("wf") or {}).get("name"),
                 p.get("nested"), p.get("n")) for k, p in W.Widget.sub_rows(a)]
        self.assertEqual(rows, [("sub", "s1", False, None), ("wf", "f1", None, None), ("sub", "w0", True, None),
                                ("sub", "w1", True, None), ("sub", "w2", True, None), ("wf", "f2", None, None),
                                ("sub_more", None, None, 3)])

    def test_fit_drops_workflow_rows_first(self):
        a = {"provider": "claude"}
        plan = [("limit", {"prov": "claude"}), ("agent", a), ("wf", {"agent": a, "wf": {}}),
                ("sub", {"agent": a, "sub": {}})]
        out = W.Widget.fit_plan(FitPlan.Stub(), plan, 25)
        self.assertEqual([k for k, _ in out], ["limit", "agent"])


if __name__ == "__main__":
    unittest.main()

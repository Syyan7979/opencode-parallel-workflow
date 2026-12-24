"""Tests for the usage report against a synthetic database: python3 -I tests/test_usage_report.py"""
import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "files" / "scripts" / "opencode-parallel-usage"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "files" / "lib"))
import usage_report  # noqa: E402

SECRET = "PRIVATE-TEXT"
NOW = time.time()


def step(agent, input=0, read=0, output=0, reasoning=0, content=None, error=None):
    data = {"agent": agent, "model": {"providerID": "p", "id": "m", "variant": "high"},
            "tokens": {"input": input, "output": output, "reasoning": reasoning,
                       "cache": {"read": read, "write": 0}},
            "cost": 0, "time": {"created": 1000, "firstToken": 1200, "completed": 2000}}
    if content:
        data["content"] = content
    if error:
        data["error"] = {"type": error, "message": SECRET}
    return data


def tool(name, status="completed", args=None, message=None):
    state = {"status": status, "input": args or {"prompt": SECRET}}
    if message:
        state["error"] = {"message": message}
    return {"type": "tool", "name": name, "state": state}


class UsageReportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.db = self.dir / "open code.db"
        self.prices = self.dir / "models.json"
        self.prices.write_text(json.dumps(
            {"p": {"models": {"m": {"cost": {"input": 1, "output": 10, "cache_read": 0.1}}}}}))
        db = sqlite3.connect(self.db)
        db.executescript("""
            create table session_v2 (id text, parent_id text, agent text, project_id text, title text);
            create table session_message
              (id text, session_id text, type text, seq int, time_created int, data text);
            create table session_part
              (message_id text, session_id text, type text, time_created int, data text);
        """)
        for row in (("root", None, "orchestrator"), ("child", "root", "implementer"),
                    ("grand", "child", "explore")):
            db.execute("insert into session_v2 values (?,?,?,?,?)", (*row, "proj", SECRET))
        self.seq = 0
        recent = int(NOW * 1000) - 1000

        def add(ident, session, data, kind="assistant", when=recent):
            self.seq += 1
            if "time" in data:
                data["time"]["created"] += self.seq
            db.execute("insert into session_message values (?,?,?,?,?,?)",
                       (ident, session, kind, self.seq, when, json.dumps(data)))

        add("old", "grand", step("explore", input=999), when=1000)
        add("a", "root", step("orchestrator", input=60_000, output=100, reasoning=100))
        add("b", "root", step("orchestrator", input=70_000, read=10_000))
        add("c", "child", step("implementer", input=10, read=1_000_000, content=[
            tool("read"), tool("subagent", args={"sessionID": "grand"}),
            tool("subagent", "error", message="subagent-guard refused this launch: x"),
        ]))
        add("d", "child", {}, kind="compaction")
        add("e", "grand", step("explore", error="provider.go-limit"))
        # Newer OpenCode keeps tool calls in session_part; content must not be counted twice.
        add("f", "root", step("orchestrator", content=[tool("subagent")]))
        db.execute("insert into session_part values (?,?,?,?,?)",
                   ("f", "root", "tool", recent, json.dumps(tool("subagent"))))
        db.commit()
        db.close()

    def insert(self, ident, session, data, kind="assistant", when=None):
        db = sqlite3.connect(self.db)
        with db:
            db.execute("insert into session_message values (?,?,?,?,?,?)",
                       (ident, session, kind, 100, when or int(NOW * 1000) - 1000, json.dumps(data)))
        db.close()

    def report(self, days=30):
        return usage_report.build_report(self.db, days, self.prices, now=NOW)

    def test_totals_roles_and_families(self):
        report = self.report()
        total = report["total"]
        self.assertEqual(total["steps"], 5)
        self.assertEqual(total["input"], 130_010)
        self.assertEqual(total["max_context"], 1_000_010)
        self.assertEqual(report["by_role"]["orchestrator"]["steps"], 3)
        self.assertEqual(list(report["by_family"]), ["root"])
        self.assertEqual(report["by_family"]["root"]["steps"], 5)
        self.assertEqual(report["sessions"], 3)

    def test_window(self):
        self.assertEqual(self.report(days=0)["total"]["steps"], 6)

    def test_cost_is_estimated_with_reasoning_billed_as_output(self):
        cost = self.report()["total"]["estimated_cost"]
        self.assertAlmostEqual(cost, (130_010 + 200 * 10 + 1_010_000 * 0.1) / 1e6)

    def test_unpriced_without_catalog(self):
        report = usage_report.build_report(self.db, 30, self.dir / "none.json", now=NOW)
        self.assertEqual(report["total"]["unpriced_steps"], 5)
        self.assertEqual(report["total"]["estimated_cost"], 0)

    def test_fast_mode_price(self):
        self.prices.write_text(json.dumps({"p": {"models": {"big": {
            "experimental": {"modes": {"fast": {"cost": {"input": 2}}}}}}}}))
        self.assertEqual(usage_report.load_prices(self.prices), {("p", "big-fast"): {"input": 2}})

    def test_compaction_usage_is_counted_by_model_but_is_not_a_step(self):
        summary = step("x", input=500)
        del summary["agent"]
        self.insert("g", "child", summary, "compaction")
        report = self.report()
        self.assertEqual(report["total"]["input"], 130_510)
        self.assertEqual(report["total"]["steps"], 5)
        self.assertEqual(report["by_model"]["p/m#high"]["compactions"], 1)
        self.assertEqual(report["by_role"]["implementer"]["input"], 510)

    def test_copied_history_is_counted_once(self):
        original = step("orchestrator", input=60_000, output=100, reasoning=100)
        original["time"]["created"] = 1002  # as step "a"
        self.insert("copy", "grand", original)
        report = self.report()
        self.assertEqual((report["total"]["steps"], report["copied_steps_skipped"]), (5, 1))

    def test_cold_resume_across_the_window_edge(self):
        self.insert("early", "grand", step("explore", input=1), when=1000)
        self.insert("late", "grand", step("explore", input=80_000))
        self.assertEqual(self.report()["total"]["cold_steps"], 2)

    def test_retries_and_failed_launch_with_a_child(self):
        data = step("explore", content=[{"type": "tool", "name": "subagent", "state": {
            "status": "error", "input": {}, "metadata": {"sessionID": "x"}}}])
        data["time"]["created"] = 1001
        data["retry"] = {"attempt": 1, "error": {"type": "provider.transport"}}
        self.insert("r", "grand", data)
        report = self.report()
        self.assertEqual(report["steps_with_retry"], {"provider.transport": 1})
        self.assertEqual(report["total"]["launches"], 2)

    def test_cold_resume_skips_a_sessions_first_step(self):
        total = self.report()["total"]
        self.assertEqual((total["cold_steps"], total["cold_input"]), (1, 70_000))

    def test_tools_compactions_and_errors(self):
        report = self.report()
        total = report["total"]
        self.assertEqual(total["tool_calls"], 4)
        self.assertEqual((total["launches"], total["follow_ups"]), (1, 1))
        self.assertEqual((total["tool_errors"], total["guard_refusals"]), (1, 1))
        self.assertEqual(total["compactions"], 1)
        self.assertEqual(report["by_role"]["implementer"]["compactions"], 1)
        self.assertEqual(report["terminal_step_errors"], {"provider.go-limit": 1})

    def test_no_output_form_carries_private_text_and_database_is_unchanged(self):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        report = self.report()
        stream = io.StringIO()
        usage_report.write_csv(report, stream)
        for text in (json.dumps(report), stream.getvalue(), usage_report.format_text(report)):
            self.assertNotIn(SECRET, text)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_command(self):
        run = lambda *args: subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True)
        done = run("--db", str(self.db), "--prices", str(self.prices), "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["total"]["steps"], 5)
        self.assertEqual(run("--db", str(self.dir / "missing.db")).returncode, 1)
        self.assertFalse((self.dir / "missing.db").exists())
        other = self.dir / "other.db"
        sqlite3.connect(other).execute("create table t (x)").connection.close()
        self.assertEqual(run("--db", str(other)).returncode, 1)
        self.assertEqual(run("--json", "--csv").returncode, 2)


if __name__ == "__main__":
    unittest.main()

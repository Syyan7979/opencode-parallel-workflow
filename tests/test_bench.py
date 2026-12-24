"""Every benchmark task's hidden tests must reject its starting code and accept its reference solution:
    python3 -I tests/test_bench.py"""
import importlib.util
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("bench_run", ROOT / "bench" / "run.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class BenchTaskTest(unittest.TestCase):
    def test_hidden_tests_discriminate(self):
        for task in bench.TASKS:
            with self.subTest(task=task), tempfile.TemporaryDirectory() as temp:
                project = Path(temp) / "project"
                fixture = ROOT / "bench" / "tasks" / task
                shutil.copytree(fixture / "repo", project)
                self.assertFalse(bench.check(task, project)[0], "starting code passes")
                shutil.copytree(fixture / "solution", project, dirs_exist_ok=True)
                passed, detail = bench.check(task, project)
                self.assertTrue(passed, detail)

    def watch(self, script, totals, max_usd=1.0, minutes=1):
        with tempfile.TemporaryDirectory() as temp, open(Path(temp) / "log", "w") as log:
            return bench.watch([sys.executable, "-c", script], temp, None, log, minutes, max_usd,
                               lambda: totals, poll=0.2)

    def test_run_is_stopped_at_the_limits(self):
        sleep = "import time; time.sleep(60)"
        self.assertEqual(self.watch(sleep, {"estimated_cost": 1.5}), "stopped: cost limit")
        self.assertEqual(self.watch(sleep, {"unpriced_steps": 1}), "stopped: a step has no catalog price")
        self.assertEqual(self.watch(sleep, {}, minutes=0.005), "timed out")
        self.assertEqual(self.watch("pass", {}), "finished")


if __name__ == "__main__":
    unittest.main()

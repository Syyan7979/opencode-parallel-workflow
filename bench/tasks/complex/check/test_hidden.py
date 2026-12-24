import os
import subprocess
import sys
import tempfile
import unittest

import money
from ledger import Ledger
from report import totals


class Hidden(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = os.path.join(temp.name, "book.json")

    def test_money(self):
        self.assertEqual([money.parse(t) for t in ("12", "12.5", "-0.07")], [1200, 1250, -7])
        self.assertEqual([money.format(c) for c in (1250, -7, 0)], ["12.50", "-0.07", "0.00"])
        for text in ("", "1.234", ".5", "1.", "1e3"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                money.parse(text)

    def test_ledger(self):
        book = Ledger(self.file)
        self.assertEqual(book.entries(), [])
        self.assertEqual(book.add("2026-02-02", "food", 500), 1)
        self.assertEqual(book.add("2026-01-05", "rent", 900), 2)
        book.remove(2)
        self.assertEqual(book.add("2026-01-05", "rent", 900), 3)
        self.assertEqual([e["id"] for e in Ledger(self.file).entries()], [3, 1])
        self.assertEqual([e["id"] for e in book.entries("2026-02")], [1])
        self.assertRaises(KeyError, book.remove, 99)
        self.assertRaises(ValueError, book.add, "2026-02-30", "food", 1)
        self.assertRaises(ValueError, book.add, "2026-02-01", "", 1)

    def test_report(self):
        rows = [{"category": c, "cents": n} for c, n in (("b", 5), ("a", 2), ("a", 3), ("c", 9))]
        self.assertEqual(totals(rows), [("c", 9), ("a", 5), ("b", 5)])

    def test_cli(self):
        def cli(*args):
            return subprocess.run([sys.executable, "cli.py", self.file, *args], capture_output=True, text=True)

        self.assertEqual(cli("add", "2026-03-01", "food", "2.5").stdout.strip(), "1")
        cli("add", "2026-04-01", "rent", "10")
        self.assertEqual(cli("report", "--month", "2026-03").stdout.split(), ["food", "2.50"])
        for args in (("add", "bad", "food", "1"), ("remove", "42")):
            done = cli(*args)
            self.assertEqual(done.returncode, 1)
            self.assertTrue(done.stderr.strip())
            self.assertNotIn("Traceback", done.stderr)

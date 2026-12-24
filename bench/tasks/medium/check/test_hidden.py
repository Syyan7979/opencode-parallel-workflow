import unittest

from duration import parse_duration
from slug import slugify


class Hidden(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(slugify("  Crème brûlée: the_2nd -- try! "), "creme-brulee-the-2nd-try")
        self.assertEqual(slugify("!!!"), "")

    def test_duration(self):
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("2d5s"), 172805)

    def test_bad_durations(self):
        for text in ("", "5", "1m1h", "1h1h", "1.5h", "-1s", "1h ", "1w"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_duration(text)

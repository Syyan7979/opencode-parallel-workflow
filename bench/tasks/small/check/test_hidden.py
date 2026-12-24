import unittest

from inventory import total_value


class Hidden(unittest.TestCase):
    def test_quantities(self):
        items = [{"price": 3, "quantity": 4}, {"price": 5, "quantity": 0}, {"price": 2, "quantity": 2}]
        self.assertEqual(total_value(items), 16)

    def test_empty(self):
        self.assertEqual(total_value([]), 0)

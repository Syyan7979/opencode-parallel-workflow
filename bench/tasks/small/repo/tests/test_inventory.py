import unittest

from inventory import total_value


class InventoryTest(unittest.TestCase):
    def test_single_units(self):
        self.assertEqual(total_value([{"price": 3, "quantity": 1}]), 3)

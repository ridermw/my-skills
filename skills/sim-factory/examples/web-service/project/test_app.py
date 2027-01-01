import unittest

from app.accounts import normalize


class AccountTests(unittest.TestCase):
    def test_name_is_normalized(self):
        self.assertEqual(normalize(" Ada "), "ada")

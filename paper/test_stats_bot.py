import unittest
from stats_bot import BUTTON, requested


class Stats(unittest.TestCase):
    def test_owner(self):
        msg = {"chat": {"type": "private", "id": 9}, "from": {"id": 9}}
        for value in (BUTTON, "/stats", "/start"):
            msg["text"] = value
            self.assertTrue(requested({"message": msg}, 9))
            self.assertFalse(requested({"message": msg}, 10))
        msg["chat"]["type"] = "group"
        self.assertFalse(requested({"message": msg}, 9))
        msg["chat"]["type"] = "private"
        msg["from"]["id"] = 1
        self.assertFalse(requested({"message": msg}, 9))

import unittest
from unittest.mock import patch
import mongomock
import puzzles


class TacticsTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        puzzles._initialized = False

    def call(self, action, uid=1, **args):
        return puzzles.dispatch(self.db, dict(uid=uid, name=str(uid), action=action, **args))

    def test_solo(self):
        start = self.call("solo")
        self.assertEqual(start["position"], self.call("solo")["position"])
        self.assertNotIn("solution", start["position"])
        self.assertIn("error", self.call("move", version=1, move="a1a1"))
        key = self.db.tactics.find_one()["key"]
        response = start
        for move in puzzles.puzzle(key)[3][1::2]:
            response = self.call("move", move=move, version=response["version"])
            self.assertTrue(response["feedback"]["correct"])
            if response["feedback"]["done"]:
                break
            self.assertNotIn("solution", response["feedback"])
        self.assertEqual(self.call("stats", 2, target=1)["solved"], 1)
        self.assertGreater(response["rating"], start["rating"])
        self.assertIn("error", self.call("move", move="skip", version=1))
        missed = self.call("move", move="skip", version=response["version"])
        self.assertEqual(missed["attempts"], 2)
        self.assertLess(missed["rating"], response["rating"])

    def test_private_race(self):
        code = self.call("host")["code"]
        self.assertEqual(self.call("join", 2, code=code)["state"], "countdown")
        self.assertIn("error", self.call("join", 3, code=code))
        self.assertIn("error", self.call("status", 3, code=code))
        room = self.db.tactics_races.find_one()
        with patch("puzzles.time.time", return_value=room["started"]/1000+1):
            a = self.call("status", code=code)
            self.assertEqual(a["position"], self.call("status", 2, code=code)["position"])
            for move in puzzles.puzzle(room["keys"][0])[3][1::2]:
                a = self.call("raceMove", code=code, move=move, version=a["version"])
                if a["players"][0]["score"]:
                    break
            self.assertEqual(a["players"][0]["score"], 1)
            self.assertEqual(self.call("raceMove", code=code, move="skip", version=1)["version"], a["version"])
        with patch("puzzles.time.time", return_value=room["expires"]/1000+1):
            self.assertEqual(self.call("status", 2, code=code)["state"], "finished")

    def test_public_match(self):
        code = self.call("match")["code"]
        self.assertEqual(self.call("match", 2)["code"], code)
        self.assertNotEqual(self.call("match", 3)["code"], code)

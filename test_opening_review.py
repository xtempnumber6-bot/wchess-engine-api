import unittest

import app
from openings_book import load_book
from test_review import evaluation, moves


class OpeningReviewTest(unittest.TestCase):
    def test_review_index_is_separate_from_live_bot_choices(self):
        repertoire, original = load_book()
        self.assertEqual(app.OPENINGS, repertoire)
        self.assertGreaterEqual(app.NAMED_OPENINGS, 12000)
        self.assertTrue(original.keys() <= app.BOOK_POSITIONS.keys())
        self.assertTrue(app.COMMON_OPENINGS)
        self.assertLessEqual(max(app.COMMON_OPENINGS.values()), 10)
        self.assertTrue(app.COMMON_OPENINGS.keys().isdisjoint(app.BOOK_POSITIONS))

    def test_leonardis_continuations_keep_the_correct_name(self):
        line = moves("e4 e5 d3 Nc6 Nc3 Nf6")
        self.assertEqual(app.detect_opening(line), ("King's Pawn Game: Leonardis Variation", 6))
        replay = app.replay_game(app.AnalyzeRequest(moves=line))
        scores = [evaluation(cp, "a2a3") for cp in (28, 26, 20, 2, -6, -8, -12)]
        report = app.build_final_report("test", *replay, scores, 19)
        self.assertEqual([m["cls"] for m in report["moveDetails"]], ["book"] * 6)
        self.assertNotIn("Leonardis", report["moveDetails"][0]["coachMsg"])
        self.assertIn("Leonardis", report["moveDetails"][-1]["coachMsg"])

    def test_gambit_transposition_and_non_book_followup(self):
        line = moves("e4 d5 d4 dxe4 c4")
        name, plies = app.detect_opening(line)
        self.assertIn("Blackmar-Diemer Gambit", name)
        self.assertNotIn("2.e4", name)
        self.assertEqual(plies, 4)
        self.assertIn("2.e4", app.detect_opening(moves("d4 d5 e4 dxe4"))[0])
        replay = app.replay_game(app.AnalyzeRequest(moves=line))
        scores = [evaluation(cp, best, 21) for cp, best in zip(
            [28, 26, 77, -70, -67, -152], ["e2e4", "c7c5", "e4d5", "d5e4", "b1c3", "e7e5"])]
        report = app.build_final_report("test", *replay, scores, 19)
        details = report["moveDetails"]
        self.assertEqual([m["cls"] for m in details], ["book"] * 4 + ["inaccuracy"])
        self.assertIn("exd5", details[2]["coachMsg"])
        self.assertGreater(details[2]["wpLoss"], 8)
        self.assertTrue(app.is_critical_move(details[2]["cls"], scores[2], scores[3]))
        self.assertIn("Nc3", details[-1]["coachMsg"])
        # Absence from the book is never itself a penalty.
        scores[-1] = evaluation(-67, "e7e5")
        self.assertEqual(app.classify_move(5, *replay[1:3], scores, name, plies), "excellent")

    def test_known_trap_cannot_hide_mate(self):
        line = moves("f3 e5 g4 Qh4#")
        opening = app.detect_opening(line)
        self.assertEqual(opening[1], 4)
        replay = app.replay_game(app.AnalyzeRequest(moves=line))
        scores = [evaluation(0, "e2e4")] * 3 + [dict(evaluation(-9999, "d8h4"), whiteMate=-1)]
        self.assertEqual(app.classify_move(3, *replay[1:3], scores, *opening), "blunder")

    def test_cache_edition_changes_new_imports_only(self):
        args = ("fast", "start", moves("e4 e5"), 1500, 1500)
        old = app.PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        self.assertNotEqual(app.pgn_reviews.key(*args), old.key(*args))

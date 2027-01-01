import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import chess
import chess.engine

import app


def moves(san):
    board = chess.Board()
    return [board.push_san(token).uci() for token in san.split()]


def evaluation(cp, best, depth=19):
    return dict(whiteCp=cp, whiteMate=None, bestMove=best, pv=best,
                secondCp=None, secondMate=None, depth=depth, source="stockfish")


# Fixed D21 position samples. The rules also need to work with colors reversed.
PAWN_CHECK = "7R/1p1R3p/p4pp1/P3q1k1/1P4P1/2P1pK1P/8/8 w - - 1 44"
ROOK_CHECK = "7R/1p5R/p4pp1/P3q1k1/1P4P1/2P1pK2/8/8 w - - 1 46"


def line(fen, uci):
    return app.replay_game(app.AnalyzeRequest(startFen=fen, moves=uci.split()))


class ReviewTest(unittest.TestCase):
    def test_unique_pawn_deflection_and_forcing_rook_sacrifice(self):
        for fen, uci, cp, second, reply, end, decline in (
            (PAWN_CHECK, "h3h4", 600, -399, "g5h4", 716, 1),
            (ROOK_CHECK, "h7h5", 689, -484, "g6h5", 683, None),
        ):
            replay = line(fen, uci)
            _, boards, played, _ = replay
            vals = [dict(evaluation(cp, uci, 21), secondCp=second),
                    dict(evaluation(end, reply, 21), secondMate=decline)]
            grade = app.grade_move(1, boards, played, vals, "", 0, ply_offset=boards[0].ply())
            self.assertEqual(grade.label, "brilliant")
            self.assertEqual(grade.acceptance.uci(), reply)
            report = app.build_final_report("test", *replay, vals, 19, ply_offset=boards[0].ply())
            self.assertIn("Kh6" if decline else "gxh5 is forced", report["moveDetails"][0]["coachMsg"])
            self.assertEqual(report["counts"]["w"]["brilliant"], 1)
            self.assertEqual(report["gradingVersion"], 2)

            mirror = [b.mirror() for b in boards]
            def flip(text):
                m = chess.Move.from_uci(text)
                return chess.Move(chess.square_mirror(m.from_square), chess.square_mirror(m.to_square))
            mirrored = [dict(evaluation(-cp, flip(uci).uci()), secondCp=-second),
                        dict(evaluation(-end, flip(reply).uci()), secondMate=-1 if decline else None)]
            self.assertEqual(app.grade_move(1, mirror, [flip(uci)], mirrored, "", 0, 30).label, "brilliant")

    def test_easy_win_or_harmless_pawn_check_does_not_earn_brilliant(self):
        for fen, move, reply in [(PAWN_CHECK, "h3h4", "g5h4"), (ROOK_CHECK, "h7h5", "g6h5")]:
            _, boards, played, _ = line(fen, move)
            vals = [dict(evaluation(700, move), secondCp=500), evaluation(720, reply)]
            self.assertEqual(app.grade_move(1, boards, played, vals, "", 0, 40).label, "best")
            vals[0]["secondCp"] = -300
            if fen == PAWN_CHECK:
                # With a viable refusal, the check alone is insufficient.
                self.assertNotEqual(app.grade_move(1, boards, played, vals, "", 0, 40).label, "brilliant")
            vals[1]["whiteCp"] = -100
            self.assertNotEqual(app.grade_move(1, boards, played, vals, "", 0, 40).label, "brilliant")

    def test_routine_captures_and_forced_replies_stay_best(self):
        for fen, move in (
            ("7R/1p1R3p/p4ppk/P3q3/1P4P1/2P1ppKP/8/8 w - - 8 43", "g3f3"),
            ("8/1p6/p4pk1/P3q2R/1P4P1/2P1pK2/8/8 w - - 1 48", "h5e5"),
        ):
            _, boards, played, _ = line(fen, move)
            vals = [dict(evaluation(690, move), secondCp=-870), evaluation(675, "")]
            self.assertEqual(app.grade_move(1, boards, played, vals, "", 0, 42).label, "best")
        _, boards, played, _ = line(ROOK_CHECK, "h7h5 g6h5 h8h5")
        vals = [evaluation(650, move.uci()) for move in played] + [evaluation(680, "g5g6")]
        vals[2]["secondCp"] = -800
        for ply in (2, 3):
            self.assertEqual(app.grade_move(ply, boards, played, vals, "", 0, 42).label, "best")

    def test_root_tie_requires_matching_move_and_score(self):
        _, boards, played, _ = line(chess.STARTING_FEN, "e2e4")
        vals = [dict(evaluation(30, "d2d4"), secondCp=30, secondMove="e2e4"), evaluation(21, "c7c5")]
        self.assertEqual(app.classify_move(1, boards, played, vals, "", 0), "best")
        vals[0]["secondMove"] = "g1f3"
        self.assertEqual(app.classify_move(1, boards, played, vals, "", 0), "excellent")

    def test_loss_context_on_either_side(self):
        cases = [
            ("3r2k1/1p1r3p/p2pnppQ/Pq2p3/1P2P3/2P2NPP/3R1P1K/3R4 w - - 1 29",
             "f3h4", "h6e3", 29, "e6g5", -249, "mistake"),
            ("3r2k1/1p1r3p/p3qpp1/P2pp1n1/1P2P1PN/2P1QP1P/3R3K/3R4 w - - 0 33",
             "e3d3", "d2d5", -9, "d5e4", -337, "blunder"),
            ("6k1/1p1R3p/p3qpp1/P3p1n1/1P2p1PN/2P2P1P/7K/3R4 b - - 0 35",
             "g5f3", "e4f3", -441, "h4f3", -18, "miss"),
            ("6k1/1p5p/p2Rqpp1/P2R4/1P4P1/2P1ppKP/8/8 b - - 1 39",
             "e6e4", "f3f2", 0, "d6d8", 709, "blunder"),
            ("r5k1/5ppp/8/8/8/8/8/3Q2K1 w - - 0 20",
             "d1a4", "d1d5", 0, "a8a4", -190, "blunder"),
        ]
        for fen, move, best, cp, reply, end, label in cases:
            _, boards, played, _ = line(fen, move)
            vals = [evaluation(cp, best), evaluation(end, reply)]
            self.assertEqual(app.classify_move(1, boards, played, vals, "", 0), label, move)

    def test_critical_moves_and_mate_transitions(self):
        before = evaluation(0, "e2e4")
        after = evaluation(30, "e7e5")
        for grade in ("mistake", "blunder", "miss", "great", "brilliant"):
            self.assertTrue(app.is_critical_move(grade, before, after))
        for grade in ("book", "best", "excellent", "good", "inaccuracy"):
            self.assertFalse(app.is_critical_move(grade, before, after))
        for sign in (1, -1):
            swing = evaluation(sign * 150, "e7e5")
            self.assertTrue(app.is_critical_move("best", before, swing))
            mate = dict(after, whiteCp=sign*9999, whiteMate=sign*4)
            winning = dict(after, whiteCp=sign*1100)
            self.assertTrue(app.is_critical_move("best", winning, mate))
            self.assertTrue(app.is_critical_move("excellent", mate, winning))
            self.assertFalse(app.is_critical_move("best", mate, dict(mate, whiteMate=sign*3)))

    def test_sicilian_book_boundary(self):
        line = moves("e4 c5 Nf3 Nc6 d3 e6 Be3 b6 c4 g6")
        name, plies = app.detect_opening(line)
        self.assertIn("Sicilian", name)
        self.assertEqual(plies, 6)
        replay = app.replay_game(app.AnalyzeRequest(moves=line))
        evals = [evaluation(cp, next(iter(b.legal_moves)).uci())
                 for cp, b in zip([28, 26, 34, 35, 22, -18, 9, -34, -25, -56, -40], replay[1])]
        report = app.build_final_report("x", *replay, evals, 19)
        for side in "wb":
            self.assertEqual(report["counts"][side]["book"], 3)
            self.assertEqual(sum(report["counts"][side].values()), 5)

    def test_book_transpositions_and_repetition(self):
        for line in ("d4 Nf6 c4 e6 Nc3 Bb4", "c4 Nf6 Nc3 e6 d4 Bb4"):
            self.assertEqual(app.detect_opening(moves(line)), ("Nimzo-Indian Defense", 6))
        self.assertEqual(app.detect_opening(moves("Nf3 Nf6 Ng1 Ng8 e4 e5"))[1], 2)
        self.assertEqual(app.detect_opening(moves("e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7"))[1], 10)

    def test_stream_and_report_agree_on_both_colors(self):
        replay = app.replay_game(app.AnalyzeRequest(moves=moves("e4 e5")))
        # With a large swing, White loses an equal position while Black
        # misses the chance to convert that advantage on the following ply.
        for cp, grades in [(10, ("excellent", "excellent")), (40, ("good", "good")),
                           (70, ("inaccuracy", "inaccuracy")), (120, ("mistake", "mistake")),
                           (190, ("mistake", "mistake")), (320, ("blunder", "miss"))]:
            evals = [evaluation(0,"d2d4"), evaluation(-cp,"c7c5"), evaluation(0,"g1f3")]
            report = app.build_final_report("x", "custom", *replay[1:], evals, 19)
            for ply, grade in enumerate(grades, 1):
                self.assertEqual(app.classify_move(ply, *replay[1:3], evals, "", 0), grade)
                self.assertEqual(report["moveDetails"][ply-1]["cls"], grade)

    def test_best_choice_and_conceding_mate(self):
        _, boards, played, _ = app.replay_game(app.AnalyzeRequest(moves=["f2f3"]))
        after = evaluation(-900, "e7e5")
        before = evaluation(0, "f2f3")
        self.assertEqual(app.classify_move(1, boards, played, [before, after], "", 0), "best")
        after["whiteMate"] = -2
        before = evaluation(-850, "e2e4")
        self.assertEqual(app.classify_move(1, boards, played, [before, after], "", 0), "blunder")


class StreamTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with_cache = patch.object(app, "fen_cache", app.OrderedDict())
        with_cache.start()
        self.addCleanup(with_cache.stop)
        isolated = patch.object(app, "engine_lock", app.PriorityEngineLock())
        isolated.start()
        self.addCleanup(isolated.stop)

    async def test_legacy_request_still_gets_d19(self):
        self.assertEqual(app.AnalyzeRequest().depth, 19)
        req = app.AnalyzeRequest(gameId="legacy", moves=moves("e4 e5 Nf3 Nc6"), depth=14)
        self.assertEqual(app.progress_key(req), app.progress_key(app.AnalyzeRequest(gameId="legacy", moves=req.moves)))
        app.cache_put(chess.Board(), evaluation(5, "d2d4", 17), True)
        async def fresh(board, **kwargs):
            self.assertEqual(kwargs["depth"], 19)
            self.assertIsNone(kwargs["time_cap"])
            self.assertEqual(kwargs["multi_pv"], 2)
            return evaluation(0, next(iter(board.legal_moves)).uci())
        with patch.object(app, "mongo_ready", False), patch.object(app, "USE_LICHESS_CLOUD", True), \
                patch.object(app, "fetch_lichess_cloud", return_value=evaluation(0, "e2e4", 18)), \
                patch.object(app, "eval_with_stockfish", side_effect=fresh) as sf:
            stream = await app.analyze_game_sse(req)
            events = [e async for e in stream.body_iterator]
        self.assertEqual(sf.await_count, 5)
        self.assertIn("event: done", events[-1])
        r = json.loads(events[-1].split("data: ")[1])["report"]
        self.assertEqual((r["depth"], [e["depth"] for e in r["evals"]]), (19, [19]*5))
        self.assertEqual((r["criticalDepth"], r["criticalPlies"]), (21, []))
        self.assertNotIn(app.progress_key(req), app._live_progress)

    async def test_critical_recheck_merges_neighbors_and_regrades_both_sides(self):
        req = app.AnalyzeRequest(gameId="match", moves=moves("e4 e5 Nf3 Nc6"))
        searches = []

        async def search(board, **kwargs):
            ply, depth = len(board.move_stack), kwargs["depth"]
            searches.append((ply, depth))
            self.assertIsNone(kwargs["time_cap"])
            self.assertEqual(kwargs["multi_pv"], 2)
            # The first two moves look bad at D19 but are book moves at D21.
            cp = -210 if ply == 1 and depth == 19 else 0
            best = ["d2d4", "c7c5", "g1f3", "b8c6", "f1b5"][ply]
            return evaluation(cp, best, depth)

        with patch.object(app, "USE_LICHESS_CLOUD", False), patch.object(app, "mongo_ready", False), \
                patch.object(app, "eval_with_stockfish", side_effect=search), \
                patch.object(app, "verify_brilliant_candidates", return_value=set()) as verify:
            stream = await app.analyze_game_sse(req)
            events = [e async for e in stream.body_iterator]
        self.assertEqual(searches, [(i, 19) for i in range(5)] + [(i, 21) for i in range(3)])
        self.assertEqual(verify.await_args.kwargs["verify_depth"], 21)
        data = [json.loads(e.split("data: ")[1]) for e in events]
        self.assertEqual([d["completed"] for d in data if "completed" in d], [0, 1, 2, 3])
        self.assertEqual([d["pct"] for d in data[:-1]], sorted(d["pct"] for d in data[:-1]))
        report = data[-1]["report"]
        self.assertEqual(report["criticalPlies"], [1, 2])
        self.assertEqual([e["depth"] for e in report["evals"]], [21,21,21,19,19])
        self.assertEqual([m["cls"] for m in report["moveDetails"]], ["book"]*4)
        self.assertEqual(report["counts"]["w"]["blunder"], 0)
        self.assertEqual(report["counts"]["b"]["book"], 2)

    async def test_cached_deep_mate_and_terminal_need_no_search(self):
        req = app.AnalyzeRequest(moves=moves("f3 e5 g4 Qh4#"))
        _, boards, played, _ = app.replay_game(req)
        for i, move in enumerate(played):
            app.cache_put(boards[i], evaluation(0, move.uci(), 21 if i == 3 else 19), True)
        with patch.object(app, "mongo_ready", False), patch.object(app, "eval_with_stockfish") as search:
            stream = await app.analyze_game_sse(req)
            events = [e async for e in stream.body_iterator]
        search.assert_not_awaited()
        r = json.loads(events[-1].split("data: ")[1])["report"]
        self.assertEqual(r["criticalPlies"], [4])
        self.assertTrue(r["evals"][4]["terminal"])
        self.assertFalse(any("event: critical" in e for e in events))

    async def test_acceptance_must_hold_even_if_sacrifice_is_declined(self):
        replay = line(PAWN_CHECK, "h3h4 g5h6")
        _, boards, played, _ = replay
        vals = [dict(evaluation(600, "h3h4", 21), secondCp=-399),
                dict(evaluation(716, "g5h4", 21), secondMate=1),
                dict(evaluation(9999, "d7h7", 21), whiteMate=1)]
        with patch.object(app, "eval_with_stockfish", return_value=evaluation(-300, "d7h7", 21)) as search:
            rejected = await app.verify_brilliant_candidates(boards, played, vals, 21, 86)
        self.assertIn(1, rejected)
        self.assertEqual(search.await_args.args[0].peek().uci(), "g5h4")
        self.assertEqual(search.await_args.kwargs["depth"], 21)
        report = app.build_final_report("test", *replay, vals, 19, rejected_brilliant_plies=rejected, ply_offset=86)
        self.assertEqual(report["counts"]["w"]["brilliant"], 0)

    async def test_reuses_deep_played_acceptance(self):
        _, boards, played, _ = line(ROOK_CHECK, "h7h5 g6h5")
        vals = [dict(evaluation(689, "h7h5", 21), secondCp=-484),
                evaluation(683, "g6h5", 21), evaluation(673, "h8h5", 21)]
        with patch.object(app, "eval_with_stockfish") as search:
            rejected = await app.verify_brilliant_candidates(boards, played, vals, 21, 90)
        self.assertEqual(rejected, set())
        search.assert_not_called()

    async def test_live_bot_interrupts_and_review_resumes(self):
        start = asyncio.Event()
        order = []

        async def search(*args, **kw):
            order.append("review")
            if not start.is_set():
                start.set()
                await asyncio.Future()
            return [dict(depth=19, pv=[chess.Move.from_uci("e2e4")],
                         score=chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE))]

        eng = AsyncMock()
        eng.analyse.side_effect = search
        with patch.object(app, "ensure_engine", return_value=eng):
            task = asyncio.create_task(app.eval_with_stockfish(chess.Board()))
            await asyncio.wait_for(start.wait(), 1)
            async with app.engine_lock.acquire(priority=0):
                order.append("bot")
            result = await asyncio.wait_for(task, 1)
        self.assertEqual(order, ["review", "bot", "review"])
        self.assertEqual(result["depth"], 19)

    async def test_keepalive_cancellation_releases_source(self):
        stopped = asyncio.Event()
        async def slow():
            try:
                await asyncio.Future()
                yield "done"
            finally:
                stopped.set()
        stream = app.with_keepalive(slow(), .005)
        self.assertTrue((await anext(stream)).startswith(":"))
        await stream.aclose()
        self.assertTrue(stopped.is_set())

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


class ReviewTest(unittest.TestCase):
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
        for cp, grade in [(10, "excellent"), (40, "good"), (70, "inaccuracy"),
                          (120, "mistake"), (190, "blunder")]:
            evals = [evaluation(0,"d2d4"), evaluation(-cp,"c7c5"), evaluation(0,"g1f3")]
            report = app.build_final_report("x", "custom", *replay[1:], evals, 19)
            for ply in (1, 2):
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
        self.assertNotIn(app.progress_key(req), app._live_progress)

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

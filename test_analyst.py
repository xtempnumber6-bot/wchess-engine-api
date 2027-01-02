import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import mongomock
from fastapi import FastAPI
from pydantic import ValidationError

import app
from analyst import PgnReviews, parse_game, register_analyst
from test_review import evaluation


PGN = '[White "A & B"]\n[Black "C"]\n\n1. e4 {comment} e5 (1... c5 (1... d5)) 2.Nf3! Nc6 $1 *'


class AnalystTest(unittest.IsolatedAsyncioTestCase):
    def test_import(self):
        game = parse_game(PGN)
        self.assertEqual(game["whiteName"], "A & B")
        self.assertEqual(game["moves"], ["e2e4", "e7e5", "g1f3", "b8c6"])
        for invalid in ("", "1. e4 e4", "1. d4 --", "1. e4 e5 bad", "1. d4 1-0 1. e4", "1. e4 (c5"):
            with self.assertRaises(ValueError):
                parse_game(invalid)
        with self.assertRaises(ValidationError):
            app.AnalyzeRequest(mode="other")

    async def test_depth_profiles_and_live_lines(self):
        for mode, depth, critical in (("fast", 14, 16), ("medium", 16, 18), ("deep", 19, 21)):
            req = app.AnalyzeRequest(mode=mode, moves=["e2e4"])
            def search(board, **opts):
                pv = "e7e5 g1f3 b8c6 f1b5 a7a6" if board.ply() else "d2d4 d7d5"
                return dict(evaluation(0, pv.split()[0], opts["depth"]), pv=pv)
            with patch.object(app, 'eval_with_stockfish', side_effect=search) as sf, \
                    patch.object(app, 'USE_LICHESS_CLOUD', False), patch.object(app, 'mongo_ready', False), \
                    patch.object(app, 'cache_get', return_value=None), patch.object(app, 'is_critical_move', return_value=True):
                stream = await app.analyze_game_sse(req)
                events = [json.loads(e.split("data: ")[1]) async for e in stream.body_iterator]
            self.assertEqual([c.kwargs['depth'] for c in sf.await_args_list], [depth, depth, critical, critical])
            self.assertEqual(events[1]['lineSan'], {'fast': 'e5 Nf3', 'medium': 'e5 Nf3 Nc6 Bb5',
                                                    'deep': 'e5 Nf3 Nc6 Bb5 a6'}[mode])
            self.assertEqual(events[-2]['eval']['depth'], critical)
            self.assertEqual(events[-2]['ply'], 1)
            self.assertIn('1', events[-2]['grades'])
            report = events[-1]['report']
            self.assertEqual((report['mode'], report['depth'], report['criticalDepth']), (mode, depth, critical))
            self.assertGreater(report['elapsedMs'], 0)
            self.assertTrue({depth, critical} <= app.pool.allowed_depths)

    async def test_private_jobs_are_idempotent_and_reviews_survive_restart(self):
        db = mongomock.MongoClient().test
        key, token = 's'*32, 'a'*32
        reviews = PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        self.enterContext(patch.object(app, "pgn_reviews", reviews))
        self.enterContext(patch.object(app, "pool_database", return_value=db))
        analyze = AsyncMock(wraps=app.analyze_import)
        def service():
            api = FastAPI()
            register_analyst(api, key, AsyncMock(return_value=db), analyze, reviews)
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test",
                                     headers={"Authorization": "Bearer " + key})
        async def post(client, op, **extra):
            response = await client.post('/internal/analyst', json=dict(token=token, op=op, **extra))
            self.assertEqual(response.status_code, 200)
            return response.json()

        async with service() as client:
            self.assertEqual((await client.post('/internal/analyst', headers={"Authorization": "wrong"})).status_code, 403)
            self.assertEqual((await post(client, "prepare", mode="fast", pgn="1. e4 e4"))["status"], "invalid")
            self.assertEqual((await post(client, "run"))["status"], "missing")
            await post(client, "prepare", mode="fast", pgn=PGN)
            with patch.object(app, 'eval_with_stockfish', return_value=evaluation(0, "a2a3", 16)), \
                    patch.object(app, 'mongo_ready', False), patch.object(app, 'cache_get', return_value=None):
                for _ in range(50):
                    res = await post(client, "run")
                    if res['status'] == 'done':
                        break
                    await asyncio.sleep(.01)
            self.assertEqual(res['status'], 'done')
            self.assertNotIn('report', res)
        async with service() as client:
            saved = await post(client, 'review')
            self.assertEqual(saved['report']['counts'], res['summary']['counts'])
            self.assertEqual(saved['game']['id'], 'analyst_' + token)
            self.assertEqual(saved['report']['mode'], 'fast')
            self.assertEqual((await post(client, 'run'))['status'], 'done')
        # A Mini App paste after a Telegram analysis opens the exact same full report.
        doc = db.pgnReviews.find_one()
        job = db.analystReviews.find_one()
        self.assertNotIn("report", job)
        self.assertEqual(job["reviewKey"], doc["_id"])
        self.assertEqual(job["expires"], doc["expires"])
        self.assertNotIn("A & B", str(doc))
        with patch.object(app, "eval_with_stockfish") as search:
            result = await self.paste(mode="fast", moves=saved["game"]["moves"], sanMoves=["wrong"])
            self.assertTrue(result["cached"])
            self.assertEqual(result["report"], saved["report"])
            search.assert_not_awaited()

        # A different chat/user gets its own names and review link on the first poll.
        token = "b"*32
        async with service() as client:
            await post(client, "prepare", mode="fast", pgn='[White "Different"]\n1.e4 e5 2. Nf3 Nc6')
            reused = await post(client, "run")
            self.assertTrue(reused["summary"]["cached"])
            self.assertEqual(reused["summary"]["whiteName"], "Different")
            link = await post(client, "review")
            self.assertEqual(link["game"]["whiteName"], "Different")
            self.assertEqual(link["report"], saved["report"])
            db.analystReviews.update_one({"_id": token}, {"$set": {"expires": datetime.now(timezone.utc)-timedelta(seconds=1)}})
            self.assertEqual((await post(client, "review"))["status"], "missing")
        analyze.assert_awaited_once()

    async def paste(self, **fields):
        stream = await app.analyze_game_sse(app.AnalyzeRequest(**fields))
        events = [json.loads(e.split('data: ')[1]) async for e in stream.body_iterator if e.startswith('event:')]
        return events[-1]

    async def test_paste_then_command_cache_identity_and_expiry(self):
        db = mongomock.MongoClient().test
        reviews = PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        game = parse_game('[WhiteElo "1938?"]\n[BlackElo "1929"]\n' + PGN)
        fields = dict(mode="fast", moves=game["moves"], whiteRating=1938, blackRating=1929)
        self.enterContext(patch.object(app, "pgn_reviews", reviews))
        self.enterContext(patch.object(app, "pool_database", return_value=db))
        self.enterContext(patch.object(app, "cache_get", return_value=None))
        self.enterContext(patch.object(app, "USE_LICHESS_CLOUD", False))
        search = self.enterContext(patch.object(app, "eval_with_stockfish", return_value=evaluation(0, "a2a3", 21)))
        first = await self.paste(**fields, sanMoves=["forged"])
        self.assertFalse(first["cached"])
        self.assertEqual(first["report"]["moveDetails"][0]["san"], "e4")
        self.assertNotIn("forged", str(db.pgnReviews.find_one()))
        expires = datetime.fromisoformat(first["expiresAt"])
        self.assertAlmostEqual((expires-datetime.now(timezone.utc)).total_seconds(), 7*86400, delta=5)
        self.assertEqual(db.pgnReviews.index_information()["expires_1"]["expireAfterSeconds"], 0)
        key = db.pgnReviews.find_one()["_id"]

        # Use the deployed /analyst handler to verify the Mini App -> group path.
        api = FastAPI()
        callback = AsyncMock()
        register_analyst(api, "s"*32, app.pool_database, callback, reviews)
        token = "t"*32
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test",
                                    headers={"Authorization": "Bearer " + "s"*32}) as client:
            async def post(op, **extra):
                return (await client.post('/internal/analyst', json=dict(token=token, op=op, **extra))).json()
            await post("prepare", mode="fast", pgn='[WhiteElo "1938?"]\n[BlackElo "1929"]\n' + PGN)
            result = await post("run")
            self.assertEqual(result["status"], "done")
            self.assertTrue(result["summary"]["cached"])
            self.assertEqual((await post("review"))["report"], first["report"])
            callback.assert_not_awaited()
        self.assertEqual(search.await_count, 5)
        self.assertEqual((await self.paste(**fields))["expiresAt"], first["expiresAt"])
        self.assertEqual(search.await_count, 5)
        for change in (dict(mode="medium"), dict(mode="deep"), dict(blackRating=1600),
                       dict(moves=["d2d4"]), dict(startFen=game["startFen"].replace("0 1", "0 2"))):
            self.assertFalse((await self.paste(**(fields | change)))["cached"])
        self.assertEqual(db.pgnReviews.count_documents({}), 6)
        self.assertNotIn("cached", await self.paste(**fields, gameId="native-match"))
        self.assertEqual(db.pgnReviews.count_documents({}), 6)
        # Simulate an expired record that Mongo's periodic TTL cleanup hasn't removed yet.
        db.pgnReviews.drop_indexes()
        db.pgnReviews.update_one({"_id": key}, {"$set": {"expires": datetime.now(timezone.utc)-timedelta(days=1)}})
        self.assertIsNone(await reviews.get(db, key))
        search.reset_mock()
        self.assertFalse((await self.paste(**fields))["cached"])
        self.assertEqual(search.await_count, 5)

    async def test_duplicate_pastes_and_failed_search(self):
        db = mongomock.MongoClient().test
        reviews = PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        self.enterContext(patch.object(app, "pgn_reviews", reviews))
        self.enterContext(patch.object(app, "pool_database", return_value=db))
        self.enterContext(patch.object(app, "cache_get", return_value=None))
        fields = dict(mode="fast", moves=["e2e4"])
        with patch.object(app, "eval_with_stockfish", side_effect=RuntimeError("stopped")):
            self.assertIn("error", await self.paste(**fields))
        self.assertEqual(db.pgnReviews.count_documents({}), 0)
        with patch.object(app, "eval_with_stockfish", return_value=evaluation(0, "a2a3", 16)) as search:
            one, two = await asyncio.gather(self.paste(**fields), self.paste(**fields))
            self.assertEqual(search.await_count, 2)
        self.assertEqual(one["report"], two["report"])
        self.assertEqual({one["cached"], two["cached"]}, {True, False})
        doc = db.pgnReviews.find_one()
        other = PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        winner = await other.publish(db, doc["_id"], dict(one["report"], elapsedMs=700000))
        self.assertEqual(winner, doc)

    async def test_cancelled_paste_never_saves_a_partial_report_or_blocks_a_retry(self):
        db = mongomock.MongoClient().test
        reviews = PgnReviews(app.REVIEW_MODES, app.GRADING_VERSION)
        self.enterContext(patch.object(app, "pgn_reviews", reviews))
        self.enterContext(patch.object(app, "pool_database", return_value=db))
        self.enterContext(patch.object(app, "cache_get", return_value=None))
        fields = dict(mode="fast", moves=["e2e4", "e7e5"])
        with patch.object(app, "eval_with_stockfish", return_value=evaluation(0, "a2a3", 16)):
            stream = await app.analyze_game_sse(app.AnalyzeRequest(**fields))
            self.assertIn("event: progress", await anext(stream.body_iterator))
            await stream.body_iterator.aclose()
            self.assertEqual(db.pgnReviews.count_documents({}), 0)
            result = await asyncio.wait_for(self.paste(**fields), timeout=2)
            self.assertFalse(result["cached"])
            self.assertEqual(len(result["report"]["moveDetails"]), 2)

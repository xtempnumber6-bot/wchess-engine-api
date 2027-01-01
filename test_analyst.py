import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import mongomock
from fastapi import FastAPI
from pydantic import ValidationError

import app
from analyst import parse_game, register_analyst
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
        for mode, depth, critical in (("fast", 12, 14), ("medium", 16, 18), ("deep", 19, 21)):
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
        analyze = AsyncMock(wraps=app.analyze_import)
        def service():
            api = FastAPI()
            register_analyst(api, key, AsyncMock(return_value=db), analyze, app.REVIEW_MODES)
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
            with patch.object(app, 'eval_with_stockfish', return_value=evaluation(0, "a2a3", 14)), \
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
        analyze.assert_awaited_once()

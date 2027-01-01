import asyncio
import json
import time
import unittest
from unittest.mock import patch, AsyncMock

import chess
import httpx
import mongomock

import app
from engine_pool import EnginePool, FRESH
from test_review import evaluation


class PoolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = mongomock.MongoClient().test.engine_nodes
        self.a = EnginePool("https://first.onrender.com", 19)
        self.b = EnginePool("https://second.onrender.com", 19)
        self.b.register(self.db, True)
        self.a.register(self.db, True)

    def test_registration_age_and_filter(self):
        self.assertEqual(self.a.secret, self.b.secret)
        self.assertEqual(self.a.status(True)["connected"], 2)
        self.assertEqual(self.a.candidates(), [self.b.url])
        self.b.register(self.db, True)
        self.assertEqual(self.b.candidates(), [self.a.url])
        self.assertEqual(EnginePool("https://first.onrender.com@other.com", 19).url, "")
        self.db.insert_one({"_id": "http://127.0.0.1", "seen": time.time(), "ready": True, "depth": 19})
        self.a.register(self.db, True)
        self.assertEqual(self.a.candidates(), [self.b.url])
        with patch("engine_pool.time.time", return_value=time.time() + FRESH + 1):
            self.assertEqual(self.a.status(True)["connected"], 1)
            self.b.register(self.db, True)
            self.a.register(self.db, True)
            self.assertEqual(self.a.status(True)["connected"], 2)

    async def test_worker_auth_replay_and_history(self):
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(app, "pool", self.b), patch.object(app, "eval_with_stockfish") as search:
                path = self.b.url + "/internal/review-position"
                self.assertEqual((await client.post(path, json={})).status_code, 403)
                stamp, nonce = str(int(time.time())), "1" * 32
                body = json.dumps({"depth": 19, "probe": True}).encode()
                sig = self.a.sign(self.b.url, stamp, nonce, body)
                headers = {"x-review-token": f"{stamp}:{nonce}:{sig}"}
                self.assertEqual((await client.post(path, headers=headers, content=body)).status_code, 200)
                self.assertEqual((await client.post(path, headers=headers, content=body)).status_code, 409)
                search.assert_not_called()
                search.return_value = evaluation(20, "e2e4")
                payload = {"moves": ["g1f3", "g8f6", "f3g1", "f6g8"], "startFen": chess.STARTING_FEN}
                result = await self.a.rpc(client, self.b.url, payload, 2)
                self.assertEqual(result["depth"], 19)
                self.assertTrue(search.await_args.args[0].is_repetition(2))
                self.assertFalse(app.can_use_position_cache(search.await_args.args[0]))

    async def test_offline_peer_requeues_in_order(self):
        started = asyncio.Event()
        failed = []
        positions = []
        async def work(i, peer):
            if peer:
                if not failed:
                    started.set()
                    failed.append(i)
                    raise OSError("offline")
            else:
                await started.wait()
            return i * 2

        with patch.object(self.a, "rpc", new=AsyncMock()), self.assertLogs("engine_pool", level="WARNING"):
            async with asyncio.timeout(2), self.a.distribute(6, True, work) as stream:
                async for item in stream:
                    positions.append(item)
        self.assertEqual(positions, [(n, n*2) for n in range(6)])
        self.assertEqual(self.a.reassigned, 1)
        self.assertEqual(self.a.status(True)["connected"], 1)

    async def test_invalid_proof_does_not_receive_moves(self):
        sent = []
        async def forged(req):
            sent.append(json.loads(req.content))
            return httpx.Response(200, json={"ready": True})
        async def work(i, peer):
            self.assertIsNone(peer)
            await asyncio.sleep(.01)
            return i
        async with httpx.AsyncClient(transport=httpx.MockTransport(forged)) as client:
            with self.assertLogs("engine_pool", level="WARNING"):
                async with self.a.distribute(2, client, work) as stream:
                    self.assertEqual([p async for p in stream], [(0, 0), (1, 1)])
        self.assertEqual(sent, [{"depth":19, "probe":True}])

    async def test_all_down_fails_bounded_and_cancellation_stops_work(self):
        pool = EnginePool("", 19)
        with self.assertLogs("engine_pool", level="WARNING"), self.assertRaises(RuntimeError):
            async with asyncio.timeout(1), pool.distribute(3, None, AsyncMock(side_effect=OSError)) as stream:
                await anext(stream)
        cancelled = asyncio.Event()
        async def work(i, peer):
            if i == 0:
                return i
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        async with pool.distribute(2, None, work) as stream:
            self.assertEqual(await anext(stream), (0, 0))
        self.assertTrue(cancelled.is_set())

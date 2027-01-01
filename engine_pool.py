"""Cooperative review workers for trusted Render services sharing one MongoDB database."""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import HTTPException, Response

LOG = logging.getLogger(__name__)
ORIGIN = re.compile(r"https://[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.onrender\.com")
HEARTBEAT = 25
FRESH = 75
# A recently sleeping service may be woken by an actual review, never by background HTTP pings.
REMEMBER = 24 * 3600
MAX_PEERS = 12


class EnginePool:
    def __init__(self, url, depth, critical_depth=None, *, allowed_depths=None):
        url = url.rstrip("/")
        self.url = url if ORIGIN.fullmatch(url) else ""
        self.depth = depth
        self.critical_depth = critical_depth or depth
        self.allowed_depths = allowed_depths or {depth, self.critical_depth}
        self.secret = None
        self.peers = {}
        self.failed_until = {}
        self.nonces = {}
        self.task = None
        self.slot = asyncio.Semaphore(1)
        self.completed = self.reassigned = 0

    def register(self, collection, ready):
        # Only trusted database members can enroll. Never transmit the database
        # URI, archive credentials or shared signing key over worker HTTP.
        if not self.url:
            return
        if self.secret is None:
            doc = collection.find_one_and_update(
                {"_id": "signing-key-v1"}, {"$setOnInsert": {"key": secrets.token_hex(32)}},
                upsert=True, return_document=True)
            self.secret = bytes.fromhex(doc["key"])
        now = time.time()
        collection.update_one({"_id": self.url}, {"$set": {
            "seen": now, "ready": ready, "depth": self.depth,
        }}, upsert=True)
        docs = collection.find({"seen": {"$gte": now - REMEMBER},
                                "depth": self.depth, "ready": True,
                                "_id": {"$ne": self.url}}).sort("seen", -1).limit(MAX_PEERS)
        self.peers = {d["_id"]: d["seen"] for d in docs if ORIGIN.fullmatch(str(d["_id"]))}

    async def monitor(self, database, ready):
        while True:
            try:
                db = await database()
                if db is not None:
                    await asyncio.to_thread(self.register, db["engine_nodes"], ready())
            except Exception as exc:
                LOG.warning("Engine discovery unavailable (%s), retrying", type(exc).__name__)
            await asyncio.sleep(HEARTBEAT)

    def candidates(self, age=FRESH):
        now = time.time()
        return [url for url, seen in self.peers.items()
                if seen >= now - age and self.failed_until.get(url, 0) <= now]

    def status(self, ready):
        live = self.candidates()
        return {"connected": int(ready) + len(live), "online": sorted(live),
                "origins": sorted(url for url, seen in self.peers.items() if seen >= time.time() - REMEMBER),
                "known": 1 + len(self.peers), "registered": self.secret is not None,
                "remotePositions": self.completed, "reassigned": self.reassigned}

    def sign(self, url, stamp, nonce, body):
        prefix = f"review-v1\n{url}\n{stamp}\n{nonce}\n".encode()
        return hmac.new(self.secret, prefix + body, hashlib.sha256).hexdigest()

    async def receive(self, request, evaluate):
        if not self.secret or not self.url:
            raise HTTPException(404)
        token = request.headers.get("x-review-token", "")
        if not re.fullmatch(r"[0-9]{10}:[a-f0-9]{32}:[a-f0-9]{64}", token):
            raise HTTPException(403)
        stamp, nonce, signature = token.split(":")
        now = time.time()
        if abs(now - int(stamp)) > 60:
            raise HTTPException(403)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 8192:
                raise HTTPException(413)
            raw.extend(chunk)
        if not hmac.compare_digest(signature, self.sign(self.url, stamp, nonce, raw)):
            raise HTTPException(403)
        self.nonces = {k: exp for k, exp in self.nonces.items() if exp >= now}
        if nonce in self.nonces:
            raise HTTPException(409)
        self.nonces[nonce] = int(stamp) + 60
        payload = json.loads(raw)
        if payload.get("depth") not in self.allowed_depths:
            raise HTTPException(409)
        if payload.get("probe"):
            result = {"ready": True}
        else:
            if self.slot.locked():
                raise HTTPException(429)
            async with self.slot:
                result = await evaluate(payload)
        data = json.dumps(result).encode()
        return Response(data, media_type="application/json",
                        headers={"x-review-proof": self.sign(self.url, "reply", nonce, data)})

    async def rpc(self, client, url, payload, timeout):
        stamp, nonce = str(int(time.time())), secrets.token_hex(16)
        raw = json.dumps({"depth": self.depth, **payload}).encode()
        token = f"{stamp}:{nonce}:{self.sign(url, stamp, nonce, raw)}"
        async with asyncio.timeout(timeout):
            response = await client.post(url + "/internal/review-position",
                                         content=raw, headers={"x-review-token": token},
                                         timeout=httpx.Timeout(timeout, connect=4), follow_redirects=False)
            response.raise_for_status()
            proof = self.sign(url, "reply", nonce, response.content)
            if not hmac.compare_digest(response.headers.get("x-review-proof", ""), proof):
                raise ValueError("Unexpected worker")
            return response.json()

    @asynccontextmanager
    async def distribute(self, count, client, evaluate, *, depth=None):
        """One outstanding position per server. A failed job goes to the next free server."""
        results = asyncio.Queue()
        peers = self.candidates(REMEMBER) if client and self.secret else []

        async def run(url):
            current = None
            try:
                if url:
                    # Prove membership before disclosing any moves to a possibly recycled URL.
                    probe = {"probe": True}
                    if depth is not None:
                        probe["depth"] = depth
                    await self.rpc(client, url, probe, 45)
                while True:
                    current = await jobs.get()
                    ev = await evaluate(current, url)
                    results.put_nowait((current, ev))
                    current = None
            except Exception as exc:
                if url:
                    # A D19-only node can still serve the first pass during a rolling upgrade.
                    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (409, 429):
                        self.failed_until[url] = time.time() + FRESH
                LOG.warning("Review worker unavailable (%s)", type(exc).__name__)
                if current is not None:
                    self.reassigned += 1
                    jobs.put_nowait(current)
                results.put_nowait((None, None))

        async def stream():
            remaining = len(tasks)
            ordered = {}
            next_ply = 0
            while next_ply < count:
                ply, ev = await results.get()
                if ply is None:
                    remaining -= 1
                    if not remaining:
                        raise RuntimeError("No review engines available")
                    continue
                ordered[ply] = ev
                while next_ply in ordered:
                    yield next_ply, ordered.pop(next_ply)
                    next_ply += 1

        jobs = asyncio.PriorityQueue()
        for i in range(count):
            jobs.put_nowait(i)
        tasks = [asyncio.create_task(run(url)) for url in [None, *peers]]
        try:
            yield stream()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

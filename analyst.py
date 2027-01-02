"""Shared PGN reviews and private Telegram jobs. The bot retains chat IDs and credentials."""
import asyncio
import hashlib
import hmac
import json
import re
import time
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from weakref import WeakValueDictionary

import chess
from fastapi import HTTPException, Request

RESULTS = {"1-0": "w", "0-1": "b", "1/2-1/2": "draw", "*": ""}
REVIEW_TTL = timedelta(days=7)


class PgnReviews:
    """Only server-graded reports are shared. Keep names and tokens in the private job."""
    def __init__(self, modes, grading_version):
        self.modes = modes
        self.grading_version = grading_version
        self.locks = WeakValueDictionary()
        self.indexed = False

    def key(self, mode, fen, moves, white, black):
        # Ratings affect game Elo. Names, comments and formatting do not affect analysis.
        inputs = [self.grading_version, mode, self.modes[mode], fen, moves, white, black]
        return hashlib.sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()

    def lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    async def get(self, db, key):
        if db is None:
            return None
        try:
            return await asyncio.to_thread(db["pgnReviews"].find_one,
                                           {"_id": key, "expires": {"$gt": datetime.now(timezone.utc)}})
        except Exception as exc:
            print(f"[pgn] cache read failed ({type(exc).__name__})")
            return None

    def _publish(self, collection, key, report):
        if not self.indexed:
            collection.create_index("expires", expireAfterSeconds=0)
            self.indexed = True
        now = datetime.now(timezone.utc)
        # TTL cleanup is asynchronous. Remove only a stale copy, then let the
        # first coordinator to finish determine the result on every replica.
        collection.delete_one({"_id": key, "expires": {"$lte": now}})
        return collection.find_one_and_update(
            {"_id": key}, {"$setOnInsert": {"report": report, "expires": now + REVIEW_TTL}},
            upsert=True, return_document=True)

    async def publish(self, db, key, report):
        if db is None:
            return None
        try:
            return await asyncio.to_thread(self._publish, db["pgnReviews"], key, report)
        except Exception as exc:
            print(f"[pgn] cache write failed ({type(exc).__name__})")
            return await self.get(db, key)


def parse_game(pgn):
    """Read one main line, rejecting illegal moves instead of grading a truncated game."""
    headers = {}

    def header(match):
        headers[match[1]] = match[2]
        return " "

    body = re.sub(r'(?m)^\s*\[(\w+)\s+"(.*)"\]\s*$', header, pgn.strip().lstrip("\ufeff"))
    if (headers.get("Variant") or "Standard").lower() not in ("standard", "chess", "normal"):
        raise ValueError("Only standard chess is supported")
    body = re.sub(r"\{[^}]*\}|;[^\n]*|\$\d+", " ", body)
    for _ in range(32):
        if "(" not in body:
            break
        body = re.sub(r"\([^()]*\)", " ", body)
    body = re.sub(r"\d+\.(?:\.\.)?|\.\.\.", " ", body)
    board = chess.Board(headers.get("FEN", "").strip() or chess.STARTING_FEN)
    if not board.is_valid():
        raise ValueError("Invalid starting board")
    start = board.fen()
    moves, sans = [], []
    result = headers.get("Result", "*")
    tokens = [token for token in body.split() if not token.isdecimal()]
    if tokens and tokens[-1] in RESULTS:
        result = tokens.pop()
    if not 1 <= len(tokens) <= 350:
        raise ValueError("Expected 1 to 350 plies")
    for token in tokens:
        token = re.sub(r"e\.p\.$", "", token.rstrip("+#!?"), flags=re.I)
        if token.lower() in ("o-o", "o-o-o"):
            token = token.upper()
        if re.fullmatch(r"[a-h][1-8][a-h][1-8][qrbn]?", token, re.I):
            token = token.lower()
        move = board.parse_san(token)
        if not move:
            raise ValueError("Null move")
        moves.append(move.uci())
        sans.append(board.san(move))
        board.push(move)

    def rating(tag):
        value = headers.get(tag, "")
        match = re.match(r"\s*\+?([0-9]+)", value)
        rating = int(match[1]) if match else 0
        return rating if 1 <= rating <= 9999 else 1500

    if board.is_checkmate() or board.is_stalemate():
        result = board.result()
    return dict(isPgnImport=True, startFen=start, fen=board.fen(), moves=moves, sanMoves=sans,
                whiteName=headers.get("White", "White")[:80], blackName=headers.get("Black", "Black")[:80],
                whiteRating=rating("WhiteElo"), blackRating=rating("BlackElo"), whiteId=0, blackId=0,
                winner=RESULTS.get(result, ""), myColor="w", turn="w" if board.turn else "b",
                status="checkmate" if board.is_checkmate() else "draw" if result == "1/2-1/2" else "resigned")


def register_analyst(app, key, database, analyze, reviews):
    # One coordinator process per Render service. A poll after restart resumes
    # from Mongo's normalized moves and the engine's existing position cache.
    running = {}
    indexed = False

    async def finish(collection, job, review_key, report, expires, cached):
        game = job["game"]
        summary = {k: report[k] for k in ("mode", "opening", "elapsedMs", "counts",
                                           "whiteAcc", "blackAcc", "whiteElo", "blackElo", "phases")}
        summary.update(whiteName=game["whiteName"], blackName=game["blackName"], cached=cached)
        # Keep just a reference per chat link, except when shared storage was unavailable.
        result = {"status": "done", "summary": summary}
        if expires is not None:
            result.update(reviewKey=review_key, expires=expires)
        else:
            result.update(report=report, expires=datetime.now(timezone.utc) + REVIEW_TTL)
        await asyncio.to_thread(collection.update_one, {"_id": job["_id"], "status": "ready"}, {"$set": result})
        return dict(ok=True, status="done", summary=summary)

    async def run(collection, job, review_key):
        token = job["_id"]
        try:
            async with asyncio.timeout(3600):
                stream = await analyze(job["game"], job["mode"])
                async with aclosing(stream.body_iterator) as events:
                    async for event in events:
                        if event.startswith(":"):
                            continue
                        data = json.loads(event.split("data: ", 1)[1])
                        if "error" in data:
                            raise RuntimeError("Analysis failed")
                        if "report" in data:
                            expires = datetime.fromisoformat(data["expiresAt"]) if data.get("expiresAt") else None
                            await finish(collection, job, review_key, data["report"], expires, data.get("cached", False))
                            return
                        running[token]["pct"] = data["pct"]
                raise RuntimeError("Incomplete analysis")
        except Exception:
            await asyncio.to_thread(collection.update_one, {"_id": token, "status": "ready"},
                                    {"$set": {"status": "failed"}})
        finally:
            running.pop(token, None)

    @app.post("/internal/analyst", include_in_schema=False)
    async def analyst(request: Request):
        nonlocal indexed
        if len(key) < 32 or not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                                   ("Bearer " + key).encode()):
            raise HTTPException(403)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 65536:
                raise HTTPException(413)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError()
        except ValueError:
            raise HTTPException(400) from None
        token, op = data.get("token"), data.get("op")
        if not isinstance(token, str) or not re.fullmatch("[a-z0-9]{32}", token):
            raise HTTPException(400)
        if op == "run" and token in running:
            state = running[token]
            return dict(ok=True, status="running", pct=state["pct"], elapsedMs=int(1000*(time.monotonic()-state["start"])))
        db = await database()
        if db is None:
            raise HTTPException(503)
        collection = db["analystReviews"]
        if op == "prepare":
            mode, pgn = data.get("mode"), data.get("pgn")
            if not isinstance(mode, str) or mode not in reviews.modes or not isinstance(pgn, str) or len(pgn) > 4096:
                raise HTTPException(400)
            try:
                game = await asyncio.to_thread(parse_game, pgn)
            except ValueError:
                return dict(ok=True, status="invalid")
            if not indexed:
                await asyncio.to_thread(collection.create_index, "expires", expireAfterSeconds=0)
                indexed = True
            game["id"] = "analyst_" + token
            await asyncio.to_thread(collection.update_one, {"_id": token}, {"$setOnInsert": {
                "mode": mode, "game": game, "status": "ready",
                "expires": datetime.now(timezone.utc) + timedelta(hours=2)}}, upsert=True)
            return dict(ok=True, status="ready")

        if op not in ("run", "review"):
            raise HTTPException(400)
        job = await asyncio.to_thread(collection.find_one, {"_id": token}, None if op == "review" else {"report": 0})
        if not job or (job.get("expires") and job["expires"].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc)):
            return dict(ok=True, status="missing")
        if job["status"] == "done":
            if op == "review":
                if "reviewKey" in job:
                    saved = await reviews.get(db, job["reviewKey"])
                    if not saved:
                        return dict(ok=True, status="missing")
                    return dict(ok=True, status="done", game=job["game"], report=saved["report"])
                return dict(ok=True, status="done", game=job["game"], report=job["report"])
            return dict(ok=True, status="done", summary=job["summary"])
        if op == "review" or job["status"] != "ready":
            return dict(ok=True, status=job["status"])
        game = job["game"]
        review_key = reviews.key(job["mode"], game["startFen"], game["moves"], game["whiteRating"], game["blackRating"])
        # A hit can answer the very first poll even when every engine is busy.
        saved = await reviews.get(db, review_key)
        if saved:
            return await finish(collection, job, review_key, saved["report"], saved["expires"], True)
        if token not in running:
            if len(running) >= 4:
                return dict(ok=True, status="queued")
            running[token] = dict(pct=0, start=time.monotonic(), task=asyncio.create_task(run(collection, job, review_key)))
        return dict(ok=True, status="running", pct=0, elapsedMs=0)

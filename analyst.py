"""Private Telegram PGN jobs. The bot retains the chat ID and Telegram credentials."""
import asyncio
import hmac
import json
import re
import time
from contextlib import aclosing
from datetime import datetime, timedelta, timezone

import chess
from fastapi import HTTPException, Request

RESULTS = {"1-0": "w", "0-1": "b", "1/2-1/2": "draw", "*": ""}


def parse_game(pgn):
    """Read one main line, rejecting illegal moves instead of grading a truncated game."""
    headers = {}

    def header(match):
        headers[match[1]] = match[2]
        return " "

    body = re.sub(r'(?m)^\s*\[(\w+)\s+"(.*)"\]\s*$', header, pgn)
    if headers.get("Variant", "Standard").lower() not in ("standard", "chess", "normal"):
        raise ValueError("Only standard chess is supported")
    body = re.sub(r"\{[^}]*\}|;[^\n]*|\$\d+", " ", body)
    for _ in range(32):
        if "(" not in body:
            break
        body = re.sub(r"\([^()]*\)", " ", body)
    body = re.sub(r"\d+\.(?:\.\.)?|\.\.\.", " ", body)
    board = chess.Board(headers.get("FEN", chess.STARTING_FEN))
    if not board.is_valid():
        raise ValueError("Invalid starting board")
    start = board.fen()
    moves, sans = [], []
    result = headers.get("Result", "*")
    tokens = body.split()
    if tokens and tokens[-1] in RESULTS:
        result = tokens.pop()
    if not 1 <= len(tokens) <= 350:
        raise ValueError("Expected 1 to 350 plies")
    for token in tokens:
        move = board.parse_san(token.rstrip("!?"))
        if not move:
            raise ValueError("Null move")
        moves.append(move.uci())
        sans.append(board.san(move))
        board.push(move)

    def rating(tag):
        value = headers.get(tag, "")
        return int(value) if re.fullmatch(r"[1-9][0-9]{1,3}", value) else 1500

    if board.is_checkmate() or board.is_stalemate():
        result = board.result()
    return dict(isPgnImport=True, startFen=start, fen=board.fen(), moves=moves, sanMoves=sans,
                whiteName=headers.get("White", "White")[:80], blackName=headers.get("Black", "Black")[:80],
                whiteRating=rating("WhiteElo"), blackRating=rating("BlackElo"), whiteId=0, blackId=0,
                winner=RESULTS.get(result, ""), myColor="w", turn="w" if board.turn else "b",
                status="checkmate" if board.is_checkmate() else "draw" if result == "1/2-1/2" else "resigned")


def register_analyst(app, key, database, analyze, modes):
    # One coordinator process per Render service. A poll after restart resumes
    # from Mongo's normalized moves and the engine's existing position cache.
    running = {}
    indexed = False

    async def run(collection, job):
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
                            report = data["report"]
                            summary = {k: report[k] for k in ("mode", "opening", "elapsedMs", "counts",
                                                               "whiteAcc", "blackAcc", "whiteElo", "blackElo", "phases")}
                            summary.update(whiteName=job["game"]["whiteName"], blackName=job["game"]["blackName"])
                            await asyncio.to_thread(collection.update_one, {"_id": token}, {
                                "$set": {"status": "done", "report": report, "summary": summary},
                                "$unset": {"expires": ""}})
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
            if not isinstance(mode, str) or mode not in modes or not isinstance(pgn, str) or len(pgn) > 4096:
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
        if not job:
            return dict(ok=True, status="missing")
        if job["status"] == "done":
            if op == "review":
                return dict(ok=True, status="done", game=job["game"], report=job["report"])
            return dict(ok=True, status="done", summary=job["summary"])
        if op == "review" or job["status"] != "ready":
            return dict(ok=True, status=job["status"])
        if token not in running:
            if len(running) >= 4:
                return dict(ok=True, status="queued")
            running[token] = dict(pct=0, start=time.monotonic(), task=asyncio.create_task(run(collection, job)))
        return dict(ok=True, status="running", pct=0, elapsedMs=0)

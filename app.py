import asyncio
import base64
import heapq
import io
import json
import math
import os
import random
import re
import shutil
import time
from collections import OrderedDict
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Set, Tuple
from urllib.parse import urlparse

import chess
import chess.engine
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

try:
    from pymongo import MongoClient, UpdateOne
except ImportError:
    MongoClient = None
    UpdateOne = None

from openings_book import load_review_book
from engine_pool import EnginePool
from analyst import PgnReviews, REVIEW_TTL, register_analyst

# ---------------------------------------------------------------------------
# W Chess — Native Stockfish 19 NNUE Game Review & Branch Eval Server (v2.0)
# Designed for Render Free Tier (512 MB RAM, 0.1 CPU):
#   - D19 MultiPV reviews with D21 critical positions, interruptible for live bot play
#   - In-Memory LRU FEN Transposition Cache (zero external deps, ~2-4 MB RAM)
#   - 7-Piece Syzygy Endgame Tablebase API (tablebase.lichess.ovh) + fallback
#   - Lichess Cloud Eval Hybrid + offline ECO opening index with transpositions
#   - Legal capture and Stockfish verification for tactical sacrifices
#   - Clean SAN Coach Messages & SAN Principal Variations
#   - 3-Fold Repetition & 50-Move Rule Awareness + Exact Promotion Matching
#   - Elo-Anchored, Complexity-Adjusted Game Rating + Lichess Harmonic Accuracy
# ---------------------------------------------------------------------------

STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH") or shutil.which("stockfish") or "/usr/local/bin/stockfish"
ENGINE_THREADS = int(os.environ.get("SF_THREADS", "1"))
ENGINE_HASH_MB = int(os.environ.get("SF_HASH_MB", "32"))
USE_LICHESS_CLOUD = os.environ.get("USE_LICHESS_CLOUD", "1") == "1"
USE_SYZYGY = os.environ.get("USE_SYZYGY", "1") == "1"
FEN_CACHE_MAX = int(os.environ.get("FEN_CACHE_MAX", "2500"))
TTS_CACHE_MAX = int(os.environ.get("TTS_CACHE_MAX", "140"))
AVATAR_CACHE_MAX = int(os.environ.get("AVATAR_CACHE_MAX", "260"))
TTS_VOICES = {
    "female": ("en-US-JennyNeural", "en-US-AriaNeural"),
    "male": ("en-US-AndrewNeural", "en-US-GuyNeural"),
}
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
MONGODB_DB = os.environ.get("MONGODB_DB", "wchess_engine").strip() or "wchess_engine"
MONGO_TTL_DAYS = int(os.environ.get("MONGO_TTL_DAYS", "180"))
ALLOWED_AVATAR_HOSTS = ("t.me", "telegram.org", "api.telegram.org")
ALLOWED_AVATAR_SUFFIXES = (".telegram-cdn.org", ".telesco.pe", ".telegram.org", ".t.me")

PIECE_VAL = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 100,
}

CLS_ORDER = [
    "brilliant",
    "great",
    "book",
    "best",
    "excellent",
    "good",
    "inaccuracy",
    "mistake",
    "miss",
    "blunder",
]

CLS_DESC = {
    "brilliant": "Strong sacrifice that keeps the advantage.",
    "great": "Critical only move that shifts or saves the position.",
    "book": "Standard opening theory.",
    "best": "Top engine choice.",
    "excellent": "Very close to the best move.",
    "good": "Solid move.",
    "inaccuracy": "Slight slip in the position.",
    "mistake": "Gives away significant advantage.",
    "miss": "Missed a winning opportunity.",
    "blunder": "Severe mistake that changes the outcome.",
}

REVIEW_DEPTH = 19
CRITICAL_DEPTH = 21
REVIEW_MODES = {"fast": (14, 16), "medium": (16, 18), "deep": (REVIEW_DEPTH, CRITICAL_DEPTH)}
GRADING_VERSION = 2
# New imports should not reuse a report graded with an older opening index.
BOOK_EDITION = 2
pgn_reviews = PgnReviews(REVIEW_MODES, (GRADING_VERSION, BOOK_EDITION))
MISTAKE_LOSS = 8.0
GREAT_GAP = 8.0
BLUNDER_LOSS = 25.0
pool = EnginePool(os.getenv("RENDER_EXTERNAL_URL", "") if os.getenv("WCHESS_POOL", "1") == "1" else "",
                  REVIEW_DEPTH, CRITICAL_DEPTH, allowed_depths={d for pair in REVIEW_MODES.values() for d in pair})
OPENINGS, BOOK_POSITIONS, COMMON_OPENINGS = load_review_book()
EARLY_PLIES = 10  # five full moves
NAMED_OPENINGS = sum(bool(row[1]) for row in BOOK_POSITIONS.values())
MAX_BOOK_PLY = max(item[0] for item in BOOK_POSITIONS.values())

# ---------------------------------------------------------------------------
# FastAPI App + Persistent Stockfish Manager + In-Memory LRU FEN Cache
# ---------------------------------------------------------------------------

app = FastAPI(title="W Chess Stockfish Engine API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

START_TIME = time.time()
STATS = {
    "totalGamesAnalyzed": 0,
    "totalBranchEvals": 0,
    "cloudHits": 0,
    "syzygyHits": 0,
    "cacheHits": 0,
    "mongoHits": 0,
    "mongoWrites": 0,
    "engineEvals": 0,
    "ttsHits": 0,
    "ttsCacheHits": 0,
    "avatarHits": 0,
    "avatarCacheHits": 0,
    "queueWaiting": 0,
}


class PriorityEngineLock:
    """Priority async lock so live Bot moves (0) and branch evals (1)
    always preempt background Game Review sweeps (2) on Render Free 0.1 CPU."""

    def __init__(self) -> None:
        self._locked = False
        self._waiters: List[Tuple[int, int, asyncio.Future]] = []
        self._seq = 0
        self.background_search: Optional[asyncio.Task] = None

    def acquire(self, priority: int = 2):
        lock = self

        class _Ctx:
            async def __aenter__(self_ctx):
                if not lock._locked and not lock._waiters:
                    lock._locked = True
                    return
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                lock._seq += 1
                heapq.heappush(lock._waiters, (priority, lock._seq, fut))
                if priority == 0 and lock.background_search is not None:
                    lock.background_search.cancel()
                try:
                    await fut
                except BaseException:
                    # Cancellation after ownership was handed off must release it.
                    if fut.done() and not fut.cancelled():
                        await self_ctx.__aexit__(None, None, None)
                    raise

            async def __aexit__(self_ctx, exc_type, exc, tb):
                while lock._waiters:
                    _, _, nxt = heapq.heappop(lock._waiters)
                    if not nxt.done():
                        nxt.set_result(True)
                        return
                lock._locked = False

        return _Ctx()

    async def __aenter__(self):
        self._default_ctx = self.acquire(priority=2)
        return await self._default_ctx.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        return await self._default_ctx.__aexit__(exc_type, exc, tb)


engine_lock = PriorityEngineLock()
engine_transport = None
engine_instance: Optional[chess.engine.UciProtocol] = None
engine_name = "Stockfish"
http_client: Optional[httpx.AsyncClient] = None
mongo_client = None
mongo_fen_col = None
mongo_ready = False

# Bounded LRU cache: epd_key -> evaluation dict (~2-4 MB max at 2,500 entries)
fen_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
# Bounded LRU MP3 cache: (voice_key, normalized_text) -> mp3 bytes (~2-3 MB max)
tts_cache: "OrderedDict[Tuple[str, str], bytes]" = OrderedDict()
# Bounded LRU Avatar cache: url -> compressed 64x64 JPEG bytes (or b"" if blank/invalid)
avatar_cache: "OrderedDict[str, bytes]" = OrderedDict()


def board_epd_key(board: chess.Board) -> str:
    """Position key ignoring halfmove/fullmove counters so transpositions hit cache."""
    parts = board.fen().split(" ")
    return " ".join(parts[:4])


def can_use_position_cache(board: chess.Board) -> bool:
    """Bypass transposition cache when near 50-move or repetition draw."""
    if board.halfmove_clock >= 80:
        return False
    if board.move_stack and board.is_repetition(2):
        return False
    return True


def cache_get(board: chess.Board, min_depth: int, need_second: bool) -> Optional[Dict[str, Any]]:
    if not can_use_position_cache(board):
        return None
    key = board_epd_key(board)
    entry = fen_cache.get(key)
    if entry is None:
        return None
    if not legal_pv_head(board, entry.get("bestMove", "")):
        fen_cache.pop(key, None)
        return None
    if entry.get("depth", 0) < min_depth:
        return None
    if need_second and not entry.get("hasMultiPv", False):
        if board.legal_moves.count() > 1:
            return None
    fen_cache.move_to_end(key)
    STATS["cacheHits"] += 1
    out = dict(entry)
    out["source"] = "cache"
    return out


def cache_put(board: chess.Board, ev: Dict[str, Any], has_multi_pv: bool) -> None:
    if not can_use_position_cache(board):
        return
    if ev.get("source") == "terminal":
        return
    key = board_epd_key(board)
    prev = fen_cache.get(key)
    if prev is not None:
        prev_d = prev.get("depth", 0)
        new_d = ev.get("depth", 0)
        prev_mpv = prev.get("hasMultiPv", False)
        # Never let a MultiPV=1 entry degrade a MultiPV=2 entry, or shallower overwrite deeper
        if prev_mpv and not has_multi_pv:
            return
        if prev_d > new_d:
            return
    stored = {
        "whiteCp": ev["whiteCp"],
        "whiteMate": ev["whiteMate"],
        "bestMove": ev.get("bestMove", ""),
        "pv": ev.get("pv", ""),
        "secondMove": ev.get("secondMove"),
        "secondCp": ev.get("secondCp"),
        "secondMate": ev.get("secondMate"),
        "depth": ev.get("depth", 0),
        "hasMultiPv": has_multi_pv,
    }
    fen_cache[key] = stored
    fen_cache.move_to_end(key)
    while len(fen_cache) > FEN_CACHE_MAX:
        fen_cache.popitem(last=False)


# ---------------------------------------------------------------------------
# Permanent MongoDB FEN Cache (Non-Blocking, Graceful Fallback)
# ---------------------------------------------------------------------------
_mongo_retry_after = 0.0
_mongo_connect_lock = asyncio.Lock()


async def ensure_archive_connection() -> None:
    # A cold start may lose its first MongoDB connection. Retry in one worker
    # with backoff rather than leaving the archive disabled until a redeploy.
    global _mongo_retry_after
    if mongo_ready or not MONGODB_URI:
        return
    async with _mongo_connect_lock:
        if not mongo_ready and time.monotonic() >= _mongo_retry_after:
            _mongo_retry_after = time.monotonic() + 20
            await asyncio.to_thread(_mongo_init_sync)


def _mongo_init_sync() -> bool:
    global mongo_client, mongo_fen_col, mongo_ready
    if not MONGODB_URI or MongoClient is None:
        mongo_ready = False
        return False
    client = None
    try:
        client = MongoClient(
            MONGODB_URI,
            serverSelectionTimeoutMS=2500,
            connectTimeoutMS=2500,
            socketTimeoutMS=2500,
            maxPoolSize=5,
            minPoolSize=0,
            appname="wchess-engine-api",
        )
        client.admin.command("ping")
        col = client[MONGODB_DB]["fen_cache"]
        try:
            col.create_index("updatedAt", expireAfterSeconds=MONGO_TTL_DAYS * 86400, background=True)
        except Exception:
            pass
        mongo_client = client
        mongo_fen_col = col
        mongo_ready = True
        print(f"[mongo] connected to {MONGODB_DB}.fen_cache")
        return True
    except Exception as exc:
        if client is not None:
            client.close()
        print(f"[mongo] connection unavailable ({type(exc).__name__})")
        mongo_ready = False
        return False


# Game history is durable. Never share the engine cache's expiry policy.
import hmac
import secrets
from fastapi import Request

_HISTORY_KEY = os.getenv("WCHESS_ARCHIVE_KEY", "").strip()
_HISTORY_FINAL = {"checkmate", "stalemate", "draw", "resigned", "timeout", "cancelled",
                  "three_check", "beacons_win", "atomic_blast", "antichess_win", "fourplayer_over"}
_history_slots = asyncio.Semaphore(2)
_history_configured = False


def _history_summary(row):
    visible = ("id gameType whiteId blackId whiteName blackName whiteRating blackRating "
               "whiteDelta blackDelta baseTimeSec incrementSec rated status winner drawReason turn "
               "creatorId createdAt updatedAt version").split()
    summary = {k: row.get(k) for k in visible}
    ids = {row.get("whiteId"), row.get("blackId")}
    summary["movesCount"] = len((row.get("moves") or "").split())
    summary["analysisJson"] = ""
    try:
        data = json.loads(row.get("analysisJson") or "{}")
        if row.get("gameType") == "fourplayer":
            for seat in data["seats"].values():
                if not seat.get("isBot"):
                    ids.add(seat.get("id"))
            summary["movesCount"] = int(data.get("moveCount") or 0)
            summary["fourInfo"] = json.dumps({
                "moveCount": summary["movesCount"], "seats": {
                    color: {k: seat.get(k) for k in ("id", "name", "pts", "isBot")}
                    for color, seat in data["seats"].items()
                }
            })
        elif row.get("gameType") == "chess" and data:
            counts = {s: {"brilliant": int(data.get("counts", {}).get(s, {}).get("brilliant", 0))}
                      for s in ("w", "b")}
            details = [{"cls": "brilliant", "mover": m.get("mover"), "ply": int(m.get("ply", 0)),
                        "san": str(m.get("san", ""))[:18]} for m in data.get("moveDetails", [])
                       if type(m) is dict and m.get("cls") == "brilliant"][:32]
            summary["analysisJson"] = json.dumps({"opening": str(data.get("opening") or "")[:90],
                                                 "counts": counts, "moveDetails": details}, separators=(",", ":"))
    except (ValueError, TypeError, KeyError, AttributeError):
        if row.get("gameType") == "fourplayer":
            raise HTTPException(409, "Unreadable seats")
    members = sorted(i for i in ids if type(i) is int and i > 0)
    if not members:
        raise HTTPException(409, "Missing participants")
    return members, summary


def _history_sync(body):
    global _history_configured
    if not mongo_ready or mongo_client is None:
        raise HTTPException(503, "History unavailable")
    if body.get("op") == "tactics":
        from puzzles import dispatch
        return dispatch(mongo_client[MONGODB_DB], body)
    if body.get("op") == "groups":
        from groups import dispatch
        return dispatch(mongo_client[MONGODB_DB], body)
    from pymongo.write_concern import WriteConcern
    from pymongo.read_concern import ReadConcern
    store = mongo_client[MONGODB_DB].get_collection(
        "game_history", write_concern=WriteConcern(w="majority", wtimeout=4000),
        read_concern=ReadConcern("majority"))
    if not _history_configured:
        store.create_index([("members", 1), ("updated", -1)])
        store.create_index([("members", 1), ("created", 1)])
        _history_configured = True
    op = body.get("op")
    gid = body.get("id")
    if op in ("get", "put", "exists"):
        if not isinstance(gid, str) or not 1 <= len(gid) <= 64:
            raise HTTPException(400, "Invalid game")
        if op == "exists":
            marker = store.find_one({"_id": gid}, {"deleted": 1})
            return {"exists": bool(marker), "readable": bool(marker and not marker.get("deleted"))}
        if op == "get":
            doc = store.find_one({"_id": gid}, {"game": 1})
            return {"game": doc.get("game") if doc else None}
        row = body.get("game")
        if not isinstance(row, dict) or row.get("id") != gid or row.get("status") not in _HISTORY_FINAL:
            raise HTTPException(400, "Expected finished game")
        members, summary = _history_summary(row)
        version = int(row["version"])
        stamp = int(row["updatedAt"])
        chat = int(row.get("chatVersion") or 0)
        doc = {"_id": gid, "members": members, "version": version, "updated": stamp,
               "created": int(row["createdAt"]), "chat": chat, "summary": summary, "game": row}
        # A delayed retry must never replace a newer revision or a deletion marker.
        result = store.replace_one({"_id": gid, "deleted": {"$ne": True},
                                    "members": members, "created": doc["created"],
                                    "version": {"$lte": version}, "chat": {"$lte": chat},
                                    "updated": {"$lte": stamp}}, doc, upsert=True)
        if not result.acknowledged or store.find_one({"_id": gid}) != doc:
            raise HTTPException(409, "Retry with current game")
        return {"verified": True, "id": gid, "version": version, "chat": chat}

    uid = body.get("uid")
    if type(uid) is not int or uid <= 0:
        raise HTTPException(400, "Missing user")
    if op == "pair":
        opponent = body.get("opponent")
        if type(opponent) is not int or opponent == uid or not opponent:
            raise HTTPException(400, "Invalid opponent")
        fields = ("id", "whiteId", "blackId", "status", "winner", "updatedAt", "gameType")
        rows = store.find({"members": uid, "summary.gameType": {"$ne": "fourplayer"},
                           "$or": [{"summary.whiteId": a, "summary.blackId": b}
                                   for a, b in ((uid, opponent), (opponent, uid))]},
                          {"summary." + k: 1 for k in fields})
        return {"rows": [doc["summary"] for doc in rows]}
    if op == "list":
        n = min(100, max(1, int(body.get("limit", 50))))
        rows = store.find({"members": uid}, {"summary": 1}).sort("updated", -1).limit(n)
        first = store.find_one({"members": uid}, {"created": 1}, sort=[("created", 1)])
        return {"rows": [d["summary"] for d in rows], "first": first["created"] if first else 0}
    # A separate short-lived approval is bound to the user and a fixed cutoff.
    approvals = mongo_client[MONGODB_DB]["game_history_approvals"]
    if op == "preview":
        cutoff = int(time.time()) - 1
        token = secrets.token_hex(8)
        approvals.create_index("expires", expireAfterSeconds=0)
        approvals.replace_one({"_id": uid}, {"_id": uid, "token": token, "cutoff": cutoff,
                              "expires": datetime.fromtimestamp(cutoff + 300, timezone.utc)}, upsert=True)
        count = store.count_documents({"members": uid, "updated": {"$lte": cutoff}})
        count += store.count_documents({"cleanupFor": uid, "deleted": True})
        return {"count": count, "token": token, "cutoff": cutoff}
    token = body.get("token")
    if not isinstance(token, str) or len(token) != 16:
        raise HTTPException(403, "Approval required")
    auth = {"_id": uid, "token": token, "expires": {"$gt": datetime.now(timezone.utc)}}
    if op == "confirm":
        grant = approvals.find_one_and_delete(auth)
        if not grant:
            raise HTTPException(403, "Expired or used")
        ticket = secrets.token_hex(16)
        approvals.insert_one({"_id": ticket, "uid": uid, "token": token, "cutoff": grant["cutoff"],
                              "expires": grant["expires"]})
        return {"ticket": ticket, "cutoff": grant["cutoff"]}
    ticket = body.get("ticket")
    if op in ("erase", "cleaned") and isinstance(ticket, str):
        grant = approvals.find_one({**auth, "_id": ticket, "uid": uid})
        if not grant:
            raise HTTPException(403, "Expired")
        match = {"members": uid, "updated": {"$lte": grant["cutoff"]}}
        ids = body.get("ids", [])
        if not isinstance(ids, list) or len(ids) > 20 or any(type(i) is not str for i in ids):
            raise HTTPException(400, "Bad batch")
        if op == "cleaned":
            store.update_many({"_id": {"$in": ids}, "cleanupFor": uid, "deleted": True},
                              {"$unset": {"cleanupFor": ""}})
            return {"cleaned": True}
        if not ids:
            ids = [d["_id"] for d in store.find({"cleanupFor": uid, "deleted": True}, {"_id": 1}).limit(20)]
        if not ids:
            ids = [d["_id"] for d in store.find(match, {"_id": 1}).limit(20)]
        # A failed request must leave a retry path for chat cleanup. After the
        # SQLite acknowledgement only the game ID remains to block stale uploads.
        for key in ids:
            if store.find_one({"_id": key, "deleted": True}, {"_id": 1}):
                continue
            store.replace_one({**match, "_id": key}, {"_id": key, "deleted": True, "cleanupFor": uid}, upsert=True)
        return {"ids": ids}
    raise HTTPException(400, "Unknown action")


@app.post("/internal/history", include_in_schema=False)
async def game_history(request: Request):
    auth = request.headers.get("authorization", "").encode()
    if len(_HISTORY_KEY) < 32 or not hmac.compare_digest(auth, ("Bearer " + _HISTORY_KEY).encode()):
        raise HTTPException(403, "Forbidden")
    async with _history_slots:
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 2_500_000:
                raise HTTPException(413, "Game too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            if type(body) is not dict:
                raise ValueError()
            await ensure_archive_connection()
            result = await asyncio.to_thread(_history_sync, body)
            return {"ok": True, **result}
        except HTTPException:
            raise
        except (TypeError, ValueError, KeyError):
            raise HTTPException(400, "Invalid game data") from None
        except Exception:
            raise HTTPException(503, "History temporarily unavailable") from None


def _mongo_fetch_many_sync(keys: List[str]) -> Dict[str, Dict[str, Any]]:
    if not mongo_ready or mongo_fen_col is None or not keys:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    cursor = mongo_fen_col.find({"_id": {"$in": keys}})
    for doc in cursor:
        k = doc.get("_id")
        if k:
            out[str(k)] = {
                "whiteCp": doc.get("whiteCp", 0),
                "whiteMate": doc.get("whiteMate"),
                "bestMove": doc.get("bestMove", ""),
                "pv": doc.get("pv", ""),
                "secondMove": doc.get("secondMove"),
                "secondCp": doc.get("secondCp"),
                "secondMate": doc.get("secondMate"),
                "depth": doc.get("depth", 0),
                "hasMultiPv": bool(doc.get("hasMultiPv", False)),
            }
    return out


def _mongo_upsert_many_sync(items: List[Tuple[str, Dict[str, Any]]]) -> int:
    if not mongo_ready or mongo_fen_col is None or UpdateOne is None or not items:
        return 0
    now_dt = datetime.now(timezone.utc)
    ops = []
    for key, ev in items:
        # A late D19 checkpoint from this or another service must never
        # replace a D21 evaluation. Compare atomically on the MongoDB server.
        fields = {name: ev.get(name) for name in (
            "whiteCp", "whiteMate", "bestMove", "pv", "secondMove", "secondCp", "secondMate", "depth", "hasMultiPv"
        )}
        fields["updatedAt"] = now_dt
        deeper = {"$gt": [{"$ifNull": ["$depth", 0]}, fields["depth"]]}
        update = {k: {"$cond": [deeper, "$" + k, {"$literal": value}]} for k, value in fields.items()}
        ops.append(UpdateOne({"_id": key}, [{"$set": update}], upsert=True))
    if not ops:
        return 0
    mongo_fen_col.bulk_write(ops, ordered=False)
    return len(ops)


async def mongo_prefetch_boards(boards: List[chess.Board], min_depth=REVIEW_DEPTH) -> int:
    if not mongo_ready or not boards:
        return 0
    keys_set: Set[str] = set()
    for bd in boards:
        if can_use_position_cache(bd):
            k = board_epd_key(bd)
            entry = fen_cache.get(k)
            if not entry or entry.get("depth", 0) < min_depth or not entry.get("hasMultiPv"):
                keys_set.add(k)
    if not keys_set:
        return 0
    try:
        docs = await asyncio.wait_for(asyncio.to_thread(_mongo_fetch_many_sync, list(keys_set)), timeout=2.2)
    except Exception:
        return 0
    loaded = 0
    for k, entry in docs.items():
        prev = fen_cache.get(k)
        if prev is not None and (prev.get("depth", 0) >= entry.get("depth", 0)
                                 or (prev.get("hasMultiPv") and not entry.get("hasMultiPv"))):
            continue
        fen_cache[k] = entry
        fen_cache.move_to_end(k)
        loaded += 1
    while len(fen_cache) > FEN_CACHE_MAX:
        fen_cache.popitem(last=False)
    if loaded:
        STATS["mongoHits"] += loaded
    return loaded


async def mongo_fetch_one(board: chess.Board, min_depth: int, need_second: bool) -> Optional[Dict[str, Any]]:
    if not mongo_ready or not can_use_position_cache(board):
        return None
    key = board_epd_key(board)
    try:
        docs = await asyncio.wait_for(asyncio.to_thread(_mongo_fetch_many_sync, [key]), timeout=1.2)
    except Exception:
        return None
    entry = docs.get(key)
    if not entry:
        return None
    if not legal_pv_head(board, entry.get("bestMove", "")):
        return None
    cache_put(board, entry, bool(entry.get("hasMultiPv")))
    if entry.get("depth", 0) < min_depth:
        return None
    if need_second and not entry.get("hasMultiPv", False) and board.legal_moves.count() > 1:
        return None
    STATS["mongoHits"] += 1
    out = dict(entry)
    out["source"] = "cache"
    return out


async def mongo_save_entries_bg(items: List[Tuple[str, Dict[str, Any]]]) -> None:
    if not mongo_ready or not items:
        return
    try:
        written = await asyncio.wait_for(asyncio.to_thread(_mongo_upsert_many_sync, items), timeout=4.0)
        STATS["mongoWrites"] += written
    except Exception:
        pass


async def ensure_engine() -> chess.engine.UciProtocol:
    global engine_transport, engine_instance, engine_name
    if engine_instance is not None:
        try:
            await asyncio.wait_for(engine_instance.ping(), timeout=2.5)
            return engine_instance
        except Exception:
            try:
                await engine_instance.quit()
            except Exception:
                pass
            engine_instance = None
            engine_transport = None

    if not os.path.exists(STOCKFISH_PATH):
        raise RuntimeError(f"Stockfish binary not found at {STOCKFISH_PATH}")

    engine_transport, engine_instance = await chess.engine.popen_uci(STOCKFISH_PATH)
    engine_name = engine_instance.id.get("name", "Stockfish")
    opts: Dict[str, Any] = {}
    if "Threads" in engine_instance.options:
        opts["Threads"] = ENGINE_THREADS
    if "Hash" in engine_instance.options:
        opts["Hash"] = ENGINE_HASH_MB
    if opts:
        await engine_instance.configure(opts)
    return engine_instance


def engine_ready():
    return engine_instance is not None and not engine_instance.returncode.done()


async def pool_database():
    await ensure_archive_connection()
    return mongo_client[MONGODB_DB] if mongo_ready else None


@app.on_event("startup")
async def on_startup():
    global http_client
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(1.6, connect=0.9),
        headers={"User-Agent": "WChess-Engine-API/2.1"},
    )
    async with engine_lock:
        try:
            await ensure_engine()
        except Exception as exc:
            print(f"[startup] engine init warning: {exc}")
    if MONGODB_URI and pool.url:
        pool.task = asyncio.create_task(pool.monitor(pool_database, engine_ready))
    elif MONGODB_URI:
        asyncio.create_task(ensure_archive_connection())


@app.on_event("shutdown")
async def on_shutdown():
    global engine_instance, http_client, mongo_client, mongo_fen_col, mongo_ready
    if pool.task:
        pool.task.cancel()
        await asyncio.gather(pool.task, return_exceptions=True)
        pool.task = None
    if engine_instance is not None:
        try:
            await engine_instance.quit()
        except Exception:
            pass
        engine_instance = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None
    if mongo_client is not None:
        try:
            mongo_client.close()
        except Exception:
            pass
        mongo_client = None
        mongo_fen_col = None
        mongo_ready = False


# ---------------------------------------------------------------------------
# Chess Notation, Terminal Checks, Opening Book & Evaluation Math
# ---------------------------------------------------------------------------

def opening_label(name, sans):
    # Some ECO labels quote the source move order. Keep the variation name
    # but omit that notation when this game reached it by transposition.
    match = re.search(r"[:,] +(\d+)(\.{1,3})\s*", name)
    if match:
        start = 2 * (int(match[1]) - 1) + int(match[2] == "...")
        quoted = re.sub(r"\d+\.+", "", name[match.end():]).split()
        if quoted and sans[start:start + len(quoted)] != quoted:
            return name[:match.start()]
    return name


def detect_opening(moves: List[str]) -> Tuple[str, int]:
    """Identify transpositions, but never award book credit across an unknown move or loop."""
    board = chess.Board()
    name, book_plies = "", 0
    sans = []
    for ply, uci in enumerate(moves[:MAX_BOOK_PLY], 1):
        sans.append(board.san_and_push(board.parse_uci(uci)))
        if board.is_repetition(2):
            break
        key = board.epd()
        hit = BOOK_POSITIONS.get(key)
        if hit and hit[0] == ply:
            if hit[1]:
                name = opening_label(hit[1], sans)
        elif ply > EARLY_PLIES or COMMON_OPENINGS.get(key) != ply:
            continue
        # Frequent continuations can extend the line, never invent a name.
        if book_plies == ply - 1:
            book_plies = ply
    return name, book_plies


def uci_to_san(board: chess.Board, uci: str) -> str:
    if not uci:
        return ""
    try:
        mv = chess.Move.from_uci(uci.strip())
        if mv in board.legal_moves:
            return board.san(mv)
    except Exception:
        pass
    return uci


def pv_uci_to_san(board: chess.Board, pv_uci: str, max_moves: int = 8) -> str:
    """Convert space-separated UCI PV into clean SAN moves for UI display."""
    if not pv_uci:
        return ""
    sim = board.copy(stack=False)
    sans: List[str] = []
    for tok in pv_uci.split()[:max_moves]:
        try:
            mv = chess.Move.from_uci(tok)
            if mv not in sim.legal_moves:
                break
            sans.append(sim.san(mv))
            sim.push(mv)
        except Exception:
            break
    return " ".join(sans)


def win_prob_white(cp: Optional[int], mate: Optional[int]) -> float:
    if mate is not None:
        if mate > 0:
            return 100.0
        if mate < 0:
            return 0.0
        return 100.0 if (cp or 0) >= 0 else 0.0
    clamped = max(-1500, min(1500, cp or 0))
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * clamped)) - 1.0)


def format_eval_text(cp: Optional[int], mate: Optional[int]) -> str:
    if mate is not None:
        if mate == 0:
            return "#"
        return f"{'+' if mate > 0 else '-'}M{abs(mate)}"
    val = (cp or 0) / 100.0
    return f"{'+' if val > 0 else ''}{val:.1f}"


def board_material(board: chess.Board) -> Tuple[int, int]:
    w = 0
    b = 0
    for ptype in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        v = PIECE_VAL[ptype]
        w += len(board.pieces(ptype, chess.WHITE)) * v
        b += len(board.pieces(ptype, chess.BLACK)) * v
    return w, b


def piece_count(board: chess.Board) -> int:
    return bin(board.occupied).count("1")


def check_terminal_board(board: chess.Board, depth: int = 0) -> Optional[Dict[str, Any]]:
    """Fast terminal check before Cloud / Syzygy / Stockfish (includes 3-fold & 50-move)."""
    if board.is_checkmate():
        w_won = board.turn == chess.BLACK
        return {
            "whiteCp": 9999 if w_won else -9999,
            "whiteMate": 0,
            "bestMove": "",
            "pv": "",
            "secondCp": None,
            "secondMate": None,
            "depth": depth,
            "source": "terminal",
        }
    if (
        board.is_stalemate()
        or board.is_insufficient_material()
        or board.is_fifty_moves()
        or (bool(board.move_stack) and board.is_repetition(3))
    ):
        return {
            "whiteCp": 0,
            "whiteMate": None,
            "bestMove": "",
            "pv": "",
            "secondCp": None,
            "secondMate": None,
            "depth": depth,
            "source": "terminal",
        }
    return None


def see_capture_gain(board: chess.Board, sq: chess.Square, attacker_color: chess.Color) -> int:
    """
    Static Exchange Evaluation (SEE) on `sq` if `attacker_color` initiates a capture.
    Returns net material points gained by `attacker_color` (>= 0).
    """
    target = board.piece_at(sq)
    if target is None or target.color == attacker_color:
        return 0

    sim = board.copy(stack=False)
    sim.turn = attacker_color
    gains: List[int] = []
    cur_victim_val = PIECE_VAL.get(target.piece_type, 0)

    while True:
        attackers = sim.attackers(sim.turn, sq)
        if not attackers:
            break

        chosen_move = None
        chosen_val = 999
        for from_sq in attackers:
            p = sim.piece_at(from_sq)
            if p is None:
                continue
            pv = PIECE_VAL.get(p.piece_type, 0)
            if pv >= chosen_val:
                continue
            promo = None
            if p.piece_type == chess.PAWN and chess.square_rank(sq) in (0, 7):
                promo = chess.QUEEN
            mv = chess.Move(from_sq, sq, promotion=promo)
            if sim.is_legal(mv):
                chosen_move = mv
                chosen_val = pv

        if chosen_move is None:
            break

        gains.append(cur_victim_val)
        cur_victim_val = chosen_val
        sim.push(chosen_move)

        if len(gains) >= 12:
            break

    if not gains:
        return 0

    for i in range(len(gains) - 2, -1, -1):
        gains[i] = max(0, gains[i] - gains[i + 1])

    return max(0, gains[0])


def find_best_enemy_capture(board_after: chess.Board, sac_sq: chess.Square) -> Optional[chess.Move]:
    """Find enemy's least-valuable legal capture on `sac_sq` to test sacrifice acceptance."""
    best_mv = None
    best_val = 999
    for mv in board_after.legal_moves:
        if mv.to_square != sac_sq:
            continue
        p = board_after.piece_at(mv.from_square)
        if p is None:
            continue
        if mv.promotion is not None and mv.promotion != chess.QUEEN:
            continue
        pv = PIECE_VAL.get(p.piece_type, 0)
        if pv < best_val:
            best_val = pv
            best_mv = mv
    return best_mv


def compute_lichess_accuracy(
    win_probs_white: List[float],
    move_accs: List[Tuple[int, str, float]],
    color: str,
) -> float:
    """
    Lichess-style accuracy with zero loss for forced and engine-best moves:
    Average of Volatility-Weighted Mean + Harmonic Mean of per-move accuracies.
    """
    side_entries = [(ply, acc) for ply, mover, acc in move_accs if mover == color]
    if not side_entries:
        return 0.0

    total_pos = len(win_probs_white)
    win_size = max(2, min(8, (total_pos - 1) // 10))

    weighted_sum = 0.0
    weight_total = 0.0
    harm_denom = 0.0

    for ply, acc in side_entries:
        end = max(win_size, ply + 1)
        start = end - win_size
        window = win_probs_white[start:end]
        if len(window) >= 2:
            mean_w = sum(window) / len(window)
            var = sum((x - mean_w) ** 2 for x in window) / len(window)
            stdev = math.sqrt(var)
        else:
            stdev = 0.5
        weight = max(0.5, min(12.0, stdev))
        weighted_sum += acc * weight
        weight_total += weight
        harm_denom += 1.0 / max(0.01, acc)

    vol_mean = weighted_sum / weight_total if weight_total > 0 else 0.0
    harm_mean = len(side_entries) / harm_denom if harm_denom > 0 else 0.0
    final_acc = 0.5 * (vol_mean + harm_mean)
    return round(max(0.0, min(100.0, final_acc)), 1)


def compute_game_complexity(
    win_probs_white: List[float],
    second_gaps: List[float],
    total_plies: int,
) -> float:
    """Estimate position sharpness / complexity in [0.0, 1.0] for realistic Game Rating."""
    if total_plies <= 2 or len(win_probs_white) < 3:
        return 0.35
    swings = [abs(win_probs_white[i + 1] - win_probs_white[i]) for i in range(len(win_probs_white) - 1)]
    avg_swing = sum(swings) / len(swings)
    sharp_moves = sum(1 for g in second_gaps if g >= 10.0)
    sharp_ratio = sharp_moves / max(1, len(second_gaps))
    len_factor = min(1.0, total_plies / 40.0)
    raw = 0.45 * min(1.0, avg_swing / 12.0) + 0.35 * min(1.0, sharp_ratio * 2.2) + 0.20 * len_factor
    return round(max(0.15, min(1.0, raw)), 3)


def estimate_game_elo(
    acc: float,
    complexity: float,
    total_plies: int,
    player_rating: Optional[int],
    opponent_rating: Optional[int],
) -> int:
    """Elo-anchored + complexity-adjusted Game Rating (with graceful fallback when ratings omitted)."""
    raw_elo = 450.0 + 2350.0 * ((max(0.0, min(100.0, acc)) / 100.0) ** 1.85)

    # Complexity adjustment: high sharpness rewards accuracy; trivial short games deflate over-high ratings
    comp_adj = (complexity - 0.50) * 180.0
    if total_plies < 24 and acc > 82.0:
        comp_adj -= (24 - total_plies) * 4.5

    if player_rating and opponent_rating and player_rating >= 300 and opponent_rating >= 300:
        avg_elo = max(400.0, min(3000.0, 0.5 * (player_rating + opponent_rating)))
        anchored = avg_elo + (acc - 75.0) * 18.0 + comp_adj
        anchored = max(avg_elo - 450.0, min(avg_elo + 550.0, anchored))
        blended = 0.55 * anchored + 0.45 * (raw_elo + comp_adj * 0.5)
        return max(400, min(3000, round(blended)))

    return max(400, min(3000, round(raw_elo + comp_adj * 0.65)))


# ---------------------------------------------------------------------------
# 7-Piece Syzygy Tablebase + Lichess Cloud Eval + Stockfish 19 Helpers
# ---------------------------------------------------------------------------

def parse_syzygy_response(board: chess.Board, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Parse tablebase.lichess.ovh/standard JSON into White-perspective eval dict.
    Top-level `category`/`dtm` is from side-to-move's perspective;
    each entry in `moves` has `category`/`dtm` from OPPONENT's perspective after that move.
    """
    moves = data.get("moves") or []
    cat = str(data.get("category") or "").lower()
    if not moves or not cat:
        return None

    is_white_turn = board.turn == chess.WHITE

    def stm_to_white(stm_cp: int, stm_mate: Optional[int]) -> Tuple[int, Optional[int]]:
        if is_white_turn:
            return stm_cp, stm_mate
        return -stm_cp, (-stm_mate if stm_mate is not None else None)

    def cat_to_stm_score(category_str: str, dtm_val: Any) -> Tuple[int, Optional[int]]:
        c = category_str.lower()
        if dtm_val is not None:
            try:
                dtm_plies = int(dtm_val)
                if dtm_plies != 0:
                    m_moves = max(1, math.ceil(abs(dtm_plies) / 2))
                    if dtm_plies > 0:
                        return 9999, m_moves
                    return -9999, -m_moves
            except Exception:
                pass
        if c in ("win", "maybe-win"):
            return 1200, None
        if c in ("loss", "maybe-loss"):
            return -1200, None
        # draw, cursed-win, blessed-loss -> theoretical 50-move draw
        return 0, None

    stm_cp, stm_mate = cat_to_stm_score(cat, data.get("dtm"))
    w_cp, w_mate = stm_to_white(stm_cp, stm_mate)

    best_uci = str(moves[0].get("uci") or "").strip()
    if not best_uci:
        return None

    sec_w_cp: Optional[int] = None
    sec_w_mate: Optional[int] = None
    if len(moves) > 1:
        m2 = moves[1]
        m2_cat = str(m2.get("category") or "").lower()
        m2_dtm = m2.get("dtm")
        # Invert opponent's category/dtm back to side-to-move perspective
        opp_cp, opp_mate = cat_to_stm_score(m2_cat, m2_dtm)
        stm_sec_cp = -opp_cp
        stm_sec_mate = -opp_mate if opp_mate is not None else None
        sec_w_cp, sec_w_mate = stm_to_white(stm_sec_cp, stm_sec_mate)

    return {
        "whiteCp": w_cp,
        "whiteMate": w_mate,
        "bestMove": best_uci,
        "pv": best_uci,
        "secondCp": sec_w_cp,
        "secondMate": sec_w_mate,
        "depth": 99,
        "source": "syzygy",
    }


async def fetch_syzygy_tablebase(board: chess.Board) -> Optional[Dict[str, Any]]:
    if not USE_SYZYGY or http_client is None:
        return None
    if piece_count(board) > 7 or board.castling_rights:
        return None
    try:
        resp = await http_client.get(
            "https://tablebase.lichess.ovh/standard",
            params={"fen": board.fen()},
            timeout=1.2,
        )
        if resp.status_code != 200:
            return None
        parsed = parse_syzygy_response(board, resp.json())
        if parsed is not None:
            STATS["syzygyHits"] += 1
            cache_put(board, parsed, has_multi_pv=True)
        return parsed
    except Exception:
        return None


def legal_pv_head(board: chess.Board, uci: str) -> bool:
    try:
        return chess.Move.from_uci(uci) in board.legal_moves
    except (TypeError, ValueError):
        return False


async def fetch_lichess_cloud(board: chess.Board, multi_pv: int = 2) -> Optional[Dict[str, Any]]:
    if not USE_LICHESS_CLOUD or http_client is None:
        return None
    if not can_use_position_cache(board):
        return None
    try:
        resp = await http_client.get(
            "https://lichess.org/api/cloud-eval",
            params={"fen": board.fen(), "multiPv": multi_pv},
            timeout=1.3,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        pvs = data.get("pvs") or []
        if not pvs:
            return None

        def parse_pv_item(item: Dict[str, Any]) -> Dict[str, Any]:
            moves_str = str(item.get("moves") or "").strip()
            first = moves_str.split(" ")[0] if moves_str else ""
            if "mate" in item and item["mate"] is not None:
                m = int(item["mate"])
                return {
                    "whiteCp": 9999 if m > 0 else -9999,
                    "whiteMate": m,
                    "bestMove": first,
                    "pv": moves_str,
                }
            cp = int(item.get("cp", 0))
            return {
                "whiteCp": cp,
                "whiteMate": None,
                "bestMove": first,
                "pv": moves_str,
            }

        top = parse_pv_item(pvs[0])
        second = parse_pv_item(pvs[1]) if len(pvs) > 1 else None
        # Reject incomplete or stale cloud lines before caching them.
        if not legal_pv_head(board, top["bestMove"]) or int(data.get("depth") or 0) < 10:
            return None
        if second and (not legal_pv_head(board, second["bestMove"]) or
                       second["bestMove"] == top["bestMove"]):
            second = None
        if multi_pv > 1 and not second and board.legal_moves.count() > 1:
            return None
        STATS["cloudHits"] += 1
        result = {
            "whiteCp": top["whiteCp"],
            "whiteMate": top["whiteMate"],
            "bestMove": top["bestMove"],
            "pv": top["pv"],
            "secondMove": second["bestMove"] if second else None,
            "secondCp": second["whiteCp"] if second else None,
            "secondMate": second["whiteMate"] if second else None,
            "depth": int(data.get("depth", 30)),
            "source": "cloud",
        }
        cache_put(board, result, has_multi_pv=(multi_pv >= 2 and (second is not None or board.legal_moves.count() <= 1)))
        return result
    except Exception:
        return None


async def eval_with_stockfish(
    board: chess.Board,
    depth: int = REVIEW_DEPTH,
    multi_pv: int = 2,
    time_cap: Optional[float] = None,
    use_cache: bool = True,
    priority: int = 2,
) -> Dict[str, Any]:
    term = check_terminal_board(board, depth=depth)
    if term is not None:
        return term

    if use_cache:
        cached = cache_get(board, min_depth=depth, need_second=(multi_pv >= 2))
        if cached is not None:
            return cached

    legal_cnt = board.legal_moves.count()
    actual_mpv = min(multi_pv, max(1, legal_cnt))

    limit = chess.engine.Limit(depth=depth, time=time_cap)
    while True:
        async with engine_lock.acquire(priority=priority):
            # Another review may have warmed the cache while this one queued.
            if use_cache and time_cap is None:
                cached = cache_get(board, min_depth=depth, need_second=(multi_pv >= 2))
                if cached is not None:
                    return cached
            eng = await ensure_engine()
            if time_cap is not None:
                infos = await eng.analyse(board, limit, multipv=actual_mpv)
                break
            # Yield even mid-position to a live bot move. Retry the interrupted
            # position at full depth without publishing a partial evaluation.
            if any(p == 0 and not f.done() for p, _, f in engine_lock._waiters):
                continue
            search = asyncio.create_task(eng.analyse(board, limit, multipv=actual_mpv))
            engine_lock.background_search = search
            try:
                await asyncio.wait({search})
                if search.cancelled():
                    continue
                infos = search.result()
                break
            finally:
                engine_lock.background_search = None
                if not search.done():
                    search.cancel()

    if isinstance(infos, dict):
        infos = [infos]

    def extract_info(info: Dict[str, Any]) -> Dict[str, Any]:
        score = info.get("score")
        white_cp = 0
        white_mate = None
        if score is not None:
            pov = score.white()
            if pov.is_mate():
                m = pov.mate()
                white_mate = m
                white_cp = 9999 if (m is not None and m > 0) else -9999
            else:
                white_cp = pov.score(mate_score=9999) or 0
        pv_moves = [m.uci() for m in (info.get("pv") or [])]
        return {
            "whiteCp": int(white_cp),
            "whiteMate": white_mate,
            "bestMove": pv_moves[0] if pv_moves else "",
            "pv": " ".join(pv_moves[:10]),
            "depth": int(info.get("depth", 0)),
        }

    if not infos or not infos[0].get("pv") or infos[0].get("score") is None:
        raise RuntimeError("Stockfish returned no evaluation")
    top = extract_info(infos[0])
    if time_cap is None and top["depth"] < depth and top["whiteMate"] is None:
        raise RuntimeError("Stockfish search ended before target depth")
    second = extract_info(infos[1]) if len(infos) > 1 else None
    STATS["engineEvals"] += 1

    result = {
        "whiteCp": top["whiteCp"],
        "whiteMate": top["whiteMate"],
        "bestMove": top["bestMove"],
        "pv": top["pv"],
        "secondMove": second["bestMove"] if second else None,
        "secondCp": second["whiteCp"] if second else None,
        "secondMate": second["whiteMate"] if second else None,
        "depth": top["depth"],
        "source": "stockfish",
    }
    cache_put(board, result, has_multi_pv=(multi_pv >= 2 and (second is not None or legal_cnt <= 1)))
    return result


# ---------------------------------------------------------------------------
# Shared review grading and sacrifice verification
# ---------------------------------------------------------------------------

class MoveGrade(NamedTuple):
    label: str
    loss: float
    gap: Optional[float]
    acceptance: Optional[chess.Move] = None


def capture_value(board: chess.Board, move: chess.Move) -> int:
    if board.is_en_passant(move):
        return 1
    return PIECE_VAL.get(board.piece_type_at(move.to_square), 0)


def sacrifice_reply(board: chess.Board, played: chess.Board, move: chess.Move,
                    after: Dict[str, Any], captured: int, only_win: bool) -> Optional[chess.Move]:
    """Find a concrete legal acceptance. A checking pawn must force a real concession."""
    if move.promotion:
        return None
    value = PIECE_VAL[board.piece_type_at(move.from_square)]
    if captured >= value and captured >= 3:
        return None
    enemy = played.turn
    best = after.get("bestMove", "")
    reply = chess.Move.from_uci(best) if legal_pv_head(played, best) else None

    # A pawn check is exceptional only when acceptance is forced or declining
    # allows mate, and the second-best move would forfeit the win.
    if (value == 1 and not captured and only_win and played.is_check() and reply
            and reply.to_square == move.to_square and played.is_capture(reply)
            and see_capture_gain(played, move.to_square, enemy) == 1):
        decline_mate = (after.get("secondMate") or 0) * (1 if board.turn else -1)
        if played.legal_moves.count() == 1 or decline_mate > 0:
            return reply

    # Test the moved piece first, then pieces newly exposed by the move.
    targets = [move.to_square] if 3 <= value <= 9 else []
    for kind in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
        targets.extend(sq for sq in played.pieces(kind, board.turn) if sq != move.to_square)
    for sq in targets:
        gain = see_capture_gain(played, sq, enemy)
        if gain - captured < 2:
            continue
        if sq != move.to_square and gain <= see_capture_gain(board, sq, enemy):
            continue
        if reply and reply.to_square == sq:
            return reply
        return find_best_enemy_capture(played, sq)
    return None


def hangs_material(played: chess.Board, after: Dict[str, Any], captured: int) -> bool:
    """Does the opponent's best reply actually win at least a minor piece?"""
    uci = after.get("bestMove", "")
    if not legal_pv_head(played, uci):
        return False
    reply = chess.Move.from_uci(uci)
    gain = capture_value(played, reply) - captured
    if gain < 3:
        return False
    sim = played.copy(stack=False)
    sim.push(reply)
    return gain - see_capture_gain(sim, reply.to_square, sim.turn) >= 3


def grade_move(ply: int, boards: List[chess.Board], parsed_moves: List[chess.Move],
               evals: List[Dict[str, Any]], opening_name: str, opening_plies: int,
               ply_offset: int = 0, rejected_brilliant: bool = False) -> MoveGrade:
    """Use the same evidence for preview, D21 selection, verification and final grading."""
    if ply <= 0 or ply >= len(evals):
        return MoveGrade("", 0, None)
    i = ply - 1
    board, played = boards[i], boards[ply]
    move = parsed_moves[i]
    before, after = evals[i], evals[ply]
    sign = 1 if board.turn else -1

    def chance(cp, mate):
        wp = win_prob_white(cp, mate)
        return wp if board.turn else 100 - wp

    start = chance(before["whiteCp"], before["whiteMate"])
    end = chance(after["whiteCp"], after["whiteMate"])
    gap = None
    if before.get("secondCp") is not None or before.get("secondMate") is not None:
        gap = max(0.0, start - chance(before.get("secondCp"), before.get("secondMate")))

    # Equal root scores are genuine ties. Probability saturation or a deeper
    # child score alone cannot make a different move the engine's first choice.
    top = move.uci() == before.get("bestMove")
    tied = (move.uci() == before.get("secondMove") and
            before["whiteCp"] == before.get("secondCp") and
            before["whiteMate"] == before.get("secondMate"))
    forced = board.legal_moves.count() == 1
    mate = played.is_checkmate()
    loss = 0.0 if top or tied or forced or mate else max(0.0, start - end)
    drop = round(loss, 2)

    def grade(label, acceptance=None):
        return MoveGrade(label, loss, gap, acceptance)

    if mate or forced:
        return grade("best")
    captured = capture_value(board, move)
    if opening_name and ply <= opening_plies:
        if drop < 5:
            return grade("book")
        # A documented early gambit can trade a pawn for play. Keep the
        # measured loss and the engine line, even when the label is Book.
        if (ply <= EARLY_PLIES and end >= 40 and start < 70 and drop < 15
                and before.get("whiteMate") is None and after.get("whiteMate") is None
                and not hangs_material(played, after, captured)):
            if drop < MISTAKE_LOSS:
                return grade("book")
            hit = BOOK_POSITIONS.get(played.epd())
            reply = after.get("bestMove", "")
            if (hit and hit[0] == ply and "gambit" in hit[1].casefold()
                    and board.piece_type_at(move.from_square) == chess.PAWN
                    and legal_pv_head(played, reply)
                    and capture_value(played, chess.Move.from_uci(reply)) == 1):
                return grade("book")

    only_win = top and gap is not None and end >= 65 and start - gap <= 55 and gap >= 10
    if (not rejected_brilliant and ply + ply_offset > 4 and end >= 50 and drop <= 2
            and (gap is None or gap >= 3.5) and (start < 88 or only_win)):
        white, black = board_material(board)
        if (white - black) * sign < 5 or only_win:
            acceptance = sacrifice_reply(board, played, move, after, captured, only_win)
            if acceptance:
                return grade("brilliant", acceptance)

    if top and ply + ply_offset > 6 and end >= 45 and gap is not None and gap >= GREAT_GAP:
        # A large MultiPV gap also occurs when simply taking back a piece,
        # capturing the checker, or collecting free material.
        recapture = (i > 0 and parsed_moves[i - 1].to_square == move.to_square
                     and boards[i - 1].is_capture(parsed_moves[i - 1]))
        routine = captured and (recapture or board.is_check() or
                                captured > see_capture_gain(played, move.to_square, played.turn))
        if not routine and start - gap < 70:
            return grade("great")
    if top or tied:
        return grade("best")

    # Loss is measured in percentage points from the mover's perspective.
    # Losing a win but retaining equality is a missed chance. Reserve a
    # blunder for a major swing or a concrete tactical collapse.
    allows_mate = ((after.get("whiteMate") or 0) * sign < 0 and
                   (before.get("whiteMate") or 0) * sign >= 0)
    if allows_mate and (start >= 15 or abs(after["whiteMate"]) <= 2):
        return grade("blunder")
    if start >= 70 and 35 <= end <= 55:
        return grade("miss")
    if drop >= BLUNDER_LOSS:
        return grade("blunder")
    if drop >= 5 and hangs_material(played, after, captured):
        return grade("blunder" if drop >= 15 else "mistake")
    if drop >= MISTAKE_LOSS:
        return grade("mistake")
    if drop >= 5:
        return grade("inaccuracy")
    return grade("good" if drop >= 2 else "excellent")


def classify_move(ply, boards, parsed_moves, evals, opening_name, opening_plies):
    return grade_move(ply, boards, parsed_moves, evals, opening_name, opening_plies).label


def is_critical_move(grade: str, before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """Select turning points once, using the first pass for both colors."""
    if grade in ("mistake", "blunder", "miss", "great", "brilliant"):
        return True
    # A mate appearing, disappearing or switching sides matters even when the
    # win probability is already saturated. Ignore the usual mate countdown.
    def mate_side(ev):
        if ev.get("whiteMate") is None:
            return 0
        return 1 if ev["whiteCp"] >= 0 else -1

    if mate_side(before) != mate_side(after):
        return True
    # Check close calls before deciding between Best and Great or between
    # Inaccuracy and Mistake. Never treat a missing second PV as a draw.
    start = win_prob_white(before["whiteCp"], before["whiteMate"])
    if grade == "best" and (before.get("secondCp") is not None or before.get("secondMate") is not None):
        gap = abs(start - win_prob_white(before.get("secondCp"), before.get("secondMate")))
        if GREAT_GAP - 2 <= gap < GREAT_GAP:
            return True
    # Recheck conflicting independent searches even if the played move was
    # first choice (and therefore assigned zero loss during initial grading).
    swing = abs(start - win_prob_white(after["whiteCp"], after["whiteMate"]))
    return swing >= 10 or (grade in ("inaccuracy", "book") and swing >= MISTAKE_LOSS - 1)


async def verify_brilliant_candidates(
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    evals: List[Dict[str, Any]],
    verify_depth: int = REVIEW_DEPTH,
    ply_offset: int = 0,
    full_search: bool = False,
) -> Set[int]:
    """Verify the sacrifice against the actual acceptance, even if the player declined it."""
    rejected: Set[int] = set()
    searches = 0
    for ply in range(1, len(parsed_moves) + 1):
        grade = grade_move(ply, boards, parsed_moves, evals, "", 0, ply_offset=ply_offset)
        reply = grade.acceptance
        if reply is None:
            continue
        played = boards[ply]
        if (ply < len(parsed_moves) and parsed_moves[ply] == reply
                and evals[ply + 1]["depth"] >= verify_depth):
            accepted = evals[ply + 1]
        else:
            sim = played.copy(stack=True)
            sim.push(reply)
            accepted = cache_get(sim, min_depth=verify_depth, need_second=False)
            if accepted is None:
                if searches >= 4:
                    rejected.add(ply)
                    continue
                searches += 1
                accepted = await eval_with_stockfish(
                    sim, depth=verify_depth, multi_pv=1,
                    time_cap=None if full_search or verify_depth >= REVIEW_DEPTH else 0.50,
                )
        wp = win_prob_white(evals[ply]["whiteCp"], evals[ply]["whiteMate"])
        verified = win_prob_white(accepted["whiteCp"], accepted["whiteMate"])
        if not boards[ply - 1].turn:
            wp, verified = 100 - wp, 100 - verified
        if verified < 50 or wp - verified > 6.5:
            rejected.add(ply)
    return rejected


# ---------------------------------------------------------------------------
# Final Report Builder
# ---------------------------------------------------------------------------

def sacrifice_coach(board: chess.Board, reply: chess.Move) -> str:
    piece = chess.piece_name(board.piece_type_at(reply.to_square))
    lead = f"Brilliant {piece} sacrifice!"
    replies = list(board.legal_moves)
    if len(replies) == 1:
        return f"{lead} {board.san(reply)} is forced."
    if len(replies) == 2:
        other = next(m for m in replies if m != reply)
        sim = board.copy(stack=False)
        sim.push(other)
        for move in sim.legal_moves:
            if sim.gives_check(move) and sim.san(move).endswith("#"):
                return f"{lead} If {board.san(other)}, then {sim.san(move)}."
    return f"{lead} The position holds even after {board.san(reply)}."


def build_final_report(
    game_id: str,
    start_fen: str,
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    san_moves: List[str],
    evals: List[Dict[str, Any]],
    depth: int,
    white_rating: Optional[int] = None,
    black_rating: Optional[int] = None,
    rejected_brilliant_plies: Optional[Set[int]] = None,
    ply_offset: int = 0,
) -> Dict[str, Any]:
    rejected_brilliants = rejected_brilliant_plies or set()
    uci_moves = [m.uci() for m in parsed_moves]
    opening, opening_plies = detect_opening(uci_moves) if start_fen == chess.STARTING_FEN else ("", 0)

    counts = {
        "w": {k: 0 for k in CLS_ORDER},
        "b": {k: 0 for k in CLS_ORDER},
    }
    win_probs_white = [win_prob_white(ev["whiteCp"], ev["whiteMate"]) for ev in evals]
    move_details: List[Dict[str, Any]] = []
    acc_entries: List[Tuple[int, str, float]] = []
    second_gaps: List[float] = []
    phase_entries = {"opening": [], "middlegame": [], "endgame": []}

    total_plies = len(parsed_moves)

    # Pre-convert PV UCI lines to clean SAN for UI display
    pv_san_list = [pv_uci_to_san(boards[idx], ev.get("pv", ""), max_moves=8) for idx, ev in enumerate(evals)]

    current_opening = ""
    for i in range(total_plies):
        ply = i + 1
        board_before = boards[i]
        board_after = boards[ply]
        mv = parsed_moves[i]
        mover_bool = board_before.turn
        mover = "w" if mover_bool == chess.WHITE else "b"
        uci = mv.uci()
        san = san_moves[i]

        before = evals[i]
        after = evals[ply]

        grade = grade_move(ply, boards, parsed_moves, evals, opening, opening_plies,
                           ply_offset=ply_offset, rejected_brilliant=ply in rejected_brilliants)
        cls, wp_loss = grade.label, grade.loss
        if grade.gap is not None:
            second_gaps.append(grade.gap)

        move_acc = max(0.0, min(100.0, 103.1668100711649 * math.exp(-0.04354415386753951 * wp_loss) - 3.166924740191411 + 1))
        acc_entries.append((ply, mover, move_acc))

        w_mat_a, b_mat_a = board_material(board_after)
        total_mat = w_mat_a + b_mat_a
        phase = "opening" if ply <= 16 else ("endgame" if total_mat <= 26 else "middlegame")
        phase_entries[phase].append(acc_entries[-1])

        best_before = before.get("bestMove") or ""
        best_before_san = uci_to_san(board_before, best_before) if best_before else ""
        counts[mover][cls] += 1

        # Clean SAN Coach Explanation
        eval_str = format_eval_text(after["whiteCp"], after["whiteMate"])
        better_label = best_before_san or best_before
        if ply <= opening_plies:
            hit = BOOK_POSITIONS.get(board_after.epd())
            if hit and hit[0] == ply and hit[1]:
                current_opening = opening_label(hit[1], san_moves[:ply])
        if cls == "book" and opening:
            coach_msg = f"{current_opening or opening}."
            if wp_loss >= 5 and better_label:
                coach_msg += f" Stockfish prefers {better_label}."
        elif cls == "brilliant":
            coach_msg = sacrifice_coach(board_after, grade.acceptance)
        elif cls == "great":
            coach_msg = f"Great find — the only strong move here! ({eval_str})"
        elif cls == "miss":
            coach_msg = f"Missed a winning chance. Better was {better_label or 'the top line'}."
        elif cls in ("blunder", "mistake", "inaccuracy") and better_label and uci != best_before:
            coach_msg = f"{cls.capitalize()}. Better was {better_label}."
        elif cls == "best":
            if board_after.is_checkmate():
                coach_msg = "Checkmate."
            elif board_before.legal_moves.count() == 1:
                coach_msg = "The only legal move."
            elif after.get("source") == "syzygy":
                coach_msg = f"Best move — Syzygy Tablebase ({eval_str})."
            else:
                coach_msg = f"Best move ({eval_str})."
        else:
            coach_msg = CLS_DESC[cls]

        ev_before_clean = {
            "whiteCp": before["whiteCp"],
            "whiteMate": before["whiteMate"],
            "bestMove": best_before,
            "bestMoveSan": best_before_san,
            "pv": pv_san_list[i] or before.get("pv", ""),
            "depth": before.get("depth", depth),
        }
        after_best = after.get("bestMove", "")
        ev_after_clean = {
            "whiteCp": after["whiteCp"],
            "whiteMate": after["whiteMate"],
            "bestMove": after_best,
            "bestMoveSan": uci_to_san(board_after, after_best) if after_best else "",
            "pv": pv_san_list[ply] or after.get("pv", ""),
            "depth": after.get("depth", depth),
        }

        move_details.append(
            {
                "ply": ply,
                "mover": mover,
                "uci": uci,
                "san": san,
                "cls": cls,
                "wpLoss": round(wp_loss, 2),
                "acc": round(move_acc, 1),
                "evalBefore": ev_before_clean,
                "evalAfter": ev_after_clean,
                "bestMoveBefore": best_before,
                "bestMoveBeforeSan": best_before_san,
                "pvBefore": pv_san_list[i] or before.get("pv", ""),
                "coachMsg": coach_msg,
            }
        )

    w_acc = compute_lichess_accuracy(win_probs_white, acc_entries, "w")
    b_acc = compute_lichess_accuracy(win_probs_white, acc_entries, "b")
    complexity = compute_game_complexity(win_probs_white, second_gaps, total_plies)

    w_elo = estimate_game_elo(w_acc, complexity, total_plies, white_rating, black_rating)
    b_elo = estimate_game_elo(b_acc, complexity, total_plies, black_rating, white_rating)

    def phase_grade(v: Optional[float]) -> Optional[str]:
        if v is None:
            return None
        if v >= 90:
            return "best"
        if v >= 80:
            return "excellent"
        if v >= 68:
            return "good"
        if v >= 55:
            return "inaccuracy"
        return "mistake"

    clean_evals = [
        {
            "whiteCp": ev["whiteCp"],
            "whiteMate": ev["whiteMate"],
            "bestMove": ev.get("bestMove", ""),
            "bestMoveSan": uci_to_san(boards[idx], ev.get("bestMove", "")) if ev.get("bestMove") else "",
            "pv": pv_san_list[idx] or ev.get("pv", ""),
            "depth": ev.get("depth", depth),
            **({"terminal": True} if ev.get("source") == "terminal" else {}),
        }
        for idx, ev in enumerate(evals)
    ]

    phases = {}
    for ph, entries in phase_entries.items():
        wv = bv = None
        if entries:
            start = entries[0][0] - 1
            probs = win_probs_white[start:entries[-1][0] + 1]
            local = [(ply - start, mover, acc) for ply, mover, acc in entries]
            if any(mover == "w" for _, mover, _ in local):
                wv = compute_lichess_accuracy(probs, local, "w")
            if any(mover == "b" for _, mover, _ in local):
                bv = compute_lichess_accuracy(probs, local, "b")
        phases[ph] = {"w": wv, "b": bv, "wg": phase_grade(wv), "bg": phase_grade(bv)}

    return {
        "gameId": game_id,
        "gradingVersion": GRADING_VERSION,
        "engine": engine_name,
        "depth": depth,
        "opening": opening,
        "complexity": complexity,
        "evals": clean_evals,
        "moveDetails": move_details,
        "counts": counts,
        "whiteAcc": w_acc,
        "blackAcc": b_acc,
        "whiteElo": w_elo,
        "blackElo": b_elo,
        "phases": phases,
    }


# ---------------------------------------------------------------------------
# Request Models & API Routes
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    gameId: str = "custom"
    mode: Literal["fast", "medium", "deep"] = "deep"
    moves: List[str] = Field(default_factory=list)
    sanMoves: List[str] = Field(default_factory=list)
    startFen: Optional[str] = None
    depth: int = Field(default=REVIEW_DEPTH, ge=10, le=REVIEW_DEPTH)
    whiteRating: Optional[int] = None
    blackRating: Optional[int] = None


class EvalFenRequest(BaseModel):
    fen: str = Field(max_length=180)
    parentFen: Optional[str] = Field(default=None, max_length=180)
    move: Optional[str] = Field(default=None, max_length=5)
    depth: int = Field(default=REVIEW_DEPTH, ge=8, le=REVIEW_DEPTH)


class BotMoveRequest(BaseModel):
    fen: str
    moves: List[str] = Field(default_factory=list)
    botRating: int = Field(default=1500, ge=400, le=2800)
    userRating: int = Field(default=1500, ge=400, le=2800)


@app.get("/")
@app.get("/health")
async def health():
    ready = engine_ready()
    return {
        "pool": pool.status(ready),
        "status": "ok",
        "engine": engine_name,
        "engineReady": ready,
        "ttsReady": edge_tts is not None,
        "avatarReady": Image is not None,
        "mongoReady": mongo_ready,
        "threads": ENGINE_THREADS,
        "hashMb": ENGINE_HASH_MB,
        "uptimeSec": int(time.time() - START_TIME),
        "reviewDepth": REVIEW_DEPTH,
        "reviewModes": REVIEW_MODES,
        "pgnCacheDays": REVIEW_TTL.days,
        "criticalDepth": CRITICAL_DEPTH,
        "gradingVersion": GRADING_VERSION,
        "openingsLoaded": NAMED_OPENINGS,
        "openingPositions": len(BOOK_POSITIONS) + len(COMMON_OPENINGS),
        "openingEdition": BOOK_EDITION,
        "cacheSize": len(fen_cache),
        "ttsCacheSize": len(tts_cache),
        "avatarCacheSize": len(avatar_cache),
        **STATS,
    }


async def synthesize_tts_mp3(text: str, voice_mode: str) -> bytes:
    if edge_tts is None:
        raise HTTPException(status_code=503, detail="edge-tts not installed")
    clean = " ".join(str(text or "").strip().split())[:220]
    if not clean:
        raise HTTPException(status_code=400, detail="Empty text")
    v_key = "male" if str(voice_mode).lower() == "male" else "female"
    cache_key = (v_key, clean)

    cached = tts_cache.get(cache_key)
    if cached is not None:
        tts_cache.move_to_end(cache_key)
        STATS["ttsCacheHits"] += 1
        return cached

    voices = TTS_VOICES[v_key]
    last_err: Optional[Exception] = None
    for voice_name in voices:
        try:
            async def _gen() -> bytes:
                comm = edge_tts.Communicate(clean, voice_name, rate="+4%")
                chunks: List[bytes] = []
                async for item in comm.stream():
                    if item.get("type") == "audio" and item.get("data"):
                        chunks.append(item["data"])
                return b"".join(chunks)

            audio_bytes = await asyncio.wait_for(_gen(), timeout=6.0)
            if audio_bytes:
                tts_cache[cache_key] = audio_bytes
                tts_cache.move_to_end(cache_key)
                while len(tts_cache) > TTS_CACHE_MAX:
                    tts_cache.popitem(last=False)
                STATS["ttsHits"] += 1
                return audio_bytes
        except Exception as exc:
            last_err = exc
            continue

    raise HTTPException(status_code=502, detail=f"TTS failed: {last_err}")


@app.get("/tts")
async def tts_get(
    text: str = Query(..., min_length=1, max_length=240),
    voice: str = Query("female"),
):
    mp3 = await synthesize_tts_mp3(text, voice)
    return Response(
        content=mp3,
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
        },
    )


def _is_allowed_avatar_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url.strip())
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in ALLOWED_AVATAR_HOSTS:
            return True
        return any(host.endswith(suf) for suf in ALLOWED_AVATAR_SUFFIXES)
    except Exception:
        return False


def _compress_avatar_sync(raw_bytes: bytes) -> Optional[bytes]:
    if Image is None or not raw_bytes:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            # Telegram returns 1x1 transparent placeholder when PFP is hidden or deleted
            if w <= 16 or h <= 16:
                return None
            if ImageOps is not None:
                img = ImageOps.fit(img.convert("RGB"), (64, 64), method=Image.Resampling.LANCZOS)
            else:
                img = img.convert("RGB").resize((64, 64))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=74, optimize=True)
            data = buf.getvalue()
            if len(data) > 5500:
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=58, optimize=True)
                data = buf.getvalue()
            return data if data else None
    except Exception:
        return None


async def fetch_compressed_avatar(raw_url: str, force: bool = False) -> Optional[bytes]:
    clean_url = str(raw_url or "").strip()
    if not clean_url or len(clean_url) > 512 or not _is_allowed_avatar_url(clean_url):
        return None

    if force:
        avatar_cache.pop(clean_url, None)
    else:
        cached = avatar_cache.get(clean_url)
        if cached is not None:
            avatar_cache.move_to_end(clean_url)
            STATS["avatarCacheHits"] += 1
            return cached if cached else None

    if http_client is None:
        return None

    try:
        req_headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"} if force else None
        fetch_url = clean_url
        if force:
            sep = "&" if "?" in clean_url else "?"
            fetch_url = f"{clean_url}{sep}_r={int(time.time() * 1000)}"
        resp = await http_client.get(fetch_url, headers=req_headers, follow_redirects=True, timeout=4.5)
        if force and (resp.status_code != 200 or not resp.content):
            resp = await http_client.get(clean_url, headers=req_headers, follow_redirects=True, timeout=4.5)
        if resp.status_code != 200 or not resp.content or len(resp.content) > 1_500_000:
            avatar_cache[clean_url] = b""
            return None
        ctype = (resp.headers.get("content-type") or "").lower()
        if "image" not in ctype and not resp.content[:4].startswith((b"\xff\xd8", b"\x89PNG", b"RIFF")):
            avatar_cache[clean_url] = b""
            return None
        jpeg_bytes = await asyncio.to_thread(_compress_avatar_sync, resp.content)
        avatar_cache[clean_url] = jpeg_bytes or b""
        avatar_cache.move_to_end(clean_url)
        while len(avatar_cache) > AVATAR_CACHE_MAX:
            avatar_cache.popitem(last=False)
        if jpeg_bytes:
            STATS["avatarHits"] += 1
        return jpeg_bytes
    except Exception:
        return None


@app.get("/avatar")
async def avatar_json(
    url: str = Query(..., min_length=10, max_length=512),
    force: int = Query(0, ge=0, le=1),
):
    jpeg_bytes = await fetch_compressed_avatar(url, force=bool(force))
    if not jpeg_bytes:
        payload = {"ok": False, "blank": True, "dataUrl": ""}
    else:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {"ok": True, "dataUrl": f"data:image/jpeg;base64,{b64}", "bytes": len(jpeg_bytes)}
    return Response(
        content=json.dumps(payload),
        media_type="application/json",
        headers={
            "Cache-Control": "no-store" if force else "public, max-age=3600",
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.get("/avatar-img")
async def avatar_image(url: str = Query(..., min_length=10, max_length=512)):
    jpeg_bytes = await fetch_compressed_avatar(url)
    if not jpeg_bytes:
        raise HTTPException(status_code=404, detail="No avatar")
    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "public, max-age=604800",
            "Access-Control-Allow-Origin": "*",
        },
    )


async def review_position(board: chess.Board, target_d: int, *, pair: bool) -> Dict[str, Any]:
    term = check_terminal_board(board, depth=target_d)
    if term is not None:
        return term
    cached = cache_get(board, min_depth=target_d, need_second=pair)
    if cached is None:
        cached = await mongo_fetch_one(board, min_depth=target_d, need_second=pair)
    if cached is not None:
        return cached
    syz = await fetch_syzygy_tablebase(board)
    if syz is not None:
        return syz
    if USE_LICHESS_CLOUD:
        cloud = await fetch_lichess_cloud(board, multi_pv=2 if pair else 1)
        if cloud and cloud["depth"] >= target_d:
            return cloud
    ev = await eval_with_stockfish(board, depth=target_d, multi_pv=2 if pair else 1,
                                   time_cap=None if target_d == REVIEW_DEPTH else 0.65, use_cache=True, priority=1)
    if not legal_pv_head(board, ev.get("bestMove", "")):
        raise HTTPException(503, "Evaluation unavailable")
    if mongo_ready and can_use_position_cache(board):
        key = board_epd_key(board)
        if key in fen_cache:
            asyncio.create_task(mongo_save_entries_bg([(key, dict(fen_cache[key]))]))
    return ev


@app.post("/eval")
async def eval_single_fen(req: EvalFenRequest):
    parent = None
    try:
        board = chess.Board(req.fen)
        if not board.is_valid():
            raise ValueError()
        if req.parentFen is not None or req.move is not None:
            if not req.parentFen or not req.move:
                raise ValueError()
            parent = chess.Board(req.parentFen)
            if not parent.is_valid() or not legal_pv_head(parent, req.move) or check_terminal_board(parent):
                raise ValueError()
            move = chess.Move.from_uci(req.move)
            played = parent.copy(stack=False)
            played.push(move)
            if played.fen() != board.fen():
                raise ValueError()
            board = played
    except (ValueError, IndexError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid position or variation") from None

    STATS["totalBranchEvals"] += 1
    target_d = req.depth
    if parent is not None:
        # Validate both positions before spending any search time. Sequential
        # searches share the normal queue, hash and transposition cache.
        before = await review_position(parent, target_d, pair=True)
        after = await review_position(board, target_d, pair=True)
        # This is a slice of an existing game. Do not grade every variation
        # as move one. Keep the normal sacrifice acceptance check here too.
        offset = parent.ply()
        rejected = await verify_brilliant_candidates([parent, board], [move], [before, after],
                                                     verify_depth=target_d, ply_offset=offset)
        result = build_final_report("variation", parent.fen(), [parent, board], [move],
                                    [parent.san(move)], [before, after], target_d,
                                    rejected_brilliant_plies=rejected, ply_offset=offset)
        result["moveDetails"][0]["ply"] = offset + 1
        return {**result["evals"][1], "source": after.get("source", "stockfish"),
                "detail": result["moveDetails"][0]}

    ev = await review_position(board, target_d, pair=False)
    bm = ev.get("bestMove", "")
    return {"whiteCp": ev["whiteCp"], "whiteMate": ev["whiteMate"], "bestMove": bm,
            "bestMoveSan": uci_to_san(board, bm) if bm else "",
            "pv": pv_uci_to_san(board, ev.get("pv", ""), max_moves=8) or ev.get("pv", ""),
            "depth": ev.get("depth", target_d), "source": ev.get("source", "stockfish")}


@app.post("/bot-move")
async def pick_human_bot_move(req: BotMoveRequest):
    """
    Fast, human-like rating-calibrated bot move picker.
    Uses ECO opening book in early plies + Stockfish MultiPV=6 (depth 7-10, <80ms)
    with realistic human cp-noise & occasional natural mistakes so matches feel human.
    """
    try:
        board = chess.Board(req.fen)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid FEN")

    legal_list = list(board.legal_moves)
    if not legal_list:
        raise HTTPException(status_code=400, detail="No legal moves")
    if len(legal_list) == 1:
        mv = legal_list[0]
        return {"ok": True, "uci": mv.uci(), "san": board.san(mv), "source": "forced"}

    # Blend bot's real rating with user's rating so bot gives a fair, beatable human game
    eff_elo = int(round(0.65 * req.botRating + 0.35 * req.userRating))
    eff_elo = max(700, min(2300, eff_elo))

    # 1. Natural human opening book moves in first 8 plies (~72% chance)
    ply_count = len(req.moves)
    if ply_count < 8 and random.random() < 0.72:
        prefix = " ".join(req.moves).strip()
        book_cands: List[str] = []
        for uci_line, _ in OPENINGS:
            parts = uci_line.split(" ")
            if len(parts) <= ply_count:
                continue
            if ply_count == 0 or " ".join(parts[:ply_count]) == prefix:
                nxt = parts[ply_count]
                if nxt not in book_cands:
                    book_cands.append(nxt)
            if len(book_cands) >= 12:
                break
        valid_book = []
        for u in book_cands:
            try:
                m = chess.Move.from_uci(u)
                if m in board.legal_moves:
                    valid_book.append(m)
            except Exception:
                pass
        if valid_book:
            pick = random.choice(valid_book[:6])
            return {"ok": True, "uci": pick.uci(), "san": board.san(pick), "source": "book"}

    # 2. Fast MultiPV=6 Stockfish sweep (50-90ms on Render Free CPU)
    mpv = min(6, len(legal_list))
    depth = 7 if eff_elo < 1200 else (8 if eff_elo < 1600 else (9 if eff_elo < 1950 else 10))
    time_cap = 0.08 if eff_elo < 1500 else 0.14

    async with engine_lock.acquire(priority=0):
        eng = await ensure_engine()
        infos = await eng.analyse(board, chess.engine.Limit(depth=depth, time=time_cap), multipv=mpv)

    if isinstance(infos, dict):
        infos = [infos]

    cands: List[Tuple[chess.Move, int]] = []
    stm_color = board.turn
    for info in infos:
        pv = info.get("pv") or []
        if not pv:
            continue
        mv = pv[0]
        sc = info.get("score")
        cp = 0
        if sc is not None:
            pov = sc.pov(stm_color)
            if pov.is_mate():
                m = pov.mate()
                cp = 9000 - abs(m) * 10 if (m is not None and m > 0) else -9000 + abs(m or 1) * 10
            else:
                cp = pov.score(mate_score=9000) or 0
        cands.append((mv, int(cp)))

    if not cands:
        mv = random.choice(legal_list)
        return {"ok": True, "uci": mv.uci(), "san": board.san(mv), "source": "fallback"}

    cands.sort(key=lambda x: x[1], reverse=True)
    best_cp = cands[0][1]

    # Always play mate-in-1 if clearly visible (except very low Elo occasionally misses)
    if best_cp >= 8980 and (eff_elo >= 1050 or random.random() < 0.75):
        mv = cands[0][0]
        return {"ok": True, "uci": mv.uci(), "san": board.san(mv), "source": "mate"}

    # Humanized error model by rating band (win some, lose some naturally)
    if eff_elo < 1150:
        sigma, blunder_p, max_drop = 195.0, 0.22, 420
    elif eff_elo < 1400:
        sigma, blunder_p, max_drop = 135.0, 0.15, 310
    elif eff_elo < 1650:
        sigma, blunder_p, max_drop = 90.0, 0.10, 220
    elif eff_elo < 1900:
        sigma, blunder_p, max_drop = 55.0, 0.06, 150
    else:
        sigma, blunder_p, max_drop = 32.0, 0.03, 95

    chosen_mv = cands[0][0]
    if len(cands) >= 2:
        if random.random() < blunder_p:
            # Realistic human inaccuracy / mistake from candidates 2..N
            sub = [m for (m, cp) in cands[1:] if (best_cp - cp) <= max_drop + 140]
            if sub:
                chosen_mv = random.choice(sub)
        else:
            # Softmax / Gaussian noise selection among plausible candidates
            best_noisy = -10**9
            for mv, cp in cands:
                if best_cp - cp > max_drop:
                    continue
                noisy = cp + random.gauss(0.0, sigma)
                if noisy > best_noisy:
                    best_noisy = noisy
                    chosen_mv = mv

    return {"ok": True, "uci": chosen_mv.uci(), "san": board.san(chosen_mv), "source": "human_sf"}


def replay_game(req: AnalyzeRequest):
    if not req.moves:
        raise HTTPException(status_code=400, detail="No moves provided")
    if len(req.moves) > 350:
        raise HTTPException(status_code=400, detail="Game too long (max 350 plies)")

    start_fen = req.startFen if req.startFen else chess.STARTING_FEN
    try:
        cur_board = chess.Board(start_fen)
        if not cur_board.is_valid():
            raise ValueError()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid startFen")

    # Preserve move_stack for 3-fold repetition & 50-move rule awareness
    boards: List[chess.Board] = [cur_board.copy(stack=True)]
    parsed_moves: List[chess.Move] = []
    san_moves: List[str] = []

    for idx, uci in enumerate(req.moves):
        try:
            mv = chess.Move.from_uci(uci.strip())
            if mv not in cur_board.legal_moves:
                raise ValueError(f"Illegal move {uci}")
            # Shared PGNs must never contain notation supplied by a previous client.
            supplied = req.sanMoves[idx] if req.gameId != "custom" and idx < len(req.sanMoves) else ""
            san = supplied or cur_board.san(mv)
            cur_board.push(mv)
            parsed_moves.append(mv)
            san_moves.append(san)
            boards.append(cur_board.copy(stack=True))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid move at ply {idx + 1}: {exc}")

    return start_fen, boards, parsed_moves, san_moves


@app.post("/internal/review-position", include_in_schema=False)
async def worker_position(request: Request):
    async def evaluate(payload):
        # Reconstruct the complete prefix for repetition and draw history.
        moves = payload["moves"]
        if len(moves) > 350:
            raise HTTPException(400)
        board = chess.Board(payload["startFen"])
        for uci in moves:
            board.push_uci(uci)
        # Never fan out a worker request recursively.
        return await eval_with_stockfish(board, depth=payload["depth"], multi_pv=2, time_cap=None)

    return await pool.receive(request, evaluate)


async def remote_position(url, start_fen, moves, board, depth):
    result = await pool.rpc(http_client, url, {"startFen": start_fen, "moves": moves, "depth": depth},
                            180 if depth == CRITICAL_DEPTH else 90)
    if (not isinstance(result, dict) or not legal_pv_head(board, result.get("bestMove", ""))
            or type(result.get("depth")) is not int or result["depth"] < depth
            or type(result.get("whiteCp")) is not int or "whiteMate" not in result
            or (board.legal_moves.count() > 1 and result.get("secondCp") is None
                and result.get("secondMate") is None)):
        raise ValueError("Invalid or incomplete worker evaluation")
    result["source"] = "remote"
    cache_put(board, result, has_multi_pv=True)
    pool.completed += 1
    return result


# Low-priority, shallow previews never replace a saved Game Review.
_preview_slots = asyncio.Semaphore(2)


@app.post("/quick-scan")
async def quick_scan(req: AnalyzeRequest, request: Request):
    if _preview_slots.locked():
        raise HTTPException(429, "Preview busy")
    async with _preview_slots:
        fen, boards, moves, _ = replay_game(req)
        opening = detect_opening([m.uci() for m in moves]) if fen == chess.STARTING_FEN else ("", 0)
        counts = {"w": {}, "b": {}}
        evals = []
        for ply, board in enumerate(boards):
            if await request.is_disconnected():
                raise HTTPException(499, "Preview closed")
            ev = await eval_with_stockfish(board, depth=7, multi_pv=2, time_cap=0.045, priority=3)
            evals.append(ev)
            if ply:
                cls = classify_move(ply, boards, moves, evals, *opening)
                side = counts["w" if boards[ply - 1].turn else "b"]
                side[cls] = side.get(cls, 0) + 1
        return {"counts": counts}


# Single-worker Render process. Only progress is mirrored. Final reports and
# ownership stay with the Telegram game lock and SaveAnalysis.
_live_progress = {}


def progress_key(req: AnalyzeRequest):
    # Followers know the game but learn the owner’s mode from the first event.
    return (req.gameId, req.startFen or chess.STARTING_FEN, tuple(req.moves))


async def with_keepalive(source, interval=12):
    """SSE comments keep idle proxies alive while a position waits for CPU."""
    try:
        while True:
            pending = asyncio.create_task(anext(source))
            try:
                while not (await asyncio.wait({pending}, timeout=interval))[0]:
                    yield ": searching\n\n"
                yield pending.result()
            except StopAsyncIteration:
                return
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    finally:
        await source.aclose()


@app.post("/analysis-progress")
async def follow_analysis(req: AnalyzeRequest):
    if not 1 <= len(req.moves) <= 350 or req.gameId == "custom":
        raise HTTPException(400, "Expected a shared match")
    key = progress_key(req)

    async def follow():
        # The lock can be visible before the owner reaches Render.
        for _ in range(40):
            events = _live_progress.get(key)
            if events is not None:
                break
            await asyncio.sleep(0.25)
        else:
            return
        sent = 0
        while True:
            while sent < len(events):
                yield events[sent]
                sent += 1
            if _live_progress.get(key) is not events:
                return
            await asyncio.sleep(0.25)

    return StreamingResponse(with_keepalive(follow()), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/analyze")
async def analyze_game_sse(req: AnalyzeRequest):
    started = time.monotonic()
    normal_depth, critical_depth = REVIEW_MODES[req.mode]
    start_fen, boards, parsed_moves, san_moves = replay_game(req)
    uci_moves_all = [m.uci() for m in parsed_moves]
    white_rating, black_rating = req.whiteRating, req.blackRating
    if req.gameId == "custom":
        start_fen = boards[0].fen()
        white_rating = white_rating or 1500
        black_rating = black_rating or 1500

    def done(report, saved=None, cached=False):
        data = {"report": report}
        if saved is not None:
            data.update(cached=cached, expiresAt=saved["expires"].replace(tzinfo=timezone.utc).isoformat())
        return f"event: done\ndata: {json.dumps(data)}\n\n"

    def snapshot(ply, ev):
        pv = (ev.get("pv") or ev.get("bestMove") or "").split()
        line = pv[:{"fast": 2, "medium": 4, "deep": 7}[req.mode]]
        return {
            "ply": ply, "mode": req.mode, "san": san_moves[ply - 1] if ply else "",
            "mover": "w" if ply and boards[ply - 1].turn else "b",
            "elapsedMs": int((time.monotonic() - started) * 1000),
            "eval": {k: ev[k] for k in ("whiteCp", "whiteMate", "depth", "source")},
            "line": line, "lineSan": pv_uci_to_san(boards[ply], " ".join(line), max_moves=len(line)),
        }


    async def fresh_events(db=None, review_key=None):
        STATS["queueWaiting"] += 1
        key = progress_key(req)
        events = []
        mongo_dirty_keys: Set[str] = set()

        def checkpoint():
            # Keep completed positions reusable across interruptions and retries.
            batch = [(k, dict(fen_cache[k])) for k in mongo_dirty_keys if k in fen_cache]
            mongo_dirty_keys.clear()
            if batch:
                asyncio.create_task(mongo_save_entries_bg(batch))

        if req.gameId != "custom":
            _live_progress[key] = events
        try:
            total_positions = len(boards)
            evals: List[Dict[str, Any]] = []
            critical_plies = []
            consecutive_cloud_misses = 0
            live_opening, live_opening_plies = (
                detect_opening(uci_moves_all) if start_fen == chess.STARTING_FEN else ("", 0)
            )

            # Single-query MongoDB batch prefetch into RAM fen_cache (~50-120ms for whole game!)
            await mongo_prefetch_boards(boards, normal_depth)

            # Only reuse exact results or evaluations at least as deep as the target.
            async def evaluate(ply, worker, target_depth=normal_depth):
                nonlocal consecutive_cloud_misses
                bd = boards[ply]
                ev = check_terminal_board(bd, depth=target_depth)

                if ev is None:
                    ev = cache_get(bd, min_depth=target_depth, need_second=True)

                if ev is None and target_depth == normal_depth and req.mode != "fast" and piece_count(bd) <= 7 and not bd.castling_rights:
                    ev = await fetch_syzygy_tablebase(bd)

                if (ev is None and target_depth == normal_depth and req.mode == "deep" and USE_LICHESS_CLOUD
                        and consecutive_cloud_misses < 3 and ply <= 34):
                    ev = await fetch_lichess_cloud(bd, multi_pv=2)
                    if ev and ev["depth"] < target_depth:
                        ev = None
                    if ev is None:
                        consecutive_cloud_misses += 1
                    else:
                        consecutive_cloud_misses = 0

                if ev is None and worker:
                    ev = await remote_position(worker, start_fen, uci_moves_all[:ply], bd, target_depth)
                if ev is None:
                    ev = await eval_with_stockfish(
                        bd,
                        depth=target_depth,
                        multi_pv=2,
                        time_cap=None,
                        use_cache=True,
                    )
                if ev["depth"] < target_depth:
                    raise RuntimeError("Review position below requested depth")
                if mongo_ready and ev.get("source") in ("cloud", "syzygy", "stockfish", "remote") and can_use_position_cache(bd):
                    mongo_dirty_keys.add(board_epd_key(bd))
                    if len(mongo_dirty_keys) >= 12:
                        checkpoint()

                return ev

            async with pool.distribute(total_positions, http_client, evaluate, depth=normal_depth) as positions:
                async for ply, ev in positions:
                    evals.append(ev)
                    pct = round(((ply + 1) / total_positions) * 75)
                    live_cls = classify_move(
                        ply=ply,
                        boards=boards,
                        parsed_moves=parsed_moves,
                        evals=evals,
                        opening_name=live_opening,
                        opening_plies=live_opening_plies,
                    )
                    if ply and is_critical_move(live_cls, evals[ply - 1], ev):
                        critical_plies.append(ply)
                    payload = {
                        **snapshot(ply, ev), "criticalDepth": critical_depth, "gradingVersion": GRADING_VERSION,
                        "total": total_positions - 1, "pct": pct, "cls": live_cls,
                        "opening": live_opening if ply == 0 else "",
                    }
                    event = f"event: progress\ndata: {json.dumps(payload)}\n\n"
                    events.append(event)
                    yield event
                    await asyncio.sleep(0)

            # Compare both sides of each decision at the same minimum depth.
            # Adjacent moves share one board. Reuse exact and already-deep results.
            selected = sorted({i for ply in critical_plies for i in (ply - 1, ply)})
            pending = [i for i in selected if evals[i]["depth"] < critical_depth
                       and evals[i]["source"] != "terminal"]
            if pending:
                async def deepen(index, worker):
                    return await evaluate(pending[index], worker, critical_depth)

                def critical_event(completed):
                    data = {"depth": critical_depth, "completed": completed, "total": len(pending),
                            "pct": 75 + round(23 * completed / len(pending))}
                    if completed:
                        ply = pending[completed - 1]
                        data.update(snapshot(ply, evals[ply]))
                        # Replacing one evaluation also changes the next move's baseline.
                        data["grades"] = {str(i): classify_move(i, boards, parsed_moves, evals,
                                                              live_opening, live_opening_plies)
                                          for i in (ply, ply + 1) if 0 < i < total_positions}
                        data["cls"] = data["grades"].get(str(ply))
                    event = f"event: critical\ndata: {json.dumps(data)}\n\n"
                    events.append(event)
                    return event

                yield critical_event(0)
                async with pool.distribute(len(pending), http_client, deepen, depth=critical_depth) as positions:
                    async for index, ev in positions:
                        evals[pending[index]] = ev
                        yield critical_event(index + 1)

            # Grade the entire game again only after deeper searches replace the
            # provisional scores. A sacrifice acceptance line is critical too.
            rejected_brilliants = await verify_brilliant_candidates(
                boards=boards,
                parsed_moves=parsed_moves,
                evals=evals,
                verify_depth=critical_depth, full_search=True,
            )

            report = build_final_report(
                game_id=req.gameId,
                start_fen=start_fen,
                boards=boards,
                parsed_moves=parsed_moves,
                san_moves=san_moves,
                evals=evals,
                depth=normal_depth,
                white_rating=white_rating,
                black_rating=black_rating,
                rejected_brilliant_plies=rejected_brilliants,
            )
            report["mode"] = req.mode
            report["elapsedMs"] = max(1, int((time.monotonic() - started) * 1000))
            report["criticalDepth"] = critical_depth
            report["criticalPlies"] = critical_plies
            STATS["totalGamesAnalyzed"] += 1
            saved = await pgn_reviews.publish(db, review_key, report) if review_key else None
            yield done(saved["report"] if saved else report, saved)
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
        finally:
            checkpoint()
            if _live_progress.get(key) is events:
                _live_progress.pop(key)
            STATS["queueWaiting"] = max(0, STATS["queueWaiting"] - 1)

    async def import_events():
        key = pgn_reviews.key(req.mode, start_fen, uci_moves_all, white_rating, black_rating)
        # A waiting paste rechecks Mongo after the previous search finishes or is cancelled.
        async with pgn_reviews.lock(key):
            db = await pool_database()
            saved = await pgn_reviews.get(db, key)
            if saved:
                yield done(saved["report"], saved, cached=True)
                return
            async with aclosing(fresh_events(db, key)) as events:
                async for event in events:
                    yield event

    return StreamingResponse(
        with_keepalive(import_events() if req.gameId == "custom" else fresh_events()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def analyze_import(game, mode):
    return await analyze_game_sse(AnalyzeRequest(mode=mode, moves=game["moves"], startFen=game["startFen"],
                                                 whiteRating=game["whiteRating"], blackRating=game["blackRating"]))


register_analyst(app, _HISTORY_KEY, pool_database, analyze_import, pgn_reviews)

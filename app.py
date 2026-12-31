import asyncio
import base64
import heapq
import io
import json
import math
import os
import random
import shutil
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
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

from openings_book import EXTRA_OPENINGS, start_lichess_loader

# ---------------------------------------------------------------------------
# W Chess — Native Stockfish 19 NNUE Game Review & Branch Eval Server (v2.0)
# Designed for Render Free Tier (512 MB RAM, 0.1 CPU):
#   - 2-Pass Adaptive Search (fast depth-11 sweep + deep sniper on turning points)
#   - In-Memory LRU FEN Transposition Cache (zero external deps, ~2-4 MB RAM)
#   - 7-Piece Syzygy Endgame Tablebase API (tablebase.lichess.ovh) + fallback
#   - Lichess Cloud Eval Hybrid + 4,000+ ECO Opening Book (exact book-ply match)
#   - 6-Gate PV-Verified SEE Brilliant Detector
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

# Comprehensive ECO Opening Book (longest UCI prefix match)
OPENINGS: List[Tuple[str, str]] = [
    # 1. e4 e5
    ("e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 f1a4 g8f6 e1g1 f8e7", "Ruy Lopez: Closed"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 f1a4 g8f6 e1g1 f6e4", "Ruy Lopez: Open"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 a7a6 b5c6", "Ruy Lopez: Exchange Variation"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 a7a6", "Ruy Lopez: Morphy Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 g8f6", "Ruy Lopez: Berlin Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 f7f5", "Ruy Lopez: Schliemann Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 f8c5", "Ruy Lopez: Classical Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5 d7d6", "Ruy Lopez: Steinitz Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1b5", "Ruy Lopez"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 b2b4", "Evans Gambit"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 c2c3", "Italian Game: Giuoco Piano"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 d2d3", "Italian Game: Giuoco Pianissimo"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 f8c5", "Italian Game: Giuoco Piano"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 g8f6 f3g5 d7d5 e4d5 c6a5", "Two Knights Defense: Polerio"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 g8f6 f3g5 d7d5 e4d5 f6d5 g5f7", "Fried Liver Attack"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 g8f6 f3g5", "Two Knights Defense: Knight Attack"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4 g8f6", "Italian Game: Two Knights Defense"),
    ("e2e4 e7e5 g1f3 b8c6 f1c4", "Italian Game"),
    ("e2e4 e7e5 g1f3 b8c6 d2d4 e5d4 f3d4 g8f6", "Scotch Game: Schmidt Variation"),
    ("e2e4 e7e5 g1f3 b8c6 d2d4 e5d4 f3d4 f8c5", "Scotch Game: Classical"),
    ("e2e4 e7e5 g1f3 b8c6 d2d4 e5d4 f1c4", "Scotch Gambit"),
    ("e2e4 e7e5 g1f3 b8c6 d2d4", "Scotch Game"),
    ("e2e4 e7e5 g1f3 b8c6 b1c3 g8f6", "Four Knights Game"),
    ("e2e4 e7e5 g1f3 b8c6 b1c3", "Three Knights Opening"),
    ("e2e4 e7e5 g1f3 g8f6 f3e5 b8c6", "Stafford Gambit"),
    ("e2e4 e7e5 g1f3 g8f6", "Petrov's Defense"),
    ("e2e4 e7e5 g1f3 d7d6", "Philidor Defense"),
    ("e2e4 e7e5 f2f4 e5f4", "King's Gambit Accepted"),
    ("e2e4 e7e5 f2f4 d7d5", "King's Gambit Declined: Falkbeer"),
    ("e2e4 e7e5 f2f4 f8c5", "King's Gambit Declined: Classical"),
    ("e2e4 e7e5 f2f4", "King's Gambit"),
    ("e2e4 e7e5 b1c3 g8f6 f2f4", "Vienna Gambit"),
    ("e2e4 e7e5 b1c3", "Vienna Game"),
    ("e2e4 e7e5 f1c4", "Bishop's Opening"),
    ("e2e4 e7e5 d2d4 e5d4 c2c3", "Danish Gambit"),
    ("e2e4 e7e5 d2d4", "Center Game"),
    # 1. e4 c5 (Sicilian)
    ("e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6", "Sicilian Defense: Najdorf"),
    ("e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 g7g6", "Sicilian Defense: Dragon"),
    ("e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 b8c6", "Sicilian Defense: Classical"),
    ("e2e4 c7c5 g1f3 b8c6 d2d4 c5d4 f3d4 g8f6 b1c3 e7e5", "Sicilian Defense: Sveshnikov"),
    ("e2e4 c7c5 g1f3 b8c6 d2d4 c5d4 f3d4 g7g6", "Sicilian Defense: Accelerated Dragon"),
    ("e2e4 c7c5 g1f3 e7e6 d2d4 c5d4 f3d4 a7a6", "Sicilian Defense: Kan"),
    ("e2e4 c7c5 g1f3 e7e6 d2d4 c5d4 f3d4 b8c6", "Sicilian Defense: Taimanov"),
    ("e2e4 c7c5 g1f3 d7d6 f1b5", "Sicilian Defense: Moscow Variation"),
    ("e2e4 c7c5 g1f3 b8c6 f1b5", "Sicilian Defense: Rossolimo"),
    ("e2e4 c7c5 c2c3", "Sicilian Defense: Alapin"),
    ("e2e4 c7c5 d2d4 c5d4 c2c3", "Smith-Morra Gambit"),
    ("e2e4 c7c5 b1c3", "Sicilian Defense: Closed"),
    ("e2e4 c7c5 f2f4", "Sicilian Defense: Grand Prix Attack"),
    ("e2e4 c7c5 g1f3", "Sicilian Defense: Open"),
    ("e2e4 c7c5", "Sicilian Defense"),
    # 1. e4 other responses
    ("e2e4 e7e6 d2d4 d7d5 b1c3 f8b4", "French Defense: Winawer"),
    ("e2e4 e7e6 d2d4 d7d5 b1c3 g8f6", "French Defense: Classical"),
    ("e2e4 e7e6 d2d4 d7d5 b1d2", "French Defense: Tarrasch"),
    ("e2e4 e7e6 d2d4 d7d5 e4e5", "French Defense: Advance"),
    ("e2e4 e7e6 d2d4 d7d5 e4d5", "French Defense: Exchange"),
    ("e2e4 e7e6", "French Defense"),
    ("e2e4 c7c6 d2d4 d7d5 e4e5", "Caro-Kann Defense: Advance"),
    ("e2e4 c7c6 d2d4 d7d5 e4d5 c6d5", "Caro-Kann Defense: Exchange"),
    ("e2e4 c7c6 d2d4 d7d5 b1c3 d5e4 c3e4 c8f5", "Caro-Kann Defense: Classical"),
    ("e2e4 c7c6 d2d4 d7d5 b1c3 d5e4 c3e4 g8f6", "Caro-Kann Defense: Tartakower"),
    ("e2e4 c7c6 d2d4 d7d5", "Caro-Kann Defense"),
    ("e2e4 c7c6", "Caro-Kann Defense"),
    ("e2e4 d7d5 e4d5 d8d5", "Scandinavian Defense: Main Line"),
    ("e2e4 d7d5 e4d5 g8f6", "Scandinavian Defense: Modern"),
    ("e2e4 d7d5", "Scandinavian Defense"),
    ("e2e4 d7d6 d2d4 g8f6 b1c3 g7g6", "Pirc Defense"),
    ("e2e4 d7d6", "Pirc Defense"),
    ("e2e4 g7g6", "Modern Defense"),
    ("e2e4 g8f6", "Alekhine's Defense"),
    # 1. d4 d5
    ("d2d4 d7d5 c2c4 e7e6 b1c3 g8f6 c1g5", "Queen's Gambit Declined: Main Line"),
    ("d2d4 d7d5 c2c4 e7e6", "Queen's Gambit Declined"),
    ("d2d4 d7d5 c2c4 d5c4", "Queen's Gambit Accepted"),
    ("d2d4 d7d5 c2c4 c7c6 g1f3 g8f6 b1c3 e7e6", "Semi-Slav Defense"),
    ("d2d4 d7d5 c2c4 c7c6", "Slav Defense"),
    ("d2d4 d7d5 c2c4", "Queen's Gambit"),
    ("d2d4 d7d5 c1f4", "London System"),
    ("d2d4 d7d5 b1c3 g8f6 c1f4", "Jobava London System"),
    ("d2d4 d7d5 g1f3 g8f6 c1f4", "London System"),
    ("d2d4 d7d5 e2e3", "Colle System"),
    # 1. d4 Nf6 & other
    ("d2d4 g8f6 c2c4 g7g6 b1c3 f8g7 e2e4 d7d6", "King's Indian Defense"),
    ("d2d4 g8f6 c2c4 g7g6 b1c3 d7d5", "Grünfeld Defense"),
    ("d2d4 g8f6 c2c4 e7e6 b1c3 f8b4", "Nimzo-Indian Defense"),
    ("d2d4 g8f6 c2c4 e7e6 g1f3 b7b6", "Queen's Indian Defense"),
    ("d2d4 g8f6 c2c4 e7e6 g2g3", "Catalan Opening"),
    ("d2d4 g8f6 c2c4 c7c5 d4d5 b7b5", "Benko Gambit"),
    ("d2d4 g8f6 c2c4 c7c5 d4d5", "Benoni Defense"),
    ("d2d4 g8f6 c2c4 e7e5", "Budapest Gambit"),
    ("d2d4 g8f6 c1f4", "London System"),
    ("d2d4 g8f6 c1g5", "Trompowsky Attack"),
    ("d2d4 g8f6", "Indian Defense"),
    ("d2d4 f7f5", "Dutch Defense"),
    ("d2d4 e7e5", "Englund Gambit"),
    # Flank openings
    ("c2c4 e7e5", "English Opening: Reversed Sicilian"),
    ("c2c4 c7c5", "English Opening: Symmetrical"),
    ("c2c4", "English Opening"),
    ("g1f3 d7d5 c2c4", "Réti Opening"),
    ("g1f3", "Réti Opening"),
    ("f2f4", "Bird's Opening"),
    ("b2b3", "Nimzo-Larsen Attack"),
    ("g2g3", "King's Fianchetto Opening"),
    ("e2e4 e7e5", "King's Pawn Game"),
    ("d2d4 d7d5", "Queen's Pawn Game"),
]

_existing_uci = {m for m, _ in OPENINGS}
for _uci, _name in EXTRA_OPENINGS:
    if _uci not in _existing_uci:
        OPENINGS.append((_uci, _name))
        _existing_uci.add(_uci)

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
                try:
                    await fut
                except BaseException:
                    if not fut.done():
                        fut.cancel()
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
               "whiteDelta blackDelta baseTimeSec incrementSec rated status winner turn "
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
        ops.append(
            UpdateOne(
                {"_id": key},
                {
                    "$set": {
                        "whiteCp": ev["whiteCp"],
                        "whiteMate": ev["whiteMate"],
                        "bestMove": ev.get("bestMove", ""),
                        "pv": ev.get("pv", ""),
                        "secondCp": ev.get("secondCp"),
                        "secondMate": ev.get("secondMate"),
                        "depth": ev.get("depth", 0),
                        "hasMultiPv": bool(ev.get("hasMultiPv", False)),
                        "updatedAt": now_dt,
                    }
                },
                upsert=True,
            )
        )
    if not ops:
        return 0
    mongo_fen_col.bulk_write(ops, ordered=False)
    return len(ops)


async def mongo_prefetch_boards(boards: List[chess.Board]) -> int:
    if not mongo_ready or not boards:
        return 0
    keys_set: Set[str] = set()
    for bd in boards:
        if can_use_position_cache(bd):
            k = board_epd_key(bd)
            if k not in fen_cache:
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
    start_lichess_loader(OPENINGS)
    if MONGODB_URI:
        asyncio.create_task(ensure_archive_connection())


@app.on_event("shutdown")
async def on_shutdown():
    global engine_instance, http_client, mongo_client, mongo_fen_col, mongo_ready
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

def detect_opening(moves: List[str]) -> Tuple[str, int]:
    """Returns (opening_name, matched_ply_count) for exact book-move boundaries."""
    joined = " ".join(moves)
    best_name = ""
    best_len = 0
    best_plies = 0
    for prefix, name in list(OPENINGS):
        if (joined == prefix or joined.startswith(prefix + " ")) and len(prefix) > best_len:
            best_name = name
            best_len = len(prefix)
            best_plies = len(prefix.split(" "))
    return best_name, best_plies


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
    Official Lichess Accuracy formula:
    Average of Volatility-Weighted Mean + Harmonic Mean of per-move accuracies.
    """
    side_entries = [(ply, acc) for ply, mover, acc in move_accs if mover == color]
    if not side_entries:
        return 0.0

    total_pos = len(win_probs_white)
    win_size = max(2, min(8, round(total_pos / 10)))

    weighted_sum = 0.0
    weight_total = 0.0
    harm_denom = 0.0

    for ply, acc in side_entries:
        start = max(0, ply - win_size // 2)
        end = min(total_pos, start + win_size)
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
        harm_denom += 1.0 / max(10.0, acc)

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


def check_brilliant_gates_1_to_5(
    board_before: chess.Board,
    board_after: chess.Board,
    move: chess.Move,
    mover_color: chess.Color,
    captured_val: int,
    is_best: bool,
    wp_before: float,
    wp_after: float,
    wp_loss: float,
    wp_second_gap: Optional[float],
    is_forced_mate: bool,
) -> Tuple[bool, Optional[chess.Square]]:
    """
    Gates 1-5 of the Chess.com-style SEE Net-Sacrifice Brilliant Detector.
    Returns (passed, sacrificed_square) so Gate 6 can PV-verify acceptance.
    """
    # Gate 1: Soundness (must be top or near-top move, and not losing after)
    if not (is_best or wp_loss <= 2.0):
        return False, None
    if wp_after < 50.0:
        return False, None

    # Gate 2: Competitive position (no fake brilliants when already crushing +6 or up a rook+)
    w_mat, b_mat = board_material(board_before)
    mat_diff_mover = (w_mat - b_mat) if mover_color == chess.WHITE else (b_mat - w_mat)
    if wp_before >= 88.0 and not is_forced_mate:
        return False, None
    if mat_diff_mover >= 5 and not is_forced_mate:
        return False, None

    # Gate 3: Ignore promotions & equal/profitable captures (e.g. Bxc6 capturing Knight=3)
    moved_piece = board_before.piece_at(move.from_square)
    if moved_piece is None or move.promotion is not None:
        return False, None
    moved_val = PIECE_VAL.get(moved_piece.piece_type, 0)
    if captured_val >= moved_val and captured_val >= 3:
        return False, None

    enemy_color = not mover_color

    # Gate 4: True NET material sacrifice via Static Exchange Evaluation (SEE)
    sac_sq: Optional[chess.Square] = None

    # 4a. Did the moved piece itself step into a net material loss?
    if moved_val >= 3:
        gain_on_dest = see_capture_gain(board_after, move.to_square, enemy_color)
        if gain_on_dest - captured_val >= 2:
            sac_sq = move.to_square

    # 4b. Or did mover deliberately leave/expose another non-pawn piece en prise?
    if sac_sq is None:
        for ptype in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
            for sq in board_after.pieces(ptype, mover_color):
                if sq == move.to_square:
                    continue
                gain_after = see_capture_gain(board_after, sq, enemy_color)
                if gain_after - captured_val < 2:
                    continue
                gain_before = see_capture_gain(board_before, sq, enemy_color) if board_before.piece_at(sq) else 0
                if gain_after > gain_before or (gain_after >= 3 and (wp_second_gap is None or wp_second_gap >= 6.0)):
                    sac_sq = sq
                    break
            if sac_sq is not None:
                break

    if sac_sq is None:
        return False, None

    # Gate 5: Filter out simple mutual counter-attacks where quiet alternatives were equally good
    if wp_second_gap is not None and wp_second_gap < 3.5 and not is_forced_mate:
        return False, None

    return True, sac_sq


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
    depth: int = 14,
    multi_pv: int = 2,
    time_cap: float = 0.85,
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

    async with engine_lock.acquire(priority=priority):
        eng = await ensure_engine()
        limit = chess.engine.Limit(depth=depth, time=time_cap)
        infos = await eng.analyse(board, limit, multipv=actual_mpv)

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
            "depth": int(info.get("depth", depth)),
        }

    top = extract_info(infos[0]) if infos else {"whiteCp": 0, "whiteMate": None, "bestMove": "", "pv": "", "depth": depth}
    second = extract_info(infos[1]) if len(infos) > 1 else None
    STATS["engineEvals"] += 1

    result = {
        "whiteCp": top["whiteCp"],
        "whiteMate": top["whiteMate"],
        "bestMove": top["bestMove"],
        "pv": top["pv"],
        "secondCp": second["whiteCp"] if second else None,
        "secondMate": second["whiteMate"] if second else None,
        "depth": top["depth"],
        "source": "stockfish",
    }
    cache_put(board, result, has_multi_pv=(multi_pv >= 2 and (second is not None or legal_cnt <= 1)))
    return result


# ---------------------------------------------------------------------------
# 2-Pass Critical Position Selector & Gate-6 Brilliant Verifier
# ---------------------------------------------------------------------------

def assessed_loss(board: chess.Board, move: chess.Move, before: Dict[str, Any],
                  wp_before: float, wp_after: float) -> float:
    # Two independent searches can disagree at the horizon. The top choice
    # and a forced reply have no better alternative at this position.
    if move.uci() == before.get("bestMove") or board.legal_moves.count() == 1:
        return 0.0
    return max(0.0, wp_before - wp_after)


def concedes_mate(before: Dict[str, Any], after: Dict[str, Any], color: chess.Color) -> bool:
    sign = 1 if color == chess.WHITE else -1
    return ((after.get("whiteMate") or 0) * sign < 0 and
            (before.get("whiteMate") or 0) * sign >= 0)


def classify_live_pass1_ply(
    ply: int,
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    evals: List[Dict[str, Any]],
    opening_name: str,
    opening_plies: int,
) -> str:
    """Zero-overhead (<0.1ms) real-data move classification during Pass 1 SSE streaming."""
    if ply <= 0 or ply >= len(evals):
        return ""
    i = ply - 1
    board_b = boards[i]
    board_a = boards[ply]
    mv = parsed_moves[i]
    mover_bool = board_b.turn
    mover = "w" if mover_bool == chess.WHITE else "b"
    before = evals[i]
    after = evals[ply]

    wp_b_w = win_prob_white(before["whiteCp"], before["whiteMate"])
    wp_a_w = win_prob_white(after["whiteCp"], after["whiteMate"])
    wp_b = wp_b_w if mover == "w" else (100.0 - wp_b_w)
    wp_a = wp_a_w if mover == "w" else (100.0 - wp_a_w)
    wp_loss = assessed_loss(board_b, mv, before, wp_b, wp_a)

    wp_sec_gap: Optional[float] = None
    if before.get("secondCp") is not None or before.get("secondMate") is not None:
        wp_sec_w = win_prob_white(before.get("secondCp"), before.get("secondMate"))
        wp_sec = wp_sec_w if mover == "w" else (100.0 - wp_sec_w)
        wp_sec_gap = max(0.0, wp_b - wp_sec)

    cap_p = board_b.piece_at(mv.to_square)
    if cap_p is None and board_b.is_en_passant(mv):
        cap_val = 1
    else:
        cap_val = PIECE_VAL.get(cap_p.piece_type, 0) if cap_p else 0

    best_before = before.get("bestMove") or ""
    is_best = bool(best_before and mv.uci().lower() == best_before.lower())

    after_mate = after.get("whiteMate")
    before_mate = before.get("whiteMate")
    is_mate_by_mover = board_a.is_checkmate() and (
        (mover == "w" and board_a.turn == chess.BLACK)
        or (mover == "b" and board_a.turn == chess.WHITE)
    )
    is_forced_mate = is_mate_by_mover or (
        after_mate is not None
        and ((mover == "w" and after_mate > 0) or (mover == "b" and after_mate < 0))
    )
    found_new_mate = is_forced_mate and not (
        before_mate is not None
        and ((mover == "w" and before_mate > 0) or (mover == "b" and before_mate < 0))
    )

    if not is_best and wp_loss > 0 and concedes_mate(before, after, mover_bool):
        return "blunder"
    if opening_name and ply <= opening_plies and wp_loss <= 4.0:
        return "book"
    if board_b.legal_moves.count() == 1:
        return "best"

    if ply > 4:
        passed_1_5, _ = check_brilliant_gates_1_to_5(
            board_before=board_b,
            board_after=board_a,
            move=mv,
            mover_color=mover_bool,
            captured_val=cap_val,
            is_best=is_best,
            wp_before=wp_b,
            wp_after=wp_a,
            wp_loss=wp_loss,
            wp_second_gap=wp_sec_gap,
            is_forced_mate=is_forced_mate,
        )
        if passed_1_5:
            return "brilliant"

    if (
        ply > 6
        and (is_best or wp_loss <= 1.2)
        and wp_a >= 45.0
        and (
            (wp_sec_gap is not None and wp_sec_gap >= 14.0)
            or (found_new_mate and (wp_sec_gap is None or wp_sec_gap >= 8.0))
        )
    ):
        return "great"
    if is_best or wp_loss <= 1.6:
        return "best"
    if wp_loss <= 4.8:
        return "excellent"
    if wp_loss <= 9.5:
        return "good"
    if wp_loss <= 16.0:
        return "inaccuracy"
    if wp_b >= 78.0 and wp_a <= 56.0:
        return "miss"
    if wp_loss <= 25.0:
        return "mistake"
    return "blunder"


def select_critical_plies(
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    evals: List[Dict[str, Any]],
    pass2_depth: int,
    max_pass2_evals: int = 8,
) -> List[int]:
    """
    Pick up to `max_pass2_evals` critical board indices (preferring before/after pairs
    around turning points, mate swings, and sacrifice candidates) for Pass-2 deepening.
    """
    win_probs_w = [win_prob_white(ev["whiteCp"], ev["whiteMate"]) for ev in evals]
    scored_moves: List[Tuple[float, int]] = []

    def needs_deepening(idx: int) -> bool:
        ev = evals[idx]
        if ev.get("source") in ("terminal", "syzygy"):
            return False
        if ev.get("depth", 0) >= pass2_depth:
            return False
        return True

    for i, mv in enumerate(parsed_moves):
        if not needs_deepening(i) and not needs_deepening(i + 1):
            continue

        board_b = boards[i]
        mover_is_w = board_b.turn == chess.WHITE
        wp_b = win_probs_w[i] if mover_is_w else (100.0 - win_probs_w[i])
        wp_a = win_probs_w[i + 1] if mover_is_w else (100.0 - win_probs_w[i + 1])
        wp_swing = abs(win_probs_w[i + 1] - win_probs_w[i])
        wp_loss = max(0.0, wp_b - wp_a)

        # Recheck borderline labels and suspicious drops on an engine's own
        # suggested line. The existing second-pass position budget is unchanged.
        score = 0.0
        if wp_loss > 0 and min(abs(wp_loss-cut) for cut in (1.6, 4.8, 9.5, 16, 25)) < 1.0:
            score += 8.0
        if wp_loss >= 5 and mv.uci() == evals[i].get("bestMove"):
            score += 18.0
        if wp_swing >= 7.0:
            score += wp_swing

        # Mate appeared or disappeared
        b_mate = evals[i].get("whiteMate")
        a_mate = evals[i + 1].get("whiteMate")
        if (b_mate is None) != (a_mate is None) or (b_mate or 0) * (a_mate or 0) < 0:
            score += 25.0

        # Candidate sacrifice (non-pawn moved onto attacked square or losing material)
        moved_p = board_b.piece_at(mv.from_square)
        cap_p = board_b.piece_at(mv.to_square)
        moved_v = PIECE_VAL.get(moved_p.piece_type, 0) if moved_p else 0
        cap_v = PIECE_VAL.get(cap_p.piece_type, 0) if cap_p else 0
        if moved_v >= 3 and moved_v > cap_v and wp_loss <= 4.5 and wp_a >= 48.0:
            if see_capture_gain(boards[i + 1], mv.to_square, not board_b.turn) - cap_v >= 2:
                score += 22.0

        # Candidate Great move (large gap between #1 and #2 move)
        if evals[i].get("secondCp") is not None or evals[i].get("secondMate") is not None:
            wp_sec_w = win_prob_white(evals[i].get("secondCp"), evals[i].get("secondMate"))
            wp_sec = wp_sec_w if mover_is_w else (100.0 - wp_sec_w)
            if (wp_b - wp_sec) >= 12.0 and wp_loss <= 3.0:
                score += 12.0

        if score > 0.0:
            scored_moves.append((score, i))

    scored_moves.sort(key=lambda x: x[0], reverse=True)

    chosen: List[int] = []
    chosen_set: Set[int] = set()
    for _, move_idx in scored_moves:
        for pos_idx in (move_idx, move_idx + 1):
            if pos_idx not in chosen_set and needs_deepening(pos_idx):
                chosen.append(pos_idx)
                chosen_set.add(pos_idx)
                if len(chosen) >= max_pass2_evals:
                    return chosen
    return chosen


async def verify_brilliant_candidates(
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    evals: List[Dict[str, Any]],
    verify_depth: int = 14,
    ply_offset: int = 0,
) -> Set[int]:
    """
    Gate 6 (PV-Verified Acceptance Check):
    For any ply that passes Gates 1-5, push opponent's best capture of the sacrificed
    piece and verify with Stockfish that mover's advantage still holds (>= 50% and
    doesn't collapse > 6% from wp_after). Returns set of rejected plies.
    """
    rejected: Set[int] = set()
    win_probs_w = [win_prob_white(ev["whiteCp"], ev["whiteMate"]) for ev in evals]
    checks_done = 0

    for i, mv in enumerate(parsed_moves):
        ply = i + 1
        if ply + ply_offset <= 4:
            continue
        if checks_done >= 4:
            # Do not award unverified sacrifices beyond this job's verification budget.
            rejected.add(ply)
            continue

        board_b = boards[i]
        board_a = boards[ply]
        mover_bool = board_b.turn
        mover = "w" if mover_bool == chess.WHITE else "b"
        before = evals[i]
        after = evals[ply]

        wp_b = win_probs_w[i] if mover == "w" else (100.0 - win_probs_w[i])
        wp_a = win_probs_w[ply] if mover == "w" else (100.0 - win_probs_w[ply])
        wp_loss = assessed_loss(board_b, mv, before, wp_b, wp_a)

        wp_sec_gap: Optional[float] = None
        if before.get("secondCp") is not None or before.get("secondMate") is not None:
            wp_sec_w = win_prob_white(before.get("secondCp"), before.get("secondMate"))
            wp_sec = wp_sec_w if mover == "w" else (100.0 - wp_sec_w)
            wp_sec_gap = max(0.0, wp_b - wp_sec)

        cap_p = board_b.piece_at(mv.to_square)
        if cap_p is None and board_b.is_en_passant(mv):
            cap_val = 1
        else:
            cap_val = PIECE_VAL.get(cap_p.piece_type, 0) if cap_p else 0

        best_before = before.get("bestMove") or ""
        is_best = bool(best_before and mv.uci().lower() == best_before.lower())

        after_mate = after.get("whiteMate")
        is_mate_by_mover = board_a.is_checkmate() and (
            (mover == "w" and board_a.turn == chess.BLACK)
            or (mover == "b" and board_a.turn == chess.WHITE)
        )
        is_forced_mate = is_mate_by_mover or (
            after_mate is not None
            and ((mover == "w" and after_mate > 0) or (mover == "b" and after_mate < 0))
        )

        passed_1_5, sac_sq = check_brilliant_gates_1_to_5(
            board_before=board_b,
            board_after=board_a,
            move=mv,
            mover_color=mover_bool,
            captured_val=cap_val,
            is_best=is_best,
            wp_before=wp_b,
            wp_after=wp_a,
            wp_loss=wp_loss,
            wp_second_gap=wp_sec_gap,
            is_forced_mate=is_forced_mate,
        )
        if not passed_1_5 or sac_sq is None or is_forced_mate:
            continue

        accept_mv = find_best_enemy_capture(board_a, sac_sq)
        if accept_mv is None:
            continue

        sim = board_a.copy(stack=False)
        sim.push(accept_mv)
        checks_done += 1

        ev_acc = await eval_with_stockfish(
            sim,
            depth=min(verify_depth, 15),
            multi_pv=1,
            time_cap=0.50,
            use_cache=True,
        )
        wp_acc_w = win_prob_white(ev_acc["whiteCp"], ev_acc["whiteMate"])
        wp_acc = wp_acc_w if mover == "w" else (100.0 - wp_acc_w)
        if wp_acc < 50.0 or (wp_a - wp_acc) > 6.5:
            rejected.add(ply)

    return rejected


# ---------------------------------------------------------------------------
# Final Report Builder
# ---------------------------------------------------------------------------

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
    phase_acc: Dict[str, Dict[str, List[float]]] = {
        "opening": {"w": [], "b": []},
        "middlegame": {"w": [], "b": []},
        "endgame": {"w": [], "b": []},
    }

    total_plies = len(parsed_moves)
    prev_capture_sq: Optional[chess.Square] = None

    # Pre-convert PV UCI lines to clean SAN for UI display
    pv_san_list = [pv_uci_to_san(boards[idx], ev.get("pv", ""), max_moves=8) for idx, ev in enumerate(evals)]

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

        wp_before_w = win_probs_white[i]
        wp_after_w = win_probs_white[ply]
        wp_before = wp_before_w if mover == "w" else (100.0 - wp_before_w)
        wp_after = wp_after_w if mover == "w" else (100.0 - wp_after_w)
        wp_loss = assessed_loss(board_before, mv, before, wp_before, wp_after)

        # Gap between #1 and #2 engine choice (from MultiPV=2)
        wp_second_gap: Optional[float] = None
        if before.get("secondCp") is not None or before.get("secondMate") is not None:
            wp_sec_w = win_prob_white(before.get("secondCp"), before.get("secondMate"))
            wp_sec = wp_sec_w if mover == "w" else (100.0 - wp_sec_w)
            wp_second_gap = max(0.0, wp_before - wp_sec)
            second_gaps.append(wp_second_gap)

        move_acc = max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * wp_loss) - 3.1669))
        acc_entries.append((ply, mover, move_acc))

        w_mat_a, b_mat_a = board_material(board_after)
        total_mat = w_mat_a + b_mat_a
        phase = "opening" if ply <= 16 else ("endgame" if total_mat <= 26 else "middlegame")
        phase_acc[phase][mover].append(move_acc)

        # Captured piece value on this move
        captured_piece = board_before.piece_at(mv.to_square)
        if captured_piece is None and board_before.is_en_passant(mv):
            captured_val = 1
        else:
            captured_val = PIECE_VAL.get(captured_piece.piece_type, 0) if captured_piece else 0

        is_recapture = prev_capture_sq is not None and mv.to_square == prev_capture_sq
        prev_capture_sq = mv.to_square if captured_val > 0 else None

        # Exact UCI comparison (fixes underpromotion bug where e7e8n matched e7e8q)
        best_before = before.get("bestMove") or ""
        best_before_san = uci_to_san(board_before, best_before) if best_before else ""
        is_best = bool(best_before and uci.lower() == best_before.lower())

        # Direct checkmate (#) counts as forced mate by mover
        after_mate = after.get("whiteMate")
        before_mate = before.get("whiteMate")
        is_checkmate_by_mover = board_after.is_checkmate() and (
            (mover == "w" and board_after.turn == chess.BLACK)
            or (mover == "b" and board_after.turn == chess.WHITE)
        )
        is_forced_mate = is_checkmate_by_mover or (
            after_mate is not None
            and ((mover == "w" and after_mate > 0) or (mover == "b" and after_mate < 0))
        )
        found_new_mate = is_forced_mate and not (
            before_mate is not None
            and ((mover == "w" and before_mate > 0) or (mover == "b" and before_mate < 0))
        )

        # Check Brilliant (Gates 1-5 + Gate 6 acceptance verification)
        is_brilliant = False
        if ply + ply_offset > 4 and ply not in rejected_brilliants:
            passed_1_5, _ = check_brilliant_gates_1_to_5(
                board_before=board_before,
                board_after=board_after,
                move=mv,
                mover_color=mover_bool,
                captured_val=captured_val,
                is_best=is_best,
                wp_before=wp_before,
                wp_after=wp_after,
                wp_loss=wp_loss,
                wp_second_gap=wp_second_gap,
                is_forced_mate=is_forced_mate,
            )
            is_brilliant = passed_1_5

        # Classification Hierarchy (with exact opening-book ply boundary)
        cls = "good"
        if not is_best and wp_loss > 0 and concedes_mate(before, after, mover_bool):
            cls = "blunder"
        elif opening and ply <= opening_plies and wp_loss <= 4.0:
            cls = "book"
        elif board_before.legal_moves.count() == 1:
            cls = "best"
        elif is_brilliant:
            cls = "brilliant"
        elif (
            ply + ply_offset > 6
            and (is_best or wp_loss <= 1.2)
            and wp_after >= 45.0
            and not (is_recapture and captured_val >= 5)
            and (
                (wp_second_gap is not None and wp_second_gap >= 14.0)
                or (found_new_mate and (wp_second_gap is None or wp_second_gap >= 8.0))
            )
        ):
            cls = "great"
        elif is_best or wp_loss <= 1.6:
            cls = "best"
        elif wp_loss <= 4.8:
            cls = "excellent"
        elif wp_loss <= 9.5:
            cls = "good"
        elif wp_loss <= 16.0:
            cls = "inaccuracy"
        elif wp_before >= 78.0 and wp_after <= 56.0:
            cls = "miss"
        elif wp_loss <= 25.0:
            cls = "mistake"
        else:
            cls = "blunder"

        counts[mover][cls] += 1

        # Clean SAN Coach Explanation
        eval_str = format_eval_text(after["whiteCp"], after["whiteMate"])
        better_label = best_before_san or best_before
        if cls == "book" and opening:
            coach_msg = f"{opening}."
        elif cls == "brilliant":
            coach_msg = f"Brilliant sacrifice! ({eval_str})"
        elif cls == "great":
            coach_msg = f"Great find — the only strong move here! ({eval_str})"
        elif cls == "miss":
            coach_msg = f"Missed a winning chance. Better was {better_label or 'the top line'}."
        elif cls in ("blunder", "mistake", "inaccuracy") and better_label and not is_best:
            coach_msg = f"{cls.capitalize()}. Better was {better_label}."
        elif cls == "best":
            if after.get("source") == "syzygy":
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

    def avg_or_none(arr: List[float]) -> Optional[float]:
        return round(sum(arr) / len(arr), 1) if arr else None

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
        }
        for idx, ev in enumerate(evals)
    ]

    phases = {}
    for ph in ("opening", "middlegame", "endgame"):
        wv = avg_or_none(phase_acc[ph]["w"])
        bv = avg_or_none(phase_acc[ph]["b"])
        phases[ph] = {"w": wv, "b": bv, "wg": phase_grade(wv), "bg": phase_grade(bv)}

    return {
        "gameId": game_id,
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
    moves: List[str] = Field(default_factory=list)
    sanMoves: List[str] = Field(default_factory=list)
    startFen: Optional[str] = None
    depth: int = Field(default=14, ge=10, le=18)
    whiteRating: Optional[int] = None
    blackRating: Optional[int] = None


class EvalFenRequest(BaseModel):
    fen: str = Field(max_length=180)
    parentFen: Optional[str] = Field(default=None, max_length=180)
    move: Optional[str] = Field(default=None, max_length=5)
    depth: int = Field(default=14, ge=8, le=18)


class BotMoveRequest(BaseModel):
    fen: str
    moves: List[str] = Field(default_factory=list)
    botRating: int = Field(default=1500, ge=400, le=2800)
    userRating: int = Field(default=1500, ge=400, le=2800)


@app.get("/")
@app.get("/health")
async def health():
    ready = engine_instance is not None
    return {
        "status": "ok",
        "engine": engine_name,
        "engineReady": ready,
        "ttsReady": edge_tts is not None,
        "avatarReady": Image is not None,
        "mongoReady": mongo_ready,
        "threads": ENGINE_THREADS,
        "hashMb": ENGINE_HASH_MB,
        "uptimeSec": int(time.time() - START_TIME),
        "openingsLoaded": len(OPENINGS),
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
                                   time_cap=0.65 if pair else 0.60, use_cache=True, priority=1)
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
    target_d = min(req.depth, 15)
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
        for uci_line, _ in list(OPENINGS):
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
            san = req.sanMoves[idx] if idx < len(req.sanMoves) and req.sanMoves[idx] else cur_board.san(mv)
            cur_board.push(mv)
            parsed_moves.append(mv)
            san_moves.append(san)
            boards.append(cur_board.copy(stack=True))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid move at ply {idx + 1}: {exc}")

    return start_fen, boards, parsed_moves, san_moves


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
                cls = classify_live_pass1_ply(ply, boards, moves, evals, *opening)
                side = counts["w" if boards[ply - 1].turn else "b"]
                side[cls] = side.get(cls, 0) + 1
        return {"counts": counts}


# Single-worker Render process. Only progress is mirrored. Final reports and
# ownership stay with the Telegram game lock and SaveAnalysis.
_live_progress = {}


def progress_key(req: AnalyzeRequest):
    return (req.gameId, req.startFen or chess.STARTING_FEN, tuple(req.moves), req.depth)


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

    return StreamingResponse(follow(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/analyze")
async def analyze_game_sse(req: AnalyzeRequest):
    start_fen, boards, parsed_moves, san_moves = replay_game(req)
    target_depth = min(max(req.depth, 12), 17)
    is_deep_mode = target_depth >= 15

    # 2-Pass Adaptive Search caps (Render Free 0.1 CPU safe)
    pass1_depth = 13 if is_deep_mode else 11
    pass1_time = 0.45 if is_deep_mode else 0.22
    pass2_depth = 18 if is_deep_mode else 16
    pass2_time = 1.60 if is_deep_mode else 1.10
    max_pass2_evals = 10 if is_deep_mode else 8

    async def event_stream():
        STATS["queueWaiting"] += 1
        key = progress_key(req)
        events = []
        if req.gameId != "custom":
            _live_progress[key] = events
        try:
            total_positions = len(boards)
            evals: List[Dict[str, Any]] = []
            consecutive_cloud_misses = 0
            uci_moves_all = [m.uci() for m in parsed_moves]
            live_opening, live_opening_plies = (
                detect_opening(uci_moves_all) if start_fen == chess.STARTING_FEN else ("", 0)
            )

            # Single-query MongoDB batch prefetch into RAM fen_cache (~50-120ms for whole game!)
            await mongo_prefetch_boards(boards)
            mongo_dirty_keys: Set[str] = set()

            # ---------------- PASS 1: Fast Sweep + Terminal + Cache + Syzygy + Cloud ----------------
            for ply, bd in enumerate(boards):
                ev = check_terminal_board(bd, depth=pass1_depth)

                if ev is None:
                    ev = cache_get(bd, min_depth=pass1_depth, need_second=True)

                if ev is None and piece_count(bd) <= 7 and not bd.castling_rights:
                    ev = await fetch_syzygy_tablebase(bd)

                if ev is None and USE_LICHESS_CLOUD and consecutive_cloud_misses < 3 and ply <= 34:
                    ev = await fetch_lichess_cloud(bd, multi_pv=2)
                    if ev and ev["depth"] < pass1_depth:
                        ev = None
                    if ev is None:
                        consecutive_cloud_misses += 1
                    else:
                        consecutive_cloud_misses = 0

                if ev is None:
                    ev = await eval_with_stockfish(
                        bd,
                        depth=pass1_depth,
                        multi_pv=2,
                        time_cap=pass1_time,
                        use_cache=False,
                    )
                    if mongo_ready and can_use_position_cache(bd):
                        mongo_dirty_keys.add(board_epd_key(bd))
                elif ev.get("source") in ("cloud", "syzygy") and mongo_ready and can_use_position_cache(bd):
                    mongo_dirty_keys.add(board_epd_key(bd))

                evals.append(ev)
                pct = round(((ply + 1) / total_positions) * 84)
                mover = "w" if (ply > 0 and boards[ply - 1].turn == chess.WHITE) else "b"
                live_cls = classify_live_pass1_ply(
                    ply=ply,
                    boards=boards,
                    parsed_moves=parsed_moves,
                    evals=evals,
                    opening_name=live_opening,
                    opening_plies=live_opening_plies,
                )
                payload = {
                    "ply": ply,
                    "total": total_positions - 1,
                    "pct": pct,
                    "san": san_moves[ply - 1] if ply > 0 else "",
                    "mover": mover,
                    "cls": live_cls,
                    "opening": live_opening if ply == 0 else "",
                    "eval": {
                        "whiteCp": ev["whiteCp"],
                        "whiteMate": ev["whiteMate"],
                        "depth": ev["depth"],
                        "source": ev["source"],
                    },
                }
                event = f"event: progress\ndata: {json.dumps(payload)}\n\n"
                events.append(event)
                yield event
                await asyncio.sleep(0)

            # ---------------- PASS 2: Deep Sniper on Critical Turning Points ----------------
            critical_plies = select_critical_plies(
                boards=boards,
                parsed_moves=parsed_moves,
                evals=evals,
                pass2_depth=pass2_depth,
                max_pass2_evals=max_pass2_evals,
            )

            total_crit = max(1, len(critical_plies))
            for idx_c, c_ply in enumerate(critical_plies):
                bd = boards[c_ply]
                deep_ev = await eval_with_stockfish(
                    bd,
                    depth=pass2_depth,
                    multi_pv=2,
                    time_cap=pass2_time,
                    use_cache=True,
                )
                if (deep_ev.get("depth", 0) >= evals[c_ply].get("depth", 0) and
                        legal_pv_head(bd, deep_ev.get("bestMove", ""))):
                    evals[c_ply] = deep_ev
                if mongo_ready and can_use_position_cache(bd):
                    mongo_dirty_keys.add(board_epd_key(bd))
                pct = 84 + round(((idx_c + 1) / total_crit) * 14)
                mover = "w" if (c_ply > 0 and boards[c_ply - 1].turn == chess.WHITE) else "b"
                # Note: eval=None keeps frontend liveEvals array length exact during Pass 2
                payload = {
                    "ply": c_ply,
                    "total": total_positions - 1,
                    "pct": min(98, pct),
                    "san": f"{san_moves[c_ply - 1]} (Deep)" if c_ply > 0 else "Deep check",
                    "mover": mover,
                    "eval": None,
                }
                event = f"event: progress\ndata: {json.dumps(payload)}\n\n"
                events.append(event)
                yield event
                await asyncio.sleep(0)

            # ---------------- GATE 6: PV-Verified Brilliant Acceptance Check ----------------
            rejected_brilliants = await verify_brilliant_candidates(
                boards=boards,
                parsed_moves=parsed_moves,
                evals=evals,
                verify_depth=pass2_depth,
            )

            report = build_final_report(
                game_id=req.gameId,
                start_fen=start_fen,
                boards=boards,
                parsed_moves=parsed_moves,
                san_moves=san_moves,
                evals=evals,
                depth=target_depth,
                white_rating=req.whiteRating,
                black_rating=req.blackRating,
                rejected_brilliant_plies=rejected_brilliants,
            )
            if mongo_ready and mongo_dirty_keys:
                batch_items = [(k, dict(fen_cache[k])) for k in mongo_dirty_keys if k in fen_cache]
                if batch_items:
                    asyncio.create_task(mongo_save_entries_bg(batch_items))

            STATS["totalGamesAnalyzed"] += 1
            yield f"event: done\ndata: {json.dumps({'report': report})}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
        finally:
            if _live_progress.get(key) is events:
                _live_progress.pop(key)
            STATS["queueWaiting"] = max(0, STATS["queueWaiting"] - 1)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

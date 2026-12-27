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
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import chess
import chess.engine
import chess.pgn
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
    "fairplayScans": 0,
}


class PriorityEngineLock:
    """Priority async lock so live Bot moves (0) & branch evals (1) & Game Review (2)
    always preempt background PGN Cheat Detection (3) on Render Free 0.1 CPU."""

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
fairplay_job_sem = asyncio.Semaphore(1)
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
        if prev_d > new_d and (prev_mpv or not has_multi_pv):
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
def _mongo_init_sync() -> bool:
    global mongo_client, mongo_fen_col, mongo_ready
    if not MONGODB_URI or MongoClient is None:
        mongo_ready = False
        return False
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
        print(f"[mongo] init skipped/failed: {exc}")
        mongo_ready = False
        return False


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
        if prev is not None and prev.get("depth", 0) >= entry.get("depth", 0):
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
    fen_cache[key] = entry
    fen_cache.move_to_end(key)
    while len(fen_cache) > FEN_CACHE_MAX:
        fen_cache.popitem(last=False)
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
        asyncio.create_task(asyncio.to_thread(_mongo_init_sync))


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
    wp_loss = max(0.0, wp_b - wp_a)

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

    if opening_name and ply <= opening_plies and wp_loss <= 4.0:
        return "book"
    if opening_name and ply <= min(12, opening_plies + 2) and before.get("source") == "cloud" and wp_loss <= 1.8:
        return "book"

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
        if ev.get("source") in ("terminal", "cloud", "syzygy"):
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

        score = 0.0
        if wp_swing >= 7.0:
            score += wp_swing

        # Mate appeared or disappeared
        b_mate = evals[i].get("whiteMate")
        a_mate = evals[i + 1].get("whiteMate")
        if (b_mate is None) != (a_mate is None):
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
        if ply <= 4 or checks_done >= 4:
            continue

        board_b = boards[i]
        board_a = boards[ply]
        mover_bool = board_b.turn
        mover = "w" if mover_bool == chess.WHITE else "b"
        before = evals[i]
        after = evals[ply]

        wp_b = win_probs_w[i] if mover == "w" else (100.0 - win_probs_w[i])
        wp_a = win_probs_w[ply] if mover == "w" else (100.0 - win_probs_w[ply])
        wp_loss = max(0.0, wp_b - wp_a)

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
        wp_loss = max(0.0, wp_before - wp_after)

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
        if ply > 4 and ply not in rejected_brilliants:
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
        if opening and ply <= opening_plies and wp_loss <= 4.0:
            cls = "book"
        elif opening and ply <= min(12, opening_plies + 2) and before.get("source") == "cloud" and wp_loss <= 1.8:
            cls = "book"
        elif is_brilliant:
            cls = "brilliant"
        elif (
            ply > 6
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
    fen: str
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


@app.post("/eval")
async def eval_single_fen(req: EvalFenRequest):
    try:
        board = chess.Board(req.fen)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid FEN")

    STATS["totalBranchEvals"] += 1
    target_d = min(req.depth, 15)

    def format_eval_resp(ev: Dict[str, Any]) -> Dict[str, Any]:
        bm = ev.get("bestMove", "")
        return {
            "whiteCp": ev["whiteCp"],
            "whiteMate": ev["whiteMate"],
            "bestMove": bm,
            "bestMoveSan": uci_to_san(board, bm) if bm else "",
            "pv": pv_uci_to_san(board, ev.get("pv", ""), max_moves=8) or ev.get("pv", ""),
            "depth": ev.get("depth", target_d),
            "source": ev.get("source", "stockfish"),
        }

    term = check_terminal_board(board, depth=target_d)
    if term is not None:
        return format_eval_resp(term)

    cached = cache_get(board, min_depth=target_d, need_second=False)
    if cached is not None:
        return format_eval_resp(cached)

    mcached = await mongo_fetch_one(board, min_depth=target_d, need_second=False)
    if mcached is not None:
        return format_eval_resp(mcached)

    syz = await fetch_syzygy_tablebase(board)
    if syz is not None:
        return format_eval_resp(syz)

    cloud = await fetch_lichess_cloud(board, multi_pv=1)
    if cloud is not None:
        return format_eval_resp(cloud)

    ev = await eval_with_stockfish(board, depth=target_d, multi_pv=1, time_cap=0.60, use_cache=False, priority=1)
    if mongo_ready and can_use_position_cache(board):
        key = board_epd_key(board)
        if key in fen_cache:
            asyncio.create_task(mongo_save_entries_bg([(key, dict(fen_cache[key]))]))
    return format_eval_resp(ev)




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


@app.post("/analyze")
async def analyze_game_sse(req: AnalyzeRequest):
    if not req.moves:
        raise HTTPException(status_code=400, detail="No moves provided")
    if len(req.moves) > 350:
        raise HTTPException(status_code=400, detail="Game too long (max 350 plies)")

    start_fen = req.startFen if req.startFen else chess.STARTING_FEN
    try:
        cur_board = chess.Board(start_fen)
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
                yield f"event: progress\ndata: {json.dumps(payload)}\n\n"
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
                yield f"event: progress\ndata: {json.dumps(payload)}\n\n"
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
            STATS["queueWaiting"] = max(0, STATS["queueWaiting"] - 1)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# EXTERNAL PGN FORENSIC FAIR-PLAY / CHEAT DETECTION ENGINE (Bullet / HyperBullet / All Speeds)
# ---------------------------------------------------------------------------

CLK_REGEX = re.compile(r"\[%clk\s+(\d+):(\d{2}):(\d{2}(?:\.\d+)?)\]|\[%clk\s+(\d+):(\d{2}(?:\.\d+)?)\]")


class FairplayGameRequest(BaseModel):
    pgn: str = Field(..., min_length=8, max_length=60000)
    gameIndex: int = Field(default=0, ge=0, le=20)
    totalGames: int = Field(default=1, ge=1, le=10)


def parse_pgn_time_control(tc_str: str) -> Tuple[int, int, str]:
    raw = str(tc_str or "").strip()
    if not raw or raw in ("-", "?"):
        return 0, 0, "Unknown"
    m = re.match(r"^(\d+)(?:\+(\d+))?$", raw)
    if m:
        base = int(m.group(1))
        inc = int(m.group(2) or 0)
    else:
        m2 = re.match(r"^(\d+(?:\.\d+)?)/(\d+)(?:\+(\d+))?$", raw)
        if m2 and float(m2.group(2)) > 0:
            base = int(round((float(m2.group(1)) / float(m2.group(2))) * 60))
            inc = int(m2.group(3) or 0)
        else:
            return 0, 0, "Unknown"

    if base <= 0:
        return 0, inc, "Unlimited"
    if base <= 30:
        speed = "HyperBullet"
    elif base <= 120:
        speed = "Bullet"
    elif base <= 300:
        speed = "Blitz"
    elif base <= 900:
        speed = "Rapid"
    else:
        speed = "Classical"
    return base, inc, speed


def extract_clk_seconds(comment: str) -> Optional[float]:
    if not comment or "%clk" not in comment:
        return None
    m = CLK_REGEX.search(comment)
    if not m:
        return None
    try:
        if m.group(1) is not None:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        if m.group(4) is not None:
            return int(m.group(4)) * 60 + float(m.group(5))
    except Exception:
        return None
    return None


def parse_int_elo(raw: Any, default: int = 1500) -> Tuple[int, bool]:
    s = str(raw or "").strip()
    if s.isdigit():
        v = int(s)
        if 300 <= v <= 3500:
            return v, True
    return default, False


def spearman_corr(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 6 or n != len(ys):
        return None

    def _ranks(arr: List[float]) -> List[float]:
        indexed = sorted(enumerate(arr), key=lambda t: t[1])
        ranks = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            avg_r = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                ranks[indexed[k][0]] = avg_r
            i = j + 1
        return ranks

    rx = _ranks(xs)
    ry = _ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx < 1e-9 or dy < 1e-9:
        return 0.0
    return round(num / (dx * dy), 3)


def expected_human_baselines(elo: int, speed: str) -> Tuple[float, float]:
    """Expected human (ACPL, weighted Top-1%) calibrated by Elo & time control."""
    clamped = max(600, min(2800, elo))
    # Base Rapid/Blitz curve
    exp_acpl = max(14.0, 128.0 - (clamped - 600) * 0.049)
    exp_top1 = min(69.0, 26.0 + (clamped - 600) * 0.0195)
    # Bullet & HyperBullet naturally increase human ACPL and lower Top-1
    if speed == "HyperBullet":
        exp_acpl *= 1.48
        exp_top1 *= 0.80
    elif speed == "Bullet":
        exp_acpl *= 1.24
        exp_top1 *= 0.88
    elif speed == "Blitz":
        exp_acpl *= 1.08
        exp_top1 *= 0.95
    return round(exp_acpl, 1), round(exp_top1, 1)


async def eval_fairplay_multipv(
    board: chess.Board,
    depth: int = 11,
    multi_pv: int = 4,
    time_cap: float = 0.25,
) -> Dict[str, Any]:
    term = check_terminal_board(board, depth=depth)
    if term is not None:
        return {
            "whiteCp": term["whiteCp"],
            "whiteMate": term["whiteMate"],
            "depth": depth,
            "moves": [],
            "source": "terminal",
        }

    legal_cnt = board.legal_moves.count()
    actual_mpv = min(multi_pv, max(1, legal_cnt))

    async with engine_lock.acquire(priority=3):
        eng = await ensure_engine()
        infos = await eng.analyse(
            board,
            chess.engine.Limit(depth=depth, time=time_cap),
            multipv=actual_mpv,
        )

    if isinstance(infos, dict):
        infos = [infos]

    stm = board.turn
    parsed_pvs: List[Dict[str, Any]] = []
    top_white_cp = 0
    top_white_mate = None
    top_depth = depth

    for idx_i, info in enumerate(infos):
        sc = info.get("score")
        pv_list = info.get("pv") or []
        if not pv_list:
            continue
        uci = pv_list[0].uci()
        mover_cp = 0
        w_cp = 0
        w_mate = None
        if sc is not None:
            pov_m = sc.pov(stm)
            if pov_m.is_mate():
                mm = pov_m.mate()
                mover_cp = 9999 if (mm is not None and mm > 0) else -9999
            else:
                mover_cp = pov_m.score(mate_score=9999) or 0
            pov_w = sc.white()
            if pov_w.is_mate():
                wm = pov_w.mate()
                w_mate = wm
                w_cp = 9999 if (wm is not None and wm > 0) else -9999
            else:
                w_cp = pov_w.score(mate_score=9999) or 0

        if idx_i == 0:
            top_white_cp = int(w_cp)
            top_white_mate = w_mate
            top_depth = int(info.get("depth", depth))

        parsed_pvs.append({"uci": uci, "cp": int(mover_cp)})

    STATS["engineEvals"] += 1
    return {
        "whiteCp": top_white_cp,
        "whiteMate": top_white_mate,
        "depth": top_depth,
        "moves": parsed_pvs,
        "legalCount": legal_cnt,
        "source": "stockfish",
    }


def score_fairplay_side(raw: Dict[str, Any], speed: str, elo: int, has_elo: bool) -> Dict[str, Any]:
    """8-Signal Forensic Fair-Play Scorer with False-Positive Shield."""
    n = int(raw.get("nonTrivial", 0))
    total_w = float(raw.get("totalWeight", 0.0))
    w_top1 = float(raw.get("weightedTop1", 0.0))
    w_top2 = float(raw.get("weightedTop2", 0.0))
    raw_top1_cnt = int(raw.get("rawTop1", 0))
    cpls: List[float] = [float(x) for x in (raw.get("cpls") or [])]
    comp_hits: List[Dict[str, Any]] = list(raw.get("computerOnlyHits") or [])
    comp_tested = int(raw.get("computerOnlyTested", 0))
    time_pairs: List[List[float]] = list(raw.get("timeComplexityPairs") or [])
    move_times: List[float] = [float(x) for x in (raw.get("moveTimes") or [])]
    fast_complex = int(raw.get("fastComplexCount", 0))
    scramble_n = int(raw.get("scrambleMoves", 0))
    scramble_top1 = int(raw.get("scrambleTop1", 0))
    scramble_cpl_sum = float(raw.get("scrambleCplSum", 0.0))
    toggle_info = raw.get("toggle") or None

    w_top1_pct = round((w_top1 / total_w) * 100.0, 1) if total_w > 0 else 0.0
    w_top2_pct = round((w_top2 / total_w) * 100.0, 1) if total_w > 0 else 0.0
    raw_top1_pct = round((raw_top1_cnt / n) * 100.0, 1) if n > 0 else 0.0

    acpl = round(sum(cpls) / len(cpls), 1) if cpls else 0.0
    sorted_cpls = sorted(cpls)
    median_cpl = round(sorted_cpls[len(sorted_cpls) // 2], 1) if sorted_cpls else 0.0
    tight_pct = round((sum(1 for c in cpls if c <= 10.0) / len(cpls)) * 100.0, 1) if cpls else 0.0

    exp_acpl, exp_top1 = expected_human_baselines(elo, speed)
    # Elo-calibrated Z-score (positive = suspiciously stronger than expected for rating/speed)
    acpl_sigma = max(14.0, exp_acpl * 0.34)
    top1_sigma = 11.5
    z_acpl = (exp_acpl - acpl) / acpl_sigma if n >= 8 else 0.0
    z_top1 = (w_top1_pct - exp_top1) / top1_sigma if n >= 8 else 0.0
    elo_z = round(max(-2.5, min(5.5, (z_acpl * 0.55 + z_top1 * 0.45))), 2)

    has_clocks = len(move_times) >= 6
    rho = None
    if len(time_pairs) >= 6:
        rho = spearman_corr([p[0] for p in time_pairs], [p[1] for p in time_pairs])

    time_cv = None
    mean_t = 0.0
    if len(move_times) >= 6:
        mean_t = sum(move_times) / len(move_times)
        if mean_t > 0.05:
            var = sum((t - mean_t) ** 2 for t in move_times) / len(move_times)
            time_cv = round(math.sqrt(var) / mean_t, 2)

    scramble_top1_pct = round((scramble_top1 / scramble_n) * 100.0, 1) if scramble_n > 0 else 0.0
    scramble_acpl = round(scramble_cpl_sum / scramble_n, 1) if scramble_n > 0 else 0.0

    # ---- Individual Signal Contributions (0..100 scale, independent firing flags) ----
    signals: List[Dict[str, Any]] = []
    fired_independent = 0
    score = 0.0

    # Signal 1: Complexity-Weighted Engine Match (WEC)
    s1 = 0.0
    if n >= 8:
        if w_top1_pct >= 82:
            s1 = 30.0
        elif w_top1_pct >= 74:
            s1 = 22.0
        elif w_top1_pct >= 66:
            s1 = 14.0
        elif w_top1_pct >= 58:
            s1 = 6.0
        if speed in ("HyperBullet", "Bullet") and w_top1_pct >= 64:
            s1 += 6.0
        if w_top2_pct >= 92 and n >= 12:
            s1 += 4.0
    if s1 >= 14.0:
        fired_independent += 1
    score += s1
    signals.append({
        "id": "wec",
        "label": "Weighted Engine Match",
        "value": f"{w_top1_pct}% Top-1 ({w_top2_pct}% Top-2)",
        "level": "high" if s1 >= 22 else ("warn" if s1 >= 12 else "ok"),
    })

    # Signal 2: Elo-Calibrated Z-Score & ACPL Compression
    s2 = 0.0
    if n >= 8:
        if elo_z >= 3.2:
            s2 += 20.0
        elif elo_z >= 2.3:
            s2 += 13.0
        elif elo_z >= 1.6:
            s2 += 7.0
        if tight_pct >= 84 and acpl <= 15:
            s2 += 10.0
        elif tight_pct >= 75 and acpl <= 22:
            s2 += 5.0
    if s2 >= 12.0:
        fired_independent += 1
    score += s2
    signals.append({
        "id": "elo_cpl",
        "label": "ACPL & Elo Anomaly",
        "value": f"{acpl} ACPL • {tight_pct}% <=10cp • Z={elo_z:+.2f}" + (f" (vs {elo})" if has_elo else ""),
        "level": "high" if s2 >= 18 else ("warn" if s2 >= 10 else "ok"),
    })

    # Signal 3: Depth-Ladder Computer-Only Moves
    s3 = 0.0
    hit_cnt = len(comp_hits)
    if hit_cnt >= 3:
        s3 = 22.0
    elif hit_cnt == 2:
        s3 = 14.0
    elif hit_cnt == 1 and speed in ("HyperBullet", "Bullet"):
        s3 = 7.0
    if s3 >= 14.0:
        fired_independent += 1
    score += s3
    hit_str = ", ".join(h["label"] for h in comp_hits[:5]) if comp_hits else "None"
    signals.append({
        "id": "depth_ladder",
        "label": "Deep Computer-Only Moves",
        "value": f"{hit_cnt} hit{'s' if hit_cnt != 1 else ''}" + (f" ({hit_str})" if comp_hits else ""),
        "level": "high" if hit_cnt >= 3 else ("warn" if hit_cnt >= 2 else "ok"),
    })

    # Signal 4: Clock-Complexity Correlation (Catches both fixed & random-delay auto-movers!)
    s4 = 0.0
    if has_clocks and rho is not None:
        if rho <= 0.04 and w_top1_pct >= 58:
            s4 = 18.0
        elif rho <= 0.14 and w_top1_pct >= 62:
            s4 = 10.0
        if s4 >= 10.0:
            fired_independent += 1
        signals.append({
            "id": "time_corr",
            "label": "Time vs Complexity",
            "value": f"ρ = {rho:+.2f} " + ("(Flat / Bot-like)" if rho <= 0.08 else "(Human-like)"),
            "level": "high" if s4 >= 16 else ("warn" if s4 >= 10 else "ok"),
        })
    else:
        signals.append({
            "id": "time_corr",
            "label": "Time vs Complexity",
            "value": "No [%clk] data in PGN",
            "level": "na",
        })
    score += s4

    # Signal 5: Robotic Cadence & Superhuman Fast-Complex Moves
    s5 = 0.0
    if has_clocks and time_cv is not None:
        if time_cv <= 0.24 and w_top1_pct >= 56:
            s5 += 15.0
        elif time_cv <= 0.34 and w_top1_pct >= 62:
            s5 += 8.0
        if fast_complex >= 4:
            s5 += 14.0
        elif fast_complex >= 2:
            s5 += 7.0
        if s5 >= 12.0:
            fired_independent += 1
        signals.append({
            "id": "cadence",
            "label": "Move Cadence & Reflex",
            "value": f"CV={time_cv:.2f} • avg {mean_t:.2f}s • {fast_complex} instant-hard",
            "level": "high" if s5 >= 15 else ("warn" if s5 >= 8 else "ok"),
        })
    else:
        signals.append({
            "id": "cadence",
            "label": "Move Cadence & Reflex",
            "value": "No [%clk] data in PGN",
            "level": "na",
        })
    score += s5

    # Signal 6: Bullet / HyperBullet Time-Scramble Invincibility
    s6 = 0.0
    if has_clocks and scramble_n >= 4:
        if scramble_top1_pct >= 82 and scramble_acpl <= 18:
            s6 = 18.0
        elif scramble_top1_pct >= 72 and scramble_acpl <= 26:
            s6 = 10.0
        if s6 >= 10.0:
            fired_independent += 1
        signals.append({
            "id": "scramble",
            "label": "Time-Scramble Resilience",
            "value": f"{scramble_n} moves • {scramble_top1_pct}% Top-1 • {scramble_acpl} ACPL",
            "level": "high" if s6 >= 16 else ("warn" if s6 >= 10 else "ok"),
        })
    elif has_clocks:
        signals.append({
            "id": "scramble",
            "label": "Time-Scramble Resilience",
            "value": "No heavy time trouble",
            "level": "ok",
        })
    score += s6

    # Signal 7: Sliding-Window Mid-Game Toggle Detector
    s7 = 0.0
    if toggle_info and toggle_info.get("jump", 0) >= 32 and toggle_info.get("winTop1", 0) >= 84:
        s7 = 16.0 if toggle_info.get("winAcpl", 99) <= 15 else 10.0
        fired_independent += 1
        signals.append({
            "id": "toggle",
            "label": "Mid-Game Engine Toggle",
            "value": f"Moves {toggle_info['startMove']}-{toggle_info['endMove']} ({toggle_info['winTop1']}% Top-1, +{toggle_info['jump']}%)",
            "level": "high" if s7 >= 15 else "warn",
        })
    score += s7

    # ---- False-Positive Shield ----
    insufficient = n < 10
    if insufficient:
        score = min(score, 34.0)
    else:
        # Never allow High Engine Probability (>=75%) on a single signal alone!
        if fired_independent <= 1:
            score = min(score, 52.0)
        elif fired_independent == 2 and not has_clocks:
            score = min(score, 74.0)

    final_score = int(max(0, min(99, round(score))))

    if insufficient:
        verdict = "Insufficient Data"
        tier = "insufficient"
    elif final_score >= 76:
        verdict = "High Engine Probability"
        tier = "high"
    elif final_score >= 54:
        verdict = "Suspicious Patterns Detected"
        tier = "suspicious"
    elif final_score >= 30:
        verdict = "Sharp / Inconclusive"
        tier = "sharp"
    else:
        verdict = "Likely Real Player"
        tier = "clean"

    if insufficient:
        confidence = "Low"
    elif has_clocks and n >= 18:
        confidence = "High"
    elif n >= 14 or (has_clocks and n >= 11):
        confidence = "Medium"
    else:
        confidence = "Low"

    return {
        "score": final_score,
        "verdict": verdict,
        "tier": tier,
        "confidence": confidence,
        "hasClocks": has_clocks,
        "nonTrivial": n,
        "weightedTop1Pct": w_top1_pct,
        "weightedTop2Pct": w_top2_pct,
        "rawTop1Pct": raw_top1_pct,
        "acpl": acpl,
        "medianCpl": median_cpl,
        "tightPct": tight_pct,
        "eloZ": elo_z,
        "timeCorr": rho,
        "timeCv": time_cv,
        "fastComplex": fast_complex,
        "computerOnlyHits": comp_hits[:6],
        "toggle": toggle_info,
        "signalsFired": fired_independent,
        "signals": signals,
        "raw": raw,
    }


@app.post("/fairplay-game")
async def fairplay_analyze_single_pgn(req: FairplayGameRequest):
    """Deep Forensic Cheat Detection for a single external PGN (streamed SSE).
    Frontend calls this sequentially for 1..10 PGNs so Render Free Tier RAM stays flat (<150MB)
    and live Bot / Game Review traffic is never blocked."""
    raw_pgn = (req.pgn or "").strip()
    if not raw_pgn:
        raise HTTPException(status_code=400, detail="Empty PGN")

    try:
        pgn_game = chess.pgn.read_game(io.StringIO(raw_pgn))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid PGN syntax: {exc}")

    if pgn_game is None:
        raise HTTPException(status_code=400, detail="Could not parse PGN")

    headers = pgn_game.headers
    white_name = str(headers.get("White") or "White").strip()[:40]
    black_name = str(headers.get("Black") or "Black").strip()[:40]
    white_elo, has_w_elo = parse_int_elo(headers.get("WhiteElo"))
    black_elo, has_b_elo = parse_int_elo(headers.get("BlackElo"))
    tc_raw = str(headers.get("TimeControl") or "").strip()
    base_sec, inc_sec, speed = parse_pgn_time_control(tc_raw)
    result_tag = str(headers.get("Result") or "*").strip()
    custom_fen = str(headers.get("FEN") or "").strip()

    board_walk = pgn_game.board()
    start_fen = board_walk.fen()
    boards: List[chess.Board] = [board_walk.copy(stack=False)]
    parsed_moves: List[chess.Move] = []
    san_moves: List[str] = []
    clk_after: List[Optional[float]] = []

    node = pgn_game
    while node.variations and len(parsed_moves) < 260:
        nxt = node.variation(0)
        mv = nxt.move
        if mv not in board_walk.legal_moves:
            break
        san = board_walk.san(mv)
        board_walk.push(mv)
        parsed_moves.append(mv)
        san_moves.append(san)
        boards.append(board_walk.copy(stack=False))
        clk_after.append(extract_clk_seconds(nxt.comment or ""))
        node = nxt

    if len(parsed_moves) < 6:
        raise HTTPException(status_code=400, detail="PGN has too few moves (minimum 6 plies)")

    # Compute exact per-ply thinking times & remaining clock BEFORE each move
    has_any_clk = sum(1 for c in clk_after if c is not None) >= 6
    if has_any_clk and base_sec <= 0:
        first_valid = next((c for c in clk_after if c is not None), 0.0)
        if first_valid > 0:
            base_sec = int(round(first_valid))
            _, _, speed = parse_pgn_time_control(f"{base_sec}+{inc_sec}")

    move_deltas: List[Optional[float]] = [None] * len(parsed_moves)
    rem_before: List[Optional[float]] = [None] * len(parsed_moves)
    prev_clk = {"w": float(base_sec) if base_sec > 0 else None, "b": float(base_sec) if base_sec > 0 else None}

    for idx, c_after in enumerate(clk_after):
        side = "w" if boards[idx].turn == chess.WHITE else "b"
        before_c = prev_clk[side]
        rem_before[idx] = before_c
        if c_after is not None:
            if before_c is not None:
                # Lichess/Chess.com: ply 0 & 1 often don't add increment or don't start clock
                eff_inc = inc_sec if idx >= 2 else 0
                delta = max(0.0, round(before_c - c_after + eff_inc, 2))
                # Cap impossible negative/pause outliers only if > base_sec + 60
                if delta <= max(180.0, base_sec + 60.0):
                    move_deltas[idx] = delta
            prev_clk[side] = c_after

    uci_all = [m.uci() for m in parsed_moves]
    opening_name, opening_plies = (
        detect_opening(uci_all) if start_fen == chess.STARTING_FEN else ("", 0)
    )

    # Adaptive speed/depth so 1..10 PGNs stay safe & fast on Render Free Tier
    if req.totalGames <= 2:
        p1_depth, p1_time, p2_depth, p2_max = 11, 0.26, 15, 6
    elif req.totalGames <= 5:
        p1_depth, p1_time, p2_depth, p2_max = 10, 0.20, 14, 4
    else:
        p1_depth, p1_time, p2_depth, p2_max = 10, 0.15, 14, 3

    async def event_stream():
        STATS["fairplayScans"] += 1
        try:
            yield f"event: parsed
data: {json.dumps({'gameIndex': req.gameIndex, 'white': white_name, 'black': black_name, 'whiteElo': white_elo, 'blackElo': black_elo, 'speed': speed, 'tc': tc_raw or (f'{base_sec}+{inc_sec}' if base_sec else '-'), 'plies': len(parsed_moves), 'hasClocks': has_any_clk, 'opening': opening_name})}

"

            async with fairplay_job_sem:
                total_plies = len(parsed_moves)
                ply_records: Dict[str, List[Dict[str, Any]]] = {"w": [], "b": []}
                ladder_candidates: List[Dict[str, Any]] = []
                last_white_cp = 20

                # ---------------- PASS 1: Filtered MultiPV=4 Sweep ----------------
                for idx in range(total_plies):
                    bd = boards[idx]
                    mv = parsed_moves[idx]
                    san = san_moves[idx]
                    side = "w" if bd.turn == chess.WHITE else "b"
                    legal_cnt = bd.legal_moves.count()

                    # Skip opening book, 1-legal-move forced positions, or utterly decided (>550cp) positions
                    in_book = idx < opening_plies
                    forced_single = legal_cnt <= 1
                    decided_garbage = abs(last_white_cp) >= 580 and idx >= 12

                    if not in_book and not forced_single and not decided_garbage:
                        ev = await eval_fairplay_multipv(
                            bd,
                            depth=p1_depth,
                            multi_pv=4,
                            time_cap=p1_time,
                        )
                        last_white_cp = ev.get("whiteCp", last_white_cp)
                        pvs = ev.get("moves") or []
                        if pvs:
                            best_cp = pvs[0]["cp"]
                            second_cp = pvs[1]["cp"] if len(pvs) > 1 else best_cp - 400
                            fourth_cp = pvs[-1]["cp"]
                            gap12 = max(0, best_cp - second_cp)
                            spread = max(0, best_cp - fourth_cp)

                            # Determine played move rank & CPL
                            played_uci = mv.uci()
                            rank = -1
                            played_cp = None
                            for r_i, item in enumerate(pvs):
                                if item["uci"] == played_uci:
                                    rank = r_i + 1
                                    played_cp = item["cp"]
                                    break

                            if played_cp is None:
                                # Quick 1-PV eval on post-move board to measure exact CPL accurately
                                bd_after = boards[idx + 1]
                                ev_after = await eval_with_stockfish(
                                    bd_after,
                                    depth=max(8, p1_depth - 2),
                                    multi_pv=1,
                                    time_cap=min(0.10, p1_time * 0.6),
                                    use_cache=True,
                                    priority=3,
                                )
                                w_after = ev_after.get("whiteCp", 0)
                                played_cp = w_after if side == "w" else -w_after

                            cpl = max(0.0, min(600.0, float(best_cp - played_cp)))

                            # Check if move is an obvious recapture on same square
                            prev_mv = parsed_moves[idx - 1] if idx > 0 else None
                            is_recapture = bool(
                                prev_mv is not None
                                and bd.is_capture(mv)
                                and mv.to_square == prev_mv.to_square
                            )
                            is_obvious_only = gap12 >= 260 and (is_recapture or bd.is_check())

                            # Complexity score [0.15 .. 1.0]
                            branch_f = min(1.0, legal_cnt / 34.0)
                            sharp_f = 1.0 if 35 <= gap12 <= 180 else (0.55 if gap12 < 35 else 0.35)
                            spread_f = min(1.0, spread / 220.0)
                            quiet_f = 0.20 if (not bd.is_capture(mv) and not bd.gives_check(mv)) else 0.0
                            complexity = max(0.15, min(1.0, 0.32 * branch_f + 0.33 * sharp_f + 0.25 * spread_f + quiet_f))
                            if is_obvious_only:
                                complexity = 0.15

                            weight = 0.25 + 2.6 * complexity
                            if abs(best_cp) >= 360:
                                weight *= 0.30

                            rec = {
                                "ply": idx + 1,
                                "moveNum": (idx // 2) + 1,
                                "side": side,
                                "san": san,
                                "uci": played_uci,
                                "rank": rank,
                                "isTop1": rank == 1,
                                "isTop2": rank in (1, 2),
                                "cpl": round(cpl, 1),
                                "complexity": round(complexity, 3),
                                "weight": round(weight, 3),
                                "gap12": gap12,
                                "deltaSec": move_deltas[idx],
                                "remSec": rem_before[idx],
                                "isRecapture": is_recapture,
                                "isQuiet": (not bd.is_capture(mv)) and (not bd.gives_check(mv)),
                            }
                            ply_records[side].append(rec)

                            # Candidate for Pass 2 Depth-Ladder (Top-1 match on complex, non-recapture move)
                            if rank == 1 and not is_obvious_only and not is_recapture and complexity >= 0.48 and abs(best_cp) < 420:
                                priority_score = complexity * (1.35 if rec["isQuiet"] else 1.0) + min(1.0, gap12 / 140.0) * 0.4
                                ladder_candidates.append({
                                    "idx": idx,
                                    "side": side,
                                    "san": san,
                                    "uci": played_uci,
                                    "moveNum": rec["moveNum"],
                                    "pScore": priority_score,
                                    "isQuiet": rec["isQuiet"],
                                })

                    pct = round(((idx + 1) / total_plies) * 84)
                    yield f"event: progress
data: {json.dumps({'gameIndex': req.gameIndex, 'ply': idx + 1, 'total': total_plies, 'pct': pct, 'san': san})}

"
                    await asyncio.sleep(0.015)

                # ---------------- PASS 2: Depth-Ladder Computer-Only Verification (d6 vs d14/15) ----------------
                ladder_candidates.sort(key=lambda x: x["pScore"], reverse=True)
                selected_ladder = ladder_candidates[:p2_max]
                comp_hits_by_side: Dict[str, List[Dict[str, Any]]] = {"w": [], "b": []}
                comp_tested_by_side = {"w": 0, "b": 0}

                for l_i, cand in enumerate(selected_ladder):
                    bd = boards[cand["idx"]]
                    sd = cand["side"]
                    comp_tested_by_side[sd] += 1
                    shallow = await eval_fairplay_multipv(bd, depth=6, multi_pv=2, time_cap=0.05)
                    deep = await eval_fairplay_multipv(bd, depth=p2_depth, multi_pv=2, time_cap=0.45)

                    sh_pvs = shallow.get("moves") or []
                    dp_pvs = deep.get("moves") or []
                    if sh_pvs and dp_pvs:
                        sh_best = sh_pvs[0]["uci"]
                        dp_best = dp_pvs[0]["uci"]
                        dp_gap = (dp_pvs[0]["cp"] - dp_pvs[1]["cp"]) if len(dp_pvs) > 1 else 200
                        # Computer-only signature: shallow depth=6 misses it, deep depth=14/15 makes it clearly #1!
                        if dp_best == cand["uci"] and sh_best != cand["uci"] and dp_gap >= 35:
                            dot = "." if sd == "w" else "..."
                            comp_hits_by_side[sd].append({
                                "ply": cand["idx"] + 1,
                                "label": f"{cand['moveNum']}{dot}{cand['san']}",
                                "gap": int(dp_gap),
                                "quiet": bool(cand["isQuiet"]),
                            })

                    pct = 84 + round(((l_i + 1) / max(1, len(selected_ladder))) * 14)
                    yield f"event: progress
data: {json.dumps({'gameIndex': req.gameIndex, 'ply': cand['idx'] + 1, 'total': total_plies, 'pct': min(98, pct), 'san': f'{cand["san"]} (Depth check)'})}

"
                    await asyncio.sleep(0.015)

                # ---------------- Assemble Raw Accumulators & Per-Side Forensic Verdicts ----------------
                scramble_thresh = 7.0 if speed == "HyperBullet" else (15.0 if speed == "Bullet" else (25.0 if speed == "Blitz" else 30.0))
                fast_hard_thresh = 0.48 if speed == "HyperBullet" else (0.85 if speed == "Bullet" else 1.40)

                sides_out: Dict[str, Any] = {}
                for sd in ("w", "b"):
                    recs = ply_records[sd]
                    n_nt = len(recs)
                    total_w = sum(r["weight"] for r in recs)
                    w_top1 = sum(r["weight"] for r in recs if r["isTop1"])
                    w_top2 = sum(r["weight"] for r in recs if r["isTop2"])
                    raw_top1 = sum(1 for r in recs if r["isTop1"])
                    cpls = [r["cpl"] for r in recs]

                    time_pairs = []
                    move_times = []
                    fast_complex = 0
                    scramble_n = 0
                    scramble_top1 = 0
                    scramble_cpl_sum = 0.0

                    for r in recs:
                        dt = r["deltaSec"]
                        rem = r["remSec"]
                        if dt is not None:
                            move_times.append(dt)
                            time_pairs.append([r["complexity"], dt])
                            if r["complexity"] >= 0.58 and not r["isRecapture"] and dt <= fast_hard_thresh and r["cpl"] <= 10.0:
                                fast_complex += 1
                            if rem is not None and rem <= scramble_thresh and dt <= 1.2:
                                scramble_n += 1
                                if r["isTop1"]:
                                    scramble_top1 += 1
                                scramble_cpl_sum += r["cpl"]

                    # Sliding 8-move toggle detector
                    toggle_info = None
                    if n_nt >= 14:
                        win_size = 8
                        best_jump = 0.0
                        for start_i in range(4, n_nt - win_size + 1):
                            prev_slice = recs[:start_i]
                            win_slice = recs[start_i:start_i + win_size]
                            prev_t1 = (sum(1 for x in prev_slice if x["isTop1"]) / len(prev_slice)) * 100.0
                            win_t1 = (sum(1 for x in win_slice if x["isTop1"]) / len(win_slice)) * 100.0
                            win_acpl = sum(x["cpl"] for x in win_slice) / len(win_slice)
                            jump = win_t1 - prev_t1
                            if jump > best_jump and win_t1 >= 84.0 and win_acpl <= 20.0:
                                best_jump = jump
                                toggle_info = {
                                    "startMove": win_slice[0]["moveNum"],
                                    "endMove": win_slice[-1]["moveNum"],
                                    "winTop1": round(win_t1, 1),
                                    "winAcpl": round(win_acpl, 1),
                                    "jump": round(jump, 1),
                                }

                    raw_acc = {
                        "nonTrivial": n_nt,
                        "totalWeight": round(total_w, 3),
                        "weightedTop1": round(w_top1, 3),
                        "weightedTop2": round(w_top2, 3),
                        "rawTop1": raw_top1,
                        "cpls": cpls,
                        "computerOnlyHits": comp_hits_by_side[sd],
                        "computerOnlyTested": comp_tested_by_side[sd],
                        "timeComplexityPairs": time_pairs,
                        "moveTimes": move_times,
                        "fastComplexCount": fast_complex,
                        "scrambleMoves": scramble_n,
                        "scrambleTop1": scramble_top1,
                        "scrambleCplSum": round(scramble_cpl_sum, 1),
                        "toggle": toggle_info,
                    }
                    sd_elo = white_elo if sd == "w" else black_elo
                    sd_has_elo = has_w_elo if sd == "w" else has_b_elo
                    sides_out[sd] = score_fairplay_side(raw_acc, speed, sd_elo, sd_has_elo)

                game_report = {
                    "gameIndex": req.gameIndex,
                    "white": white_name,
                    "black": black_name,
                    "whiteElo": white_elo,
                    "blackElo": black_elo,
                    "hasWhiteElo": has_w_elo,
                    "hasBlackElo": has_b_elo,
                    "result": result_tag,
                    "speed": speed,
                    "tc": tc_raw or (f"{base_sec}+{inc_sec}" if base_sec else "-"),
                    "baseSec": base_sec,
                    "incSec": inc_sec,
                    "opening": opening_name,
                    "totalPlies": total_plies,
                    "hasClocks": has_any_clk,
                    "sides": sides_out,
                }
                yield f"event: done
data: {json.dumps({'result': game_report})}

"
        except Exception as exc:
            yield f"event: error
data: {json.dumps({'error': str(exc)})}

"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

import asyncio
import base64
import io
import json
import math
import os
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
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:
    Image = None
    ImageDraw = None
    ImageFont = None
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
CARD_CACHE_MAX = int(os.environ.get("CARD_CACHE_MAX", "90"))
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

engine_lock = asyncio.Lock()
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
# Bounded LRU Analysis Card PNG cache (~3-4 MB max at 90 cards)
card_cache: "OrderedDict[str, bytes]" = OrderedDict()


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

    async with engine_lock:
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


async def fetch_compressed_avatar(raw_url: str) -> Optional[bytes]:
    clean_url = str(raw_url or "").strip()
    if not clean_url or len(clean_url) > 512 or not _is_allowed_avatar_url(clean_url):
        return None

    cached = avatar_cache.get(clean_url)
    if cached is not None:
        avatar_cache.move_to_end(clean_url)
        STATS["avatarCacheHits"] += 1
        return cached if cached else None

    if http_client is None:
        return None

    try:
        resp = await http_client.get(clean_url, follow_redirects=True, timeout=4.0)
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
async def avatar_json(url: str = Query(..., min_length=10, max_length=512)):
    jpeg_bytes = await fetch_compressed_avatar(url)
    if not jpeg_bytes:
        return {"ok": False, "blank": True, "dataUrl": ""}
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    return {"ok": True, "dataUrl": f"data:image/jpeg;base64,{b64}", "bytes": len(jpeg_bytes)}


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


FONT_PATHS_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
)
FONT_PATHS_REG = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)
_FONT_CACHE: Dict[Tuple[int, bool], Any] = {}


def _load_card_font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    font_obj = None
    for p in (FONT_PATHS_BOLD if bold else FONT_PATHS_REG):
        if os.path.exists(p):
            try:
                font_obj = ImageFont.truetype(p, size)
                break
            except Exception:
                pass
    if font_obj is None:
        try:
            font_obj = ImageFont.load_default(size=size)
        except Exception:
            font_obj = ImageFont.load_default()
    _FONT_CACHE[key] = font_obj
    return font_obj


def _fit_text(draw, text: str, font, max_w: int) -> str:
    s = " ".join(str(text or "").strip().split())
    if not s:
        return ""
    if draw.textlength(s, font=font) <= max_w:
        return s
    while len(s) > 1 and draw.textlength(s + "...", font=font) > max_w:
        s = s[:-1]
    return s + "..."


def _parse_counts_csv10(raw: str) -> Tuple[int, ...]:
    parts = [p.strip() for p in str(raw or "").split(",")]
    vals = []
    for i in range(10):
        try:
            vals.append(max(0, min(999, int(parts[i]))))
        except Exception:
            vals.append(0)
    return tuple(vals)


def _draw_centered_text(draw, cx: float, cy: float, text: str, font, fill: str) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((cx - tw / 2 - bbox[0], cy - th / 2 - bbox[1]), text, font=font, fill=fill)


def _draw_badge_icon(draw, cx: int, cy: int, r: int, cls_key: str, color: str) -> None:
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
    f_sym = _load_card_font(int(r * 1.22), bold=True)
    f_sym_sm = _load_card_font(int(r * 1.05), bold=True)

    if cls_key == "brilliant":
        _draw_centered_text(draw, cx, cy, "!!", f_sym_sm, "#ffffff")
    elif cls_key == "great":
        _draw_centered_text(draw, cx, cy, "!", f_sym, "#ffffff")
    elif cls_key == "inaccuracy":
        _draw_centered_text(draw, cx, cy, "?!", f_sym_sm, "#ffffff")
    elif cls_key == "mistake":
        _draw_centered_text(draw, cx, cy, "?", f_sym, "#ffffff")
    elif cls_key == "blunder":
        _draw_centered_text(draw, cx, cy, "??", f_sym_sm, "#ffffff")
    elif cls_key == "book":
        draw.polygon([(cx - 1, cy - 5), (cx - 8, cy - 6), (cx - 8, cy + 5), (cx - 1, cy + 6)], fill="#ffffff")
        draw.polygon([(cx + 1, cy - 5), (cx + 8, cy - 6), (cx + 8, cy + 5), (cx + 1, cy + 6)], fill="#ffffff")
    elif cls_key == "best":
        pts = []
        r_out = r * 0.62
        r_in = r * 0.27
        for i in range(10):
            ang = math.radians(-90 + i * 36)
            rr = r_out if i % 2 == 0 else r_in
            pts.append((cx + rr * math.cos(ang), cy + rr * math.sin(ang)))
        draw.polygon(pts, fill="#ffffff")
    elif cls_key == "excellent":
        draw.rectangle([cx - 7, cy - 1, cx - 4, cy + 6], fill="#ffffff")
        draw.rounded_rectangle([cx - 3, cy - 2, cx + 6, cy + 6], radius=2, fill="#ffffff")
        draw.polygon([(cx - 3, cy - 2), (cx, cy - 8), (cx + 3, cy - 7), (cx + 2, cy - 2)], fill="#ffffff")
    elif cls_key == "good":
        draw.line([(cx - 6, cy + 0.5), (cx - 1.5, cy + 5), (cx + 6.5, cy - 4.5)], fill="#ffffff", width=3, joint="curve")
    elif cls_key == "miss":
        o = int(r * 0.38)
        draw.line([(cx - o, cy - o), (cx + o, cy + o)], fill="#ffffff", width=3)
        draw.line([(cx + o, cy - o), (cx - o, cy + o)], fill="#ffffff", width=3)


def _paste_card_avatar(
    img,
    draw,
    cx: int,
    cy: int,
    radius: int,
    name: str,
    avatar_bytes: Optional[bytes] = None,
) -> None:
    size = radius * 2
    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as av:
                av = av.convert("RGB").resize((size, size), Image.Resampling.LANCZOS)
                mask = Image.new("L", (size, size), 0)
                ImageDraw.Draw(mask).ellipse([0, 0, size - 1, size - 1], fill=255)
                img.paste(av, (cx - radius, cy - radius), mask)
                draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline="#e5e7eb", width=2)
                return
        except Exception:
            pass
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill="#f59e0b")
    initial = (str(name or "?").strip()[:1] or "?").upper()
    f_init = _load_card_font(int(radius * 0.92), bold=True)
    _draw_centered_text(draw, cx, cy, initial, f_init, "#ffffff")


def _render_analysis_card_sync(
    w_name: str,
    b_name: str,
    w_acc: float,
    b_acc: float,
    w_perf: int,
    b_perf: int,
    opening: str,
    w_counts: Tuple[int, ...],
    b_counts: Tuple[int, ...],
    w_avatar_bytes: Optional[bytes] = None,
    b_avatar_bytes: Optional[bytes] = None,
) -> bytes:
    W, H = 540, 760
    img = Image.new("RGB", (W, H), "#ffffff")
    d = ImageDraw.Draw(img)

    f_op = _load_card_font(16, bold=True)
    f_name = _load_card_font(18, bold=True)
    f_acc_lbl = _load_card_font(15, bold=True)
    f_acc_num = _load_card_font(28, bold=True)
    f_row_lbl = _load_card_font(17, bold=True)
    f_row_cnt = _load_card_font(18, bold=True)
    f_elo_lbl = _load_card_font(18, bold=True)
    f_elo_num = _load_card_font(20, bold=True)

    # 1. Opening Header
    op_txt = _fit_text(d, opening or "Game Review", f_op, W - 44)
    _draw_centered_text(d, W / 2, 24, op_txt, f_op, "#555555")

    # 2. Player Avatars, Names & Accuracy Boxes
    left_cx = 122
    right_cx = W - 122
    _paste_card_avatar(img, d, left_cx, 72, 28, w_name, w_avatar_bytes)
    _paste_card_avatar(img, d, right_cx, 72, 28, b_name, b_avatar_bytes)

    _draw_centered_text(d, left_cx, 114, _fit_text(d, w_name or "White", f_name, 196), f_name, "#222222")
    _draw_centered_text(d, right_cx, 114, _fit_text(d, b_name or "Black", f_name, 196), f_name, "#222222")
    _draw_centered_text(d, W / 2, 108, "Accuracy", f_acc_lbl, "#888888")

    box_w, box_h = 200, 48
    wy0 = 132
    d.rounded_rectangle([22, wy0, 22 + box_w, wy0 + box_h], radius=11, fill="#f3f4f6", outline="#d1d5db", width=2)
    _draw_centered_text(d, 22 + box_w / 2, wy0 + box_h / 2, f"{max(0.0, min(100.0, float(w_acc))):.1f}", f_acc_num, "#111111")

    d.rounded_rectangle([W - 22 - box_w, wy0, W - 22, wy0 + box_h], radius=11, fill="#262626")
    _draw_centered_text(d, W - 22 - box_w / 2, wy0 + box_h / 2, f"{max(0.0, min(100.0, float(b_acc))):.1f}", f_acc_num, "#ffffff")

    # 3. All 10 Move Classification Rows (Chess.com Light Review Card Layout)
    rows_meta = (
        ("brilliant",  "Brilliant",  "#1baca6"),
        ("great",      "Great",      "#5c8bb0"),
        ("book",       "Book",       "#a88865"),
        ("best",       "Best",       "#81b64c"),
        ("excellent",  "Excellent",  "#96bc4b"),
        ("good",       "Good",       "#96af8b"),
        ("inaccuracy", "Inaccuracy", "#f7c631"),
        ("mistake",    "Mistake",    "#e58f2a"),
        ("miss",       "Miss",       "#ee6b5b"),
        ("blunder",    "Blunder",    "#ca3431"),
    )

    row_y = 196
    row_h = 43
    row_gap = 6
    w_cnt_x = 342
    badge_x = 408
    b_cnt_x = 474

    for idx, (cls_key, label, col) in enumerate(rows_meta):
        y0 = row_y + idx * (row_h + row_gap)
        y1 = y0 + row_h
        cy = (y0 + y1) // 2
        wc = int(w_counts[idx]) if idx < len(w_counts) else 0
        bc = int(b_counts[idx]) if idx < len(b_counts) else 0

        d.rounded_rectangle([22, y0, W - 22, y1], radius=10, fill="#f7f8fa", outline="#eceef2", width=1)
        lbl_col = "#222222" if (wc + bc) > 0 else "#888888"
        d.text((38, cy - 10), label, font=f_row_lbl, fill=lbl_col)

        _draw_centered_text(d, w_cnt_x, cy, str(wc), f_row_cnt, col if wc > 0 else "#b5b8c0")
        _draw_badge_icon(d, badge_x, cy, 14, cls_key, col)
        _draw_centered_text(d, b_cnt_x, cy, str(bc), f_row_cnt, col if bc > 0 else "#b5b8c0")

    # 4. Bottom Game Rating Row
    bot_top = row_y + len(rows_meta) * (row_h + row_gap) + 8
    d.line([(22, bot_top), (W - 22, bot_top)], fill="#eceef2", width=2)
    rat_cy = bot_top + 34
    d.text((32, rat_cy - 11), "Game Rating", font=f_elo_lbl, fill="#333333")

    elo_w, elo_h = 84, 38
    wx0 = 324
    bx0 = W - 22 - elo_w
    d.rounded_rectangle([wx0, rat_cy - elo_h // 2, wx0 + elo_w, rat_cy + elo_h // 2], radius=10, fill="#f3f4f6", outline="#d1d5db", width=2)
    _draw_centered_text(d, wx0 + elo_w / 2, rat_cy, str(int(w_perf)), f_elo_num, "#111111")

    d.rounded_rectangle([bx0, rat_cy - elo_h // 2, bx0 + elo_w, rat_cy + elo_h // 2], radius=10, fill="#262626")
    _draw_centered_text(d, bx0 + elo_w / 2, rat_cy, str(int(b_perf)), f_elo_num, "#ffffff")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


@app.api_route("/analysis-card", methods=["GET", "HEAD"])
async def analysis_card_png(
    wn: str = Query("White", max_length=40),
    bn: str = Query("Black", max_length=40),
    wa: float = Query(0.0, ge=0.0, le=100.0),
    ba: float = Query(0.0, ge=0.0, le=100.0),
    wp: int = Query(1500, ge=100, le=3500),
    bp: int = Query(1500, ge=100, le=3500),
    op: str = Query("", max_length=90),
    wc: str = Query("0,0,0,0,0,0,0,0,0,0", max_length=48),
    bc: str = Query("0,0,0,0,0,0,0,0,0,0", max_length=48),
    wpf: str = Query("", max_length=360),
    bpf: str = Query("", max_length=360),
    v: str = Query("2", max_length=8),
):
    if Image is None or ImageDraw is None:
        raise HTTPException(status_code=503, detail="Pillow not installed")

    cache_key = f"{v}|{wn}|{bn}|{wa:.1f}|{ba:.1f}|{wp}|{bp}|{op}|{wc}|{bc}|{wpf}|{bpf}"
    png = card_cache.get(cache_key)
    if png is None:
        w_av, b_av = await asyncio.gather(
            fetch_compressed_avatar(wpf) if wpf else asyncio.sleep(0, result=None),
            fetch_compressed_avatar(bpf) if bpf else asyncio.sleep(0, result=None),
        )
        png = await asyncio.to_thread(
            _render_analysis_card_sync,
            wn, bn, wa, ba, wp, bp, op,
            _parse_counts_csv10(wc),
            _parse_counts_csv10(bc),
            w_av,
            b_av,
        )
        card_cache[cache_key] = png
        card_cache.move_to_end(cache_key)
        while len(card_cache) > CARD_CACHE_MAX:
            card_cache.popitem(last=False)
    else:
        card_cache.move_to_end(cache_key)

    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Content-Length": str(len(png)),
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

    ev = await eval_with_stockfish(board, depth=target_d, multi_pv=1, time_cap=0.60, use_cache=False)
    if mongo_ready and can_use_position_cache(board):
        key = board_epd_key(board)
        if key in fen_cache:
            asyncio.create_task(mongo_save_entries_bg([(key, dict(fen_cache[key]))]))
    return format_eval_resp(ev)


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
                payload = {
                    "ply": ply,
                    "total": total_positions - 1,
                    "pct": pct,
                    "san": san_moves[ply - 1] if ply > 0 else "",
                    "mover": mover,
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

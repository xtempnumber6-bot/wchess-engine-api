import asyncio
import json
import math
import os
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

import chess
import chess.engine
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from openings_book import EXTRA_OPENINGS, start_lichess_loader

# ---------------------------------------------------------------------------
# W Chess — Native Stockfish 19 NNUE Game Review & Branch Eval Server
# Designed for Render Free Tier (512 MB RAM, 0.1 CPU) with Lichess Cloud Eval
# Hybrid + MultiPV=2 + SEE Net-Sacrifice Brilliant Detector + Lichess Harmonic
# Volatility-Weighted Accuracy.
# ---------------------------------------------------------------------------

STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH") or shutil.which("stockfish") or "/usr/local/bin/stockfish"
ENGINE_THREADS = int(os.environ.get("SF_THREADS", "1"))
ENGINE_HASH_MB = int(os.environ.get("SF_HASH_MB", "32"))
USE_LICHESS_CLOUD = os.environ.get("USE_LICHESS_CLOUD", "1") == "1"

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
# FastAPI App + Persistent Stockfish Manager
# ---------------------------------------------------------------------------

app = FastAPI(title="W Chess Stockfish Engine API", version="1.0.0")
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
    "engineEvals": 0,
    "queueWaiting": 0,
}

engine_lock = asyncio.Lock()
engine_transport = None
engine_instance: Optional[chess.engine.UciProtocol] = None
engine_name = "Stockfish"
http_client: Optional[httpx.AsyncClient] = None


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
        timeout=httpx.Timeout(1.6, connect=1.0),
        headers={"User-Agent": "WChess-Engine-API/1.0"},
    )
    async with engine_lock:
        try:
            await ensure_engine()
        except Exception as exc:
            print(f"[startup] engine init warning: {exc}")
    start_lichess_loader(OPENINGS)

@app.on_event("shutdown")
async def on_shutdown():
    global engine_instance, http_client
    if engine_instance is not None:
        try:
            await engine_instance.quit()
        except Exception:
            pass
        engine_instance = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None


# ---------------------------------------------------------------------------
# Chess Evaluation & Classification Math (Lichess + Chess.com MultiPV/SEE)
# ---------------------------------------------------------------------------

def detect_opening(moves: List[str]) -> str:
    joined = " ".join(moves)
    best_name = ""
    best_len = 0
    for prefix, name in list(OPENINGS):
        if (joined == prefix or joined.startswith(prefix + " ")) and len(prefix) > best_len:
            best_name = name
            best_len = len(prefix)
    return best_name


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

        # Pick least valuable legal attacker on sq
        chosen_move = None
        chosen_val = 999
        for from_sq in attackers:
            p = sim.piece_at(from_sq)
            if p is None:
                continue
            pv = PIECE_VAL.get(p.piece_type, 0)
            if pv >= chosen_val:
                continue
            # Handle promotion if pawn reaches back rank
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

        # If King took and opponent can still capture, king capture wouldn't be legal anyway
        if len(gains) >= 12:
            break

    if not gains:
        return 0

    # Minimax backwards through the exchange sequence
    for i in range(len(gains) - 2, -1, -1):
        gains[i] = max(0, gains[i] - gains[i + 1])

    return max(0, gains[0])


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
        # Window around ply for volatility (standard deviation of White win%)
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


def is_true_brilliant_sacrifice(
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
) -> bool:
    """
    Strict 5-Gate Chess.com-style SEE Net-Sacrifice Brilliant Detector.
    Eliminates false positives like Nxc6/Bxc6 equal trades, already-winning fluff,
    and already-hanging desperado noise.
    """
    # Gate 1: Soundness (must be top or near-top move, and not losing after)
    if not (is_best or wp_loss <= 2.0):
        return False
    if wp_after < 50.0:
        return False

    # Gate 2: Competitive position (no fake brilliants when already crushing +6 or up a queen)
    w_mat, b_mat = board_material(board_before)
    mat_diff_mover = (w_mat - b_mat) if mover_color == chess.WHITE else (b_mat - w_mat)
    if wp_before >= 88.0 and not is_forced_mate:
        return False
    if mat_diff_mover >= 5 and not is_forced_mate:
        return False

    # Gate 3: Ignore promotions & equal/profitable captures (e.g. Bxc6 capturing Knight=3)
    moved_piece = board_before.piece_at(move.from_square)
    if moved_piece is None or move.promotion is not None:
        return False
    moved_val = PIECE_VAL.get(moved_piece.piece_type, 0)
    if captured_val >= moved_val and captured_val >= 3:
        return False

    enemy_color = not mover_color

    # Gate 4: True NET material sacrifice via Static Exchange Evaluation (SEE)
    # Check moved piece OR another newly-offered non-pawn piece of mover
    offered_net_sac = False

    # 4a. Did the moved piece itself step into a net material loss?
    if moved_val >= 3:
        gain_on_dest = see_capture_gain(board_after, move.to_square, enemy_color)
        if gain_on_dest - captured_val >= 2:
            offered_net_sac = True

    # 4b. Or did mover deliberately leave/expose another non-pawn piece en prise?
    if not offered_net_sac:
        for ptype in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
            for sq in board_after.pieces(ptype, mover_color):
                if sq == move.to_square:
                    continue
                gain_after = see_capture_gain(board_after, sq, enemy_color)
                if gain_after - captured_val < 2:
                    continue
                # Must either be newly exposed (gain increased) OR stayed hanging while mover played sharp winning shot
                gain_before = see_capture_gain(board_before, sq, enemy_color) if board_before.piece_at(sq) else 0
                if gain_after > gain_before or (gain_after >= 3 and (wp_second_gap is None or wp_second_gap >= 6.0)):
                    offered_net_sac = True
                    break
            if offered_net_sac:
                break

    if not offered_net_sac:
        return False

    # Gate 5: Filter out simple mutual counter-attacks (desperado) where mover left an enemy
    # piece of equal/higher value hanging and quiet alternatives were just as good.
    if wp_second_gap is not None and wp_second_gap < 3.5 and not is_forced_mate:
        return False

    return True


# ---------------------------------------------------------------------------
# Lichess Cloud Eval + Stockfish 19 MultiPV=2 Evaluation Helpers
# ---------------------------------------------------------------------------

async def fetch_lichess_cloud(fen: str, multi_pv: int = 2) -> Optional[Dict[str, Any]]:
    if not USE_LICHESS_CLOUD or http_client is None:
        return None
    try:
        resp = await http_client.get(
            "https://lichess.org/api/cloud-eval",
            params={"fen": fen, "multiPv": multi_pv},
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
        return {
            "whiteCp": top["whiteCp"],
            "whiteMate": top["whiteMate"],
            "bestMove": top["bestMove"],
            "pv": top["pv"],
            "secondCp": second["whiteCp"] if second else None,
            "secondMate": second["whiteMate"] if second else None,
            "depth": int(data.get("depth", 30)),
            "source": "cloud",
        }
    except Exception:
        return None


async def eval_with_stockfish(
    board: chess.Board,
    depth: int = 14,
    multi_pv: int = 2,
    time_cap: float = 0.85,
) -> Dict[str, Any]:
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
    if board.is_stalemate() or board.is_insufficient_material():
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

    return {
        "whiteCp": top["whiteCp"],
        "whiteMate": top["whiteMate"],
        "bestMove": top["bestMove"],
        "pv": top["pv"],
        "secondCp": second["whiteCp"] if second else None,
        "secondMate": second["whiteMate"] if second else None,
        "depth": top["depth"],
        "source": "stockfish",
    }


def build_final_report(
    game_id: str,
    start_fen: str,
    boards: List[chess.Board],
    parsed_moves: List[chess.Move],
    san_moves: List[str],
    evals: List[Dict[str, Any]],
    depth: int,
) -> Dict[str, Any]:
    uci_moves = [m.uci() for m in parsed_moves]
    opening = detect_opening(uci_moves) if start_fen == chess.STARTING_FEN else ""

    counts = {
        "w": {k: 0 for k in CLS_ORDER},
        "b": {k: 0 for k in CLS_ORDER},
    }
    win_probs_white = [win_prob_white(ev["whiteCp"], ev["whiteMate"]) for ev in evals]
    move_details: List[Dict[str, Any]] = []
    acc_entries: List[Tuple[int, str, float]] = []
    phase_acc: Dict[str, Dict[str, List[float]]] = {
        "opening": {"w": [], "b": []},
        "middlegame": {"w": [], "b": []},
        "endgame": {"w": [], "b": []},
    }

    total_plies = len(parsed_moves)
    prev_capture_sq: Optional[chess.Square] = None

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

        best_before = before.get("bestMove") or ""
        is_best = bool(best_before and uci[:4] == best_before[:4])

        after_mate = after.get("whiteMate")
        before_mate = before.get("whiteMate")
        is_forced_mate = (
            after_mate is not None
            and ((mover == "w" and after_mate > 0) or (mover == "b" and after_mate < 0))
        )
        found_new_mate = is_forced_mate and not (
            before_mate is not None
            and ((mover == "w" and before_mate > 0) or (mover == "b" and before_mate < 0))
        )

        # Classification Hierarchy
        cls = "good"
        if ply <= 12 and wp_loss <= 3.5 and opening and before.get("source") == "cloud":
            cls = "book"
        elif ply <= 8 and wp_loss <= 3.5 and opening:
            cls = "book"
        elif ply > 4 and is_true_brilliant_sacrifice(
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
        ):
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

        # Clean Coach Explanation
        eval_str = format_eval_text(after["whiteCp"], after["whiteMate"])
        if cls == "book" and opening:
            coach_msg = f"{opening}."
        elif cls == "brilliant":
            coach_msg = f"Brilliant sacrifice! ({eval_str})"
        elif cls == "great":
            coach_msg = f"Great find — the only strong move here! ({eval_str})"
        elif cls == "miss":
            coach_msg = f"Missed a winning chance. Better was {best_before or 'the top line'}."
        elif cls in ("blunder", "mistake", "inaccuracy") and best_before and not is_best:
            coach_msg = f"{cls.capitalize()}. Better was {best_before}."
        elif cls == "best":
            coach_msg = f"Best move ({eval_str})."
        else:
            coach_msg = CLS_DESC[cls]

        # Compact per-eval payload for frontend + DB storage
        ev_before_clean = {
            "whiteCp": before["whiteCp"],
            "whiteMate": before["whiteMate"],
            "bestMove": best_before,
            "pv": before.get("pv", ""),
            "depth": before.get("depth", depth),
        }
        ev_after_clean = {
            "whiteCp": after["whiteCp"],
            "whiteMate": after["whiteMate"],
            "bestMove": after.get("bestMove", ""),
            "pv": after.get("pv", ""),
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
                "pvBefore": before.get("pv", ""),
                "coachMsg": coach_msg,
            }
        )

    w_acc = compute_lichess_accuracy(win_probs_white, acc_entries, "w")
    b_acc = compute_lichess_accuracy(win_probs_white, acc_entries, "b")

    def est_elo(acc: float) -> int:
        return max(400, min(3000, round(450 + 2350 * ((acc / 100.0) ** 1.85))))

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
            "pv": ev.get("pv", ""),
            "depth": ev.get("depth", depth),
        }
        for ev in evals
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
        "evals": clean_evals,
        "moveDetails": move_details,
        "counts": counts,
        "whiteAcc": w_acc,
        "blackAcc": b_acc,
        "whiteElo": est_elo(w_acc),
        "blackElo": est_elo(b_acc),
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
        "threads": ENGINE_THREADS,
        "hashMb": ENGINE_HASH_MB,
        "uptimeSec": int(time.time() - START_TIME),
        "openingsLoaded": len(OPENINGS),
        **STATS,
    }


@app.post("/eval")
async def eval_single_fen(req: EvalFenRequest):
    try:
        board = chess.Board(req.fen)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid FEN")

    STATS["totalBranchEvals"] += 1
    cloud = await fetch_lichess_cloud(board.fen(), multi_pv=1)
    if cloud:
        return {
            "whiteCp": cloud["whiteCp"],
            "whiteMate": cloud["whiteMate"],
            "bestMove": cloud["bestMove"],
            "pv": cloud["pv"],
            "depth": cloud["depth"],
            "source": "cloud",
        }

    ev = await eval_with_stockfish(board, depth=min(req.depth, 15), multi_pv=1, time_cap=0.65)
    return {
        "whiteCp": ev["whiteCp"],
        "whiteMate": ev["whiteMate"],
        "bestMove": ev["bestMove"],
        "pv": ev["pv"],
        "depth": ev["depth"],
        "source": ev["source"],
    }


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

    boards: List[chess.Board] = [cur_board.copy(stack=False)]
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
            boards.append(cur_board.copy(stack=False))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid move at ply {idx + 1}: {exc}")

    target_depth = min(max(req.depth, 12), 17)
    per_ply_time = 0.80 if target_depth <= 14 else 1.45

    async def event_stream():
        STATS["queueWaiting"] += 1
        try:
            total_positions = len(boards)
            evals: List[Dict[str, Any]] = []
            consecutive_cloud_misses = 0

            for ply, bd in enumerate(boards):
                ev = None
                if USE_LICHESS_CLOUD and consecutive_cloud_misses < 3 and ply <= 34:
                    ev = await fetch_lichess_cloud(bd.fen(), multi_pv=2)
                    if ev is None:
                        consecutive_cloud_misses += 1
                    else:
                        consecutive_cloud_misses = 0

                if ev is None:
                    ev = await eval_with_stockfish(
                        bd,
                        depth=target_depth,
                        multi_pv=2,
                        time_cap=per_ply_time,
                    )

                evals.append(ev)
                pct = round(((ply + 1) / total_positions) * 100)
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

            report = build_final_report(
                game_id=req.gameId,
                start_fen=start_fen,
                boards=boards,
                parsed_moves=parsed_moves,
                san_moves=san_moves,
                evals=evals,
                depth=target_depth,
            )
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

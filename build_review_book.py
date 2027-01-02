"""Build the review-only extension. See OPENINGS.md for inputs and licenses."""
import csv
import gzip
import json
import re
import sys
from collections import Counter
from pathlib import Path

import chess
from openings_book import load_book


def named_positions(lichess, eco, positions):
    def add(moves, name, fen=None):
        board = chess.Board()
        for token in re.sub(r"\d+\.+", "", moves).split():
            board.push_san(token)
            record = positions.setdefault(board.epd(), [board.ply(), ""])
            record[0] = min(board.ply(), record[0])
        if fen and board.epd() != chess.Board(fen).epd():
            raise ValueError(f"Wrong final position for {moves}")
        if not record[1] and record[0] == board.ply():
            record[1] = name.strip()

    for volume in "abcde":
        with (lichess / f"{volume}.tsv").open(encoding="utf8") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                add(row["pgn"], row["name"])
    for volume in "ABCDE":
        data = json.loads((eco / f"eco{volume}.json").read_bytes())
        for fen, row in data.items():
            add(row["moves"], row["name"], fen)


def master_continuations(root, positions):
    # Only aggregate move frequencies. No player, game or individual result data.
    common = {}
    board = chess.Board()

    def visit(prefix, suffixes=None):
        ply = len(prefix)
        if ply >= 10:
            return
        if suffixes is None:
            # Chess Mangrove shards by FNV-1a of the space-separated SAN prefix.
            h = 2166136261
            for byte in " ".join(prefix).encode():
                h = ((h ^ byte) * 16777619) & 0xffffffff
            key = f"{h:08x}"
            file = Path(key[:2], key + ".json")
            branch = root / "n" / file
            data = json.loads((branch if branch.exists() else root / "l" / file).read_bytes())
            if data["p"] != ply:
                raise ValueError(f"Invalid master game prefix {prefix}")
            if "g" in data:
                suffixes = [row[9].split()[:10-ply] for row in data["g"]]
            else:
                counts = {row[0]: row[1] for row in data["next"]}
                total = data["total"]
        if suffixes is not None:
            counts = Counter(line[0] for line in suffixes if line)
            total = len(suffixes)
        for san, count in counts.items():
            if count < 25:
                continue
            board.push_san(san)
            epd = board.epd()
            if count * 50 >= total and epd not in positions and not board.is_repetition(2):
                common[epd] = min(common.get(epd, ply+1), ply+1)
            rest = None if suffixes is None else [line[1:] for line in suffixes if line and line[0] == san]
            visit(prefix + [san], rest)
            board.pop()

    visit([])
    return common


def build(lichess, eco, masters):
    _, base = load_book()
    positions = {key: list(row) for key, row in base.items()}
    named_positions(lichess, eco, positions)
    extra = {k: v for k, v in positions.items() if v != base.get(k)}
    common = master_continuations(masters, positions)
    names = sum(bool(name) for _, name in positions.values())
    if names < 12000 or len(common) < 1000:
        raise ValueError("Incomplete review book")
    raw = json.dumps([extra, common], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    Path(__file__).with_name("review_openings.json.gz").write_bytes(gzip.compress(raw.encode(), mtime=0))
    print(f"{names} named positions, {len(positions)} theory positions, {len(common)} common continuations")


if __name__ == "__main__":
    build(*map(Path, sys.argv[1:]))

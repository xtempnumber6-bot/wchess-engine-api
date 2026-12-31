"""Rebuild with python build_puzzles.py path/to/puzzles (see PUZZLES.md)."""
import collections
import csv
import json
from pathlib import Path
import sys
import zipfile

import chess


def build(folder):
    batches = collections.defaultdict(list)
    seen = set()
    with zipfile.ZipFile("tactics.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        counts = collections.Counter()

        def flush(level):
            archive.writestr(f"{level}-{counts[level] // 256}", json.dumps(batches[level]))
            counts[level] += len(batches[level])
            batches[level].clear()

        for phase in ("opening", "middlegame", "endgame"):
            with (folder / (phase + ".csv")).open() as file:
                for row in csv.DictReader(file):
                    if int(row["Popularity"]) < 90 or int(row["NbPlays"]) < 100:
                        continue
                    moves = row["Moves"].split()
                    board = chess.Board(row["FEN"])
                    if not board.is_valid() or len(moves) < 2 or len(moves) % 2:
                        continue
                    board.push_uci(moves[0])
                    fen = board.fen()
                    if fen in seen:
                        continue
                    for move in moves[1:]:
                        board.push_uci(move)
                    seen.add(fen)
                    rating = int(row["Rating"])
                    level = rating // 100 * 100
                    batches[level].append([row["PuzzleId"], rating, fen, moves, row["Themes"]])
                    if len(batches[level]) == 256:
                        flush(level)
        for level in sorted(batches):
            if batches[level]:
                flush(level)
        archive.writestr("counts", json.dumps(counts))
        print(sum(counts.values()),counts)


if __name__ == "__main__":
    build(Path(sys.argv[1]))

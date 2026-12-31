# W Chess tactics

The puzzles are Lichess data released under CC0, from https://database.lichess.org/#puzzles.
The three CSV files are mirrored at https://github.com/kelvindo/lichess_puzzles/tree/fe007dc16c8127b6ef46b13c535fea1ad2baaea9/puzzles.
Only puzzle data is used. No upstream application code is included.

Run `python build_puzzles.py /path/to/puzzles` with python-chess installed. The included
tactics.zip contains 177,437 unique playable positions. The builder applies the first
move, verifies each remaining move, and requires popularity >= 90 and at least 100 plays.
The server reads 256-row chunks on demand. Keep the archive stable during ongoing races.
Run `python -m unittest test_groups test_puzzles` with mongomock installed for local tests.

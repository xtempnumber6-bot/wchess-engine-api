# Review opening data

The live bot keeps its original repertoire in `openings.json.gz`. Game Review adds
`review_openings.json.gz` at startup. It needs no outbound API request or player data.

The extension uses the following sources, in priority order after the original book.

* [Lichess chess-openings](https://github.com/lichess-org/chess-openings/tree/896dc2459a3729ebd4e1219404c5ae2e576ffee1), CC0, A–E TSV files.
* [JeffML/eco.json](https://github.com/JeffML/eco.json/tree/36cfd9227f553dec1d39ee20fa0775eea8f8e165), MIT, see LICENSE-eco.json.txt. The builder replays the five ECO volumes and verifies each final position against its FEN. Intermediate positions are derived from legal moves.
* [Chess Mangrove Masters](https://github.com/Stravix86/chess-mangrove-masters/tree/f793bd483b6841541dbf4c23c6d66d8c1e4677a5), aggregate opening frequencies from PGN Mentor and Lichess Elite. Only board positions and ply numbers are retained. This snapshot covers 2,207,769 games.

For the first five full moves, a missing position can extend a recognized line when
at least 25 games followed that move order and the continuation appeared in at least
2% of games from its parent. This fallback never supplies an invented variation name.
An unknown position stops consecutive book credit. Repetitions stop the search.

To rebuild, check out the three linked revisions, install requirements.txt, and run

```sh
python build_review_book.py /path/to/chess-openings /path/to/eco.json /path/to/chess-mangrove-masters
python -m unittest test_opening_review test_review
```

Increment `BOOK_EDITION` when publishing a changed index or opening policy so fresh PGN
requests use the updated book. Existing shared links continue pointing to their saved reports.

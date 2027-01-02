# Render review workers

A single Docker service works on its own. To share full game reviews, deploy the
same revision on additional Render web services you control. Use services
permitted under your hosting plan. Each service must have its own public Render
URL. Replicas behind a single URL count as one service.

## Connect a service

1. Deploy the primary first. Leave its existing URL and environment settings in place.
2. In Render, use New → Web Service and select this repository, branch `main`,
   runtime Docker. The optional `render.yaml` Blueprint creates one new web service.
   Use the same region as the primary if possible.
3. Set `MONGODB_URI` in Render and set `MONGODB_DB` to the primary database name
   (default `wchess_engine`). The database must allow connections from the new service.
   Use a dedicated MongoDB user with read/write access limited to `engine_nodes`
   and `fen_cache` for position workers. A service that also handles Mini App
   failover reviews needs read/write and index access to `pgnReviews`.
   Only the Telegram coordinator needs `analystReviews` access.
   Keep credentials out of Git. Workers do not require the bot token or archive key.
4. Render supplies `RENDER_EXTERNAL_URL` automatically. Use one Uvicorn process per
   service. Each service registers on startup and refreshes its heartbeat every
   25 seconds. No external keep-alive requests run in the background.
5. Check `/health` for `engineReady`, `mongoReady` and `pool.registered`. Allow a
   heartbeat cycle, then run `/status` in the bot while the primary is up. Confirm
   the new count before testing an outage. This also saves backup addresses for
   new devices. The Mini App refreshes the list on analysis requests.
6. Run a new game review. `pool.remotePositions` on the coordinator counts
   completed remote evaluations. A fully cached review may need no workers.

## Review depth

Check `/health` for `reviewDepth: 19` and `criticalDepth: 21`. Each full review
starts at D19. The first pass flags provisional Mistake, Blunder, Miss, Great
and Brilliant moves, changes in forced mate, win probability swings of at
least 10 percentage points and close calls around the Great and Mistake
thresholds. The second pass checks the positions before and
after each flagged move at D21. Shared positions are checked once. Exact endings
and sufficiently deep cached results are reused. Live bot moves retain priority.

During the second pass, SSE `critical` events count completed positions. Use the
final `done` report for grades and accuracy. Its `depth` remains 19, `criticalPlies`
lists the flagged moves starting at 1, and `evals` contains the actual depth for
each board starting at 0. An empty list means the first pass found no critical
moves. Older D19 workers can still help with the first pass during deployment.

## Imported PGNs

Mini App pastes and Telegram `/analyst` in groups and DMs share completed
reports in `pgnReviews`. A match requires the same legal mainline, starting
FEN, player ratings, mode, depth profile and grading version. Bump
`GRADING_VERSION` when changing the grading rules. The cache excludes player
names, chat identifiers and PGN comments. The private Telegram job stores its
own display data and a reference to the shared report.

The first completed report wins for seven days. A repeat request does not
extend the expiry. MongoDB deletes old entries via the `expires` TTL index.
Both import paths check expiry on read. Only completed reviews are stored.
If the cache is unavailable, the Mini App can still run a fresh review.
Telegram jobs require their private MongoDB storage. Native game reviews
keep their existing per-match storage and quota rules.

Check `/health` for `pgnCacheDays: 7` and `mongoReady: true`. To verify writes,
paste the same PGN twice at the same mode. The second `/analyze` stream should
return a single `done` event with `cached: true`.

## Move grading

The coordinator returns `gradingVersion: 2` in health, progress and review
data. Win chance is measured from the mover's side. Loss is the positive
difference between win chance before and after the move in percentage points.
A forced move, checkmate or either of two exactly tied top engine moves
receives zero loss.

- A routine recapture or clean material gain can be Best. Great requires a
  non-routine top move and a gap of at least 8 points to the next choice.
- Brilliant requires a legal sacrifice and a sound continuation. In an already
  winning position, the next choice must give up the win. A pawn check can
  qualify when the pawn is lost, taking it is forced or declining allows mate,
  and only the checking move preserves the win. Stockfish checks the acceptance
  even when the opponent declined in the game.
- Losses of 5, 8 and 25 points normally mark Inaccuracy, Mistake and Blunder.
  A winning chance that falls back to roughly even can be a Miss. Allowing
  forced mate or losing a piece after recaptures can raise the severity.

## Availability

The database is the trust boundary. All members with access to the pool collection
can sign worker requests. Do not enroll untrusted services. The registry signing key
is created once within MongoDB. Only signed requests and replies are accepted on
the internal evaluation route. Peer URLs must be HTTPS Render origins.

The coordinator checks terminal positions, cache, tablebase and cloud results
before dispatching searches. Each search uses the original starting position and
move prefix. Only the coordinator combines ordered results and grades the game.
A failed worker drops out of the current job and its unfinished position is
requeued. The health count uses heartbeats from the last 75 seconds. The bot's
status command probes the saved services directly. Sleeping services may need a
cold start. Recently seen addresses are remembered for up to a day for wake-up.

If the coordinator disconnects, the Mini App retries the same review against a
previously discovered backup. It can reuse saved evaluations. Work since the last
checkpoint may repeat. Each host is tried once. The app needs at least one reachable
engine and the initial backup list must have been saved before the outage. The
failover paths cover reviews, variation evaluations and post-game quick scans.
Archive, groups and puzzle operations remain on their original trusted service.

Set `WCHESS_POOL=0` to disable membership. Remove decommissioned services from
`engine_nodes` by URL after shutdown and refresh the primary and bot directory
before releasing a hostname. Never delete the signing key while nodes are running.

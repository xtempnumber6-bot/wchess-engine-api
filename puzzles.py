"""Server-validated tactics and two-player races for the private TG Cloud bridge."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path
import secrets
import time
import zipfile

import chess
from pymongo import ReturnDocument

FILE = Path(__file__).with_name("tactics.zip")
ARCHIVE = zipfile.ZipFile(FILE)
COUNTS = {int(k): v for k, v in json.loads(ARCHIVE.read("counts")).items()}
DURATION = 90_000
_initialized = False


@lru_cache(maxsize=24)
def chunk(level, index):
    return json.loads(ARCHIVE.read(f"{level}-{index}"))


def puzzle(key):
    level, index = key
    return chunk(level, index // 256)[index % 256]


def pick(rating, exclude):
    center = min(1900, max(800, rating // 100 * 100))
    levels = [n for n in COUNTS if abs(n-center) <= 100]
    while True:
        level = secrets.choice(levels)
        key = [level, secrets.randbelow(COUNTS[level])]
        if key not in exclude:
            return key


def position(key, step):
    pid, rating, fen, line, _ = puzzle(key)
    board = chess.Board(fen)
    for move in line[1:step]:
        board.push_uci(move)
    return board, dict(id=pid, rating=rating, fen=board.fen(), last=line[step-1], step=step)


def check(key, step, move):
    board, _ = position(key, step)
    _, _, _, line, themes = puzzle(key)
    correct = move == line[step]
    if move != "skip":
        try:
            board.push_uci(move)
        except ValueError:
            return None
        correct = correct or board.is_checkmate()
    done = not correct or step+1 == len(line) or board.is_checkmate()
    return dict(correct=correct, done=done, themes=themes,
                solution=line[step:], reply=line[step+1] if correct and not done else "")


def stats(row):
    return dict(rating=row.get("rating", 1200), solved=row.get("solved", 0),
                attempts=row.get("attempts", 0), total=sum(COUNTS.values()))


def solo(players, data):
    uid = data["uid"]
    row = players.find_one({"_id": uid}) or {}
    if not row.get("key"):
        row = players.find_one_and_update(
            {"_id": uid}, {"$setOnInsert": {"key": pick(1200, []), "step": 1, "rating": 1200,
                                            "version": 1, "recent": []}},
            upsert=True, return_document=ReturnDocument.AFTER)
    feedback = None
    if data["action"] == "move":
        if data["version"] != row["version"]:
            return dict(error="Position changed. Resume the puzzle.")
        feedback = check(row["key"], row["step"], data["move"])
        if not feedback:
            return dict(error="Illegal move.")
        patch = {"$inc": {"version": 1}}
        if feedback["done"]:
            recent = (row["recent"] + [row["key"]])[-100:]
            rating = row["rating"]
            expected = 1 / (1 + 10 ** ((puzzle(row["key"])[1]-rating)/400))
            change = round(32*(int(feedback["correct"])-expected))
            new = min(3200, max(100, rating+change))
            feedback["delta"] = new-rating
            patch["$set"] = dict(rating=new, recent=recent, step=1, key=pick(new, recent))
            patch["$inc"].update(attempts=1, solved=int(feedback["correct"]))
        else:
            patch["$inc"]["step"] = 2
            feedback = dict(correct=True, done=False, reply=feedback["reply"])
        row = players.find_one_and_update({"_id": uid, "version": row["version"]}, patch,
                                          return_document=ReturnDocument.AFTER)
        if not row:
            return dict(error="Position changed. Resume the puzzle.")
    return dict(**stats(row), version=row["version"], position=position(row["key"], row["step"])[1],
                feedback=feedback)


def race(rooms, data):
    uid, action = data["uid"], data["action"]
    now = int(time.time()*1000)
    user = dict(uid=uid, name=data["name"], score=0, index=0, step=1, version=1)
    code = data.get("code", "")
    if action in ("host", "match", "join"):
        if action == "join" and not code:
            return dict(error="Enter a race code.")
        existing = rooms.find_one({"players.uid": uid, "expires": {"$gt": now}})
        if existing:
            return view(existing, uid, now)
        if action != "host":
            query = {"started": 0, "expires": {"$gt": now}, "players.uid": {"$ne": uid}}
            query.update({"_id": code} if action == "join" else {"public": True})
            room = rooms.find_one_and_update(query, {
                "$push": {"players": user}, "$set": {"started": now+5000, "expires": now+5000+DURATION}},
                return_document=ReturnDocument.AFTER)
            if room:
                return view(room, uid, now)
            if action == "join":
                return dict(error="Room full, expired or unavailable.")
        keys = []
        for i in range(60):
            keys.append(pick(min(1800, 850 + 75*i), keys))
        room = dict(_id=secrets.token_hex(4).upper(), players=[user], keys=keys,
                    cleanup=datetime.now(timezone.utc)+timedelta(days=1),
                    public=action == "match", started=0, expires=now+120000)
        rooms.insert_one(room)
        return view(room, uid, now)

    query = {"_id": code, "players.uid": uid}
    room = rooms.find_one(query)
    if not room:
        return dict(error="Race unavailable.")
    if action == "cancel":
        return dict(cancelled=bool(rooms.delete_one({**query, "started": 0}).deleted_count))
    if action == "raceMove" and room["started"] and room["started"] <= now < room["expires"]:
        i = next(i for i, p in enumerate(room["players"]) if p["uid"] == uid)
        player = room["players"][i]
        if player["version"] != data["version"] or player["index"] >= len(room["keys"]):
            return view(room, uid, now)
        result = check(room["keys"][player["index"]], player["step"], data["move"])
        if not result:
            return dict(error="Illegal move.")
        player["version"] += 1
        if result["done"]:
            player["score"] += int(result["correct"])
            player["index"] += 1
            player["step"] = 1
        else:
            player["step"] += 2
        path = f"players.{i}"
        updated = rooms.find_one_and_update({**query, path+".version": data["version"]},
            {"$set": {path: player}}, return_document=ReturnDocument.AFTER)
        if updated:
            return dict(**view(updated, uid, now), correct=result["correct"], reply=result["reply"])
        room = rooms.find_one(query)
    return view(room, uid, now)


def view(room, uid, now):
    me = next(p for p in room["players"] if p["uid"] == uid)
    state = ("finished" if now >= room["expires"] else "waiting" if not room["started"]
             else "countdown" if now < room["started"] else "playing")
    result = dict(code=room["_id"], state=state, remaining=max(0, room["expires"]-now),
                  countdown=max(0, room["started"]-now), version=me["version"],
                  players=[dict(name=p["name"], score=p["score"], mine=p["uid"] == uid)
                           for p in room["players"]])
    if state == "playing" and me["index"] < len(room["keys"]):
        result["position"] = position(room["keys"][me["index"]], me["step"])[1]
    return result


def dispatch(db, data):
    global _initialized
    if data["action"] == "stats":
        return stats(db.tactics.find_one({"_id": data.get("target") or data["uid"]}) or {})
    if data["action"] in ("solo", "move"):
        return solo(db.tactics, data)
    if not _initialized:
        db.tactics_races.create_index("cleanup", expireAfterSeconds=0)
        db.tactics_races.create_index([("players.uid", 1), ("expires", -1)])
        db.tactics_races.create_index([("started", 1), ("public", 1), ("expires", -1)])
        _initialized = True
    return race(db.tactics_races, data)

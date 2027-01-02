"""Private Mini App group service. Identity comes from the authenticated TG Cloud bridge."""
import time
import re
import unicodedata
import base64
from io import BytesIO
from PIL import Image
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

_initialized = False


def normalized(text):
    value = unicodedata.normalize("NFKC", text).casefold()
    value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    return " ".join(value.split())


def abusive(text):
    value = normalized(text).translate(str.maketrans("0134@$", "oieaas"))
    return bool(re.search(
        r"\b(?:motherfucker|fuck\s+you|kill\s+yourself|kys|chutiya|bhosdi(?:ke|ka)|"
        r"madar\W*ch[o0]d|be?h[ea]?n\W*chod|randi|मादरचोद|बहनचोद|चूतिया)\b", value))


def sticker_image(raw):
    # Decode and re-encode only bounded raster uploads. Never load URLs.
    if not isinstance(raw, str) or len(raw) > 90000:
        return None
    try:
        image = Image.open(BytesIO(base64.b64decode(raw.split(",", 1)[1], validate=True)))
        if image.width > 384 or image.height > 384:
            return None
        out = BytesIO()
        image.convert("RGBA").save(out, "WEBP", quality=78)
        return "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode()
    except (ValueError, IndexError, OSError, Image.DecompressionBombError):
        return None


def dispatch(db, data):
    global _initialized
    rooms = db.get_collection("chat_groups", write_concern=WriteConcern(w="majority"))
    posts = db.get_collection("group_posts", write_concern=rooms.write_concern)
    profiles = db.group_profiles
    reports = db.get_collection("group_reports", write_concern=rooms.write_concern)
    uid, action = data["uid"], data["action"]
    now = int(time.time() * 1000)
    if not _initialized:
        rooms.create_index("creator", unique=True, sparse=True)
        posts.create_index([("room", 1), ("_id", -1)])
        rooms.create_index([("active", 1), ("members", 1)])
        posts.create_index([("replyTo", 1), ("unread", 1), ("room", 1), ("_id", 1)])
        reports.create_index([("room", 1), ("_id", -1)])
        reports.create_index([("post", 1), ("by", 1)], unique=True)
        bots = data["bots"]
        rooms.update_one({"_id": "main"}, {"$setOnInsert": {
            "name": "W Chess Main Group", "owner": data["admin"], "active": True,
            "about": "Meet players, share games and challenge the community.",
            "photo": "", "members": [data["admin"]]}}, upsert=True)
        rooms.update_one({"_id": "main"}, {"$addToSet": {"members": {"$each": [b["id"] for b in bots]}}})
        for bot in bots + [{"id": data["admin"], "name": "Abhimanyu"}]:
            profiles.update_one({"_id": bot["id"]}, {"$setOnInsert": {"name": bot["name"]}}, upsert=True)
        _initialized = True

    def display_name(member, name):
        return "Abhimanyu" if gid == "main" and member == data["admin"] else name

    def summary(g):
        return dict(id=g["_id"], name=g["name"], photo=g["photo"], about=g["about"],
                    joined=uid in g["members"], count=len(g["members"]), owner=g["owner"] == uid,
                    muted=str(uid) in g.get("mutes", {}),
                    canSticker=uid == data["admin"], moderate=uid in (data["admin"], g["owner"]), last=g.get("last", ""))

    def profile():
        profiles.update_one({"_id": uid}, {"$set": {"name": data["name"], "photo": data["avatar"]}}, upsert=True)

    if action == "list":
        # Sort in Mongo before loading group photos and member lists.
        joined = bool(rooms.find_one({"active": True, "members": uid}, {"_id": 1}))
        scope = {"active": True}
        if data.get("personal"):
            scope["members"] = uid
        page = list(rooms.aggregate([
            {"$match": scope},
            {"$project": {"pinned": {"$eq": ["$_id", "main"]}, "count": {"$size": "$members"}}},
            {"$sort": {"pinned": -1, "count": -1, "_id": 1}},
            {"$skip": data["offset"]}, {"$limit": 21},
        ]))
        ids = [entry["_id"] for entry in page[:20]]
        rows = {g["_id"]: summary(g) for g in rooms.find({"_id": {"$in": ids}, "active": True})}
        totals = posts.aggregate([
            {"$match": {"room": {"$in": ids}, "removed": {"$ne": True}}},
            {"$group": {"_id": "$room", "n": {"$sum": 1}}},
        ])
        for total in totals:
            if total["_id"] in rows:
                rows[total["_id"]]["messages"] = total["n"]
        joined_ids = [i for i, row in rows.items() if row["joined"]]
        if joined_ids:
            for total in posts.aggregate([
                {"$match": {"room": {"$in": joined_ids}, "replyTo": uid, "unread": True, "removed": {"$ne": True}}},
                {"$group": {"_id": "$room", "n": {"$sum": 1}}},
            ]):
                rows[total["_id"]]["mentions"] = total["n"]
        mine = rooms.find_one({"creator": uid}, {"_id": 1})
        return dict(hasJoined=joined, groups=[rows[i] for i in ids if i in rows], more=len(page) > 20,
                    mine=mine["_id"] if mine else None)
    if action in ("create", "edit"):
        title = data["title"]
        if len(title) > 48 or len(data["about"]) > 400:
            return dict(error="Name limit 48, description limit 400.")
        if abusive(title) or abusive(data["about"]):
            return dict(error="Please use respectful language.")
        if not normalized(title) or normalized(title) == "w chess main group":
            return dict(error="Choose another group name.")
        fields = dict(name=title, about=data["about"], photo=data["photo"] or data["avatar"])
        if action == "create":
            profile()
            gid = str(ObjectId())
            try:
                rooms.insert_one(dict(_id=gid, creator=uid, owner=uid, active=True, members=[uid], **fields))
            except DuplicateKeyError:
                return dict(error="You already own a group.")
            return dict(id=gid)

    gid = data["room"]
    match = {"_id": gid, "active": True}
    g = rooms.find_one(match)
    if not g:
        return dict(error="Group no longer available.")
    owner = uid == g["owner"]
    moderator = owner or uid == data["admin"]
    if action in ("muteStatus", "mute", "unmute"):
        target = data.get("target")
        if not moderator or type(target) is not int or target == uid or target == data["admin"]:
            return dict(error="You cannot moderate this player.")
        if target not in g["members"]:
            return dict(error="This player is no longer a member.")
        # Keep the restriction on the room across leave/rejoin. A group creator
        # cannot override a bot owner restriction, even with a stale popup.
        key = f"mutes.{target}"
        by = g.get("mutes", {}).get(str(target))
        if by == data["admin"] and uid != data["admin"]:
            return dict(error="Only the bot owner can lift this mute.")
        if action == "muteStatus":
            return dict(muted=by is not None)
        if action == "mute":
            condition = {key: {"$exists": False}}
            patch = {"$set": {key: uid}}
        else:
            condition = {key: {"$exists": True} if uid == data["admin"] else uid}
            patch = {"$unset": {key: ""}}
        if not rooms.update_one({**match, "members": target, **condition}, patch).matched_count:
            return dict(error="Membership or mute changed. Hold the name again.")
        return dict(muted=action == "mute")
    if action in ("edit", "delete"):
        if not owner or gid == "main":
            return dict(error="Only the creator can manage this group.")
        # Archive the room and its messages, releasing the unique creator slot.
        patch = {"$set": fields} if action == "edit" else {
            "$set": {"active": False, "deletedAt": now}, "$unset": {"creator": ""}}
        rooms.update_one({**match, "creator": uid}, patch)
        return dict(id=gid)
    if action == "join":
        profile()
        rooms.update_one(match, {"$addToSet": {"members": uid}})
        return {}
    if action == "leave":
        if owner:
            return dict(error="Owners cannot leave their own group.")
        rooms.update_one(match, {"$pull": {"members": uid}})
        return {}
    if action == "info":
        start = data["offset"]
        ids = g["members"][start:start+30]
        members = {p["_id"]: p for p in profiles.find({"_id": {"$in": ids}})}
        return dict(group=summary(g), members=[dict(id=i, name=display_name(i, members.get(i, {}).get("name", "Player")),
                    muted=moderator and str(i) in g.get("mutes", {}),
                    photo=members.get(i, {}).get("photo", ""), admin=(gid != "main" and i == g["owner"])) for i in ids],
                    more=start+30 < len(g["members"]))
    if action == "reports" and moderator:
        return dict(reports=[dict(text=r["text"], reason=r["reason"], author=r["author"], id=r["post"])
                             for r in reports.find({"room": gid}).sort("_id", -1).limit(50)])
    if data.get("post") and not ObjectId.is_valid(data["post"]):
        return dict(error="Invalid message.")

    def message(post):
        post["id"] = str(post.pop("_id"))
        post["mine"] = post["uid"] == uid
        post["admin"] = (gid != "main" and post["uid"] == g["owner"])
        post["muted"] = moderator and str(post["uid"]) in g.get("mutes", {})
        post["author"] = display_name(post["uid"], post["author"])
        post.pop("unread", None)
        return post

    pending = {"room": gid, "replyTo": uid, "unread": True, "removed": {"$ne": True}}
    joined = uid in g["members"]
    if action in ("mention", "seen"):
        if not joined:
            return dict(error="Join the group first.")
        if action == "mention":
            post = posts.find_one(pending, sort=[("_id", 1)])
            return dict(message=message(post) if post else None)
        if data.get("post"):
            posts.update_one({**pending, "_id": ObjectId(data["post"])}, {"$set": {"unread": False}})
        return dict(mentions=posts.count_documents(pending))
    if action == "read":
        query = {"room": gid, "removed": {"$ne": True}}
        cursor = data["cursor"]
        if cursor and not ObjectId.is_valid(cursor):
            return dict(error="Invalid cursor.")
        if cursor:
            query["_id"] = {"$lt" if data["older"] else "$gt": ObjectId(cursor)}
        direction = 1 if cursor and not data["older"] else -1
        items = list(posts.find(query).sort("_id", direction).limit(31))
        page = items[:30]
        if direction < 0:
            page.reverse()
        return dict(group=summary(g), messages=[message(post) for post in page], more=len(items) > 30,
                    mentions=posts.count_documents(pending) if joined else 0)
    if action == "remove" and moderator:
        posts.update_one({"_id": ObjectId(data["post"]), "room": gid}, {"$set": {"removed": True}})
        rooms.update_one({**match, "lastId": data["post"]}, {"$unset": {"last": ""}})
        return {}
    if uid not in g["members"]:
        return dict(error="Join the group first.")
    if action == "send":
        if str(uid) in g.get("mutes", {}):
            return dict(error="You are muted in this group.")
        text = data["text"]
        sticker = None
        if data.get("sticker"):
            if uid != data["admin"]:
                return dict(error="Only the bot owner can send stickers.")
            sticker = sticker_image(data["sticker"])
            if not sticker:
                return dict(error="Invalid sticker.")
            text = "Photo sticker"
        key = normalized(text)
        if not key or len(text) > 1000:
            return dict(error="Write 1–1000 characters.")
        if abusive(text):
            return dict(error="Please use respectful language.")
        if re.search(r"(.)\1{14,}", key) or len(re.findall(r"https?://|t\.me/", key)) > 3:
            return dict(error="Too much repetition or too many links.")
        parent = None
        if data["post"]:
            parent = posts.find_one({"_id": ObjectId(data["post"]), "room": gid, "removed": {"$ne": True}})
            if not parent:
                return dict(error="Original message unavailable.")
        # Conditional write keeps simultaneous posts from bypassing the limits.
        current = profiles.find_one({"_id": uid}) or {}
        if sticker:
            key = sticker[:240]
        elif data.get("game"):
            key = "game:" + data["game"]["id"]
        recent = [r for r in current.get("recent", []) if now-r["time"] < 30000]
        if (now-current.get("sent", 0) < 1000 or sum(now-r["time"] < 10000 for r in recent) >= 5
                or any(r["key"] == key for r in recent)):
            return dict(error="Slow down. Avoid duplicate messages for 30 seconds.")
        recent.append({"time": now, "key": key})
        if not profiles.update_one({"_id": uid, "sent": current.get("sent")},
                                   {"$set": {"sent": now, "recent": recent}}).matched_count:
            return dict(error="Please wait a second.")
        author = display_name(uid, data["name"])
        post = dict(room=gid, uid=uid, author=author, text=text, game=data.get("game"), time=now)
        if sticker:
            post["sticker"] = sticker
        if parent:
            post.update(parent=data["post"], replyTo=parent["uid"], unread=parent["uid"] != uid,
                        quote=parent["author"] + " · " + parent["text"][:100])
        pid = posts.insert_one(post).inserted_id
        rooms.update_one(match, {"$set": {"last": author + " · " + text[:64], "lastId": str(pid)}})
        return {}
    if action == "report":
        pid = data["post"]
        post = posts.find_one({"_id": ObjectId(pid), "room": gid})
        if not post or post["uid"] == uid:
            return dict(error="Message cannot be reported.")
        if reports.count_documents({"by": uid, "time": {"$gt": now-60000}}, limit=5) >= 5:
            return dict(error="Please wait before reporting again.")
        try:
            reports.insert_one(dict(room=gid, post=pid, by=uid, reason=data["text"], time=now,
                                    text=post["text"], author=post["author"]))
        except DuplicateKeyError:
            return dict(error="Already reported.")
        return dict(notify=data["admin"] if post["uid"] == g["owner"] else g["owner"],
                    notice=f'{g["name"]} · Report from {uid}\n{post["author"]} ({post["uid"]})\n'
                           f'{post["text"]}\nReason: {data["text"]}')
    return dict(error="Action unavailable.")

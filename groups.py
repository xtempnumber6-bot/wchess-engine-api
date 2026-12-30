"""Private Mini App group service. Identity comes from the authenticated TG Cloud bridge."""
import time
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

_initialized = False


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
        reports.create_index([("room", 1), ("_id", -1)])
        reports.create_index([("post", 1), ("by", 1)], unique=True)
        bots = data["bots"]
        rooms.update_one({"_id": "main"}, {"$setOnInsert": {
            "name": "W Chess Main Group", "owner": data["admin"], "active": True,
            "about": "Meet players, share games and challenge the community.",
            "photo": "", "members": [data["admin"]]}}, upsert=True)
        rooms.update_one({"_id": "main"}, {"$addToSet": {"members": {"$each": [b["id"] for b in bots]}}})
        for bot in bots + [{"id": data["admin"], "name": "W Chess Admin"}]:
            profiles.update_one({"_id": bot["id"]}, {"$setOnInsert": {"name": bot["name"]}}, upsert=True)
        _initialized = True

    def summary(g):
        return dict(id=g["_id"], name=g["name"], photo=g["photo"], about=g["about"],
                    joined=uid in g["members"], count=len(g["members"]), owner=g["owner"] == uid,
                    moderate=uid in (data["admin"], g["owner"]), last=g.get("last", ""))

    def profile():
        profiles.update_one({"_id": uid}, {"$set": {"name": data["name"], "photo": data["avatar"]}}, upsert=True)

    if action == "list":
        # Sort in Mongo before loading group photos and member lists.
        page = list(rooms.aggregate([
            {"$match": {"active": True}},
            {"$project": {"pinned": {"$eq": ["$_id", "main"]}, "count": {"$size": "$members"}}},
            {"$sort": {"pinned": -1, "count": -1, "_id": 1}},
            {"$skip": data["offset"]}, {"$limit": 21},
        ]))
        ids = [entry["_id"] for entry in page[:20]]
        rows = {g["_id"]: summary(g) for g in rooms.find({"_id": {"$in": ids}, "active": True})}
        mine = rooms.find_one({"creator": uid}, {"_id": 1})
        return dict(groups=[rows[i] for i in ids if i in rows], more=len(page) > 20,
                    mine=mine["_id"] if mine else None)
    if action in ("create", "edit"):
        title = data["title"]
        if not title or title.casefold() == "w chess main group":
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
        return dict(group=summary(g), members=[dict(id=i, name=members.get(i, {}).get("name", "Player"),
                    photo=members.get(i, {}).get("photo", ""), admin=i == g["owner"]) for i in ids],
                    more=start+30 < len(g["members"]))
    if action == "reports" and moderator:
        return dict(reports=[dict(text=r["text"], reason=r["reason"], author=r["author"], id=r["post"])
                             for r in reports.find({"room": gid}).sort("_id", -1).limit(50)])
    if action == "read":
        query = {"room": gid, "removed": {"$ne": True}}
        cursor = data["cursor"]
        if cursor:
            query["_id"] = {"$lt" if data["older"] else "$gt": ObjectId(cursor)}
        direction = 1 if cursor and not data["older"] else -1
        items = list(posts.find(query).sort("_id", direction).limit(31))
        page = items[:30]
        if direction < 0:
            page.reverse()
        for post in page:
            post["id"] = str(post.pop("_id"))
            post["mine"] = post["uid"] == uid
        return dict(group=summary(g), messages=page, more=len(items) > 30)
    if action == "remove" and moderator:
        posts.update_one({"_id": ObjectId(data["post"]), "room": gid}, {"$set": {"removed": True}})
        rooms.update_one({**match, "lastId": data["post"]}, {"$unset": {"last": ""}})
        return {}
    if uid not in g["members"]:
        return dict(error="Join the group first.")
    if action == "send":
        text = data["text"]
        if not text:
            return dict(error="Write a message.")
        if not profiles.update_one({"_id": uid, "$or": [{"sent": {"$exists": False}},
                                   {"sent": {"$lte": now-800}}]}, {"$set": {"sent": now}}).matched_count:
            return dict(error="Please wait a second.")
        post = dict(room=gid, uid=uid, author=data["name"], text=text, game=data.get("game"), time=now)
        if data["post"]:
            parent = posts.find_one({"_id": ObjectId(data["post"]), "room": gid, "removed": {"$ne": True}})
            if parent:
                post["quote"] = parent["author"] + " · " + parent["text"][:100]
        pid = posts.insert_one(post).inserted_id
        rooms.update_one(match, {"$set": {"last": data["name"] + " · " + text[:64], "lastId": str(pid)}})
        return {}
    if action == "report":
        pid = data["post"]
        post = posts.find_one({"_id": ObjectId(pid), "room": gid})
        if not post or post["uid"] == uid:
            return dict(error="Message cannot be reported.")
        try:
            reports.insert_one(dict(room=gid, post=pid, by=uid, reason=data["text"], time=now,
                                    text=post["text"], author=post["author"]))
        except DuplicateKeyError:
            return dict(error="Already reported.")
        return dict(notify=data["admin"] if post["uid"] == g["owner"] else g["owner"],
                    notice=f'{g["name"]} · Report from {uid}\n{post["author"]} ({post["uid"]})\n'
                           f'{post["text"]}\nReason: {data["text"]}')
    return dict(error="Action unavailable.")

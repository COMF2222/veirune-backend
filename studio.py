"""Free profile cosmetics, opt-in presence and rolling charts. All times are UTC seconds."""
import json
import re
import secrets
import time

import community

TAGS = ("frost", "polar", "xmas26", "echo", "bass", "pulse", "reverb", "lofi", "vinyl",
        "aurora", "glow", "midnight", "star", "nebula", "prism", "sunset", "orbit", "nova")
DEFAULT = {"font": "system", "from": "", "to": "", "neon": False, "tag": ""}


def initialize(db):
    for sql in (
        "CREATE TABLE IF NOT EXISTS studio_profiles(uid INTEGER PRIMARY KEY,style TEXT NOT NULL,inventory TEXT NOT NULL,visible INTEGER NOT NULL DEFAULT 0,custom TEXT NOT NULL DEFAULT '',pending TEXT NOT NULL DEFAULT '')",
        "CREATE TABLE IF NOT EXISTS studio_active(uid INTEGER PRIMARY KEY,tid INTEGER NOT NULL,stamp INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS studio_plays(uid INTEGER NOT NULL,tid INTEGER NOT NULL,stamp INTEGER NOT NULL,PRIMARY KEY(uid,stamp))",
        "CREATE INDEX IF NOT EXISTS studio_plays_time ON studio_plays(stamp,tid,uid)",
        "CREATE TABLE IF NOT EXISTS studio_chat(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,body TEXT NOT NULL,stamp INTEGER NOT NULL,nonce TEXT NOT NULL,UNIQUE(uid,nonce))",
        "CREATE INDEX IF NOT EXISTS studio_chat_sender ON studio_chat(uid,stamp)",
    ):
        db.execute(sql)


def check_style(style, allowed):
    if not isinstance(style, dict) or set(style) != set(DEFAULT):
        raise ValueError("Invalid style")
    if style["font"] not in ("system", "mono", "serif", "rounded") or type(style["neon"]) is not bool:
        raise ValueError("Invalid font")
    if style["tag"] not in allowed:
        raise ValueError("Unknown tag")
    for color in (style["from"], style["to"]):
        if not isinstance(color, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}|", color):
            raise ValueError("Invalid colour")
    return style


def profile(db, uid):
    row = db.execute("SELECT style,inventory,visible,custom,pending FROM studio_profiles WHERE uid=?", (uid,)).fetchone()
    if not row:
        return dict(style=DEFAULT.copy(), inventory=["xmas26", "echo"], visible=False, custom=None, pending=None)
    return dict(style=json.loads(row[0]), inventory=json.loads(row[1]), visible=bool(row[2]),
                custom=json.loads(row[3]) if row[3] else None, pending=json.loads(row[4]) if row[4] else None)


def people(db, viewer):
    # Only publish explicitly styled accounts. Never include requests or unopened tags.
    rows = db.execute("""SELECT p.uid,p.style,p.custom FROM studio_profiles p JOIN users u ON u.id=p.uid
        WHERE u.status='approved' AND NOT EXISTS (SELECT 1 FROM chat_blocks WHERE (owner=? AND peer=p.uid) OR (owner=p.uid AND peer=?))
        ORDER BY p.uid=? DESC,p.uid LIMIT 500""", (viewer, viewer, viewer))
    return {str(uid): {**json.loads(style), "custom": json.loads(custom) if custom and json.loads(style)["tag"] == "custom" else None}
            for uid, style, custom in rows if json.loads(style) != DEFAULT}


def chart(db, days, now):
    if type(days) is not int or days not in (1, 7, 30):
        raise ValueError("Invalid period")
    def top(end):
        return list(db.execute("""SELECT p.tid,COUNT(*),COUNT(DISTINCT p.uid),t.value
            FROM studio_plays p JOIN users u ON u.id=p.uid JOIN community_tracks t ON t.track_id=p.tid
            WHERE p.stamp>? AND p.stamp<=? AND u.status='approved'
            GROUP BY p.tid ORDER BY COUNT(*) DESC,COUNT(DISTINCT p.uid) DESC,p.tid LIMIT 30""",
                               (end-days*86400, end)))
    previous = {row[0] for row in top(now-days*86400)}
    return [{"plays": count, "listeners": listeners, "isNew": tid not in previous, "track": json.loads(track)}
            for tid, count, listeners, track in top(now)]


def live(db, viewer, now):
    rows = db.execute("""SELECT u.id,u.username,t.value FROM studio_active a JOIN users u ON u.id=a.uid
        JOIN studio_profiles p ON p.uid=a.uid JOIN community_tracks t ON t.track_id=a.tid
        WHERE u.status='approved' AND p.visible=1 AND a.stamp>? AND NOT EXISTS
        (SELECT 1 FROM chat_blocks WHERE (owner=? AND peer=u.id) OR (owner=u.id AND peer=?))
        ORDER BY a.stamp DESC LIMIT 20""", (now-65, viewer, viewer))
    return [{"id": uid, "username": name, "track": json.loads(value)} for uid, name, value in rows]


def chat_page(db, uid, body, now):
    after = body.get("after", 0)
    if type(after) is not int or not 0 <= after < 2**53:
        raise ValueError("Invalid cursor")
    if "text" in body:
        text, nonce = body["text"], body.get("nonce")
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 500 or not isinstance(nonce, str) or not re.fullmatch("[a-zA-Z0-9-]{8,64}", nonce):
            raise ValueError("Invalid message")
        if db.execute("SELECT COUNT(*) FROM studio_chat WHERE uid=? AND stamp>?", (uid, now-60)).fetchone()[0] >= 20:
            raise ValueError("Slow down")
        db.execute("INSERT OR IGNORE INTO studio_chat(uid,body,stamp,nonce) VALUES(?,?,?,?)", (uid, text.strip(), now, nonce))
        db.execute("DELETE FROM studio_chat WHERE id <= (SELECT MAX(id)-1000 FROM studio_chat)")
    order = "ASC" if after else "DESC"
    rows = list(db.execute("""SELECT m.id,m.uid,u.username,m.body,m.stamp FROM studio_chat m JOIN users u ON u.id=m.uid
        WHERE m.id>? AND u.status='approved' AND NOT EXISTS
        (SELECT 1 FROM chat_blocks WHERE (owner=? AND peer=m.uid) OR (owner=m.uid AND peer=?))
        ORDER BY m.id """ + order + " LIMIT 51", (after, uid, uid)))
    return {"messages": [dict(id=i, userId=user, username=name, text=text, at=stamp)
                         for i, user, name, text, stamp in sorted(rows[:50])], "more": bool(after and len(rows)>50)}


def handle(db, uid, owner, body, now=None):
    now = int(time.time() if now is None else now)
    # A queued request may outlive the account which created it.
    if "owner" in body and (type(body["owner"]) is not int or body["owner"] != uid):
        raise PermissionError("Account changed")
    op = body.get("op")
    if op == "chart":
        return chart(db, body.get("days"), now)
    if op == "live":
        return live(db, uid, now)
    if op == "chat":
        return chat_page(db, uid, body, now)
    if op == "moderate":
        if uid != owner:
            raise PermissionError("Owner only")
        target = community.track_id(body.get("target"))
        pending = profile(db, target)["pending"]
        if not pending or pending != body.get("request") or type(body.get("approve")) is not bool:
            raise ValueError("Request changed")
        db.execute("UPDATE studio_profiles SET pending='',custom=CASE WHEN ? THEN pending ELSE custom END WHERE uid=?", (body["approve"], target))
    current = profile(db, uid)
    if op in ("presence", "finish"):
        if op == "presence" and (not current["visible"] or not body.get("trackId")):
            db.execute("DELETE FROM studio_active WHERE uid=?", (uid,))
            return {}
        tid = community.track_id(body.get("trackId"))
        metadata = community.cached(db, [tid], now).get(tid)
        if not metadata:
            return {}
        if op == "presence":
            db.execute("DELETE FROM studio_active WHERE stamp<=?", (now-65,))
            db.execute("INSERT OR REPLACE INTO studio_active VALUES(?,?,?)", (uid, tid, now))
        else:
            duration = metadata.get("full_duration_ms") or metadata.get("duration") or 0
            elapsed = body.get("listened")
            if type(elapsed) is not int or duration < 1000 or elapsed < duration * .9:
                return {}
            # Cap duplicates across clients and retries, even at 2x playback.
            gap = max(1, int(duration * .45 / 1000))
            if not db.execute("SELECT 1 FROM studio_plays WHERE uid=? AND stamp>?", (uid, now-gap)).fetchone():
                db.execute("INSERT OR IGNORE INTO studio_plays VALUES(?,?,?)", (uid,tid,now))
                db.execute("DELETE FROM studio_plays WHERE stamp<=?", (now-60*86400,))
        return {}
    if op in ("save", "case", "submit", "privacy"):
        inventory = current["inventory"]
        db.execute("INSERT OR IGNORE INTO studio_profiles(uid,style,inventory) VALUES(?,?,?)",
                   (uid, json.dumps(current["style"]), json.dumps(inventory)))
        if op == "privacy":
            visible = body.get("visible")
            if type(visible) is not bool:
                raise ValueError("Invalid visibility")
            db.execute("UPDATE studio_profiles SET visible=? WHERE uid=?", (visible, uid))
            if not visible:
                db.execute("DELETE FROM studio_active WHERE uid=?", (uid,))
        if op == "case":
            choices = [tag for tag in TAGS if tag not in inventory]
            if choices:
                inventory.append(secrets.choice(choices))
                db.execute("UPDATE studio_profiles SET inventory=? WHERE uid=?", (json.dumps(inventory), uid))
        if op == "save":
            allowed = ["", *inventory] + (["custom"] if current["custom"] else [])
            style = check_style(body.get("style"), allowed)
            db.execute("UPDATE studio_profiles SET style=? WHERE uid=?", (json.dumps(style), uid))
        if op == "submit":
            label = body.get("label")
            if not isinstance(label, str) or not re.fullmatch(r"[а-яА-ЯёЁa-zA-Z0-9 _-]{2,18}", label.strip()):
                raise ValueError("Invalid label")
            style = check_style(body.get("style"), [""])
            pending = {**style, "label": label.strip()}
            db.execute("UPDATE studio_profiles SET pending=? WHERE uid=?", (json.dumps(pending), uid))
    elif op not in ("profile", "moderate"):
        raise ValueError("Unknown action")
    requests = []
    if uid == owner:
        requests = [dict(id=row[0], username=row[1], request=json.loads(row[2])) for row in
                    db.execute("SELECT p.uid,u.username,p.pending FROM studio_profiles p JOIN users u ON u.id=p.uid WHERE p.pending!='' AND u.status='approved' LIMIT 100")]
    return {**profile(db, uid), "tags": TAGS, "people": people(db, uid), "requests": requests, "id": uid}

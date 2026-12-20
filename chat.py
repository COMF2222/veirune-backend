"""Private Fastcloud DMs. SoundCloud is used for identity and mutual follows only."""
import hashlib
import json
import re
import secrets
import time
import urllib.parse
from concurrency import Flights
from media import MediaError

MAX_BODY = 32 * 1024
MAX_GROUP_MEMBERS = 10
REACTION_EMOJIS = {"🔥","❤️","❤","😂","🤯","🥹","👏","🎉","💯","🙌","😍","🤝","🎵"}
API = "https://api.soundcloud.com"


class ChatError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS chat_profiles (id INTEGER PRIMARY KEY,username TEXT NOT NULL,avatar_url TEXT,permalink_url TEXT,updated_at INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_threads (id INTEGER PRIMARY KEY,low INTEGER NOT NULL,high INTEGER NOT NULL,UNIQUE(low,high))")
    db.execute("CREATE TABLE IF NOT EXISTS chat_members (thread_id INTEGER NOT NULL,user_id INTEGER NOT NULL,read_id INTEGER NOT NULL DEFAULT 0,archived INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(thread_id,user_id))")
    db.execute("CREATE INDEX IF NOT EXISTS chat_members_user ON chat_members(user_id,archived)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_messages (id INTEGER PRIMARY KEY,thread_id INTEGER NOT NULL,sender_id INTEGER NOT NULL,text TEXT NOT NULL,attachment TEXT NOT NULL,nonce TEXT NOT NULL,created_at INTEGER NOT NULL,UNIQUE(sender_id,nonce))")
    if "request_hash" not in {row[1] for row in db.execute("PRAGMA table_info(chat_messages)")}: db.execute("ALTER TABLE chat_messages ADD COLUMN request_hash TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS chat_messages_thread ON chat_messages(thread_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_messages_rate ON chat_messages(sender_id,created_at)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_blocks (owner INTEGER NOT NULL,peer INTEGER NOT NULL,PRIMARY KEY(owner,peer))")
    db.execute("CREATE TABLE IF NOT EXISTS chat_reports (id INTEGER PRIMARY KEY,reporter INTEGER NOT NULL,peer INTEGER NOT NULL,thread_id INTEGER NOT NULL,reason TEXT NOT NULL,created_at INTEGER NOT NULL,UNIQUE(reporter,thread_id))")
    db.execute("CREATE TABLE IF NOT EXISTS chat_groups (id INTEGER PRIMARY KEY,title TEXT NOT NULL,owner_id INTEGER NOT NULL,created_at INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_members (group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,read_id INTEGER NOT NULL DEFAULT 0,archived INTEGER NOT NULL DEFAULT 0,joined_at INTEGER NOT NULL,PRIMARY KEY(group_id,user_id))")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_members_user ON chat_group_members(user_id,archived)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_messages (id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL,sender_id INTEGER NOT NULL,text TEXT NOT NULL,attachment TEXT NOT NULL,nonce TEXT NOT NULL,created_at INTEGER NOT NULL,request_hash TEXT NOT NULL DEFAULT '',UNIQUE(sender_id,nonce))")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_messages_group ON chat_group_messages(group_id,id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_queue (id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL,track TEXT NOT NULL,added_by INTEGER NOT NULL,created_at INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_queue_group ON chat_group_queue(group_id,id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_listen (group_id INTEGER PRIMARY KEY,current TEXT,position_ms INTEGER NOT NULL DEFAULT 0,is_playing INTEGER NOT NULL DEFAULT 0,updated_at INTEGER NOT NULL,revision INTEGER NOT NULL DEFAULT 0,updated_by INTEGER)")
    listen_columns={row[1] for row in db.execute("PRAGMA table_info(chat_group_listen)")}
    if "controller_id" not in listen_columns: db.execute("ALTER TABLE chat_group_listen ADD COLUMN controller_id INTEGER")
    if "host_only" not in listen_columns: db.execute("ALTER TABLE chat_group_listen ADD COLUMN host_only INTEGER NOT NULL DEFAULT 0")
    if "seek_locked" not in listen_columns: db.execute("ALTER TABLE chat_group_listen ADD COLUMN seek_locked INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_queue_votes (group_id INTEGER NOT NULL,item_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created_at INTEGER NOT NULL,PRIMARY KEY(item_id,user_id))")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_queue_votes_group ON chat_group_queue_votes(group_id,item_id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_queue_likes (group_id INTEGER NOT NULL,item_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created_at INTEGER NOT NULL,PRIMARY KEY(item_id,user_id))")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_queue_likes_group ON chat_group_queue_likes(group_id,item_id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_sessions (id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL,started_at INTEGER NOT NULL,ended_at INTEGER,created_by INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_sessions_group ON chat_group_sessions(group_id,id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_session_tracks (id INTEGER PRIMARY KEY,session_id INTEGER NOT NULL,track TEXT NOT NULL,started_at INTEGER NOT NULL,added_by INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_session_tracks_session ON chat_group_session_tracks(session_id,id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_session_participants (session_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(session_id,user_id))")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_reactions (id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,emoji TEXT,text TEXT,position_ms INTEGER,track_id INTEGER,created_at INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_reactions_group ON chat_group_reactions(group_id,id)")
    db.execute("CREATE TABLE IF NOT EXISTS chat_group_invites (code TEXT PRIMARY KEY,group_id INTEGER NOT NULL,created_by INTEGER NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,uses INTEGER NOT NULL DEFAULT 0)")
    db.execute("CREATE INDEX IF NOT EXISTS chat_group_invites_group ON chat_group_invites(group_id)")


def identity(value):
    if type(value) is not int or not 0 < value < 2**53: raise ValueError("Invalid chat ID")
    return value


def public_url(raw, artwork=False):
    if not isinstance(raw, str) or len(raw) > 1024: return None
    try:
        url = urllib.parse.urlsplit(raw)
        host = url.hostname or ""
        allowed = (host == "sndcdn.com" or host.endswith(".sndcdn.com")) if artwork else host in {"soundcloud.com", "www.soundcloud.com"}
        if url.scheme != "https" or not allowed or url.username or url.password or url.port not in (None, 443): return None
        if "secret_token" in urllib.parse.parse_qs(url.query): return None
        return urllib.parse.urlunsplit((url.scheme,url.netloc,url.path,"",""))
    except ValueError: return None


def activate(db, uid, profile):
    if int(profile.get("id") or str(profile.get("urn", "")).rsplit(":",1)[-1]) != uid: raise ChatError("identity", "Account identity mismatch")
    name = str(profile.get("username", "SoundCloud"))[:200]
    db.execute("INSERT INTO chat_profiles VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,avatar_url=excluded.avatar_url,permalink_url=excluded.permalink_url,updated_at=excluded.updated_at",
               (uid,name,public_url(profile.get("avatar_url"),True),public_url(profile.get("permalink_url")),int(time.time())))
    return person(db,uid)


def person(db, uid):
    row = db.execute("SELECT id,username,avatar_url,permalink_url FROM chat_profiles WHERE id=?",(uid,)).fetchone()
    # Approved Fastcloud accounts are discoverable even before their first
    # chat-capable client starts. Activation enriches this trusted identity.
    if not row: row = db.execute("SELECT id,username,NULL,NULL FROM users WHERE id=?",(uid,)).fetchone()
    return dict(zip(("id","username","avatarUrl","permalinkUrl"),row)) if row else None


def available(db, uid):
    return bool(db.execute("SELECT 1 FROM users WHERE id=? AND status='approved'",(uid,)).fetchone())


def blocked(db, uid, peer):
    return bool(db.execute("SELECT 1 FROM chat_blocks WHERE (owner=? AND peer=?) OR (owner=? AND peer=?)",(uid,peer,peer,uid)).fetchone())


def require_peer(db, uid, peer):
    identity(peer)
    if uid == peer or not available(db,peer): raise ChatError("unavailable","This user is not available in Fastcloud chat")
    if blocked(db,uid,peer): raise ChatError("blocked","Messaging is blocked")


def peer_id(db, uid, thread):
    identity(thread)
    row = db.execute("SELECT low,high FROM chat_threads t JOIN chat_members m ON m.thread_id=t.id WHERE t.id=? AND m.user_id=?",(thread,uid)).fetchone()
    if not row: raise ChatError("not_found","Conversation not found")
    return row[1] if row[0] == uid else row[0]


def open_thread(db, uid, peer):
    require_peer(db,uid,peer)
    low, high = sorted((uid,peer))
    db.execute("INSERT OR IGNORE INTO chat_threads(low,high) VALUES (?,?)",(low,high))
    thread = db.execute("SELECT id FROM chat_threads WHERE low=? AND high=?",(low,high)).fetchone()[0]
    for member in (uid,peer): db.execute("INSERT OR IGNORE INTO chat_members(thread_id,user_id) VALUES (?,?)",(thread,member))
    db.execute("UPDATE chat_members SET archived=0 WHERE thread_id=? AND user_id=?",(thread,uid))
    return {"id":thread,"peer":person(db,peer)}


def message(row):
    return dict(zip(("id","threadId","senderId","text","attachment","nonce","createdAt"),(row[0],row[1],row[2],row[3],json.loads(row[4]),row[5],row[6])))


def check_rate(db, uid, now):
    count=db.execute("SELECT COUNT(*) FROM chat_messages WHERE sender_id=? AND created_at>?",(uid,now-60_000)).fetchone()[0]
    count+=db.execute("SELECT COUNT(*) FROM chat_group_messages WHERE sender_id=? AND created_at>?",(uid,now-60_000)).fetchone()[0]
    hourly=db.execute("SELECT COUNT(*) FROM chat_messages WHERE sender_id=? AND created_at>?",(uid,now-3_600_000)).fetchone()[0]
    hourly+=db.execute("SELECT COUNT(*) FROM chat_group_messages WHERE sender_id=? AND created_at>?",(uid,now-3_600_000)).fetchone()[0]
    if count>=30 or hourly>=300: raise ChatError("rate_limited","Too many messages; try again shortly")


def send(db, uid, thread, payload, request_hash=""):
    if not isinstance(payload,dict) or set(payload) != {"text","nonce","attachment"}: raise ValueError("Invalid message fields")
    text, nonce, attachment = payload["text"],payload["nonce"],payload["attachment"]
    if not isinstance(text,str) or len(text) > 4000 or any(ord(ch)<32 and ch not in "\n\t" for ch in text): raise ValueError("Invalid message text")
    text = text.strip()
    if not re.fullmatch(r"[a-f0-9]{32}",nonce if isinstance(nonce,str) else ""): raise ValueError("Invalid message nonce")
    if not text and attachment is None: raise ValueError("Message is empty")
    peer = peer_id(db,uid,thread)
    # Check idempotency before rate limiting. The authenticated sender owns nonce.
    encoded = json.dumps(attachment,ensure_ascii=False,sort_keys=True)
    prior = db.execute("SELECT * FROM chat_messages WHERE sender_id=? AND nonce=?",(uid,nonce)).fetchone()
    if prior:
        if prior[1] != thread or (request_hash and prior[7] and request_hash != prior[7]) or (not (request_hash and prior[7]) and (prior[3] != text or prior[4] != encoded)): raise ChatError("conflict","Message nonce already used")
        return message(prior)
    require_peer(db,uid,peer)
    now = int(time.time()*1000)
    check_rate(db,uid,now)
    cursor = db.execute("INSERT INTO chat_messages(thread_id,sender_id,text,attachment,nonce,created_at,request_hash) VALUES (?,?,?,?,?,?,?)",(thread,uid,text,encoded,nonce,now,request_hash))
    db.execute("UPDATE chat_members SET archived=0 WHERE thread_id=?",(thread,))
    return message(db.execute("SELECT * FROM chat_messages WHERE id=?",(cursor.lastrowid,)).fetchone())


def messages(db, uid, thread, *, before=0, after=0):
    peer = peer_id(db,uid,thread)
    if type(before) is not int or type(after) is not int or min(before,after)<0 or max(before,after)>=2**53 or (before and after): raise ValueError("Invalid message cursor")
    clause, bound = ("AND id<?",before) if before else ("AND id>?",after) if after else ("",0)
    args = (thread,bound) if clause else (thread,)
    order = "ASC" if after else "DESC"
    rows = db.execute(f"SELECT * FROM chat_messages WHERE thread_id=? {clause} ORDER BY id {order} LIMIT 51",args).fetchall()
    more = len(rows)>50; rows=rows[:50]
    if not after: rows.reverse()
    read_id = db.execute("SELECT read_id FROM chat_members WHERE thread_id=? AND user_id=?",(thread,peer)).fetchone()[0]
    return {"messages":[message(row) for row in rows],"hasMore":more,"peerReadId":read_id,"peer":person(db,peer),"blocked":blocked(db,uid,peer)}


def mark_read(db, uid, thread, through):
    peer_id(db,uid,thread); identity(through)
    if not db.execute("SELECT 1 FROM chat_messages WHERE thread_id=? AND id=?",(thread,through)).fetchone(): raise ChatError("not_found","Read cursor is not in this conversation")
    db.execute("UPDATE chat_members SET read_id=MAX(read_id,?) WHERE thread_id=? AND user_id=?",(through,thread,uid))


def group_row(db, uid, group):
    identity(group)
    row=db.execute("SELECT g.id,g.title,g.owner_id,g.created_at FROM chat_groups g JOIN chat_group_members m ON m.group_id=g.id WHERE g.id=? AND m.user_id=?",(group,uid)).fetchone()
    if not row: raise ChatError("not_found","Conversation not found")
    return row


def group_view(db, group):
    row=db.execute("SELECT id,title,owner_id,created_at FROM chat_groups WHERE id=?",(group,)).fetchone()
    if not row: raise ChatError("not_found","Conversation not found")
    members=[person(db,item[0]) for item in db.execute("SELECT user_id FROM chat_group_members WHERE group_id=? ORDER BY (user_id=?) DESC,joined_at,user_id",(group,row[2])) if person(db,item[0])]
    return {"id":row[0],"kind":"group","title":row[1],"ownerId":row[2],"createdAt":row[3],"members":members,"memberCount":len(members)}


def create_group(db, uid, title, member_ids):
    if not isinstance(title,str): raise ValueError("Invalid group name")
    title=title.strip()
    if not title or len(title)>80 or any(ord(ch)<32 for ch in title): raise ValueError("Invalid group name")
    if not isinstance(member_ids,list) or not 1<=len(member_ids)<=9: raise ValueError("Invalid group members")
    ids=[]
    for raw in member_ids:
        peer=identity(raw)
        if peer==uid or peer in ids: raise ValueError("Invalid group members")
        ids.append(peer)
    if not available(db,uid): raise ChatError("unavailable","This account is not available in chat")
    for peer in ids:
        if not available(db,peer): raise ChatError("unavailable","This user is not available in chat")
        if blocked(db,uid,peer): raise ChatError("blocked","Messaging is blocked")
    for index,peer in enumerate(ids):
        if any(blocked(db,peer,other) for other in ids[index+1:]): raise ChatError("blocked","Messaging is blocked")
    now=int(time.time()*1000)
    cursor=db.execute("INSERT INTO chat_groups(title,owner_id,created_at) VALUES (?,?,?)",(title,uid,now))
    group=cursor.lastrowid
    for member in [uid,*ids]: db.execute("INSERT INTO chat_group_members(group_id,user_id,joined_at) VALUES (?,?,?)",(group,member,now))
    return group_view(db,group)


def group_message(db, row):
    result=message(row)
    result["sender"]=person(db,row[2])
    return result


def send_group(db, uid, group, payload, request_hash=""):
    if not isinstance(payload,dict) or set(payload) != {"text","nonce","attachment"}: raise ValueError("Invalid message fields")
    text, nonce, attachment = payload["text"],payload["nonce"],payload["attachment"]
    if not isinstance(text,str) or len(text) > 4000 or any(ord(ch)<32 and ch not in "\n\t" for ch in text): raise ValueError("Invalid message text")
    text=text.strip()
    if not re.fullmatch(r"[a-f0-9]{32}",nonce if isinstance(nonce,str) else ""): raise ValueError("Invalid message nonce")
    if not text and attachment is None: raise ValueError("Message is empty")
    group_row(db,uid,group)
    encoded=json.dumps(attachment,ensure_ascii=False,sort_keys=True)
    prior=db.execute("SELECT * FROM chat_group_messages WHERE sender_id=? AND nonce=?",(uid,nonce)).fetchone()
    if prior:
        if prior[1]!=group or (request_hash and prior[7] and request_hash!=prior[7]) or (not (request_hash and prior[7]) and (prior[3]!=text or prior[4]!=encoded)): raise ChatError("conflict","Message nonce already used")
        return group_message(db,prior)
    now=int(time.time()*1000)
    check_rate(db,uid,now)
    cursor=db.execute("INSERT INTO chat_group_messages(group_id,sender_id,text,attachment,nonce,created_at,request_hash) VALUES (?,?,?,?,?,?,?)",(group,uid,text,encoded,nonce,now,request_hash))
    db.execute("UPDATE chat_group_members SET archived=0 WHERE group_id=?",(group,))
    return group_message(db,db.execute("SELECT * FROM chat_group_messages WHERE id=?",(cursor.lastrowid,)).fetchone())


def group_messages(db, uid, group, *, before=0, after=0):
    group_row(db,uid,group)
    if type(before) is not int or type(after) is not int or min(before,after)<0 or max(before,after)>=2**53 or (before and after): raise ValueError("Invalid message cursor")
    clause,bound=("AND id<?",before) if before else ("AND id>?",after) if after else ("",0)
    args=(group,bound) if clause else (group,)
    order="ASC" if after else "DESC"
    rows=db.execute(f"SELECT * FROM chat_group_messages WHERE group_id=? {clause} ORDER BY id {order} LIMIT 51",args).fetchall()
    more=len(rows)>50; rows=rows[:50]
    if not after: rows.reverse()
    return {"messages":[group_message(db,row) for row in rows],"hasMore":more,"peerReadId":0,"peer":None,"blocked":False,"canSend":available(db,uid),"kind":"group","group":group_view(db,group)}


def mark_group_read(db, uid, group, through):
    group_row(db,uid,group); identity(through)
    if not db.execute("SELECT 1 FROM chat_group_messages WHERE group_id=? AND id=?",(group,through)).fetchone(): raise ChatError("not_found","Read cursor is not in this conversation")
    db.execute("UPDATE chat_group_members SET read_id=MAX(read_id,?) WHERE group_id=? AND user_id=?",(through,group,uid))


def leave_group(db, uid, group):
    row=group_row(db,uid,group)
    db.execute("DELETE FROM chat_group_members WHERE group_id=? AND user_id=?",(group,uid))
    remaining=db.execute("SELECT user_id FROM chat_group_members WHERE group_id=? ORDER BY joined_at,user_id",(group,)).fetchall()
    if not remaining:
        for table in ("chat_group_messages","chat_group_queue","chat_group_listen","chat_group_reactions","chat_group_invites"):
            db.execute(f"DELETE FROM {table} WHERE group_id=?",(group,))
        db.execute("DELETE FROM chat_group_queue_votes WHERE group_id=?",(group,))
        db.execute("DELETE FROM chat_group_queue_likes WHERE group_id=?",(group,))
        db.execute("DELETE FROM chat_group_session_tracks WHERE session_id IN (SELECT id FROM chat_group_sessions WHERE group_id=?)",(group,))
        db.execute("DELETE FROM chat_group_session_participants WHERE session_id IN (SELECT id FROM chat_group_sessions WHERE group_id=?)",(group,))
        db.execute("DELETE FROM chat_group_sessions WHERE group_id=?",(group,))
        db.execute("DELETE FROM chat_groups WHERE id=?",(group,))
    else:
        new_owner=remaining[0][0]
        if row[2]==uid: db.execute("UPDATE chat_groups SET owner_id=? WHERE id=?",(new_owner,group))
        db.execute("UPDATE chat_group_listen SET controller_id=? WHERE group_id=? AND controller_id=?",(new_owner,group,uid))


def active_session(db, group):
    row=db.execute("SELECT id FROM chat_group_sessions WHERE group_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",(group,)).fetchone()
    return row[0] if row else None


def latest_session_id(db, group):
    row=db.execute("SELECT id FROM chat_group_sessions WHERE group_id=? ORDER BY id DESC LIMIT 1",(group,)).fetchone()
    return row[0] if row else None


def touch_session_participant(db, session, uid):
    if session and uid: db.execute("INSERT OR IGNORE INTO chat_group_session_participants(session_id,user_id) VALUES (?,?)",(session,uid))


def open_session(db, group, uid, now):
    session=active_session(db,group)
    if not session:
        cursor=db.execute("INSERT INTO chat_group_sessions(group_id,started_at,created_by) VALUES (?,?,?)",(group,now,uid))
        session=cursor.lastrowid
    touch_session_participant(db,session,uid)
    return session


def record_track_start(db, group, uid, track, now):
    session=open_session(db,group,uid,now)
    db.execute("INSERT INTO chat_group_session_tracks(session_id,track,started_at,added_by) VALUES (?,?,?,?)",
               (session,json.dumps(track,ensure_ascii=False),now,uid))
    return session


def close_session(db, group, now):
    db.execute("UPDATE chat_group_sessions SET ended_at=? WHERE group_id=? AND ended_at IS NULL",(now,group))


def next_queue_row(db, group):
    return db.execute("SELECT q.id,q.track FROM chat_group_queue q WHERE q.group_id=? ORDER BY (SELECT COUNT(*) FROM chat_group_queue_votes v WHERE v.item_id=q.id) DESC, q.id ASC LIMIT 1",(group,)).fetchone()


def remove_queue_item(db, item_id):
    db.execute("DELETE FROM chat_group_queue_votes WHERE item_id=?",(item_id,))
    db.execute("DELETE FROM chat_group_queue_likes WHERE item_id=?",(item_id,))
    db.execute("DELETE FROM chat_group_queue WHERE id=?",(item_id,))


def reaction_view(db, row):
    return {"id":row[0],"groupId":row[1],"userId":row[2],"user":person(db,row[2]),"emoji":row[3],
            "text":row[4],"positionMs":row[5],"trackId":row[6],"createdAt":row[7]}


def listen_write(db, group, current, position_ms, playing, updated_at, revision, updated_by):
    db.execute("INSERT INTO chat_group_listen(group_id,current,position_ms,is_playing,updated_at,revision,updated_by) VALUES (?,?,?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET current=excluded.current,position_ms=excluded.position_ms,is_playing=excluded.is_playing,updated_at=excluded.updated_at,revision=excluded.revision,updated_by=excluded.updated_by",
               (group,json.dumps(current,ensure_ascii=False) if current is not None else None,int(position_ms),1 if playing else 0,int(updated_at),int(revision),updated_by))


def listen_state(db, group, now=None, uid=None):
    now=int(time.time()*1000) if now is None else int(now)
    owner_row=db.execute("SELECT owner_id FROM chat_groups WHERE id=?",(group,)).fetchone()
    owner_id=owner_row[0] if owner_row else 0
    row=db.execute("SELECT current,position_ms,is_playing,updated_at,revision,updated_by,controller_id,host_only,seek_locked FROM chat_group_listen WHERE group_id=?",(group,)).fetchone()
    current=None; position=0; playing=False; updated=now; revision=0; updated_by=None
    controller_id=owner_id; host_only=False; seek_locked=False
    if row:
        current=json.loads(row[0]) if row[0] else None
        position=row[1]; playing=bool(row[2]); updated=row[3]; revision=row[4]; updated_by=row[5]
        controller_id=row[6] or owner_id; host_only=bool(row[7]); seek_locked=bool(row[8])
        if playing and current:
            duration=int(current.get("durationMs") or 0)
            if duration>0:
                position=row[1]+max(0,now-updated)
                if position>=duration:
                    changed=False; ended=False
                    while current and duration>0 and position>=duration:
                        remaining=position-duration
                        nxt=next_queue_row(db,group)
                        if nxt:
                            remove_queue_item(db,nxt[0])
                            current=json.loads(nxt[1]); position=remaining; duration=int(current.get("durationMs") or 0); changed=True
                            record_track_start(db,group,uid,current,now)
                        else:
                            position=duration; playing=False; changed=True; ended=True; break
                    if changed:
                        revision+=1; updated=now
                        listen_write(db,group,current,position,playing,updated,revision,updated_by)
                        if ended: close_session(db,group,now)
            else:
                position=row[1]+max(0,now-updated)
    current_duration=int(current.get("durationMs") or 0) if current else 0
    has_queue=bool(db.execute("SELECT 1 FROM chat_group_queue WHERE group_id=? LIMIT 1",(group,)).fetchone())
    finished=bool(current and not playing and current_duration>0 and position>=current_duration and not has_queue)
    session=active_session(db,group)
    if current and not session and not finished:
        record_track_start(db,group,uid,current,updated)
        session=active_session(db,group)
    elif session and uid and (current or playing):
        touch_session_participant(db,session,uid)
    queue=[]
    for item in db.execute("SELECT q.id,q.track,q.added_by,q.created_at,(SELECT COUNT(*) FROM chat_group_queue_votes v WHERE v.item_id=q.id),(SELECT COUNT(*) FROM chat_group_queue_likes l WHERE l.item_id=q.id) FROM chat_group_queue q WHERE q.group_id=? ORDER BY (SELECT COUNT(*) FROM chat_group_queue_votes v WHERE v.item_id=q.id) DESC, q.id ASC",(group,)).fetchall():
        entry={"id":item[0],"track":json.loads(item[1]),"addedBy":person(db,item[2]),"addedAt":item[3],"votes":item[4],"likes":item[5],"voted":False,"liked":False}
        if uid:
            entry["voted"]=bool(db.execute("SELECT 1 FROM chat_group_queue_votes WHERE item_id=? AND user_id=?",(item[0],uid)).fetchone())
            entry["liked"]=bool(db.execute("SELECT 1 FROM chat_group_queue_likes WHERE item_id=? AND user_id=?",(item[0],uid)).fetchone())
        queue.append(entry)
    reaction_rows=db.execute("SELECT id,group_id,user_id,emoji,text,position_ms,track_id,created_at FROM chat_group_reactions WHERE group_id=? ORDER BY id DESC LIMIT 30",(group,)).fetchall()
    reactions=[reaction_view(db,item) for item in reversed(reaction_rows)]
    return {"groupId":group,"active":bool(current) or bool(queue) or playing,"current":current,
            "positionMs":max(0,int(position)),"isPlaying":bool(playing),"updatedAt":updated,"revision":revision,
            "queue":queue,"serverNow":now,"ownerId":owner_id,"controllerId":controller_id,
            "controller":person(db,controller_id),"hostOnly":host_only,"seekLocked":seek_locked,
            "sessionId":session or latest_session_id(db,group),"reactions":reactions}


def listen_add(db, group, uid, track):
    now=int(time.time()*1000)
    listen_state(db,group,now,uid)
    row=db.execute("SELECT current,position_ms,is_playing,updated_at,revision,updated_by FROM chat_group_listen WHERE group_id=?",(group,)).fetchone()
    if not row or not row[0]:
        listen_write(db,group,track,0,True,now,(row[4] if row else 0)+1,uid)
        record_track_start(db,group,uid,track,now)
    else:
        db.execute("INSERT INTO chat_group_queue(group_id,track,added_by,created_at) VALUES (?,?,?,?)",
                   (group,json.dumps(track,ensure_ascii=False),uid,now))
        touch_session_participant(db,active_session(db,group),uid)
    return listen_state(db,group,now,uid)


def listen_action(db, group, uid, action, position_ms=0, item_id=0):
    if action not in ("play","pause","seek","next","jump"): raise ValueError("Invalid listening action")
    now=int(time.time()*1000)
    listen_state(db,group,now,uid)
    owner_row=db.execute("SELECT owner_id FROM chat_groups WHERE id=?",(group,)).fetchone()
    owner=owner_row[0] if owner_row else 0
    row=db.execute("SELECT current,position_ms,is_playing,updated_at,revision,updated_by,controller_id,host_only,seek_locked FROM chat_group_listen WHERE group_id=?",(group,)).fetchone()
    current=json.loads(row[0]) if row and row[0] else None
    position=row[1] if row else 0
    playing=bool(row[2]) if row else False
    updated=row[3] if row else now
    revision=row[4] if row else 0
    controller=row[6] if row and row[6] else owner
    host_only=bool(row[7]) if row else False
    seek_locked=bool(row[8]) if row else False
    if seek_locked and action=="seek": raise ChatError("seek_locked","Seeking is locked by the host")
    if host_only and uid!=controller: raise ChatError("host_only","Only the host can control playback")
    duration=int(current.get("durationMs") or 0) if current else 0
    ended=False; started=None
    if action=="play":
        if not current:
            nxt=next_queue_row(db,group)
            if not nxt: raise ChatError("not_found","Nothing to play")
            remove_queue_item(db,nxt[0])
            current=json.loads(nxt[1]); position=0; duration=int(current.get("durationMs") or 0); started=current
        elif duration>0 and position>=duration:
            position=0; started=current
        playing=True
    elif action=="pause":
        if playing:
            position+=max(0,now-updated)
            if duration>0: position=min(position,duration)
        playing=False
    elif action=="seek":
        if type(position_ms) is not int or position_ms<0 or position_ms>=2**53: raise ValueError("Invalid seek position")
        position=min(position_ms,duration) if duration>0 else position_ms
    elif action=="next":
        nxt=next_queue_row(db,group)
        if nxt:
            remove_queue_item(db,nxt[0])
            current=json.loads(nxt[1]); position=0; playing=True; started=current
        else:
            if current and duration>0: position=duration
            playing=False; ended=True
    elif action=="jump":
        item=identity(item_id)
        nxt=db.execute("SELECT q.id,q.track FROM chat_group_queue q WHERE q.id=? AND q.group_id=?",(item,group)).fetchone()
        if not nxt: raise ChatError("not_found","Queued track not found")
        remove_queue_item(db,nxt[0])
        current=json.loads(nxt[1]); position=0; playing=True; started=current
    if started:
        record_track_start(db,group,uid,started,now)
    else:
        touch_session_participant(db,active_session(db,group),uid)
    listen_write(db,group,current,position,playing,now,revision+1,uid)
    if ended: close_session(db,group,now)
    return listen_state(db,group,now,uid)


def listen_vote(db, group, uid, item_id, active):
    if type(active) is not bool: raise ValueError("Invalid vote")
    identity(item_id)
    if not db.execute("SELECT 1 FROM chat_group_queue WHERE id=? AND group_id=?",(item_id,group)).fetchone():
        raise ChatError("not_found","Queued track not found")
    if active: db.execute("INSERT OR IGNORE INTO chat_group_queue_votes(group_id,item_id,user_id,created_at) VALUES (?,?,?,?)",(group,item_id,uid,int(time.time()*1000)))
    else: db.execute("DELETE FROM chat_group_queue_votes WHERE item_id=? AND user_id=?",(item_id,uid))
    touch_session_participant(db,active_session(db,group),uid)
    return listen_state(db,group,uid=uid)


def listen_like(db, group, uid, item_id, active):
    if type(active) is not bool: raise ValueError("Invalid like")
    identity(item_id)
    if not db.execute("SELECT 1 FROM chat_group_queue WHERE id=? AND group_id=?",(item_id,group)).fetchone():
        raise ChatError("not_found","Queued track not found")
    if active: db.execute("INSERT OR IGNORE INTO chat_group_queue_likes(group_id,item_id,user_id,created_at) VALUES (?,?,?,?)",(group,item_id,uid,int(time.time()*1000)))
    else: db.execute("DELETE FROM chat_group_queue_likes WHERE item_id=? AND user_id=?",(item_id,uid))
    touch_session_participant(db,active_session(db,group),uid)
    return listen_state(db,group,uid=uid)


def listen_settings(db, group, uid, payload):
    if not isinstance(payload,dict) or not payload or not set(payload)<={"hostOnly","seekLocked","controllerId"}:
        raise ValueError("Invalid room settings")
    group_row(db,uid,group)
    owner=db.execute("SELECT owner_id FROM chat_groups WHERE id=?",(group,)).fetchone()[0]
    row=db.execute("SELECT controller_id,host_only,seek_locked,revision FROM chat_group_listen WHERE group_id=?",(group,)).fetchone()
    controller=(row[0] if row and row[0] else owner)
    if uid not in (controller,owner): raise ChatError("forbidden","Only the host can manage the room")
    host_only=bool(row[1]) if row else False
    seek_locked=bool(row[2]) if row else False
    revision=(row[3] if row else 0)+1
    if "hostOnly" in payload:
        if type(payload["hostOnly"]) is not bool: raise ValueError("Invalid host setting")
        host_only=payload["hostOnly"]
    if "seekLocked" in payload:
        if type(payload["seekLocked"]) is not bool: raise ValueError("Invalid seek lock")
        seek_locked=payload["seekLocked"]
    if "controllerId" in payload:
        target=identity(payload["controllerId"])
        if not db.execute("SELECT 1 FROM chat_group_members WHERE group_id=? AND user_id=?",(group,target)).fetchone():
            raise ValueError("Invalid host")
        controller=target
    now=int(time.time()*1000)
    if row:
        db.execute("UPDATE chat_group_listen SET controller_id=?,host_only=?,seek_locked=?,revision=?,updated_by=? WHERE group_id=?",
                   (controller,1 if host_only else 0,1 if seek_locked else 0,revision,uid,group))
    else:
        db.execute("INSERT INTO chat_group_listen(group_id,current,position_ms,is_playing,updated_at,revision,updated_by,controller_id,host_only,seek_locked) VALUES (?,NULL,0,0,?,?,?,?,?,?)",
                   (group,now,revision,uid,controller,1 if host_only else 0,1 if seek_locked else 0))
    return listen_state(db,group,uid=uid)


def listen_history(db, group, uid, limit=20):
    group_row(db,uid,group)
    limit=max(1,min(int(limit),50))
    sessions=[]
    for sid,started,ended,creator in db.execute("SELECT id,started_at,ended_at,created_by FROM chat_group_sessions WHERE group_id=? ORDER BY id DESC LIMIT ?",(group,limit)).fetchall():
        tracks=[]
        for raw,at,added_by in db.execute("SELECT track,started_at,added_by FROM chat_group_session_tracks WHERE session_id=? ORDER BY id LIMIT 200",(sid,)).fetchall():
            tracks.append({"track":json.loads(raw),"startedAt":at,"addedBy":person(db,added_by) if added_by else None})
        participants=[person(db,item[0]) for item in db.execute("SELECT user_id FROM chat_group_session_participants WHERE session_id=? ORDER BY user_id",(sid,)).fetchall() if person(db,item[0])]
        sessions.append({"id":sid,"groupId":group,"startedAt":started,"endedAt":ended,"createdBy":person(db,creator) if creator else None,"participants":participants,"tracks":tracks})
    return {"sessions":sessions}


def listen_save_tracks(db, group, uid, session_id=None, include_queue=False):
    group_row(db,uid,group)
    if session_id is None:
        row=db.execute("SELECT id FROM chat_group_sessions WHERE group_id=? ORDER BY id DESC LIMIT 1",(group,)).fetchone()
        if not row: raise ChatError("not_found","Nothing to save")
        session_id=row[0]
    else:
        identity(session_id)
        if not db.execute("SELECT 1 FROM chat_group_sessions WHERE id=? AND group_id=?",(session_id,group)).fetchone():
            raise ChatError("not_found","Session not found")
    tracks=[]; seen=set()
    def add(track):
        if isinstance(track,dict) and type(track.get("id")) is int and track["id"] not in seen:
            seen.add(track["id"]); tracks.append(track)
    for (raw,) in db.execute("SELECT track FROM chat_group_session_tracks WHERE session_id=? ORDER BY id",(session_id,)).fetchall():
        add(json.loads(raw))
    if include_queue:
        for item in db.execute("SELECT q.track FROM chat_group_queue q WHERE q.group_id=? ORDER BY (SELECT COUNT(*) FROM chat_group_queue_votes v WHERE v.item_id=q.id) DESC, q.id ASC",(group,)).fetchall():
            add(json.loads(item[0]))
    return tracks[:200]


def listen_react(db, group, uid, payload):
    if not isinstance(payload,dict) or not payload or not set(payload)<={"emoji","text","positionMs"}:
        raise ValueError("Invalid reaction")
    emoji=payload.get("emoji"); text=payload.get("text"); position_ms=payload.get("positionMs")
    if emoji is not None and (not isinstance(emoji,str) or emoji not in REACTION_EMOJIS): raise ValueError("Invalid reaction emoji")
    if text is not None:
        if not isinstance(text,str): raise ValueError("Invalid reaction text")
        text=text.strip()
        if not text or len(text)>140 or any(ord(ch)<32 and ch not in "\n\t" for ch in text): raise ValueError("Invalid reaction text")
    if emoji is None and text is None: raise ValueError("Reaction is empty")
    if position_ms is not None and (type(position_ms) is not int or position_ms<0 or position_ms>=2**53): raise ValueError("Invalid reaction position")
    now=int(time.time()*1000)
    state=listen_state(db,group,now,uid)
    current=state["current"]
    if position_ms is not None:
        if not current: raise ChatError("not_found","Nothing is playing")
        duration=int(current.get("durationMs") or 0)
        if duration>0: position_ms=min(position_ms,duration)
    track_id=current.get("id") if current else None
    cursor=db.execute("INSERT INTO chat_group_reactions(group_id,user_id,emoji,text,position_ms,track_id,created_at) VALUES (?,?,?,?,?,?,?)",(group,uid,emoji,text,position_ms,track_id,now))
    touch_session_participant(db,active_session(db,group),uid)
    row=db.execute("SELECT id,group_id,user_id,emoji,text,position_ms,track_id,created_at FROM chat_group_reactions WHERE id=?",(cursor.lastrowid,)).fetchone()
    return reaction_view(db,row)


def listen_reactions(db, group, uid, track_id=None, limit=100):
    group_row(db,uid,group)
    limit=max(1,min(int(limit),200))
    if track_id is not None:
        identity(track_id)
        rows=db.execute("SELECT id,group_id,user_id,emoji,text,position_ms,track_id,created_at FROM chat_group_reactions WHERE group_id=? AND track_id=? ORDER BY id DESC LIMIT ?",(group,track_id,limit)).fetchall()
    else:
        rows=db.execute("SELECT id,group_id,user_id,emoji,text,position_ms,track_id,created_at FROM chat_group_reactions WHERE group_id=? ORDER BY id DESC LIMIT ?",(group,limit)).fetchall()
    return {"reactions":[reaction_view(db,item) for item in reversed(rows)]}


def invite_code(raw):
    if not isinstance(raw,str): raise ChatError("invite_not_found","Invite not found or expired")
    code=raw.strip().upper()
    if not re.fullmatch(r"[A-F0-9]{10}",code): raise ChatError("invite_not_found","Invite not found or expired")
    return code


def create_invite(db, uid, group, ttl_hours=24):
    group_row(db,uid,group)
    if type(ttl_hours) is not int or not 1<=ttl_hours<=168: raise ValueError("Invalid invite lifetime")
    now=int(time.time()*1000)
    expires=now+ttl_hours*3600*1000
    for _ in range(8):
        code=secrets.token_hex(5).upper()
        if not db.execute("SELECT 1 FROM chat_group_invites WHERE code=?",(code,)).fetchone():
            db.execute("INSERT INTO chat_group_invites(code,group_id,created_by,created_at,expires_at) VALUES (?,?,?,?,?)",(code,group,uid,now,expires))
            return {"code":code,"groupId":group,"expiresAt":expires}
    raise ChatError("upstream","Could not create invite")


def invite_row(db, code):
    code=invite_code(code)
    row=db.execute("SELECT i.code,i.group_id,i.created_by,i.created_at,i.expires_at,i.uses,g.title,g.owner_id FROM chat_group_invites i JOIN chat_groups g ON g.id=i.group_id WHERE i.code=?",(code,)).fetchone()
    if not row or row[4]<=int(time.time()*1000): raise ChatError("invite_not_found","Invite not found or expired")
    return row


def invite_preview(db, uid, code):
    row=invite_row(db,code)
    member_count=db.execute("SELECT COUNT(*) FROM chat_group_members WHERE group_id=?",(row[1],)).fetchone()[0]
    joined=bool(db.execute("SELECT 1 FROM chat_group_members WHERE group_id=? AND user_id=?",(row[1],uid)).fetchone())
    return {"code":row[0],"groupId":row[1],"title":row[6],"ownerId":row[7],"memberCount":member_count,"expiresAt":row[4],"joined":joined}


def join_invite(db, uid, code):
    row=invite_row(db,code)
    group=row[1]
    if db.execute("SELECT 1 FROM chat_group_members WHERE group_id=? AND user_id=?",(group,uid)).fetchone():
        return group_view(db,group)
    if not available(db,uid): raise ChatError("unavailable","This account is not available in chat")
    if blocked(db,uid,row[2]): raise ChatError("blocked","Messaging is blocked")
    members=[item[0] for item in db.execute("SELECT user_id FROM chat_group_members WHERE group_id=?",(group,)).fetchall()]
    if len(members)>=MAX_GROUP_MEMBERS: raise ChatError("group_full","This group is full")
    for member in members:
        if blocked(db,uid,member): raise ChatError("blocked","Messaging is blocked")
    now=int(time.time()*1000)
    max_read=db.execute("SELECT COALESCE(MAX(id),0) FROM chat_group_messages WHERE group_id=?",(group,)).fetchone()[0]
    db.execute("INSERT INTO chat_group_members(group_id,user_id,read_id,archived,joined_at) VALUES (?,?,?,0,?)",(group,uid,max_read,now))
    db.execute("UPDATE chat_group_invites SET uses=uses+1 WHERE code=?",(row[0],))
    return group_view(db,group)


def inbox(db, uid):
    rows = db.execute("SELECT t.id,CASE WHEN t.low=? THEN t.high ELSE t.low END,m.read_id FROM chat_threads t JOIN chat_members m ON m.thread_id=t.id WHERE m.user_id=? AND m.archived=0 ORDER BY (SELECT MAX(id) FROM chat_messages WHERE thread_id=t.id) DESC LIMIT 100",(uid,uid)).fetchall()
    conversations=[]
    unread=db.execute("SELECT COUNT(*) FROM chat_messages s JOIN chat_members m ON m.thread_id=s.thread_id WHERE m.user_id=? AND m.archived=0 AND s.sender_id!=? AND s.id>m.read_id",(uid,uid)).fetchone()[0]
    for thread,peer,read_id in rows:
        latest=db.execute("SELECT * FROM chat_messages WHERE thread_id=? ORDER BY id DESC LIMIT 1",(thread,)).fetchone()
        count=db.execute("SELECT COUNT(*) FROM chat_messages WHERE thread_id=? AND sender_id!=? AND id>?",(thread,uid,read_id)).fetchone()[0]
        preview=message(latest) if latest else None
        if preview: preview["text"]=preview["text"][:200]
        conversations.append({"id":thread,"kind":"direct","peer":person(db,peer),"lastMessage":preview,"unread":count,"blocked":blocked(db,uid,peer)})
    group_rows=db.execute("SELECT g.id,g.title,g.owner_id,m.read_id,(SELECT COUNT(*) FROM chat_group_members x WHERE x.group_id=g.id) FROM chat_groups g JOIN chat_group_members m ON m.group_id=g.id WHERE m.user_id=? AND m.archived=0",(uid,)).fetchall()
    for group,title,owner,read_id,member_count in group_rows:
        latest=db.execute("SELECT * FROM chat_group_messages WHERE group_id=? ORDER BY id DESC LIMIT 1",(group,)).fetchone()
        count=db.execute("SELECT COUNT(*) FROM chat_group_messages WHERE group_id=? AND sender_id!=? AND id>?",(group,uid,read_id)).fetchone()[0]
        unread+=count
        preview=group_message(db,latest) if latest else None
        if preview: preview["text"]=preview["text"][:200]
        conversations.append({"id":group,"kind":"group","peer":None,"title":title,"ownerId":owner,"memberCount":member_count,"lastMessage":preview,"unread":count,"blocked":False})
    conversations.sort(key=lambda item:(item["lastMessage"]["createdAt"] if item["lastMessage"] else 0),reverse=True)
    return {"conversations":conversations[:100],"unread":unread,"meId":uid}


def archive(db, uid, thread):
    peer_id(db,uid,thread)
    db.execute("UPDATE chat_members SET archived=1,read_id=MAX(read_id,COALESCE((SELECT MAX(id) FROM chat_messages WHERE thread_id=?),0)) WHERE thread_id=? AND user_id=?",(thread,thread,uid))


def block(db, uid, peer, enabled):
    identity(peer)
    if peer==uid or type(enabled) is not bool: raise ValueError("Invalid block")
    if enabled and not person(db,peer): raise ChatError("unavailable","Chat user not found")
    if enabled: db.execute("INSERT OR IGNORE INTO chat_blocks VALUES (?,?)",(uid,peer))
    else: db.execute("DELETE FROM chat_blocks WHERE owner=? AND peer=?",(uid,peer))


def report(db, uid, thread, reason):
    peer=peer_id(db,uid,thread)
    if reason not in ("spam","harassment"): raise ValueError("Invalid report reason")
    db.execute("INSERT OR IGNORE INTO chat_reports(reporter,peer,thread_id,reason,created_at) VALUES (?,?,?,?,?)",(uid,peer,thread,reason,int(time.time()*1000)))
    block(db,uid,peer,True); archive(db,uid,thread)


class Service:
    def __init__(self, database, db_lock, relay):
        self.database,self.db_lock,self.relay=database,db_lock,relay
        self.cache=Flights(limit=128,cache_bytes=2*1024*1024)

    def get(self, path, token, missing=False):
        with self.relay.admission("metadata"), self.relay.open(API+path,token=token) as response:
            if response.status==404 and missing: return None
            if response.status==401: raise MediaError(401,"SoundCloud session expired; sign in again")
            if response.status!=200: raise ChatError("upstream","Could not verify SoundCloud data")
            try: return json.loads(self.relay.read(response,2*1024*1024))
            except (ValueError,TypeError): raise ChatError("upstream","Could not read SoundCloud data") from None

    def mutual(self, uid, peer, token, fresh=False):
        def matches(data, expected):
            if not isinstance(data,dict): return False
            try: return int(data.get("id") or data["urn"].rsplit(":",1)[-1])==expected
            except (ValueError,KeyError,TypeError): return False
        def check():
            return matches(self.get(f"/me/followings/soundcloud:users:{peer}",token,True),peer) and matches(self.get(f"/users/soundcloud:users:{peer}/followings/soundcloud:users:{uid}",token,True),uid)
        if fresh: return check()
        return self.cache.run(("mutual",uid,peer,hashlib.sha256(token.encode()).digest()),check,ttl=60,size=lambda _:32)

    def attachment(self, raw, token):
        if raw is None: return None
        if not isinstance(raw,dict) or set(raw)!={"kind","id"} or raw["kind"] not in ("track","playlist"): raise ValueError("Invalid music attachment")
        item_id=identity(raw["id"]);kind=raw["kind"]
        data=self.get(f"/{'tracks' if kind=='track' else 'playlists'}/soundcloud:{'tracks' if kind=='track' else 'playlists'}:{item_id}",token)
        if data.get("sharing")=="private" or not public_url(data.get("permalink_url")): raise ChatError("private_attachment","Only public SoundCloud music can be shared")
        return {"id":item_id,"kind":kind,"title":str(data.get("title",""))[:512],"artist":str((data.get("user") or {}).get("username",""))[:200],"url":public_url(data.get("permalink_url")),"artworkUrl":public_url(data.get("artwork_url"),True),"album":bool(data.get("is_album") or data.get("playlist_type")=="album" or data.get("set_type")=="album"),"durationMs":max(0,int(data.get("duration") or data.get("full_duration") or 0))}

    def pasted_attachment(self, text, token):
        if not isinstance(text,str): return None
        match=re.search(r"https://(?:www\.)?soundcloud\.com/[^\s<>]+",text)
        if not match: return None
        link=public_url(match.group(0).rstrip(".,;!?)"))
        if not link: return None
        try:
            resolved=self.get("/resolve?url="+urllib.parse.quote(link,safe=""),token)
            kind=resolved.get("kind")
            if kind not in ("track","playlist"): return None
            return self.attachment({"kind":kind,"id":int(resolved.get("id") or resolved["urn"].rsplit(":",1)[-1])},token)
        except (ChatError,MediaError,TimeoutError,ValueError,KeyError,TypeError): return None

    def create_playlist(self, token, title, tracks):
        payload={"playlist":{"title":title[:80],"sharing":"private","tracks":[{"urn":f"soundcloud:tracks:{track['id']}"} for track in tracks[:200]]}}
        body=json.dumps(payload).encode()
        with self.relay.admission("metadata"), self.relay.open(API+"/playlists",token=token,method="POST",body=body,headers={"Content-Type":"application/json"}) as response:
            if response.status==401: raise MediaError(401,"SoundCloud session expired; sign in again")
            if response.status not in (200,201): raise ChatError("upstream","Could not save playlist")
            try: data=json.loads(self.relay.read(response,2*1024*1024))
            except (ValueError,TypeError): raise ChatError("upstream","Could not read SoundCloud data") from None
            try: playlist_id=int(data.get("id") or data.get("urn","").rsplit(":",1)[-1])
            except (ValueError,KeyError,TypeError): raise ChatError("upstream","SoundCloud did not return a playlist") from None
            return {"id":playlist_id,"title":str(data.get("title",title))[:512],"permalinkUrl":public_url(data.get("permalink_url")),"trackCount":len(tracks[:200])}

    def following_ids(self, uid, token):
        def fetch():
            result=set()
            for offset in range(0,10000,200):
                data=self.get(f"/me/followings?limit=200&offset={offset}",token)
                items=data.get("collection",[]) if isinstance(data,dict) else data
                if not isinstance(items,list): raise ChatError("upstream","Could not read SoundCloud follows")
                for item in items:
                    try: result.add(int(item.get("id") or item["urn"].rsplit(":",1)[-1]))
                    except (ValueError,KeyError,TypeError): continue
                if len(items)<200: return result
            raise ChatError("upstream","Too many follows to verify at once")
        return self.cache.run(("following",uid,hashlib.sha256(token.encode()).digest()),fetch,ttl=60,size=lambda value:len(value)*16)

    def contacts(self, uid, token):
        contacts=[];degraded=False
        try: following=self.following_ids(uid,token)
        except (ChatError,MediaError,TimeoutError): following=set();degraded=True
        with self.db_lock,self.database() as db:
            peers=[]
            for row in db.execute("SELECT u.id FROM users u LEFT JOIN chat_profiles p ON p.id=u.id WHERE u.id!=? AND u.status='approved' ORDER BY COALESCE(p.username,u.username),u.id",(uid,)):
                if row[0] in following and not blocked(db,uid,row[0]): peers.append(row[0])
                if len(peers)>=200: break
            blocked_people=[person(db,row[0]) for row in db.execute("SELECT peer FROM chat_blocks WHERE owner=?",(uid,))]
        for peer in peers:
            if peer not in following: continue
            try:
                if not self.mutual(uid,peer,token): continue
                with self.db_lock,self.database() as db:
                    if available(db,peer) and not blocked(db,uid,peer): contacts.append(person(db,peer))
            except (ChatError,MediaError,TimeoutError): degraded=True
        return {"contacts":contacts,"blocked":[person for person in blocked_people if person],"degraded":degraded}

    def handle(self, handler, path, uid, token):
        verb=handler.command
        if path=="/v1/chat/activate" and verb=="POST":
            if handler.body(MAX_BODY)!={}: raise ValueError("Activation takes no profile fields")
            profile=self.get("/me",token)
            with self.db_lock,self.database() as db: result=activate(db,uid,profile)
            return handler.reply(200,result)
        if path=="/v1/chat/contacts" and verb=="GET": return handler.reply(200,self.contacts(uid,token))
        if path=="/v1/chat/inbox" and verb=="GET":
            with self.db_lock,self.database() as db: result=inbox(db,uid)
            return handler.reply(200,result)
        if path=="/v1/chat/threads" and verb=="POST":
            body=handler.body(MAX_BODY)
            if set(body)!={"peerId"}: raise ValueError("Invalid conversation fields")
            peer=identity(body["peerId"])
            with self.db_lock,self.database() as db:
                if not person(db,uid): raise ChatError("inactive","Open Fastcloud messages first")
                require_peer(db,uid,peer)
            if not self.mutual(uid,peer,token,True): raise ChatError("mutual_required","Mutual SoundCloud following is required")
            with self.db_lock,self.database() as db: result=open_thread(db,uid,peer)
            return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/threads/(\d+)/(messages|read|archive|report)",path)
        if match:
            thread=int(match[1]);action=match[2]
            with self.db_lock,self.database() as db: peer=peer_id(db,uid,thread)
            if action=="messages" and verb=="GET":
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                with self.db_lock,self.database() as db: result=messages(db,uid,thread,before=int(query.get("before",[0])[0]),after=int(query.get("after",[0])[0])); eligible=available(db,peer) and not result["blocked"]
                try: result["canSend"]=eligible and self.mutual(uid,peer,token)
                except (ChatError,MediaError,TimeoutError): result["canSend"]=False
                return handler.reply(200,result)
            if action=="messages" and verb=="POST":
                body=handler.body(MAX_BODY)
                if set(body)!={"text","nonce","attachment"}: raise ValueError("Invalid message fields")
                if not isinstance(body["text"],str) or len(body["text"])>4000 or any(ord(ch)<32 and ch not in "\n\t" for ch in body["text"]): raise ValueError("Invalid message text")
                if not body["text"].strip() and body["attachment"] is None: raise ValueError("Message is empty")
                request_hash=hashlib.sha256(json.dumps({"thread":thread,"text":body["text"].strip(),"attachment":body["attachment"]},sort_keys=True).encode()).hexdigest()
                # A retry acknowledges the already committed message even if follows
                # changed afterwards. It cannot submit different text or music.
                with self.db_lock,self.database() as db:
                    prior=db.execute("SELECT * FROM chat_messages WHERE sender_id=? AND nonce=?",(uid,body["nonce"] if isinstance(body["nonce"],str) else "")).fetchone()
                    if prior:
                        saved=message(prior);attachment=saved["attachment"]
                        expected=None if attachment is None else {"kind":attachment["kind"],"id":attachment["id"]}
                        if prior[1]!=thread or (prior[7] and prior[7]!=request_hash) or (not prior[7] and (prior[3]!=body["text"].strip() or body["attachment"]!=expected)): raise ChatError("conflict","Message nonce already used")
                        return handler.reply(200,saved)
                    require_peer(db,uid,peer)
                    check_rate(db,uid,int(time.time()*1000))
                if not self.mutual(uid,peer,token,True): raise ChatError("mutual_required","Mutual SoundCloud following is required")
                body["attachment"]=self.attachment(body["attachment"],token) if body["attachment"] is not None else self.pasted_attachment(body["text"],token)
                with self.db_lock,self.database() as db: result=send(db,uid,thread,body,request_hash)
                return handler.reply(200,result)
            if verb=="POST":
                body=handler.body(MAX_BODY)
                with self.db_lock,self.database() as db:
                    if action=="read" and set(body)=={"through"}: mark_read(db,uid,thread,body["through"])
                    elif action=="archive" and not body: archive(db,uid,thread)
                    elif action=="report" and set(body)=={"reason"}: report(db,uid,thread,body["reason"])
                    else: raise ValueError("Invalid chat action")
                return handler.reply(200,{"ok":True})
        if path=="/v1/chat/groups" and verb=="POST":
            body=handler.body(MAX_BODY)
            if set(body)!={"name","memberIds"} or not isinstance(body["name"],str) or not isinstance(body["memberIds"],list) or not 1<=len(body["memberIds"])<=9: raise ValueError("Invalid group")
            name=body["name"].strip()
            if not name or len(name)>80 or any(ord(ch)<32 for ch in name): raise ValueError("Invalid group name")
            members=[]
            for raw in body["memberIds"]:
                peer=identity(raw)
                if peer==uid or peer in members: raise ValueError("Invalid group members")
                members.append(peer)
            with self.db_lock,self.database() as db:
                if not person(db,uid): raise ChatError("inactive","Open Fastcloud messages first")
                for peer in members:
                    if not available(db,peer): raise ChatError("unavailable","This user is not available in chat")
                    if blocked(db,uid,peer): raise ChatError("blocked","Messaging is blocked")
            for peer in members:
                if not self.mutual(uid,peer,token): raise ChatError("mutual_required","Mutual SoundCloud following is required")
            with self.db_lock,self.database() as db: result=create_group(db,uid,name,members)
            return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/groups/(\d+)(?:/(messages|read|leave))?",path)
        if match:
            group=int(match[1]);action=match[2]
            if action is None and verb=="GET":
                with self.db_lock,self.database() as db:
                    group_row(db,uid,group); result=group_view(db,group)
                return handler.reply(200,result)
            if action=="messages" and verb=="GET":
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                with self.db_lock,self.database() as db: result=group_messages(db,uid,group,before=int(query.get("before",[0])[0]),after=int(query.get("after",[0])[0]))
                return handler.reply(200,result)
            if action=="messages" and verb=="POST":
                body=handler.body(MAX_BODY)
                if set(body)!={"text","nonce","attachment"}: raise ValueError("Invalid message fields")
                if not isinstance(body["text"],str) or len(body["text"])>4000 or any(ord(ch)<32 and ch not in "\n\t" for ch in body["text"]): raise ValueError("Invalid message text")
                if not body["text"].strip() and body["attachment"] is None: raise ValueError("Message is empty")
                request_hash=hashlib.sha256(json.dumps({"group":group,"text":body["text"].strip(),"attachment":body["attachment"]},sort_keys=True).encode()).hexdigest()
                with self.db_lock,self.database() as db:
                    group_row(db,uid,group)
                    prior=db.execute("SELECT * FROM chat_group_messages WHERE sender_id=? AND nonce=?",(uid,body["nonce"] if isinstance(body["nonce"],str) else "")).fetchone()
                    if prior:
                        saved=group_message(db,prior);attachment=saved["attachment"]
                        expected=None if attachment is None else {"kind":attachment["kind"],"id":attachment["id"]}
                        if prior[1]!=group or (prior[7] and prior[7]!=request_hash) or (not prior[7] and (prior[3]!=body["text"].strip() or body["attachment"]!=expected)): raise ChatError("conflict","Message nonce already used")
                        return handler.reply(200,saved)
                    if not available(db,uid): raise ChatError("unavailable","This account is not available in chat")
                    check_rate(db,uid,int(time.time()*1000))
                body["attachment"]=self.attachment(body["attachment"],token) if body["attachment"] is not None else self.pasted_attachment(body["text"],token)
                with self.db_lock,self.database() as db: result=send_group(db,uid,group,body,request_hash)
                return handler.reply(200,result)
            if action=="read" and verb=="POST":
                body=handler.body(MAX_BODY)
                if set(body)!={"through"}: raise ValueError("Invalid chat action")
                with self.db_lock,self.database() as db: mark_group_read(db,uid,group,body["through"])
                return handler.reply(200,{"ok":True})
            if action=="leave" and verb=="POST":
                body=handler.body(MAX_BODY)
                if body: raise ValueError("Invalid chat action")
                with self.db_lock,self.database() as db: leave_group(db,uid,group)
                return handler.reply(200,{"ok":True})
        match=re.fullmatch(r"/v1/chat/groups/(\d+)/listen/queue/(\d+)/(vote|like)",path)
        if match:
            group=int(match[1]); item_id=int(match[2]); queue_action=match[3]
            if verb!="POST": raise ValueError("Invalid queue action")
            body=handler.body(MAX_BODY)
            if set(body)!={"active"} or type(body["active"]) is not bool: raise ValueError("Invalid queue action")
            with self.db_lock,self.database() as db:
                group_row(db,uid,group)
                if queue_action=="vote": result=listen_vote(db,group,uid,item_id,body["active"])
                else: result=listen_like(db,group,uid,item_id,body["active"])
            return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/groups/(\d+)/listen(?:/(queue|playback|settings|host|save|history|reactions))?",path)
        if match:
            group=int(match[1]);action=match[2]
            if action is None and verb=="GET":
                with self.db_lock,self.database() as db: result=listen_state(db,group,uid=uid)
                return handler.reply(200,result)
            if action=="queue" and verb=="POST":
                body=handler.body(MAX_BODY)
                if set(body)!={"trackId"}: raise ValueError("Invalid queue track")
                track_id=identity(body["trackId"])
                track=self.attachment({"kind":"track","id":track_id},token)
                with self.db_lock,self.database() as db: result=listen_add(db,group,uid,track)
                return handler.reply(200,result)
            if action=="playback" and verb=="POST":
                body=handler.body(MAX_BODY)
                if not set(body)<= {"action","positionMs","itemId"} or not isinstance(body.get("action"),str): raise ValueError("Invalid playback action")
                with self.db_lock,self.database() as db: result=listen_action(db,group,uid,body["action"],body.get("positionMs",0),body.get("itemId",0))
                return handler.reply(200,result)
            if action=="settings" and verb=="POST":
                body=handler.body(MAX_BODY)
                with self.db_lock,self.database() as db: result=listen_settings(db,group,uid,body)
                return handler.reply(200,result)
            if action=="host" and verb=="POST":
                body=handler.body(MAX_BODY)
                if set(body)!={"userId"}: raise ValueError("Invalid host transfer")
                with self.db_lock,self.database() as db:
                    group_row(db,uid,group)
                    result=listen_settings(db,group,uid,{"controllerId":body["userId"]})
                return handler.reply(200,result)
            if action=="history" and verb=="GET":
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                with self.db_lock,self.database() as db:
                    result=listen_history(db,group,uid,int(query.get("limit",[20])[0]))
                return handler.reply(200,result)
            if action=="reactions" and verb=="GET":
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
                track_id=int(query["trackId"][0]) if "trackId" in query else None
                limit=int(query.get("limit",[100])[0])
                with self.db_lock,self.database() as db:
                    result=listen_reactions(db,group,uid,track_id,limit)
                return handler.reply(200,result)
            if action=="reactions" and verb=="POST":
                body=handler.body(MAX_BODY)
                with self.db_lock,self.database() as db:
                    group_row(db,uid,group)
                    result=listen_react(db,group,uid,body)
                return handler.reply(200,result)
            if action=="save" and verb=="POST":
                body=handler.body(MAX_BODY)
                if not isinstance(body,dict) or "title" not in body or not set(body)<={"title","sessionId","includeQueue"}: raise ValueError("Invalid playlist save")
                title=body["title"]
                if not isinstance(title,str): raise ValueError("Invalid playlist title")
                title=title.strip()
                if not title or len(title)>80 or any(ord(ch)<32 for ch in title): raise ValueError("Invalid playlist title")
                session_id=body.get("sessionId")
                include_queue=body.get("includeQueue",False)
                if type(include_queue) is not bool: raise ValueError("Invalid playlist save")
                with self.db_lock,self.database() as db: tracks=listen_save_tracks(db,group,uid,session_id,include_queue)
                if not tracks: raise ChatError("not_found","Nothing to save")
                result=self.create_playlist(token,title,tracks)
                return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/groups/(\d+)/invites",path)
        if match:
            group=int(match[1])
            if verb!="POST": raise ValueError("Invalid invite request")
            body=handler.body(MAX_BODY)
            if not set(body)<={"expiresInHours"}: raise ValueError("Invalid invite request")
            with self.db_lock,self.database() as db:
                result=create_invite(db,uid,group,body.get("expiresInHours",24))
            return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/invites/([A-Za-z0-9]+)",path)
        if match and verb=="GET":
            with self.db_lock,self.database() as db: result=invite_preview(db,uid,match[1])
            return handler.reply(200,result)
        match=re.fullmatch(r"/v1/chat/invites/([A-Za-z0-9]+)/join",path)
        if match and verb=="POST":
            body=handler.body(MAX_BODY)
            if body: raise ValueError("Invalid invite join")
            with self.db_lock,self.database() as db: result=join_invite(db,uid,match[1])
            return handler.reply(200,result)
        if path=="/v1/chat/block" and verb=="POST":
            body=handler.body(MAX_BODY)
            if set(body)!={"peerId","blocked"}: raise ValueError("Invalid block fields")
            with self.db_lock,self.database() as db: block(db,uid,body["peerId"],body["blocked"])
            return handler.reply(200,{"ok":True})
        return handler.reply(404,{"error":"Unknown chat endpoint"})

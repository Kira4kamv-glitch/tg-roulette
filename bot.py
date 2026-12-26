#!/usr/bin/env python3
"""
tg-roulette — anonymous random-chat Telegram bot ("Find Someone Special").

Commands: /next /stop /link /rules /media /profile /premium /invite /blocklist /del
Extras:   /filter /block /whoami  |  admin: /grant [id] [days], /revoke [id]
Design:
  - anonymous relay; identity never shown unless someone uses /link
  - typing indicator shown in the partner's chat while relaying
  - premium = real gender filter (both ways) + unlimited searches + all media + priority
  - new-user placement boost (boys-then-a-girl schedule)
  - premium paid via UPI QR; admin approves with one tap OR /grant <id> <days>

Config: ~/.config/tg-roulette/config.json   ->  run: python3 bot.py
"""
import json, os, sqlite3, time, html, traceback, threading, random, re, socket
from urllib.parse import quote
import requests

# Never let a stuck DNS lookup / dead socket hang the whole process silently.
socket.setdefaulttimeout(20)

def log(*a):
    print(*a, flush=True)

CONFIG_PATH = os.path.expanduser("~/.config/tg-roulette/config.json")
DB_PATH     = os.path.expanduser("~/.config/tg-roulette/bot.db")

DEFAULT_CFG = {"token": "PUT_BOT_TOKEN_HERE", "admin_id": 0, "upi_qr": "", "upi_id": "",
               "free_searches_per_day": 20, "invite_reward": 5,
               "invites_for_premium": 5, "premium_invite_days": 7,
               "premium_price": 499, "premium_days": 30}

def load_config():
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        json.dump(DEFAULT_CFG, open(CONFIG_PATH, "w"), indent=2)
    cfg = json.load(open(CONFIG_PATH))
    for k, v in DEFAULT_CFG.items(): cfg.setdefault(k, v)
    return cfg

CFG   = load_config()
TOKEN = CFG["token"]
ADMIN = int(CFG.get("admin_id") or 0)
API   = f"https://api.telegram.org/bot{TOKEN}"

# ---------------------------------------------------------------- db
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, nickname TEXT DEFAULT 'Stranger', age INTEGER, gender TEXT DEFAULT 'o',
  about TEXT, media TEXT DEFAULT 'text,photo,video,voice,sticker,animation',
  searches INTEGER DEFAULT 0, last_refill INTEGER DEFAULT 0, invites INTEGER DEFAULT 0,
  premium_until INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, created INTEGER,
  state TEXT DEFAULT 'idle', state_data TEXT,
  n_boys INTEGER DEFAULT 0, n_girls INTEGER DEFAULT 0, since_girl INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS queue(user_id INTEGER PRIMARY KEY, joined INTEGER);
CREATE TABLE IF NOT EXISTS pairs(a INTEGER, b INTEGER, started INTEGER, PRIMARY KEY(a));
CREATE TABLE IF NOT EXISTS blocks(owner INTEGER, blocked INTEGER, ts INTEGER, PRIMARY KEY(owner,blocked));
CREATE TABLE IF NOT EXISTS referrals(invitee INTEGER PRIMARY KEY, inviter INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS msgmap(mid INTEGER PRIMARY KEY, owner INTEGER, partner INTEGER, pmsg INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  method TEXT, ref TEXT, amount INTEGER, status TEXT DEFAULT 'pending', ts INTEGER);
CREATE TABLE IF NOT EXISTS revokes(user_id INTEGER, reason TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, reporter INTEGER,
  target INTEGER, reason TEXT, ts INTEGER, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS reconnects(from_id INTEGER, to_id INTEGER, ts INTEGER,
  status TEXT DEFAULT 'pending', PRIMARY KEY(from_id, to_id));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS prem_requests(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  kind TEXT, days INTEGER, status TEXT DEFAULT 'pending', ts INTEGER);
""")
db.commit()

# ---- migrations (add columns on existing DBs) ----
def ensure_col(table, col, decl):
    cols = [r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]
    if col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}"); db.commit()
ensure_col("users", "last_seen", "INTEGER DEFAULT 0")
ensure_col("users", "tags", "TEXT DEFAULT ''")
ensure_col("users", "streak", "INTEGER DEFAULT 0")
ensure_col("users", "last_daily", "INTEGER DEFAULT 0")
ensure_col("users", "coins", "INTEGER DEFAULT 0")
ensure_col("users", "registered", "INTEGER DEFAULT 0")
ensure_col("users", "country", "TEXT DEFAULT ''")
ensure_col("users", "first_name", "TEXT DEFAULT ''")
ensure_col("users", "last_name", "TEXT DEFAULT ''")
ensure_col("users", "username", "TEXT DEFAULT ''")
ensure_col("payments", "days", "INTEGER DEFAULT 0")
ensure_col("payments", "currency", "TEXT DEFAULT ''")

# One-time migration: users who were already using the bot before onboarding went live
# (23 Dec 2026 10:09:44 UTC) are grandfathered as registered so they can keep matching.
# New users still go through the mandatory age -> gender -> country onboarding.
ONBOARD_LAUNCH_TS = 1798020584
if not db.execute("SELECT 1 FROM meta WHERE key='onboard_grandfather'").fetchone():
    db.execute("UPDATE users SET registered=1 WHERE registered=0 AND created < ? "
               "AND COALESCE(state_data,'') NOT LIKE 'reg:%'", (ONBOARD_LAUNCH_TS,))
    db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('onboard_grandfather',?)",
               (str(int(time.time())),))
    db.commit()

# ---------------------------------------------------------------- api
def api(method, **params):
    for _ in range(3):
        try:
            r = requests.post(f"{API}/{method}", json=params, timeout=45)
            j = r.json()
            if j.get("ok"): return j["result"]
            if j.get("error_code") == 429:
                w = j.get("parameters", {}).get("retry_after", 3)
                log(f"rate limited on {method}: retry_after={w}s")
                time.sleep(min(w, 6)); continue
            if method != "getUpdates":
                log(f"api {method} error: {j.get('error_code')} {str(j.get('description',''))[:120]}")
            return None
        except Exception:
            time.sleep(1.5)
    return None

def send(chat, text, kb=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb: p["reply_markup"] = kb
    return api("sendMessage", **p)

def edit(chat, mid, text, kb=None):
    p = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb: p["reply_markup"] = kb
    return api("editMessageText", **p)

def answer_cb(cid, text=""): return api("answerCallbackQuery", callback_query_id=cid, text=text)

# ---------------------------------------------------------------- channel
def announce(text, kb=None):
    """Post to the announcement channel (if connected). Returns True on success."""
    ch = get_meta("channel_id")
    if not ch: return False
    p = {"chat_id": ch, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb: p["reply_markup"] = kb
    return bool(api("sendMessage", **p))

def _bc_recipients():
    rows = db.execute("SELECT id FROM users WHERE banned=0").fetchall()
    return [r["id"] for r in rows if r["id"] != ADMIN]

def _bc_report(ok, total):
    send(ADMIN, f"📣 <b>Broadcast complete</b>\n\n"
                f"✅ Delivered: <b>{ok}</b>\n"
                f"⚠️ Failed (blocked bot): <b>{total - ok}</b>\n"
                f"👥 Recipients: <b>{total}</b>")

def broadcast_text(text):
    """DM a text announcement to every bot user (no opt-out). Returns recipient count."""
    ids = _bc_recipients()
    def run():
        ok = 0
        for u_id in ids:
            r = api("sendMessage", chat_id=u_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
            if r is None:
                r = api("sendMessage", chat_id=u_id, text=text, disable_web_page_preview=True)
            ok += bool(r); time.sleep(0.05)
        _bc_report(ok, len(ids))
    threading.Thread(target=run, daemon=True).start()
    return len(ids)

def broadcast_copy(channel_id, message_id):
    """Copy a channel post (any media type) to every bot user's DM."""
    ids = _bc_recipients()
    def run():
        ok = 0
        for u_id in ids:
            r = api("copyMessage", chat_id=u_id, from_chat_id=channel_id, message_id=message_id)
            ok += bool(r); time.sleep(0.05)
        _bc_report(ok, len(ids))
    threading.Thread(target=run, daemon=True).start()
    return len(ids)

def handle_channel_post(msg):
    """First post connects the channel (not broadcast). Every later post by you
    is auto-sent to all bot users' DMs."""
    ch = msg.get("chat") or {}
    cid = ch.get("id")
    if not cid: return
    title = ch.get("title") or "channel"
    old = get_meta("channel_id")
    if str(old) != str(cid):
        set_meta("channel_id", str(cid)); set_meta("channel_title", title)
        send(ADMIN, f"📢 <b>Announcement channel connected</b>\n\n"
                    f"Name: <b>{html.escape(title)}</b>\n"
                    f"ID: <code>{cid}</code>\n\n"
                    "From now on, <b>every post you make in this channel</b> arrives in this DM as a "
                    "<b>preview</b> — nothing goes to users until you tap "
                    "👁 <b>Test on me</b> or 📤 <b>Send to all</b>.\n\n"
                    "<i>This connecting post was not broadcast.</i>")
        return
    if (msg.get("from") or {}).get("is_bot"): return     # ignore the bot's own posts
    if not announce_enabled():
        send(ADMIN, "📴 Channel post captured — announcements are <b>OFF</b>, so <b>nothing was sent</b>.\n"
                    "Use <code>/announce on</code>, then repost (or check /channel).")
        return
    tok = str(int(time.time() * 1000))[-9:]
    set_meta(f"cp_{tok}", f"{cid}:{msg['message_id']}")
    n = len(_bc_recipients())
    kb = cb_kb([[{"text": "👁 Test on me", "callback_data": f"cptest:{tok}"},
                 {"text": f"📤 Send to all ({n})", "callback_data": f"cpall:{tok}"}],
                [{"text": "❌ Cancel", "callback_data": f"cpcancel:{tok}"}]])
    # show the exact post in admin DM with the buttons (copyMessage supports reply_markup)
    r = api("copyMessage", chat_id=ADMIN, from_chat_id=cid, message_id=msg["message_id"], reply_markup=kb)
    if not r:
        send(ADMIN, "📢 <b>New channel post</b>\n\nChoose what to do:", kb)
    send(ADMIN, "👆 <b>Channel post preview — NOT sent to users yet.</b>\n\n"
                "👁 <b>Test on me</b> — see how it arrives, only you get it\n"
                "📤 <b>Send to all</b> — broadcast this post to every user's DM\n"
                "❌ <b>Cancel</b> — discard it")


def send_photo(chat, path, caption=None):
    """sendPhoto needs multipart/form-data (api() posts JSON, which can't carry a file)."""
    for _ in range(3):
        try:
            with open(path, "rb") as f:
                data = {"chat_id": chat}
                if caption:
                    data["caption"] = caption; data["parse_mode"] = "HTML"
                r = requests.post(f"{API}/sendPhoto", data=data, files={"photo": f}, timeout=60)
                j = r.json()
            if j.get("ok"): return j["result"]
            if j.get("error_code") == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 3)); continue
            print("sendPhoto error:", j.get("description"))
            return None
        except Exception:
            traceback.print_exc(); time.sleep(1.5)
    return None

# ---------------------------------------------------------------- helpers
MEDIA_TYPES = ["text", "photo", "video", "voice", "audio", "sticker", "animation", "document", "video_note"]
MSG_KIND = {k: k for k in MEDIA_TYPES}

def u(uid):
    r = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None

def ensure_user(tg):
    uid = tg["id"]
    first = (tg.get("first_name") or "")[:64]
    last  = (tg.get("last_name") or "")[:64]
    uname = (tg.get("username") or "")[:64]
    if not u(uid):
        db.execute("INSERT INTO users(id,created,first_name,last_name,username) VALUES(?,?,?,?,?)",
                   (uid, int(time.time()), first, last, uname)); db.commit()
        refill(uid)
        if ADMIN and uid != ADMIN:
            total = db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
            nm = tg.get("first_name") or tg.get("username") or "someone"
            send(ADMIN, f"🆕 <b>New user joined!</b>\n👤 {html.escape(str(nm))}\n"
                        f"🆔 <code>{uid}</code>\n👥 Total members: <b>{total}</b>")
    else:
        db.execute("UPDATE users SET first_name=COALESCE(NULLIF(?,''),first_name), "
                   "last_name=COALESCE(NULLIF(?,''),last_name), "
                   "username=COALESCE(NULLIF(?,''),username) WHERE id=?",
                   (first, last, uname, uid)); db.commit()
    return u(uid)

def touch(uid):
    db.execute("UPDATE users SET last_seen=? WHERE id=?", (int(time.time()), uid)); db.commit()

def refill(uid):
    now = int(time.time()); r = u(uid)
    if r and now - (r["last_refill"] or 0) >= 86400:
        db.execute("UPDATE users SET searches=?, last_refill=? WHERE id=?",
                   (CFG["free_searches_per_day"], now, uid)); db.commit()

def is_premium(uid):
    r = u(uid)
    return bool(r and r["premium_until"] and r["premium_until"] > time.time())

def display(uid):
    r = u(uid)
    return (r["nickname"] if r and r["nickname"] else f"Stranger #{str(uid)[-4:]}")

def set_meta(k, v): db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (k, v)); db.commit()
def get_meta(k, d=None):
    r = db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
    return r["value"] if r else d
def get_pref(uid): return get_meta(f"pref_{uid}", "any")

def get_tags(uid):
    r = u(uid)
    return [t for t in ((r or {}).get("tags") or "").split("|") if t]

def is_blocked(a, b):
    return bool(db.execute("SELECT 1 FROM blocks WHERE (owner=? AND blocked=?) OR (owner=? AND blocked=?)",
                           (a, b, b, a)).fetchone())

def end_kb(other):
    """Inline buttons shown under 'dialogue ended' notices."""
    if not other: return None
    return cb_kb([[{"text": "💌 Ask to reconnect", "callback_data": f"rc:{other}"}],
                  [{"text": "🚩 Report", "callback_data": f"rep:{other}"}]])

def get_partner(uid):
    r = db.execute("SELECT b AS p FROM pairs WHERE a=?", (uid,)).fetchone()
    if r: return r["p"]
    r = db.execute("SELECT a AS p FROM pairs WHERE b=?", (uid,)).fetchone()
    return r["p"] if r else None

def end_pair(uid):
    p = get_partner(uid)
    other = p if p else uid
    db.execute("DELETE FROM pairs WHERE a=? OR b=?", (uid, uid))
    db.execute("DELETE FROM queue WHERE user_id IN (?,?)", (uid, other))
    db.execute("UPDATE users SET state='idle' WHERE id IN (?,?)", (uid, other)); db.commit()
    return p

def grant_premium(user_id, days, by=None):
    """Grant/extend premium; notify admin + user. Returns success bool."""
    if not u(user_id):
        db.execute("INSERT INTO users(id,created) VALUES(?,?)", (user_id, int(time.time()))); db.commit()
    r = u(user_id)
    until = max(int(time.time()), r["premium_until"] or 0) + days * 86400
    db.execute("UPDATE users SET premium_until=? WHERE id=?", (until, user_id)); db.commit()
    when = time.strftime("%Y-%m-%d", time.localtime(until))
    send(user_id, f"🎉 <b>Premium activated!</b>\n\n✅ Status: <b>Active</b>\n📅 Expires: <b>{when}</b> ({days} days)\n\n"
                  f"Tap 🎯 /filter or the <b>❤️ Find Girl</b> / <b>😏 Find Boy</b> buttons to choose who you meet.", MAIN_KB)
    if by is not None:
        send(by, f"✅ Premium granted to <code>{user_id}</code> for {days} days (until {when}).")
    return True

# ---- reward requests: auto rewards need ADMIN approval before Premium is activated ----
REQ_KINDS = {"invite": "🎁 Invite milestone", "streak7": "🔥 7-day streak", "coins": "🪙 Coins redemption"}

def add_premium_days(user_id, days):
    """Extend (or start) Premium by days from now/later expiry and notify the user."""
    if not u(user_id):
        db.execute("INSERT INTO users(id,created) VALUES(?,?)", (user_id, int(time.time()))); db.commit()
    r = u(user_id); now = int(time.time())
    until = max(now, r["premium_until"] or 0) + days * 86400
    db.execute("UPDATE users SET premium_until=? WHERE id=?", (until, user_id)); db.commit()
    when = time.strftime("%Y-%m-%d", time.localtime(until))
    send(user_id, f"🎉 <b>Premium activated!</b>\n\n✅ Status: <b>Active</b>\n📅 Expires: <b>{when}</b> (+{days} day)\n\n"
                  "Tap 🎯 /filter or the <b>❤️ Find Girl</b> / <b>😏 Find Boy</b> buttons to choose who you meet.", MAIN_KB)
    return when

def request_premium(uid, days, kind, user_note, admin_extra=""):
    """Create a pending Premium reward request; never activates Premium without admin approval."""
    if pending_prem_request(uid, kind): return None
    now = int(time.time())
    db.execute("INSERT INTO prem_requests(user_id,kind,days,status,ts) VALUES(?,?,?,'pending',?)",
               (uid, kind, days, now)); db.commit()
    rid = db.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    send(uid, f"⏳ <b>Premium request sent</b>\n\n{user_note}\n"
              f"🕒 Waiting for admin approval.")
    send(ADMIN, f"⭐ <b>Premium request #{rid}</b> | {REQ_KINDS.get(kind, kind)}\n\n"
                f"👤 {html.escape(display(uid))} · <code>{uid}</code>\n"
                f"🎁 Reward: <b>{days} day(s) Premium</b>{admin_extra}\n"
                f"🕒 {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}\n\n"
                "Approve to activate Premium, or reject to decline:",
         cb_kb([[{"text": "✅ Approve", "callback_data": f"preqok:{rid}"},
                 {"text": "❌ Reject", "callback_data": f"preqno:{rid}"}]]))
    return rid

def pending_prem_request(uid, kind=None):
    if kind:
        return db.execute("SELECT * FROM prem_requests WHERE user_id=? AND kind=? AND status='pending'",
                          (uid, kind)).fetchone()
    return db.execute("SELECT * FROM prem_requests WHERE user_id=? AND status='pending'", (uid,)).fetchone()

def cmd_premreqs(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = db.execute("SELECT * FROM prem_requests WHERE status='pending' ORDER BY ts").fetchall()
    if not rows:
        t = "✅ <b>No pending Premium reward requests.</b>"
        kb = cb_kb([[{"text": "🔄 Refresh", "callback_data": "premreqs:open"},
                     {"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
        edit(uid, mid, t, kb) if mid else send(uid, t, kb); return
    lines = [f"⭐ <b>PENDING PREMIUM REQUESTS — {len(rows)}</b>", "━━━━━━━━━━━━━━━"]
    kb = []
    for r in rows[:15]:
        when = time.strftime("%d %b %H:%M", time.localtime(r["ts"]))
        lines.append(f"#{r['id']} · {REQ_KINDS.get(r['kind'], r['kind'])}\n"
                     f"   👤 {html.escape(display(r['user_id']))} · <code>{r['user_id']}</code>\n"
                     f"   🎁 {r['days']} day(s)  ·  🕒 {when}")
        kb.append([{"text": f"✅ Approve #{r['id']}", "callback_data": f"preqok:{r['id']}"},
                   {"text": f"❌ Reject #{r['id']}", "callback_data": f"preqno:{r['id']}"}])
    kb.append([{"text": "🔄 Refresh", "callback_data": "premreqs:open"},
               {"text": "🛠 Admin panel", "callback_data": "adminpanel"}])
    txt = "\n".join(lines)
    edit(uid, mid, txt, cb_kb(kb)) if mid else send(uid, txt, cb_kb(kb))

# ---------------------------------------------------------------- placement boost
BOOST_SCHEDULE = [5, 9]   # fresh user gets a female partner after 5 males, then 9 more, then every 10
def boys_before_girl(r):
    return BOOST_SCHEDULE[r["n_girls"]] if r["n_girls"] < len(BOOST_SCHEDULE) else 10
def wants_girl(uid):
    r = u(uid)
    return bool(r and not is_premium(uid) and r["since_girl"] >= boys_before_girl(r))

def compatible(a, b):
    if db.execute("SELECT 1 FROM blocks WHERE owner=? AND blocked=?", (a, b)).fetchone(): return False
    if db.execute("SELECT 1 FROM blocks WHERE owner=? AND blocked=?", (b, a)).fetchone(): return False
    def ok(pref_uid, other):
        if not is_premium(pref_uid): return True              # free = always random
        pref = get_pref(pref_uid)
        return pref == "any" or pref == u(other)["gender"]
    return ok(a, b) and ok(b, a)

QUEUE_TTL = 900        # drop users who stopped waiting after 15 min (avoids ghost matches)
PAIR_TTL = 24 * 3600   # clean up abandoned chats after a day

def purge_stale():
    now = int(time.time())
    stale = db.execute("SELECT user_id FROM queue WHERE joined < ?", (now - QUEUE_TTL,)).fetchall()
    for r in stale:
        x = r["user_id"]
        db.execute("DELETE FROM queue WHERE user_id=?", (x,))
        if u(x):
            db.execute("UPDATE users SET state='idle' WHERE id=? AND state='queued'", (x,))
            send(x, "⌛ <b>Search timed out</b> — tap ➡️ Next to search again.", MAIN_KB)
    if stale: db.commit()
    old = db.execute("SELECT a, b FROM pairs WHERE started < ?", (now - PAIR_TTL,)).fetchall()
    for p in old:
        a, b = p["a"], p["b"]
        if a in (None, 0) or b in (None, 0): continue
        ua, ub = u(a), u(b)
        if (ua and (ua["last_seen"] or 0) > now - 3600) or (ub and (ub["last_seen"] or 0) > now - 3600):
            continue
        db.execute("DELETE FROM pairs WHERE a=? AND b=?", (a, b))
        db.execute("UPDATE users SET state='idle' WHERE id IN (?,?) AND state='chatting'", (a, b))
    db.commit()

def try_match():
    purge_stale()
    q = [r["user_id"] for r in db.execute("SELECT user_id FROM queue ORDER BY joined").fetchall()]
    if len(q) < 2: return
    used = set()
    for a in q:                                                # pass 1: placement boost
        if a in used or not u(a) or not wants_girl(a): continue
        for b in q:
            if b == a or b in used or not u(b): continue
            if u(b)["gender"] == "f" and compatible(a, b):
                pair(a, b); used.add(a); used.add(b); break
    for i, a in enumerate(q):                                  # pass 2: greedy (gender filter strict)
        if a in used or not u(a): continue
        for b in q[i + 1:]:
            if b in used or not u(b): continue
            if compatible(a, b):
                pair(a, b); used.add(a); used.add(b); break

def pair(a, b):
    db.execute("DELETE FROM queue WHERE user_id IN (?,?)", (a, b))
    db.execute("DELETE FROM pairs WHERE a IN (?,?) OR b IN (?,?)", (a, b, a, b))
    db.execute("INSERT OR REPLACE INTO pairs(a,b,started) VALUES(?,?,?)", (a, b, int(time.time())))
    db.execute("UPDATE users SET state='chatting' WHERE id IN (?,?)", (a, b))
    for x, y in ((a, b), (b, a)):
        g = u(y)["gender"]
        if g == "f":   db.execute("UPDATE users SET n_girls=n_girls+1, since_girl=0 WHERE id=?", (x,))
        elif g == "m": db.execute("UPDATE users SET n_boys=n_boys+1, since_girl=since_girl+1 WHERE id=?", (x,))
    db.commit()
    shared = [t for t in get_tags(a) if t in get_tags(b)]
    shared_line = ("\n\n🎯 Shared interests: <b>" + html.escape(", ".join(shared[:6])) + "</b>") if shared else ""
    for x, y in ((a, b), (b, a)):
        tier = "⭐ Premium user" if is_premium(y) else "👤 Normal user"
        send(x, f"🎉 <b>Partner found</b> | {tier}\n\n"
                "/next — skip to a new partner\n"
                "/stop — end the dialogue\n"
                "/link — share your telegram profile\n"
                "/profile — complete your profile and max your chance to connect with opposite gender\n"
                "/invite — invite 5 people to request Premium (admin approval)" + shared_line, MAIN_KB)

# ---------------------------------------------------------------- keyboards
BTN_GIRL, BTN_BOY, BTN_NEXT, BTN_STOP, BTN_PROF, BTN_PREM, BTN_SHARE = \
    "❤️ Find Girl", "😏 Find Boy", "➡️ Next", "🛑 Stop", "👤 Profile", "⭐ Premium", "📤 Share"
# sticker file_ids (Girl = ❤️, Boy = 😏) — sent as a message when the matching button is tapped
GIRL_STICKER = "CAACAgIAAxkBAAIDP2sjdVHmDwMAAVQPlwRLsCDmONmvsQACJgADYs-kG1NJy_MlVCscPQQ"
BOY_STICKER  = "CAACAgUAAxkBAAIDQWsjdXHaSbbjq-SGx4FrZvBcrFEhAAK4HAACkpDoVO_Sg7jDKKZcPQQ"
# Buttons can carry a custom-emoji icon (Bot API 9.4+) if the bot owner has Telegram Premium.
def _kb_gb():
    g = {"text": BTN_GIRL}; b = {"text": BTN_BOY}
    if get_meta("icon_girl"): g["icon_custom_emoji_id"] = get_meta("icon_girl")
    if get_meta("icon_boy"):  b["icon_custom_emoji_id"] = get_meta("icon_boy")
    return g, b

_g, _b = _kb_gb()
MAIN_KB = {"keyboard": [[_g, _b],
                        [{"text": BTN_NEXT}, {"text": BTN_STOP}],
                        [{"text": BTN_PROF}, {"text": BTN_PREM}],
                        [{"text": BTN_SHARE}, {"text": "🎲 Icebreaker"}]], "resize_keyboard": True}

def refit_main_kb():
    _g, _b = _kb_gb()
    MAIN_KB["keyboard"][0][0] = _g
    MAIN_KB["keyboard"][0][1] = _b
def cb_kb(rows): return {"inline_keyboard": rows}
def back_kb(): return cb_kb([[{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])
def admin_back_kb(): return cb_kb([[{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])

# ---------------------------------------------------------------- content
RULES = ("<b>📜 Chat Rules</b>\n"
         "━━━━━━━━━━━━━━━\n\n"
         "1️⃣ Be respectful — no harassment, hate or threats.\n"
         "2️⃣ No illegal content, minors, or non‑consensual material.\n"
         "3️⃣ No spam, ads or scams — links, @usernames, phone numbers & emails are auto‑blocked.\n"
         "4️⃣ Your identity stays private unless you use /link.\n"
         "5️⃣ Block & report anyone who breaks the rules.\n\n"
         "⚠️ Breaking these = permanent ban.")

REPORT_REASONS = [("spam",  "📢 Spam / Ads"),
                  ("abuse", "🤬 Harassment"),
                  ("nudity","🔞 Nudity"),
                  ("scam",  "💸 Scam"),
                  ("minor", "🚨 Underage"),
                  ("other", "📝 Other")]

# spam filter patterns (links, @usernames, emails, phone numbers, UPI IDs)
SPAM_PATTERNS = [
    re.compile(r"(?i)\b(?:https?://|www\.|t\.me/|telegram\.me/|tg://)"),
    re.compile(r"(?i)\b(?:[a-z0-9-]+\.)+(?:com|net|org|in|me|io|co|xyz|link|site|online|shop|app|info|biz)\b"),
    re.compile(r"(?<!\w)@[A-Za-z0-9_]{4,}"),
    re.compile(r"(?i)\b[\w.\-]+@[a-z0-9\-]+\.[a-z]{2,}\b"),
    re.compile(r"(?i)\b[\w.\-]{2,}@(?:fam|upi|ybl|paytm|okaxis|okhdfcbank|okhdfcb|okicici|oksbi|axl|ibl|apl|jio|airtel|freecharge)\b"),
    re.compile(r"(?<!\d)(?:\+?91[\s\-]?)?[6-9]\d{9}(?!\d)"),
    re.compile(r"\+\d[\d\s\-]{9,}\d"),
]
def spam_hit(txt):
    return bool(txt and any(p.search(txt) for p in SPAM_PATTERNS))

ICEBREAKERS = [
    "What's a movie or series you could rewatch forever?",
    "Dogs or cats — pick one and defend it.",
    "What's your most useless talent?",
    "If you could teleport anywhere right now, where would you go?",
    "What's the last song you had on repeat?",
    "What's a food you'd never share?",
    "What's the best part of your day so far?",
    "What's your go-to karaoke song?",
    "If you won ₹1 crore today, what's the first thing you'd buy?",
    "What's a small thing that instantly makes your day better?",
    "What fictional world would you live in?",
    "Chai or coffee? Wrong answers only.",
    "What's the most random fact you know?",
    "If your life were a movie, what would the title be?",
    "What's the best compliment you've ever received?",
    "What's a hobby you've always wanted to try?",
    "Night owl or early bird?",
    "What's your longest streak of anything?",
    "If you had to delete every app except one, which stays?",
    "What's a hill you'd die on? (food opinions count)",
    "What would your superhero power be — and its useless side effect?",
    "Mountains or beach?",
    "What's the last thing you laughed at?",
    "What's something everyone likes but you secretly don't?",
    "What's your most-used emoji and why?",
    "If you could have dinner with anyone, dead or alive, who?",
    "What's the best advice you've ever gotten?",
    "Describe your ideal Sunday in 3 words.",
    "What's the weirdest dream you remember?",
    "What's a skill everyone should learn?",
    "Rainy day plans — what are they?",
    "What's your comfort food?",
    "Which fictional character do you relate to the most?",
    "You get one wish, but it can't be money — what is it?",
    "What's a trend you secretly like?",
    "What's the best trip you've ever taken?",
    "Sunrise or sunset?",
    "What's something you're proud of this week?",
    "If you could instantly learn a language, which one?",
    "What's the most fun you've had in a month?",
]

INTERESTS = ["Anime", "Gaming", "Music", "Study", "Movies", "Sports", "Memes", "Art",
             "Travel", "Food", "Tech", "Books", "Fitness", "Fashion", "Night owl", "Deep talks"]

HOW = ("<b>❓ How it works</b>\n"
       "━━━━━━━━━━━━━━━\n\n"
       "1️⃣ Tap <b>🔍 Next</b> to search\n"
       "2️⃣ We pair you with a random stranger\n"
       "3️⃣ Chat freely — messages & media are relayed\n\n"
       "<b>Controls</b>\n"
       "• ➡️ <b>Next</b> — leave & find a new partner\n"
       "• 🛑 <b>Stop</b> — end the chat\n"
       "• 🔗 /link — share <i>your</i> profile (opt‑in)\n"
       "• 🗑 /del — reply to your message to delete it for both\n\n"
       "<b>🛡 Privacy</b>\n"
       "Nobody sees your name, username or photo. Your Telegram identity is "
       "NEVER shared unless <i>you</i> tap /link.")

def status_line(uid):
    return "✅ <b>Active</b>" if is_premium(uid) else "❌ <b>Not active</b>"

def home_text(uid):
    return ("🌟 <b>FIND SOMEONE SPECIAL</b> 🌟\n"
            "━━━━━━━━━━━━━━━\n\n"
            "Talk 1‑on‑1 with random strangers — <b>100% anonymous</b>.\n"
            "No names. No @usernames. No history.\n\n"
            "<b>How it works</b>\n"
            "1️⃣ Tap <b>🔍 Next</b>\n"
            "2️⃣ We pair you with someone new\n"
            "3️⃣ Chat freely — ➡️ Next / 🛑 Stop anytime\n\n"
            f"⭐ Premium: {status_line(uid)}\n\n"
            "🛡 Your identity stays private. Use /link only if you want to share.")

def home_kb():
    return cb_kb([
        [{"text": "🔍 Find a stranger", "callback_data": "menu:find"}],
        [{"text": "📜 Rules", "callback_data": "menu:rules"},
         {"text": "❓ How it works", "callback_data": "menu:how"}],
        [{"text": "👤 Profile", "callback_data": "menu:profile"},
         {"text": "🎛 Media", "callback_data": "menu:media"}],
        [{"text": "⭐ Premium", "callback_data": "menu:premium"},
         {"text": "🎁 Invite friends", "callback_data": "menu:invite"}]])

def profile_text_kb(uid):
    r = u(uid)
    txt = ("👤 <b>Your Profile</b>\n"
           "━━━━━━━━━━━━━━━\n\n"
           f"🏷 Nickname: <b>{html.escape(r['nickname'] or 'Stranger')}</b>\n"
           f"🎂 Age: <b>{r['age'] or '—'}</b>\n"
           f"⚧ Gender: <b>{ {'m':'♂ Male','f':'♀ Female','o':'Other'}.get(r['gender'],'—') }</b>\n"
           f"🌍 Country: <b>{html.escape(r['country'] or '—')}</b>\n"
           f"📝 About: <i>{html.escape(r['about'] or '—')}</i>\n"
           f"🏷 Interests: <b>{html.escape(', '.join(get_tags(uid))) or '—'}</b>\n"
           "━━━━━━━━━━━━━━━\n"
           f"⭐ Premium: {status_line(uid)}\n"
           f"🔎 Searches left: <b>{'∞' if is_premium(uid) else r['searches']}</b>\n"
           f"🎁 Invites: <b>{r['invites']}</b>")
    kb = cb_kb([[{"text": "✏️ Nickname", "callback_data": "prof:nick"},
                 {"text": "🎂 Age", "callback_data": "prof:age"}],
                [{"text": "⚧ Gender", "callback_data": "prof:gender"},
                 {"text": "🌍 Country", "callback_data": "prof:country"}],
                [{"text": "📝 About", "callback_data": "prof:about"}],
                [{"text": "🏷 Interests", "callback_data": "prof:tags"}],
                [{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])
    return txt, kb

LEGENDARY_DAYS = 365            # 1 year (owner: "legendary means one year")

# Plan tables: callback_data -> duration + price (exact labels per Premium menu spec)
PREMIUM_UPI_PLANS = {
    "upi_7d":        {"days": 7,              "amount": 199,  "text": "₹199 — 7 days"},
    "upi_30d":       {"days": 30,             "amount": 499,  "text": "₹499 — 30 days"},
    "upi_90d":       {"days": 90,             "amount": 999,  "text": "₹999 — 90 days"},
    "upi_legendary": {"days": LEGENDARY_DAYS, "amount": 1950, "text": "👑 ₹1950 — Legendary"},
}
PREMIUM_STARS_PLANS = {
    "stars_7d":        {"days": 7,              "stars": 120,  "text": "⭐ 120 Stars — 7 days"},
    "stars_30d":       {"days": 30,             "stars": 300,  "text": "⭐ 300 Stars — 30 days"},
    "stars_90d":       {"days": 90,             "stars": 600,  "text": "⭐ 600 Stars — 90 days"},
    "stars_legendary": {"days": LEGENDARY_DAYS, "stars": 1500, "text": "👑 1500 Stars — Legendary"},
}

def _prem_emoji(meta_key, fallback):
    """Use the owner's custom Telegram emoji id when available, else the standard emoji."""
    cid = (get_meta(meta_key) or "").strip()
    if cid and cid.isdigit():
        return f'<tg-emoji emoji-id="{cid}">{fallback}</tg-emoji>'
    return fallback

def premium_text_kb(uid):
    """Screen 1 — Main Premium Menu."""
    check = _prem_emoji("icon_check", "☑️")
    girl  = _prem_emoji("icon_girl", "👩")
    boy   = _prem_emoji("icon_boy", "👨")
    if is_premium(uid):
        exp = time.strftime("%Y-%m-%d", time.localtime(u(uid)["premium_until"]))
        status = f"Status: ✅ Active — expires {exp}"
    else:
        status = "Status: ❌ Not active"
    txt = (f"{check} <b>Premium Benefits</b>\n\n"
           f"• {girl} Find Girl / {boy} Find Boy: search by gender\n"
           "• 🔍 150 daily searches (free: 50)\n"
           "• 🚫 /block, /unblock: block up to 30 users\n"
           "• 🗑️ /del: delete your sent messages\n"
           f"• {check} Premium badge shown to your partners\n\n"
           f"{status}\n\n"
           "Choose your payment method:")
    kb = cb_kb([[{"text": "🇮🇳 Indian Users", "callback_data": "pay_india"},
                 {"text": "🌐 Foreign Users", "callback_data": "pay_foreign"}]])
    return txt, kb

def premium_india_text_kb():
    """Screen 2 — Indian Users (UPI QR plans)."""
    rows = [[{"text": p["text"], "callback_data": key}] for key, p in PREMIUM_UPI_PLANS.items()]
    rows.append([{"text": "↩️ Back", "callback_data": "premium_menu"}])
    return "🇮🇳 <b>Choose a plan</b> (pay via UPI QR):", cb_kb(rows)

def premium_foreign_text_kb():
    """Screen 3 — Foreign Users (Telegram Stars plans)."""
    rows = [[{"text": p["text"], "callback_data": key}] for key, p in PREMIUM_STARS_PLANS.items()]
    rows.append([{"text": "↩️ Back", "callback_data": "premium_menu"}])
    return "🌐 <b>Choose a plan</b> (pay with Telegram Stars):", cb_kb(rows)

def invite_text_kb(uid):
    r = u(uid)
    txt = ("🎁 <b>Invite Friends</b>\n"
           "━━━━━━━━━━━━━━━\n\n"
           f"Each friend who joins = <b>+{CFG['invite_reward']} searches</b>\n"
           f"{CFG['invites_for_premium']} friends = <b>{CFG['premium_invite_days']} days Premium</b> (admin approval required)\n"
           f"👥 You've invited: <b>{r['invites']}</b>\n"
           f"⭐ Next reward: <b>{CFG['invites_for_premium'] - r['invites'] % CFG['invites_for_premium']} more invites</b>\n\n"
           "🔗 Your link:\n"
           f"<code>https://t.me/{get_meta('bot_username','')}?start=ref_{uid}</code>")
    return txt, cb_kb([[{"text": "📤 Share with friends", "url": share_url(uid)}],
                       [{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])

def show_home(uid, mid=None):
    txt, kb = home_text(uid), home_kb()
    return edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

# ---------------------------------------------------------------- command handlers
# ---- mandatory onboarding: age -> gender -> country ----
REG_WELCOME = ("🩵 <b>Welcome to Anonymous Chat!</b>\n\n"
               "Talk to random people anonymously.\n"
               "No name, no pressure.\n"
               "First, let's quickly set up your profile.")
REG_AGE = "📅 Send your <b>age</b> (18-80):"
REG_GENDER = "🌍 Select your <b>gender</b>:"
REG_COUNTRY = "🌐 Send your <b>country</b> (e.g. India):"

def reg_kb():
    return cb_kb([[{"text": "👨 Male", "callback_data": "regg:m"},
                   {"text": "👩 Female", "callback_data": "regg:f"}]])

def is_registered(uid):
    if uid == ADMIN: return True
    r = u(uid)
    return bool(r and r.get("registered"))

def start_registration(uid, fresh=True):
    db.execute("UPDATE users SET state_data='reg:age' WHERE id=?", (uid,)); db.commit()
    if fresh:
        send(uid, REG_WELCOME)
    send(uid, REG_AGE)

def reg_prompt(uid):
    """Re-send the prompt for the user's current onboarding step."""
    st = (u(uid) or {}).get("state_data") or ""
    if st == "reg:gender":
        send(uid, REG_GENDER, reg_kb())
    elif st == "reg:country":
        send(uid, REG_COUNTRY)
    else:
        if st != "reg:age":
            db.execute("UPDATE users SET state_data='reg:age' WHERE id=?", (uid,)); db.commit()
        send(uid, REG_AGE)

def _free_partner_for_gate(uid):
    """If an unregistered user was mid-chat, release their partner cleanly."""
    p = get_partner(uid)
    if p:
        end_pair(uid)
        send(p, "💨 <b>Your partner ended the dialogue</b>\n\n/search — find a new partner", MAIN_KB)

def reg_handle_text(uid, text):
    st = (u(uid) or {}).get("state_data") or ""
    if not st.startswith("reg:"):
        start_registration(uid, fresh=True); return
    if st == "reg:gender":
        send(uid, "👆 Please select your <b>gender</b> using the buttons above."); return
    if st == "reg:country":
        c = " ".join(text.split())[:40]
        if len(c) < 2 or not any(ch.isalpha() for ch in c):
            send(uid, "⚠️ Please send a valid <b>country</b> name (e.g. India)."); return
        db.execute("UPDATE users SET country=?, registered=1, state_data=NULL WHERE id=?", (c, uid)); db.commit()
        send(uid, "✅ <b>Registration complete!</b>")
        cmd_next(uid)
        return
    # age step
    t = text.strip()
    if not t.isdigit() or not (18 <= int(t) <= 80):
        send(uid, "⚠️ Please send a valid <b>age</b> between 18 and 80."); return
    db.execute("UPDATE users SET age=?, state_data='reg:gender' WHERE id=?", (int(t), uid)); db.commit()
    send(uid, REG_GENDER, reg_kb())

def reg_gender(uid, g, mid):
    if g not in ("m", "f"): return
    db.execute("UPDATE users SET gender=?, state_data='reg:country' WHERE id=?", (g, uid)); db.commit()
    try: api("editMessageReplyMarkup", chat_id=uid, message_id=mid, reply_markup={"inline_keyboard": []})
    except Exception: pass
    send(uid, REG_COUNTRY)

def cmd_start(uid, payload=None):
    ensure_user({"id": uid})
    if payload and payload.startswith("ref_"):
        try: inviter = int(payload[4:])
        except Exception: inviter = None
        if inviter and inviter != uid and not db.execute("SELECT 1 FROM referrals WHERE invitee=?", (uid,)).fetchone():
            db.execute("INSERT INTO referrals(invitee,inviter,ts) VALUES(?,?,?)", (uid, inviter, int(time.time())))
            db.execute("UPDATE users SET invites=invites+1, searches=searches+? WHERE id=?",
                       (CFG["invite_reward"], inviter)); db.commit()
            send(inviter, f"🎁 Someone joined with your link! +{CFG['invite_reward']} searches.")
            n = u(inviter)["invites"]
            if n % CFG["invites_for_premium"] == 0:
                request_premium(inviter, CFG["premium_invite_days"], "invite",
                                f"⭐ <b>{CFG['invites_for_premium']} invites reached</b> — "
                                f"{CFG['premium_invite_days']} days of <b>Premium</b> requested.",
                                admin_extra=f"\n📨 Invites: <b>{n}</b>")
    if not is_registered(uid):
        st = (u(uid) or {}).get("state_data") or ""
        if st.startswith("reg:"):
            send(uid, "📝 Finish your registration first 👇")
            reg_prompt(uid)
        else:
            start_registration(uid, fresh=True)
        return
    show_home(uid)

def cmd_next(uid):
    ensure_user({"id": uid}); refill(uid)
    if not is_premium(uid) and u(uid)["searches"] <= 0:
        send(uid, "🚫 <b>Out of searches</b>\n\n⭐ /premium — unlimited searches\n🎁 /invite — earn more searches"); return
    p = end_pair(uid)
    if p:
        send(uid, "👋 <b>You ended the dialogue</b>\n\n/search — find a new partner", end_kb(p))
        send(p, "💨 <b>Your partner ended the dialogue</b>\n\n/search — find a new partner", end_kb(uid))
    if not is_premium(uid):
        db.execute("UPDATE users SET searches=searches-1 WHERE id=?", (uid,)); db.commit()
    db.execute("INSERT OR REPLACE INTO queue(user_id,joined) VALUES(?,?)", (uid, int(time.time())))
    db.execute("UPDATE users SET state='queued' WHERE id=?", (uid,)); db.commit()
    pref = get_pref(uid) if is_premium(uid) else "any"
    lines = ["🔍 <b>Searching for a new partner...</b>"]
    if pref in ("f", "m"):
        lines.append("")
        lines.append(f"🎯 Filter — {'❤️ Girl' if pref == 'f' else '😏 Boy'} only")
    kb = MAIN_KB
    if pref in ("f", "m"):
        kb = cb_kb([[{"text": "🎲 Match anyone", "callback_data": "pref:any"}]])
    send(uid, "\n".join(lines), kb)
    try_match()

def cmd_stop(uid):
    p = end_pair(uid)
    send(uid, "👋 <b>You ended the dialogue</b>\n\n/search — find a new partner", end_kb(p))
    if p: send(p, "💨 <b>Your partner ended the dialogue</b>\n\n/search — find a new partner", end_kb(uid))

def cmd_link(uid):
    p = get_partner(uid)
    if not p: send(uid, "You're not in a chat right now."); return
    send(p, f'🔗 Your partner shared their identity: <a href="tg://user?id={uid}">open profile</a>')
    send(uid, "🔗 You shared your profile with your partner.")

def cmd_media(uid):
    cur = set((u(uid)["media"] or "").split(","))
    rows = [[{"text": ("✅ " if m in cur else "⬜ ") + m, "callback_data": f"media:{m}"}] for m in MEDIA_TYPES]
    rows.append([{"text": "⬅️ Back", "callback_data": "menu:home"}])
    send(uid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows))

def toggle_media(uid, m):
    cur = set((u(uid)["media"] or "").split(","))
    cur.discard(m) if m in cur else cur.add(m)
    db.execute("UPDATE users SET media=? WHERE id=?", (",".join(sorted(cur)), uid)); db.commit()

def cmd_profile(uid):
    txt, kb = profile_text_kb(uid); send(uid, txt, kb)

PROFILE_PROMPT = {"nick": "Please send your nickname (max 20 chars).",
                  "age": "Please send your age (a number).",
                  "about": "Please send a short 'about' (max 120 chars).",
                  "country": "🌐 Send your <b>country</b> (e.g. India):"}

def cmd_premium(uid):
    txt, kb = premium_text_kb(uid); send(uid, txt, kb)

def make_upi_qr(path, amount=None):
    """Generate a scannable UPI QR from the configured upi_id."""
    import qrcode
    upi = f"upi://pay?pa={CFG['upi_id']}&pn=Find%20Someone%20Special&cu=INR"
    if amount:
        upi += f"&am={int(amount)}"
    qrcode.make(upi).save(path)
    return path

def send_qr(uid):
    """Legacy generic UPI QR (used by old premium messages)."""
    qr = CFG.get("upi_qr")
    if not (qr and os.path.exists(qr)):           # cloud has no image file -> build one
        qr = None
        if CFG.get("upi_id"):
            try: qr = make_upi_qr(os.path.expanduser("~/.config/tg-roulette/upi_qr.png"))
            except Exception: qr = None
    send(uid, f"💳 <b>Premium — ₹{CFG['premium_price']}</b>\n"
              f"━━━━━━━━━━━━━━━\n"
              f"UPI ID: <code>{CFG.get('upi_id','')}</code>\n"
              f"<i>Scan the QR below, or tap the ID to copy.</i>")
    if qr and os.path.exists(qr):
        send_photo(uid, qr, caption=f"📲 Scan to pay ₹{CFG['premium_price']} to {CFG.get('upi_id','')}")
    else:
        send(uid, "<i>(QR unavailable — pay to the UPI ID above.)</i>")
    send(uid, "After paying, tap 👇", cb_kb([[{"text": "✅ I've paid", "callback_data": "prem:paid"}]]))

def send_upi_plan(uid, plan_key, mid):
    """Indian plan tap: show plan payment details in the same menu message + send its UPI QR."""
    plan = PREMIUM_UPI_PLANS.get(plan_key)
    if not plan: return
    upi_id = CFG.get("upi_id", "") or "—"
    txt = ("🇮🇳 <b>Pay via UPI</b>\n\n"
           f"Plan: <b>{plan['text']}</b>\n"
           f"Amount: <b>₹{plan['amount']}</b>\n"
           f"UPI ID: <code>{html.escape(upi_id)}</code>\n\n"
           "1. Scan the QR below (or pay to the UPI ID)\n"
           "2. After paying, tap <b>✅ I've paid</b>")
    kb = cb_kb([[{"text": "✅ I've paid", "callback_data": f"prem:paid:{plan_key}"}],
                [{"text": "↩️ Back", "callback_data": "pay_india"}]])
    edit(uid, mid, txt, kb)
    qr = None
    if CFG.get("upi_id"):
        try:
            qr = make_upi_qr(os.path.expanduser(f"~/.config/tg-roulette/upi_{plan_key}.png"), plan["amount"])
        except Exception:
            traceback.print_exc()
    sent = None
    if qr and os.path.exists(qr):
        sent = send_photo(uid, qr, caption=f"📲 Scan to pay <b>₹{plan['amount']}</b> to <code>{html.escape(upi_id)}</code>")
    if not sent:
        send(uid, "⚠️ QR unavailable — pay to the UPI ID shown above.")

def claim_upi_payment(uid, plan_key):
    """User tapped I've paid for a specific UPI plan -> pending payment for admin approval."""
    plan = PREMIUM_UPI_PLANS.get(plan_key)
    if not plan: return
    if db.execute("SELECT 1 FROM payments WHERE user_id=? AND status='pending'", (uid,)).fetchone():
        send(uid, "⏳ <b>Payment already pending</b>\n\nYour previous payment is waiting for admin approval.")
        return
    now = int(time.time())
    db.execute("INSERT INTO payments(user_id,method,ref,amount,status,ts,days,currency) VALUES(?,?,?,?,?,?,?,?)",
               (uid, "upi", plan_key, plan["amount"], "pending", now, plan["days"], "INR")); db.commit()
    send(uid, f"✅ <b>Payment claim sent</b>\n\n"
              f"Plan: <b>{plan['text']}</b>\n"
              f"💵 Amount: <b>₹{plan['amount']}</b>\n\n"
              "Send the UPI reference / UTR number (or a screenshot) to confirm.")
    if ADMIN:
        send(ADMIN, f"💰 <b>Payment claimed</b>\n\n"
                    f"👤 {html.escape(display(uid))}\n🆔 <code>{uid}</code>\n"
                    f"🎁 Plan: <b>{plan['text']}</b>\n"
                    f"💵 ₹{plan['amount']} · 📅 {plan['days']} days\n\n"
                    "Approve to activate Premium:",
             cb_kb([[{"text": "✅ Approve Premium", "callback_data": f"approve:{uid}"}],
                    [{"text": "❌ Reject", "callback_data": f"reject:{uid}"}]]))

def send_stars_invoice(uid, plan_key):
    """Foreign plan tap: send a Telegram Stars (XTR) invoice for the chosen plan."""
    plan = PREMIUM_STARS_PLANS.get(plan_key)
    if not plan: return
    payload = f"premium_stars:{uid}:{plan_key}"
    title = "Premium — Legendary" if plan_key.endswith("legendary") else f"Premium — {plan['days']} days"
    res = api("sendInvoice", chat_id=uid,
              title=title,
              description=(f"{plan['days']} days of Premium access — gender filter, "
                           "150 daily searches, up to 30 blocks, /del and Premium badge."),
              payload=payload,
              provider_token="",
              currency="XTR",
              start_parameter="premium",
              prices=[{"label": plan["text"], "amount": plan["stars"]}])
    if not res:
        send(uid, "⚠️ Could not open Telegram Stars checkout. Please try again, or use 🇮🇳 Indian Users (UPI).")

def handle_pre_checkout(q):
    """Answer Telegram's pre-checkout query (must reply quickly to allow Stars payment)."""
    ok = False
    if q.get("currency") == "XTR":
        parts = (q.get("invoice_payload") or "").split(":")
        if len(parts) == 3 and parts[0] == "premium_stars":
            plan = PREMIUM_STARS_PLANS.get(parts[2])
            try: uid = int(parts[1])
            except Exception: uid = None
            if plan and uid == (q.get("from") or {}).get("id") and q.get("total_amount") == plan["stars"]:
                ok = True
    params = {"pre_checkout_query_id": q.get("id"), "ok": ok}
    if not ok:
        params["error_message"] = "This invoice is invalid or expired. Please open /premium and try again."
    api("answerPreCheckoutQuery", **params)

def handle_successful_payment(uid, spp):
    """Activate the Stars plan after Telegram confirms payment; log it for the admin."""
    payload = spp.get("invoice_payload") or ""
    parts = payload.split(":")
    plan = PREMIUM_STARS_PLANS.get(parts[2]) if len(parts) == 3 and parts[0] == "premium_stars" else None
    try: payload_uid = int(parts[1]) if len(parts) == 3 else None
    except Exception: payload_uid = None
    total = spp.get("total_amount")
    charge = spp.get("telegram_payment_charge_id") or ""
    if not plan or payload_uid != uid or spp.get("currency") != "XTR" or total != plan["stars"]:
        if ADMIN:
            send(ADMIN, "⚠️ <b>Unrecognised Stars payment</b>\n\n"
                        f"👤 <code>{uid}</code>\n"
                        f"🧾 <code>{html.escape(payload)}</code> · {html.escape(str(spp.get('currency')))} {html.escape(str(total))}\n"
                        f"🔖 <code>{html.escape(charge)}</code>")
        return
    if charge and db.execute("SELECT 1 FROM payments WHERE ref=?", (charge,)).fetchone():
        return
    now = int(time.time())
    db.execute("INSERT INTO payments(user_id,method,ref,amount,status,ts,days,currency) VALUES(?,?,?,?,?,?,?,?)",
               (uid, "stars", charge, total, "approved", now, plan["days"], "XTR")); db.commit()
    add_premium_days(uid, plan["days"])
    if ADMIN:
        send(ADMIN, "⭐ <b>Telegram Stars payment received</b>\n\n"
                    f"👤 {html.escape(display(uid))} · <code>{uid}</code>\n"
                    f"🎁 Plan: <b>{plan['text']}</b>\n"
                    f"⭐ Paid: <b>{total} Stars</b> · 📅 {plan['days']} days\n"
                    f"🔖 <code>{html.escape(charge)}</code>")

def cmd_invite(uid):
    txt, kb = invite_text_kb(uid); send(uid, txt, kb)

def share_url(uid):
    link = f"https://t.me/{get_meta('bot_username','')}?start=ref_{uid}"
    txt = "👀 Chat with random strangers — 100% anonymous. Try it:"
    return f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(txt, safe='')}"

def cmd_share(uid):
    link = f"https://t.me/{get_meta('bot_username','')}?start=ref_{uid}"
    send(uid, "📤 <b>Share &amp; earn</b>\n\n"
              f"Every friend who joins with your link = <b>+{CFG['invite_reward']} searches</b>.\n"
              f"{CFG['invites_for_premium']} friends = <b>{CFG['premium_invite_days']} days Premium</b> (admin approval required).\n\n"
              f"Your link (tap to copy):\n<code>{link}</code>\n\n"
              "Tap below to share it 👇",
         cb_kb([[{"text": "📤 Share with friends", "url": share_url(uid)}]]))

def cmd_blocklist(uid):
    rows = db.execute("SELECT blocked FROM blocks WHERE owner=?", (uid,)).fetchall()
    if not rows: send(uid, "🚫 Your blocklist is empty."); return
    kb = [[{"text": f"♻️ Unblock {display(r['blocked'])}", "callback_data": f"unblock:{r['blocked']}"}] for r in rows]
    send(uid, "🚫 <b>Blocked users</b>\nTap to unblock:", cb_kb(kb))

def cmd_block(uid):
    p = get_partner(uid)
    if not p: send(uid, "You're not in a chat."); return
    db.execute("INSERT OR IGNORE INTO blocks(owner,blocked,ts) VALUES(?,?,?)", (uid, p, int(time.time()))); db.commit()
    end_pair(uid)
    send(uid, "🚫 Blocked & left the chat.")
    send(p, "💨 <b>Your partner ended the dialogue</b>\n\n/search — find a new partner", end_kb(uid))

# ---- report / ban ----
def report_ask(uid, target):
    if target == uid or target == ADMIN:
        send(uid, "You can't report this user."); return
    rows, row = [], []
    for key, label in REPORT_REASONS:
        row.append({"text": label, "callback_data": f"rrep:{target}:{key}"})
        if len(row) == 2: rows.append(row); row = []
    if row: rows.append(row)
    rows.append([{"text": "⬅️ Cancel", "callback_data": "noop"}])
    send(uid, "🚩 <b>Report this user</b>\n\nWhat happened? Your report is anonymous.",
         cb_kb(rows))

def cmd_report(uid):
    p = get_partner(uid)
    if not p:
        send(uid, "You're not in a chat right now.\n<i>Use the 🚩 Report button under an ended chat, or /report while chatting.</i>"); return
    report_ask(uid, p)

def do_report(uid, target, reason):
    if target == uid or target == ADMIN:
        send(uid, "You can't report this user."); return
    now = int(time.time())
    if db.execute("SELECT 1 FROM reports WHERE reporter=? AND target=? AND ts>?",
                  (uid, target, now - 86400)).fetchone():
        send(uid, "✅ You already reported this user recently."); return
    if db.execute("SELECT COUNT(*) c FROM reports WHERE reporter=? AND ts>?", (uid, now - 86400)).fetchone()["c"] >= 10:
        send(uid, "⚠️ Too many reports today. Try again tomorrow."); return
    label = dict(REPORT_REASONS).get(reason, "📝 Other")
    db.execute("INSERT INTO reports(reporter,target,reason,ts,status) VALUES(?,?,?,?,'open')",
               (uid, target, reason, now)); db.commit()
    rid = db.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    send(uid, "✅ <b>Report sent</b>\n\nThanks — our team will review it.")
    if ADMIN:
        tr = u(target)
        tstat = "🚫 banned" if tr and tr["banned"] else "active"
        send(ADMIN, f"🚩 <b>Report #{rid}</b>\n\n"
                    f"👤 Reporter: {display(uid)} · <code>{uid}</code>\n"
                    f"🎯 Target: {display(target)} · <code>{target}</code> ({tstat})\n"
                    f"Reason: <b>{label}</b>\n"
                    f"🕒 {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}",
             cb_kb([[{"text": f"🚫 Ban {display(target)}", "callback_data": f"rban:{target}"},
                     {"text": "✅ Dismiss", "callback_data": f"rdismiss:{rid}"}],
                    [{"text": "📋 All reports", "callback_data": "reports:open"}]]))
    # auto-dismiss other open reports? no; leave for admin

def cmd_reports(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = db.execute("SELECT * FROM reports WHERE status='open' ORDER BY ts DESC").fetchall()
    if not rows:
        t = "🚩 <b>Reports</b>\n\n✅ No open reports."
        edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb()); return
    names = {k: v for k, v in REPORT_REASONS}
    lines = [f"🚩 <b>OPEN REPORTS — {len(rows)}</b>", "━━━━━━━━━━━━━━━"]
    kb = []
    for r in rows[:10]:
        tr = u(r["target"])
        b = " 🚫 banned" if tr and tr["banned"] else ""
        ts = time.strftime("%d %b %H:%M", time.localtime(r["ts"]))
        lines.append(f"#{r['id']} · <b>{names.get(r['reason'], r['reason'])}</b>\n"
                     f"   👤 {display(r['reporter'])} (<code>{r['reporter']}</code>) → "
                     f"🎯 {display(r['target'])} (<code>{r['target']}</code>){b}\n"
                     f"   🕒 {ts}")
        kb.append([{"text": f"🚫 Ban {display(r['target'])}", "callback_data": f"rban:{r['target']}"},
                   {"text": f"✅ Dismiss #{r['id']}", "callback_data": f"rdismiss:{r['id']}"}])
    if len(rows) > 10:
        lines.append(f"\n…and <b>{len(rows)-10}</b> more")
    kb.append([{"text": "🔄 Refresh", "callback_data": "reports:open"},
               {"text": "🛠 Admin panel", "callback_data": "adminpanel"}])
    txt = "\n".join(lines)
    edit(uid, mid, txt, cb_kb(kb)) if mid else send(uid, txt, cb_kb(kb))

def do_ban(admin_uid, target, reason="Admin action"):
    if admin_uid != ADMIN: return False
    if target == ADMIN:
        send(admin_uid, "You can't ban the admin."); return False
    if not u(target):
        db.execute("INSERT INTO users(id,created,banned) VALUES(?,?,1)", (target, int(time.time()))); db.commit()
    db.execute("UPDATE users SET banned=1 WHERE id=?", (target,))
    db.execute("DELETE FROM queue WHERE user_id=?", (target,))
    db.commit()
    p = end_pair(target)
    send(target, f"🚫 <b>You have been banned from this bot.</b>\n\nReason: {html.escape(reason)}")
    if p:
        send(p, "💨 <b>Your partner ended the dialogue</b>\n\n/search — find a new partner", end_kb(target))
    return True

def cmd_ban(uid, args):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    if not args:
        send(uid, "Usage: <code>/ban &lt;user_id&gt; [reason]</code>\nSee /reports for open reports."); return
    try: target = int(args[0])
    except Exception: send(uid, "Usage: <code>/ban &lt;user_id&gt; [reason]</code>"); return
    reason = " ".join(args[1:]) or "Admin action"
    if do_ban(uid, target, reason):
        db.execute("UPDATE reports SET status='banned' WHERE target=? AND status='open'", (target,)); db.commit()
        send(uid, f"🚫 <b>Banned</b> <code>{target}</code> — {html.escape(reason)}")

def cmd_unban(uid, args):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    if not args:
        send(uid, "Usage: <code>/unban &lt;user_id&gt;</code>"); return
    try: target = int(args[0])
    except Exception: send(uid, "Usage: <code>/unban &lt;user_id&gt;</code>"); return
    db.execute("UPDATE users SET banned=0 WHERE id=?", (target,)); db.commit()
    send(uid, f"✅ <b>Unbanned</b> <code>{target}</code>.")
    send(target, "✅ Your access has been restored. Welcome back!")

def cmd_bans(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = db.execute("SELECT id, nickname FROM users WHERE banned=1 ORDER BY id").fetchall()
    if not rows:
        t = "✅ <b>No banned users.</b>"
        edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb()); return
    lines = [f"🚫 <b>Banned users — {len(rows)}</b>", "━━━━━━━━━━━━━━━"]
    kb = []
    for r in rows[:10]:
        nm = html.escape(r["nickname"] or "Stranger")
        lines.append(f"• <code>{r['id']}</code> {nm}")
        kb.append([{"text": f"♻️ Unban {nm} ({r['id']})", "callback_data": f"unban:{r['id']}"}])
    if len(rows) > 10:
        lines.append(f"\n…and <b>{len(rows)-10}</b> more")
    lines.append("\n<i>Tap ♻️ Unban to restore access, or use /ban &lt;id&gt; [reason] · /unban &lt;id&gt;.</i>")
    kb.append([{"text": "🔄 Refresh", "callback_data": "bans:open"},
               {"text": "🛠 Admin panel", "callback_data": "adminpanel"}])
    txt = "\n".join(lines)
    edit(uid, mid, txt, cb_kb(kb)) if mid else send(uid, txt, cb_kb(kb))

# ---- spam filter toggle ----
def cmd_spamfilter(uid, args):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    a = (args[0].lower() if args else "")
    if a in ("on", "off"):
        set_meta("spam_filter", "1" if a == "on" else "0")
    send(uid, f"🛡 Spam filter: <b>{'ON' if get_meta('spam_filter','1') != '0' else 'OFF'}</b>\n"
              "<i>Usage: /spamfilter on|off</i>")

# ---- daily streak + coins ----
def _daynum(ts): return int(time.strftime("%Y%m%d", time.localtime(ts)))

def check_daily(uid):
    r = u(uid)
    if not r or uid == ADMIN: return
    now = int(time.time()); today = _daynum(now)
    if (r["last_daily"] or 0) >= today: return
    yest = _daynum(now - 86400)
    streak = ((r["streak"] or 0) + 1) if (r["last_daily"] or 0) == yest else 1
    coins_gain = 3 if streak % 7 == 0 else 1
    bonus = ""
    if streak % 7 == 0:
        bonus = "\n👑 <b>7-day streak bonus:</b> 1 day Premium requested — needs admin approval."
    db.execute("UPDATE users SET streak=?, last_daily=?, coins=COALESCE(coins,0)+?, searches=searches+? WHERE id=?",
               (streak, today, coins_gain, 5, uid)); db.commit()
    to_next = 7 - (streak % 7)
    send(uid, f"🔥 <b>Day {streak} streak!</b>\n"
              f"🎁 +5 searches · 🪙 +{coins_gain} coins{bonus}\n"
              f"<i>Next 7-day Premium reward in {to_next} day(s).</i>")
    if streak % 7 == 0:
        request_premium(uid, 1, "streak7", "🔥 <b>7-day streak reached</b> — 1 day of <b>Premium</b> requested.",
                        admin_extra=f"\n🔥 Streak: <b>{streak}</b>")

def daily_text_kb(uid):
    r = u(uid)
    streak = r["streak"] or 0; coins = r["coins"] or 0
    to_next = 7 - (streak % 7)
    txt = ("🔥 <b>DAILY STREAK</b>\n"
           "━━━━━━━━━━━━━━━\n\n"
           f"🔥 Streak: <b>{streak}</b> day(s)\n"
           f"🪙 Coins: <b>{coins}</b>\n"
           f"👑 7-day Premium reward in: <b>{to_next}</b> day(s)\n\n"
           "Every day you open the bot: <b>+5 searches</b> and <b>+1 coin</b>.\n"
           "Day 7 of a streak: <b>+3 coins</b> and <b>1 day Premium</b> (admin approval required).\n\n"
           "🪙 <b>10 coins = 1 day Premium</b> (admin approval required)")
    rows = []
    if coins >= 10:
        rows.append([{"text": "👑 Redeem 10 coins → 1 day Premium", "callback_data": "coins:redeem"}])
    else:
        rows.append([{"text": f"🪙 {coins}/10 — keep going!", "callback_data": "coins:none"}])
    rows.append([{"text": "⬅️ Back to menu", "callback_data": "menu:home"}])
    return txt, cb_kb(rows)

def cmd_daily(uid):
    txt, kb = daily_text_kb(uid); send(uid, txt, kb)

def redeem_coins(uid):
    r = u(uid)
    if not r or (r["coins"] or 0) < 10:
        send(uid, "🪙 You need 10 coins to redeem — keep your streak going!"); return
    if pending_prem_request(uid, "coins"):
        send(uid, "⏳ You already have a coin redemption waiting for admin approval."); return
    db.execute("UPDATE users SET coins=coins-10 WHERE id=?", (uid,)); db.commit()
    rid = request_premium(uid, 1, "coins", "🪙 <b>10 coins redeemed</b> — 1 day of <b>Premium</b> requested.")
    if not rid:                                # safety: refund if no request was created
        db.execute("UPDATE users SET coins=COALESCE(coins,0)+10 WHERE id=?", (uid,)); db.commit()

# ---- icebreakers ----
BTN_ICE = "🎲 Icebreaker"
def icebreak(uid):
    p = get_partner(uid)
    if not p:
        send(uid, "🎲 <b>Icebreakers</b> are for chats!\n\nTap ➡️ Next to find a partner first.", MAIN_KB); return
    q = random.choice(ICEBREAKERS)
    txt = f"🧊 <b>Icebreaker</b>\n\n{q}"
    kb = cb_kb([[{"text": "🎲 Another", "callback_data": "ice:next"}]])
    send(uid, txt, kb); send(p, txt, kb)

# ---- interests ----
TAGS_TEXT = ("🏷 <b>Your interests</b>\n"
             "Pick what you love — shared interests show up when you match.\n"
             "Tap to toggle:")
def tags_kb(uid):
    cur = set(get_tags(uid)); rows, row = [], []
    for i, t in enumerate(INTERESTS):
        row.append({"text": ("✅ " if t in cur else "⬜ ") + t, "callback_data": f"tag:{i}"})
        if len(row) == 2: rows.append(row); row = []
    if row: rows.append(row)
    rows.append([{"text": "⬅️ Back to profile", "callback_data": "menu:profile"}])
    return cb_kb(rows)

def toggle_tag(uid, i):
    if not (0 <= i < len(INTERESTS)): return
    cur = get_tags(uid); t = INTERESTS[i]
    if t in cur: cur.remove(t)
    else: cur.append(t)
    db.execute("UPDATE users SET tags=? WHERE id=?", ("|".join(cur), uid)); db.commit()

# ---- reconnect ----
def rc_ask(uid, other):
    if other == uid or other == ADMIN:
        send(uid, "Not available."); return
    if is_blocked(uid, other):
        send(uid, "🚫 Can't reconnect — one of you blocked the other."); return
    orow = u(other)
    if orow and orow["banned"]:
        send(uid, "Not available."); return
    now = int(time.time())
    row = db.execute("SELECT * FROM reconnects WHERE from_id=? AND to_id=?", (uid, other)).fetchone()
    if row and row["status"] == "pending" and now - row["ts"] < 86400:
        send(uid, "💌 You already asked them — waiting for their reply."); return
    db.execute("INSERT OR REPLACE INTO reconnects(from_id,to_id,ts,status) VALUES(?,?,?,'pending')",
               (uid, other, now)); db.commit()
    send(uid, "💌 <b>Reconnect request sent</b>\n\nIf they accept, you'll be connected again.", MAIN_KB)
    send(other, "💌 <b>Your last partner wants to chat again</b>\n\nAccept to reconnect?",
         cb_kb([[{"text": "✅ Accept", "callback_data": f"rcok:{uid}"},
                 {"text": "❌ Decline", "callback_data": f"rcno:{uid}"}]]))

def rc_accept(uid, other, mid=None):
    now = int(time.time())
    req = db.execute("SELECT * FROM reconnects WHERE from_id=? AND to_id=? AND status='pending'",
                     (other, uid)).fetchone()
    if not req or now - req["ts"] > 3 * 86400:
        send(uid, "⌛ This reconnect request has expired."); return
    if is_blocked(uid, other):
        send(uid, "🚫 Can't reconnect — one of you blocked the other."); return
    if ((u(other) or {}).get("banned")) or ((u(uid) or {}).get("banned")):
        send(uid, "Not available."); return
    if get_partner(uid):
        send(uid, "💬 You're in a chat right now — finish it first, then tap Accept again."); return
    op = get_partner(other)
    if op and op != uid:
        send(uid, "⏳ They're in another chat right now — try again in a little while."); return
    db.execute("UPDATE reconnects SET status='accepted' WHERE from_id=? AND to_id=?", (other, uid))
    db.execute("DELETE FROM reconnects WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)",
               (uid, other, other, uid))
    db.commit()
    db.execute("DELETE FROM queue WHERE user_id IN (?,?)", (other, uid)); db.commit()
    pair(other, uid)
    send(other, "💌 <b>Your last partner accepted!</b> You're reconnected.")
    if mid: edit(uid, mid, "✅ <b>Reconnected</b> — say hi again 👋")
    else: send(uid, "✅ <b>Reconnected</b> — say hi again 👋")

def rc_decline(uid, other, mid=None):
    db.execute("UPDATE reconnects SET status='declined' WHERE from_id=? AND to_id=?", (other, uid)); db.commit()
    if mid: edit(uid, mid, "❌ <b>Reconnect declined.</b>")
    send(other, "😔 Your last partner declined to reconnect.")

# ---- admin control panel ----
def _count(q, *a):
    r = db.execute(q, a).fetchone()
    return r[0] if r and r[0] is not None else 0

def admin_panel_kb():
    now = int(time.time())
    pending  = _count("SELECT COUNT(*) FROM payments WHERE status='pending'")
    premreqs = _count("SELECT COUNT(*) FROM prem_requests WHERE status='pending'")
    reports  = _count("SELECT COUNT(*) FROM reports WHERE status='open'")
    prem     = _count("SELECT COUNT(*) FROM users WHERE premium_until > ?", now)
    banned   = _count("SELECT COUNT(*) FROM users WHERE banned=1")
    live = bot_enabled(); ann = announce_enabled()
    spam = get_meta("spam_filter", "1") != "0"
    return cb_kb([
        [{"text": "📊 Stats", "callback_data": "stats:refresh"},
         {"text": f"⏳ Pending ({pending})", "callback_data": "pending:open"}],
        [{"text": f"⭐ Reward requests ({premreqs})", "callback_data": "premreqs:open"},
         {"text": f"⭐ Premium users ({prem})", "callback_data": "plist:0"}],
        [{"text": "🚨 Unpaid Premium", "callback_data": "freeloaders:open"},
         {"text": f"🚩 Reports ({reports})", "callback_data": "reports:open"}],
        [{"text": f"🚫 Bans ({banned})", "callback_data": "bans:open"},
         {"text": "🕵️ Who's chatting", "callback_data": "who:list"}],
        [{"text": "🎁 Grant Premium", "callback_data": "admin:grant"},
         {"text": "🎨 Button icons", "callback_data": "admin:icons"}],
        [{"text": f"📣 Announcements: {'ON' if ann else 'OFF'}", "callback_data": "adtoggle"},
         {"text": "📢 Channel", "callback_data": "admin:channel"}],
        [{"text": f"🛡 Spam filter: {'ON' if spam else 'OFF'}", "callback_data": "spamtoggle"},
         {"text": "📝 Broadcast help", "callback_data": "admin:broadcast"}],
        [{"text": ("⏸ Pause bot" if live else "▶️ Resume bot"), "callback_data": "bottoggle"}],
        [{"text": "🛑 Stop everyone's chat", "callback_data": "stopall:ask"}],
        [{"text": "🔄 Refresh", "callback_data": "adminpanel"}],
    ])

def cmd_adminpanel(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    now = int(time.time())
    live = bot_enabled()
    chatting = _count("SELECT COUNT(*) FROM pairs")
    queued   = _count("SELECT COUNT(*) FROM queue")
    prem     = _count("SELECT COUNT(*) FROM users WHERE premium_until > ?", now)
    pending  = _count("SELECT COUNT(*) FROM payments WHERE status='pending'")
    premreqs = _count("SELECT COUNT(*) FROM prem_requests WHERE status='pending'")
    reports  = _count("SELECT COUNT(*) FROM reports WHERE status='open'")
    banned   = _count("SELECT COUNT(*) FROM users WHERE banned=1")
    txt = ("🛠 <b>ADMIN CONTROL PANEL</b>\n"
           "━━━━━━━━━━━━━━━\n"
           f"🤖 Bot: <b>{'🟢 LIVE' if live else '🛠 PAUSED'}</b>\n"
           f"💬 Chats: <b>{chatting}</b> · 🔎 Searching: <b>{queued}</b>\n"
           f"⭐ Active Premium: <b>{prem}</b> · 🚫 Banned: <b>{banned}</b>\n"
           f"⏳ Pending payments: <b>{pending}</b> · ⭐ Reward requests: <b>{premreqs}</b>\n"
           f"🚩 Open reports: <b>{reports}</b>\n"
           "━━━━━━━━━━━━━━━\n"
           "Every admin tool in one place — tap a button:")
    kb = admin_panel_kb()
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def admin_grant_info(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    txt = ("🎁 <b>Grant Premium</b>\n\n"
           "Send:\n<code>/grant &lt;user_id&gt; [days]</code>\n\n"
           f"• Default: <b>{CFG['premium_days']} days</b>\n"
           "• Also works by replying to a user's message\n"
           "• Extends from their current expiry, never shortens it\n\n"
           "To remove Premium: ⭐ Premium users → pick a user → ⛔ Revoke.")
    kb = cb_kb([[{"text": "⭐ Premium users", "callback_data": "plist:0"}],
                [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def admin_broadcast_info(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    txt = ("📣 <b>Announce / broadcast</b>\n\n"
           f"Announcements are <b>{'ON' if announce_enabled() else 'OFF'}</b>.\n\n"
           "Send:\n<code>/announce &lt;text&gt;</code>\n\n"
           "It shows a <b>preview</b> with:\n"
           "👁 Test on me · 📤 Send to all · ❌ Cancel\n"
           "Nothing is sent until you tap <b>📤 Send to all</b>.\n\n"
           "Or post in your announcement channel — it comes here for preview first.\n"
           "Use the toggle in the panel or <code>/announce on|off</code>.")
    edit(uid, mid, txt, admin_back_kb()) if mid else send(uid, txt, admin_back_kb())

def cmd_icons(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    gid = get_meta("icon_girl") or "—"
    bid = get_meta("icon_boy") or "—"
    cid = get_meta("icon_check") or "—"
    txt = ("🎨 <b>Button icons</b>\n\n"
           f"👩 Girl icon: <code>{html.escape(gid)}</code>\n"
           f"👨 Boy icon: <code>{html.escape(bid)}</code>\n"
           f"☑️ Check icon: <code>{html.escape(cid)}</code>\n\n"
           "<b>Set icons:</b>\n"
           "<code>/seticon girl &lt;custom_emoji_id&gt;</code>\n"
           "<code>/seticon boy &lt;custom_emoji_id&gt;</code>\n"
           "<code>/seticon check &lt;custom_emoji_id&gt;</code>\n\n"
           "<i>Custom emoji icons need Telegram Premium on the owner's account; standard emojis are used when unset.</i>")
    edit(uid, mid, txt, admin_back_kb()) if mid else send(uid, txt, admin_back_kb())

# ---- stop everyone's chat (admin panic button) ----
def stop_all_ask(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    n_pairs = _count("SELECT COUNT(*) FROM pairs")
    n_q     = _count("SELECT COUNT(*) FROM queue")
    txt = ("🛑 <b>Stop everyone's chat?</b>\n\n"
           f"💬 Active chats: <b>{n_pairs}</b>\n"
           f"🔎 Searching in queue: <b>{n_q}</b>\n\n"
           "This ends <b>every</b> chat right now, clears the whole search queue, "
           "sets everyone idle and notifies every affected user.\n\n"
           "⚠️ <b>Cannot be undone</b> — everyone will need to tap ➡️ Next again.")
    kb = cb_kb([[{"text": f"✅ Yes — stop everyone ({n_pairs} chats · {n_q} searching)", "callback_data": "stopall:yes"}],
                [{"text": "❌ Cancel", "callback_data": "adminpanel"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def do_stop_all(uid, mid=None):
    if uid != ADMIN: return
    pairs = db.execute("SELECT a, b FROM pairs").fetchall()
    queued = [r["user_id"] for r in db.execute("SELECT user_id FROM queue").fetchall()]
    targets = {}
    for p in pairs:
        if p["a"]: targets[p["a"]] = "chat"
        if p["b"]: targets[p["b"]] = "chat"
    for q in queued:
        targets.setdefault(q, "search")
    db.execute("DELETE FROM pairs")
    db.execute("DELETE FROM queue")
    db.execute("DELETE FROM msgmap")
    db.execute("UPDATE users SET state='idle' WHERE state IS NOT NULL AND state!='idle'")
    db.commit()
    sent = 0
    for x, kind in targets.items():
        if kind == "chat":
            ok = send(x, "🛑 <b>Chat ended by admin</b>\n\nAll chats were stopped by the admin.\n"
                         "Tap ➡️ Next to find a new partner.", MAIN_KB)
        else:
            ok = send(x, "🛑 <b>Search stopped by admin</b>\n\nAll searches were stopped by the admin.\n"
                         "Tap ➡️ Next to search again.", MAIN_KB)
        if ok: sent += 1
        time.sleep(0.05)
    done = (f"🛑 <b>Everyone stopped</b>\n\n"
            f"💬 Chats ended: <b>{len(pairs)}</b>\n"
            f"🔎 Searches cancelled: <b>{len(queued)}</b>\n"
            f"📨 Users notified: <b>{sent}</b>\n\n"
            "<i>Everyone is now idle. They can tap ➡️ Next to start again.</i>")
    kb = cb_kb([[{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    edit(uid, mid, done, kb) if mid else send(uid, done, kb)

# ---- /who: admin sees partner name, chat ID + Telegram profile ----
def tg_profile(uid, live=False):
    """Best-effort Telegram identity: live getChat when asked, stored fields otherwise."""
    r = u(uid) or {}
    info = None
    if live:
        try: info = api("getChat", chat_id=uid)
        except Exception: info = None
    if not isinstance(info, dict): info = {}
    first = (info.get("first_name") or r.get("first_name") or "").strip()
    last  = (info.get("last_name") or r.get("last_name") or "").strip()
    uname = (info.get("username") or r.get("username") or "").strip().lstrip("@")
    return {"first_name": first, "last_name": last, "username": uname,
            "name": (first + " " + last).strip()}

def tg_link(uid, info=None):
    uname = (info or {}).get("username") or ""
    if uname:
        esc = html.escape(uname)
        return f'<a href="https://t.me/{esc}">@{esc}</a>'
    return f'<a href="tg://user?id={uid}">open Telegram profile</a>'

def _who_card(target, live=True):
    r = u(target)
    if not r: return None
    info = tg_profile(target, live=live)
    p = get_partner(target)
    in_q = db.execute("SELECT 1 FROM queue WHERE user_id=?", (target,)).fetchone()
    state = "🚫 banned" if r["banned"] else ("💬 chatting" if p else ("🔎 searching" if in_q else "⚪ idle"))
    g = {"m": "♂ male", "f": "♀ female", "o": "other"}.get(r["gender"], "—")
    last = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_seen"])) if r["last_seen"] else "—"
    lines = [
        f"👤 Nickname: <b>{html.escape(r['nickname'] or 'Stranger')}</b>",
        f"🪪 Telegram name: <b>{html.escape(info['name']) or '—'}</b>",
        f"🔗 Telegram profile: {tg_link(target, info)}",
        f"🆔 Chat ID: <code>{target}</code>",
        f"⚧ {g} · 🎂 {r['age'] or '—'} · 🌍 {html.escape(r['country'] or '—')}",
        f"⭐ Premium: {'✅ Active' if is_premium(target) else '❌ Not active'} · 🎁 Invites: {r['invites'] or 0}",
        f"📌 Status: {state}",
        f"🕒 Last seen: {last}",
    ]
    return "\n".join(lines), info, p

def cmd_who(uid, args=None, mid=None):
    """Admin-only: see who someone is chatting with — name, chat ID, Telegram profile."""
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    args = args or []
    target = None
    if args:
        try: target = int(str(args[0]).lstrip("@"))
        except Exception: target = None
    if target is None and get_partner(uid):
        target = get_partner(uid)                 # /who while admin is chatting → own partner
    if target is not None:
        card = _who_card(target)
        if not card:
            t = f"❌ No user found with id <code>{target}</code>."
            edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb()); return
        lines, info, p = card
        txt = ("🕵️ <b>Who is this?</b> (admin only)\n"
               "━━━━━━━━━━━━━━━\n" + lines)
        if p:
            pr = u(p) or {}
            pinfo = tg_profile(p, live=False)
            txt += ("\n\n💬 <b>Currently chatting with:</b>\n"
                    f"👤 <b>{html.escape(pr.get('nickname') or 'Stranger')}</b>\n"
                    f"🪪 Telegram name: <b>{html.escape(pinfo['name']) or '—'}</b>\n"
                    f"🔗 {tg_link(p, pinfo)}\n"
                    f"🆔 Chat ID: <code>{p}</code>")
        kb = cb_kb([[{"text": "🔄 Refresh", "callback_data": f"who:{target}"}],
                    [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
        edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)
        return
    pairs = db.execute("SELECT a, b, started FROM pairs ORDER BY started DESC").fetchall()
    kb = cb_kb([[{"text": "🔄 Refresh", "callback_data": "who:list"}],
                [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    if not pairs:
        txt = ("🕵️ <b>Who's chatting</b>\n\n"
               "💬 Nobody is chatting right now.\n\n"
               "<i>Tip: send <code>/who &lt;user_id&gt;</code> — or <code>/who</code> while you're in a chat — "
               "to see the other person's name, chat ID and Telegram profile.</i>")
        edit(uid, mid, txt, kb) if mid else send(uid, txt, kb); return
    lines = [f"🕵️ <b>Who's chatting now — {len(pairs)}</b>", "━━━━━━━━━━━━━━━"]
    for p in pairs[:10]:
        a, b = p["a"], p["b"]
        ra, rb = (u(a) or {}), (u(b) or {})
        ia, ib = tg_profile(a, live=False), tg_profile(b, live=False)
        lines.append(f"👤 <b>{html.escape(ra.get('nickname') or 'Stranger')}</b> · 🆔 <code>{a}</code>\n"
                     f"   🪪 {html.escape(ia['name']) or '—'} · {tg_link(a, ia)}\n"
                     f"👤 <b>{html.escape(rb.get('nickname') or 'Stranger')}</b> · 🆔 <code>{b}</code>\n"
                     f"   🪪 {html.escape(ib['name']) or '—'} · {tg_link(b, ib)}")
    if len(pairs) > 10:
        lines.append(f"\n…and <b>{len(pairs)-10}</b> more")
    txt = "\n".join(lines)
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def cmd_stats(uid, mid=None):
    """Admin-only dashboard."""
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    now = int(time.time())
    def one(q, *a):
        r = db.execute(q, a).fetchone(); return r[0] if r and r[0] is not None else 0
    total    = one("SELECT COUNT(*) FROM users")
    prem     = one("SELECT COUNT(*) FROM users WHERE premium_until > ?", now)
    paid     = one("SELECT COUNT(DISTINCT user_id) FROM payments WHERE status='approved'")
    revenue  = one("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='approved' AND method!='stars'")
    pending  = one("SELECT COUNT(*) FROM payments WHERE status='pending'")
    premreqs = one("SELECT COUNT(*) FROM prem_requests WHERE status='pending'")
    openrep  = one("SELECT COUNT(*) FROM reports WHERE status='open'")
    banned   = one("SELECT COUNT(*) FROM users WHERE banned=1")
    chatting = one("SELECT COUNT(*) FROM users WHERE state='chatting'")
    searching= one("SELECT COUNT(*) FROM queue")
    filtered = one("SELECT COUNT(*) FROM queue q JOIN users u ON u.id=q.user_id JOIN meta m ON m.key='pref_'||q.user_id "
                   "WHERE u.premium_until > ? AND m.value IN ('f','m')", now)
    online5  = one("SELECT COUNT(*) FROM users WHERE last_seen > ?", now - 300)
    online15 = one("SELECT COUNT(*) FROM users WHERE last_seen > ?", now - 900)
    online60 = one("SELECT COUNT(*) FROM users WHERE last_seen > ?", now - 3600)
    new24    = one("SELECT COUNT(*) FROM users WHERE created > ?", now - 86400)
    new7     = one("SELECT COUNT(*) FROM users WHERE created > ?", now - 7 * 86400)
    txt = ("📊 <b>ADMIN STATS</b>\n"
           "━━━━━━━━━━━━━━━\n"
           f"👥 <b>Total users:</b> {total}\n"
           f"🆕 New: <b>{new24}</b> (24h) · <b>{new7}</b> (7d)\n\n"
           f"🟢 <b>Online now:</b> {online5}\n"
           f"     15 min: {online15} · 1 h: {online60}\n"
           f"💬 <b>In chat:</b> {chatting}  ·  🔎 Searching: {searching}"
           + (f" (🎯 {filtered} waiting on gender filter)" if filtered else "") + "\n\n"
           f"⭐ <b>Premium active:</b> {prem}\n"
           f"💳 <b>Paid users:</b> {paid}  ·  💰 <b>₹{revenue}</b> earned\n"
           f"⏳ Pending payments: <b>{pending}</b>  ·  ⭐ Reward requests: <b>{premreqs}</b>\n"
           f"🚩 Open reports: <b>{openrep}</b>  ·  🚫 Banned: <b>{banned}</b>\n"
           "━━━━━━━━━━━━━━━\n"
           f"<i>{time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}</i>")
    kb = cb_kb([[{"text": "🔄 Refresh", "callback_data": "stats:refresh"},
                 {"text": f"⏳ Pending ({pending})", "callback_data": "pending:open"}],
                [{"text": f"⭐ Premium users ({prem})", "callback_data": "plist:0"},
                 {"text": f"🚩 Reports ({openrep})", "callback_data": "reports:open"}],
                [{"text": f"⭐ Reward requests ({premreqs})", "callback_data": "premreqs:open"}],
                [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)
def free_premium_users():
    now = int(time.time())
    return db.execute(
        """SELECT * FROM users u
           WHERE u.premium_until > ?
             AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.user_id=u.id AND p.status='approved')
           ORDER BY u.premium_until DESC""", (now,)).fetchall()

def cmd_freeloaders(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = free_premium_users()
    if not rows:
        t = "✅ <b>All clean!</b>\nNo unpaid Premium accounts found."
        edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb()); return
    lines = [f"🚨 <b>Unpaid Premium accounts:</b> {len(rows)}\n"]
    for r in rows[:30]:
        exp = time.strftime("%Y-%m-%d", time.localtime(r["premium_until"]))
        lines.append(f"• <code>{r['id']}</code>  {html.escape(r['nickname'] or 'Stranger')} — until {exp}")
    if len(rows) > 30:
        lines.append(f"…and <b>{len(rows)-30}</b> more")
    lines.append("\n⚠️ These have Premium but no approved payment.")
    lines.append("<i>(Anyone you granted manually by hand also shows here — check before nuking.)</i>")
    kb = cb_kb([[{"text": f"🚫 Revoke all {len(rows)} & notify", "callback_data": "revokefree:yes"}],
                [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    txt = "\n".join(lines)
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

NOTICE = ("ℹ️ <b>Heads up</b>\n\n"
          "Premium on your account was switched on by a technical glitch — not by a purchase — "
          "and it has now been corrected. You were <b>not charged</b>, so nothing is owed; "
          "Premium is simply off.\n\n"
          "You can subscribe anytime with /premium. Thanks for understanding! 💛")

def do_revoke_free(uid, mid=None):
    if uid != ADMIN: return
    rows = free_premium_users()
    n = 0
    for r in rows:
        db.execute("UPDATE users SET premium_until=0 WHERE id=?", (r["id"],)); n += 1
    db.commit()
    for r in rows:
        send(r["id"], NOTICE)
        time.sleep(0.05)
    t = (f"✅ <b>Done.</b>\nRevoked Premium from <b>{n}</b> account(s) "
         f"and sent them the notice.")
    edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb())

# ---- premium subscribers panel ----
PREMIUM_PAGE = 6

REVOKE_MSG = {
 "rules":   "⛔ <b>Premium removed</b>\n\nYour Premium access was removed after a rules violation.\n"
            "You can still use the bot for free — /rules",
 "payment": "⛔ <b>Premium removed</b>\n\nYour Premium access was removed because the payment could not be verified.\n"
            "If you think this is a mistake, contact the admin.",
 "abuse":   "⛔ <b>Premium removed</b>\n\nYour Premium access was removed due to misuse of the service.\n"
            "You can still use the bot for free.",
 "none":    "ℹ️ <b>Premium removed</b>\n\nYour Premium access was removed by the admin.\n"
            "You can still use the bot for free.",
}

def premium_rows():
    return db.execute("SELECT * FROM users WHERE premium_until > ? ORDER BY premium_until DESC",
                      (int(time.time()),)).fetchall()

def _paid_badge(uid):
    r = db.execute("SELECT 1 FROM payments WHERE user_id=? AND status='approved' LIMIT 1", (uid,)).fetchone()
    return "💳" if r else "🎁"

def cmd_premiums(uid, mid=None, page=0):
    """Admin: list every active Premium user, with view + revoke buttons."""
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = premium_rows()
    if not rows:
        t = "⭐ <b>Premium users</b>\n\nNo active Premium subscribers right now."
        edit(uid, mid, t, admin_back_kb()) if mid else send(uid, t, admin_back_kb()); return
    pages = max(1, (len(rows) + PREMIUM_PAGE - 1) // PREMIUM_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PREMIUM_PAGE:(page + 1) * PREMIUM_PAGE]
    lines = [f"⭐ <b>PREMIUM USERS — {len(rows)}</b>", "━━━━━━━━━━━━━━━"]
    kb = []
    now = time.time()
    for r in chunk:
        days = max(0, int((r["premium_until"] - now) // 86400))
        seen = time.strftime("%d %b", time.localtime(r["last_seen"])) if r["last_seen"] else "—"
        nm = html.escape(r["nickname"] or "Stranger")
        lines.append(f"{_paid_badge(r['id'])} <b>{nm}</b> · <code>{r['id']}</code>\n"
                     f"      ⏳ {days}d left · 👁 seen {seen}")
        kb.append([{"text": f"👁 {nm}", "callback_data": f"pv:{r['id']}"},
                   {"text": "⛔ Revoke", "callback_data": f"rv:{r['id']}"}])
    nav = []
    if page > 0: nav.append({"text": "⬅️", "callback_data": f"plist:{page-1}"})
    nav.append({"text": f"{page+1}/{pages}", "callback_data": f"plist:{page}"})
    if page < pages - 1: nav.append({"text": "➡️", "callback_data": f"plist:{page+1}"})
    kb.append(nav)
    kb.append([{"text": "🔄 Refresh", "callback_data": f"plist:{page}"},
               {"text": "🛠 Admin panel", "callback_data": "adminpanel"}])
    lines.append("\n<i>💳 paid · 🎁 granted by hand</i>")
    txt = "\n".join(lines)
    edit(uid, mid, txt, cb_kb(kb)) if mid else send(uid, txt, cb_kb(kb))

def premium_view(uid, target, mid=None):
    if uid != ADMIN: return
    r = u(target)
    if not r:
        send(uid, "❌ User not found."); return
    now = int(time.time())
    until = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["premium_until"])) if r["premium_until"] else "—"
    days = max(0, int((r["premium_until"] - now) // 86400))
    paid = db.execute("SELECT COALESCE(SUM(CASE WHEN method!='stars' THEN 1 ELSE 0 END),0), "
                      "COALESCE(SUM(CASE WHEN method!='stars' THEN amount ELSE 0 END),0) "
                      "FROM payments WHERE user_id=? AND status='approved'", (target,)).fetchone()
    stars = db.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM payments "
                       "WHERE user_id=? AND status='approved' AND method='stars'", (target,)).fetchone()
    last = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_seen"])) if r["last_seen"] else "—"
    joined = time.strftime("%Y-%m-%d", time.localtime(r["created"])) if r["created"] else "—"
    g = {"m": "♂ male", "f": "♀ female", "o": "other"}.get(r["gender"], "—")
    txt = (f"👤 <b>{html.escape(r['nickname'] or 'Stranger')}</b>\n"
           "━━━━━━━━━━━━━━━\n"
           f"🆔 <code>{target}</code>\n"
           f"⚧ {g} · 🎂 {r['age'] or '—'}\n"
           f"📝 <i>{html.escape(r['about'] or '—')}</i>\n\n"
           f"⭐ Premium until: <b>{until}</b> ({days}d left)\n"
           f"💳 Approved payments: <b>{paid[0]}</b> · ₹{paid[1]}\n"
           + (f"⭐ Stars payments: <b>{stars[0]}</b> · ⭐{stars[1]}\n" if stars[0] else "")
           + f"🎁 Invites: <b>{r['invites']}</b> · 🔎 Searches: <b>{r['searches']}</b>\n"
           f"🕒 Last seen: {last}\n"
           f"📅 Joined: {joined}\n"
           f"🛡 Status: {'banned' if r['banned'] else 'active'}")
    kb = cb_kb([[{"text": "⛔ Revoke Premium", "callback_data": f"rv:{target}"}],
                [{"text": "⬅️ Back to list", "callback_data": "plist:0"}],
                [{"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def premium_revoke_ask(uid, target, mid=None):
    if uid != ADMIN: return
    r = u(target)
    if not r:
        send(uid, "❌ User not found."); return
    nm = html.escape(r["nickname"] or "Stranger")
    txt = (f"⛔ <b>Revoke Premium</b>\n\n"
           f"👤 <b>{nm}</b> · <code>{target}</code>\n\n"
           "Pick a reason — the user gets a notice with it:")
    kb = cb_kb([[{"text": "🚫 Rules violation", "callback_data": f"rvok:{target}:rules"}],
                [{"text": "💳 Payment issue", "callback_data": f"rvok:{target}:payment"}],
                [{"text": "⚠️ Misuse", "callback_data": f"rvok:{target}:abuse"}],
                [{"text": "🗑 No reason", "callback_data": f"rvok:{target}:none"}],
                [{"text": "⬅️ Cancel", "callback_data": "plist:0"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

def do_revoke_premium(uid, target, reason, mid=None):
    if uid != ADMIN: return
    db.execute("UPDATE users SET premium_until=0 WHERE id=?", (target,))
    db.execute("INSERT INTO revokes(user_id,reason,ts) VALUES(?,?,?)",
               (target, reason, int(time.time())))
    db.commit()
    send(target, REVOKE_MSG.get(reason, REVOKE_MSG["none"]))
    send(uid, f"✅ Premium revoked for <code>{target}</code> ({reason}) — user notified.")
    cmd_premiums(uid, mid)

# ---- pending payments inbox ----
def pending_payments():
    return db.execute(
        """SELECT p.*, u.nickname FROM payments p LEFT JOIN users u ON u.id=p.user_id
           WHERE p.status='pending' ORDER BY p.ts DESC""").fetchall()

def cmd_pending(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    rows = pending_payments()
    if not rows:
        t = "✅ <b>No pending payments.</b>\nYou're all caught up!"
        kb = cb_kb([[{"text": "🔄 Refresh", "callback_data": "pending:refresh"},
                     {"text": "🛠 Admin panel", "callback_data": "adminpanel"}]])
        edit(uid, mid, t, kb) if mid else send(uid, t, kb); return
    lines = [f"💳 <b>PENDING PAYMENTS — {len(rows)}</b>\n"
             "━━━━━━━━━━━━━━━"]
    kb = []
    for r in rows[:10]:
        when = time.strftime("%d %b %H:%M", time.localtime(r["ts"]))
        nm = html.escape(r["nickname"] or "Stranger")
        days = r["days"] or CFG["premium_days"]
        plan = PREMIUM_UPI_PLANS.get(r["ref"] or "", {}).get("text")
        lines.append(f"👤 <b>{nm}</b>  ·  🆔 <code>{r['user_id']}</code>\n"
                     f"     💵 ₹{r['amount']}  ·  📅 {days} days"
                     + (f"  ·  {plan}" if plan else "") + f"  ·  🕒 {when}")
        kb.append([{"text": f"✅ Approve {nm}", "callback_data": f"approve:{r['user_id']}"},
                   {"text": "❌ Reject", "callback_data": f"reject:{r['user_id']}"}])
    if len(rows) > 10:
        lines.append(f"\n…and <b>{len(rows)-10}</b> more")
    lines.append("\nTap <b>Approve</b> to activate Premium, or <b>Reject</b> to decline.")
    kb.append([{"text": "🔄 Refresh", "callback_data": "pending:refresh"},
               {"text": "🛠 Admin panel", "callback_data": "adminpanel"}])
    txt = "\n".join(lines)
    edit(uid, mid, txt, cb_kb(kb)) if mid else send(uid, txt, cb_kb(kb))

# ---- pause / resume switch ----
def bot_enabled():
    return get_meta("bot_enabled", "1") == "1"

def cmd_toggle(uid, force=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    new = (not bot_enabled()) if force is None else force
    set_meta("bot_enabled", "1" if new else "0")
    if new:
        send(uid, "✅ <b>Bot ENABLED</b> — live for everyone again. 🚀\n\nSend /toggle to pause.")
    else:
        send(uid, "🛠 <b>Bot PAUSED.</b>\nUsers now get a maintenance notice. You can still use all commands.\n\nSend /toggle to resume.")

def announce_enabled(): return get_meta("announce_enabled", "1") != "0"

def cmd_announce(uid, arg):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    arg = (arg or "").strip()
    low = arg.lower()
    if not arg or low in ("on", "off", "status"):
        if low == "on": set_meta("announce_enabled", "1")
        elif low == "off": set_meta("announce_enabled", "0")
        st = "ON" if announce_enabled() else "OFF"
        send(uid, f"📣 <b>Announcements: {st}</b>\n\n"
                  "<code>/announce on</code> · <code>/announce off</code> — toggle broadcasts (sends nothing)\n"
                  "<code>/announce &lt;text&gt;</code> — shows a <b>preview</b> with 👁 Test on me / 📤 Send to all / ❌ Cancel\n\n"
                  "📢 Post in your channel → the post comes here for preview first; nothing goes to users until you tap 📤 Send to all.\n"
                  "See /channel for channel status.")
        return
    if not announce_enabled():
        send(uid, "📣 Announcements are <b>OFF</b>.\n\nUse <code>/announce on</code> to enable before sending."); return
    tok = str(int(time.time() * 1000))[-9:]
    set_meta(f"annpend_{tok}", arg)
    n = len(_bc_recipients())
    send(uid, f"📣 <b>Preview — not sent yet</b>\n"
              f"━━━━━━━━━━━━━━━\n\n{arg}\n\n"
              f"━━━━━━━━━━━━━━━\n👥 Will be sent to <b>{n}</b> users.",
         cb_kb([[{"text": "👁 Test on me", "callback_data": f"anntest:{tok}"},
                 {"text": f"📤 Send to all ({n})", "callback_data": f"annsend:{tok}"}],
                [{"text": "❌ Cancel", "callback_data": f"anncancel:{tok}"}]]))

def cmd_channel(uid, mid=None):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    ch = get_meta("channel_id")
    if not ch:
        txt = ("📢 <b>Announcement channel</b>\n\n❌ Status: <b>Not connected</b>\n\n"
               "1. Channel → Administrators → Add Admin → <b>@Findsomeone_bot</b>\n"
               "2. Allow <b>Post messages</b>\n"
               "3. Post anything in the channel → connected automatically")
        edit(uid, mid, txt, admin_back_kb()) if mid else send(uid, txt, admin_back_kb())
        return
    txt = (f"📢 <b>Announcement channel</b>\n\n"
           f"✅ Status: <b>Connected</b>\n"
           f"Name: <b>{html.escape(get_meta('channel_title','channel'))}</b>\n"
           f"ID: <code>{ch}</code>\n"
           f"Announcements: <b>{'ON' if announce_enabled() else 'OFF'}</b> (<code>/announce on|off</code>)\n"
           f"Channel posts: <b>preview here first → 👁 Test on me / 📤 Send to all / ❌ Cancel</b>")
    edit(uid, mid, txt, admin_back_kb()) if mid else send(uid, txt, admin_back_kb())

def cmd_seticon(uid, arg):
    if uid != ADMIN:
        send(uid, "⛔ This command is for the admin only."); return
    parts = (arg or "").split()
    if len(parts) != 2 or parts[0] not in ("girl", "boy", "check"):
        send(uid, "Usage: <code>/seticon girl|boy|check &lt;custom_emoji_id&gt;</code>\n"
                  "<i>Custom emoji IDs require Telegram Premium on the bot owner's account.</i>")
        return
    set_meta(f"icon_{parts[0]}", parts[1].strip())
    refit_main_kb()
    send(uid, f"✅ Button icon set for <b>{parts[0]}</b>.\nSend /start to refresh your keyboard.\n\n"
              "<i>Requires Telegram Premium on your account, otherwise the icon is ignored.</i>")

def cmd_del(uid, reply_to=None):
    if not reply_to:
        send(uid, "↩️ Reply to one of your messages with /del to delete it for both sides."); return
    r = db.execute("SELECT * FROM msgmap WHERE owner=? AND mid=?", (uid, reply_to)).fetchone()
    if r:
        api("deleteMessage", chat_id=r["partner"], message_id=r["pmsg"])
        db.execute("DELETE FROM msgmap WHERE mid=?", (reply_to,)); db.commit()
    api("deleteMessage", chat_id=uid, message_id=reply_to)
    send(uid, "🗑 Deleted for both sides.")

def send_sticker(chat, file_id):
    return api("sendSticker", chat_id=chat, sticker=file_id)

def find_with(uid, pref):
    if not is_premium(uid):
        send(uid, "🎯 Choosing <b>Girl</b> / <b>Boy</b> is a ⭐ <b>Premium</b> feature.",
             cb_kb([[{"text": "⭐ Get Premium", "callback_data": "menu:premium"}]])); return
    set_meta(f"pref_{uid}", pref)
    send_sticker(uid, GIRL_STICKER if pref == "f" else BOY_STICKER)   # the real sticker on tap
    send(uid, f"🎯 Matching: <b>{'❤️ Girls' if pref == 'f' else '😏 Boys'}</b>")
    cmd_next(uid)

def ask_filter(uid, mid=None):
    txt = "🎯 <b>Who do you want to meet?</b>"
    kb = cb_kb([[{"text": "❤️ Find Girl", "callback_data": "gf"},
                 {"text": "😏 Find Boy", "callback_data": "gb"}],
                [{"text": "🎲 Any", "callback_data": "pref:any"}],
                [{"text": "⬅️ Back", "callback_data": "menu:home"}]])
    edit(uid, mid, txt, kb) if mid else send(uid, txt, kb)

# ---------------------------------------------------------------- relay
def _deliver(p, uid, msg_id, delay):
    try:
        api("sendChatAction", chat_id=p, action="typing")
        if delay > 0: time.sleep(delay)
        copy = api("copyMessage", chat_id=p, from_chat_id=uid, message_id=msg_id)
        if copy:
            db.execute("INSERT OR REPLACE INTO msgmap(mid,owner,partner,pmsg,ts) VALUES(?,?,?,?,?)",
                       (msg_id, uid, p, copy["message_id"], int(time.time()))); db.commit()
    except Exception:
        traceback.print_exc()

def relay(uid, msg):
    p = get_partner(uid)
    if not p: return
    kind = next((k for k in MSG_KIND if k in msg), None)
    if kind is None: return
    if kind not in set((u(p)["media"] or "").split(",")):
        send(uid, f"⚠️ Your partner doesn't accept {kind}. Not delivered."); return
    txt = msg.get("text") or msg.get("caption") or ""
    if uid != ADMIN and get_meta("spam_filter", "1") != "0" and spam_hit(txt):
        send(uid, "🛡 <b>Message blocked</b>\n\n"
                  "Links, @usernames, emails, phone numbers and payment IDs aren't allowed in chat.\n"
                  "Use /link to share your profile.")
        return
    delay = min(2.6, 0.5 + len(txt) * 0.025) if txt else 0.7
    delay *= random.uniform(0.8, 1.25)
    threading.Thread(target=_deliver, args=(p, uid, msg["message_id"], delay), daemon=True).start()

# ---------------------------------------------------------------- dispatch
def handle(msg):
    uid = msg["from"]["id"]; text = (msg.get("text") or "").strip()
    ensure_user(msg["from"]); touch(uid)
    if msg.get("successful_payment"):
        handle_successful_payment(uid, msg["successful_payment"]); return
    ru = u(uid)
    if ru and ru["banned"] and uid != ADMIN:           # banned users are blocked
        send(uid, "🚫 <b>You are banned from this bot.</b>")
        return
    if not bot_enabled() and uid != ADMIN:      # maintenance gate (admin bypasses)
        send(uid, "🛠 <b>Quick maintenance.</b>\nWe'll be back in a few minutes — please try again shortly. 🥀")
        return

    # ---- onboarding is shown on /start, but nobody is blocked from connecting ----
    ru = ru or {}
    if uid != ADMIN and not ru.get("registered"):
        in_reg = (ru.get("state_data") or "").startswith("reg:")
        if text.startswith("/"):
            parts0 = text.split()
            cmd0 = parts0[0].lower().lstrip("/").split("@")[0]
            if cmd0 == "start":
                cmd_start(uid, parts0[1] if len(parts0) > 1 else None)
                return
            if in_reg:                      # user skipped onboarding — clear pending step, let them use the bot
                db.execute("UPDATE users SET state_data=NULL WHERE id=?", (uid,)); db.commit()
        elif text in (BTN_GIRL, BTN_BOY, BTN_NEXT, BTN_STOP, BTN_PROF, BTN_PREM, BTN_SHARE, BTN_ICE):
            if in_reg:
                db.execute("UPDATE users SET state_data=NULL WHERE id=?", (uid,)); db.commit()
        elif text and in_reg:               # plain-text answer to the current onboarding step
            reg_handle_text(uid, text); return

    refill(uid)
    check_daily(uid)

    # (sticker/emoji ID echo removed — it was spamming the admin and blocking relay)

    # ---- reply-keyboard buttons ----
    if text == BTN_GIRL: find_with(uid, "f"); return
    if text == BTN_BOY:  find_with(uid, "m"); return
    if text == BTN_NEXT: cmd_next(uid); return
    if text == BTN_STOP: cmd_stop(uid); return
    if text == BTN_PROF: cmd_profile(uid); return
    if text == BTN_PREM: cmd_premium(uid); return
    if text == BTN_SHARE: cmd_share(uid); return
    if text == BTN_ICE: icebreak(uid); return

    if text.startswith("/"):
        parts = text.split()
        cmd = parts[0].lower().lstrip("/").split("@")[0]
        args = parts[1:]

        # ---- admin commands FIRST (before any fallback) ----
        if cmd in ("grant", "revoke"):
            if uid != ADMIN:
                send(uid, "⛔ This command is for the admin only."); return
            target = None
            if args:
                try: target = int(args[0].lstrip("@"))
                except Exception:
                    try: target = int(args[0]); 
                    except Exception: target = None
            if target is None:
                rt = msg.get("reply_to_message", {}).get("from", {}).get("id")
                target = rt
            if target is None:
                send(uid, f"Usage: <code>/grant &lt;user_id&gt; [days]</code>\n(or reply to a user's message)\n\n"
                          f"Your id: <code>{uid}</code>")
                return
            if cmd == "grant":
                days = CFG["premium_days"]
                if len(args) > 1 and args[1].isdigit(): days = int(args[1])
                grant_premium(target, days, by=uid)
            else:  # revoke
                db.execute("UPDATE users SET premium_until=0 WHERE id=?", (target,)); db.commit()
                send(uid, f"✅ Premium revoked for <code>{target}</code>.")
                send(target, "ℹ️ Your Premium has been deactivated.")
            return
        if cmd in ("whoami", "myid"):
            send(uid, f"🆔 Your id: <code>{uid}</code>\nAdmin: {'✅ yes' if uid == ADMIN else 'no'}"); return
        if cmd in ("reports", "reportlist"):
            cmd_reports(uid); return
        if cmd == "ban":
            cmd_ban(uid, args); return
        if cmd == "unban":
            cmd_unban(uid, args); return
        if cmd in ("bans", "banlist"):
            cmd_bans(uid); return
        if cmd == "spamfilter":
            cmd_spamfilter(uid, args); return
        if cmd in ("stats", "stat"):
            cmd_stats(uid); return
        if cmd in ("admin", "adminpanel", "panel", "dashboard", "ap"):
            cmd_adminpanel(uid); return
        if cmd in ("who", "whois"):
            cmd_who(uid, args); return
        if cmd in ("freeloaders", "audit", "unpaid"):
            cmd_freeloaders(uid); return
        if cmd in ("pending", "payments"):
            cmd_pending(uid); return
        if cmd in ("premreqs", "premrequests", "rewardreqs"):
            cmd_premreqs(uid); return
        if cmd in ("premiums", "subs", "pusers", "plist"):
            arg0 = args[0] if args else ""
            if arg0.isdigit() and u(int(arg0)): premium_view(uid, int(arg0))
            else: cmd_premiums(uid)
            return
        if cmd in ("toggle", "pause", "resume"):
            cmd_toggle(uid, force=(False if cmd == "pause" else True if cmd == "resume" else None))
            return
        if cmd == "seticon":
            cmd_seticon(uid, " ".join(args)); return
        if cmd == "announce":
            cmd_announce(uid, " ".join(args)); return
        if cmd == "channel":
            cmd_channel(uid); return

        # ---- everyone ----
        simple = {
            "next": cmd_next, "search": cmd_next, "stop": cmd_stop, "link": cmd_link, "profile": cmd_profile,
            "premium": cmd_premium, "invite": cmd_invite, "blocklist": cmd_blocklist,
            "media": cmd_media, "block": cmd_block, "share": cmd_share,
            "daily": cmd_daily, "streak": cmd_daily, "report": cmd_report,
            "icebreaker": icebreak, "ice": icebreak,
            "rules": lambda x: send(x, RULES),
            "del": lambda x: cmd_del(x, msg.get("reply_to_message", {}).get("message_id")),
        }
        if cmd == "start": cmd_start(uid, args[0] if args else None); return
        if cmd == "filter": ask_filter(uid); return
        if cmd in simple: simple[cmd](uid); return
        send(uid, "🤔 Unknown command.\nTry ➡️ Next, 👤 /profile, ⭐ /premium."); return

    # ---- profile text-entry flow ----
    st = u(uid)["state_data"]
    if st and st.startswith("set:"):
        f = st[4:]
        if f == "nick":  db.execute("UPDATE users SET nickname=? WHERE id=?", (text[:20], uid))
        elif f == "age":
            try: db.execute("UPDATE users SET age=? WHERE id=?", (int(text), uid))
            except Exception: send(uid, "Please send a number."); return
        elif f == "country":
            c = " ".join(text.split())[:40]
            if len(c) < 2 or not any(ch.isalpha() for ch in c):
                send(uid, "⚠️ Please send a valid <b>country</b> name (e.g. India)."); return
            db.execute("UPDATE users SET country=? WHERE id=?", (c, uid))
        elif f == "about": db.execute("UPDATE users SET about=? WHERE id=?", (text[:120], uid))
        db.execute("UPDATE users SET state_data=NULL WHERE id=?", (uid,)); db.commit()
        send(uid, "✅ Profile updated."); cmd_profile(uid); return

    # ---- normal chat message ----
    if get_partner(uid): relay(uid, msg)
    elif db.execute("SELECT 1 FROM queue WHERE user_id=?", (uid,)).fetchone():
        send(uid, "🔎 <b>Still searching…</b>\nYou'll be connected the moment someone's available.", MAIN_KB)
    else: send(uid, "You're not in a chat. Tap ➡️ Next to find a partner.", MAIN_KB)

def handle_cb(cb):
    uid = cb["from"]["id"]; data = cb.get("data", ""); mid = cb["message"]["message_id"]
    answer_cb(cb["id"]); touch(uid)
    ru = u(uid)
    if ru and ru["banned"] and uid != ADMIN:
        send(uid, "🚫 <b>You are banned from this bot.</b>"); return
    if not bot_enabled() and uid != ADMIN:
        send(uid, "🛠 <b>Quick maintenance.</b> Please try again shortly. 🥀"); return

    # ---- onboarding gender buttons (never blocks other features) ----
    ru = ru or {}
    if data.startswith("regg:"):
        if uid != ADMIN and not ru.get("registered") and (ru.get("state_data") or "") == "reg:gender":
            reg_gender(uid, data.split(":", 1)[1], mid)
        return
    if uid != ADMIN and not ru.get("registered") and (ru.get("state_data") or "").startswith("reg:"):
        db.execute("UPDATE users SET state_data=NULL WHERE id=?", (uid,)); db.commit()

    refill(uid); check_daily(uid)

    # ---- report / ban callbacks ----
    if data.startswith("rrep:"):
        try:
            _, t, reason = data.split(":", 2)
            do_report(uid, int(t), reason)
        except Exception: traceback.print_exc()
        return
    if data == "reports:open":
        if uid == ADMIN: cmd_reports(uid, mid)
        return
    if data.startswith("rban:"):
        if uid != ADMIN: return
        try: target = int(data.split(":", 1)[1])
        except Exception: return
        if do_ban(uid, target, "Reported by users"):
            db.execute("UPDATE reports SET status='banned' WHERE target=? AND status='open'", (target,)); db.commit()
            cmd_reports(uid, mid)
        return
    if data.startswith("rdismiss:"):
        if uid != ADMIN: return
        try: rid = int(data.split(":", 1)[1])
        except Exception: return
        db.execute("UPDATE reports SET status='dismissed' WHERE id=?", (rid,)); db.commit()
        cmd_reports(uid, mid); return
    if data.startswith("rep:"):
        try: report_ask(uid, int(data.split(":", 1)[1]))
        except Exception: pass
        return

    # ---- reconnect callbacks ----
    if data.startswith("rcok:"):
        try: rc_accept(uid, int(data.split(":", 1)[1]), mid)
        except Exception: traceback.print_exc()
        return
    if data.startswith("rcno:"):
        try: rc_decline(uid, int(data.split(":", 1)[1]), mid)
        except Exception: pass
        return
    if data.startswith("rc:"):
        try: rc_ask(uid, int(data.split(":", 1)[1]))
        except Exception: pass
        return

    # ---- icebreaker / tags / coins ----
    if data == "ice:next":
        icebreak(uid); return
    if data.startswith("tag:"):
        try: toggle_tag(uid, int(data.split(":", 1)[1]))
        except Exception: pass
        edit(uid, mid, TAGS_TEXT, tags_kb(uid)); return
    if data == "coins:redeem":
        redeem_coins(uid); return
    if data in ("coins:none", "noop"):
        return

    # ---- admin approve/reject reward premium requests (invite / streak / coins) ----
    if data.startswith("preqok:") or data.startswith("preqno:"):
        if uid != ADMIN:
            answer_cb(cb["id"], "Admin only"); return
        try: rid = int(data.split(":", 1)[1])
        except Exception: return
        r = db.execute("SELECT * FROM prem_requests WHERE id=?", (rid,)).fetchone()
        if not r or r["status"] != "pending":
            answer_cb(cb["id"], "Already handled / expired")
            cmd_premreqs(uid, mid); return
        target = r["user_id"]
        if data.startswith("preqok:"):
            db.execute("UPDATE prem_requests SET status='approved' WHERE id=?", (rid,)); db.commit()
            when = add_premium_days(target, r["days"])
            send(uid, f"✅ Approved: <b>{r['days']} day(s)</b> Premium for <code>{target}</code> (until {when}).")
        else:
            db.execute("UPDATE prem_requests SET status='rejected' WHERE id=?", (rid,)); db.commit()
            if r["kind"] == "coins":
                db.execute("UPDATE users SET coins=COALESCE(coins,0)+10 WHERE id=?", (target,)); db.commit()
                send(target, "❌ Your Premium request was declined by admin — your 🪙 10 coins were refunded.")
            else:
                send(target, "❌ Your Premium request was declined by admin.")
            send(uid, f"❌ Rejected request #{rid} from <code>{target}</code> ({REQ_KINDS.get(r['kind'], r['kind'])}).")
        cmd_premreqs(uid, mid)   # refresh inbox / card
        return

    # ---- admin approve/reject ----
    if data.startswith("approve:") or data.startswith("reject:"):
        if uid != ADMIN:
            answer_cb(cb["id"], "Admin only"); return
        target = int(data.split(":", 1)[1])
        if data.startswith("approve"):
            pay = db.execute("SELECT * FROM payments WHERE user_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
                             (target,)).fetchone()
            days = (pay["days"] if pay and pay["days"] else CFG["premium_days"])
            db.execute("UPDATE payments SET status='approved' WHERE user_id=? AND status='pending'", (target,)); db.commit()
            grant_premium(target, days, by=ADMIN)
        else:
            db.execute("UPDATE payments SET status='rejected' WHERE user_id=? AND status='pending'", (target,)); db.commit()
            send(target, "❌ Your payment could not be verified. Please contact support.")
        cmd_pending(uid, mid)   # refresh the inbox
        return

    # ---- announcement preview actions (admin only) ----
    if data.startswith(("annsend:", "anncancel:", "anntest:", "annall:", "cpall:", "cpcancel:", "cptest:")):
        if uid != ADMIN: return
        kind, tok = data.split(":", 1)
        if kind in ("cpall", "cpcancel", "cptest"):
            key = f"cp_{tok}"; val = get_meta(key)
            if kind == "cptest":
                if not val:
                    answer_cb(cb["id"], "Expired"); return
                cid, cmid = val.rsplit(":", 1)
                api("copyMessage", chat_id=ADMIN, from_chat_id=int(cid), message_id=int(cmid))
                answer_cb(cb["id"], "Sent to you only (test)"); return
            db.execute("DELETE FROM meta WHERE key=?", (key,)); db.commit()
            if not val or not announce_enabled():
                answer_cb(cb["id"], "Expired / announcements OFF"); return
            cid, cmid = val.rsplit(":", 1)
            if kind == "cpcancel":
                edit(uid, mid, "📢 Channel post <b>cancelled</b> — nothing was sent."); return
            n = broadcast_copy(int(cid), int(cmid))
            edit(uid, mid, f"📣 <b>Channel post</b> — sending to <b>{n}</b> users…"); return
        key = f"annpend_{tok}"
        txt = get_meta(key)
        if kind == "anntest":
            if not txt:
                answer_cb(cb["id"], "Expired"); return
            send(ADMIN, txt); answer_cb(cb["id"], "Sent to you only (test)"); return
        db.execute("DELETE FROM meta WHERE key=?", (key,)); db.commit()
        if kind == "anncancel":
            edit(uid, mid, "📣 Announcement <b>cancelled</b> — nothing was sent."); return
        if not txt:
            edit(uid, mid, "⌛ This preview has expired — run /announce again."); return
        if not announce_enabled():
            edit(uid, mid, "📴 Announcements are <b>OFF</b> — nothing sent."); return
        n = broadcast_text(txt)
        if get_meta("channel_id"):
            announce(txt)
        edit(uid, mid, f"📣 Sending to <b>{n}</b> users…")
        return

    # ---- admin control panel callbacks ----
    if data in ("adminpanel", "adminpanel:refresh"):
        if uid != ADMIN: return
        cmd_adminpanel(uid, mid); return
    if data == "bottoggle":
        if uid != ADMIN: return
        set_meta("bot_enabled", "0" if bot_enabled() else "1")
        cmd_adminpanel(uid, mid); return
    if data == "adtoggle":
        if uid != ADMIN: return
        set_meta("announce_enabled", "0" if announce_enabled() else "1")
        cmd_adminpanel(uid, mid); return
    if data == "spamtoggle":
        if uid != ADMIN: return
        set_meta("spam_filter", "0" if get_meta("spam_filter", "1") != "0" else "1")
        cmd_adminpanel(uid, mid); return
    if data == "admin:grant":
        if uid != ADMIN: return
        admin_grant_info(uid, mid); return
    if data == "admin:broadcast":
        if uid != ADMIN: return
        admin_broadcast_info(uid, mid); return
    if data == "admin:channel":
        if uid != ADMIN: return
        cmd_channel(uid, mid); return
    if data == "admin:icons":
        if uid != ADMIN: return
        cmd_icons(uid, mid); return
    if data == "freeloaders:open":
        if uid != ADMIN: return
        cmd_freeloaders(uid, mid); return
    if data == "bans:open":
        if uid != ADMIN: return
        cmd_bans(uid, mid); return
    if data.startswith("unban:"):
        if uid != ADMIN: return
        try: t = int(data.split(":", 1)[1])
        except Exception: return
        if t and t != ADMIN:
            db.execute("UPDATE users SET banned=0 WHERE id=?", (t,)); db.commit()
            send(t, "✅ Your access has been restored. Welcome back!")
        cmd_bans(uid, mid); return
    if data == "stopall:ask":
        if uid != ADMIN: return
        stop_all_ask(uid, mid); return
    if data == "stopall:yes":
        if uid != ADMIN: return
        do_stop_all(uid, mid); return
    if data.startswith("who:"):
        if uid != ADMIN: return
        arg = data.split(":", 1)[1]
        cmd_who(uid, ([] if arg == "list" else [arg]), mid); return

    # ---- menu navigation ----
    if data == "stats:refresh": cmd_stats(uid, mid); return
    if data in ("pending:open", "pending:refresh"): cmd_pending(uid, mid); return
    if data == "premreqs:open": cmd_premreqs(uid, mid); return
    if data == "revokefree:yes":
        do_revoke_free(uid, mid); return

    # ---- premium subscribers panel ----
    if data.startswith("plist:"):
        try: p = int(data.split(":", 1)[1])
        except Exception: p = 0
        cmd_premiums(uid, mid, p); return
    if data.startswith("pv:"):
        try: premium_view(uid, int(data.split(":", 1)[1]), mid)
        except Exception: pass
        return
    if data.startswith("rvok:"):
        try:
            _, t, rs = data.split(":", 2)
            do_revoke_premium(uid, int(t), rs, mid)
        except Exception: pass
        return
    if data.startswith("rv:"):
        try: premium_revoke_ask(uid, int(data.split(":", 1)[1]), mid)
        except Exception: pass
        return
    if data == "menu:home": show_home(uid, mid); return
    if data == "menu:rules": edit(uid, mid, RULES, back_kb()); return
    if data == "menu:how": edit(uid, mid, HOW, back_kb()); return
    if data == "menu:profile":
        t, k = profile_text_kb(uid); edit(uid, mid, t, k); return
    if data == "menu:premium":
        t, k = premium_text_kb(uid); edit(uid, mid, t, k); return
    if data == "premium_menu":
        t, k = premium_text_kb(uid); edit(uid, mid, t, k); return
    if data == "pay_india":
        t, k = premium_india_text_kb(); edit(uid, mid, t, k); return
    if data == "pay_foreign":
        t, k = premium_foreign_text_kb(); edit(uid, mid, t, k); return
    if data == "menu:invite":
        t, k = invite_text_kb(uid); edit(uid, mid, t, k); return
    if data == "menu:media":
        cur = set((u(uid)["media"] or "").split(","))
        rows = [[{"text": ("✅ " if m in cur else "⬜ ") + m, "callback_data": f"media:{m}"}] for m in MEDIA_TYPES]
        rows.append([{"text": "⬅️ Back", "callback_data": "menu:home"}])
        edit(uid, mid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows)); return
    if data == "menu:filter":
        if not is_premium(uid):
            edit(uid, mid, "🎯 Gender filter is a ⭐ <b>Premium</b> feature.",
                 cb_kb([[{"text": "⭐ Get Premium", "callback_data": "menu:premium"}],
                        [{"text": "⬅️ Back", "callback_data": "menu:home"}]])); return
        ask_filter(uid, mid); return
    if data == "menu:find":
        api("deleteMessage", chat_id=uid, message_id=mid); cmd_next(uid); return

    # ---- filter shortcuts ----
    if data == "gf": find_with(uid, "f"); return
    if data == "gb": find_with(uid, "m"); return
    if data.startswith("pref:"):
        p = data.split(":", 1)[1]
        set_meta(f"pref_{uid}", p)
        label = {"any": "🎲 Anyone", "f": "❤️ Girl", "m": "😏 Boy"}.get(p, p)
        edit(uid, mid, f"🎯 Filter set: <b>{label}</b>.\n<i>Looking for someone…</i>", back_kb())
        try_match()          # if already queued, try to connect immediately
        return

    # ---- media toggles ----
    if data.startswith("media:"):
        m = data.split(":", 1)[1]
        if m == "done": api("deleteMessage", chat_id=uid, message_id=mid); return
        toggle_media(uid, m)
        cur = set((u(uid)["media"] or "").split(","))
        rows = [[{"text": ("✅ " if x in cur else "⬜ ") + x, "callback_data": f"media:{x}"}] for x in MEDIA_TYPES]
        rows.append([{"text": "⬅️ Back", "callback_data": "menu:home"}])
        edit(uid, mid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows)); return

    # ---- premium payment ----
    if data == "prem:qr": send_qr(uid); return
    if data in PREMIUM_UPI_PLANS:
        send_upi_plan(uid, data, mid); return
    if data in PREMIUM_STARS_PLANS:
        send_stars_invoice(uid, data); return
    if data.startswith("prem:paid:"):
        claim_upi_payment(uid, data.split(":", 2)[2]); return
    if data == "prem:paid":                            # legacy old-menu claim
        if db.execute("SELECT 1 FROM payments WHERE user_id=? AND status='pending'", (uid,)).fetchone():
            send(uid, "⏳ <b>Payment already pending</b>\n\nYour previous payment is waiting for admin approval."); return
        db.execute("INSERT INTO payments(user_id,method,amount,status,ts,days,currency) VALUES(?,?,?,?,?,?,?)",
                   (uid, "upi", CFG["premium_price"], "pending", int(time.time()), CFG["premium_days"], "INR")); db.commit()
        send(uid, "✅ <b>Thanks!</b>\nSend the UPI reference / UTR number (or a screenshot) to confirm.")
        if ADMIN:
            send(ADMIN, f"💰 <b>Payment claimed</b>\n\n"
                        f"👤 {html.escape(display(uid))}\n🆔 <code>{uid}</code>\n"
                        f"💵 ₹{CFG['premium_price']} · 📅 {CFG['premium_days']} days\n\nApprove to activate:",
                 cb_kb([[{"text": "✅ Approve Premium", "callback_data": f"approve:{uid}"}],
                        [{"text": "❌ Reject", "callback_data": f"reject:{uid}"}]]))
        return

    # ---- profile edits ----
    if data.startswith("prof:"):
        f = data.split(":", 1)[1]
        if f == "gender":
            send(uid, "Pick your gender:", cb_kb([[{"text": "♂ Male", "callback_data": "gset:m"},
                                                   {"text": "♀ Female", "callback_data": "gset:f"},
                                                   {"text": "⚧ Other", "callback_data": "gset:o"}]]))
        elif f == "tags":
            edit(uid, mid, TAGS_TEXT, tags_kb(uid)); return
        else:
            db.execute("UPDATE users SET state_data=? WHERE id=?", (f"set:{f}", uid)); db.commit()
            send(uid, PROFILE_PROMPT[f])
        return
    if data.startswith("gset:"):
        db.execute("UPDATE users SET gender=? WHERE id=?", (data.split(":")[1], uid)); db.commit()
        send(uid, "✅ Gender saved."); cmd_profile(uid); return
    if data.startswith("unblock:"):
        b = int(data.split(":")[1]); db.execute("DELETE FROM blocks WHERE owner=? AND blocked=?", (uid, b)); db.commit()
        cmd_blocklist(uid); return

# ---------------------------------------------------------------- loop
SETTINGS_VER = "6"

def apply_settings():
    """Apply bot profile/commands in the background; never blocks polling.
    Each item is versioned separately so unchanged settings are never re-sent
    (re-sending setMyName etc. repeatedly triggers Telegram 429 rate limits)."""
    def item(key, fn):
        if get_meta(f"set_{key}") == SETTINGS_VER: return True
        ok = bool(fn())
        if ok: set_meta(f"set_{key}", SETTINGS_VER)
        log(f"settings: {key} {'ok' if ok else 'FAILED (will retry next start)'}")
        return ok
    try:
        item("name", lambda: api("setMyName", name="Find Someone Special — Random Chat"))
        item("desc", lambda: api("setMyDescription",
            description="✨ Real people. Random chats. Zero names.\n\n"
                        "Find Someone Special connects you 1-on-1 with a random stranger in seconds — completely anonymous.\n\n"
                        "💬 What you can do\n"
                        "• /start — jump into a random chat\n"
                        "• ❤️ Find Girl · 😏 Find Boy — choose who you meet (Premium)\n"
                        "• /profile — level up your matches\n"
                        "• /invite — 5 friends = 7 days Premium (admin approval)\n\n"
                        "🔒 No names · no usernames · no photos · no history\n"
                        "🛡 You stay anonymous unless you tap /link\n\n"
                        "👉 Tap Start and say hi to someone new."))
        item("short", lambda: api("setMyShortDescription",
            short_description="anonymous random chat ✨ real people, zero names — find a girl ❤️ or a boy 😏 tap start 💬"))
        item("cmds", lambda: api("setMyCommands", commands=[
            {"command": "next", "description": "🔍 Find a new partner"},
            {"command": "stop", "description": "🛑 End the current chat"},
            {"command": "link", "description": "🔗 Share your Telegram profile"},
            {"command": "rules", "description": "📜 Read the chat rules"},
            {"command": "media", "description": "🎛 Choose which media you receive"},
            {"command": "profile", "description": "👤 View or edit your profile"},
            {"command": "premium", "description": "⭐ Premium — gender filter & unlimited searches"},
            {"command": "invite", "description": "🎁 Invite 5 friends → 7 days Premium (approval)"},
            {"command": "daily", "description": "🔥 Daily reward — streak, coins & Premium"},
            {"command": "report", "description": "🚩 Report a user"},
            {"command": "share", "description": "📤 Share the bot with friends"},
            {"command": "blocklist", "description": "🚫 See all blocked users"},
            {"command": "del", "description": "🗑 Delete your own message for both sides"},
        ]))
        item("menu", lambda: api("setChatMenuButton", menu_button={"type": "commands"}))
        log("settings: done")
    except Exception:
        traceback.print_exc()

def main():
    log("startup: token", "ok" if TOKEN not in ("", "PUT_BOT_TOKEN_HERE") else "MISSING")
    if TOKEN in ("", "PUT_BOT_TOKEN_HERE"):
        log("!! set your token in", CONFIG_PATH); return
    log("startup: getMe ...")
    me = None
    for attempt in range(1, 6):
        me = api("getMe")
        if me: break
        log(f"startup: getMe failed (attempt {attempt}/5), retrying in 5s")
        time.sleep(5)
    if not me:
        log("!! invalid token / no internet — exiting"); return
    log("startup: getMe ok as", me.get("username"))
    set_meta("bot_username", me.get("username", ""))
    log("startup: settings ...")
    threading.Thread(target=apply_settings, daemon=True).start()
    try: purge_stale()
    except Exception: traceback.print_exc()
    log(f"startup: tg-roulette running as @{me.get('username')}  (admin_id={ADMIN}) — polling now")
    offset = 0
    run_min = int(os.environ.get("RUN_MINUTES", "0") or 0)
    deadline = (time.time() + run_min * 60) if run_min else None
    while True:
        if deadline and time.time() > deadline:
            print("run window reached — exiting for handoff"); db.commit(); return
        try:
            upd = api("getUpdates", offset=offset, timeout=5)
            if upd:
                for x in upd:
                    offset = x["update_id"] + 1
                    try:
                        if "message" in x: handle(x["message"])
                        elif "channel_post" in x: handle_channel_post(x["channel_post"])
                        elif "callback_query" in x: handle_cb(x["callback_query"])
                        elif "pre_checkout_query" in x: handle_pre_checkout(x["pre_checkout_query"])
                    except Exception:
                        traceback.print_exc()
            try_match()      # runs every poll tick so matching + stale purge fire without new messages
        except KeyboardInterrupt:
            print("bye"); return
        except Exception:
            traceback.print_exc(); time.sleep(2)

if __name__ == "__main__":
    main()

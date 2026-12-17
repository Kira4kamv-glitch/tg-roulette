#!/usr/bin/env python3
"""
tg-roulette — anonymous random-chat Telegram bot.

Commands: /next /stop /link /rules /media /profile /premium /invite /blocklist /del
Extras: /filter (premium), /block, admin /grant /whoami
Design:
  - anonymous relay; partner identity never shown unless someone uses /link
  - premium = real gender filter + unlimited searches + all media + priority
  - new-user placement boost: boys-then-a-girl schedule for fresh users
  - premium payment via owner's UPI QR; admin approves with /grant <id> <days>

Config: ~/.config/tg-roulette/config.json
Run:    python3 bot.py
"""
import json, os, sqlite3, time, html, traceback, threading, random
import requests

CONFIG_PATH = os.path.expanduser("~/.config/tg-roulette/config.json")
DB_PATH     = os.path.expanduser("~/.config/tg-roulette/bot.db")

DEFAULT_CFG = {
    "token": "PUT_BOT_TOKEN_HERE", "admin_id": 0,
    "upi_qr": "", "upi_id": "",
    "free_searches_per_day": 20, "invite_reward": 5,
    "premium_price": 99, "premium_days": 30,
}

def load_config():
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        json.dump(DEFAULT_CFG, open(CONFIG_PATH, "w"), indent=2)
    cfg = json.load(open(CONFIG_PATH))
    for k, v in DEFAULT_CFG.items():
        cfg.setdefault(k, v)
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
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
""")
db.commit()

# ---------------------------------------------------------------- api
def api(method, **params):
    for _ in range(3):
        try:
            r = requests.post(f"{API}/{method}", json=params, timeout=45)
            j = r.json()
            if j.get("ok"):
                return j["result"]
            if j.get("error_code") == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 3)); continue
            return None
        except Exception:
            time.sleep(1.5)
    return None

def send(chat, text, kb=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
    if kb: p["reply_markup"] = kb
    return api("sendMessage", **p)

def edit(chat, mid, text, kb=None):
    p = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML"}
    if kb: p["reply_markup"] = kb
    return api("editMessageText", **p)

def answer_cb(cid, text=""):
    return api("answerCallbackQuery", callback_query_id=cid, text=text)

# ---------------------------------------------------------------- helpers
MEDIA_TYPES = ["text","photo","video","voice","audio","sticker","animation","document","video_note"]
MSG_KIND = {k: k for k in MEDIA_TYPES}

def u(uid):
    r = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None

def ensure_user(tg):
    uid = tg["id"]
    if not u(uid):
        db.execute("INSERT INTO users(id,created) VALUES(?,?)", (uid, int(time.time()))); db.commit()
        refill(uid)
    return u(uid)

def refill(uid):
    now = int(time.time())
    r = u(uid)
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

def get_partner(uid):
    r = db.execute("SELECT b AS p FROM pairs WHERE a=?", (uid,)).fetchone()
    if r: return r["p"]
    r = db.execute("SELECT a AS p FROM pairs WHERE b=?", (uid,)).fetchone()
    return r["p"] if r else None

def end_pair(uid):
    p = get_partner(uid)
    db.execute("DELETE FROM pairs WHERE a=? OR b=?", (uid, uid))
    db.execute("DELETE FROM queue WHERE user_id IN (?,?)", (uid, p if p else uid))
    db.execute("UPDATE users SET state='idle' WHERE id IN (?,?)", (uid, p if p else uid)); db.commit()
    return p

# ---------------------------------------------------------------- boost (placement)
BOOST_SCHEDULE = [5, 9]   # first girl after 5 boys, next after 9 more, then every 10

def boys_before_girl(r):
    n = r["n_girls"]
    if n < len(BOOST_SCHEDULE): return BOOST_SCHEDULE[n]
    return 10

def wants_girl(uid):
    r = u(uid)
    if not r or is_premium(uid): return False
    return r["since_girl"] >= boys_before_girl(r)

def compatible(a, b):
    if db.execute("SELECT 1 FROM blocks WHERE owner=? AND blocked=?", (a, b)).fetchone(): return False
    if db.execute("SELECT 1 FROM blocks WHERE owner=? AND blocked=?", (b, a)).fetchone(): return False
    def ok(pref_uid, other):
        if not is_premium(pref_uid): return True          # free = always random
        pref = get_pref(pref_uid)
        return pref == "any" or pref == u(other)["gender"]
    return ok(a, b) and ok(b, a)

def try_match():
    q = [r["user_id"] for r in db.execute("SELECT user_id FROM queue ORDER BY joined").fetchall()]
    if len(q) < 2: return
    used = set()
    # pass 1: satisfy placement boost (a waiting boy gets a girl)
    for a in q:
        if a in used or not u(a) or not wants_girl(a): continue
        for b in q:
            if b == a or b in used or not u(b): continue
            if u(b)["gender"] == "f" and compatible(a, b):
                pair(a, b); used.add(a); used.add(b); break
    # pass 2: greedy normal
    for i, a in enumerate(q):
        if a in used or not u(a): continue
        for b in q[i+1:]:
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
    msg = ("🎉 <b>Connected!</b>\n\nYou're chatting with a stranger now. Say hi 👋\n\n"
           "/next new partner · /stop end · /link share profile · /del (reply) delete for both")
    send(a, msg, MAIN_KB); send(b, msg, MAIN_KB)

# ---------------------------------------------------------------- keyboards
MAIN_KB = {"keyboard": [[{"text": "/next"}], [{"text": "/stop"}, {"text": "/link"}],
                        [{"text": "/profile"}, {"text": "/media"}],
                        [{"text": "/premium"}, {"text": "/invite"}]], "resize_keyboard": True}
def cb_kb(rows): return {"inline_keyboard": rows}

# ---------------------------------------------------------------- content
RULES = ("<b>📜 Chat Rules</b>\n\n"
         "1. Be respectful — no harassment, hate or threats.\n"
         "2. No illegal content, minors, or non-consensual material.\n"
         "3. No spam, ads or scams.\n"
         "4. Your identity stays private unless you use /link.\n"
         "5. Block/report anyone who breaks the rules.\n\n"
         "Breaking these = ban.")

HOW = ("<b>❓ How it works</b>\n\n"
       "1️⃣ Tap <b>🔍 Find a stranger</b>\n"
       "2️⃣ The bot pairs you with a random person\n"
       "3️⃣ Chat freely. Messages & photos are relayed to your partner\n\n"
       "<b>Controls</b>\n"
       "• /next — leave and find a new partner\n"
       "• /stop — end the chat\n"
       "• /link — share <i>your</i> profile (opt-in)\n"
       "• /del — reply to your message to delete it for both\n\n"
       "<b>🛡 Privacy</b>\n"
       "Nobody sees your name, username or photo. You're just a stranger.\n"
       "Your Telegram identity is NEVER shared unless you tap /link.")

# ---------------------------------------------------------------- menu
def home_text(uid):
    return ("👋 <b>Welcome to Random Stranger Chat!</b>\n\n"
            "Talk 1-on-1 with random strangers — <b>100% anonymous</b>.\n"
            "No names. No @usernames. No history. Just real conversations.\n\n"
            "<b>How it works</b>\n"
            "1️⃣ Tap <b>🔍 Find a stranger</b>\n"
            "2️⃣ We pair you with someone random\n"
            "3️⃣ Chat freely — /next for a new partner, /stop to end\n\n"
            "🛡 Your identity stays private. Use /link only if you want to share.")

def back_kb():
    return cb_kb([[{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])

def home_kb():
    return cb_kb([
        [{"text": "🔍 Find a stranger", "callback_data": "menu:find"}],
        [{"text": "📜 Rules", "callback_data": "menu:rules"},
         {"text": "❓ How it works", "callback_data": "menu:how"}],
        [{"text": "👤 Profile", "callback_data": "menu:profile"},
         {"text": "🎛 Media", "callback_data": "menu:media"}],
        [{"text": "⭐ Premium", "callback_data": "menu:premium"},
         {"text": "🎁 Invite friends", "callback_data": "menu:invite"}],
        [{"text": "🚀 Start chatting", "callback_data": "menu:find"}],
    ])

def profile_text_kb(uid):
    r = u(uid)
    prem = "⭐ Premium" if is_premium(uid) else "Free"
    txt = (f"<b>👤 Your anonymous profile</b>\n\n"
           f"Nickname: {html.escape(r['nickname'] or 'Stranger')}\n"
           f"Age: {r['age'] or '—'}\nGender: {r['gender'] or '—'}\n"
           f"About: {html.escape(r['about'] or '—')}\nStatus: {prem}")
    kb = cb_kb([[{"text": "✏️ Nickname", "callback_data": "prof:nick"},
                 {"text": "🎂 Age", "callback_data": "prof:age"}],
                [{"text": "⚧ Gender", "callback_data": "prof:gender"},
                 {"text": "📝 About", "callback_data": "prof:about"}],
                [{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])
    return txt, kb

def premium_text_kb(uid):
    if is_premium(uid):
        t = time.strftime('%Y-%m-%d', time.localtime(u(uid)['premium_until']))
        return (f"⭐ <b>You're Premium</b> until {t}.\n\nUse /filter to choose the gender of your next partner.",
                cb_kb([[{"text": "🎯 Set filter", "callback_data": "menu:filter"}],
                       [{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]]))
    txt = (f"<b>⭐ PREMIUM</b>\n\n"
           f"• 🎯 Choose the <b>gender</b> of your next partner\n"
           f"• ♾ Unlimited searches\n• 📷 All media types\n• ⚡ Priority matching\n\n"
           f"Price: ₹{CFG['premium_price']} / {CFG['premium_days']} days\n\n"
           f"Pay via UPI, then tap <b>I've paid</b>.")
    kb = cb_kb([[{"text": "💳 Show UPI QR", "callback_data": "prem:qr"}],
                [{"text": "✅ I've paid", "callback_data": "prem:paid"}],
                [{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])
    return txt, kb

def invite_text_kb(uid):
    r = u(uid)
    txt = (f"<b>🎁 Invite friends & earn searches</b>\n\n"
           f"Each friend who joins = +{CFG['invite_reward']} searches.\n"
           f"You've invited <b>{r['invites']}</b> so far.\n\nYour link:\n"
           f"<code>https://t.me/{get_meta('bot_username','')}?start=ref_{uid}</code>")
    return txt, cb_kb([[{"text": "⬅️ Back to menu", "callback_data": "menu:home"}]])

def show_home(uid, mid=None):
    txt, kb = home_text(uid), home_kb()
    if mid: return edit(uid, mid, txt, kb)
    return send(uid, txt, kb)

# ---------------------------------------------------------------- command handlers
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
    send(uid, "👇 You can use the buttons below anytime.", MAIN_KB)
    show_home(uid)

def cmd_next(uid):
    ensure_user({"id": uid}); refill(uid)
    if not is_premium(uid) and u(uid)["searches"] <= 0:
        send(uid, "🚫 Out of searches today.\n\n⭐ /premium = unlimited · 🎁 /invite friends to earn more"); return
    p = end_pair(uid)
    if p: send(p, "⚠️ Your partner left. Tap /next for a new one.", MAIN_KB)
    if not is_premium(uid):
        db.execute("UPDATE users SET searches=searches-1 WHERE id=?", (uid,)); db.commit()
    db.execute("INSERT OR REPLACE INTO queue(user_id,joined) VALUES(?,?)", (uid, int(time.time())))
    db.execute("UPDATE users SET state='queued' WHERE id=?", (uid,)); db.commit()
    send(uid, "🔎 Searching for a stranger…")
    try_match()

def cmd_stop(uid):
    p = end_pair(uid)
    send(uid, "🛑 Chat ended. Tap /next when you want a new partner.", MAIN_KB)
    if p: send(p, "⚠️ Your partner ended the chat. Tap /next.", MAIN_KB)

def cmd_link(uid):
    p = get_partner(uid)
    if not p: send(uid, "You're not in a chat right now."); return
    send(p, f'🔗 Your partner shared their identity: <a href="tg://user?id={uid}">open profile</a>')
    send(uid, "🔗 You shared your profile with your partner.")

def cmd_media(uid):
    cur = set((u(uid)["media"] or "").split(","))
    rows = [[{"text": ("✅ " if m in cur else "⬜ ") + m, "callback_data": f"media:{m}"}] for m in MEDIA_TYPES]
    rows.append([{"text": "Done", "callback_data": "media:done"}])
    send(uid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows))

def toggle_media(uid, m):
    cur = set((u(uid)["media"] or "").split(","))
    cur.discard(m) if m in cur else cur.add(m)
    db.execute("UPDATE users SET media=? WHERE id=?", (",".join(sorted(cur)), uid)); db.commit()

def cmd_profile(uid):
    r = u(uid)
    prem = "⭐ Premium" if is_premium(uid) else "Free"
    send(uid, f"<b>👤 Your anonymous profile</b>\n\n"
              f"Nickname: {html.escape(r['nickname'] or 'Stranger')}\n"
              f"Age: {r['age'] or '—'}\nGender: {r['gender'] or '—'}\n"
              f"About: {html.escape(r['about'] or '—')}\nStatus: {prem}",
         cb_kb([[{"text": "✏️ Nickname", "callback_data": "prof:nick"},
                 {"text": "🎂 Age", "callback_data": "prof:age"}],
                [{"text": "⚧ Gender", "callback_data": "prof:gender"},
                 {"text": "📝 About", "callback_data": "prof:about"}]]))

PROFILE_PROMPT = {"nick": "Send your nickname (max 20 chars).",
                  "age": "Send your age (a number).",
                  "about": "Send a short 'about' (max 120 chars)."}

def cmd_premium(uid):
    if is_premium(uid):
        send(uid, f"⭐ You're Premium until {time.strftime('%Y-%m-%d', time.localtime(u(uid)['premium_until']))}. Enjoy!")
        return
    send(uid, f"<b>⭐ PREMIUM</b>\n\n"
              f"• 🎯 Choose the <b>gender</b> of your next partner (/filter)\n"
              f"• ♾ Unlimited searches\n• 📷 All media types\n• ⚡ Priority matching\n\n"
              f"Price: ₹{CFG['premium_price']} / {CFG['premium_days']} days\n\n"
              f"Pay via UPI, then tap <b>I've paid</b>.",
         cb_kb([[{"text": "💳 Show UPI QR", "callback_data": "prem:qr"}],
                [{"text": "✅ I've paid", "callback_data": "prem:paid"}]]))

def send_qr(uid):
    qr = CFG.get("upi_qr")
    send(uid, f"💳 <b>Pay ₹{CFG['premium_price']} via UPI</b>\nUPI ID: <code>{CFG.get('upi_id','')}</code>")
    if qr and os.path.exists(qr):
        api("sendPhoto", chat_id=uid, photo=open(qr, "rb"),
            caption=f"Scan to pay ₹{CFG['premium_price']}")
    elif qr:
        api("sendPhoto", chat_id=uid, photo=qr, caption=f"₹{CFG['premium_price']}")
    else:
        send(uid, "(owner: set upi_qr / upi_id in config)")
    send(uid, "After paying, tap <b>I've paid</b> and send the UPI reference/UTR.",
         cb_kb([[{"text": "✅ I've paid", "callback_data": "prem:paid"}]]))

def cmd_invite(uid):
    r = u(uid)
    send(uid, f"<b>🎁 Invite friends</b>\n\n"
              f"Each friend who joins = +{CFG['invite_reward']} searches.\n"
              f"You've invited <b>{r['invites']}</b>.\n\n"
              f"Your link:\n<code>https://t.me/{get_meta('bot_username','')}?start=ref_{uid}</code>")

def cmd_blocklist(uid):
    rows = db.execute("SELECT blocked FROM blocks WHERE owner=?", (uid,)).fetchall()
    if not rows: send(uid, "🚫 Your blocklist is empty."); return
    kb = [[{"text": f"Unblock {display(r['blocked'])}", "callback_data": f"unblock:{r['blocked']}"}] for r in rows]
    send(uid, "<b>🚫 Blocked users</b>", cb_kb(kb))

def cmd_block(uid):
    p = get_partner(uid)
    if not p: send(uid, "You're not in a chat."); return
    db.execute("INSERT OR IGNORE INTO blocks(owner,blocked,ts) VALUES(?,?,?)", (uid, p, int(time.time()))); db.commit()
    end_pair(uid)
    send(uid, "🚫 Blocked and left the chat.")
    send(p, "⚠️ Your partner left. Tap /next.", MAIN_KB)

def cmd_del(uid, reply_to=None):
    if not reply_to:
        send(uid, "↩️ Reply to one of your messages with /del to delete it for both sides."); return
    r = db.execute("SELECT * FROM msgmap WHERE owner=? AND mid=?", (uid, reply_to)).fetchone()
    if r:
        api("deleteMessage", chat_id=r["partner"], message_id=r["pmsg"])
        db.execute("DELETE FROM msgmap WHERE mid=?", (reply_to,)); db.commit()
    api("deleteMessage", chat_id=uid, message_id=reply_to)
    send(uid, "🗑 Deleted for both sides.")

def _deliver(p, uid, msg_id, delay):
    """show 'typing…' in the partner's chat, then relay."""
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
    # natural 'typing…' delay: longer for longer texts
    txt = msg.get("text") or msg.get("caption") or ""
    delay = min(2.6, 0.5 + len(txt) * 0.025) if txt else 0.7
    delay = delay * random.uniform(0.8, 1.25)
    threading.Thread(target=_deliver, args=(p, uid, msg["message_id"], delay), daemon=True).start()

# ---------------------------------------------------------------- dispatch
def handle(msg):
    uid = msg["from"]["id"]; text = msg.get("text", "")
    ensure_user(msg["from"])
    if text.startswith("/"):
        cmd = text.split()[0].lower().lstrip("/").split("@")[0]
        arg = text[len(text.split()[0]):].strip()
        handlers = {
            "next": lambda: cmd_next(uid), "stop": lambda: cmd_stop(uid),
            "link": lambda: cmd_link(uid), "rules": lambda: send(uid, RULES),
            "media": lambda: cmd_media(uid), "profile": lambda: cmd_profile(uid),
            "premium": lambda: cmd_premium(uid), "invite": lambda: cmd_invite(uid),
            "blocklist": lambda: cmd_blocklist(uid), "block": lambda: cmd_block(uid),
            "del": lambda: cmd_del(uid, msg.get("reply_to_message", {}).get("message_id")),
        }
        if cmd == "start": cmd_start(uid, arg or None); return
        if cmd in handlers: handlers[cmd](); return
        if cmd == "filter":
            if not is_premium(uid):
                send(uid, "🎯 Gender filter is a ⭐ /premium feature."); return
            send(uid, "🎯 <b>Who do you want to meet?</b>",
                 cb_kb([[{"text": "Any", "callback_data": "pref:any"}],
                        [{"text": "♀ Female", "callback_data": "pref:f"},
                         {"text": "♂ Male", "callback_data": "pref:m"}]])); return
        if uid == ADMIN:
            if cmd == "grant" and arg:
                parts = arg.split()
                try:
                    t = int(parts[0]); days = int(parts[1]) if len(parts) > 1 else CFG["premium_days"]
                except Exception:
                    send(ADMIN, "usage: /grant <user_id> [days]"); return
                db.execute("UPDATE users SET premium_until=? WHERE id=?",
                           (int(time.time()) + days * 86400, t)); db.commit()
                send(ADMIN, f"✅ granted {days}d to {t}"); send(t, "⭐ Premium activated! Enjoy."); return
            if cmd == "whoami": send(ADMIN, f"admin id = {ADMIN}"); return
        send(uid, "Unknown command. Try /next, /profile, /premium."); return
    # profile text entry flow
    st = u(uid)["state_data"]
    if st and st.startswith("set:"):
        f = st[4:]
        if f == "nick":  db.execute("UPDATE users SET nickname=? WHERE id=?", (text.strip()[:20], uid))
        elif f == "age":
            try: db.execute("UPDATE users SET age=? WHERE id=?", (int(text.strip()), uid))
            except Exception: send(uid, "Send a number."); return
        elif f == "about": db.execute("UPDATE users SET about=? WHERE id=?", (text.strip()[:120], uid))
        db.execute("UPDATE users SET state_data=NULL WHERE id=?", (uid,)); db.commit()
        send(uid, "✅ Profile updated."); cmd_profile(uid); return
    # normal chat message
    if get_partner(uid): relay(uid, msg)
    else: send(uid, "You're not in a chat. Tap /next to find a partner.", MAIN_KB)

def handle_cb(cb):
    uid = cb["from"]["id"]; data = cb.get("data", "")
    mid = cb["message"]["message_id"]
    answer_cb(cb["id"])
    # ---- menu navigation ----
    if data == "menu:home": show_home(uid, mid); return
    if data == "menu:rules": edit(uid, mid, RULES, back_kb()); return
    if data == "menu:how": edit(uid, mid, HOW, back_kb()); return
    if data == "menu:profile":
        t, k = profile_text_kb(uid); edit(uid, mid, t, k); return
    if data == "menu:premium":
        t, k = premium_text_kb(uid); edit(uid, mid, t, k); return
    if data == "menu:invite":
        t, k = invite_text_kb(uid); edit(uid, mid, t, k); return
    if data == "menu:media":
        cur = set((u(uid)["media"] or "").split(","))
        rows = [[{"text": ("✅ " if m in cur else "⬜ ") + m, "callback_data": f"media:{m}"}] for m in MEDIA_TYPES]
        rows.append([{"text": "⬅️ Back", "callback_data": "menu:home"}])
        edit(uid, mid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows)); return
    if data == "menu:filter":
        if not is_premium(uid):
            edit(uid, mid, "🎯 Gender filter is a ⭐ Premium feature.",
                 cb_kb([[{"text": "⭐ Get Premium", "callback_data": "menu:premium"}],
                        [{"text": "⬅️ Back", "callback_data": "menu:home"}]])); return
        edit(uid, mid, "🎯 <b>Who do you want to meet?</b>",
             cb_kb([[{"text": "Any", "callback_data": "pref:any"}],
                    [{"text": "♀ Female", "callback_data": "pref:f"}, {"text": "♂ Male", "callback_data": "pref:m"}],
                    [{"text": "⬅️ Back", "callback_data": "menu:home"}]])); return
    if data == "menu:find":
        api("deleteMessage", chat_id=uid, message_id=mid); cmd_next(uid); return
    # ---- toggles / actions ----
    if data.startswith("media:"):
        m = data.split(":", 1)[1]
        if m == "done": api("deleteMessage", chat_id=uid, message_id=mid); return
        toggle_media(uid, m)
        cur = set((u(uid)["media"] or "").split(","))
        rows = [[{"text": ("✅ " if x in cur else "⬜ ") + x, "callback_data": f"media:{x}"}] for x in MEDIA_TYPES]
        rows.append([{"text": "⬅️ Back", "callback_data": "menu:home"}])
        edit(uid, mid, "🎛 <b>Media you receive</b>\nTap to toggle:", cb_kb(rows))
    elif data.startswith("pref:"):
        set_meta(f"pref_{uid}", data.split(":", 1)[1])
        edit(uid, mid, "🎯 Preference saved. Tap /next to search.", back_kb())
    elif data == "prem:qr": send_qr(uid)
    elif data == "prem:paid":
        db.execute("INSERT INTO payments(user_id,method,amount,status,ts) VALUES(?,?,?,?,?)",
                   (uid, "upi", CFG["premium_price"], "pending", int(time.time()))); db.commit()
        send(uid, "Send the UPI reference/UTR now (or a screenshot).")
        if ADMIN: send(ADMIN, f"💰 {display(uid)} (id {uid}) says they paid — approve: /grant {uid}")
    elif data.startswith("prof:"):
        f = data.split(":", 1)[1]
        if f == "gender":
            send(uid, "Pick your gender:", cb_kb([[{"text": "♀ Female", "callback_data": "gset:f"},
                                                   {"text": "♂ Male", "callback_data": "gset:m"},
                                                   {"text": "Other", "callback_data": "gset:o"}]]))
        else:
            db.execute("UPDATE users SET state_data=? WHERE id=?", (f"set:{f}", uid)); db.commit()
            send(uid, PROFILE_PROMPT[f])
    elif data.startswith("gset:"):
        db.execute("UPDATE users SET gender=? WHERE id=?", (data.split(":")[1], uid)); db.commit()
        send(uid, "✅ Gender saved."); cmd_profile(uid)
    elif data.startswith("unblock:"):
        b = int(data.split(":")[1]); db.execute("DELETE FROM blocks WHERE owner=? AND blocked=?", (uid, b)); db.commit()
        cmd_blocklist(uid)

# ---------------------------------------------------------------- loop
def main():
    if TOKEN in ("", "PUT_BOT_TOKEN_HERE"):
        print("!! set your token in", CONFIG_PATH); return
    me = api("getMe")
    if not me: print("!! invalid token / no internet"); return
    set_meta("bot_username", me.get("username", ""))
    # --- bot identity: shown in the bot's profile before /start ---
    api("setMyDescription",
        description="👋 Chat 1-on-1 with random strangers — completely anonymous.\n"
                    "No names, no @usernames, no history. Tap START and find someone new to talk to!\n\n"
                    "• /next — find a new partner\n• /stop — end the chat\n• /premium — gender filter & more")
    api("setMyShortDescription",
        short_description="Anonymous random stranger chat — talk to someone new, 1-on-1.")
    api("setMyCommands", commands=[
        {"command": "next",      "description": "🔍 Find a new partner"},
        {"command": "stop",      "description": "🛑 End the current chat"},
        {"command": "link",      "description": "🔗 Share your Telegram profile"},
        {"command": "rules",     "description": "📜 Read the chat rules"},
        {"command": "media",     "description": "🎛 Choose which media you receive"},
        {"command": "profile",   "description": "👤 View or edit your profile"},
        {"command": "premium",   "description": "⭐ Get PREMIUM access"},
        {"command": "invite",    "description": "🎁 Invite friends and earn searches"},
        {"command": "blocklist", "description": "🚫 See all blocked users"},
        {"command": "del",       "description": "🗑 Delete your own message for both sides"},
    ])
    api("setChatMenuButton", menu_button={"type": "commands"})
    print(f"tg-roulette running as @{me.get('username')}  (admin_id={ADMIN})")
    offset = 0
    run_min = int(os.environ.get("RUN_MINUTES", "0") or 0)
    deadline = (time.time() + run_min * 60) if run_min else None
    while True:
        if deadline and time.time() > deadline:
            print("run window reached — exiting for handoff"); db.commit(); return
        try:
            upd = api("getUpdates", offset=offset, timeout=30)
            if upd:
                for x in upd:
                    offset = x["update_id"] + 1
                    try:
                        if "message" in x: handle(x["message"])
                        elif "callback_query" in x: handle_cb(x["callback_query"])
                    except Exception:
                        traceback.print_exc()
                try_match()
        except KeyboardInterrupt:
            print("bye"); return
        except Exception:
            traceback.print_exc(); time.sleep(2)

if __name__ == "__main__":
    main()

"""Subscribers, preferences, admin and commands for the e-paper bot.

The subscriber file is encrypted with PROBE_KEY because this repository is
public. Safety rule: if the existing file is encrypted and we cannot decrypt
it (missing/wrong key, corrupt), load() marks the db _load_failed and
save() REFUSES to overwrite it. A workflow missing PROBE_KEY can therefore
never wipe the subscriber store again.

User record extras beyond the original schema:
  prefs   list of paper ids the user wants (absent = default legacy set)
  blocked True when banned by an admin (no delivery, no pull)
  last_pull  epoch of last /get or /epaper build (rate limit)

ctx contract (supplied by epaper.tick):
  papers        [{id, label}, ...] every available paper
  default_prefs [paper ids] for users who never chose
  admin_ids     set of chat-id strings allowed to manage users
  status        status text for /status
  epaper_now    fn(cid, paper_ids, date_str_or_None) build+send PDF
"""
import base64
import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
USERS = os.path.join(HERE, "epaper_users.enc.json")
API = "https://api.telegram.org/bot"
PULL_COOLDOWN = int(os.environ.get("EPAPER_PULL_COOLDOWN", "600"))

HELP = (
    "/epaper - today's PDF (your chosen papers)\n"
    "/get - pull a specific paper (today or a date)\n"
    "/papers - choose which newspapers you get\n"
    "/subscribe - daily 6:00 AM Dhaka\n"
    "/unsubscribe - stop the daily PDF\n"
    "/status - what was sent last\n"
    "/id - your ID; in a group (admin): group + topic ID\n"
    "/stats - usage counters\n"
    "/help - this list"
)
ADMIN_HELP = (
    "\n\nAdmin:\n"
    "/users - list users (tap to ban/unban)\n"
    "/ban <chat_id> - ban a chat\n"
    "/unban <chat_id> - unban a chat\n"
    "/user <chat_id> - one user's details"
)


def api(token, method, timeout=40, **params):
    data = urllib.parse.urlencode(
        {k: v for k, v in params.items() if v is not None}
    ).encode()
    req = urllib.request.Request(
        f"{API}{token}/{method}", data=data, headers={"User-Agent": "sys-probe"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    if not d.get("ok"):
        raise IOError(str(d.get("description"))[:120])
    return d.get("result")


def _key():
    k = os.environ.get("PROBE_KEY", "").strip()
    return hashlib.sha256(k.encode()).digest() if k else None


def _empty(failed=False):
    db = {"offset": 0, "users": {}, "totals": {}}
    if failed:
        db["_load_failed"] = True
    return db


def load():
    try:
        raw = json.load(open(USERS, encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except Exception as e:
        print("users file unreadable, refusing to overwrite:", str(e)[:90])
        return _empty(failed=True)
    if raw.get("plain"):
        db = raw.get("db") or {}
    else:
        key = _key()
        if not key:
            print("users file is encrypted but PROBE_KEY is missing; "
                  "store is read-only this run")
            return _empty(failed=True)
        try:
            from Crypto.Cipher import AES

            cip = AES.new(key, AES.MODE_GCM, nonce=base64.b64decode(raw["n"]))
            db = json.loads(
                cip.decrypt_and_verify(
                    base64.b64decode(raw["c"]), base64.b64decode(raw["t"])
                )
            )
        except Exception as e:
            print("users decrypt failed, refusing to overwrite:", str(e)[:90])
            return _empty(failed=True)
    db.setdefault("offset", 0)
    db.setdefault("users", {})
    db.setdefault("totals", {})
    return db


def save(db):
    """Persist db. Returns False (and writes nothing) when that would
    destroy an encrypted store we failed to decrypt."""
    if db.get("_load_failed"):
        print("save refused: subscriber store was not decrypted this run")
        return False
    clean = {k: v for k, v in db.items() if not k.startswith("_load")}
    key = _key()
    if key:
        from Crypto.Cipher import AES

        nonce = os.urandom(12)
        cip = AES.new(key, AES.MODE_GCM, nonce=nonce)
        c, t = cip.encrypt_and_digest(json.dumps(clean, ensure_ascii=False).encode())
        out = {
            "v": 1,
            "n": base64.b64encode(nonce).decode(),
            "c": base64.b64encode(c).decode(),
            "t": base64.b64encode(t).decode(),
        }
    else:
        # No key: only write plaintext if no encrypted file exists.
        try:
            existing = json.load(open(USERS, encoding="utf-8"))
            if not existing.get("plain"):
                print("save refused: encrypted store exists but PROBE_KEY missing")
                return False
        except FileNotFoundError:
            pass
        except Exception:
            print("save refused: existing store unreadable")
            return False
        out = {"v": 1, "plain": True, "db": clean}
    tmp = USERS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.replace(tmp, USERS)
    return True


def bump(db, key, n=1):
    t = db.setdefault("totals", {})
    t[key] = int(t.get(key) or 0) + n


def subscribers(db):
    return [
        cid
        for cid, u in (db.get("users") or {}).items()
        if u.get("sub", True) and not u.get("blocked")
    ]


def is_admin(cid, ctx):
    return str(cid) in {str(x) for x in (ctx.get("admin_ids") or set()) if x}


def user_prefs(u, ctx):
    """Chosen paper ids, filtered to papers that still exist.
    Absent/empty choice = the legacy default set (06:00 unchanged)."""
    valid = [p["id"] for p in ctx.get("papers") or []]
    prefs = [p for p in (u.get("prefs") or []) if p in valid]
    if prefs:
        return prefs
    return [p for p in (ctx.get("default_prefs") or valid) if p in valid] or valid


def register(db, msg):
    chat = msg.get("chat") or {}
    cid = str(chat.get("id") or "")
    if not cid:
        return None, cid
    frm = msg.get("from") or {}
    users = db.setdefault("users", {})
    u = users.get(cid)
    if u is None:
        u = {"joined": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "sub": True, "cmds": {}, "seen": 0}
        users[cid] = u
        bump(db, "users")
    u["id"] = cid
    u["type"] = chat.get("type") or "private"
    for k, src in (("username", "username"), ("first_name", "first_name"),
                   ("last_name", "last_name")):
        if frm.get(src):
            u[k] = frm[src]
    u["lang"] = frm.get("language_code") or u.get("lang") or ""
    u["last_seen"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    u["seen"] = int(u.get("seen") or 0) + 1
    return u, cid


def _send(token, cid, text, send=None, markup=None):
    params = {}
    if markup is not None:
        params["reply_markup"] = json.dumps(markup)
    (send or api)(token, "sendMessage", chat_id=cid, text=text[:3800],
                  disable_web_page_preview="true", **params)


def _papers_keyboard(u, ctx):
    chosen = set(user_prefs(u, ctx))
    rows = []
    for p in ctx.get("papers") or []:
        mark = "✅" if p["id"] in chosen else "⬜"
        rows.append([{"text": f"{mark} {p['label']}",
                      "callback_data": f"pref:{p['id']}"}])
    rows.append([{"text": "✔ Done", "callback_data": "pref:done"}])
    return {"inline_keyboard": rows}


def _get_keyboard(ctx):
    rows = [[{"text": p["label"], "callback_data": f"get:{p['id']}"}]
            for p in ctx.get("papers") or []]
    rows.append([{"text": "🗞 All my papers", "callback_data": "get:mine"}])
    return {"inline_keyboard": rows}


def _parse_date(s):
    """DD/MM/YYYY or YYYY-MM-DD -> DD/MM/YYYY, else None."""
    s = (s or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        d, mo, y = (int(x) for x in m.groups())
    else:
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
        if not m:
            return None
        y, mo, d = (int(x) for x in m.groups())
    if not (1 <= d <= 31 and 1 <= mo <= 12 and 2020 <= y <= 2100):
        return None
    return f"{d:02d}/{mo:02d}/{y}"


def _pull(db, token, u, cid, ctx, send, paper_ids, date_str):
    now = int(time.time())
    if not is_admin(cid, ctx) and now - int(u.get("last_pull") or 0) < PULL_COOLDOWN:
        wait = PULL_COOLDOWN - (now - int(u.get("last_pull") or 0))
        _send(token, cid,
              f"One build at a time — try again in {wait // 60 + 1} min. "
              "The 6:00 AM delivery is unaffected.", send)
        return
    u["last_pull"] = now
    bump(db, "epaper")
    labels = {p["id"]: p["label"] for p in ctx.get("papers") or []}
    names = ", ".join(labels.get(p, p) for p in paper_ids)
    _send(token, cid,
          f"Building {names} ({date_str or 'today'}), give it a minute...", send)
    if ctx.get("epaper_now"):
        ctx["epaper_now"](cid, paper_ids, date_str)


def _user_line(cid, u, ctx):
    name = ("@" + u["username"]) if u.get("username") else (
        " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "?")
    state = "BANNED" if u.get("blocked") else ("sub" if u.get("sub", True) else "unsub")
    return f"{cid} {name} [{state}] papers:{len(user_prefs(u, ctx))}"


DETAILS = {
    "epaper": "/epaper\nBuild today's PDF from your chosen papers. One build per 10 min.",
    "get": "/get <paper> [DD/MM/YYYY]\nOne paper only. Example: /get tbs 15/12/2026",
    "papers": "/papers\nTap a paper to add or remove it. Applies from the next PDF.",
    "subscribe": "/subscribe\nReceive the PDF daily at 06:00 Dhaka.",
    "unsubscribe": "/unsubscribe\nStop the daily PDF.",
    "status": "/status\nWhen the last PDF went out, and available papers.",
    "stats": "/stats\nUsage counters.",
    "menu": "/menu\nButtons for everything.",
    "users": "/users (admin, private chat)\nTap a member to subscribe, ban, remove, send today's PDF or set papers.",
}


def _menu(admin):
    b = lambda t, d: {"text": t, "callback_data": d}
    rows = [[b("📰 Today's PDF", "do:/epaper"), b("📄 One paper", "do:/get")],
            [b("☑️ My papers", "do:/papers"), b("📊 Status", "do:/status")],
            [b("🔔 Subscribe", "do:/subscribe"), b("🔕 Stop", "do:/unsubscribe")],
            [b("❓ Help", "do:/help")]]
    if admin:
        rows.append([b("👥 Members", "do:/users")])
    return {"inline_keyboard": rows}


def _members(users, ctx, page=0):
    ids = list(users)
    rows = [[{"text": _user_line(i, users[i], ctx)[:60], "callback_data": f"m:{i}:show"}]
            for i in ids[page * 8:page * 8 + 8]]
    nav = []
    if page:
        nav.append({"text": "‹ Prev", "callback_data": f"mp:{page - 1}"})
    if (page + 1) * 8 < len(ids):
        nav.append({"text": "Next ›", "callback_data": f"mp:{page + 1}"})
    return {"inline_keyboard": rows + ([nav] if nav else [])}


def _member(target, u, ctx):
    b = lambda t, a: {"text": t, "callback_data": f"m:{target}:{a}"}
    chosen = set(user_prefs(u, ctx))
    rows = [[b("Stop daily" if u.get("sub", True) else "Start daily", "sub"),
             b("Unban" if u.get("blocked") else "Ban", "ban")],
            [b("Send today's PDF", "send"), b("Remove", "del")]]
    rows += [[b(("✅ " if p["id"] in chosen else "⬜ ") + p["label"], "p." + p["id"])]
             for p in ctx.get("papers") or []]
    rows.append([{"text": "‹ Members", "callback_data": "mp:0"}])
    return {"inline_keyboard": rows}


def handle(db, token, msg, ctx, send=None):
    u, cid = register(db, msg)
    if not u:
        return
    bump(db, "messages")
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]
    u.setdefault("cmds", {})
    u["cmds"][cmd] = int(u["cmds"].get(cmd) or 0) + 1
    bump(db, "commands")
    # Admin = the person typing, so it also works inside the group.
    sender = str((msg.get("from") or {}).get("id") or cid)
    admin = is_admin(sender, ctx)
    private = (msg.get("chat") or {}).get("type", "private") == "private"

    if (not private and not admin and cmd in
            ("/start", "/stop", "/subscribe", "/unsubscribe", "/papers", "/menu")):
        _send(token, cid, "Only the admin can change group settings.", send)
        return
    if cmd in ("/admin", "/users", "/ban", "/unban", "/user") and not private:
        _send(token, cid, "Member control works in a private chat with me.", send)
        return

    if u.get("blocked") and not admin:
        _send(token, cid, "This chat is blocked from the e-paper bot.", send)
        return

    if cmd == "/menu":
        _send(token, cid, "What do you need?", send, markup=_menu(admin and private))
    elif cmd in ("/id", "/chatid"):
        chat = msg.get("chat") or {}
        if private:
            _send(token, cid, f"Your ID: {sender}\nChat ID: {cid}", send)
        elif admin:
            thread = msg.get("message_thread_id")
            _send(token, cid,
                  f"Group chat ID: {cid}\n"
                  f"Type: {chat.get('type','?')}"
                  + (f"\nTitle: {chat['title']}" if chat.get("title") else "")
                  + (f"\nTopic ID: {thread}" if thread else "\nTopic ID: none (not in a topic)")
                  + f"\nYour ID: {sender}", send)
        else:
            _send(token, cid, "Only the admin can ask /id in a group.", send)
    elif cmd == "/help":
        key = args[0].lstrip("/").lower() if args else ""
        _send(token, cid, DETAILS.get(key) or HELP + (ADMIN_HELP if admin and private else "")
              + "\n\nDetails: /help get", send)
    elif cmd == "/start":
        u["sub"] = True
        bump(db, "starts")
        _send(token, cid,
              "Subscribed. Today's paper lands at 6:00 AM Dhaka.\n"
              "Use /papers to choose newspapers, /get to pull one now.\n\n"
              + HELP, send, markup=_menu(admin and private))
    elif cmd in ("/stop", "/unsubscribe"):
        u["sub"] = False
        bump(db, "stops")
        _send(token, cid, "Unsubscribed. /subscribe any time.", send)
    elif cmd == "/subscribe":
        u["sub"] = True
        _send(token, cid, "Subscribed for 6:00 AM Dhaka. /papers to choose papers.", send)
    elif cmd == "/papers":
        _send(token, cid,
              "Tap to toggle. Saved until you change it; "
              "applies from the next 6:00 AM delivery.",
              send, markup=_papers_keyboard(u, ctx))
    elif cmd == "/epaper":
        u["sub"] = True
        _pull(db, token, u, cid, ctx, send, user_prefs(u, ctx), None)
    elif cmd == "/get":
        if not args:
            _send(token, cid, "Which paper? (today's edition)\n"
                  "For a date: /get <paper> DD/MM/YYYY",
                  send, markup=_get_keyboard(ctx))
        else:
            want = args[0].lower()
            match = [p for p in ctx.get("papers") or []
                     if p["id"] == want or p["label"].lower().startswith(want)]
            date_str = _parse_date(args[1]) if len(args) > 1 else None
            if len(args) > 1 and not date_str:
                _send(token, cid, "Date must be DD/MM/YYYY, e.g. /get tbs 15/12/2026", send)
            elif not match:
                ids = ", ".join(p["id"] for p in ctx.get("papers") or [])
                _send(token, cid, f"Unknown paper. Available: {ids}", send)
            else:
                _pull(db, token, u, cid, ctx, send, [match[0]["id"]], date_str)
    elif cmd == "/status":
        _send(token, cid, ctx.get("status") or "no status", send)
    elif cmd == "/stats":
        t = db.get("totals") or {}
        lines = [
            f"subscribers: {len(subscribers(db))} of {len(db.get('users') or {})} known",
            f"starts {t.get('starts', 0)} / stops {t.get('stops', 0)}",
            f"commands {t.get('commands', 0)} / messages {t.get('messages', 0)}",
            f"pdf requests {t.get('epaper', 0)}",
        ]
        last = t.get("last_broadcast") or {}
        if last:
            lines.append(
                f"last broadcast {last.get('date')}: "
                f"{last.get('sent', 0)} ok, {last.get('failed', 0)} failed")
        _send(token, cid, "\n".join(lines), send)
    elif cmd in ("/admin", "/users", "/ban", "/unban", "/user"):
        if not admin:
            _send(token, cid, "Admin only.", send)
            return
        users = db.get("users") or {}
        if cmd == "/admin":
            _send(token, cid, "Admin panel." + ADMIN_HELP, send)
        elif cmd == "/users":
            if not users:
                _send(token, cid, "No users yet.", send)
                return
            _send(token, cid, f"{len(users)} member chat(s). Tap one:", send,
                  markup=_members(users, ctx))
        elif cmd in ("/ban", "/unban"):
            target = args[0] if args else ""
            if target not in users:
                _send(token, cid, f"Unknown chat id {target!r}. /users to list.", send)
            elif is_admin(target, ctx):
                _send(token, cid, "Cannot ban an admin.", send)
            else:
                users[target]["blocked"] = cmd == "/ban"
                if cmd == "/ban":
                    users[target]["sub"] = False
                bump(db, "bans" if cmd == "/ban" else "unbans")
                _send(token, cid,
                      f"{'Banned' if cmd == '/ban' else 'Unbanned'} {target}.", send)
        else:  # /user
            target = args[0] if args else cid
            uu = users.get(target)
            if not uu:
                _send(token, cid, f"Unknown chat id {target!r}.", send)
            else:
                labels = {p["id"]: p["label"] for p in ctx.get("papers") or []}
                _send(token, cid,
                      _user_line(target, uu, ctx)
                      + f"\njoined {uu.get('joined', '?')} seen {uu.get('seen', 0)}"
                      + f"\npapers: {', '.join(labels.get(p, p) for p in user_prefs(uu, ctx))}"
                      + f"\nlast_sent {uu.get('last_sent', '-')} "
                        f"last_fail {uu.get('last_fail', '-')} fails {uu.get('fails', 0)}",
                      send)
    else:
        _send(token, cid, HELP + (ADMIN_HELP if admin else ""), send)


def handle_callback(db, token, cb, ctx, send=None):
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    cid = str(chat.get("id") or (cb.get("from") or {}).get("id") or "")
    if not cid:
        return
    # register with the tapper's identity, not the bot's message author
    fake = {"chat": chat, "from": cb.get("from") or {}}
    u, _ = register(db, fake)
    data = cb.get("data") or ""
    admin = is_admin(cid, ctx)

    def answer(text=""):
        try:
            (send or api)(token, "answerCallbackQuery",
                          callback_query_id=cb.get("id"), text=text[:190])
        except Exception:
            pass

    if u.get("blocked") and not admin:
        answer("Blocked.")
        return
    bump(db, "callbacks")

    sender = str((cb.get("from") or {}).get("id") or cid)
    admin = is_admin(sender, ctx)
    private = chat.get("type", "private") == "private"
    if not private and not admin and data.startswith(("pref:", "do:/papers", "do:/subscribe", "do:/unsubscribe")):
        answer("Admin only in the group.")
        return

    if data.startswith("do:"):
        answer()
        handle(db, token, {"chat": chat, "from": cb.get("from"), "text": data[3:]}, ctx, send)
    elif data.startswith(("m:", "mp:")):
        if not (admin and private):
            answer("Admin only.")
            return
        users = db.get("users") or {}
        if data.startswith("mp:"):
            answer()
            _send(token, cid, "Members:", send, markup=_members(users, ctx, int(data[3:])))
            return
        _, target, act = data.split(":", 2)
        t = users.get(target)
        if t is None:
            answer("Not found.")
            return
        if act == "sub":
            t["sub"] = not t.get("sub", True)
        elif act in ("ban", "del") and is_admin(target, ctx):
            answer("Cannot do that to an admin.")
            return
        elif act == "ban":
            t["blocked"] = not t.get("blocked")
        elif act == "del":
            del users[target]
            answer("Removed.")
            return
        elif act == "send":
            answer("Building...")
            ctx["epaper_now"](target, user_prefs(t, ctx), None)
        elif act.startswith("p."):
            chosen = set(user_prefs(t, ctx)) ^ {act[2:]}
            t["prefs"] = [p["id"] for p in ctx.get("papers") or [] if p["id"] in chosen]
        answer("Done.")
        _send(token, cid, _user_line(target, t, ctx), send, markup=_member(target, t, ctx))
    elif data.startswith("pref:"):
        pid = data[5:]
        if pid == "done":
            labels = {p["id"]: p["label"] for p in ctx.get("papers") or []}
            names = ", ".join(labels.get(p, p) for p in user_prefs(u, ctx))
            answer("Saved.")
            _send(token, cid, f"Saved. You will get: {names}", send)
            return
        chosen = set(user_prefs(u, ctx))
        if pid in chosen:
            if len(chosen) == 1:
                answer("Keep at least one paper.")
                return
            chosen.discard(pid)
        else:
            chosen.add(pid)
        order = [p["id"] for p in ctx.get("papers") or []]
        u["prefs"] = [p for p in order if p in chosen]
        answer("Saved.")
        try:
            (send or api)(token, "editMessageReplyMarkup", chat_id=cid,
                          message_id=msg.get("message_id"),
                          reply_markup=json.dumps(_papers_keyboard(u, ctx)))
        except Exception:
            _send(token, cid, "Tap to toggle:", send,
                  markup=_papers_keyboard(u, ctx))
    elif data.startswith("get:"):
        pid = data[4:]
        answer("Building…")
        if pid == "mine":
            _pull(db, token, u, cid, ctx, send, user_prefs(u, ctx), None)
        else:
            _pull(db, token, u, cid, ctx, send, [pid], None)
    elif data.startswith(("ban:", "unban:")):
        if not admin:
            answer("Admin only.")
            return
        act, target = data.split(":", 1)
        users = db.get("users") or {}
        if target not in users or is_admin(target, ctx):
            answer("Cannot do that.")
            return
        users[target]["blocked"] = act == "ban"
        if act == "ban":
            users[target]["sub"] = False
        bump(db, "bans" if act == "ban" else "unbans")
        answer(f"{'Banned' if act == 'ban' else 'Unbanned'} {target}.")
        _send(token, cid,
              f"{'🚫 Banned' if act == 'ban' else '✅ Unbanned'} "
              f"{_user_line(target, users[target], ctx)}", send)
    else:
        answer()


def poll(token, db, ctx):
    """Drain getUpdates (messages + button taps), keep offset in db."""
    if not token:
        return 0
    n = 0
    for _ in range(4):  # drain bursts, bounded
        try:
            ups = api(token, "getUpdates",
                      offset=int(db.get("offset") or 0), limit=50, timeout=25)
        except Exception as e:
            print("poll failed:", str(e)[:80])
            return n
        if not ups:
            break
        for upd in ups:
            db["offset"] = int(upd.get("update_id") or 0) + 1
            try:
                if upd.get("callback_query"):
                    handle_callback(db, token, upd["callback_query"], ctx)
                    n += 1
                elif upd.get("message") or upd.get("channel_post"):
                    handle(db, token, upd.get("message") or upd["channel_post"], ctx)
                    n += 1
                # edited_message deliberately ignored: edits must not
                # re-trigger commands/builds.
            except Exception as e:
                print("command failed:", str(e)[:90])
        if len(ups) < 50:
            break
    return n


COMMANDS = [
    {"command": "menu", "description": "Buttons for everything"},
    {"command": "epaper", "description": "Today's PDF (your chosen papers)"},
    {"command": "get", "description": "Pull a specific paper"},
    {"command": "papers", "description": "Choose which newspapers you get"},
    {"command": "subscribe", "description": "Daily 6:00 AM Dhaka"},
    {"command": "unsubscribe", "description": "Stop the daily PDF"},
    {"command": "status", "description": "Last send and waitlist"},
    {"command": "id", "description": "Your ID / group + topic ID"},
    {"command": "stats", "description": "Usage counters"},
    {"command": "help", "description": "Command list"},
]


def publish_commands(token):
    if not token:
        return
    try:
        api(token, "setMyCommands", commands=json.dumps(COMMANDS))
    except Exception as e:
        print("setMyCommands failed:", str(e)[:80])

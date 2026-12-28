"""Private first-touch counts for optional named channel invitation links."""
import hashlib
import hmac
import json
import secrets
import time

SITES = ("YouTube", "Instagram", "TikTok", "ВК")


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ml_invites(
            channel INTEGER, site TEXT, url TEXT UNIQUE, PRIMARY KEY(channel,site));
        CREATE TABLE IF NOT EXISTS ml_invite_key(id INTEGER PRIMARY KEY, secret BLOB);
        CREATE TABLE IF NOT EXISTS ml_first_join(
            channel INTEGER, visitor BLOB, site TEXT, stamp INTEGER,
            PRIMARY KEY(channel,visitor));
        CREATE INDEX IF NOT EXISTS ml_join_site ON ml_first_join(channel,site,stamp);
    """)
    with db:
        db.execute("INSERT OR IGNORE INTO ml_invite_key VALUES(1,?)",(secrets.token_bytes(32),))


def member(obj):
    return obj.get("status") in ("member","creator","administrator") or (
        obj.get("status")=="restricted" and obj.get("is_member") is True)


def joined(db, event):
    old, new = event.get("old_chat_member",{}), event.get("new_chat_member",{})
    user = new.get("user",{})
    if not user.get("id") or user.get("is_bot") or member(old) or not member(new):
        return
    chat = event.get("chat", {}).get("id")
    url = (event.get("invite_link") or {}).get("invite_link")
    found = db.execute("SELECT site FROM ml_invites WHERE channel=? AND url=?", (chat,url)).fetchone()
    if found:
        key = db.execute("SELECT secret FROM ml_invite_key WHERE id=1").fetchone()[0]
        visitor = hmac.digest(key, f"{chat}:{user['id']}".encode(), hashlib.sha256)
        db.execute("INSERT OR IGNORE INTO ml_first_join VALUES(?,?,?,?)",
                   (chat,visitor,found[0],event["date"]))


def report(db, api, channel):
    chat = api("getChat", json=dict(chat_id=channel))
    if chat.get("type") != "channel":
        return "Проверь канал в настройках."
    cid = chat["id"]
    me = api("getMe",json={})
    role = api("getChatMember",json=dict(chat_id=cid,user_id=me["id"]))
    if not role.get("can_invite_users"):
        return "Для ссылок дай боту право приглашать пользователей в канал и повтори /traffic."
    lines = ["Вступления по ссылкам · 7 дней / всего"]
    for site in SITES:
        row = db.execute("SELECT url FROM ml_invites WHERE channel=? AND site=?", (cid,site)).fetchone()
        if row:
            url = row[0]
        else:
            link = api("createChatInviteLink",json=dict(chat_id=cid,name=f"MLBB · {site}"))
            url = link["invite_link"]
            with db:
                db.execute("INSERT INTO ml_invites VALUES(?,?,?)",(cid,site,url))
        n,w = db.execute("SELECT count(*),total(stamp>=?) FROM ml_first_join WHERE channel=? AND site=?",
                         (time.time()-7*86400,cid,site)).fetchone()
        lines.append(f"{site} · {int(w)} / {n}\n{url}")
    lines.append("Размести каждую ссылку в профиле соответствующей площадки. "
                 "Считаю первое замеченное вступление по этим ссылкам. Переходы без подписки и входы по обычному адресу сюда не попадают.")
    return "\n\n".join(lines)


def handle(db, api, update, owner, config):
    if "chat_member" in update:
        with db:
            joined(db,update["chat_member"])
            db.execute("UPDATE cursor_state SET offset=?", (update["update_id"]+1,))
        return True
    m = update.get("message", {})
    if not (owner>0 and m.get("chat",{}).get("type")=="private" and
            owner==m.get("chat",{}).get("id")==m.get("from",{}).get("id")
            and m.get("text","").strip()=="/traffic"):
        return False
    with db:
        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"]+1,))
    try:
        text = report(db,api,json.loads(config.read_text())["channel"])
    except (OSError,ValueError,RuntimeError,KeyError):
        text = "Не удалось получить все ссылки. Проверь права бота в канале и повтори /traffic."
    api("sendMessage",json=dict(chat_id=owner,text=text,link_preview_options=dict(is_disabled=True)))
    return True

import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Optional

import aiohttp
from aiohttp import web
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters
from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession
from telethon.tl.functions.contacts import ImportContactsRequest, BlockRequest, UnblockRequest
from telethon.tl.functions.account import UpdateProfileRequest, UpdateUsernameRequest, GetAuthorizationsRequest
from telethon.tl.functions.messages import UpdatePinnedMessageRequest
from telethon.tl.types import InputPhoneContact

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID", "6939310373"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
TG_API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
TG_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
TG_SESSION = os.getenv("TELEGRAM_SESSION", "")
PORT = int(os.getenv("PORT", "3000"))
DB_PATH = os.getenv("ASSISTANT_DB", "assistant.sqlite3")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("telegram-assistant")
account: Optional[TelegramClient] = None
pending = None
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS scheduled (
 id INTEGER PRIMARY KEY AUTOINCREMENT, peer TEXT NOT NULL, message TEXT NOT NULL,
 send_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS auto_replies (
 id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT NOT NULL, reply TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1
);
""")
db.commit()

INSTRUCTIONS = """You are the intent parser for the owner's personal Telegram assistant.
Return exactly one JSON object. Never invent IDs, names, phone numbers, dates or message text.
Actions:
chat, send, send_media, list_chats, list_private, list_groups, list_channels,
list_contacts, recent_chats, history, search, profile, save_contact, edit, delete,
forward, archive, unarchive, mark_unread, join, leave, schedule, list_scheduled,
cancel_scheduled, add_auto_reply, list_auto_replies, delete_auto_reply, enable_auto_reply, disable_auto_reply, edit_auto_reply,
set_profile, set_username, block_user, unblock_user, pin_message, unpin_message, list_sessions, clarify.
Fields may include: action,target,text,query,source,message_hint,question,reply,
phone,first_name,last_name,schedule_at,scheduled_id,keyword,rule_id,about,username.
schedule_at must be an ISO-8601 date/time with timezone. If user gives an ambiguous
time or person, ask a question. For send_media, identify recipient and caption.
Do not treat a phone number as a message. Do not claim an action succeeded.
For casual conversation use chat. Return JSON only."""


async def groq_intent(user_text):
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured. Add GROQ_API_KEY in EthioDeploy.")
    body = {
        "model": GROQ_MODEL, "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": INSTRUCTIONS},
                     {"role": "user", "content": user_text}]
    }
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer " + GROQ_API_KEY},
            json=body
        ) as response:
            data = await response.json()
            if response.status >= 400:
                log.error("Groq API error %s: %s", response.status, data)
                raise RuntimeError("Groq could not understand that request right now.")
            raw = data["choices"][0]["message"]["content"]
            return json.loads(raw)


def display_name(entity):
    title = getattr(entity, "title", None)
    if title:
        return title
    first = getattr(entity, "first_name", "") or ""
    last = getattr(entity, "last_name", "") or ""
    label = (first + " " + last).strip()
    username = getattr(entity, "username", None)
    if username:
        label += f" (@{username})"
    return label or str(getattr(entity, "id", "Unknown"))


async def resolve(target):
    target = str(target or "").strip()
    if not target:
        raise ValueError("Which person or chat do you mean?")
    if target.startswith("https://t.me/"):
        target = target.rstrip("/").split("/")[-1]
    if target.startswith("@") or re.fullmatch(r"\+?\d{7,16}", target):
        try:
            return await account.get_entity(target)
        except Exception:
            if re.fullmatch(r"\+?\d{7,16}", target):
                raise ValueError("Telegram could not resolve that number. Save it as a contact first or use their Telegram username.")
            raise
    matches = []
    async for dialog in account.iter_dialogs():
        if target.casefold() in display_name(dialog.entity).casefold():
            matches.append(dialog.entity)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("Several matches found: " + "; ".join(display_name(x) for x in matches[:10]) + ". Please be more specific.")
    raise ValueError("I couldn't find that person or chat. Try their exact name or @username.")


def peer_key(entity):
    return str(utils.get_peer_id(entity))


def format_message(message):
    direction = "You" if message.out else "Them"
    stamp = message.date.strftime("%Y-%m-%d %H:%M")
    body = message.message or ("[media]" if message.media else "[empty message]")
    return f"{stamp} | {direction}: {body}"


async def list_dialogs(action):
    rows = []
    async for dialog in account.iter_dialogs():
        entity = dialog.entity
        is_group = bool(getattr(entity, "megagroup", False) or entity.__class__.__name__ == "Chat")
        is_channel = bool(getattr(entity, "broadcast", False))
        is_private = not is_group and not is_channel
        if action == "list_groups" and not is_group:
            continue
        if action == "list_channels" and not is_channel:
            continue
        if action == "list_private" and not is_private:
            continue
        rows.append(f"{display_name(entity)}" +
                    (f" | @{entity.username}" if getattr(entity, "username", None) else "") +
                    f" | ID: {entity.id}")
    return "\n\n".join(rows) if rows else "No matching conversations found."


async def run_action(obj):
    global pending
    action = obj.get("action")
    if action == "chat":
        return obj.get("reply", "Hello boss, how can I help you?")
    if action == "clarify":
        return obj.get("question", "Could you clarify what you want me to do?")
    if action in ("list_chats", "list_groups", "list_channels", "list_private"):
        return await list_dialogs(action)
    if action == "list_contacts":
        contacts = await account.get_contacts()
        return "\n\n".join(
            display_name(x) + (f" | +{x.phone}" if getattr(x, "phone", None) else "")
            for x in contacts
        ) or "No saved contacts found."
    if action == "recent_chats":
        rows = []
        async for dialog in account.iter_dialogs(limit=40):
            when = dialog.date.strftime("%Y-%m-%d %H:%M") if dialog.date else "unknown"
            rows.append(f"{display_name(dialog.entity)} | {when}")
        return "\n\n".join(rows) or "No recent conversations."
    if action == "profile":
        me = await account.get_me()
        return (f"Name: {display_name(me)}\nUsername: @{me.username if me.username else 'not set'}"
                f"\nPhone: {me.phone or 'not available'}\nID: {me.id}")
    if action == "save_contact":
        phone = re.sub(r"[\s()-]", "", str(obj.get("phone", "")))
        first = str(obj.get("first_name", "")).strip()
        last = str(obj.get("last_name", "")).strip()
        if not re.fullmatch(r"\+?\d{7,16}", phone) or not first:
            return "Please provide a valid international phone number and the contact's first name."
        pending = {"kind": "save_contact", "phone": phone, "first_name": first, "last_name": last}
        return f"Confirm saving {first} {last} ({phone}) to your Telegram contacts? Reply yes or no."
    if action == "history":
        entity = await resolve(obj.get("target"))
        messages = await account.get_messages(entity, limit=40)
        return "\n\n".join(format_message(m) for m in reversed(messages)) or "No messages found."
    if action == "search":
        entity = await resolve(obj["target"]) if obj.get("target") else None
        query = str(obj.get("query", "")).strip()
        if not query:
            return "What words should I search for?"
        messages = await account.get_messages(entity, search=query, limit=25)
        return "\n\n".join(f"{m.id} | {format_message(m)}" for m in messages) or "No matching messages."
    if action in ("send", "send_media", "edit", "delete", "forward", "join", "leave", "block_user", "unblock_user", "pin_message", "unpin_message"):
        entity = await resolve(obj.get("target"))
        if action == "send":
            message = str(obj.get("text", "")).strip()
            if not message:
                return "What message should I send?"
            pending = {"kind": "send", "target": entity, "text": message}
            return f"Confirm sending to {display_name(entity)}:\n\n{message}\n\nReply yes or no."
        if action == "send_media":
            pending = {"kind": "await_media", "target": entity, "caption": str(obj.get("text", ""))}
            return f"Send the photo or document you want to send to {display_name(entity)}. I'll ask for confirmation before sending it."
        if action == "block_user":
            pending = {"kind": "block_user", "target": entity}
            return f"Confirm blocking {display_name(entity)}? Reply yes or no."
        if action == "unblock_user":
            pending = {"kind": "unblock_user", "target": entity}
            return f"Confirm unblocking {display_name(entity)}? Reply yes or no."
        if action in ("pin_message", "unpin_message"):
            hint = str(obj.get("message_hint", "")).casefold().strip()
            if not hint:
                return "Give me a few words from the message you want to pin or unpin."
            recent = await account.get_messages(entity, limit=100)
            matches = [m for m in recent if hint in (m.message or "").casefold()]
            if len(matches) != 1:
                return "I couldn't identify exactly one message. Give me a more specific phrase."
            pending = {"kind": action, "target": entity, "id": matches[0].id}
            return f"Confirm {'pinning' if action == 'pin_message' else 'unpinning'} that message in {display_name(entity)}? Reply yes or no."
        if action == "join":
            pending = {"kind": "join", "target": entity}
            return f"Confirm joining {display_name(entity)}? Reply yes or no."
        if action == "leave":
            pending = {"kind": "leave", "target": entity}
            return f"Confirm leaving {display_name(entity)}? Reply yes or no."
        hint = str(obj.get("message_hint", "")).casefold().strip()
        if not hint:
            return "Give me a few words from the message or its approximate date."
        messages = await account.get_messages(entity, limit=150)
        matches = [m for m in messages if hint in (m.message or "").casefold()]
        if len(matches) != 1:
            return "I couldn't identify exactly one message. Please give a more specific phrase."
        message = matches[0]
        if action == "edit":
            if not message.out:
                return "I can only edit messages sent by your account."
            replacement = str(obj.get("text", "")).strip()
            if not replacement:
                return "What should the edited message say?"
            pending = {"kind": "edit", "target": entity, "id": message.id, "text": replacement}
            return "Confirm editing your selected message? Reply yes or no."
        if action == "delete":
            pending = {"kind": "delete", "target": entity, "id": message.id}
            return "Confirm deleting the selected message? Reply yes or no."
        source = await resolve(obj.get("source"))
        pending = {"kind": "forward", "target": entity, "source": source, "id": message.id}
        return f"Confirm forwarding the selected message to {display_name(entity)}? Reply yes or no."
    if action in ("archive", "unarchive", "mark_unread"):
        entity = await resolve(obj.get("target"))
        if action == "archive":
            await account.edit_folder(entity, folder=1)
            return f"Archived {display_name(entity)}."
        if action == "unarchive":
            await account.edit_folder(entity, folder=0)
            return f"Unarchived {display_name(entity)}."
        await account.send_read_acknowledge(entity, max_id=0)
        return f"Requested unread status for {display_name(entity)}. Telegram may limit this operation."
    if action == "schedule":
        entity = await resolve(obj.get("target"))
        message = str(obj.get("text", "")).strip()
        raw_time = str(obj.get("schedule_at", "")).strip()
        if not message or not raw_time:
            return "Please specify both the message and the exact date and time."
        try:
            when = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if when.tzinfo is None:
                return "Please include a timezone or UTC offset in the scheduled time."
            when = when.astimezone(timezone.utc)
        except ValueError:
            return "I couldn't understand that date and time. Please provide an exact date and time."
        if when.timestamp() <= datetime.now(timezone.utc).timestamp():
            return "That scheduled time is in the past."
        cur = db.execute("INSERT INTO scheduled(peer,message,send_at) VALUES(?,?,?)",
                         (peer_key(entity), message, when.isoformat()))
        db.commit()
        return f"Scheduled message #{cur.lastrowid} for {display_name(entity)} at {when.isoformat()} (UTC)."
    if action == "list_scheduled":
        rows = db.execute("SELECT id,peer,message,send_at FROM scheduled WHERE status='pending' ORDER BY send_at").fetchall()
        return "\n\n".join(f"#{r['id']} | peer {r['peer']} | {r['send_at']}\n{r['message']}" for r in rows) or "No pending scheduled messages."
    if action == "cancel_scheduled":
        rid = int(obj.get("scheduled_id") or 0)
        cur = db.execute("UPDATE scheduled SET status='cancelled' WHERE id=? AND status='pending'", (rid,))
        db.commit()
        return "Scheduled message cancelled." if cur.rowcount else "I couldn't find that pending scheduled message."
    if action == "add_auto_reply":
        keyword = str(obj.get("keyword", "")).strip()
        reply = str(obj.get("text", obj.get("reply", ""))).strip()
        if not keyword or not reply:
            return "Please specify the trigger keyword and the exact automatic reply."
        cur = db.execute("INSERT INTO auto_replies(keyword,reply) VALUES(?,?)", (keyword.casefold(), reply))
        db.commit()
        return f"Automatic reply #{cur.lastrowid} created for keyword: {keyword}"
    if action == "list_auto_replies":
        rows = db.execute("SELECT id,keyword,reply,enabled FROM auto_replies ORDER BY id").fetchall()
        return "\n\n".join(f"#{r['id']} | {'ON' if r['enabled'] else 'OFF'}\nWhen message contains: {r['keyword']}\nReply: {r['reply']}" for r in rows) or "No automatic replies configured."
    if action == "delete_auto_reply":
        rid = int(obj.get("rule_id") or 0)
        cur = db.execute("DELETE FROM auto_replies WHERE id=?", (rid,))
        db.commit()
        return "Automatic reply deleted." if cur.rowcount else "I couldn't find that rule."
    if action in ("enable_auto_reply", "disable_auto_reply"):
        rid = int(obj.get("rule_id") or 0)
        enabled = 1 if action == "enable_auto_reply" else 0
        cur = db.execute("UPDATE auto_replies SET enabled=? WHERE id=?", (enabled, rid))
        db.commit()
        return ("Automatic reply enabled." if enabled else "Automatic reply disabled.") if cur.rowcount else "I couldn't find that rule."
    if action == "edit_auto_reply":
        rid = int(obj.get("rule_id") or 0)
        keyword = str(obj.get("keyword", "")).strip().casefold()
        reply = str(obj.get("text", obj.get("reply", ""))).strip()
        if not keyword and not reply:
            return "Provide a new trigger keyword, a new reply, or both."
        fields, values = [], []
        if keyword:
            fields.append("keyword=?"); values.append(keyword)
        if reply:
            fields.append("reply=?"); values.append(reply)
        values.append(rid)
        cur = db.execute("UPDATE auto_replies SET " + ",".join(fields) + " WHERE id=?", values)
        db.commit()
        return "Automatic reply updated." if cur.rowcount else "I couldn't find that rule."
    if action == "set_profile":
        first = str(obj.get("first_name", "")).strip()
        last = str(obj.get("last_name", "")).strip()
        about = str(obj.get("about", "")).strip()
        if not any((first, last, about)):
            return "Tell me the new first name, last name, or bio."
        pending = {"kind": "set_profile", "first_name": first, "last_name": last, "about": about}
        return "Confirm updating the requested profile fields? Reply yes or no."
    if action == "set_username":
        username = str(obj.get("username", "")).strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
            return "Enter a valid Telegram username (5–32 letters, numbers or underscores; it must start with a letter)."
        pending = {"kind": "set_username", "username": username}
        return f"Confirm changing your username to @{username}? Reply yes or no."
    if action == "list_sessions":
        result = await account(GetAuthorizationsRequest())
        rows = []
        for item in result.authorizations:
            rows.append(f"{item.device_model or 'Unknown device'} | {item.platform or 'Unknown platform'} | {item.system_version or ''} | current: {'yes' if item.current else 'no'} | last active: {item.date_active}")
        return "\\n\\n".join(rows) or "No active sessions were returned."
    return "I couldn't identify that request. Please describe it in ordinary language."


async def execute_confirmed(item):
    kind = item["kind"]
    if kind == "send":
        await account.send_message(item["target"], item["text"])
        return "Message sent."
    if kind == "edit":
        await account.edit_message(item["target"], item["id"], item["text"])
        return "Your message was edited."
    if kind == "delete":
        await account.delete_messages(item["target"], [item["id"]], revoke=True)
        return "Delete request completed where Telegram permits."
    if kind == "forward":
        await account.forward_messages(item["target"], item["id"], item["source"])
        return "Message forwarded."
    if kind == "join":
        await account.join_channel(item["target"])
        return "Join request completed."
    if kind == "block_user":
        await account(BlockRequest(item["target"]))
        return "User blocked."
    if kind == "unblock_user":
        await account(UnblockRequest(item["target"]))
        return "User unblocked."
    if kind == "pin_message":
        await account(UpdatePinnedMessageRequest(item["target"], item["id"], silent=False))
        return "Message pinned where Telegram permits."
    if kind == "unpin_message":
        await account(UpdatePinnedMessageRequest(item["target"], item["id"], unpin=True))
        return "Message unpinned where Telegram permits."
    if kind == "set_profile":
        me = await account.get_me()
        await account(UpdateProfileRequest(
            first_name=item["first_name"] or me.first_name or "",
            last_name=item["last_name"] if item["last_name"] else (me.last_name or ""),
            about=item["about"] if item["about"] else (getattr(me, "about", "") or "")
        ))
        return "Profile updated."
    if kind == "set_username":
        await account(UpdateUsernameRequest(item["username"]))
        return "Username updated."
    if kind == "leave":
        await account.delete_dialog(item["target"])
        return "You left the selected conversation."
    if kind == "save_contact":
        request = InputPhoneContact(
            client_id=0, phone=item["phone"],
            first_name=item["first_name"], last_name=item["last_name"]
        )
        result = await account(ImportContactsRequest([request]))
        return "Contact saved." if result.users else "Telegram did not add that number. It may not be registered or available."
    if kind == "send_media":
        await account.send_file(item["target"], item["path"], caption=item.get("caption", ""))
        return "Media sent."
    return "No action was performed."


async def process_scheduled():
    while True:
        try:
            if account and account.is_connected() and await account.is_user_authorized():
                now = datetime.now(timezone.utc).isoformat()
                rows = db.execute(
                    "SELECT * FROM scheduled WHERE status='pending' AND send_at<=? ORDER BY id LIMIT 10",
                    (now,)
                ).fetchall()
                for row in rows:
                    db.execute("UPDATE scheduled SET status='processing' WHERE id=?", (row["id"],))
                    db.commit()
                    try:
                        entity = await account.get_entity(int(row["peer"]))
                        await account.send_message(entity, row["message"])
                        db.execute("UPDATE scheduled SET status='sent' WHERE id=?", (row["id"],))
                    except Exception:
                        log.exception("Scheduled message %s failed", row["id"])
                        db.execute("UPDATE scheduled SET status='failed' WHERE id=?", (row["id"],))
                    db.commit()
        except Exception:
            log.exception("Scheduler loop error")
        await asyncio.sleep(10)


async def inbound_auto_reply(event):
    try:
        if event.out or not event.raw_text:
            return
        text = event.raw_text.casefold()
        rules = db.execute("SELECT keyword,reply FROM auto_replies WHERE enabled=1 ORDER BY id").fetchall()
        for rule in rules:
            if rule["keyword"] in text:
                await event.respond(rule["reply"])
                break
    except Exception:
        log.exception("Automatic reply failed")


async def handle_owner_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global pending
    user = update.effective_user
    message = update.effective_message
    if not user or user.id != OWNER_ID:
        await message.reply_text("Unauthorized user.")
        return
    if not message:
        return
    if pending and pending.get("kind") == "await_media":
        if not (message.photo or message.document or message.video or message.audio):
            await message.reply_text("Please attach a photo, document, video or audio file, or say cancel.")
            return
        item = pending
        pending = None
        try:
            file_obj = await message.effective_attachment.get_file()
            suffix = os.path.splitext(file_obj.file_path or "")[1] or ".bin"
            handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            handle.close()
            await file_obj.download_to_drive(handle.name)
            pending = {"kind": "send_media", "target": item["target"],
                       "caption": item["caption"], "path": handle.name}
            await message.reply_text("Media received. Confirm sending it? Reply yes or no.")
        except Exception as exc:
            pending = None
            await message.reply_text(f"Could not receive that media: {str(exc)[:200]}")
        return
    text = (message.text or message.caption or "").strip()
    if not text:
        return
    if pending and text.casefold() in ("cancel", "no", "n"):
        item = pending
        pending = None
        if item.get("kind") == "send_media" and item.get("path"):
            try:
                os.unlink(item["path"])
            except OSError:
                pass
        await message.reply_text("Cancelled. Nothing was changed.")
        return
    if pending and text.casefold() in ("yes", "confirm", "y"):
        item = pending
        pending = None
        try:
            result = await execute_confirmed(item)
            await message.reply_text(result)
        except Exception as exc:
            log.exception("Confirmed action failed")
            await message.reply_text(f"Action failed: {str(exc)[:250]}. The pending action was cleared.")
        finally:
            if item.get("path"):
                try:
                    os.unlink(item["path"])
                except OSError:
                    pass
        return
    if pending and pending.get("kind") not in ("await_media", "send_media"):
        await message.reply_text("Please confirm the pending action with yes or cancel it before starting another request.")
        return
    if account is None or not account.is_connected() or not await account.is_user_authorized():
        await message.reply_text("Your personal Telegram account is not connected. Authorize it securely on your own trusted device and store its session privately in EthioDeploy.")
        return
    try:
        result = await run_action(await groq_intent(text))
        await message.reply_text(str(result)[:4000])
    except Exception as exc:
        log.exception("Request failed")
        pending = None
        await message.reply_text(str(exc)[:1000])


async def health(request):
    return web.json_response({
        "ok": True,
        "personal_account_connected": bool(account and account.is_connected()),
        "groq_configured": bool(GROQ_API_KEY)
    })


async def main():
    global account
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in EthioDeploy.")
    if TG_API_ID and TG_API_HASH and TG_SESSION:
        account = TelegramClient(StringSession(TG_SESSION), TG_API_ID, TG_API_HASH)
        await account.connect()
        if await account.is_user_authorized():
            account.add_event_handler(inbound_auto_reply, events.NewMessage(incoming=True))
            log.info("Personal Telegram account connected.")
        else:
            await account.disconnect()
            account = None
            log.error("Telegram session is not authorized; account actions are disabled.")
    bot = Application.builder().token(BOT_TOKEN).build()
    # No slash-command handlers. Owner communicates in ordinary language.
    bot.add_handler(MessageHandler(filters.ALL, handle_owner_message))
    server = web.Application()
    server.router.add_get("/", health)
    server.router.add_get("/health", health)
    runner = web.AppRunner(server)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await bot.initialize()
    await bot.start()
    await bot.updater.start_polling()
    scheduler = asyncio.create_task(process_scheduled())
    log.info("Telegram personal assistant is running.")
    try:
        await asyncio.Event().wait()
    finally:
        scheduler.cancel()
        await bot.updater.stop()
        await bot.stop()
        await bot.shutdown()
        await runner.cleanup()
        if account:
            await account.disconnect()


if __name__ == "__main__":
    asyncio.run(main())

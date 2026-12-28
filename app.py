import asyncio
import base64
import json
import logging
import hashlib
import hmac
import os
import re
import random
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Optional

import aiohttp
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, MessageHandler, ContextTypes, filters
from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError, ApiIdInvalidError
from cryptography.fernet import Fernet
from telethon.tl import functions, types

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID", "6939310373"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
GROQ_STT_MODEL = os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo")
GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
GROQ_TTS_MODEL = os.getenv("GROQ_TTS_MODEL", "canopylabs/orpheus-v1-english")
TG_API_ID = int(os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID") or "0")
TG_API_HASH = os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH", "")
TG_SESSION = os.getenv("TELEGRAM_SESSION", "")
PORT = int(os.getenv("PORT", "3000"))
DB_PATH = os.getenv("ASSISTANT_DB", "assistant.sqlite3")
MAX_UPLOAD = 20 * 1024 * 1024

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("telegram-personal-assistant")
account: Optional[TelegramClient] = None
pending = None
last_group_scan = []
login_task = None
web_login_task = None
web_login_state = {"status": "idle", "message": ""}
web_login_client = None
web_login_phone = ""
web_login_phone_code_hash = ""
web_login_attempts = {}
web_login_lock = asyncio.Lock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS scheduled (
 id INTEGER PRIMARY KEY AUTOINCREMENT, peer TEXT NOT NULL, message TEXT NOT NULL,
 send_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', repeat_seconds INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS auto_replies (
 id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT NOT NULL, reply TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, first_only INTEGER NOT NULL DEFAULT 0,
 peer TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS automation_connections (
 peer TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, connected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_reply_seen (
 peer TEXT PRIMARY KEY, first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS automation_fires (
 rule_id INTEGER NOT NULL, message_key TEXT NOT NULL, fired_at TEXT NOT NULL,
 PRIMARY KEY(rule_id,message_key)
);
CREATE TABLE IF NOT EXISTS action_log (
 id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
 target TEXT NOT NULL DEFAULT '', result TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_actions (
 id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS translation_chats (
 peer TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', enabled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS linked_telegram_session (
 id INTEGER PRIMARY KEY CHECK(id=1), encrypted_session TEXT NOT NULL, updated_at TEXT NOT NULL
);
""")
# Safe schema upgrades for existing databases.
for statement in (
    "ALTER TABLE auto_replies ADD COLUMN first_only INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE auto_replies ADD COLUMN peer TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE auto_replies ADD COLUMN conditions_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE auto_replies ADD COLUMN cooldown_seconds INTEGER NOT NULL DEFAULT 60",
    "ALTER TABLE auto_replies ADD COLUMN scope_json TEXT NOT NULL DEFAULT '[]'"
):
    try:
        db.execute(statement)
    except sqlite3.OperationalError:
        pass
try:
    db.execute("ALTER TABLE scheduled ADD COLUMN repeat_seconds INTEGER NOT NULL DEFAULT 0")
except sqlite3.OperationalError:
    pass
# A process interrupted while sending a scheduled message is not retried automatically:
# Telegram may already have accepted it before the service crashed.
db.execute("UPDATE scheduled SET status='failed' WHERE status='processing'")
db.commit()

INSTRUCTIONS = """You are the natural-language intent parser for a Telegram group and chat automation assistant.
Return exactly one JSON object. Do not invent names, IDs, or text.
Supported actions only:
chat, clarify, list_chats, list_private, list_groups, list_channels,
connect_all_groups, connect_all_chats, connect_chat, disconnect_chat, disconnect_all, list_connected,
add_auto_reply, list_auto_replies, delete_auto_reply, enable_auto_reply, disable_auto_reply, edit_auto_reply.
Fields: action,target,text,question,reply,keyword,triggers_any,triggers_all,targets,require_number,exact_match,cooldown_seconds,rule_id,first_only.
The owner can connect one chat, all chats, or all groups. Automatic replies only run in chats explicitly connected by the owner.
Each reply rule is scoped independently to its selected connected chats. If no target is specified, use all currently connected chats.
For a request such as "if you hear DROP, ACCOUNT, AZA reply with <text>", create one rule that matches any of those terms.
For one-word triggers, match whole words case-insensitively; for multiword triggers, match the phrase.
When creating a rule, show its trigger, connected-chat scope, and exact reply, then ask for confirmation.
If a matching rule already exists, ask whether the owner wants to edit it before changing it.
Never send unrelated messages, bypass Telegram restrictions, or perform actions outside this list.
For casual conversation use chat. Return JSON only."""


def log_action(action, target="", result="ok"):
    try:
        db.execute(
            "INSERT INTO action_log(action,target,result,created_at) VALUES(?,?,?,?)",
            (action, str(target or "")[:250], str(result)[:500],
             datetime.now(timezone.utc).isoformat())
        )
        db.commit()
    except Exception:
        log.exception("Could not write action log")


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
            return json.loads(data["choices"][0]["message"]["content"])


async def groq_transcribe(path):
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured.")
    timeout = aiohttp.ClientTimeout(total=90)
    headers = {"Authorization": "Bearer " + GROQ_API_KEY}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        with open(path, "rb") as audio:
            form = aiohttp.FormData()
            form.add_field("file", audio, filename=os.path.basename(path),
                           content_type="application/octet-stream")
            form.add_field("model", GROQ_STT_MODEL)
            async with session.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers=headers, data=form
            ) as response:
                data = await response.json()
                if response.status >= 400:
                    raise RuntimeError("Groq voice transcription failed.")
                return str(data.get("text", "")).strip()


def display_name(entity):
    title = getattr(entity, "title", None)
    if title:
        return title
    label = ((getattr(entity, "first_name", "") or "") + " " +
             (getattr(entity, "last_name", "") or "")).strip()
    username = getattr(entity, "username", None)
    if username:
        label += f" (@{username})"
    return label or str(getattr(entity, "id", "Unknown"))


def peer_key(entity):
    return str(utils.get_peer_id(entity))


def schedule_peer(entity):
    # Store a resolvable public username where possible; otherwise use the
    # signed Telegram peer ID, which Telethon can resolve from its session cache.
    username = getattr(entity, "username", None)
    return "@" + username if username else peer_key(entity)


async def resolve(target):
    target = str(target or "").strip()
    if not target:
        raise ValueError("Which person or chat do you mean?")
    # Public t.me links resolve as usernames. Private invite links are not
    # silently joined as a side effect of looking up an automation target.
    link = re.match(r"^(?:https?://)?(?:www\.)?t\.me/([^/?#]+)", target, re.IGNORECASE)
    if link:
        slug = link.group(1)
        if slug.startswith("+") or slug.casefold().startswith("joinchat"):
            raise ValueError("That is a private invite link. Join it yourself first, then select the joined chat by name.")
        target = "@" + slug.lstrip("@")
    if target.startswith("@") or re.fullmatch(r"\+?\d{7,16}", target):
        try:
            return await account.get_entity(target)
        except Exception:
            if re.fullmatch(r"\+?\d{7,16}", target):
                raise ValueError("Telegram could not resolve that number. Save it as a contact first or use their username.")
            raise
    if target.lstrip("-").isdigit():
        try:
            return await account.get_entity(int(target))
        except Exception:
            pass
    matches = []
    async for dialog in account.iter_dialogs():
        if target.casefold() in display_name(dialog.entity).casefold():
            matches.append(dialog.entity)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("Several matches found: " + "; ".join(display_name(x) for x in matches[:10]) + ". Be more specific.")
    raise ValueError("I couldn't find that person or chat. Try their exact name or @username.")


def format_message(message):
    direction = "You" if message.out else display_name(message.sender) if message.sender else "Them"
    stamp = message.date.strftime("%Y-%m-%d %H:%M")
    body = message.message or ("[media]" if message.media else "[empty message]")
    return f"{stamp} | {direction} | ID {message.id}: {body}"


async def find_message(entity, obj, require_out=False):
    mid = obj.get("message_id")
    if mid:
        message = await account.get_messages(entity, ids=int(mid))
        if not message:
            raise ValueError("That message ID was not found in this chat.")
        matches = [message]
    else:
        hint = str(obj.get("message_hint", "")).casefold().strip()
        if not hint:
            raise ValueError("Give me a message ID or a few unique words from the message.")
        matches = []
        async for message in account.iter_messages(entity, limit=300):
            if hint in (message.raw_text or "").casefold():
                matches.append(message)
                if len(matches) > 1:
                    break
    if len(matches) != 1:
        raise ValueError("I couldn't identify exactly one message. Give me a more specific phrase or message ID.")
    message = matches[0]
    if require_out and not message.out:
        raise ValueError("I can only edit a message sent by your account.")
    return message


async def list_dialogs(action):
    global last_group_scan
    rows = []
    scanned_groups = []
    async for dialog in account.iter_dialogs():
        entity = dialog.entity
        is_group = bool(getattr(entity, "megagroup", False) or entity.__class__.__name__ == "Chat")
        is_channel = bool(getattr(entity, "broadcast", False))
        is_private = not is_group and not is_channel
        if action == "list_groups" and not is_group:
            continue
        if action == "list_groups":
            scanned_groups.append(entity)
        if action == "list_channels" and not is_channel:
            continue
        if action == "list_private" and not is_private:
            continue
        username = getattr(entity, "username", None)
        rows.append(f"{display_name(entity)}" +
                    (f" | @{username}" if username else "") +
                    f" | ID: {entity.id}")
    if action == "list_groups":
        last_group_scan = scanned_groups
    return "\n\n".join(rows) if rows else "No matching conversations found."



async def begin_message_picker(action, target_text="", offset=0):
    """Start a numbered chat -> message selection flow for reply/edit/delete."""
    if target_text:
        chats = [await resolve(target_text)]
    else:
        chats = []
        async for dialog in account.iter_dialogs():
            entity = dialog.entity
            if is_group_or_channel(entity):
                chats.append(entity)
                continue
            if isinstance(entity, types.User) and not getattr(entity, "bot", False):
                # Include private conversations where this account has sent at
                # least one message, not merely every saved contact.
                sent = False
                async for old_message in account.iter_messages(entity, limit=30):
                    if old_message.out:
                        sent = True
                        break
                if sent:
                    chats.append(entity)
    if not chats:
        return "I couldn't find any eligible chats for that action."
    page = chats[int(offset):int(offset) + 20]
    set_pending("select_message_chat", operation=action, candidates=page,
                next_offset=int(offset) + len(page), has_more=(int(offset) + len(page) < len(chats)))
    rows = []
    for i, entity in enumerate(page, 1):
        kind = ("Channel" if getattr(entity, "broadcast", False) else
                "Group" if is_group_or_channel(entity) else "Private chat")
        rows.append(f"{i}. {display_name(entity)} — {kind}" +
                    (f" | @{entity.username}" if getattr(entity, "username", None) else ""))
    return ("Choose the chat first. I'll then show its eligible messages with numbers.\n\n" +
            "\n\n".join(rows) +
            ("\n\nReply with a number or exact chat name. Type more for additional chats." if int(offset) + len(page) < len(chats) else "\n\nReply with a number or exact chat name. Say cancel to stop."))


async def show_message_choices(operation, entity, offset_id=0):
    """List eligible messages and retain only stable message IDs in pending state."""
    if operation == "edit" and getattr(entity, "broadcast", False):
        if not has_admin_right(entity, "edit_messages"):
            return "Your account does not have permission to edit channel posts in this channel."
    candidates = []
    async for msg in account.iter_messages(entity, limit=12, offset_id=int(offset_id or 0)):
        if operation == "edit" and not msg.out:
            continue
        body = (msg.raw_text or ("[media]" if msg.media else "[empty message]")).replace("\n", " ")
        if len(body) > 180:
            body = body[:177] + "..."
        direction = "You" if msg.out else "Other person"
        candidates.append({"id": int(msg.id), "preview": body, "direction": direction,
                           "date": msg.date.strftime("%Y-%m-%d %H:%M")})
    if not candidates:
        return ("No messages sent by your account were found in that chat." if operation == "edit"
                else "No messages were found in that chat.")
    set_pending("select_message_item", operation=operation, target=entity,
                candidates=candidates, next_offset_id=int(candidates[-1]["id"]),
                has_more=(len(candidates) == 12))
    rows = [f"{i}. [{m['date']}] {m['direction']} — {m['preview']} (ID {m['id']})"
            for i, m in enumerate(candidates, 1)]
    return ("Choose the message by number:\n\n" + "\n\n".join(rows) +
            ("\n\nReply with a number. Type more for older messages." if len(candidates) == 12 else "\n\nReply with a number. Say cancel to stop."))


async def choose_message_item(operation, entity, candidate):
    msg = await account.get_messages(entity, ids=int(candidate["id"]))
    if not msg:
        clear_pending()
        return "That message is no longer available. Please start again."
    if operation == "edit":
        if not msg.out:
            clear_pending()
            return "I can only edit messages sent by your account. Please choose another message."
        if getattr(entity, "broadcast", False) and not has_admin_right(entity, "edit_messages"):
            clear_pending()
            return "Your account no longer has permission to edit posts in this channel."
        set_pending("await_selected_edit_text", target=entity, message_id=int(msg.id))
        return "What should the edited message say?"
    if operation == "delete":
        set_pending("delete", target=entity, message_id=int(msg.id))
        return "Confirm deleting this selected message? Reply yes or no."
    sender = await msg.get_sender()
    sender_name = display_name(sender) if sender else "the sender"
    set_pending("reply_options", target=entity, message_id=int(msg.id), text="",
                topic_id=0, reply_mode="", mention_sender=None, quote_original=None,
                source_message_text=str(getattr(msg, "message", "") or ""),
                sender_id=int(getattr(msg, "sender_id", 0) or 0),
                sender_name=sender_name, step="reply_text")
    return "What would you like me to reply to that message?"



def is_group_or_channel(entity):
    return bool(getattr(entity, "broadcast", False) or
                getattr(entity, "megagroup", False) or
                entity.__class__.__name__ == "Chat")


def has_admin_right(entity, right):
    if getattr(entity, "creator", False):
        return True
    rights = getattr(entity, "admin_rights", None)
    return bool(rights and getattr(rights, right, False))


async def eligible_admin_chats(right):
    """Return only joined groups/channels where this account has the requested right."""
    found = []
    async for dialog in account.iter_dialogs():
        entity = dialog.entity
        if is_group_or_channel(entity) and has_admin_right(entity, right):
            found.append(entity)
    return found


def admin_chat_choices(chats):
    return "\\n\\n".join(
        f"{i}. {display_name(entity)}" +
        (f" | @{entity.username}" if getattr(entity, "username", None) else "")
        for i, entity in enumerate(chats, 1)
    )

def _pack_pending(value):
    """Convert pending action data into JSON-safe values for restart recovery."""
    if isinstance(value, (types.User, types.Chat, types.Channel)):
        return {"__telegram_peer_id__": peer_key(value)}
    if isinstance(value, dict):
        return {str(k): _pack_pending(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_pack_pending(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Pending action contains a non-persistable value: {type(value).__name__}")


async def _unpack_pending(value):
    """Resolve stored Telegram peer references after the user session reconnects."""
    if isinstance(value, dict):
        if set(value) == {"__telegram_peer_id__"}:
            return await account.get_entity(int(value["__telegram_peer_id__"]))
        result = {}
        for key, item in value.items():
            result[key] = await _unpack_pending(item)
        return result
    if isinstance(value, list):
        return [await _unpack_pending(item) for item in value]
    return value


def set_pending(kind, **values):
    global pending
    pending = {"kind": kind, **values}
    try:
        payload = json.dumps(_pack_pending(pending), ensure_ascii=False)
        db.execute(
            "INSERT INTO pending_actions(id,payload,updated_at) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
            (payload, datetime.now(timezone.utc).isoformat())
        )
        db.commit()
    except Exception:
        log.exception("Could not persist pending action")
        raise


def clear_pending():
    global pending
    pending = None
    db.execute("DELETE FROM pending_actions WHERE id=1")
    db.commit()


def load_pending():
    global pending
    row = db.execute("SELECT payload FROM pending_actions WHERE id=1").fetchone()
    if not row:
        clear_pending()
        return
    try:
        pending = json.loads(row["payload"])
    except Exception:
        log.exception("Stored pending action was invalid; clearing it")
        clear_pending()



async def extended_run_action(obj):
    action = str(obj.get("action", ""))
    target = obj.get("target", "")
    if action in ("poll_results", "close_poll"):
        entity = await resolve(target)
        message = await find_message(entity, obj)
        if not getattr(getattr(message, "media", None), "poll", None):
            return "That message is not a poll."
        if action == "poll_results":
            poll = message.media.poll
            rows = [f"Question: {poll.poll.question}"]
            rows.extend(f"{a.text} | option={a.option.hex()}" for a in poll.poll.answers)
            results = getattr(message.media, "results", None)
            if results:
                rows.append(f"Total voters: {getattr(results, 'total_voters', 0)}")
                rows.extend(f"Vote count: {getattr(x, 'voters', 0)}" for x in getattr(results, "results", []))
            return "\n".join(rows)
        set_pending("close_poll", target=entity, message_id=message.id)
        return "Confirm closing this poll? Reply yes or no."
    if action == "send_album":
        entity = await resolve(target)
        set_pending("await_album", target=entity, paths=[], caption=str(obj.get("text", "")))
        return "Send at least two photo/video files one by one. Say done when finished, or cancel."
    if action == "send_sticker":
        entity = await resolve(target)
        set_pending("await_media", target=entity, caption="", media_mode="sticker")
        return "Attach the sticker file to send."
    if action == "join_requests":
        entity = await resolve(target)
        cls = getattr(functions.channels, "GetParticipantsRequest", None)
        flt = getattr(types, "ChannelParticipantsRequests", None)
        if not cls or not flt:
            return "Join-request listing is not supported by the installed Telethon version."
        result = await account(cls(channel=entity, filter=flt(), offset=0, limit=100, hash=0))
        users = {u.id:u for u in getattr(result, "users", [])}
        return "\n\n".join(f"{display_name(users[p.user_id])} | ID {p.user_id}" for p in getattr(result, "participants", []) if p.user_id in users) or "No pending join requests."
    if action in ("approve_join_request", "decline_join_request"):
        entity, member = await resolve(target), await resolve(obj.get("member"))
        set_pending(action, target=entity, member=member)
        return f"Confirm {action.replace('_join_request','').replace('_',' ')} for {display_name(member)}? Reply yes or no."
    if action == "set_chat_photo":
        entity = await resolve(target)
        if not is_group_or_channel(entity) or not has_admin_right(entity, "change_info"):
            return "Your account needs change-info permission."
        set_pending("await_chat_photo", target=entity)
        return "Attach the new group/channel photo."
    if action == "set_hidden_prehistory":
        entity = await resolve(target)
        if not getattr(entity, "megagroup", False) or not has_admin_right(entity, "change_info"):
            return "This requires a supergroup where your account has change-info permission."
        enabled = str(obj.get("enabled", "true")).casefold() in ("true","yes","on","1","hidden")
        set_pending("set_hidden_prehistory", target=entity, enabled=enabled)
        return f"Confirm setting hidden prehistory to {enabled}? Reply yes or no."
    if action == "set_discussion_group":
        channel, group = await resolve(target), await resolve(obj.get("discussion_group"))
        if not getattr(channel, "broadcast", False) or not getattr(group, "megagroup", False):
            return "Select a broadcast channel and a supergroup."
        if not has_admin_right(channel, "change_info") or not has_admin_right(group, "change_info"):
            return "Your account needs change-info permission in both chats."
        set_pending("set_discussion_group", target=channel, discussion_group=group)
        return "Confirm linking this discussion group? Reply yes or no."
    if action == "set_allowed_reactions":
        entity = await resolve(target)
        mode = str(obj.get("reaction_mode", "all")).casefold()
        values = obj.get("reactions") or []
        if isinstance(values, str): values = [x for x in values.split() if x]
        if mode not in ("all","none","some") or (mode == "some" and not values):
            return "Use reaction_mode all, none, or some; provide emoji for some."
        set_pending("set_allowed_reactions", target=entity, reaction_mode=mode, reactions=values)
        return "Confirm changing allowed reactions? Reply yes or no."
    if action == "set_default_permissions":
        entity = await resolve(target)
        if not is_group_or_channel(entity) or not has_admin_right(entity, "ban_users"):
            return "Your account needs member-restriction permission."
        keys = ("send_messages","send_media","send_stickers","send_polls","embed_links","invite_users","pin_messages","change_info")
        rights = {k:bool(obj.get(k, True)) for k in keys}
        set_pending("set_default_permissions", target=entity, rights=rights)
        return "Confirm changing default member permissions? Reply yes or no."
    if action == "set_privacy_exception":
        key = str(obj.get("privacy_key","last_seen")).casefold()
        mode = str(obj.get("exception_mode","allow")).casefold()
        if key not in ("phone_number","last_seen","profile_photo","bio","calls","forwards","groups") or mode not in ("allow","disallow"):
            return "Specify a supported privacy_key and exception_mode allow/disallow."
        entity = await resolve(obj.get("member", target))
        set_pending("set_privacy_exception", target=entity, privacy_key=key, exception_mode=mode)
        return f"Confirm adding {display_name(entity)} to the {mode} privacy exceptions? Reply yes or no."
    if action == "list_message_reactions":
        entity = await resolve(target)
        message = await find_message(entity, obj)
        results = getattr(getattr(message, "reactions", None), "results", []) or []
        return "\n".join(f"{getattr(getattr(x,'reaction',None),'emoticon','custom')}: {getattr(x,'count',0)}" for x in results) or "No reactions shown."
    if action in ("save_draft","clear_draft"):
        entity = await resolve(target)
        text_value = str(obj.get("text","")) if action == "save_draft" else ""
        if action == "save_draft" and not text_value.strip(): return "What text should I save as a draft?"
        set_pending(action, target=entity, text=text_value)
        return "Confirm saving/clearing this chat draft? Reply yes or no."
    return None


async def extended_execute_confirmed(item):
    kind = item["kind"]
    if kind == "send_album":
        paths = item.get("paths") or []
        if len(paths) < 2: raise ValueError("An album requires at least two media files.")
        await account.send_file(item["target"], paths, caption=item.get("caption",""))
        return f"Album sent ({len(paths)} files)."
    if kind == "close_poll":
        await account(functions.messages.StopPollRequest(peer=item["target"], msg_id=item["message_id"]))
        return "Poll closed."
    if kind in ("approve_join_request","decline_join_request"):
        cls = getattr(functions.channels,"HideChatJoinRequestRequest",None)
        if cls is None: raise RuntimeError("Join-request decisions are unavailable in this Telethon version.")
        await account(cls(channel=item["target"], participant=item["member"], approved=(kind=="approve_join_request")))
        return "Join request processed."
    if kind == "set_chat_photo":
        uploaded = await account.upload_file(item["path"])
        entity = item["target"]
        photo = types.InputChatUploadedPhoto(file=uploaded)
        if getattr(entity,"broadcast",False) or getattr(entity,"megagroup",False):
            await account(functions.channels.EditPhotoRequest(channel=entity, photo=photo))
        else:
            await account(functions.messages.EditChatPhotoRequest(chat_id=entity, photo=photo))
        return "Chat photo updated."
    if kind == "set_hidden_prehistory":
        cls = getattr(functions.channels,"TogglePreHistoryHiddenRequest",None)
        if cls is None: raise RuntimeError("Prehistory setting is unavailable in this Telethon version.")
        await account(cls(channel=item["target"], enabled=item["enabled"]))
        return "Prehistory visibility updated."
    if kind == "set_discussion_group":
        cls = getattr(functions.channels,"SetDiscussionGroupRequest",None)
        if cls is None: raise RuntimeError("Discussion-group linking is unavailable in this Telethon version.")
        await account(cls(broadcast=item["target"], group=item["discussion_group"]))
        return "Discussion group linked."
    if kind == "set_allowed_reactions":
        cls = getattr(functions.messages,"SetChatAvailableReactionsRequest",None) or getattr(functions.channels,"SetAvailableReactionsRequest",None)
        if cls is None: raise RuntimeError("Allowed-reaction settings are unavailable in this Telethon version.")
        mode = item["reaction_mode"]
        available = types.ChatReactionsAll() if mode=="all" else types.ChatReactionsNone() if mode=="none" else types.ChatReactionsSome(reactions=[types.ReactionEmoji(emoticon=x) for x in item["reactions"]])
        await account(cls(peer=item["target"], available_reactions=available))
        return "Allowed reactions updated."
    if kind == "set_default_permissions":
        cls = getattr(functions.messages,"EditChatDefaultBannedRightsRequest",None)
        if cls is None: raise RuntimeError("Default-permission editing is unavailable in this Telethon version.")
        r=item["rights"]
        banned=types.ChatBannedRights(until_date=None, send_messages=not r["send_messages"], send_media=not r["send_media"], send_stickers=not r["send_stickers"], send_gifs=not r["send_stickers"], send_games=not r["send_stickers"], send_inline=not r["send_stickers"], send_polls=not r["send_polls"], embed_links=not r["embed_links"], invite_users=not r["invite_users"], pin_messages=not r["pin_messages"], change_info=not r["change_info"])
        await account(cls(peer=item["target"], banned_rights=banned))
        return "Default member permissions updated."
    if kind == "set_privacy_exception":
        key_map={"phone_number":types.InputPrivacyKeyPhoneNumber,"last_seen":types.InputPrivacyKeyStatusTimestamp,"profile_photo":types.InputPrivacyKeyProfilePhoto,"bio":types.InputPrivacyKeyAbout,"calls":types.InputPrivacyKeyPhoneCall,"forwards":types.InputPrivacyKeyForwards,"groups":types.InputPrivacyKeyChatInvite}
        user=await account.get_input_entity(item["target"])
        allow=getattr(types,"InputPrivacyValueAllowUsers",None); deny=getattr(types,"InputPrivacyValueDisallowUsers",None)
        if not allow or not deny: raise RuntimeError("Per-user privacy exceptions are unavailable in this Telethon version.")
        key=key_map[item["privacy_key"]]()
        current=await account(functions.account.GetPrivacyRequest(key=key))
        base=[x for x in current.rules if type(x).__name__ not in ("PrivacyValueAllowUsers","PrivacyValueDisallowUsers")]
        extra=allow(users=[user]) if item["exception_mode"]=="allow" else deny(users=[user])
        await account(functions.account.SetPrivacyRequest(key=key,rules=base+[extra]))
        return "Privacy exception updated."
    if kind in ("save_draft","clear_draft"):
        await account(functions.messages.SaveDraftRequest(peer=item["target"], message=item.get("text",""), no_webpage=True, entities=[]))
        return "Draft saved." if kind=="save_draft" else "Draft cleared."
    return None


async def run_action(obj):
    action = str(obj.get("action", ""))
    allowed_actions = {
        "chat", "clarify", "list_chats", "list_private", "list_groups", "list_channels",
        "connect_all_groups", "connect_all_chats", "connect_chat", "disconnect_chat",
        "disconnect_all", "list_connected", "add_auto_reply", "list_auto_replies",
        "delete_auto_reply", "enable_auto_reply", "disable_auto_reply", "edit_auto_reply"
    }
    if action not in allowed_actions:
        return "That feature is disabled. This assistant is focused on connected-chat automation."
    target_text = obj.get("target", "")
    if action in ("reply", "edit", "delete"):
        return await begin_message_picker(action, target_text)
    if action == "chat":
        return obj.get("reply", "Hello boss, how can I help you?")
    if action == "clarify":
        return obj.get("question", "Could you clarify what you want me to do?")
    if action in ("connect_all_groups", "connect_all_chats", "connect_chat", "disconnect_chat", "disconnect_all"):
        if action == "disconnect_all":
            db.execute("DELETE FROM automation_connections"); db.commit()
            return "Disconnected automation from all chats. Saved reply rules remain available."
        if action == "connect_chat" or action == "disconnect_chat":
            entity = await resolve(target_text)
            if action == "disconnect_chat":
                db.execute("DELETE FROM automation_connections WHERE peer=?", (peer_key(entity),)); db.commit()
                return f"Disconnected from {display_name(entity)}."
            kind = "group" if is_group_or_channel(entity) else "private"
            db.execute("INSERT OR REPLACE INTO automation_connections(peer,title,kind,connected_at) VALUES(?,?,?,?)",
                       (peer_key(entity), display_name(entity), kind, datetime.now(timezone.utc).isoformat()))
            db.commit()
            return f"Connected to {display_name(entity)} successfully. Its reply rules will run independently."
        added = 0
        async for dialog in account.iter_dialogs():
            entity = dialog.entity
            if action == "connect_all_groups" and not is_group_or_channel(entity):
                continue
            db.execute("INSERT OR REPLACE INTO automation_connections(peer,title,kind,connected_at) VALUES(?,?,?,?)",
                       (peer_key(entity), display_name(entity), "group" if is_group_or_channel(entity) else "private", datetime.now(timezone.utc).isoformat()))
            added += 1
        db.commit()
        label = "groups and channels" if action == "connect_all_groups" else "chats, groups, and channels"
        return f"Connected to {added} {label}. Automation is active simultaneously."
    if action == "list_connected":
        rows = db.execute("SELECT title,kind,peer FROM automation_connections ORDER BY kind,title").fetchall()
        if not rows:
            return "No chats are connected to automation yet."
        return "\\n\\n".join(f"{row['title']} | {row['kind']} | {row['peer']}" for row in rows)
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
        async for dialog in account.iter_dialogs(limit=60):
            when = dialog.date.strftime("%Y-%m-%d %H:%M") if dialog.date else "unknown"
            rows.append(f"{display_name(dialog.entity)} | {when}")
        return "\n\n".join(rows) or "No recent conversations."
    if action == "statistics":
        totals = {"Actions recorded": db.execute("SELECT COUNT(*) FROM action_log").fetchone()[0],
                  "Pending schedules": db.execute("SELECT COUNT(*) FROM scheduled WHERE status='pending'").fetchone()[0],
                  "Enabled automation rules": db.execute("SELECT COUNT(*) FROM auto_replies WHERE enabled=1").fetchone()[0],
                  "Automated replies sent": db.execute("SELECT COUNT(*) FROM automation_fires").fetchone()[0]}
        chats = groups = channels = 0
        async for d in account.iter_dialogs():
            chats += 1
            ent = d.entity
            if getattr(ent, "broadcast", False): channels += 1
            elif getattr(ent, "megagroup", False) or ent.__class__.__name__ == "Chat": groups += 1
        totals.update({"Chats": chats, "Groups": groups, "Channels": channels})
        return "\n".join(f"{k}: {v}" for k,v in totals.items())
    if action == "list_folders":
        result = await account(functions.messages.GetDialogFiltersRequest())
        return "\n\n".join(
            f"{getattr(getattr(f, 'title', None), 'text', 'Folder')} | ID: {getattr(f, 'id', '?')}"
            for f in getattr(result, "filters", [])) or "No custom folders were returned."
    if action in ("create_folder", "edit_folder", "delete_folder"):
        filters_result = await account(functions.messages.GetDialogFiltersRequest())
        filters = [x for x in getattr(filters_result, "filters", []) if getattr(x, "id", 0) > 1]
        if action == "create_folder":
            title = str(obj.get("folder_title", obj.get("text", ""))).strip()
            if not title:
                return "What should the new chat folder be called?"
            next_id = max([getattr(x, "id", 1) for x in filters] + [1]) + 1
            if next_id > 255:
                return "Telegram's custom folder limit has been reached."
            set_pending("create_folder", folder_id=next_id, folder_title=title)
            return f"Confirm creating the chat folder '{title}'? Reply yes or no."
        try:
            folder_id = int(obj.get("folder_id") or 0)
        except (TypeError, ValueError):
            return "Tell me the folder ID from your folder list."
        folder = next((x for x in filters if x.id == folder_id), None)
        if not folder:
            return "I couldn't find that custom folder ID."
        if action == "delete_folder":
            set_pending("delete_folder", folder_id=folder_id, folder_title=getattr(getattr(folder, "title", None), "text", "Folder"))
            return f"Confirm deleting the chat folder '{getattr(getattr(folder, 'title', None), 'text', 'Folder')}'? Chats themselves will not be deleted. Reply yes or no."
        title = str(obj.get("folder_title", obj.get("text", ""))).strip()
        if not title:
            return "What should the folder's new name be?"
        set_pending("edit_folder", folder_id=folder_id, folder_title=title)
        return f"Confirm renaming folder {folder_id} to '{title}'? Reply yes or no."
    if action in ("add_chat_to_folder", "remove_chat_from_folder"):
        try:
            folder_id = int(obj.get("folder_id") or 0)
        except (TypeError, ValueError):
            return "Tell me the folder ID from your folder list."
        result = await account(functions.messages.GetDialogFiltersRequest())
        folder = next((x for x in getattr(result, "filters", []) if getattr(x, "id", 0) == folder_id and folder_id > 1), None)
        if folder is None:
            return "I couldn't find that custom folder ID."
        entity = await resolve(target_text)
        peer = utils.get_input_peer(entity)
        included = list(getattr(folder, "include_peers", []) or [])
        excluded = list(getattr(folder, "exclude_peers", []) or [])
        def same_peer(item):
            return any(getattr(item, field, None) == getattr(peer, field, None)
                       for field in ("user_id", "chat_id", "channel_id")
                       if getattr(peer, field, None) is not None)
        if action == "add_chat_to_folder":
            included = [x for x in included if not same_peer(x)]
            included.append(peer)
            excluded = [x for x in excluded if not same_peer(x)]
        else:
            included = [x for x in included if not same_peer(x)]
            excluded = [x for x in excluded if not same_peer(x)]
        set_pending("update_folder_peers", folder_id=folder_id,
                    folder_title=getattr(getattr(folder, "title", None), "text", "Folder"),
                    include_peers=included, exclude_peers=excluded,
                    operation=action, chat_name=display_name(entity))
        verb = "add" if action == "add_chat_to_folder" else "remove"
        return f"Confirm {verb} {display_name(entity)} {'to' if verb == 'add' else 'from'} folder '{getattr(getattr(folder, 'title', None), 'text', 'Folder')}'? Reply yes or no."
    if action == "get_privacy":
        key_name = str(obj.get("privacy_key", obj.get("query", "last_seen"))).strip().casefold()
        privacy_keys = {
            "phone_number": types.InputPrivacyKeyPhoneNumber,
            "last_seen": types.InputPrivacyKeyStatusTimestamp,
            "profile_photo": types.InputPrivacyKeyProfilePhoto,
            "bio": types.InputPrivacyKeyAbout,
            "calls": types.InputPrivacyKeyPhoneCall,
            "forwards": types.InputPrivacyKeyForwards,
            "groups": types.InputPrivacyKeyChatInvite,
        }
        if key_name not in privacy_keys:
            return "Privacy categories: phone_number, last_seen, profile_photo, bio, calls, forwards, groups."
        result = await account(functions.account.GetPrivacyRequest(key=privacy_keys[key_name]()))
        rules = [type(x).__name__.replace("PrivacyValue", "") for x in getattr(result, "rules", [])]
        return f"Privacy for {key_name}: " + (", ".join(rules) if rules else "Telegram returned no rules.")
    if action == "set_privacy":
        key_name = str(obj.get("privacy_key", "")).strip().casefold()
        value_name = str(obj.get("privacy_value", "")).strip().casefold()
        allowed_keys = {
            "phone_number": types.InputPrivacyKeyPhoneNumber,
            "last_seen": types.InputPrivacyKeyStatusTimestamp,
            "profile_photo": types.InputPrivacyKeyProfilePhoto,
            "bio": types.InputPrivacyKeyAbout,
            "calls": types.InputPrivacyKeyPhoneCall,
            "forwards": types.InputPrivacyKeyForwards,
            "groups": types.InputPrivacyKeyChatInvite,
        }
        allowed_values = {
            "everyone": types.InputPrivacyValueAllowAll,
            "contacts": types.InputPrivacyValueAllowContacts,
            "nobody": types.InputPrivacyValueDisallowAll,
        }
        if key_name not in allowed_keys or value_name not in allowed_values:
            return "Specify a supported category (phone_number, last_seen, profile_photo, bio, calls, forwards, groups) and visibility (everyone, contacts, nobody)."
        set_pending("set_privacy", privacy_key=key_name, privacy_value=value_name)
        return f"Confirm setting {key_name} visibility to {value_name}? This changes your Telegram account privacy. Reply yes or no."
    if action == "list_stickers":
        result = await account(functions.messages.GetAllStickersRequest(hash=0))
        return "\n\n".join(
            f"{getattr(s, 'title', 'Sticker pack')} | {getattr(s, 'short_name', '')}"
            for s in getattr(result, "sets", [])[:100]) or "No sticker packs were returned."
    if action == "list_blocked":
        result = await account(functions.contacts.GetBlockedRequest(offset=0, limit=100))
        users = {u.id: u for u in getattr(result, "users", [])}
        rows = []
        for blocked in getattr(result, "blocked", []):
            user_id = getattr(getattr(blocked, "peer", None), "user_id", None)
            user = users.get(user_id)
            if user:
                rows.append(f"{display_name(user)} | ID: {user.id}" +
                            (f" | @{user.username}" if user.username else ""))
        return "\n\n".join(rows) or "No blocked users were returned."
    if action == "chat_info":
        entity = await resolve(target_text)
        info = [f"Name: {display_name(entity)}", f"Telegram ID: {entity.id}",
                f"Type: {entity.__class__.__name__}"]
        username = getattr(entity, "username", None)
        if username:
            info.append(f"Username: @{username}")
        async for dialog in account.iter_dialogs():
            if dialog.entity.id == entity.id and dialog.entity.__class__ is entity.__class__:
                info.extend([f"Unread messages: {dialog.unread_count}",
                             f"Pinned: {'yes' if dialog.pinned else 'no'}",
                             f"Folder ID: {getattr(dialog, 'folder_id', 0) or 0}"])
                if dialog.date:
                    info.append(f"Last activity: {dialog.date.strftime('%Y-%m-%d %H:%M')}")
                break
        if hasattr(entity, "participants_count"):
            info.append(f"Members/subscribers: {entity.participants_count}")
        return "\n".join(info)
    if action == "list_topics":
        entity = await resolve(target_text)
        if not (getattr(entity, "megagroup", False) and getattr(entity, "forum", False)):
            return "That group does not expose forum topics, or you do not have access to them."
        result = await account(functions.channels.GetForumTopicsRequest(
            channel=entity, offset_date=datetime.fromtimestamp(0, timezone.utc),
            offset_id=0, offset_topic=0, limit=100, q=None))
        rows = []
        for topic in getattr(result, "topics", []):
            rows.append(f"{topic.title} | Topic ID: {topic.id} | Root message: {topic.top_message} | {'closed' if getattr(topic, 'closed', False) else 'open'}")
        return "\\n\\n".join(rows) or "No forum topics were returned."
    if action == "profile":
        me = await account.get_me()
        full = await account(functions.users.GetFullUserRequest(me))
        about = getattr(full.full_user, "about", "") or ""
        return (f"Name: {display_name(me)}\nUsername: @{me.username or 'not set'}"
                f"\nPhone: {me.phone or 'not available'}\nID: {me.id}\nBio: {about or 'not set'}")
    if action == "save_contact":
        phone = re.sub(r"[\s()-]", "", str(obj.get("phone", "")))
        first = str(obj.get("first_name", "")).strip()
        if not re.fullmatch(r"\+?\d{7,16}", phone) or not first:
            return "Please provide a valid international phone number and the contact's first name."
        set_pending("save_contact", phone=phone, first_name=first,
                    last_name=str(obj.get("last_name", "")).strip())
        return f"Confirm saving {first} {obj.get('last_name', '')} ({phone}) to your Telegram contacts? Reply yes or no."
    if action in ("delete_contact", "rename_contact"):
        entity = await resolve(target_text)
        if action == "delete_contact":
            set_pending("delete_contact", target=entity)
            return f"Confirm removing {display_name(entity)} from your saved contacts? Reply yes or no."
        set_pending("rename_contact", target=entity,
                    first_name=str(obj.get("first_name", "")).strip(),
                    last_name=str(obj.get("last_name", "")).strip())
        return f"Confirm changing the saved contact name for {display_name(entity)}? Reply yes or no."
    if action == "history":
        entity = await resolve(target_text)
        messages = await account.get_messages(entity, limit=60)
        return "\n\n".join(format_message(m) for m in reversed(messages)) or "No messages found."
    if action == "search":
        entity = await resolve(target_text) if target_text else None
        query = str(obj.get("query", "")).strip()
        if not query:
            return "What words should I search for?"
        messages = await account.get_messages(entity, search=query, limit=40)
        return "\n\n".join(format_message(m) for m in messages) or "No matching messages."
    if action == "list_sessions":
        result = await account(functions.account.GetAuthorizationsRequest())
        rows = []
        for item in result.authorizations:
            rows.append(f"Device: {item.device_model or 'Unknown'} | Platform: {item.platform or 'Unknown'} | Current: {'yes' if item.current else 'no'} | Hash: {item.hash} | Active: {item.date_active}")
        return "\n\n".join(rows) or "No active sessions were returned."
    if action == "revoke_session":
        session_hash = str(obj.get("session_hash", "")).strip()
        if not session_hash.isdigit():
            return "Provide the numeric session hash shown in your session list."
        set_pending("revoke_session", session_hash=int(session_hash))
        return f"Confirm terminating Telegram session {session_hash}? Do not terminate the current session. Reply yes or no."
    if action == "profile_photo":
        path = await account.download_profile_photo("me")
        if not path:
            return "No profile photo is currently set."
        return f"Your profile photo was downloaded on the server as {os.path.basename(path)}."
    if action in ("set_profile", "set_username", "set_profile_photo", "delete_profile_photo"):
        if action == "set_profile":
            fields = {k: str(obj.get(k, "")).strip() for k in ("first_name", "last_name", "about")}
            if not any(fields.values()):
                return "Tell me the new first name, last name, or bio."
            set_pending("set_profile", **fields)
            return "Confirm updating the requested profile fields? Reply yes or no."
        if action == "set_username":
            username = str(obj.get("username", "")).strip().lstrip("@")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
                return "Enter a valid Telegram username (5–32 letters, numbers or underscores)."
            set_pending("set_username", username=username)
            return f"Confirm changing your username to @{username}? Reply yes or no."
        if action == "set_profile_photo":
            set_pending("await_profile_photo")
            return "Send the new profile photo here. I'll ask for confirmation before applying it."
        set_pending("delete_profile_photo")
        return "Confirm deleting your current Telegram profile photo? Reply yes or no."

    # Permission-aware selection for every implemented group/channel admin action.
    required_right = {
        "set_chat_title": "change_info", "set_chat_about": "change_info",
        "add_member": "invite_users", "invite_link": "invite_users",
        "remove_member": "ban_users", "restrict_member": "ban_users",
        "unrestrict_member": "ban_users", "promote_admin": "add_admins",
    }.get(action)
    if required_right:
        if target_text:
            entity = await resolve(target_text)
            if not is_group_or_channel(entity) or not has_admin_right(entity, required_right):
                return f"Your account does not have the '{required_right}' permission in that group or channel."
        else:
            chats = await eligible_admin_chats(required_right)
            if not chats:
                return f"I couldn't find any groups or channels where your account has the '{required_right}' permission."
            set_pending("select_admin_chat", action=action, candidates=chats, original_obj=obj)
            return (f"Choose the group or channel for this action. Only chats where your account has the '{required_right}' permission are shown:\\n\\n" +
                    admin_chat_choices(chats) + "\\n\\nReply with the number or exact chat name. Say cancel to stop.")

    # Name and description changes ask for the new value after chat selection.
    if action in ("set_chat_title", "set_chat_about"):
        if action == "set_chat_title":
            value = str(obj.get("text", obj.get("group_title", obj.get("channel_title", "")))).strip()
            if not value:
                set_pending("await_admin_value", action=action, target=entity)
                return f"What new name should I set for {display_name(entity)}?"
            set_pending("set_chat_title", target=entity, title=value)
            return f"Confirm changing the name of {display_name(entity)} to '{value}'? Reply yes or no."
        value = str(obj.get("about", obj.get("text", obj.get("description", "")))).strip()
        if not value:
            set_pending("await_admin_value", action=action, target=entity)
            return f"What new description should I set for {display_name(entity)}?"
        set_pending("set_chat_about", target=entity, about=value)
        return f"Confirm changing the description of {display_name(entity)}? Reply yes or no."

    if action == "unblock_user" and not str(target_text or "").strip():
        blocked_result = await account(functions.contacts.GetBlockedRequest(offset=0, limit=100))
        blocked_users = {
            int(u.id): u for u in (getattr(blocked_result, "users", []) or [])
            if isinstance(u, types.User) and getattr(u, "id", None)
        }
        blocked = []
        for row in getattr(blocked_result, "blocked", []) or []:
            peer = getattr(row, "peer", None)
            user_id = getattr(peer, "user_id", None)
            user = blocked_users.get(int(user_id)) if user_id else None
            if user is not None and not getattr(user, "deleted", False):
                blocked.append(user)
        if not blocked:
            return "You have no blocked users in the list Telegram returned."
        last_block = db.execute(
            "SELECT target FROM action_log WHERE action='block_user' AND result LIKE 'User blocked%' AND target<>'' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        previous = next(
            (u for u in blocked if last_block and str(u.id) == str(last_block["target"])),
            None
        )
        if previous:
            set_pending("unblock_user", target_user_id=int(previous.id),
                        target_label=display_name(previous))
            return f"Would you like me to unblock {display_name(previous)}? Reply yes or no."
        if len(blocked) == 1:
            user = blocked[0]
            set_pending("unblock_user", target_user_id=int(user.id),
                        target_label=display_name(user))
            return f"Would you like me to unblock {display_name(user)}? Reply yes or no."
        set_pending("select_unblock_user", candidates=blocked)
        return "Who would you like to unblock? Reply with a number or exact name:\n\n" + "\n\n".join(
            f"{i}. {display_name(u)} | ID: {u.id}" for i, u in enumerate(blocked, 1)
        )

    if action in ("send", "send_media", "send_voice", "send_video_note", "send_gif", "send_poll", "send_location", "send_contact", "vote_poll", "reply", "edit", "delete", "forward",
                  "pin_message", "unpin_message", "set_reaction", "clear_reaction",
                  "block_user", "unblock_user",
                  "download_media", "join", "leave", "mute", "unmute", "mark_read",
                  "mark_unread", "archive", "unarchive", "add_member", "remove_member",
                  "promote_admin", "restrict_member", "unrestrict_member", "set_chat_title", "set_chat_about", "invite_link", "list_invite_links", "revoke_invite_link", "set_slow_mode", "list_admin_log",
                  "list_participants", "list_admins", "pinned_messages", "message_link",
                  "save_message", "draft", "search_media", "unread_mentions", "list_saved_messages", "create_topic", "close_topic", "reopen_topic", "delete_topic_history"):
        entity = await resolve(target_text) if target_text and action not in ("save_message",) else None
        if action == "search_media":
            media_name = str(obj.get("media_type", obj.get("query", "photos"))).casefold().strip()
            media_filters = {
                "photo": types.InputMessagesFilterPhotos, "photos": types.InputMessagesFilterPhotos,
                "video": types.InputMessagesFilterVideo, "videos": types.InputMessagesFilterVideo,
                "file": types.InputMessagesFilterDocument, "files": types.InputMessagesFilterDocument,
                "document": types.InputMessagesFilterDocument, "voice": types.InputMessagesFilterVoice,
                "audio": types.InputMessagesFilterMusic, "music": types.InputMessagesFilterMusic,
                "gif": types.InputMessagesFilterGif, "gifs": types.InputMessagesFilterGif,
                "round video": types.InputMessagesFilterRoundVideo
            }
            filter_type = media_filters.get(media_name)
            if not filter_type:
                return "Media types: photos, videos, files, voice, audio, GIFs, round video."
            rows = []
            async for msg in account.iter_messages(entity, limit=50, filter=filter_type()):
                rows.append(format_message(msg))
            return "\n\n".join(rows) or f"No {media_name} messages found in {display_name(entity)}."
        if action == "unread_mentions":
            result = await account(functions.messages.GetUnreadMentionsRequest(
                peer=entity, offset_id=0, add_offset=0, limit=100, max_id=0, min_id=0))
            rows = [format_message(m) for m in getattr(result, "messages", [])]
            return "\n\n".join(rows) or f"No unread mentions in {display_name(entity)}."
        if action == "list_saved_messages":
            rows = [format_message(m) async for m in account.iter_messages("me", limit=100)]
            return "\n\n".join(rows) or "Your Saved Messages are empty."
        if action == "send":
            text_value = str(obj.get("text", "")).strip()
            if entity is None:
                set_pending("await_send_target", text=text_value,
                            topic_id=int(obj.get("topic_id") or 0))
                return "Who should I send the message to? Send a @username or Telegram chat link."
            if not text_value:
                set_pending("await_send_text", target=entity,
                            topic_id=int(obj.get("topic_id") or 0))
                return f"What message should I send to {display_name(entity)}?"
            set_pending("send", target=entity, text=text_value,
                        topic_id=int(obj.get("topic_id") or 0))
            return f"Confirm sending to {display_name(entity)}:\n\n{text_value}\n\nReply yes or no."
        if action in ("send_media", "send_voice", "send_video_note", "send_gif"):
            mode = {"send_voice":"voice", "send_video_note":"video_note", "send_gif":"gif"}.get(action, "file")
            set_pending("await_media", target=entity, caption=str(obj.get("text", "")), media_mode=mode)
            prompt = {"voice":"voice note", "video_note":"video note", "gif":"GIF", "file":"photo, video, audio or document"}[mode]
            return f"Attach the {prompt} to send to {display_name(entity)}."
        if action == "send_poll":
            question = str(obj.get("poll_question", "")).strip()
            options = obj.get("poll_options") or []
            if isinstance(options, str):
                options = [v.strip() for v in options.split("|") if v.strip()]
            options = [str(v).strip() for v in options if str(v).strip()]
            if not question or not 2 <= len(options) <= 10:
                return "A poll needs a question and between 2 and 10 answer options. Separate options with |."
            quiz = bool(obj.get("quiz", False))
            multiple = bool(obj.get("multiple_choice", False))
            correct = str(obj.get("correct_option", "")).strip()
            correct_index = next((i for i, value in enumerate(options) if value.casefold() == correct.casefold()), -1) if correct else -1
            if quiz and correct_index < 0:
                return "For a quiz poll, provide correct_option matching one answer exactly."
            set_pending("send_poll", target=entity, poll_question=question, poll_options=options, quiz=quiz, multiple_choice=multiple, correct_index=correct_index)
            return f"Confirm creating this poll in {display_name(entity)}?\\n\\n{question}\\n" + "\\n".join(f"• {v}" for v in options) + "\\n\\nReply yes or no."
        if action == "send_location":
            try:
                latitude, longitude = float(obj.get("latitude")), float(obj.get("longitude"))
            except (TypeError, ValueError):
                return "Provide the latitude and longitude for the location."
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                return "Those coordinates are outside the valid latitude/longitude range."
            set_pending("send_location", target=entity, latitude=latitude, longitude=longitude)
            return f"Confirm sharing these coordinates with {display_name(entity)}? Reply yes or no."
        if action == "send_contact":
            phone = re.sub(r"[\s()-]", "", str(obj.get("contact_phone", obj.get("phone", ""))))
            first = str(obj.get("contact_first_name", obj.get("first_name", ""))).strip()
            last = str(obj.get("contact_last_name", obj.get("last_name", ""))).strip()
            if not re.fullmatch(r"\+?\d{7,16}", phone) or not first:
                return "Provide the contact's international phone number and first name."
            set_pending("send_contact", target=entity, phone=phone, first_name=first, last_name=last)
            return f"Confirm sharing {first} {last} ({phone}) with {display_name(entity)}? Reply yes or no."
        if action == "vote_poll":
            message = await find_message(entity, obj)
            poll = getattr(getattr(message, "media", None), "poll", None)
            if not poll:
                return "That message is not a poll. Give me the poll message ID or a unique phrase."
            option_text = str(obj.get("poll_option", obj.get("text", ""))).strip().casefold()
            matches = [a for a in poll.answers if a.text.casefold() == option_text]
            if len(matches) != 1:
                return "Available poll options: " + ", ".join(a.text for a in poll.answers)
            set_pending("vote_poll", target=entity, message_id=message.id, poll_option=matches[0].option)
            return f"Confirm voting for '{matches[0].text}' in poll {message.id}? Reply yes or no."
        if action == "reply":
            message = await find_message(entity, obj)
            text_value = str(obj.get("text", "")).strip()
            if not text_value:
                return "What should the reply say?"
            sender = await message.get_sender()
            sender_id = getattr(message, "sender_id", None) if isinstance(sender, types.User) else None
            sender_name = display_name(sender) if sender else "the sender"
            reply_mode = str(obj.get("reply_mode", "")).strip().casefold()
            if reply_mode not in ("threaded", "new"):
                reply_mode = ""
            mention_value = obj.get("mention_sender")
            mention_sender = mention_value if isinstance(mention_value, bool) else None
            quote_value = obj.get("quote_original")
            quote_original = quote_value if isinstance(quote_value, bool) else None
            set_pending("reply_options", target=entity, message_id=message.id, text=text_value,
                        topic_id=int(obj.get("topic_id") or 0), reply_mode=reply_mode,
                        mention_sender=mention_sender, quote_original=quote_original,
                        source_message_text=str(getattr(message, "message", "") or ""),
                        sender_id=int(sender_id) if sender_id else 0,
                        sender_name=sender_name)
            if not reply_mode:
                return "Should I reply directly to the original message, or send a new standalone message? Reply 'directly' or 'new'."
            if mention_sender is None:
                return f"Should I tag/mention {sender_name} in the message? Reply yes or no."
            if quote_original is None:
                return "Should I include a quote of the original message above the reply? Reply yes or no."
            clear_pending()
            set_pending("reply", target=entity, message_id=message.id, text=text_value,
                        topic_id=int(obj.get("topic_id") or 0), reply_mode=reply_mode,
                        mention_sender=mention_sender, quote_original=quote_original,
                        source_message_text=str(getattr(message, "message", "") or ""),
                        sender_id=int(sender_id) if sender_id else 0,
                        sender_name=sender_name)
            return (f"Confirm sending this {'direct reply' if reply_mode == 'threaded' else 'new message'} "
                    f"to {display_name(entity)}?\n\n{text_value}\n\nReply yes or no.")
        if action in ("edit", "delete", "forward", "pin_message", "unpin_message",
                      "set_reaction", "clear_reaction", "download_media"):
            message = await find_message(entity, obj, require_out=(action == "edit"))
            if action == "edit":
                replacement = str(obj.get("text", "")).strip()
                if not replacement:
                    return "What should the edited message say?"
                set_pending("edit", target=entity, message_id=message.id, text=replacement)
                return "Confirm editing your selected message? Reply yes or no."
            if action == "delete":
                set_pending("delete", target=entity, message_id=message.id)
                return "Confirm deleting the selected message for everyone where Telegram allows? Reply yes or no."
            if action == "forward":
                source = entity
                destination = await resolve(obj.get("source"))
                set_pending("forward", target=destination, source=source, message_id=message.id)
                return f"Confirm forwarding message {message.id} to {display_name(destination)}? Reply yes or no."
            if action in ("pin_message", "unpin_message"):
                set_pending(action, target=entity, message_id=message.id)
                return f"Confirm {'pinning' if action == 'pin_message' else 'unpinning'} message {message.id}? Reply yes or no."
            if action in ("set_reaction", "clear_reaction"):
                reaction = str(obj.get("reaction", "")).strip()
                if action == "set_reaction" and not reaction:
                    return "Which reaction emoji should I use?"
                set_pending(action, target=entity, message_id=message.id, reaction=reaction)
                return f"Confirm changing the reaction on message {message.id}? Reply yes or no."
            path = await account.download_media(message)
            return f"Downloaded media: {os.path.basename(path)}" if path else "That message has no downloadable media."
        if action in ("block_user", "unblock_user"):
            set_pending(action, target=entity)
            return f"Confirm {'blocking' if action == 'block_user' else 'unblocking'} {display_name(entity)}? Reply yes or no."
        if action in ("archive", "unarchive"):
            await account.edit_folder(entity, folder=1 if action == "archive" else 0)
            log_action(action, display_name(entity))
            return f"{display_name(entity)} {'archived' if action == 'archive' else 'unarchived'}."
        if action in ("mark_read", "mark_unread"):
            if action == "mark_read":
                await account.send_read_acknowledge(entity)
                return f"Marked messages in {display_name(entity)} as read."
            await account.send_read_acknowledge(entity, max_id=0)
            return "Telegram may not allow marking a chat unread through this API; request sent."
        if action in ("mute", "unmute"):
            until = 2147483647 if action == "mute" else 0
            set_pending(action, target=entity, mute_until=until)
            return f"Confirm {'muting' if action == 'mute' else 'unmuting'} {display_name(entity)}? Reply yes or no."
        if action == "join":
            set_pending("join", target=entity)
            return f"Confirm joining {display_name(entity)}? Reply yes or no."
        if action == "leave":
            set_pending("leave", target=entity)
            return f"Confirm leaving {display_name(entity)}? Reply yes or no."
        if action == "add_member":
            member = await resolve(obj.get("member"))
            set_pending("add_member", target=entity, member=member)
            return f"Confirm adding {display_name(member)} to {display_name(entity)}? Reply yes or no."
        if action == "remove_member":
            member = await resolve(obj.get("member"))
            set_pending("remove_member", target=entity, member=member)
            return f"Confirm removing {display_name(member)} from {display_name(entity)}? Reply yes or no."
        if action in ("promote_admin", "restrict_member", "unrestrict_member"):
            member = await resolve(obj.get("member"))
            if action == "promote_admin":
                set_pending(action, target=entity, member=member)
                return f"Confirm promoting {display_name(member)} to admin in {display_name(entity)}? Reply yes or no."
            try:
                duration = max(0, min(31536000, int(obj.get("until_seconds") or 0)))
            except (TypeError, ValueError):
                duration = 0
            set_pending(action, target=entity, member=member, until_seconds=duration)
            return f"Confirm {'restricting' if action == 'restrict_member' else 'removing restrictions from'} {display_name(member)}? Reply yes or no."
        if action == "invite_link":
            result = await account(functions.messages.ExportChatInviteRequest(entity))
            return f"Invite link: {result.link}"
        if action == "list_invite_links":
            if not is_group_or_channel(entity):
                return "Invite links can only be managed for groups and channels."
            result = await account(functions.messages.GetExportedChatInvitesRequest(
                peer=entity, admin_id=types.InputUserSelf(), revoked=False,
                offset_date=None, offset_link="", limit=100))
            rows = []
            for invite in getattr(result, "invites", []):
                rows.append(f"{getattr(invite, 'link', 'Unknown link')} | uses: {getattr(invite, 'usage', 0)} | revoked: {getattr(invite, 'revoked', False)}")
            return "\n\n".join(rows) or "No active invite links were returned."
        if action == "revoke_invite_link":
            link = str(obj.get("invite_link", obj.get("text", ""))).strip()
            if not link:
                return "Provide the exact invite link to revoke."
            set_pending("revoke_invite_link", target=entity, invite_link=link)
            return f"Confirm revoking this invite link in {display_name(entity)}? Anyone using that link afterward will no longer be able to join. Reply yes or no."
        if action == "set_slow_mode":
            try:
                seconds = max(0, min(21600, int(obj.get("seconds", 0))))
            except (TypeError, ValueError):
                return "Provide slow mode in seconds (0 to 21600)."
            if not getattr(entity, "megagroup", False):
                return "Slow mode is available for supergroups, not broadcast channels or private chats."
            set_pending("set_slow_mode", target=entity, seconds=seconds)
            return f"Confirm setting slow mode in {display_name(entity)} to {seconds} seconds? Use 0 to disable. Reply yes or no."
        if action == "list_admin_log":
            if not (getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False)):
                return "Admin logs are available for supergroups and channels."
            result = await account(functions.channels.GetAdminLogRequest(
                channel=entity, q="", events_filter=None, admins=None,
                max_id=0, min_id=0, limit=50))
            rows = []
            for event in getattr(result, "events", []):
                actor = getattr(event, "user_id", "unknown")
                action_obj = getattr(event, "action", None)
                rows.append(f"{getattr(event, 'date', '')} | admin {actor} | {type(action_obj).__name__}")
            return "\n\n".join(rows) or "No administrator activity was returned."
        if action == "list_participants":
            rows = []
            async for person in account.iter_participants(entity, limit=200):
                rows.append(f"{display_name(person)} | ID: {person.id}" +
                            (f" | @{person.username}" if person.username else ""))
            return "\n\n".join(rows) or "No participants returned, or Telegram does not allow listing them."
        if action == "create_topic":
            title = str(obj.get("topic_title", obj.get("text", ""))).strip()
            if not title:
                return "What should the new topic be called?"
            if not (getattr(entity, "megagroup", False) and getattr(entity, "forum", False)):
                return "Topics can only be created in a forum-enabled supergroup."
            set_pending("create_topic", target=entity, topic_title=title)
            return f"Confirm creating topic '{title}' in {display_name(entity)}? Reply yes or no."
        if action in ("close_topic", "reopen_topic", "delete_topic_history"):
            try:
                topic_id = int(obj.get("topic_id") or obj.get("message_id") or 0)
            except (TypeError, ValueError):
                topic_id = 0
            if topic_id <= 0:
                return "Provide the topic ID shown by 'list topics'."
            kind = action
            verb = {"close_topic":"closing", "reopen_topic":"reopening", "delete_topic_history":"deleting the topic history for"}[kind]
            set_pending(kind, target=entity, topic_id=topic_id)
            return f"Confirm {verb} topic {topic_id} in {display_name(entity)}? Reply yes or no."
        if action == "list_admins":
            rows = []
            async for person in account.iter_participants(
                    entity, filter=types.ChannelParticipantsAdmins(), limit=200):
                rows.append(f"{display_name(person)} | ID: {person.id}" +
                            (f" | @{person.username}" if person.username else ""))
            return "\n\n".join(rows) or "No administrators returned, or Telegram does not expose this list."
        if action == "pinned_messages":
            messages = await account.get_messages(
                entity, limit=100, filter=types.InputMessagesFilterPinned())
            return "\n\n".join(format_message(m) for m in reversed(messages)) or "No pinned messages found."
        if action == "message_link":
            message = await find_message(entity, obj)
            username = getattr(entity, "username", None)
            if username:
                return f"Message link: https://t.me/{username}/{message.id}"
            return f"Message ID: {message.id}. Telegram does not expose a public link for this private chat."
        if action == "save_message":
            text_value = str(obj.get("text", "")).strip()
            if not text_value:
                return "What should I save to your Saved Messages?"
            set_pending("send", target="me", text=text_value)
            return f"Confirm saving this to Saved Messages?\n\n{text_value}\n\nReply yes or no."
        if action == "draft":
            text_value = str(obj.get("text", "")).strip()
            await account(functions.messages.SaveDraftRequest(peer=entity, message=text_value, no_webpage=True))
            return f"Draft saved for {display_name(entity)}."
    if action in ("create_group", "create_channel"):
        title = str(obj.get("group_title", obj.get("channel_title", obj.get("text", "")))).strip()
        if not title:
            return "What should the new group or channel be called?"
        member = str(obj.get("member", "")).strip()
        set_pending(action, title=title, member=member,
                    about=str(obj.get("description", obj.get("about", ""))).strip())
        return f"Confirm creating the {'group' if action == 'create_group' else 'channel'} named {title}? Reply yes or no."
    if action == "schedule":
        entity = await resolve(target_text)
        message = str(obj.get("text", "")).strip()
        raw_time = str(obj.get("schedule_at", "")).strip()
        if not message or not raw_time:
            return "Please specify both the message and the exact date and time."
        try:
            when = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if when.tzinfo is None:
                return "Include a timezone or UTC offset in the scheduled time."
            when = when.astimezone(timezone.utc)
        except ValueError:
            return "I couldn't understand that date and time. Please provide an exact date and time."
        if when.timestamp() <= datetime.now(timezone.utc).timestamp():
            return "That scheduled time is in the past."
        try:
            repeat_seconds = max(0, min(31536000, int(obj.get("repeat_seconds") or 0)))
        except (TypeError, ValueError):
            return "Repeat interval must be a number of seconds."
        cur = db.execute("INSERT INTO scheduled(peer,message,send_at,repeat_seconds) VALUES(?,?,?,?)",
                         (schedule_peer(entity), message, when.isoformat(), repeat_seconds))
        db.commit()
        repeat_label = f" Repeats every {repeat_seconds} seconds." if repeat_seconds else ""
        return f"Scheduled message #{cur.lastrowid} for {display_name(entity)} at {when.isoformat()} (UTC).{repeat_label}"
    if action == "list_scheduled":
        rows = db.execute("SELECT id,peer,message,send_at,status,repeat_seconds FROM scheduled WHERE status IN ('pending','failed') ORDER BY send_at").fetchall()
        return "\n\n".join(f"#{r['id']} | {r['peer']} | {r['send_at']} | {r['status']} | repeat={r['repeat_seconds']}s\n{r['message']}" for r in rows) or "No pending scheduled messages."
    if action == "edit_scheduled":
        rid = int(obj.get("scheduled_id") or 0)
        row = db.execute("SELECT * FROM scheduled WHERE id=? AND status='pending'", (rid,)).fetchone()
        if not row:
            return "I couldn't find that pending scheduled message."
        message = str(obj.get("text") or row["message"]).strip()
        raw_time = str(obj.get("schedule_at") or row["send_at"]).strip()
        try:
            when = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if when.tzinfo is None:
                return "Include a timezone or UTC offset in the scheduled time."
            when = when.astimezone(timezone.utc)
        except ValueError:
            return "I couldn't understand that date and time."
        if when <= datetime.now(timezone.utc):
            return "The new scheduled time must be in the future."
        repeat_seconds = row["repeat_seconds"] if "repeat_seconds" not in obj else max(0, min(31536000, int(obj["repeat_seconds"] or 0)))
        db.execute("UPDATE scheduled SET message=?,send_at=?,repeat_seconds=? WHERE id=? AND status='pending'",
                   (message, when.isoformat(), repeat_seconds, rid))
        db.commit()
        return f"Scheduled message #{rid} updated."
    if action == "cancel_scheduled":
        rid = int(obj.get("scheduled_id") or 0)
        cur = db.execute("UPDATE scheduled SET status='cancelled' WHERE id=? AND status='pending'", (rid,))
        db.commit()
        return "Scheduled message cancelled." if cur.rowcount else "I couldn't find that pending scheduled message."
    if action in ("add_auto_reply", "edit_auto_reply"):
        keyword = str(obj.get("keyword", "")).strip().casefold()
        reply = str(obj.get("text", obj.get("reply", ""))).strip()
        rid = int(obj.get("rule_id") or 0)
        first_only = 1 if obj.get("first_only") else 0
        any_terms = obj.get("triggers_any") or ([keyword] if keyword else [])
        all_terms = obj.get("triggers_all") or []
        if isinstance(any_terms, str): any_terms = [v.strip() for v in any_terms.split(",") if v.strip()]
        if isinstance(all_terms, str): all_terms = [v.strip() for v in all_terms.split(",") if v.strip()]
        conditions = {"any":[str(v).casefold() for v in any_terms],
                      "all":[str(v).casefold() for v in all_terms],
                      "require_number":bool(obj.get("require_number")),
                      "exact":bool(obj.get("exact_match"))}
        cooldown = max(30, min(86400, int(obj.get("cooldown_seconds") or 60)))
        target_input = obj.get("targets", obj.get("target"))
        scope_ids, scope_names = None, []
        if target_input is not None:
            raw_targets = target_input if isinstance(target_input, list) else [target_input]
            flattened = []
            for value in raw_targets:
                if isinstance(value, str):
                    flattened.extend([part.strip() for part in value.split(";") if part.strip()])
                elif value:
                    flattened.append(str(value).strip())
            all_scopes = {"all", "all groups", "all channels", "all groups and channels",
                          "all joined groups", "all joined channels", "all joined groups and channels",
                          "every group", "every channel", "every group and channel"}
            if not flattened:
                return "I couldn't read the target chat. Send a group/channel name or public t.me link."
            if len(flattened) == 1 and flattened[0].casefold() not in all_scopes:
                scope_ids, joined = [], {}
                async for dialog in account.iter_dialogs():
                    if is_group_or_channel(dialog.entity):
                        joined[peer_key(dialog.entity)] = dialog.entity
                for target_value in flattened:
                    entity = await resolve(target_value)
                    if not (is_group_or_channel(entity) or isinstance(entity, types.User)):
                        raise ValueError(f"{display_name(entity)} is not a supported group, channel, or private chat.")
                    key = peer_key(entity)
                    if key not in joined:
                        raise ValueError(f"{display_name(entity)} is not among your existing chats. Open or join it first, then create the rule.")
                    if key not in scope_ids:
                        scope_ids.append(key)
                        scope_names.append(display_name(entity))
            elif any(value.casefold() in all_scopes for value in flattened):
                scope_ids = []
            else:
                scope_ids, joined = [], {}
                async for dialog in account.iter_dialogs():
                    if is_group_or_channel(dialog.entity):
                        joined[peer_key(dialog.entity)] = dialog.entity
                for target_value in flattened:
                    entity = await resolve(target_value)
                    if not is_group_or_channel(entity):
                        raise ValueError(f"{display_name(entity)} is not a group or channel. Automation targets must be groups/channels.")
                    key = peer_key(entity)
                    if key not in joined:
                        raise ValueError(f"{display_name(entity)} is not among your joined chats. Join it first, then create the rule.")
                    if key not in scope_ids:
                        scope_ids.append(key)
                        scope_names.append(display_name(entity))
        if action == "add_auto_reply":
            if not (conditions["any"] or conditions["all"] or conditions["require_number"]) or not reply:
                return "Describe a trigger condition and provide the exact reply."
            stored_keyword = keyword or " | ".join(conditions["any"] + conditions["all"]) or "[condition]"
            set_pending("create_auto_reply", keyword=stored_keyword, reply=reply,
                        first_only=first_only, scope_json=json.dumps(scope_ids or []),
                        conditions_json=json.dumps(conditions), cooldown_seconds=cooldown,
                        scope_label=", ".join(scope_names) if scope_names else "all joined groups/channels")
            return ("Confirm automatic reply rule?\\n"
                    f"Where: {', '.join(scope_names) if scope_names else 'all joined groups/channels'}\\n"
                    f"When: {', '.join(conditions['any']) or 'no any-trigger'}"
                    f"{' AND ' + ', '.join(conditions['all']) if conditions['all'] else ''}"
                    f"{' AND a number is present' if conditions['require_number'] else ''}\\n"
                    f"Reply: {reply}\\nCooldown: {cooldown}s. Reply yes or cancel.")
        fields, values = [], []
        if keyword:
            fields.append("keyword=?"); values.append(keyword)
        if reply:
            fields.append("reply=?"); values.append(reply)
        if "first_only" in obj:
            fields.append("first_only=?"); values.append(first_only)
        if target_input is not None:
            fields.append("scope_json=?"); values.append(json.dumps(scope_ids or []))
            fields.append("peer=?"); values.append("")
        if any(k in obj for k in ("triggers_any","triggers_all","require_number","exact_match")):
            fields.append("conditions_json=?"); values.append(json.dumps(conditions))
        if "cooldown_seconds" in obj:
            fields.append("cooldown_seconds=?"); values.append(cooldown)
        if not fields:
            return "Provide a new keyword, reply, target, or first-message setting."
        values.append(rid)
        cur = db.execute("UPDATE auto_replies SET " + ",".join(fields) + " WHERE id=?", values)
        db.commit()
        return "Automatic reply updated." if cur.rowcount else "I couldn't find that rule."
    if action == "list_auto_replies":
        rows = db.execute("SELECT * FROM auto_replies ORDER BY id").fetchall()
        formatted = []
        chat_names = {}
        async for dialog in account.iter_dialogs():
            if is_group_or_channel(dialog.entity):
                chat_names[peer_key(dialog.entity)] = display_name(dialog.entity)
        for r in rows:
            try:
                scope = json.loads(r["scope_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                scope = []
            target_label = ", ".join(chat_names.get(str(v), str(v)) for v in scope) if scope else (str(r["peer"] or "") or "all joined groups/channels")
            formatted.append(
                f"#{r['id']} | {'ON' if r['enabled'] else 'OFF'} | first-only: {'yes' if r['first_only'] else 'no'}"
                f"\\nTarget(s): {target_label}\\nTrigger: {r['keyword']}\\nReply: {r['reply']}"
            )
        return "\\n\\n".join(formatted) or "No automatic replies configured."
    if action == "delete_auto_reply":
        rid = int(obj.get("rule_id") or 0)
        cur = db.execute("DELETE FROM auto_replies WHERE id=?", (rid,))
        db.commit()
        return "Automatic reply deleted." if cur.rowcount else "I couldn't find that rule."
    if action in ("enable_auto_reply", "disable_auto_reply"):
        rid = int(obj.get("rule_id") or 0)
        enabled = int(action == "enable_auto_reply")
        cur = db.execute("UPDATE auto_replies SET enabled=? WHERE id=?", (enabled, rid))
        db.commit()
        return ("Automatic reply enabled." if enabled else "Automatic reply disabled.") if cur.rowcount else "I couldn't find that rule."
    extra = await extended_run_action(obj)
    if extra is not None:
        return extra
    return "I couldn't identify that request. Please describe it in ordinary language."


async def execute_confirmed(item):
    kind = item["kind"]
    if kind == "create_auto_reply":
        cur = db.execute(
            "INSERT INTO auto_replies(keyword,reply,first_only,peer,conditions_json,cooldown_seconds,scope_json) VALUES(?,?,?,?,?,?,?)",
            (item["keyword"], item["reply"], item["first_only"], "",
             item["conditions_json"], item["cooldown_seconds"], item["scope_json"])
        )
        db.commit()
        return f"Automatic reply rule #{cur.lastrowid} created for {item['scope_label']}."
    if kind == "create_folder":
        folder = types.DialogFilter(
            id=item["folder_id"],
            title=types.TextWithEntities(text=item["folder_title"], entities=[]),
            pinned_peers=[], include_peers=[], exclude_peers=[]
        )
        await account(functions.messages.UpdateDialogFilterRequest(id=item["folder_id"], filter=folder))
        return f"Chat folder '{item['folder_title']}' created."
    if kind == "edit_folder":
        result = await account(functions.messages.GetDialogFiltersRequest())
        folder = next((x for x in getattr(result, "filters", []) if getattr(x, "id", None) == item["folder_id"]), None)
        if not folder:
            raise ValueError("That chat folder no longer exists.")
        folder.title = types.TextWithEntities(text=item["folder_title"], entities=[])
        await account(functions.messages.UpdateDialogFilterRequest(id=item["folder_id"], filter=folder))
        return f"Chat folder renamed to '{item['folder_title']}'."
    if kind == "delete_folder":
        await account(functions.messages.UpdateDialogFilterRequest(id=item["folder_id"], filter=None))
        return f"Chat folder '{item['folder_title']}' deleted. Your chats were not deleted."
    if kind == "update_folder_peers":
        result = await account(functions.messages.GetDialogFiltersRequest())
        folder = next((x for x in getattr(result, "filters", []) if getattr(x, "id", None) == item["folder_id"]), None)
        if folder is None:
            raise ValueError("That chat folder no longer exists.")
        folder.include_peers = item["include_peers"]
        folder.exclude_peers = item["exclude_peers"]
        await account(functions.messages.UpdateDialogFilterRequest(id=item["folder_id"], filter=folder))
        verb = "added to" if item["operation"] == "add_chat_to_folder" else "removed from"
        return f"{item['chat_name']} {verb} folder '{item['folder_title']}'."
    if kind == "set_privacy":
        key_map = {
            "phone_number": types.InputPrivacyKeyPhoneNumber,
            "last_seen": types.InputPrivacyKeyStatusTimestamp,
            "profile_photo": types.InputPrivacyKeyProfilePhoto,
            "bio": types.InputPrivacyKeyAbout,
            "calls": types.InputPrivacyKeyPhoneCall,
            "forwards": types.InputPrivacyKeyForwards,
            "groups": types.InputPrivacyKeyChatInvite,
        }
        value_map = {
            "everyone": types.InputPrivacyValueAllowAll,
            "contacts": types.InputPrivacyValueAllowContacts,
            "nobody": types.InputPrivacyValueDisallowAll,
        }
        await account(functions.account.SetPrivacyRequest(
            key=key_map[item["privacy_key"]](),
            rules=[value_map[item["privacy_value"]]()
            ]
        ))
        return f"Privacy updated: {item['privacy_key']} is now visible to {item['privacy_value']}."
    if kind == "revoke_invite_link":
        await account(functions.messages.DeleteExportedChatInviteRequest(
            peer=item["target"], link=item["invite_link"]))
        return "Invite link revoked."
    if kind == "set_slow_mode":
        await account(functions.channels.ToggleSlowModeRequest(
            channel=item["target"], seconds=item["seconds"]))
        return "Slow mode updated."
    if kind == "send":
        kwargs = {"reply_to": item["topic_id"]} if item.get("topic_id") else {}
        await account.send_message(item["target"], item["text"], **kwargs)
        return "Message sent."
    if kind == "send_poll":
        answers = [types.PollAnswer(text=value, option=bytes([i])) for i, value in enumerate(item["poll_options"])]
        poll = types.Poll(id=utils.generate_random_long(), question=types.TextWithEntities(text=item["poll_question"], entities=[]), answers=answers, public_voters=False, multiple_choice=bool(item.get("multiple_choice", False)), quiz=bool(item.get("quiz", False)))
        media_kwargs = {"poll": poll}
        if item.get("quiz"):
            media_kwargs["correct_answers"] = [bytes([int(item["correct_index"])])]
        media = types.InputMediaPoll(**media_kwargs)
        await account(functions.messages.SendMediaRequest(peer=item["target"], media=media, message="", random_id=utils.generate_random_long()))
        return "Poll created."
    if kind == "send_location":
        media = types.InputMediaGeoPoint(geo_point=types.InputGeoPoint(lat=item["latitude"], long=item["longitude"]))
        await account(functions.messages.SendMediaRequest(peer=item["target"], media=media, message="", random_id=utils.generate_random_long()))
        return "Location shared."
    if kind == "send_contact":
        media = types.InputMediaContact(phone_number=item["phone"], first_name=item["first_name"], last_name=item.get("last_name", ""), vcard="")
        await account(functions.messages.SendMediaRequest(peer=item["target"], media=media, message="", random_id=utils.generate_random_long()))
        return "Contact shared."
    if kind == "vote_poll":
        await account(functions.messages.SendVoteRequest(peer=item["target"], msg_id=item["message_id"], options=[item["poll_option"]]))
        return "Poll vote submitted."
    if kind == "reply":
        text_value = str(item["text"])
        quote_text = str(item.get("source_message_text") or "").strip()
        if item.get("quote_original") and quote_text:
            quote_text = quote_text[:700]
            text_value = f"“{quote_text}”\\n\\n{text_value}"
        entities = []
        if item.get("mention_sender") and item.get("sender_id"):
            mention_name = str(item.get("sender_name") or "sender")
            mention_text = "@" + mention_name
            # Telegram entity offsets are UTF-16 code units, not Python code points.
            mention_length = len(mention_text.encode("utf-16-le")) // 2
            text_value = mention_text + " " + text_value
            entities.append(types.MessageEntityMentionName(
                offset=0, length=mention_length, user_id=int(item["sender_id"])))
        kwargs = {}
        if item.get("reply_mode") == "threaded":
            kwargs["reply_to"] = item.get("message_id") or item.get("topic_id")
        if entities:
            kwargs["formatting_entities"] = entities
        await account.send_message(item["target"], text_value, **kwargs)
        return "Reply sent." if item.get("reply_mode") == "threaded" else "New message sent."
    if kind == "edit":
        await account.edit_message(item["target"], item["message_id"], item["text"])
        return "Your message was edited."
    if kind == "delete":
        await account.delete_messages(item["target"], [item["message_id"]], revoke=True)
        return "Delete request completed where Telegram permits."
    if kind == "forward":
        await account.forward_messages(item["target"], item["message_id"], item["source"])
        return "Message forwarded."
    if kind == "block_user":
        await account(functions.contacts.BlockRequest(item["target"]))
        return "User blocked."
    if kind == "unblock_user":
        user_id = item.get("target_user_id")
        if not user_id:
            # Backward compatibility for a pending action created by an older version.
            old_target = item.get("target")
            user_id = getattr(old_target, "id", None)
        if not user_id:
            raise ValueError("No valid Telegram user was selected. Nothing was unblocked.")
        user = await account.get_entity(int(user_id))
        if not isinstance(user, types.User) or not getattr(user, "id", None):
            raise ValueError("Telegram could not resolve the selected blocked user. Nothing was unblocked.")
        input_user = await account.get_input_entity(user)
        await account(functions.contacts.UnblockRequest(id=input_user))
        return f"User unblocked: {display_name(user)}."
    if kind == "join":
        await account(functions.channels.JoinChannelRequest(item["target"]))
        return "Join request completed."
    if kind == "leave":
        entity = item["target"]
        if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False):
            await account(functions.channels.LeaveChannelRequest(entity))
        else:
            await account.delete_dialog(entity)
        return "You left the selected conversation."
    if kind == "block_user":
        await account(functions.contacts.BlockRequest(item["target"]))
        return "User blocked."
    if kind == "unblock_user":
        user_id = item.get("target_user_id")
        if not user_id:
            old_target = item.get("target")
            user_id = getattr(old_target, "id", None)
        if not user_id:
            raise ValueError("No valid Telegram user was selected. Nothing was unblocked.")
        user = await account.get_entity(int(user_id))
        if not isinstance(user, types.User) or not getattr(user, "id", None):
            raise ValueError("Telegram could not resolve the selected blocked user. Nothing was unblocked.")
        input_user = await account.get_input_entity(user)
        await account(functions.contacts.UnblockRequest(id=input_user))
        return f"User unblocked: {display_name(user)}."
    if kind == "pin_message":
        await account.pin_message(item["target"], item["message_id"])
        return "Message pinned where Telegram permits."
    if kind == "unpin_message":
        await account.unpin_message(item["target"], item["message_id"])
        return "Message unpinned where Telegram permits."
    if kind in ("set_reaction", "clear_reaction"):
        reactions = [types.ReactionEmoji(emoticon=item["reaction"])] if kind == "set_reaction" else []
        await account(functions.messages.SendReactionRequest(peer=item["target"], msg_id=item["message_id"], reaction=reactions))
        return "Reaction updated."
    if kind == "mute":
        await account(functions.account.UpdateNotifySettingsRequest(peer=item["target"], settings=types.InputPeerNotifySettings(mute_until=item["mute_until"])))
        return "Chat muted."
    if kind == "unmute":
        await account(functions.account.UpdateNotifySettingsRequest(peer=item["target"], settings=types.InputPeerNotifySettings(mute_until=0)))
        return "Chat unmuted."
    if kind == "set_profile":
        me = await account.get_me()
        full = await account(functions.users.GetFullUserRequest(me))
        await account(functions.account.UpdateProfileRequest(
            first_name=item["first_name"] or me.first_name or "",
            last_name=item["last_name"] if item["last_name"] else (me.last_name or ""),
            about=item["about"] if item["about"] else (getattr(full.full_user, "about", "") or "")
        ))
        return "Profile updated."
    if kind == "set_username":
        await account(functions.account.UpdateUsernameRequest(item["username"]))
        return "Username updated."
    if kind == "delete_profile_photo":
        photos = await account.get_profile_photos("me", limit=1)
        if photos:
            await account(functions.photos.DeletePhotosRequest(id=[photos[0]]))
        return "Profile photo deleted."
    if kind == "set_profile_photo":
        path = item["path"]
        await account(functions.photos.UploadProfilePhotoRequest(file=await account.upload_file(path)))
        return "Profile photo updated."
    if kind == "revoke_session":
        await account(functions.account.ResetAuthorizationRequest(hash=item["session_hash"]))
        return "Session termination request completed."
    if kind == "save_contact":
        request = types.InputPhoneContact(client_id=0, phone=item["phone"],
                                    first_name=item["first_name"], last_name=item["last_name"])
        result = await account(functions.contacts.ImportContactsRequest([request]))
        return "Contact saved." if result.users else "Telegram did not add that number."
    if kind == "delete_contact":
        await account(functions.contacts.DeleteContactsRequest(id=[item["target"]]))
        return "Contact removed."
    if kind == "rename_contact":
        await account(functions.contacts.EditContactRequest(id=item["target"],
                                         first_name=item["first_name"],
                                         last_name=item["last_name"]))
        return "Contact name updated."
    if kind == "create_topic":
        result = await account(functions.channels.CreateForumTopicRequest(
            channel=item["target"], title=item["topic_title"],
            random_id=utils.generate_random_long()))
        topic = getattr(result, "updates", None)
        return f"Topic '{item['topic_title']}' creation request completed. Check 'list topics' for its ID."
    if kind in ("close_topic", "reopen_topic"):
        await account(functions.channels.EditForumTopicRequest(
            channel=item["target"], topic_id=item["topic_id"],
            closed=(kind == "close_topic")))
        return "Topic closed." if kind == "close_topic" else "Topic reopened."
    if kind == "delete_topic_history":
        await account(functions.channels.DeleteTopicHistoryRequest(
            channel=item["target"], top_msg_id=item["topic_id"]))
        return "Topic history deletion request completed."
    if kind == "send_media":
        mode = item.get("media_mode", "file")
        kwargs = {"caption": item.get("caption", "")}
        if mode == "voice":
            kwargs["voice_note"] = True
        elif mode == "video_note":
            kwargs["video_note"] = True
        elif mode == "gif":
            kwargs["force_document"] = False
        elif mode == "sticker":
            kwargs["force_document"] = False
        await account.send_file(item["target"], item["path"], **kwargs)
        return {"voice":"Voice note sent.", "video_note":"Video note sent.", "gif":"GIF sent."}.get(mode, "Media sent.")
    if kind == "add_member":
        entity, member = item["target"], item["member"]
        if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False):
            await account(functions.channels.InviteToChannelRequest(entity, [member]))
        else:
            await account(functions.messages.AddChatUserRequest(entity, member, fwd_limit=50))
        return "Member added where Telegram permissions allow."
    if kind == "remove_member":
        entity, member = item["target"], item["member"]
        if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False):
            await account(functions.channels.EditBannedRequest(entity, member, types.ChatBannedRights(until_date=None, view_messages=True)))
        else:
            await account(functions.messages.DeleteChatUserRequest(entity, member))
        return "Member removed where Telegram permissions allow."
    if kind in ("restrict_member", "unrestrict_member"):
        if kind == "unrestrict_member":
            rights = types.ChatBannedRights(until_date=None, view_messages=False, send_messages=False, send_media=False, send_stickers=False, send_gifs=False, send_games=False, send_inline=False, embed_links=False)
        else:
            until = datetime.now(timezone.utc) + __import__("datetime").timedelta(seconds=item.get("until_seconds", 0)) if item.get("until_seconds") else None
            rights = types.ChatBannedRights(until_date=until, view_messages=False, send_messages=True, send_media=True, send_stickers=True, send_gifs=True, send_games=True, send_inline=True, embed_links=True)
        await account(functions.channels.EditBannedRequest(item["target"], item["member"], rights))
        return "Member restrictions updated where Telegram permissions allow."
    if kind == "promote_admin":
        rights = types.ChatAdminRights(
            change_info=True, post_messages=True, edit_messages=True, delete_messages=True,
            ban_users=True, invite_users=True, pin_messages=True, add_admins=False,
            manage_call=True, anonymous=False, manage_topics=True
        )
        await account(functions.channels.EditAdminRequest(item["target"], item["member"], rights, rank="Admin"))
        return "Admin promotion request completed where permissions allow."
    if kind == "set_chat_title":
        entity = item["target"]
        if not is_group_or_channel(entity) or not has_admin_right(entity, "change_info"):
            raise PermissionError("Your account no longer has permission to change this chat's name.")
        if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False):
            await account(functions.channels.EditTitleRequest(entity, item["title"]))
        else:
            await account(functions.messages.EditChatTitleRequest(entity, item["title"]))
        return f"Name changed successfully: {display_name(entity)}."
    if kind == "set_chat_about":
        entity = item["target"]
        if not is_group_or_channel(entity) or not has_admin_right(entity, "change_info"):
            raise PermissionError("Your account no longer has permission to change this chat's description.")
        await account(functions.messages.EditChatAboutRequest(peer=entity, about=item["about"]))
        return f"Description updated successfully for {display_name(entity)}."
    if kind in ("create_group", "create_channel"):
        if kind == "create_channel":
            result = await account(functions.channels.CreateChannelRequest(title=item["title"], about=item["about"],
                                                        broadcast=True, megagroup=False))
            return f"Channel created: {display_name(result.chats[0])}"
        if not item["member"]:
            return "To create a Telegram group, provide at least one existing Telegram username or contact."
        member = await resolve(item["member"])
        result = await account(functions.messages.CreateChatRequest(users=[member], title=item["title"]))
        return f"Group created: {display_name(result.chats[0])}"
    extra = await extended_execute_confirmed(item)
    if extra is not None:
        return extra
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
                    db.execute("UPDATE scheduled SET status='processing' WHERE id=? AND status='pending'", (row["id"],))
                    db.commit()
                    try:
                        peer = row["peer"]
                        entity = await account.get_entity(peer if peer.startswith("@") else int(peer))
                        await account.send_message(entity, row["message"])
                        if int(row["repeat_seconds"] or 0) > 0:
                            next_run = datetime.now(timezone.utc) + __import__("datetime").timedelta(seconds=int(row["repeat_seconds"]))
                            db.execute("UPDATE scheduled SET status='pending',send_at=? WHERE id=?",
                                       (next_run.isoformat(), row["id"]))
                        else:
                            db.execute("UPDATE scheduled SET status='sent' WHERE id=?", (row["id"],))
                        log_action("scheduled_send", peer, "sent")
                    except Exception as exc:
                        log.exception("Scheduled message %s failed", row["id"])
                        db.execute("UPDATE scheduled SET status='failed' WHERE id=?", (row["id"],))
                        log_action("scheduled_send", row["peer"], str(exc))
                    db.commit()
        except Exception:
            log.exception("Scheduler loop error")
        await asyncio.sleep(10)


async def groq_describe_image(path, prompt="Describe this image and read any visible text."):
    """Analyze an owner-supplied image using Groq's vision-capable chat endpoint."""
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured.")
    with open(path, "rb") as handle:
        encoded = base64.b64encode(handle.read()).decode("ascii")
    ext = os.path.splitext(path)[1].lower()
    mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"
    body = {
        "model": GROQ_VISION_MODEL,
        "temperature": 0.2,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt[:3000]},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}
            ]
        }]
    }
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer " + GROQ_API_KEY},
            json=body
        ) as response:
            data = await response.json()
            if response.status >= 400:
                log.error("Groq vision error %s: %s", response.status, data)
                raise RuntimeError("Image understanding failed. Check GROQ_VISION_MODEL and your Groq model access.")
            return str(data["choices"][0]["message"]["content"]).strip()


async def groq_speak(text_value, voice="autumn"):
    """Generate a voice response using Groq's speech endpoint."""
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured.")
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.groq.com/openai/v1/audio/speech",
            headers={"Authorization": "Bearer " + GROQ_API_KEY},
            json={"model": GROQ_TTS_MODEL, "input": text_value[:4000],
                  "voice": voice, "response_format": "mp3"}
        ) as response:
            if response.status >= 400:
                detail = await response.text()
                log.error("Groq TTS error %s: %s", response.status, detail[:1000])
                raise RuntimeError("Groq voice generation is unavailable for the configured model/account.")
            audio_bytes = await response.read()
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
    try:
        handle.write(audio_bytes)
        handle.close()
        return handle.name
    except Exception:
        handle.close()
        try: os.unlink(handle.name)
        except OSError: pass
        raise


async def translate_to_english(text_value):
    """Translate text into English using the configured Groq model."""
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured for translation.")
    body = {
        "model": GROQ_MODEL, "temperature": 0,
        "messages": [
            {"role": "system", "content": "Translate the user's text into natural English. If it is already English, return it unchanged. Preserve names, numbers, URLs, formatting and meaning. Return only the translation."},
            {"role": "user", "content": text_value[:12000]}
        ]
    }
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post("https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer " + GROQ_API_KEY}, json=body) as response:
            data = await response.json()
            if response.status >= 400:
                raise RuntimeError("Groq translation request failed.")
            return str(data["choices"][0]["message"]["content"]).strip()


async def translation_command(event):
    """Handle outgoing translate/stop translate commands in any personal-account chat."""
    try:
        if not event.out or not event.raw_text:
            return
        command = event.raw_text.strip().casefold()
        if command not in ("translate", "stop translate"):
            return
        peer = str(event.chat_id)
        chat = await event.get_chat()
        title = display_name(chat)
        if command == "stop translate":
            db.execute("DELETE FROM translation_chats WHERE peer=?", (peer,))
            db.commit()
            await account.send_message("me", f"English translation stopped for: {title}")
            return
        db.execute("INSERT OR REPLACE INTO translation_chats(peer,title,enabled_at) VALUES(?,?,?)",
                   (peer, title, datetime.now(timezone.utc).isoformat()))
        db.commit()
        await account.send_message("me", f"English translation enabled for: {title}. Translating recent messages now.")
        history = []
        async for msg in account.iter_messages(chat, limit=30, reverse=True):
            if msg.id == event.id or not (msg.raw_text or "").strip():
                continue
            history.append(f"{msg.date.strftime('%Y-%m-%d %H:%M')} | {msg.raw_text}")
        if history:
            translated = await translate_to_english("\n\n".join(history))
            await account.send_message("me", f"English translations — {title}\n\n{translated[:12000]}")
        else:
            await account.send_message("me", f"No recent text messages to translate in {title}.")
    except Exception:
        log.exception("Translation command failed")
        try:
            await account.send_message("me", "I couldn't complete translation for that chat. Please try again.")
        except Exception:
            pass


async def inbound_auto_reply(event):
    """Monitor translated chats and configured automation rules."""
    try:
        if event.out or not event.raw_text:
            return
        peer = str(event.chat_id)
        translation = db.execute("SELECT title FROM translation_chats WHERE peer=?", (peer,)).fetchone()
        if translation:
            try:
                translated = await translate_to_english(event.raw_text)
                await account.send_message("me", f"English translation — {translation['title']}\n\n{translated}")
            except Exception:
                log.exception("Incoming message translation failed")
        chat = await event.get_chat()
        peer = str(event.chat_id)
        connected = db.execute("SELECT 1 FROM automation_connections WHERE peer=?", (peer,)).fetchone()
        if not connected:
            return
        username = str(getattr(chat, "username", "") or "").casefold()
        body = event.raw_text.casefold()
        rows = db.execute("SELECT * FROM auto_replies WHERE enabled=1 ORDER BY id").fetchall()
        seen = db.execute("SELECT 1 FROM auto_reply_seen WHERE peer=?", (peer,)).fetchone()
        if not seen:
            db.execute("INSERT OR IGNORE INTO auto_reply_seen(peer,first_seen) VALUES(?,?)",
                       (peer, datetime.now(timezone.utc).isoformat()))
            db.commit()
        for rule in rows:
            try:
                scoped_ids = json.loads(rule["scope_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                scoped_ids = []
            scope = str(rule["peer"] or "").casefold()
            # Canonical peer IDs support one rule targeting several chats.
            # Existing username/ID-based rules remain supported.
            if scoped_ids and peer not in [str(value) for value in scoped_ids]:
                continue
            if not scoped_ids and scope and scope not in (peer.casefold(), username, "@" + username):
                continue
            try:
                cond = json.loads(rule["conditions_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                cond = {"any":[rule["keyword"]], "all":[]}
            any_terms, all_terms = cond.get("any") or [], cond.get("all") or []
            exact = bool(cond.get("exact"))
            def trigger_matches(term):
                term = str(term).casefold().strip()
                if not term:
                    return False
                if exact:
                    return body == term
                if re.fullmatch(r"[\\w]+", term, flags=re.UNICODE):
                    return bool(re.search(r"(?<!\\w)" + re.escape(term) + r"(?!\\w)", body, flags=re.UNICODE))
                return term in body
            any_ok = not any_terms or any(trigger_matches(t) for t in any_terms)
            all_ok = all(trigger_matches(t) for t in all_terms)
            number_ok = not cond.get("require_number") or bool(re.search(r"(?<!\w)\d+(?!\w)", body))
            if not (any_ok and all_ok and number_ok):
                continue
            if rule["first_only"]:
                already_replied = db.execute(
                    "SELECT 1 FROM automation_fires WHERE rule_id=? AND message_key LIKE ? LIMIT 1",
                    (rule["id"], peer + ":%")).fetchone()
                if already_replied:
                    continue
            message_key = f"{peer}:{event.id}"
            cur = db.execute("INSERT OR IGNORE INTO automation_fires(rule_id,message_key,fired_at) VALUES(?,?,?)",
                             (rule["id"], message_key, datetime.now(timezone.utc).isoformat()))
            if cur.rowcount == 0:
                continue
            previous = db.execute("SELECT fired_at FROM automation_fires WHERE rule_id=? AND message_key<>? AND message_key LIKE ? ORDER BY fired_at DESC LIMIT 1",
                                  (rule["id"], message_key, peer + ":%")).fetchone()
            if previous and (datetime.now(timezone.utc)-datetime.fromisoformat(previous["fired_at"])).total_seconds() < int(rule["cooldown_seconds"] or 60):
                db.execute("DELETE FROM automation_fires WHERE rule_id=? AND message_key=?", (rule["id"], message_key))
                db.commit()
                continue
            db.commit()
            await event.reply(rule["reply"])
            break
    except Exception:
        log.exception("Automatic reply failed")


async def download_attachment(message, context):
    # Telegram photo attachments are a list of PhotoSize objects; use the
    # largest one. Other attachment types expose get_file() directly.
    attachment = message.photo[-1] if message.photo else message.effective_attachment
    file_obj = await attachment.get_file()
    file_size = getattr(file_obj, "file_size", None)
    if file_size and file_size > MAX_UPLOAD:
        raise ValueError("That file is too large for this assistant's upload limit.")
    suffix = os.path.splitext(file_obj.file_path or "")[1] or ".bin"
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    handle.close()
    try:
        await file_obj.download_to_drive(handle.name)
        return handle.name
    except Exception:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise



def _session_fernet():
    # Encrypt the user session at rest. The key is derived from deployment-only
    # secrets and is never sent to Telegram or written to application logs.
    if not BOT_TOKEN or not TG_API_HASH:
        raise RuntimeError("BOT_TOKEN and TELEGRAM_API_HASH are required to protect the linked session.")
    material = hashlib.sha256((BOT_TOKEN + ":" + TG_API_HASH).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(material))


def load_linked_session():
    row = db.execute("SELECT encrypted_session FROM linked_telegram_session WHERE id=1").fetchone()
    if not row:
        return ""
    try:
        return _session_fernet().decrypt(row["encrypted_session"].encode("ascii")).decode("utf-8")
    except Exception:
        log.exception("Could not decrypt the stored Telegram session")
        return ""


def save_linked_session(session_string):
    encrypted = _session_fernet().encrypt(session_string.encode("utf-8")).decode("ascii")
    db.execute(
        "INSERT INTO linked_telegram_session(id,encrypted_session,updated_at) VALUES(1,?,?) "
        "ON CONFLICT(id) DO UPDATE SET encrypted_session=excluded.encrypted_session, updated_at=excluded.updated_at",
        (encrypted, datetime.now(timezone.utc).isoformat())
    )
    db.commit()


async def _finish_qr_login(client, qr_login, message):
    global account
    try:
        await qr_login.wait(timeout=300)
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram did not authorize this login.")
        save_linked_session(client.session.save())
        account = client
        account.add_event_handler(inbound_auto_reply, events.NewMessage(incoming=True))
        account.add_event_handler(translation_command, events.NewMessage(outgoing=True))
        me = await account.get_me()
        await message.reply_text(
            "Your personal Telegram account is now connected.\n"
            f"Connected account: {display_name(me)}\n"
            "Your existing assistant features are ready."
        )
        log.info("Personal Telegram account linked successfully.")
    except SessionPasswordNeededError:
        await message.reply_text(
            "Telegram requires your 2-step verification password to finish this login. "
            "For your safety, do not send that password to this bot. This QR flow cannot complete "
            "the additional password step, so no account was linked."
        )
        await client.disconnect()
    except asyncio.TimeoutError:
        await message.reply_text("The Telegram approval link expired. Send /start to create a fresh link.")
        await client.disconnect()
    except Exception:
        log.exception("QR account linking failed")
        await message.reply_text("Account linking did not complete. Nothing was saved. Send /start to try again.")
        try:
            await client.disconnect()
        except Exception:
            pass


async def begin_qr_account_link(message):
    global login_task
    if not (TG_API_ID and TG_API_HASH):
        await message.reply_text("Account linking is not configured yet. Add API_ID and API_HASH (or TELEGRAM_API_ID and TELEGRAM_API_HASH) in EthioDeploy.")
        return
    if login_task and not login_task.done():
        await message.reply_text("A Telegram account-linking request is already waiting for approval. Finish it or wait for it to expire.")
        return
    if account and account.is_connected() and await account.is_user_authorized():
        me = await account.get_me()
        await message.reply_text(f"Your personal Telegram account is already connected: {display_name(me)}.")
        return
    client = TelegramClient(StringSession(), TG_API_ID, TG_API_HASH)
    try:
        await client.connect()
        qr_login = await client.qr_login()
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Approve login in Telegram", url=qr_login.url)
        ]])
        await message.reply_text(
            "To link your personal account, tap the button below and approve this login in your official Telegram app. "
            "Do not forward the link or share it with anyone. The approval link expires in about five minutes.",
            reply_markup=keyboard
        )
        login_task = asyncio.create_task(_finish_qr_login(client, qr_login, message))
    except Exception:
        log.exception("Could not start QR account linking")
        await message.reply_text("I couldn't start Telegram account linking. Check the API settings and try again.")
        try:
            await client.disconnect()
        except Exception:
            pass


async def handle_owner_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global pending
    user = update.effective_user
    message = update.effective_message
    if not message:
        return
    if not user or user.id != OWNER_ID:
        await message.reply_text("Unauthorized user.")
        return

    if (message.text or "").strip().split()[0:1] == ["/start"]:
        if account and account.is_connected() and await account.is_user_authorized():
            try:
                me = await account.get_me()
                identity = "@" + me.username if getattr(me, "username", None) else display_name(me)
                await message.reply_text(
                    f"Your Telegram personal account is logged in as {identity}. "
                    "You can continue using the assistant now."
                )
            except Exception:
                await message.reply_text(
                    "Your Telegram personal account is connected. You can continue using the assistant now."
                )
        else:
            await message.reply_text(
                "Your personal Telegram account is not connected yet. "
                "Connect it securely from the website: "
                "https://telegram-personal-assistant.ethiodeploy.app"
            )
        return

    if pending and account and account.is_connected() and await account.is_user_authorized():
        try:
            pending = await _unpack_pending(pending)
        except Exception as exc:
            log.exception("Could not restore pending Telegram references")
            clear_pending()
            await message.reply_text("The saved pending action could not be restored. It has been cleared safely. Please start that request again.")
            return

    if pending and pending.get("kind") in ("select_message_chat", "select_message_item"):
        choice = (message.text or "").strip()
        if choice.casefold() in ("cancel", "stop"):
            clear_pending()
            await message.reply_text("Cancelled. Nothing was changed.")
            return
        item = pending
        if item.get("kind") in ("select_message_item", "select_message_chat") and choice.casefold() in ("more", "older", "next"):
            if not item.get("has_more"):
                await message.reply_text("There are no more results.")
                return
            try:
                if item.get("kind") == "select_message_chat":
                    result = await begin_message_picker(item["operation"], offset=item.get("next_offset", 0))
                else:
                    result = await show_message_choices(item["operation"], item["target"],
                                                       offset_id=item.get("next_offset_id", 0))
            except Exception as exc:
                clear_pending()
                result = f"Couldn't load more results: {str(exc)[:180]}"
            await message.reply_text(str(result)[:4000])
            return
        candidates = item.get("candidates", [])
        selected = None
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            selected = candidates[int(choice) - 1]
        else:
            matches = []
            for candidate in candidates:
                if item["kind"] == "select_message_chat":
                    label = display_name(candidate)
                    username = getattr(candidate, "username", None)
                    if choice.casefold() == label.casefold() or (username and choice.casefold() == "@" + username.casefold()):
                        matches.append(candidate)
                elif choice.casefold() == str(candidate.get("preview", "")).casefold():
                    matches.append(candidate)
            if len(matches) == 1:
                selected = matches[0]
        if selected is None:
            await message.reply_text("I couldn't match that selection. Reply with one of the listed numbers, or say cancel.")
            return
        operation = item["operation"]
        if item["kind"] == "select_message_chat":
            clear_pending()
            try:
                result = await show_message_choices(operation, selected)
            except Exception as exc:
                clear_pending()
                result = f"Couldn't load messages from that chat: {str(exc)[:180]}"
            await message.reply_text(str(result)[:4000])
            return
        clear_pending()
        try:
            result = await choose_message_item(operation, item["target"], selected)
        except Exception as exc:
            clear_pending()
            result = f"Couldn't continue with that message: {str(exc)[:180]}"
        await message.reply_text(str(result)[:4000])
        return

    if pending and pending.get("kind") == "await_selected_edit_text":
        value = (message.text or message.caption or "").strip()
        if value.casefold() == "cancel":
            clear_pending()
            await message.reply_text("Edit cancelled. Nothing was changed.")
            return
        if not value:
            await message.reply_text("Send the replacement message text, or say cancel.")
            return
        item = dict(pending)
        clear_pending()
        set_pending("edit", target=item["target"], message_id=item["message_id"], text=value)
        await message.reply_text("Confirm editing your selected message? Reply yes or no.")
        return

    if pending and pending.get("kind") == "reply_options":
        answer = (message.text or "").strip().casefold()
        if answer in ("cancel", "stop"):
            clear_pending()
            await message.reply_text("Cancelled. Nothing was sent.")
            return
        item = dict(pending)
        if item.get("step") == "reply_text":
            value = (message.text or message.caption or "").strip()
            if not value:
                await message.reply_text("Please send the reply text, or say cancel.")
                return
            item["text"] = value
            item["step"] = "mode"
            set_pending("reply_options", **{k:v for k,v in item.items() if k != "kind"})
            await message.reply_text("Should I reply directly to the original message, or send a new standalone message? Reply 'directly' or 'new'.")
            return
        step = item.get("step", "mode" if not item.get("reply_mode") else
                        "mention" if item.get("mention_sender") is None else
                        "quote" if item.get("quote_original") is None else "confirm")
        if step == "mode":
            if answer in ("directly", "direct", "reply", "threaded", "to original", "original"):
                item["reply_mode"] = "threaded"
            elif answer in ("new", "new message", "standalone", "separate"):
                item["reply_mode"] = "new"
            else:
                await message.reply_text("Please answer 'directly' to attach the reply to the original message, or 'new' to send a separate message.")
                return
            step = "mention"
        elif step == "mention":
            if answer in ("yes", "y", "tag", "mention", "tag them"):
                item["mention_sender"] = True
            elif answer in ("no", "n", "don't", "dont", "no tag", "no mention"):
                item["mention_sender"] = False
            else:
                await message.reply_text("Should I tag/mention the sender? Reply yes or no.")
                return
            step = "quote"
        elif step == "quote":
            if answer in ("yes", "y", "quote", "include quote"):
                item["quote_original"] = True
            elif answer in ("no", "n", "don't", "dont", "no quote", "without quote"):
                item["quote_original"] = False
            else:
                await message.reply_text("Should I include the original message as a quote? Reply yes or no.")
                return
            step = "confirm"
        if step == "mention":
            item["step"] = "mention"
            set_pending("reply_options", **{k:v for k,v in item.items() if k != "kind"})
            await message.reply_text(f"Should I tag/mention {item.get('sender_name', 'the sender')} in the message? Reply yes or no.")
            return
        if step == "quote":
            item["step"] = "quote"
            set_pending("reply_options", **{k:v for k,v in item.items() if k != "kind"})
            await message.reply_text("Should I include a quote of the original message above your reply? Reply yes or no.")
            return
        clear_pending()
        set_pending("reply", **{k:v for k,v in item.items() if k not in ("step", "kind")})
        await message.reply_text(
            f"Confirm sending this {'direct reply' if item.get('reply_mode') == 'threaded' else 'new standalone message'} "
            f"to {display_name(item['target'])}?\\n\\n{item['text']}\\n\\nReply yes or no.")
        return

    if pending and pending.get("kind") == "select_unblock_user":
        choice = (message.text or "").strip()
        if choice.casefold() == "cancel":
            clear_pending()
            await message.reply_text("Unblock cancelled.")
            return
        candidates = pending.get("candidates", [])
        selected = None
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            selected = candidates[int(choice) - 1]
        else:
            matches = [u for u in candidates if choice.casefold() == display_name(u).casefold()
                       or (getattr(u, "username", None) and choice.casefold() == "@" + u.username.casefold())]
            if len(matches) == 1:
                selected = matches[0]
        if selected is None:
            await message.reply_text("I couldn't identify that blocked user. Reply with a listed number or exact name, or say cancel.")
            return
        clear_pending()
        if not isinstance(selected, types.User) or not getattr(selected, "id", None):
            await message.reply_text("I couldn't resolve that blocked account to a valid Telegram user. Nothing was changed.")
            return
        set_pending("unblock_user", target_user_id=int(selected.id),
                    target_label=display_name(selected))
        await message.reply_text(f"Would you like me to unblock {display_name(selected)}? Reply yes or no.")
        return

    if pending and pending.get("kind") == "await_send_target":
        value = (message.text or "").strip()
        if value.casefold() == "cancel":
            clear_pending()
            await message.reply_text("Send cancelled.")
            return
        try:
            entity = await resolve(value)
            item = dict(pending)
            clear_pending()
            if item.get("text"):
                set_pending("send", target=entity, text=item["text"], topic_id=int(item.get("topic_id") or 0))
                await message.reply_text(f"Confirm sending to {display_name(entity)}:\n\n{item['text']}\n\nReply yes or no.")
            else:
                set_pending("await_send_text", target=entity, topic_id=int(item.get("topic_id") or 0))
                await message.reply_text(f"What message should I send to {display_name(entity)}?")
        except Exception as exc:
            await message.reply_text(f"I couldn't identify that chat: {str(exc)[:200]}. Send a valid username or link, or say cancel.")
        return

    if pending and pending.get("kind") == "await_send_text":
        value = (message.text or message.caption or "").strip()
        if value.casefold() == "cancel":
            clear_pending()
            await message.reply_text("Send cancelled.")
            return
        if not value:
            await message.reply_text("Please send the message text, or say cancel.")
            return
        item = dict(pending)
        clear_pending()
        set_pending("send", target=item["target"], text=value, topic_id=int(item.get("topic_id") or 0))
        await message.reply_text(f"Confirm sending to {display_name(item['target'])}:\n\n{value}\n\nReply yes or no.")
        return

    if pending and pending.get("kind") == "select_admin_chat":
        if (text_value := (message.text or "").strip()).casefold() == "cancel":
            clear_pending()
            await message.reply_text("Cancelled. Nothing was changed.")
            return
        item = pending
        candidates = item.get("candidates", [])
        selected = None
        if text_value.isdigit():
            index = int(text_value) - 1
            if 0 <= index < len(candidates):
                selected = candidates[index]
        else:
            matches = [entity for entity in candidates
                       if text_value.casefold() == display_name(entity).casefold()]
            if len(matches) == 1:
                selected = matches[0]
        if selected is None:
            await message.reply_text("I couldn't match that choice. Reply with one of the listed numbers or an exact chat name, or say cancel.")
            return
        clear_pending()
        action = item["action"]
        if action in ("set_chat_title", "set_chat_about"):
            set_pending("await_admin_value", action=action, target=selected)
            if action == "set_chat_title":
                await message.reply_text(f"What new name should I set for {display_name(selected)}?")
            else:
                await message.reply_text(f"What new description should I set for {display_name(selected)}?")
            return
        original_obj = dict(item.get("original_obj") or {})
        original_obj["action"] = action
        original_obj["target"] = str(peer_key(selected))
        try:
            result = await run_action(original_obj)
            await message.reply_text(str(result)[:4000])
        except Exception as exc:
            clear_pending()
            await message.reply_text(f"That action could not continue: {str(exc)[:250]}")
        return

    if pending and pending.get("kind") == "await_admin_value":
        value = (message.text or "").strip()
        if value.casefold() == "cancel":
            clear_pending()
            await message.reply_text("Cancelled. Nothing was changed.")
            return
        if not value:
            await message.reply_text("Please send the new value, or say cancel.")
            return
        item = pending
        clear_pending()
        if item["action"] == "set_chat_title":
            set_pending("set_chat_title", target=item["target"], title=value)
            await message.reply_text(f"Confirm changing the name of {display_name(item['target'])} to '{value}'? Reply yes or no.")
        else:
            set_pending("set_chat_about", target=item["target"], about=value)
            await message.reply_text(f"Confirm changing the description of {display_name(item['target'])}? Reply yes or no.")
        return

    if pending and pending.get("kind") == "await_album":
        if (message.text or "").strip().casefold() == "cancel":
            clear_pending()
            await message.reply_text("Album cancelled.")
            return
        if (message.text or "").strip().casefold() == "done":
            item = pending
            if len(item.get("paths", [])) < 2:
                await message.reply_text("An album needs at least two files. Attach another file or say cancel.")
                return
            clear_pending()
            set_pending("send_album", target=item["target"], paths=item["paths"], caption=item.get("caption", ""))
            await message.reply_text(f"Confirm sending this {len(item['paths'])}-item album? Reply yes or no.")
            return
        if not (message.photo or message.document or message.video):
            await message.reply_text("Attach a photo or video, say done when finished, or cancel.")
            return
        try:
            path = await download_attachment(message, context)
            pending.setdefault("paths", []).append(path)
            await message.reply_text(f"Added file {len(pending['paths'])}. Send another, or say done.")
        except Exception as exc:
            await message.reply_text(f"Could not add that file: {str(exc)[:180]}")
        return

    if pending and pending.get("kind") in ("await_media", "await_profile_photo", "await_chat_photo"):
        if not (message.photo or message.document or message.video or message.audio or message.voice):
            if (message.text or "").strip().casefold() == "cancel":
                clear_pending()
                await message.reply_text("Cancelled. Nothing was changed.")
            else:
                await message.reply_text("Please attach the requested media, or say cancel.")
            return
        item = pending
        clear_pending()
        path = None
        try:
            path = await download_attachment(message, context)
            if item["kind"] == "await_media":
                set_pending("send_media", target=item["target"], caption=item["caption"], path=path, media_mode=item.get("media_mode", "file"))
                await message.reply_text("Media received. Confirm sending it? Reply yes or no.")
            elif item["kind"] == "await_chat_photo":
                set_pending("set_chat_photo", target=item["target"], path=path)
                await message.reply_text("Photo received. Confirm changing the group/channel photo? Reply yes or no.")
            else:
                set_pending("set_profile_photo", path=path)
                await message.reply_text("Photo received. Confirm setting it as your Telegram profile photo? Reply yes or no.")
        except Exception as exc:
            clear_pending()
            await message.reply_text(f"Could not receive that media: {str(exc)[:200]}")
        return

    text_value = (message.text or message.caption or "").strip()
    if message.photo:
        image_path = None
        try:
            image_path = await download_attachment(message, context)
            description = await groq_describe_image(image_path, text_value or "Describe this image in detail and read visible text.")
            await message.reply_text(description[:4000])
        except Exception as exc:
            await message.reply_text(f"Could not understand that image: {str(exc)[:250]}")
        finally:
            if image_path:
                try: os.unlink(image_path)
                except OSError: pass
        return
    if text_value.casefold().startswith(("speak:", "say aloud:", "voice reply:")):
        speech_text = text_value.split(":", 1)[1].strip()
        if not speech_text:
            await message.reply_text("Tell me what text to speak after 'speak:'.")
            return
        speech_path = None
        try:
            speech_path = await groq_speak(speech_text)
            with open(speech_path, "rb") as audio:
                await message.reply_voice(voice=audio, caption="Generated voice reply")
        except Exception as exc:
            await message.reply_text(f"Could not generate a voice reply: {str(exc)[:250]}")
        finally:
            if speech_path:
                try: os.unlink(speech_path)
                except OSError: pass
        return
    if not text_value:
        # Voice notes are transcribed by Groq, never sent to a third-party provider.
        if message.voice or message.audio:
            path = None
            try:
                path = await download_attachment(message, context)
                text_value = await groq_transcribe(path)
                await message.reply_text("Voice understood: " + text_value[:1500])
            except Exception as exc:
                await message.reply_text(f"Could not transcribe that voice message: {str(exc)[:200]}")
                return
            finally:
                if path:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
        else:
            return

    if pending and text_value.casefold() in ("cancel", "no", "n"):
        item = pending
        clear_pending()
        if item.get("path"):
            try:
                os.unlink(item["path"])
            except OSError:
                pass
        await message.reply_text("Cancelled. Nothing was changed.")
        return
    if pending and text_value.casefold() in ("yes", "confirm", "y"):
        item = pending
        clear_pending()
        try:
            result = await execute_confirmed(item)
            log_action(item["kind"], getattr(item.get("target"), "id", ""), result)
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
    if pending:
        await message.reply_text("Please confirm the pending action with yes or cancel it before starting another request.")
        return
    if account is None or not account.is_connected() or not await account.is_user_authorized():
        await message.reply_text("Your personal Telegram account is not connected. Keep its session private and configure it in EthioDeploy.")
        return
    try:
        # Fast deterministic routes for common read-only requests. These do not
        # wait for the language model, keeping routine chat navigation responsive.
        normalized = re.sub(r"[^a-z0-9@+ ]+", " ", text_value.casefold())
        normalized = " ".join(normalized.split())

        # Fast deterministic routes for common account actions. These avoid
        # a round-trip to Groq for simple, unambiguous requests.
        if normalized in ("reply", "reply to a message", "edit", "edit message", "delete", "delete message"):
            operation = "reply" if normalized.startswith("reply") else "edit" if normalized.startswith("edit") else "delete"
            result = await begin_message_picker(operation)
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("unblock", "unblock user", "unblock someone"):
            result = await run_action({"action": "unblock_user"})
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("show blocked users", "list blocked users", "my blocked users"):
            result = await run_action({"action": "list_blocked"})
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("scan all my groups", "scan all groups", "show all my groups"):
            result = await run_action({"action": "list_groups"})
            await message.reply_text(str(result)[:4000])
            return
        # Recognize both "send a message to ..." and the natural phrasing
        # "send messages in ..." used for Telegram groups/channels.
        direct_send = re.match(
            r"^(?:send|message)\s+(?:a\s+)?messages?\s+(?:to|in)\s+(@[a-z0-9_]+|https?://(?:www\.)?t\.me/\S+)(?:\s+(?:saying|with message)\s+(.+))?$",
            text_value, re.IGNORECASE
        )
        if direct_send:
            recipient = direct_send.group(1).rstrip(".,;:!?)]}")
            message_text = (direct_send.group(2) or "").strip()
            try:
                result = await run_action({
                    "action": "send", "target": recipient, "text": message_text
                })
            except Exception as exc:
                # Keep the recipient question active so a corrected username or
                # public t.me link is treated as the answer, not a new chat.
                set_pending("await_send_target", text=message_text, topic_id=0)
                result = (
                    f"I couldn't resolve {recipient}: {str(exc)[:180]}. "
                    "Send the correct public Telegram username/link, or say cancel."
                )
            await message.reply_text(str(result)[:4000])
            return

        # Direct parser for the common "anyone who says X in GROUP, reply Y"
        # automation request. This avoids misclassifying rule creation as a
        # one-off reply workflow and keeps the rule setup in one turn.
        # Fast deterministic chat-automation commands.
        if normalized in ("connect all groups", "connect to all groups", "connect all my groups", "connect to all my groups"):
            result = await run_action({"action": "connect_all_groups"})
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("connect all chats", "connect to all chats", "connect all my chats", "connect to all my chats"):
            result = await run_action({"action": "connect_all_chats"})
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("show connected chats", "list connected chats", "which chats are connected"):
            result = await run_action({"action": "list_connected"})
            await message.reply_text(str(result)[:4000])
            return
        if normalized in ("disconnect all", "disconnect all chats", "disconnect automation from all chats"):
            result = await run_action({"action": "disconnect_all"})
            await message.reply_text(str(result)[:4000])
            return

        multi_trigger = re.match(
            r"^(?:if\\s+you\\s+hear|when\\s+someone\\s+says|if\\s+someone\\s+says)\\s+(.+?)\\s+reply\\s+with\\s+(.+)$",
            text_value, re.IGNORECASE
        )
        if multi_trigger:
            triggers = [x.strip().strip("\\'\\\".,;:!?") for x in re.split(r",|\\bor\\b", multi_trigger.group(1), flags=re.IGNORECASE)]
            triggers = [x.casefold() for x in triggers if x]
            reply_text = multi_trigger.group(2).strip()
            if triggers and reply_text:
                result = await run_action({
                    "action": "add_auto_reply",
                    "keyword": triggers[0],
                    "triggers_any": triggers,
                    "text": reply_text
                })
                await message.reply_text(str(result)[:4000])
                return

        quick_action = None
        if normalized in ("randomly select one", "random select one", "pick one randomly", "choose one randomly"):
            if last_group_scan:
                chosen = random.choice(last_group_scan)
                await message.reply_text(
                    f"Randomly selected group:\n\n{display_name(chosen)}" +
                    (f" | @{chosen.username}" if getattr(chosen, "username", None) else "") +
                    f" | ID: {chosen.id}"
                )
                return
            await message.reply_text("I don't have a recent group scan to choose from. Say 'scan all my groups' first.")
            return
        if normalized in ("show all chats", "show all my chats", "list all chats",
                          "list chats", "show chats", "all chats", "my chats",
                          "show all conversations", "list all conversations"):
            quick_action = "list_chats"
        elif normalized in ("show contacts", "show my contacts", "list contacts",
                            "my contacts", "saved contacts"):
            quick_action = "list_contacts"
        elif normalized in ("recent chats", "show recent chats", "recent conversations",
                            "show recent conversations", "recently messaged"):
            quick_action = "recent_chats"
        elif normalized in ("show groups", "list groups", "my groups"):
            quick_action = "list_groups"
        elif normalized in ("show channels", "list channels", "my channels"):
            quick_action = "list_channels"
        elif normalized in ("show private chats", "list private chats", "private chats"):
            quick_action = "list_private"

        if quick_action:
            result = await run_action({"action": quick_action})
        else:
            result = await run_action(await groq_intent(text_value))
        await message.reply_text(str(result)[:4000])
    except Exception as exc:
        log.exception("Request failed")
        clear_pending()
        await message.reply_text(str(exc)[:1000])



async def web_link_page(request):
    return web.Response(text="""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect Telegram</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#10131b;color:#f4f5f7;font:16px system-ui,sans-serif;padding:18px}
main{width:min(100%,440px);background:#1b2130;border:1px solid #30394c;border-radius:18px;padding:25px;box-shadow:0 18px 55px #0006}
h1{font-size:25px;margin:0 0 8px}p{color:#b8c1d2;line-height:1.5}label{display:block;margin:18px 0 7px;font-size:14px;color:#d7deea}
input{width:100%;padding:13px;border-radius:10px;border:1px solid #46516a;background:#111722;color:white;font-size:16px}
button{display:block;width:100%;margin-top:14px;padding:13px;border:0;border-radius:10px;background:#637cf6;color:white;font-weight:700;font-size:16px;cursor:pointer}
button:disabled{opacity:.55;cursor:wait}.muted{font-size:12px;color:#9ca8bb}.status{margin-top:17px;padding:13px;border-radius:10px;background:#111722;white-space:pre-wrap;overflow-wrap:anywhere;min-height:44px}
.step[hidden]{display:none}.secondary{background:#343e53}
</style></head><body><main>
<h1>Connect Telegram</h1>
<p>Sign in to your own Telegram account to connect it to your personal assistant.</p>
<section id="stepPhone">
<label for="phone">Telegram phone number</label><input id="phone" type="tel" autocomplete="tel" placeholder="+2348012345678">
<button id="start">Continue</button>
</section>
<section id="stepCode" class="step" hidden>
<label for="code">Telegram login code</label><input id="code" inputmode="numeric" autocomplete="one-time-code" placeholder="Enter the code Telegram sent you">
<button id="submitCode">Verify code</button>
<button id="backCode" class="secondary">Start over</button>
</section>
<section id="stepPassword" class="step" hidden>
<label for="password">Telegram two-step verification password</label><input id="password" type="password" autocomplete="current-password" placeholder="Enter your Telegram password">
<button id="submitPassword">Complete login</button>
<button id="backPassword" class="secondary">Start over</button>
</section>
<div id="status" class="status" role="status">Ready to connect.</div>
<p class="muted">Your Telegram login code and optional two-step verification password are sent to this application backend only to complete Telegram's official sign-in. They are not saved in the database or written to logs. Only enter them on your own trusted website.</p>
</main><script>
const $=id=>document.getElementById(id);
async function api(path,payload={}){const r=await fetch(path,{method:'POST',cache:'no-store',headers:{'Accept':'application/json','Content-Type':'application/json'},body:JSON.stringify(payload)});const raw=await r.text();let d;try{d=JSON.parse(raw)}catch(e){throw new Error('Server returned an invalid response (HTTP '+r.status+'). Check the deployment logs and API route.')}if(!r.ok)throw new Error(d.error||('Request failed (HTTP '+r.status+')'));return d}
function show(step,message){$('stepPhone').hidden=step!=='phone';$('stepCode').hidden=step!=='code';$('stepPassword').hidden=step!=='password';$('status').textContent=message||''}
function busy(id,on){$(id).disabled=on}
$('start').onclick=async()=>{const phone=$('phone').value.trim();if(!phone){$('status').textContent='Enter your Telegram phone number.';return}busy('start',true);$('status').textContent='Requesting a Telegram login code…';try{const d=await api('/api/link/start',{phone});show('code',d.message||'Enter the code Telegram sent you.')}catch(e){$('status').textContent=e.message}finally{busy('start',false)}};
$('submitCode').onclick=async()=>{const code=$('code').value.trim();if(!code){$('status').textContent='Enter the login code.';return}busy('submitCode',true);$('status').textContent='Verifying your Telegram code…';try{const d=await api('/api/link/code',{code});if(d.status==='password_required'){show('password',d.message)}else{show('phone',d.message||'Telegram account connected successfully.')}}catch(e){$('status').textContent=e.message}finally{busy('submitCode',false)}};
$('submitPassword').onclick=async()=>{const password=$('password').value;if(!password){$('status').textContent='Enter your two-step verification password.';return}busy('submitPassword',true);$('status').textContent='Completing Telegram sign-in…';try{const d=await api('/api/link/password',{password});$('password').value='';show('phone',d.message||'Telegram account connected successfully.')}catch(e){$('password').value='';$('status').textContent=e.message}finally{busy('submitPassword',false)}};
async function reset(){try{await api('/api/link/cancel',{})}catch(e){}$('code').value='';$('password').value='';show('phone','Login cancelled. You can start again.')}
$('backCode').onclick=reset;$('backPassword').onclick=reset;
async function refreshConnectionStatus(){
  try{
    const r=await fetch('/api/link/status',{cache:'no-store',headers:{'Accept':'application/json'}});
    if(!r.ok)return;
    const d=await r.json();
    if(d.status==='connected'){
      show('connected',d.message||'Telegram account connected. Your assistant is ready.');
    }else if(d.status==='password_required'){
      show('password',d.message);
    }else if(d.status==='code_required'){
      show('code',d.message||'Enter the Telegram login code.');
    }else if(d.status==='idle' && $('status').textContent==='Ready to connect.'){
      show('phone','No Telegram account is connected yet. Sign in to connect your assistant.');
    }
  }catch(e){}
}
refreshConnectionStatus();
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshConnectionStatus()});
setInterval(refreshConnectionStatus,10000);
</script></body></html>""", content_type="text/html")


def _web_rate_limited(request):
    now = datetime.now(timezone.utc).timestamp()
    ip = request.remote or "unknown"
    recent = [t for t in web_login_attempts.get(ip, []) if now - t < 600]
    web_login_attempts[ip] = recent
    if len(recent) >= 8:
        return True
    recent.append(now)
    return False


def _web_json_error(message, status=400):
    return web.json_response({"status": "error", "error": message}, status=status,
                             headers={"Cache-Control": "no-store"})


async def _complete_web_login(client):
    global account, web_login_client, web_login_state, web_login_phone, web_login_phone_code_hash
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram has not authorized this login.")
    session_string = client.session.save()
    save_linked_session(session_string)
    if account and account is not client:
        try:
            await account.disconnect()
        except Exception:
            pass
    account = client
    account.add_event_handler(inbound_auto_reply, events.NewMessage(incoming=True))
    account.add_event_handler(translation_command, events.NewMessage(outgoing=True))
    me = await account.get_me()
    web_login_client = None
    web_login_phone = ""
    web_login_phone_code_hash = ""
    web_login_state = {"status": "connected", "message": "Connected successfully as " + display_name(me) + ". Your assistant is ready."}
    log.info("Personal Telegram account linked successfully through website login.")


async def web_link_start(request):
    global web_login_client, web_login_phone, web_login_phone_code_hash, web_login_state
    if _web_rate_limited(request):
        return _web_json_error("Too many login attempts. Wait ten minutes before trying again.", 429)
    if not (TG_API_ID and TG_API_HASH):
        return _web_json_error("Telegram API ID or API Hash is missing. Check EthioDeploy environment variables.", 503)
    if account and account.is_connected() and await account.is_user_authorized():
        return web.json_response({"status": "connected", "message": "Your existing Telegram account is already connected. Its current session will be kept."},
                                 headers={"Cache-Control": "no-store"})
    try:
        data = await request.json()
        phone = re.sub(r"[\s()-]", "", str(data.get("phone", "")))
    except Exception:
        return _web_json_error("Enter a valid international phone number.")
    if not re.fullmatch(r"\+\d{7,16}", phone):
        return _web_json_error("Enter your phone number in international format, including + and country code.")
    async with web_login_lock:
        if web_login_client:
            try:
                await web_login_client.disconnect()
            except Exception:
                pass
            web_login_client = None
        client = TelegramClient(StringSession(), TG_API_ID, TG_API_HASH)
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
            web_login_client = client
            web_login_phone = phone
            web_login_phone_code_hash = sent.phone_code_hash
            web_login_state = {"status": "code_required", "message": "Telegram sent a login code. Check the official Telegram app or SMS and enter the code here."}
            return web.json_response(web_login_state, headers={"Cache-Control": "no-store"})
        except ApiIdInvalidError:
            log.error("Telegram rejected the configured API_ID/API_HASH pair during website login.")
            try:
                await client.disconnect()
            except Exception:
                pass
            return _web_json_error(
                "Telegram rejected the API_ID/API_HASH pair. In EthioDeploy, replace API_ID and API_HASH with the matching values from the same Telegram API application, then redeploy.",
                503
            )
        except Exception as exc:
            # Log the actual Telethon failure safely so HTTP 502s can be diagnosed.
            # Redact the submitted phone number and never log login codes or passwords.
            detail = str(exc).replace(phone, "[redacted phone]")[:300]
            log.error("Website Telegram code request failed (%s): %s",
                      type(exc).__name__, detail or "No additional error detail.")
            try:
                await client.disconnect()
            except Exception:
                pass
            return _web_json_error("Telegram could not send a login code right now. Check the deployment logs for the diagnostic error, then try again.", 502)


async def web_link_code(request):
    global web_login_client, web_login_state
    if _web_rate_limited(request):
        return _web_json_error("Too many login attempts. Wait ten minutes before trying again.", 429)
    if not web_login_client or not web_login_phone_code_hash:
        return _web_json_error("No active login request. Start again with your phone number.", 409)
    try:
        data = await request.json()
        code = re.sub(r"\s+", "", str(data.get("code", "")))
        if not re.fullmatch(r"\d{4,8}", code):
            return _web_json_error("Enter the numeric code Telegram sent you.")
        await web_login_client.sign_in(phone=web_login_phone, code=code,
                                       phone_code_hash=web_login_phone_code_hash)
        await _complete_web_login(web_login_client)
        return web.json_response(web_login_state, headers={"Cache-Control": "no-store"})
    except SessionPasswordNeededError:
        web_login_state = {"status": "password_required", "message": "Telegram requires your two-step verification password to finish signing in."}
        return web.json_response(web_login_state, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        log.warning("Website Telegram code verification failed (%s).", type(exc).__name__)
        return _web_json_error("Telegram did not accept that code. Check it and try again, or restart login.", 400)


async def web_link_password(request):
    global web_login_client
    if _web_rate_limited(request):
        return _web_json_error("Too many login attempts. Wait ten minutes before trying again.", 429)
    if not web_login_client:
        return _web_json_error("No active login request. Start again with your phone number.", 409)
    try:
        data = await request.json()
        password = str(data.get("password", ""))
        if not password or len(password) > 1024:
            return _web_json_error("Enter your Telegram two-step verification password.")
        await web_login_client.sign_in(password=password)
        await _complete_web_login(web_login_client)
        return web.json_response(web_login_state, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        log.warning("Website Telegram password verification failed (%s).", type(exc).__name__)
        return _web_json_error("Telegram did not accept that password. Check it and try again.", 400)


async def web_link_cancel(request):
    global web_login_client, web_login_phone, web_login_phone_code_hash
    if web_login_client:
        try:
            await web_login_client.disconnect()
        except Exception:
            pass
    web_login_client = None
    web_login_phone = ""
    web_login_phone_code_hash = ""
    return web.json_response({"status": "cancelled", "message": "Login cancelled."},
                             headers={"Cache-Control": "no-store"})


async def web_link_status(request):
    if account and account.is_connected() and await account.is_user_authorized():
        me = await account.get_me()
        return web.json_response({"status": "connected", "message": "Connected as " + display_name(me) + "."},
                                 headers={"Cache-Control": "no-store"})
    return web.json_response(web_login_state, headers={"Cache-Control": "no-store"})


async def health(request):
    return web.json_response({
        "ok": True,
        "personal_account_connected": bool(account and account.is_connected()),
        "groq_configured": bool(GROQ_API_KEY),
        "features": ["messaging", "contacts", "groups", "channels", "media",
                     "reactions", "profile", "sessions", "scheduling", "auto_replies",
                     "global_group_channel_automation", "private_english_translation", "image_understanding", "voice_reply_generation", "recurring_scheduling", "scheduled_message_editing", "statistics", "folder_listing", "sticker_pack_listing", "media_search", "unread_mentions", "saved_messages", "voice_notes", "video_notes", "gif_sending", "invite_link_management", "slow_mode", "admin_activity_log", "poll_management", "album_sending", "sticker_sending", "join_request_management", "chat_photo_management", "default_permissions", "privacy_exceptions", "discussion_group_management", "allowed_reactions", "prehistory_visibility", "draft_management"]
    })


async def maintain_personal_account():
    """Reconnect the existing authorized Telethon session after transient drops."""
    global account
    delay = 5
    while True:
        try:
            if account is None:
                stored = TG_SESSION or load_linked_session()
                if not stored or not (TG_API_ID and TG_API_HASH):
                    await asyncio.sleep(15)
                    continue
                account = TelegramClient(StringSession(stored), TG_API_ID, TG_API_HASH)
            if not account.is_connected():
                log.warning("Personal Telegram connection dropped; reconnecting the saved session.")
                await account.connect()
            if not await account.is_user_authorized():
                log.error("Saved Telegram session is no longer authorized. It must be linked again; no replacement session will be created.")
                try:
                    await account.disconnect()
                except Exception:
                    pass
                account = None
                await asyncio.sleep(60)
                continue
            await account.get_me()
            if not getattr(account, "_assistant_handlers_attached", False):
                account.add_event_handler(inbound_auto_reply, events.NewMessage(incoming=True))
                account.add_event_handler(translation_command, events.NewMessage(outgoing=True))
                account._assistant_handlers_attached = True
            delay = 5
            await asyncio.sleep(45)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Telegram connection monitor failed; retrying the existing session.")
            try:
                if account and account.is_connected():
                    await account.disconnect()
            except Exception:
                pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def main():
    global account
    load_pending()
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in EthioDeploy.")
    stored_session = TG_SESSION or load_linked_session()
    if not (TG_API_ID and TG_API_HASH and stored_session):
        log.info("Personal Telegram account is not linked yet. The owner can link it from the website.")
    else:
        account = TelegramClient(StringSession(stored_session), TG_API_ID, TG_API_HASH)
        await account.connect()
        if await account.is_user_authorized():
            account.add_event_handler(inbound_auto_reply, events.NewMessage(incoming=True))
            account.add_event_handler(translation_command, events.NewMessage(outgoing=True))
            account._assistant_handlers_attached = True
            log.info("Personal Telegram account connected using the existing saved session.")
        else:
            await account.disconnect()
            account = None
            log.error("Stored Telegram session is not authorized; no new session was created.")
    bot = Application.builder().token(BOT_TOKEN).build()
    # No slash-command menu: owner uses ordinary natural-language messages.
    bot.add_handler(MessageHandler(filters.ALL, handle_owner_message))
    server = web.Application()
    server.router.add_get("/", web_link_page)
    server.router.add_get("/health", health)
    server.router.add_post("/api/link/start", web_link_start)
    server.router.add_post("/api/link/code", web_link_code)
    server.router.add_post("/api/link/password", web_link_password)
    server.router.add_post("/api/link/cancel", web_link_cancel)
    server.router.add_get("/api/link/status", web_link_status)
    runner = web.AppRunner(server)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await bot.initialize()
    await bot.start()
    await bot.updater.start_polling()
    scheduler = asyncio.create_task(process_scheduled())
    account_guard = asyncio.create_task(maintain_personal_account())
    log.info("Telegram chat automation assistant is running.")
    try:
        await asyncio.Event().wait()
    finally:
        scheduler.cancel()
        account_guard.cancel()
        await asyncio.gather(scheduler, account_guard, return_exceptions=True)
        await bot.updater.stop()
        await bot.stop()
        await bot.shutdown()
        await runner.cleanup()
        if account:
            await account.disconnect()


if __name__ == "__main__":
    asyncio.run(main())

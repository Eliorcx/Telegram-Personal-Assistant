import asyncio, json, logging, os, re
from typing import Optional
import aiohttp
from aiohttp import web
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters
from telethon import TelegramClient
from telethon.sessions import StringSession

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID", "6939310373"))
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
TG_API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
TG_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
TG_SESSION = os.getenv("TELEGRAM_SESSION", "")
PORT = int(os.getenv("PORT", "3000"))

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("telegram-assistant")
account: Optional[TelegramClient] = None
pending = None

INSTRUCTIONS = """Turn the owner's natural-language Telegram request into one JSON object.
Actions: chat, send, list_chats, list_groups, list_channels, list_contacts,
recent_chats, history, search, profile, edit, delete, forward, archive,
unarchive, mark_unread, join, leave, clarify.
Fields: action, target, text, query, source, message_hint, question, reply.
Never invent a person, phone number, username, or message ID. Ask when unclear.
For editing/deleting, only select a unique message sent by the account for edit.
For destructive or outbound actions return the action; the app asks confirmation.
If casual conversation, return {"action":"chat","reply":"..."}.
Return JSON only."""


async def grok(text):
    if not GROQ_API_KEY:
        raise RuntimeError("Groq is not configured. Add GROQ_API_KEY in hosting environment.")
    body = {"model": GROQ_MODEL, "temperature": 0,
            "messages": [{"role":"system","content":INSTRUCTIONS},
                         {"role":"user","content":text}]}
    timeout = aiohttp.ClientTimeout(total=40)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post("https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization":"Bearer "+GROQ_API_KEY},
            json=body) as r:
            data = await r.json()
            if r.status >= 400:
                log.error("Groq API error %s: %s", r.status, data)
                raise RuntimeError("Groq could not understand that request right now.")
            return json.loads(data["choices"][0]["message"]["content"])


def name(entity):
    title = getattr(entity, "title", None)
    if title: return title
    parts = [getattr(entity, "first_name", "") or "", getattr(entity, "last_name", "") or ""]
    value = " ".join(x for x in parts if x).strip()
    username = getattr(entity, "username", None)
    return value + (f" (@{username})" if username else "") if value else str(entity.id)


async def resolve(target):
    target = str(target or "").strip()
    if not target: raise ValueError("Which person or chat do you mean?")
    if target.startswith("https://t.me/"): target = target.rstrip("/").split("/")[-1]
    if target.startswith("@") or re.fullmatch(r"\+?\d{7,16}", target):
        return await account.get_entity(target)
    found = []
    async for d in account.iter_dialogs():
        if target.casefold() in name(d.entity).casefold(): found.append(d.entity)
    if len(found) == 1: return found[0]
    if len(found) > 1:
        raise ValueError("I found several matches: " + "; ".join(name(x) for x in found[:12]) + ". Which one?")
    raise ValueError("I couldn't find that person or chat. Check the name or username.")


async def run_action(obj):
    global pending
    action = obj.get("action")
    if action == "chat": return obj.get("reply", "Hello boss, how can I help you?")
    if action == "clarify": return obj.get("question", "Could you explain what you want me to do?")
    if action in ("list_chats","list_groups","list_channels"):
        rows=[]
        async for d in account.iter_dialogs():
            e=d.entity
            group=bool(getattr(e,"megagroup",False) or e.__class__.__name__=="Chat")
            channel=bool(getattr(e,"broadcast",False))
            if action=="list_groups" and not group: continue
            if action=="list_channels" and not channel: continue
            rows.append(f"{name(e)}"+(f" | @{e.username}" if getattr(e,"username",None) else "")+f" | {e.id}")
        return "\n\n".join(rows) if rows else "No matching chats found."
    if action=="list_contacts":
        contacts=await account.get_contacts()
        return "\n\n".join(name(x)+(f" | +{x.phone}" if getattr(x,"phone",None) else "") for x in contacts) or "No saved contacts found."
    if action=="recent_chats":
        rows=[]
        async for d in account.iter_dialogs(limit=30):
            rows.append(f"{name(d.entity)} | {d.date:%Y-%m-%d %H:%M}")
        return "\n\n".join(rows) or "No recent chats."
    if action=="profile":
        me=await account.get_me()
        return f"Name: {name(me)}\nUsername: @{me.username if me.username else 'not set'}\nID: {me.id}"
    if action=="history":
        e=await resolve(obj.get("target"))
        msgs=await account.get_messages(e,limit=30)
        return "\n\n".join(f"{m.date:%Y-%m-%d %H:%M} | {'You' if m.out else 'Them'}: {m.message or '[media]'}" for m in reversed(msgs)) or "No messages found."
    if action=="search":
        e=await resolve(obj["target"]) if obj.get("target") else None
        msgs=await account.get_messages(e,search=obj.get("query",""),limit=20)
        return "\n\n".join(f"{m.id} | {m.date:%Y-%m-%d %H:%M} | {m.message}" for m in msgs) or "No matching messages."
    if action in ("send","edit","delete","forward","join","leave"):
        e=await resolve(obj.get("target"))
        if action=="send":
            if not obj.get("text"): return "What message should I send?"
            pending={"kind":"send","target":e,"text":obj["text"]}
            return f"Confirm sending to {name(e)}:\n\n{obj['text']}\n\nReply yes or no."
        if action=="join":
            pending={"kind":"join","target":e}; return f"Confirm joining {name(e)}? Reply yes or no."
        if action=="leave":
            pending={"kind":"leave","target":e}; return f"Confirm leaving {name(e)}? Reply yes or no."
        hint=str(obj.get("message_hint","")).casefold()
        if not hint: return "Tell me a few words from the message or its date."
        msgs=await account.get_messages(e,limit=100)
        matches=[m for m in msgs if hint in (m.message or "").casefold()]
        if len(matches)!=1: return "I couldn't identify exactly one message. Please be more specific."
        m=matches[0]
        if action=="edit":
            if not m.out: return "I can only edit messages sent by your account."
            if not obj.get("text"): return "What should the edited message say?"
            pending={"kind":"edit","target":e,"id":m.id,"text":obj["text"]}
            return "Confirm editing that message? Reply yes or no."
        if action=="delete":
            pending={"kind":"delete","target":e,"id":m.id}
            return "Confirm deleting the selected message? Reply yes or no."
        src=await resolve(obj.get("source"))
        pending={"kind":"forward","target":e,"source":src,"id":m.id}
        return f"Confirm forwarding the selected message to {name(e)}? Reply yes or no."
    if action in ("archive","unarchive","mark_unread"):
        e=await resolve(obj.get("target"))
        if action=="archive": await account.edit_folder(e,folder=1); return f"Archived {name(e)}."
        if action=="unarchive": await account.edit_folder(e,folder=0); return f"Unarchived {name(e)}."
        await account.send_read_acknowledge(e,max_id=0); return f"Marked {name(e)} unread where supported."
    return "I couldn't identify that request. Tell me what you want in ordinary language."


async def confirm(text):
    global pending
    if not pending: return None
    v=text.strip().casefold()
    if v not in ("yes","no","confirm","cancel","y","n"): return None
    item=pending; pending=None
    if v in ("no","cancel","n"): return "Cancelled. Nothing was changed."
    try:
        k=item["kind"]
        if k=="send": await account.send_message(item["target"],item["text"]); return "Message sent."
        if k=="edit": await account.edit_message(item["target"],item["id"],item["text"]); return "Your message was edited."
        if k=="delete": await account.delete_messages(item["target"],[item["id"]],revoke=True); return "Message deleted where Telegram permits."
        if k=="forward": await account.forward_messages(item["target"],item["id"],item["source"]); return "Message forwarded."
        if k=="join": await account.join_channel(item["target"]); return "Joined successfully."
        if k=="leave": await account.delete_dialog(item["target"]); return "Left the selected chat."
    except Exception as e:
        log.exception("Confirmed action failed")
        return f"Action failed: {str(e)[:200]}. The pending action has been cleared."
    return "Action not completed."


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global pending
    if not update.effective_user or update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("Unauthorized user.")
        return
    text=(update.effective_message.text or "").strip()
    if not text: return
    done=await confirm(text)
    if done:
        await update.effective_message.reply_text(done); return
    if account is None or not account.is_connected() or not await account.is_user_authorized():
        await update.effective_message.reply_text("Your personal Telegram account is not connected. A one-time secure authorization on your own trusted device is still required.")
        return
    try:
        result=await run_action(await grok(text))
        await update.effective_message.reply_text(str(result)[:4000])
    except Exception as e:
        log.exception("Request failed")
        pending=None
        await update.effective_message.reply_text(str(e)[:1000])


async def health(request):
    return web.json_response({"ok":True,"personal_account_connected":bool(account and account.is_connected())})


async def main():
    global account
    if not BOT_TOKEN: raise RuntimeError("Set BOT_TOKEN in EthioDeploy.")
    if TG_API_ID and TG_API_HASH and TG_SESSION:
        account=TelegramClient(StringSession(TG_SESSION),TG_API_ID,TG_API_HASH)
        await account.connect()
        if not await account.is_user_authorized():
            await account.disconnect(); account=None
            log.error("Telegram session is not authorized.")
    app=Application.builder().token(BOT_TOKEN).build()
    # Deliberately no slash-command handlers: the owner uses normal language.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,message_handler))
    server=web.Application()
    server.router.add_get("/",health); server.router.add_get("/health",health)
    runner=web.AppRunner(server); await runner.setup()
    await web.TCPSite(runner,"0.0.0.0",PORT).start()
    await app.initialize(); await app.start(); await app.updater.start_polling()
    log.info("Natural-language assistant started.")
    try: await asyncio.Event().wait()
    finally:
        await app.updater.stop(); await app.stop(); await app.shutdown(); await runner.cleanup()
        if account: await account.disconnect()


if __name__=="__main__":
    asyncio.run(main())

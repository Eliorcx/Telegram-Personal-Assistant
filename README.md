# Telegram Personal Assistant

An owner-only natural-language controller for the owner's **actual personal Telegram account**. Groq interprets ordinary-language instructions; Telethon executes supported actions through the separately authorized user-account session. This is not limited to Telegram Bot API capabilities.

## What is included

- **Chats and contacts:** list all/private/group/channel dialogs, recent chats, saved contacts, import/remove/rename contacts, chat history, global or per-chat search.
- **Messaging:** send text and media, reply, edit your own messages, delete, forward, pin/unpin, reactions, Saved Messages, drafts, mark read, archive/unarchive, mute/unmute, join/leave.
- **Groups and channels:** create groups and broadcast channels, list participants, invite/remove members, promote admins, change titles/descriptions, create invite links, publish by sending messages to channels.
- **Account profile:** view profile, change name/bio/username, download/set/delete profile photo, list active sessions, request termination of another session.
- **Automation:** persistent rules monitor incoming messages and channel posts across all joined groups/channels by default; rules can match any listed phrase, require all listed phrases, require a number, or match an exact message; optional per-chat scope, first-matching-message-per-chat mode, reply-to-original behavior, duplicate protection, and cooldowns. Rules can be listed, edited, enabled, disabled, or deleted. One-time scheduled messages can also be listed/cancelled.
- **Media:** send supported files, download media on the service, and transcribe voice/audio using Groq's transcription endpoint.
- **Operations:** SQLite persistence, action log, account usage statistics, custom-folder listing, sticker-pack listing, health endpoint, owner-only access, and pending-action cleanup after confirmation or failure.

## Important boundaries

Telegram does not expose every feature of its official apps through the public API. Some features depend on Telegram's current API layer, account type, region, chat permissions, or administrator rights. Examples of features not guaranteed here include every privacy/2FA control, stories, secret chats, some call features, some premium-only functions, and certain client-interface-only settings. This project does not claim that every screen in the Telegram app can be remotely controlled.

Group/channel administration requires the personal account to have the necessary rights. Telegram can reject actions because of permissions, flood limits, privacy settings, or account restrictions. Outbound, destructive, and account-changing operations request confirmation.

The voice transcription feature uses Groq's speech-to-text endpoint. Image understanding and generated voice replies are not advertised as implemented.

## Owner access and credentials

- Only the configured owner Telegram ID can control the assistant. Other users receive exactly `Unauthorized user.`.
- The owner communicates in normal language; no slash-command menu is registered.
- Groq is the only AI provider. Default model: `openai/gpt-oss-20b` served through Groq.
- The assistant never asks for Telegram login codes or 2FA passwords in chat.
- Create the Telethon StringSession on a trusted device and store it only as a private EthioDeploy environment variable. Never commit it to GitHub or send it in messages.

## EthioDeploy environment variables

- `BOT_TOKEN` — assistant bot token.
- `OWNER_TELEGRAM_ID` — owner numeric ID (default: `6939310373`).
- `GROQ_API_KEY` — Groq API key.
- `GROQ_MODEL` — Groq chat model (default: `openai/gpt-oss-20b`).
- `GROQ_STT_MODEL` — Groq transcription model (default: `whisper-large-v3-turbo`).
- `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` — credentials from Telegram's developer portal.
- `TELEGRAM_SESSION` — authorized Telethon StringSession, kept private.
- `ASSISTANT_DB` — SQLite database path (use persistent storage if the host supports it).
- `PORT` — hosting port (usually `3000`).

## Deploy

EthioDeploy should install `requirements.txt` and start the service using `Procfile` (`python app.py`). Health check: `/health`.

A deployment restart is required after changing GitHub code. A successful GitHub commit does not itself mean the EthioDeploy service has deployed or connected to Telegram.


## Automation behavior and limits

Automation runs only for incoming messages/posts in groups and channels the personal account has joined and can currently access. It does not grant access to private or unjoined spaces, and Telegram may prevent replies in broadcast channels or restricted chats. Linked discussion comments are seen only when Telegram delivers them to the account as messages in an accessible discussion group. A default per-rule cooldown is applied to reduce repeated posting; the minimum configurable cooldown is 30 seconds. The first-only setting means the first message that actually matches that rule in each chat, not simply the first message ever seen in the chat.

Folder and sticker-pack commands currently provide read/list access. Creating or editing Telegram folders and managing individual sticker contents are not represented as completed features.

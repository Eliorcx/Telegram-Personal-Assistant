# Telegram Personal Assistant

An owner-only natural-language controller for the owner's **actual personal Telegram account**. Groq interprets ordinary-language instructions; Telethon executes supported actions through the separately authorized user-account session. This is not limited to Telegram Bot API capabilities.

## What is included

- **Chats and contacts:** list all/private/group/channel dialogs, recent chats, saved contacts, import/remove/rename contacts, chat history, global or per-chat search.
- **Messaging:** send text and media, reply, edit your own messages, delete, forward, pin/unpin, reactions, Saved Messages, drafts, mark read, archive/unarchive, mute/unmute, join/leave.
- **Groups and channels:** create groups and broadcast channels, list participants, invite/remove members, promote admins, change titles/descriptions, create invite links, publish by sending messages to channels.
- **Account profile:** view profile, change name/bio/username, download/set/delete profile photo, list active sessions, request termination of another session.
- **Automation:** persistent rules monitor incoming messages and channel posts across all joined groups/channels by default; rules can match any listed phrase, require all listed phrases, require a number, or match an exact message; optional per-chat scope, first-matching-message-per-chat mode, reply-to-original behavior, duplicate protection, and cooldowns. Rules can be listed, edited, enabled, disabled, or deleted. One-time scheduled messages can also be listed/cancelled.
- **Media:** search photos, videos, documents, voice, audio and GIFs in chats; download media through the assistant workflow; send supported files and albums; transcribe voice/audio using Groq. Owner-sent photos to the control bot can be analyzed with a Groq vision model.
- **Translation:** send `translate` in a personal-account chat to translate its recent readable text into English privately in Saved Messages; new incoming text is translated there until `stop translate` is sent in that chat.
- **Scheduling:** schedule one-time or interval-repeating messages, list/cancel them, and edit pending scheduled messages. Recurring intervals are measured from the previous successful send.
- **Operations:** SQLite persistence, action log, account usage statistics, custom-folder listing, sticker-pack listing, health endpoint, owner-only access, and pending-action cleanup after confirmation or failure.

## Important boundaries

Telegram does not expose every feature of its official apps through the public API. Some features depend on Telegram's current API layer, account type, region, chat permissions, or administrator rights. Examples of features not guaranteed here include every privacy/2FA control, stories, secret chats, some call features, some premium-only functions, and certain client-interface-only settings. This project does not claim that every screen in the Telegram app can be remotely controlled.

Group/channel administration requires the personal account to have the necessary rights. Telegram can reject actions because of permissions, flood limits, privacy settings, or account restrictions. Outbound, destructive, and account-changing operations request confirmation.

The voice transcription feature uses Groq's speech-to-text endpoint. Image understanding uses the configured Groq vision model when an image is sent to the owner control bot. Text-to-speech voice replies can be requested with `speak: your text`; availability depends on Groq TTS model access and Telegram accepting the generated audio.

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
- `GROQ_VISION_MODEL` — Groq vision model (default: `meta-llama/llama-4-scout-17b-16e-instruct`).
- `GROQ_TTS_MODEL` — Groq text-to-speech model (default: `canopylabs/orpheus-v1-english`).
- `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` — credentials from Telegram's developer portal.
- `TELEGRAM_SESSION` — authorized Telethon StringSession, kept private.
- `ASSISTANT_DB` — SQLite database path (use persistent storage if the host supports it).
- `PORT` — hosting port (usually `3000`).

## Deploy

EthioDeploy should install `requirements.txt` and start the service using `Procfile` (`python app.py`). Health check: `/health`.

A deployment restart is required after changing GitHub code. A successful GitHub commit does not itself mean the EthioDeploy service has deployed or connected to Telegram.


## Automation behavior and limits

Automation runs only for incoming messages/posts in groups and channels the personal account has joined and can currently access. It does not grant access to private or unjoined spaces, and Telegram may prevent replies in broadcast channels or restricted chats. Linked discussion comments are seen only when Telegram delivers them to the account as messages in an accessible discussion group. A default per-rule cooldown is applied to reduce repeated posting; the minimum configurable cooldown is 30 seconds. The first-only setting means the first message that actually matches that rule in each chat, not simply the first message ever seen in the chat.

Sticker-pack commands currently provide read/list access; managing sticker-pack contents is not represented as complete. Automation rules currently implement conditional automatic replies; arbitrary rule-driven forwarding, reactions and pinning are not yet implemented. Telegram interface-level translation overlays are not possible through the public client API, so translations are delivered privately to Saved Messages. Vision and TTS depend on model availability and require live account testing.

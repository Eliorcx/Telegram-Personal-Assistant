# Telegram Personal Assistant

Owner-only Telegram assistant controlled through ordinary natural-language messages. It uses **Groq** to interpret requests and Telethon to access the separately authorized personal Telegram account.

## No saved commands

The bot does not register slash-command handlers or a command menu. The owner writes requests in normal language.

Examples:
- "Send John a message saying I'll call him later."
- "Show me all my chats."
- "Show my groups."
- "Show my saved contacts."
- "Show my recent conversations."
- "Show my conversation with John."
- "Find messages containing the meeting address."
- "Edit the message I sent saying I'll be late."
- "Delete the message I sent yesterday."
- "Forward that message to the family group."
- "Archive my chat with John."
- "Show my Telegram profile."

Outbound and destructive actions ask for a yes/no confirmation. The bot only responds to the configured owner; other users receive exactly `Unauthorized user.`.

## Current implementation

The code currently handles natural-language requests for sending messages, listing chats/groups/channels, contacts, recent chats, message history and search, profile details, editing/deleting messages sent by the account, forwarding, archiving/unarchiving, and marking chats unread.

Telegram permissions, privacy settings, rate limits, and API restrictions still apply. Some requests may require clarification when a name or message cannot be uniquely identified.

## Required EthioDeploy environment variables

Set these privately in EthioDeploy. Do not commit secrets to GitHub.

- `BOT_TOKEN` — Telegram bot token from BotFather.
- `OWNER_TELEGRAM_ID` — owner's numeric Telegram ID (default in code: `6939310373`).
- `GROQ_API_KEY` — API key for Groq.
- `GROQ_MODEL` — Groq model name (default: `openai/gpt-oss-20b`).
- `TELEGRAM_API_ID` — Telegram API ID from `my.telegram.org`.
- `TELEGRAM_API_HASH` — Telegram API hash from `my.telegram.org`.
- `TELEGRAM_SESSION` — authorized Telethon StringSession for the owner's personal account.
- `PORT` — hosting port (usually `3000`).

## Personal-account authorization

The bot deliberately does not collect login codes or two-step verification passwords in Telegram chat. The personal-account session must be created separately on a trusted device and then stored as a private EthioDeploy environment variable. Never put the session string in this repository or send it to anyone.

## Deploy

EthioDeploy should install `requirements.txt` and start the service using the `Procfile` command: `python app.py`.

Health check: `/health`.

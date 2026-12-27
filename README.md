# Telegram Personal Assistant

An owner-only Telegram control bot, prepared for a separately authorized personal Telegram account integration.

## Current status

The first deployable control-bot foundation is in place:
- Only the configured owner can use the assistant.
- Non-owner users receive exactly: `Unauthorized user.`
- The owner greeting is: `Hello boss, how can I help you?`
- HTTP health checks are available at `/` and `/health`.
- Optional Neon PostgreSQL connectivity is checked at startup.
- The bot does not collect Telegram login codes, two-step verification passwords, or session files.

**Important:** The personal Telegram account is not connected yet. The control bot and a personal Telegram user account are different Telegram identities. A separate secure authorization flow on the owner's trusted device is required before personal-account actions can be implemented.

## Files

- `app.py` — Telegram bot and HTTP health server
- `requirements.txt` — Python dependencies
- `Procfile` — hosting start command
- `.env.example` — environment variable template
- `.gitignore` — excludes secrets, caches, and session files

## Hosting setup

1. Create a Telegram bot with BotFather and copy its token.
2. Add these environment variables in EthioDeploy:
   - `BOT_TOKEN` — bot token (keep private)
   - `OWNER_TELEGRAM_ID` — owner's numeric Telegram ID (currently configured as `6939310373`)
   - `DATABASE_URL` — Neon PostgreSQL connection string (optional for the initial bot test)
   - `PORT` — use `3000` if required by the hosting service
3. Deploy from the repository. The start command is `python app.py`.
4. Open the bot and send `/start`. The owner should receive the configured greeting.
5. Check `/health` on the deployed service to confirm the HTTP process is alive.

Never commit `.env`, bot tokens, Telegram login codes, 2FA passwords, or Telegram session files.

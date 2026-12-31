# Abyss Video Uploader Telegram Bot

Telegram bot built with **Telethon (MTProto)** so it can handle large videos **up to 2 GB**, let you pick/create folders on Abyss, and reply with the direct **Embed URL** (`https://player.abyssplayer.com/{slug}`) and **iframe embed code**.

## Features
- Up to **2 GB** video download from Telegram (no 20 MB Bot API limit)
- Chunked streaming upload to Abyss (doesn't load 2 GB into RAM)
- Live download & upload progress bars inside Telegram
- Inline folder picker on every video + persistent default folder
- Create new folders right from Telegram (`/newfolder` or `➕ New Folder` button)
- Owner-only access lock (`ALLOWED_USER_IDS`)
- Auto cleanup of temp downloaded files after upload

## Setup

1. **Install dependencies:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Configure `.env`:**
   ```bash
   cp .env.example .env
   ```
   Fill in your own values in `.env` (**never share these keys in chat**):
   - `TELEGRAM_API_ID` & `TELEGRAM_API_HASH` from https://my.telegram.org
   - `TELEGRAM_BOT_TOKEN` from `@BotFather`
   - `ALLOWED_USER_IDS` (your Telegram numeric user ID from `@userinfobot`)
   - `ABYSS_API_KEY` from `dash.abyss.to`
   - Verify `ABYSS_API_BASE_URL`, `ABYSS_UPLOAD_URL`, `ABYSS_LIST_FOLDERS_PATH`, and `ABYSS_CREATE_FOLDER_PATH` against your `dash.abyss.to` API documentation.

3. **Run the bot:**
   ```bash
   python3 bot.py
   ```

## Commands
- `/start` — Status & current default folder
- `/folders` — Browse Abyss folders and set a default folder
- `/newfolder <name>` — Create a new Abyss folder
- `/clearfolder` — Clear the default folder
- `/cancel` — Cancel an active prompt
- `/help` — Usage guide

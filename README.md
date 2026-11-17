# Telegram Media Management System

Python 3.10+ application using aiogram 3 and MongoDB.

## Architecture and workflow

- **Primary Bot** serves admins and users. Admin-only commands configure publishing, gather uploads, and manage previews; deep links deliver originals to users.
- **MongoDB** stores group configuration, upload sessions, media metadata, and published-post records. It does not store media bytes.
- **Destination group** receives a preview with a clickable link to `https://t.me/PRIMARY_BOT_USERNAME?start=MEDIA_ID`.

The admin starts an upload and sends one media item or one media group. The Primary Bot saves each Telegram `file_id` and metadata without downloading the media; album updates share one receipt message. After all items arrive, press Done to choose whether to add a caption to the group post. If an uploaded item already has a caption, the admin can keep it or append more text. When the upload contains a photo, the bot shows the first uploaded photo and asks whether to use it as the preview. Yes uses that photo; No opens AUTO/MANUAL choices. AUTO extracts a frame from a video when one is present, or automatically selects an uploaded photo; MANUAL asks the admin to send another photo. Video frame generation runs on the separate Alte thumbnail worker: only after AUTO is selected, it downloads the original temporarily over Telegram MTProto, samples the first four seconds, selects the sharpest sampled frame, and removes its temporary files. This does not use the Bot API `getFile` or file-download endpoint. The bot displays the chosen preview with Confirm, Replace, and Cancel controls. After confirmation, the Primary Bot publishes the preview, caption, and access link. When a user opens the link, the same bot sends the original media using its stored Telegram `file_id`; albums are sent together as one ordered media group.

Publication metadata is committed in a MongoDB transaction when the server supports transactions (replica set/sharded cluster). Standalone MongoDB uses atomic document writes as a compatibility fallback.

## Requirements and installation

- Python 3.10 or later
- MongoDB (local or hosted)
- FFmpeg is bundled via `imageio-ffmpeg`; an external executable can be selected with `FFMPEG_PATH`
- A Primary Bot token and Telegram admin user IDs

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and set at least:

```dotenv
MONGO_URI=mongodb://localhost:27017
PRIMARY_BOT_TOKEN=...
ADMIN_IDS=123456789
```

`ADMIN_IDS` is a comma-separated list. Never commit `.env` or share the Primary Bot token in public chats.

Initialize indexes and configured admins, then start the bot:

```powershell
python init_db.py
python main.py
```

## Telegram setup

1. Add the Primary Bot to the destination group as an administrator with permission to post.
2. Start a private chat with the Primary Bot and use `/config`, then send the destination group's numeric ID (typically a negative ID such as `-100...`).
3. Use `/upload` and send a file or album. The upload prompt initially offers only Cancel; after media is received, tap Done or send `/done`. Choose whether to add or append a group-post caption, choose a preview, then confirm.
4. Customers open the group link and start the Primary Bot to receive the original media. No Storage Chat or Secondary Bot is involved.

## Thumbnail worker deployment

Deploy the main bot on Render as usual. Deploy this repository on the Alte VPS as a separate persistent Python web service with the start command `python -m alter_worker.app`. The worker needs outbound access to Telegram and must have FFmpeg available (the bundled `imageio-ffmpeg` fallback is included).

Set these environment variables on the Alte worker:

```dotenv
PRIMARY_BOT_TOKEN=<same bot token as Render>
TELEGRAM_API_ID=<from my.telegram.org>
TELEGRAM_API_HASH=<from my.telegram.org>
THUMBNAIL_WORKER_SECRET=<long random secret>
PORT=<port assigned by Alte>
```

Set these on the Render bot service:

```dotenv
THUMBNAIL_WORKER_URL=https://<your-alte-worker-domain>
THUMBNAIL_WORKER_SECRET=<same long random secret>
```

The worker exposes `GET /health` and an authenticated `POST /thumbnail`. Use HTTPS for the public worker URL. The bot token stays on Alte; Render sends only the Telegram file ID and shared secret. The worker deletes its temporary video and generated frame after returning the preview bytes.

Create a Telegram application at [my.telegram.org](https://my.telegram.org) to get `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`. The Alte worker uses those values with the same bot token to connect directly to Telegram over MTProto and download the temporary video. No Local Bot API server or Bot API file-download endpoint is used for thumbnail downloads.

## File transfer notes

Media delivery reuses the Primary Bot's Telegram file IDs. Original uploads are not stored by this application. The Alte worker briefly downloads the video through MTProto only when AUTO thumbnail generation is selected, then removes its temporary video and frame files. Users must start a private chat with the Primary Bot to receive media.

## Admin commands

- `/start` — admin menu
- `/config` — configure the destination group
- `/upload` — start an isolated upload session
- `/done` — finish intake and choose a preview
- `/cancel` — cancel the active upload
- `/status` — counts and current admin upload status
- `/media` — list entries and open edit/replace/republish/delete controls
- `/delete MEDIA_ID` — confirm deletion
- `/republish MEDIA_ID` — retry or republish a group post
- `/help` — command summary

Group posts show the supplied caption, when present, followed by the full clickable access link; they do not add a media title when no caption was supplied. Caption editing republishes the media entry with the updated caption. Replacing a preview also republishes it. Media entries are soft-deleted so their access links stop delivering.

Previously published group posts still contain links to the old Secondary Bot. Republish active entries from `/media` to create new posts with Primary Bot links.

## Tests

Run the local, network-free unit tests with:

```powershell
python -m pytest -q
```

Tests mock Telegram and MongoDB boundaries. A live acceptance test additionally requires a reachable MongoDB instance, a valid Primary Bot token, an admin Telegram account, group posting permissions, and (for frame extraction) FFmpeg.

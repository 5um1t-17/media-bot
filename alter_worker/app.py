"""Authenticated HTTP service for extracting video thumbnails on the Alte VPS."""

import asyncio
import hmac
import logging
import os
import tempfile
from asyncio import Lock
from pathlib import Path

from aiohttp import web
from pyrogram import Client

from src.config import settings
from src.media_processing import MediaProcessor

logger = logging.getLogger("alter_thumbnail_worker")
MAX_VIDEO_BYTES = int(os.getenv("THUMBNAIL_MAX_VIDEO_BYTES", str(2 * 1024**3)))
SEGMENT_SECONDS = float(os.getenv("THUMBNAIL_SEGMENT_SECONDS", "4"))


async def worker_context(app: web.Application):
    if not settings.primary_bot_token:
        raise RuntimeError("PRIMARY_BOT_TOKEN is required on the thumbnail worker.")
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        raise RuntimeError(
            "TELEGRAM_API_ID and TELEGRAM_API_HASH are required for MTProto downloads."
        )
    if not settings.thumbnail_worker_secret:
        raise RuntimeError("THUMBNAIL_WORKER_SECRET is required on the thumbnail worker.")
    session_dir = Path(tempfile.gettempdir()) / "alter-pyrogram-session"
    session_dir.mkdir(parents=True, exist_ok=True)
    telegram_client = Client(
        name="thumbnail_worker",
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        bot_token=settings.primary_bot_token,
        workdir=str(session_dir),
    )
    await telegram_client.start()
    app["telegram_client"] = telegram_client
    app["download_lock"] = Lock()
    app["processor"] = MediaProcessor()
    yield
    await telegram_client.stop()


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def create_thumbnail(request: web.Request) -> web.Response:
    configured_secret = settings.thumbnail_worker_secret or ""
    supplied_secret = request.headers.get("X-Thumbnail-Secret", "")
    if not hmac.compare_digest(supplied_secret, configured_secret):
        raise web.HTTPUnauthorized(text="Unauthorized")

    try:
        payload = await request.json()
    except (ValueError, web.HTTPException):
        raise web.HTTPBadRequest(text="Expected JSON with a file_id")
    file_id = payload.get("file_id") if isinstance(payload, dict) else None
    if not isinstance(file_id, str) or not file_id or len(file_id) > 512:
        raise web.HTTPBadRequest(text="A valid file_id is required")

    telegram_client: Client = request.app["telegram_client"]
    processor: MediaProcessor = request.app["processor"]

    with tempfile.TemporaryDirectory(prefix="alter-thumbnail-") as temp_dir:
        source_path = Path(temp_dir) / "source-video"
        preview_path = Path(temp_dir) / "preview.jpg"
        try:
            # Download directly through Telegram's MTProto client, not the
            # HTTP Bot API getFile/file endpoints. The same bot account owns
            # the file_id, so the id remains valid for this client.
            async with request.app["download_lock"]:
                downloaded_path = await telegram_client.download_media(
                    file_id, file_name=str(source_path)
                )
            if not downloaded_path or not Path(downloaded_path).is_file():
                raise web.HTTPBadGateway(text="Telegram did not return the video bytes.")
            downloaded_path = Path(downloaded_path)
            if downloaded_path.resolve() != source_path.resolve():
                os.replace(downloaded_path, source_path)

            if source_path.stat().st_size > MAX_VIDEO_BYTES:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=MAX_VIDEO_BYTES,
                    actual_size=source_path.stat().st_size,
                    text="Video exceeds the configured worker size limit.",
                )

            extracted = await processor.extract_sharpest_frame(
                str(source_path), str(preview_path), segment_seconds=SEGMENT_SECONDS
            )
            if not extracted:
                raise web.HTTPUnprocessableEntity(
                    text="Could not extract a clear frame from the first seconds of this video."
                )
            image_bytes = await asyncio.to_thread(preview_path.read_bytes)
            if len(image_bytes) > 10 * 1024 * 1024:
                raise web.HTTPUnprocessableEntity(text="Generated preview is too large.")
            return web.Response(
                body=image_bytes,
                content_type="image/jpeg",
                headers={"X-Thumbnail-Segment-Seconds": str(SEGMENT_SECONDS)},
            )
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.warning("Thumbnail processing failed (%s).", type(exc).__name__)
            raise web.HTTPBadGateway(text="Video download or frame extraction failed.")
        # TemporaryDirectory removes both source and candidate/output frames,
        # including errors and task cancellation.


def create_app() -> web.Application:
    app = web.Application(client_max_size=1024 * 1024)
    app.cleanup_ctx.append(worker_context)
    app.router.add_get("/health", health)
    app.router.add_post("/thumbnail", create_thumbnail)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "8080")))

"""HTTP client for the thumbnail worker running on the Alte VPS."""

import aiohttp

from src.config import settings


class ThumbnailWorkerError(RuntimeError):
    pass


async def request_video_thumbnail(file_id: str) -> bytes:
    if not settings.thumbnail_worker_url or not settings.thumbnail_worker_secret:
        raise ThumbnailWorkerError(
            "Thumbnail worker is not configured. Set THUMBNAIL_WORKER_URL and "
            "THUMBNAIL_WORKER_SECRET on Render."
        )

    url = settings.thumbnail_worker_url.rstrip("/") + "/thumbnail"
    timeout = aiohttp.ClientTimeout(total=900, connect=15, sock_read=900)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                url,
                json={"file_id": file_id},
                headers={"X-Thumbnail-Secret": settings.thumbnail_worker_secret},
            ) as response:
                if response.status != 200:
                    detail = (await response.text())[:500]
                    raise ThumbnailWorkerError(
                        f"Thumbnail worker returned HTTP {response.status}: {detail}"
                    )
                content_type = response.headers.get("Content-Type", "")
                if not content_type.startswith("image/jpeg"):
                    raise ThumbnailWorkerError(
                        "Thumbnail worker returned an unexpected response."
                    )
                body = await response.read()
                if not body or len(body) > 10 * 1024 * 1024:
                    raise ThumbnailWorkerError(
                        "Thumbnail worker returned an invalid or oversized image."
                    )
                return body
    except aiohttp.ClientError as exc:
        raise ThumbnailWorkerError(
            "Could not connect to the thumbnail worker on Alte."
        ) from exc
    except TimeoutError as exc:
        raise ThumbnailWorkerError(
            "Thumbnail generation timed out."
        ) from exc

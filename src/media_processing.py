"""Video preview extraction using the configured FFmpeg executable."""

import asyncio
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Tuple

import ffmpeg

from src.config import settings

logger = logging.getLogger(__name__)


class MediaProcessor:
    def __init__(self, ffmpeg_path: Optional[str] = None):
        configured_path = ffmpeg_path or settings.ffmpeg_path
        self.ffmpeg_path = shutil.which(configured_path) or configured_path
        if self.ffmpeg_path == "ffmpeg":
            try:
                import imageio_ffmpeg

                self.ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
            except ImportError:
                pass

    async def extract_video_frame(
        self,
        video_path: str,
        output_path: str,
        timestamp: Optional[str] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
    ) -> bool:
        if not os.path.isfile(video_path):
            return False
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        scale_filter = f"scale={width or -2}:{height or -2}" if width or height else "scale='min(1280,iw)':-2"
        try:
            timestamps = [timestamp] if timestamp is not None else ["1", "0"]
            for position in timestamps:
                process = await asyncio.create_subprocess_exec(
                    self.ffmpeg_path,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    position,
                    "-i",
                    video_path,
                    "-frames:v",
                    "1",
                    "-vf",
                    scale_filter,
                    "-q:v",
                    "3",
                    output_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(process.communicate(), timeout=120)
                if (
                    process.returncode == 0
                    and os.path.isfile(output_path)
                    and os.path.getsize(output_path) > 0
                ):
                    return True
            logger.warning("FFmpeg could not extract a preview frame.")
            return False
        except (OSError, asyncio.TimeoutError) as exc:
            logger.warning("FFmpeg frame extraction could not complete: %s", type(exc).__name__)
            return False

    async def extract_frame_from_video_bytes(
        self,
        video_bytes: bytes,
        output_path: str,
        timestamp: Optional[str] = None,
    ) -> bool:
        source_path = f"{output_path}.source"
        try:
            Path(source_path).parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(Path(source_path).write_bytes, video_bytes)
            return await self.extract_video_frame(source_path, output_path, timestamp)
        finally:
            try:
                os.remove(source_path)
            except FileNotFoundError:
                pass

    async def extract_sharpest_frame(
        self,
        video_path: str,
        output_path: str,
        segment_seconds: float = 4.0,
        samples_per_second: int = 3,
    ) -> bool:
        """Choose the sharpest sampled frame from the start of a video.

        FFmpeg decodes only the requested initial segment. Candidate frames are
        scored with the variance of a Laplacian edge filter; higher scores
        generally indicate more in-focus detail.
        """
        if not os.path.isfile(video_path):
            return False

        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            from PIL import Image, ImageFilter, ImageStat
        except ImportError:
            logger.error("Pillow is required to score thumbnail sharpness.")
            return False

        with tempfile.TemporaryDirectory(prefix="media-thumb-") as candidate_dir:
            candidate_pattern = str(Path(candidate_dir) / "frame-%03d.jpg")
            process = None
            try:
                process = await asyncio.create_subprocess_exec(
                    self.ffmpeg_path,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    video_path,
                    "-t",
                    str(max(0.5, segment_seconds)),
                    "-vf",
                    f"fps={max(1, samples_per_second)},scale='min(1280,iw)':-2",
                    "-frames:v",
                    str(max(1, int(segment_seconds * samples_per_second) + 2)),
                    "-q:v",
                    "2",
                    candidate_pattern,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
                if process.returncode != 0:
                    logger.warning(
                        "FFmpeg thumbnail sampling failed: %s",
                        stderr.decode("utf-8", errors="replace")[-500:],
                    )
                    return False

                candidates = sorted(Path(candidate_dir).glob("frame-*.jpg"))
                if not candidates:
                    logger.warning("FFmpeg produced no thumbnail candidates.")
                    return False

                laplacian = ImageFilter.Kernel(
                    (3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128
                )

                def sharpness(path: Path) -> float:
                    with Image.open(path) as image:
                        edges = image.convert("L").filter(laplacian)
                        return float(ImageStat.Stat(edges).var[0])

                best = max(candidates, key=sharpness)
                await asyncio.to_thread(shutil.copyfile, best, output_path)
                return os.path.isfile(output_path) and os.path.getsize(output_path) > 0
            except asyncio.CancelledError:
                if process and process.returncode is None:
                    process.kill()
                    await process.wait()
                raise
            except (OSError, asyncio.TimeoutError, ValueError) as exc:
                if process and process.returncode is None:
                    process.kill()
                    await process.wait()
                logger.warning(
                    "Sharpest-frame extraction failed (%s).", type(exc).__name__
                )
                return False

    def get_video_dimensions(self, video_path: str) -> Optional[Tuple[int, int]]:
        try:
            probe = ffmpeg.probe(video_path)
            stream = next(
                (item for item in probe["streams"] if item.get("codec_type") == "video"),
                None,
            )
            if stream:
                return int(stream["width"]), int(stream["height"])
        except (ffmpeg.Error, KeyError, StopIteration, ValueError, OSError):
            return None
        return None

    def get_video_duration(self, video_path: str) -> Optional[float]:
        try:
            probe = ffmpeg.probe(video_path)
            return float(probe.get("format", {}).get("duration", 0))
        except (ffmpeg.Error, KeyError, ValueError, OSError):
            return None


media_processor = MediaProcessor()

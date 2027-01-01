"""Fetching and converting media: downloads from Discord's media proxy and gif conversion."""

import asyncio
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import aiohttp

import config
from constants import MAIN_LOG, Warn

DISCORD_MEDIA_HOSTS = ("discordapp.net", "discordapp.com", "discord.com")


def filename_from_url(url: str, fallback: str) -> str:
    return Path(urlparse(url).path).name or fallback


def is_gif(url_or_filename: str, content_type: str | None = None) -> bool:
    return content_type == "image/gif" or urlparse(url_or_filename).path.lower().endswith(".gif")


async def download(url: str) -> tuple[bytes, str] | None:
    """Download media through Discord's CDN/media proxy. Returns (data, content type), or None on any problem.

    Only Discord hosts are allowed, so an embed can never make the bot fetch an arbitrary address.
    """
    host = urlparse(url).hostname or ""
    if not any(host == allowed or host.endswith("." + allowed) for allowed in DISCORD_MEDIA_HOSTS):
        return None
    max_bytes = config.MEDIA_DOWNLOAD_MAX_MB * 1024 * 1024
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            async with session.get(url) as response:
                if response.status != 200 or (response.content_length or 0) > max_bytes:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):  # read() alone returns partial data
                    data += chunk
                    if len(data) > max_bytes:
                        return None
                return bytes(data), response.content_type
    except Exception as e:
        MAIN_LOG.log(Warn(f"Failed to download {url}: {e}"))
        return None


def _ffmpeg(*args: str) -> bytes:
    """Run ffmpeg and return what it wrote to stdout."""
    return subprocess.run([config.FFMPEG_PATH, "-y", "-loglevel", "error", *args],
                          check=True, capture_output=True, timeout=120).stdout


def _convert_gif(data: bytes) -> tuple[str, bytes] | None:
    with tempfile.TemporaryDirectory() as folder:
        # no file extension on purpose: plenty of ".gif" files are really webp/png/mp4, and without an
        # extension ffmpeg works out the real format from the contents
        source = Path(folder, "in")
        source.write_bytes(data)
        try:
            # one checksum line per decoded frame: a single distinct checksum means the gif never changes
            frame_lines = [line for line in _ffmpeg("-i", str(source), "-f", "framemd5", "-").decode().splitlines()
                           if line.strip() and not line.startswith("#")]
            if len({line.split(",")[-1].strip() for line in frame_lines}) <= 1:
                target = Path(folder, "out.png")
                _ffmpeg("-i", str(source), "-frames:v", "1", str(target))
                return "image", target.read_bytes()

            target = Path(folder, "out.mp4")
            _ffmpeg("-i", str(source), "-movflags", "+faststart", "-pix_fmt", "yuv420p",
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",  # h264 needs even dimensions
                    str(target))
            return "video", target.read_bytes()
        except FileNotFoundError:
            MAIN_LOG.log(Warn(f"ffmpeg not found ('{config.FFMPEG_PATH}'), gifs can't be converted."))
        except (subprocess.SubprocessError, OSError) as e:
            MAIN_LOG.log(Warn(f"gif conversion failed: {(getattr(e, 'stderr', None) or b'').decode(errors='replace') or e}"))
        return None


async def convert_gif(data: bytes) -> tuple[str, bytes] | None:
    """Turn a gif into something the model can look at.

    Returns ("video", mp4 bytes) for an animated gif, or ("image", png bytes) when the gif has a
    single frame or all of its frames are identical. None if that's switched off, ffmpeg is
    missing, or the conversion fails.
    """
    if not config.FEATURE_FLAGS["gif_support"]:
        return None
    converted = await asyncio.to_thread(_convert_gif, data)
    if converted and converted[0] == "video" and not config.FEATURE_FLAGS["video_support"]:
        return None
    return converted

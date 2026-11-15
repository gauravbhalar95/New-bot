import os
import gc
import logging
import re
import time
import asyncio
import aiohttp
import subprocess
import secrets
import tempfile
import shutil
from html import escape
from datetime import datetime, timezone

from telebot import types
from telebot.async_telebot import AsyncTeleBot

from python.Meganz.config import add_account, list_accounts, get_account
from config import API_TOKEN, ADMIN_IDS, DOWNLOAD_DIR, FFMPEG_PATH, TELEGRAM_FILE_LIMIT, INSTAGRAM_AUTO_LOGIN, INSTAGRAM_COOKIE_REFRESH_HOURS, MINIAPP_URL, WEBHOOK_URL, YOUTUBE_FILE, YOUTUBE_COOKIES_URL, YOUTUBE_COOKIE_REFRESH_HOURS, MEGA_EMAIL, MEGA_PASSWORD
from utils.browser_downloads import register_download, is_registered_path
from utils.rename_utility import rename_downloaded_file
from utils.youtube_cookie_manager import auto_refresh_task as youtube_cookie_auto_refresh_task
from utils.cookie_upload_manager import get_cookie_target, install_cookie_file, cookie_file_status, MAX_COOKIE_BYTES
from handlers.youtube_handler import process_youtube, extract_audio_ffmpeg
from utils.instagram_cookies import (
    save_instagram_client_state,
    get_saved_instagram_sessionid,
    refresh_instagram_session,
)
from handlers.instagram_handler import process_instagram
from handlers.instagram_tools import download_instagram_dp, download_instagram_stories
from handlers.threads_handler import process_threads
from handlers.facebook_handlers import process_facebook
from handlers.common_handler import process_adult
from handlers.x_handler import download_twitter_media
from handlers.trim_handlers import process_video_trim, process_audio_trim
from utils.logger import setup_logging
from utils.instagram_auth_recovery import (
    build_instagram_auth_message,
    is_instagram_auth_error,
    open_instagram_login_page,
)

MAX_MEMORY_USAGE = 500 * 1024 * 1024
MAX_CONCURRENT_DOWNLOADS = 2
CLEANUP_INTERVAL = 300
MAX_DOWNLOAD_RETRIES = 3
PROGRESS_INTERVAL = 5
SPLIT_TARGET_RATIO = 0.85
MAX_UPLOAD_PART_SIZE = 45 * 1024 * 1024

logger = setup_logging(logging.DEBUG)

bot = AsyncTeleBot(API_TOKEN, parse_mode="HTML")

download_queue = asyncio.Queue()
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
active_downloads = set()
active_tasks = {}
cancelled_downloads = set()

# Short-lived inline-button requests.
INLINE_REQUEST_TTL = 600
inline_requests = {}
trim_requests = {}

# Short-lived storage for YouTube quality-picker requests.
# Telegram callback_data is limited to 64 bytes, so never put the full URL
# directly into callback_data.
YOUTUBE_REQUEST_TTL = 600
youtube_quality_requests = {}

PLATFORM_PATTERNS = {
    "YouTube": re.compile(r"(youtube\.com|youtu\.be)", re.IGNORECASE),
    "Instagram": re.compile(r"instagram\.com", re.IGNORECASE),
    "Threads": re.compile(r"(threads\.net|threads\.com)", re.IGNORECASE),
    "Facebook": re.compile(r"facebook\.com", re.IGNORECASE),
    "Twitter/X": re.compile(r"(x\.com|twitter\.com)", re.IGNORECASE),
    "Adult": re.compile(
        r"(pornhub\.com|xvideos\.com|redtube\.com|xhamster\.com|xnxx\.com)",
        re.IGNORECASE,
    ),
}

PLATFORM_HANDLERS = {
    "YouTube": process_youtube,
    "Instagram": process_instagram,
    "Threads": process_threads,
    "Facebook": process_facebook,
    "Twitter/X": download_twitter_media,
    "Adult": process_adult,
    "Other": process_adult,
}


def get_current_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def check_memory_usage():
    try:
        import psutil
        memory_usage = psutil.Process(os.getpid()).memory_info().rss
        logger.debug(
            "[{}] Current memory usage: {:.2f} MB",
            get_current_utc(),
            memory_usage / 1024 / 1024,
        )
        return memory_usage < MAX_MEMORY_USAGE
    except Exception as e:
        logger.error("Memory check error: {}", e)
        return True




def build_instagram_auth_keyboard():
    if not MINIAPP_URL:
        return None
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "🔐 Open Instagram Mini App",
            web_app=types.WebAppInfo(url=MINIAPP_URL),
        )
    )
    return markup


async def send_message(chat_id, text):
    try:
        return await bot.send_message(chat_id, text)
    except Exception as e:
        logger.error("Error sending message: {}", e, exc_info=True)
        return None


def detect_platform(url):
    """Route known platforms to their dedicated handlers and other HTTP URLs
    through the generic yt-dlp extractor. yt-dlp supports many more sites than
    a hard-coded domain list, including newly added extractors.
    """
    from urllib.parse import urlsplit

    for platform, pattern in PLATFORM_PATTERNS.items():
        if pattern.search(url):
            return platform

    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
            return "Other"
    except ValueError:
        pass
    return None


def detect_media_type(url):
    """Identify the likely media type from the URL without downloading it."""
    platform = detect_platform(url)
    if not platform:
        return "unknown"

    if platform == "Instagram":
        path_match = re.search(
            r"instagram\.com/([^/?#]+)",
            url,
            re.IGNORECASE,
        )
        if path_match:
            kind = path_match.group(1).lower()
            if kind == "reel":
                return "reel"
            if kind in {"reels", "tv", "videos"}:
                return "video"
            if kind in {"p", "post"}:
                # Instagram /p/ can contain either an image, carousel, or video.
                return "image_or_video"
            if kind in {"stories", "story"}:
                return "story"
        return "instagram"

    if platform == "YouTube":
        if re.search(r"(youtube\.com/shorts/)", url, re.IGNORECASE):
            return "short"
        return "video"

    if platform in {"Facebook", "Twitter/X", "Threads", "Adult", "Other"}:
        return "video"

    return "video"


def media_type_label(url):
    labels = {
        "reel": "🎞️ Instagram Reel",
        "short": "⚡ YouTube Short",
        "video": "🎥 Video",
        "image_or_video": "🖼️/🎥 Instagram Post (auto-detect)",
        "story": "📸 Instagram Story",
        "instagram": "📱 Instagram Media",
        "unknown": "❓ Unknown Media",
    }
    return labels.get(detect_media_type(url), "❓ Unknown Media")


async def run_blocking(function, *args):
    return await asyncio.to_thread(function, *args)


def get_video_duration(file_path):
    """Read duration with ffprobe, falling back to ffmpeg when ffprobe is absent."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            probe = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    file_path,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                duration = float(probe.stdout.strip().splitlines()[0])
                if duration > 0:
                    return duration
        except (OSError, ValueError, subprocess.TimeoutExpired):
            logger.warning("ffprobe duration lookup failed; trying ffmpeg")

    # imageio-ffmpeg bundles ffmpeg but not always ffprobe. Its input
    # inspection output still includes a Duration field.
    probe = subprocess.run(
        [FFMPEG_PATH, "-hide_banner", "-i", file_path],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    output = (probe.stderr or "") + "\n" + (probe.stdout or "")
    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
        output,
    )
    if not match:
        raise RuntimeError(
            "Could not determine video duration; ffprobe is unavailable and "
            "ffmpeg did not report a Duration field."
        )
    hours, minutes, seconds = match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if duration <= 0:
        raise RuntimeError("Video duration is zero or unavailable")
    return duration


def split_large_file(file_path):
    """Split a large video into Telegram-safe MP4 parts."""
    file_size = os.path.getsize(file_path)

    if file_size <= MAX_UPLOAD_PART_SIZE:
        return [file_path]

    directory = os.path.dirname(file_path) or "."
    base, ext = os.path.splitext(file_path)
    target_size = int(MAX_UPLOAD_PART_SIZE * 0.80)

    duration = get_video_duration(file_path)

    # First try stream-copy splitting. This is fast and preserves quality.
    seconds = max(3, int(duration * target_size / file_size))

    def cleanup_parts():
        prefix = os.path.basename(base) + ".part"
        for name in os.listdir(directory):
            if name.startswith(prefix):
                try:
                    os.remove(os.path.join(directory, name))
                except OSError:
                    pass

    def collect_parts():
        prefix = os.path.basename(base) + ".part"
        return sorted(
            os.path.join(directory, name)
            for name in os.listdir(directory)
            if name.startswith(prefix)
            and os.path.isfile(os.path.join(directory, name))
        )

    for attempt in range(1, 7):
        cleanup_parts()
        pattern = f"{base}.part%03d.mp4"

        process = subprocess.run(
            [
                FFMPEG_PATH, "-hide_banner", "-loglevel", "error",
                "-y", "-i", file_path,
                "-map", "0:v:0", "-map", "0:a?",
                "-c", "copy",
                "-f", "segment",
                "-segment_time", str(seconds),
                "-reset_timestamps", "1",
                "-segment_format", "mp4",
                pattern,
            ],
            capture_output=True,
            text=True,
            timeout=900,
        )

        parts = collect_parts()

        if process.returncode == 0 and parts:
            sizes = [os.path.getsize(p) for p in parts]
            if all(size <= MAX_UPLOAD_PART_SIZE for size in sizes):
                logger.info(
                    "Split %s into %d parts; largest %.2f MB",
                    file_path,
                    len(parts),
                    max(sizes) / 1024 / 1024,
                )
                try:
                    os.remove(file_path)
                except OSError:
                    pass
                return parts

        logger.warning(
            f"Stream-copy split attempt {attempt} failed "
            f"(code={process.returncode}, seconds={seconds}): "
            f"{process.stderr.strip()[-1500:]}"
        )

        cleanup_parts()
        seconds = max(3, seconds // 2)

    # Fallback: re-encode each segment. This handles videos whose keyframes,
    # timestamps, or container layout prevent reliable stream-copy splitting.
    logger.warning(f"Using re-encode fallback for large file: {file_path}")
    seconds = max(3, int(duration * target_size / file_size))

    for attempt in range(1, 7):
        cleanup_parts()
        pattern = f"{base}.part%03d.mp4"

        process = subprocess.run(
            [
                FFMPEG_PATH, "-hide_banner", "-loglevel", "error",
                "-y", "-i", file_path,
                "-map", "0:v:0", "-map", "0:a?",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                "-c:a", "aac", "-b:a", "128k",
                "-f", "segment",
                "-segment_time", str(seconds),
                "-reset_timestamps", "1",
                "-movflags", "+faststart",
                "-segment_format", "mp4",
                pattern,
            ],
            capture_output=True,
            text=True,
            timeout=1800,
        )

        parts = collect_parts()

        if process.returncode == 0 and parts:
            sizes = [os.path.getsize(p) for p in parts]
            if all(size <= MAX_UPLOAD_PART_SIZE for size in sizes):
                logger.info(
                    "Re-encoded split produced %d parts; largest %.2f MB",
                    len(parts),
                    max(sizes) / 1024 / 1024,
                )
                try:
                    os.remove(file_path)
                except OSError:
                    pass
                return parts

        logger.warning(
            f"Re-encode split attempt {attempt} failed "
            f"(code={process.returncode}, seconds={seconds}): "
            f"{process.stderr.strip()[-1500:]}"
        )
        cleanup_parts()
        seconds = max(3, seconds // 2)

    raise RuntimeError(
        f"Unable to split video below "
        f"{MAX_UPLOAD_PART_SIZE / 1024 / 1024:.0f} MB after all attempts"
    )


def compress_video_for_telegram(file_path):
    """Try a size-reducing H.264/AAC transcode; return the smaller file or original."""
    extension = os.path.splitext(file_path)[1].lower()
    if extension not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
        return file_path
    compressed_path = os.path.splitext(file_path)[0] + "_compressed.mp4"
    command = [FFMPEG_PATH, "-y", "-i", file_path, "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", compressed_path]
    try:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
        if os.path.isfile(compressed_path) and os.path.getsize(compressed_path) < os.path.getsize(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
            return compressed_path
    except Exception as exc:
        logger.warning("Video compression attempt failed for %s: %s", file_path, exc)
    try:
        if os.path.exists(compressed_path):
            os.remove(compressed_path)
    except OSError:
        pass
    return file_path


LONG_VIDEO_SCREENSHOT_THRESHOLD_SECONDS = 180
LONG_VIDEO_SCREENSHOT_INTERVAL_SECONDS = 60
MAX_LONG_VIDEO_SCREENSHOTS = 10


def extract_video_screenshots(file_path):
    """Extract up to ten preview frames from videos longer than three minutes.

    Frames are captured every 60 seconds (starting at 60s) and stored in a
    temporary directory so they can be removed after being sent to Telegram.
    Returns (frame_paths, duration_seconds, temp_dir).
    """
    duration = get_video_duration(file_path)
    if duration <= LONG_VIDEO_SCREENSHOT_THRESHOLD_SECONDS:
        return [], duration, None

    temp_dir = tempfile.mkdtemp(prefix="long_video_frames_")
    frame_paths = []
    try:
        for timestamp in range(
            LONG_VIDEO_SCREENSHOT_INTERVAL_SECONDS,
            int(duration),
            LONG_VIDEO_SCREENSHOT_INTERVAL_SECONDS,
        ):
            if len(frame_paths) >= MAX_LONG_VIDEO_SCREENSHOTS:
                break
            frame_path = os.path.join(temp_dir, f"frame_{timestamp:06d}.jpg")
            result = subprocess.run(
                [
                    FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", str(timestamp), "-i", file_path,
                    "-frames:v", "1", "-vf", "scale=960:-2",
                    "-q:v", "3", frame_path,
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if result.returncode == 0 and os.path.isfile(frame_path) and os.path.getsize(frame_path) > 0:
                frame_paths.append((frame_path, timestamp))
            else:
                logger.warning(
                    "Could not extract video frame at %ss: {}",
                    timestamp,
                    result.stderr.strip()[-500:],
                )
        return frame_paths, duration, temp_dir
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


async def send_long_video_screenshots(chat_id, frame_paths, duration):
    """Send extracted frames individually to avoid Telegram album limits."""
    if not frame_paths:
        return
    await send_message(
        chat_id,
        f"🎞️ <b>Long video screenshots</b>\n"
        f"⏱ Video length: {int(duration // 60)}m {int(duration % 60)}s\n"
        f"🖼️ Sending {len(frame_paths)} frames (about every minute).",
    )
    for index, (frame_path, timestamp) in enumerate(frame_paths, start=1):
        caption = (
            f"📸 Screenshot {index}/{len(frame_paths)} · "
            f"{timestamp // 60:02d}:{timestamp % 60:02d}"
        )
        await bot.send_photo(
            chat_id,
            types.InputFile(frame_path, file_name=os.path.basename(frame_path)),
            caption=caption,
        )

def make_browser_download_url(file_path, source_url=None):
    """Register the existing file path without renaming it behind the caller's back.

    Renaming here used to leave send_downloaded_file() holding the old path.
    Telegram then tried to upload a file that no longer existed. Keep the
    already-renamed filename intact for both Telegram and the Chrome link.
    """
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Download file does not exist: {file_path}")

    token = register_download(file_path)
    base_url = WEBHOOK_URL.rstrip("/")
    for suffix in ("/webhook", "/telegram-webhook"):
        if base_url.endswith(suffix):
            base_url = base_url[:-len(suffix)]
            break
    return f"{base_url}/download/{token}"
async def send_browser_download_link(chat_id, file_path):
    url = make_browser_download_url(file_path)
    name = escape(os.path.basename(file_path))
    size_mb = os.path.getsize(file_path) / (1024 * 1024)
    await send_message(
        chat_id,
        f"📦 <b>File is too large to send in Telegram.</b>\n"
        f"📄 {name}\n"
        f"📏 {size_mb:.2f} MB\n\n"
        f"🌐 <a href=\"{escape(url, quote=True)}\">Open download page in Chrome</a>\n"
        f"⏳ This link expires in 24 hours.",
    )

async def _send_telegram_file(method, chat_id, file_path, **kwargs):
    """Send a local file with bounded retries for transient network failures."""
    for attempt in range(1, 4):
        try:
            # Reopen the file for every attempt; the previous request may have
            # consumed the file handle before the connection was interrupted.
            media = types.InputFile(
                file_path,
                file_name=os.path.basename(file_path),
            )
            return await method(chat_id, media, **kwargs)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.warning(
                "Telegram %s network failure (attempt %s/3)",
                getattr(method, "__name__", "file upload"),
                attempt,
                exc_info=True,
            )
            if attempt == 3:
                raise
            await asyncio.sleep(attempt * 2)


async def send_downloaded_file(chat_id, file_path, is_audio=False, cancel_key=None, source_url=None):
    if cancel_key in cancelled_downloads:
        return False

    extension = os.path.splitext(file_path)[1].lower()
    image_extensions = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    caption = source_url if source_url else None
    reply_markup = None
    if WEBHOOK_URL and os.path.isfile(file_path):
        try:
            download_url = make_browser_download_url(file_path, source_url=source_url)
            reply_markup = types.InlineKeyboardMarkup()
            reply_markup.add(types.InlineKeyboardButton("⬇️ Download in Chrome", url=download_url))
        except Exception as exc:
            logger.warning("Could not create browser download button: %s", exc, exc_info=True)

    if extension in image_extensions:
        try:
            await _send_telegram_file(bot.send_photo, chat_id, file_path, caption=caption, reply_markup=reply_markup)
        except Exception as photo_error:
            logger.warning("send_photo failed; sending image as document: {}", photo_error, exc_info=True)
            await _send_telegram_file(bot.send_document, chat_id, file_path, caption=caption, reply_markup=reply_markup)
        return True

    if is_audio:
        await _send_telegram_file(bot.send_audio, chat_id, file_path, caption=caption, reply_markup=reply_markup)
        return True

    try:
        await _send_telegram_file(bot.send_video, chat_id, file_path, supports_streaming=True, caption=caption, reply_markup=reply_markup)
        return True
    except Exception as video_error:
        logger.warning("send_video failed; sending original file as document: {}", video_error, exc_info=True)
        await _send_telegram_file(bot.send_document, chat_id, file_path, caption=caption, reply_markup=reply_markup)
        return True
async def get_media_info(url):
    """Get lightweight metadata for the media preview feature."""
    try:
        import yt_dlp
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 10,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, url, False)
        if not info:
            return None

        duration = info.get("duration")
        if duration:
            minutes, seconds = divmod(int(duration), 60)
            duration_text = f"{minutes}:{seconds:02d}"
        else:
            duration_text = "Unknown"

        return {
            "title": info.get("title") or "Unknown",
            "duration": duration_text,
            "uploader": info.get("uploader") or info.get("channel") or "Unknown",
            "width": info.get("width"),
            "height": info.get("height"),
        }
    except Exception as e:
        logger.debug("Media info unavailable for %s: %s", url, e)
        return None


async def process_download(
    message,
    url,
    is_audio=False,
    is_video_trim=False,
    is_audio_trim=False,
    start_time=None,
    end_time=None,
    quality=None,
    is_image=False,
):
    download_id = f"{message.chat.id}_{time.time_ns()}"
    progress_message = None
    progress_task = None

    try:
        if not check_memory_usage():
            await send_message(
                message.chat.id,
                "⚠️ Server is currently under high load. Please try again later.",
            )
            return

        active_downloads.add(download_id)
        active_tasks[download_id] = asyncio.current_task()

        async with download_semaphore:
            if is_image:
                request_type = "Image Download"
            elif is_audio:
                request_type = "Audio Download"
            elif is_video_trim:
                request_type = "Video Trimming"
            elif is_audio_trim:
                request_type = "Audio Trimming"
            else:
                request_type = "Video Download"

            progress_message = await send_message(
                message.chat.id,
                f"📥 Processing {request_type.lower()}...\n"
                f"🆔 Cancel ID: <code>{download_id}</code>",
            )

            async def update_progress():
                started = time.monotonic()
                while True:
                    await asyncio.sleep(PROGRESS_INTERVAL)
                    if not progress_message or download_id in cancelled_downloads:
                        return
                    elapsed = int(time.monotonic() - started)
                    try:
                        await bot.edit_message_text(
                            f"📥 Downloading...\n"
                            f"⏱ Elapsed: {elapsed}s\n"
                            f"🆔 Cancel ID: <code>{download_id}</code>",
                            message.chat.id,
                            progress_message.message_id,
                        )
                    except Exception:
                        return

            progress_task = asyncio.create_task(update_progress())

            platform = detect_platform(url)
            if not platform:
                await send_message(message.chat.id, "⚠️ Unsupported URL.")
                return

            result = None
            last_error = None
            instagram_auth_notified = False

            # Instagram image extraction already has its own authenticated/fallback
            # handling. Re-running the entire extractor after a 401/403 or redirect
            # failure only repeats the same noisy Instagram requests. Keep image
            # downloads to one controlled attempt; normal media keeps the usual retries.
            max_attempts = 1 if is_image else MAX_DOWNLOAD_RETRIES

            for attempt in range(1, max_attempts + 1):
                if download_id in cancelled_downloads:
                    await send_message(message.chat.id, "🛑 Download cancelled.")
                    return

                try:
                    if platform == "Instagram" and detect_media_type(url) == "story":
                        result = await run_blocking(download_instagram_story_url, url)
                    elif is_image:
                        if platform != "Instagram":
                            last_error = "Image download is currently supported for Instagram links only."
                            result = None
                        else:
                            result = await run_blocking(
                                process_instagram_images, url
                            )
                    elif is_video_trim:
                        result = await run_blocking(
                            process_video_trim, url, start_time, end_time, quality
                        )
                    elif is_audio_trim:
                        result = await run_blocking(
                            process_audio_trim, url, start_time, end_time
                        )
                    elif is_audio:
                        result = await run_blocking(extract_audio_ffmpeg, url)
                    else:
                        if platform == "YouTube":
                            result = await run_blocking(
                                process_youtube, url, quality
                            )
                        else:
                            result = await run_blocking(
                                PLATFORM_HANDLERS[platform], url
                            )

                    if result:
                        break
                    last_error = "No media returned"
                except Exception as e:
                    last_error = str(e)
                    if (
                        platform == "Instagram"
                        and is_instagram_auth_error(e)
                        and not instagram_auth_notified
                    ):
                        browser_opened = open_instagram_login_page()
                        await bot.send_message(
                            message.chat.id,
                            build_instagram_auth_message(browser_opened),
                            reply_markup=build_instagram_auth_keyboard(),
                        )
                        instagram_auth_notified = True
                    logger.warning(
                        "Download attempt {}/{} failed: {}",
                        attempt, MAX_DOWNLOAD_RETRIES, e,
                        exc_info=True,
                    )

                if attempt < MAX_DOWNLOAD_RETRIES:
                    await send_message(
                        message.chat.id,
                        f"🔄 Download failed. Retrying ({attempt + 1}/{max_attempts})...",
                    )
                    await asyncio.sleep(2 * attempt)

            if download_id in cancelled_downloads:
                await send_message(message.chat.id, "🛑 Download cancelled.")
                return

            if not result:
                if (
                    platform == "Instagram"
                    and is_instagram_auth_error(last_error)
                    and not instagram_auth_notified
                ):
                    browser_opened = open_instagram_login_page()
                    await bot.send_message(
                        message.chat.id,
                        build_instagram_auth_message(browser_opened),
                        reply_markup=build_instagram_auth_keyboard(),
                    )
                    instagram_auth_notified = True
                await send_message(
                    message.chat.id,
                    f"❌ Download failed after {max_attempts} attempt(s).\n"
                    f"{escape(str(last_error or ''))}",
                )
                return

            # Handlers may return:
            #   - a single file path
            #   - a list of file paths (Instagram image/carousel)
            #   - (path_or_paths, size, error) tuples
            if isinstance(result, tuple):
                first = result[0] if result else None
                if isinstance(first, (list, tuple)):
                    file_paths = list(first)
                elif first:
                    file_paths = [first]
                else:
                    file_paths = []
            elif isinstance(result, (list, tuple)):
                file_paths = list(result)
            else:
                file_paths = [result]

            if not file_paths:
                await send_message(message.chat.id, "❌ Download failed. No media found.")
                return

            for original_path in file_paths:
                if download_id in cancelled_downloads:
                    await send_message(message.chat.id, "🛑 Download cancelled.")
                    return

                if not original_path or not os.path.exists(original_path):
                    logger.warning("File does not exist: %s", original_path)
                    continue

                # Name each downloaded asset using the uploader/creator when available.
                # URL-based username extraction is a fallback for profile-style links.
                try:
                    media_info = await get_media_info(url)
                    uploader = media_info.get("uploader") if media_info else None
                    original_path = await run_blocking(
                        rename_downloaded_file, original_path, uploader, url
                    )
                except Exception as rename_error:
                    logger.warning("Could not rename downloaded file: %s", rename_error, exc_info=True)

                actual_size = os.path.getsize(original_path)

                # For long videos, send preview screenshots at one-minute intervals
                # before compression/splitting potentially removes the source file.
                screenshot_dir = None
                if (
                    not (is_audio or is_audio_trim)
                    and os.path.splitext(original_path)[1].lower()
                    in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
                ):
                    try:
                        frames, video_duration, screenshot_dir = await run_blocking(
                            extract_video_screenshots, original_path
                        )
                        if frames:
                            await send_long_video_screenshots(
                                message.chat.id, frames, video_duration
                            )
                    except Exception as screenshot_error:
                        logger.warning(
                            "Long-video screenshot feature failed for %s: {}",
                            original_path,
                            screenshot_error,
                            exc_info=True,
                        )
                    finally:
                        if screenshot_dir:
                            shutil.rmtree(screenshot_dir, ignore_errors=True)

                # X/Twitter videos larger than the single-message threshold are
                # delivered through the Chrome download page as one complete file.
                # Do not compress or split them into multiple Telegram parts.
                if platform == "Twitter/X" and actual_size > MAX_UPLOAD_PART_SIZE:
                    try:
                        await send_browser_download_link(message.chat.id, original_path)
                    except Exception as link_error:
                        logger.error("Could not create X browser download link: %s", link_error, exc_info=True)
                        await send_message(message.chat.id, "❌ X video is too large and its Chrome download link could not be created.")
                    continue

                # First try a smaller H.264/AAC version for large video files.
                if actual_size > MAX_UPLOAD_PART_SIZE and not (is_audio or is_audio_trim):
                    try:
                        original_path = await run_blocking(compress_video_for_telegram, original_path)
                        actual_size = os.path.getsize(original_path)
                    except Exception as compress_error:
                        logger.warning("Video compression attempt failed: %s", compress_error, exc_info=True)

                # Oversized files get a temporary browser download link.
                if actual_size > TELEGRAM_FILE_LIMIT:
                    try:
                        await send_browser_download_link(message.chat.id, original_path)
                    except Exception as link_error:
                        logger.error("Could not create browser download link: %s", link_error, exc_info=True)
                        await send_message(message.chat.id, "❌ File is too large and browser download link could not be created.")
                    continue

                if (
                    actual_size > MAX_UPLOAD_PART_SIZE
                    and not (is_audio or is_audio_trim)
                ):
                    try:
                        parts = await run_blocking(split_large_file, original_path)
                    except Exception as split_error:
                        logger.error(f"File split failed: {split_error}", exc_info=True)
                        try:
                            if os.path.exists(original_path):
                                await send_browser_download_link(message.chat.id, original_path)
                            else:
                                await send_message(message.chat.id, f"❌ File is too large and could not be split: {escape(str(split_error))}")
                        except Exception as link_error:
                            logger.error("Fallback link creation failed: %s", link_error, exc_info=True)
                            await send_message(message.chat.id, f"❌ File is too large and could not be split: {escape(str(split_error))}")
                        continue
                else:
                    parts = [original_path]

                for part_index, file_path in enumerate(parts, start=1):
                    if download_id in cancelled_downloads:
                        await send_message(message.chat.id, "🛑 Download cancelled.")
                        return

                    try:
                        if len(parts) > 1:
                            await send_message(
                                message.chat.id,
                                f"📦 Sending part {part_index}/{len(parts)}...",
                            )

                        await send_downloaded_file(
                            message.chat.id,
                            file_path,
                            is_audio=is_audio or is_audio_trim,
                            cancel_key=download_id,
                            source_url=url if platform == "Threads" else None,
                        )

                        logger.info("Successfully sent: %s", file_path)
                    except Exception as send_error:
                        logger.error("Error sending file: %s", send_error, exc_info=True)
                        try:
                            if os.path.exists(file_path):
                                await send_browser_download_link(message.chat.id, file_path)
                            else:
                                await send_message(message.chat.id, f"❌ Telegram upload failed and original file is unavailable: {escape(str(send_error))}")
                        except Exception as link_error:
                            logger.error("Browser download fallback failed: %s", link_error, exc_info=True)
                            await send_message(message.chat.id, f"❌ File send failed: {escape(str(send_error))}")
                    finally:
                        try:
                            if os.path.exists(file_path) and not is_registered_path(file_path):
                                os.remove(file_path)
                        except Exception as cleanup_error:
                            logger.error("Cleanup error for %s: %s", file_path, cleanup_error)

    except asyncio.CancelledError:
        logger.info("Download task cancelled: %s", download_id)
        raise
    except Exception as e:
        logger.error("Processing error: {}", e, exc_info=True)
        await send_message(message.chat.id, f"❌ An error occurred: {escape(str(e))}")
    finally:
        if progress_task:
            progress_task.cancel()
        active_tasks.pop(download_id, None)
        active_downloads.discard(download_id)
        cancelled_downloads.discard(download_id)
        gc.collect()


async def worker():
    while True:
        task = await download_queue.get()
        try:
            await process_download(*task)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Worker error: %s", e, exc_info=True)
            try:
                await send_message(task[0].chat.id, f"❌ Worker error: {e}")
            except Exception:
                pass
        finally:
            download_queue.task_done()


async def cleanup_files():
    while True:
        try:
            temp_dir = "downloads"
            if os.path.exists(temp_dir):
                now = time.time()

                for filename in os.listdir(temp_dir):
                    filepath = os.path.join(temp_dir, filename)
                    try:
                        if (
                            os.path.isfile(filepath)
                            and now - os.path.getctime(filepath) > 3600
                            and not is_registered_path(filepath)
                        ):
                            os.remove(filepath)
                            logger.info("Removed old file: %s", filepath)
                    except Exception as e:
                        logger.error("Error cleaning file %s: %s", filepath, e)

            gc.collect()
            await asyncio.sleep(CLEANUP_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Cleanup task error: %s", e, exc_info=True)
            await asyncio.sleep(60)


async def instagram_cookie_refresh_task():
    """Keep the Instagram session/cookie store fresh without blocking the bot."""
    if not INSTAGRAM_AUTO_LOGIN:
        logger.info("Instagram automatic login/refresh is disabled.")
        return

    interval = INSTAGRAM_COOKIE_REFRESH_HOURS * 60 * 60

    while True:
        try:
            await asyncio.to_thread(refresh_instagram_session)
            logger.info(
                "Instagram automatic session refresh completed; next refresh in {} hours.",
                INSTAGRAM_COOKIE_REFRESH_HOURS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Do not restart the whole bot if Instagram requires a challenge.
            logger.warning(
                "Instagram automatic session refresh failed: {}",
                error,
            )

        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise


async def start_background_tasks():
    logger.info("Starting async background tasks...")
    tasks = [
        asyncio.create_task(cleanup_files(), name="cleanup"),
        asyncio.create_task(
            instagram_cookie_refresh_task(),
            name="instagram-cookie-refresh",
        ),
        asyncio.create_task(
            youtube_cookie_auto_refresh_task(),
            name="youtube-cookie-auto-refresh",
        ),
    ]

    worker_count = min(3, os.cpu_count() or 1)
    logger.info("Starting {} async workers...", worker_count)

    for index in range(worker_count):
        tasks.append(
            asyncio.create_task(worker(), name=f"download-worker-{index + 1}")
        )

    return tasks


@bot.message_handler(commands=["clear"])
async def handle_clear_downloads(message):
    """Delete downloaded files only; restrict this destructive action to admins."""
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can clear downloaded files.")
        return

    deleted = 0
    failed = 0
    try:
        # Clear files recursively inside downloads (including the story subfolder),
        # but keep the folders themselves in place.
        for root, _, filenames in os.walk(DOWNLOAD_DIR):
            for filename in filenames:
                path = os.path.join(root, filename)
                try:
                    if os.path.isfile(path) or os.path.islink(path):
                        os.remove(path)
                        deleted += 1
                except OSError:
                    failed += 1
        await send_message(
            message.chat.id,
            f"🧹 Downloads folder cleared. Deleted: {deleted} file(s)."
            + (f"\n⚠️ Could not delete: {failed} file(s)." if failed else ""),
        )
    except Exception as exc:
        logger.error("Could not clear downloads folder: %s", exc, exc_info=True)
        await send_message(message.chat.id, "❌ Could not clear the downloads folder. Check the bot logs.")




# MEGA link -> configured MEGA account -> Telegram
def _mega_transfer_sync(url, destination_dir, email=None, password=None):
    """Download a public MEGA link and upload it to the selected MEGA account."""
    from mega import Mega

    email = email or MEGA_EMAIL
    password = password or MEGA_PASSWORD
    if not email or not password:
        raise RuntimeError("MEGA email and password are not configured.")

    client = Mega().login(email, password)
    downloaded_path = client.download_url(url, dest_path=destination_dir)
    if not downloaded_path:
        raise RuntimeError("MEGA did not return a downloaded file path.")

    downloaded_path = os.path.abspath(str(downloaded_path))
    if not os.path.isfile(downloaded_path):
        candidates = [
            os.path.join(destination_dir, name)
            for name in os.listdir(destination_dir)
            if os.path.isfile(os.path.join(destination_dir, name))
        ]
        if not candidates:
            raise RuntimeError("Downloaded MEGA file could not be located.")
        downloaded_path = max(candidates, key=os.path.getmtime)

    uploaded = client.upload(downloaded_path)
    if not uploaded:
        raise RuntimeError("The file downloaded, but MEGA cloud upload failed.")
    return downloaded_path




@bot.message_handler(commands=["megaadd"])
async def handle_megaadd(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can add MEGA accounts.")
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3 or "@" not in parts[1]:
        await send_message(message.chat.id, "Use privately: <code>/megaadd email@example.com password</code>")
        return
    try:
        account_id = add_account(parts[1].strip(), parts[2].strip())
        await send_message(message.chat.id, f"✅ MEGA account saved as <code>{account_id}</code>.\nUse <code>/{account_id} MEGA_LINK</code> to run a task.")
    except Exception as exc:
        logger.error("Could not add MEGA account: %s", exc, exc_info=True)
        await send_message(message.chat.id, "❌ Could not save the MEGA account. Check server logs.")


@bot.message_handler(commands=["megalist"])
async def handle_megalist(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can list MEGA accounts.")
        return
    accounts = list_accounts()
    if not accounts:
        await send_message(message.chat.id, "No stored MEGA accounts. Add one with <code>/megaadd email password</code>.")
        return
    lines = [f"<code>{escape(item['id'])}</code> — <code>{escape(item['email'])}</code>" for item in accounts]
    await send_message(message.chat.id, "📋 <b>Stored MEGA accounts</b>\n" + "\n".join(lines))


@bot.message_handler(func=lambda message: bool(re.match(r"^/g\\d+(?:@\\w+)?(?:\\s|$)", (message.text or "").strip())), content_types=["text"])
async def handle_mega_account_task(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can run MEGA account tasks.")
        return
    match = re.match(r"^/(g\\d+)(?:@\\w+)?\\s+(https?://\\S+)", (message.text or "").strip(), re.IGNORECASE)
    if not match:
        await send_message(message.chat.id, "Use <code>/g1 https://mega.nz/file/...</code>")
        return
    account_id, url = match.groups()
    account = get_account(account_id.lower())
    if not account:
        await send_message(message.chat.id, f"⚠️ Account <code>{escape(account_id)}</code> not found. Use /megalist.")
        return
    if not re.match(r"^https?://(?:www\\.)?mega\\.nz/(?:file|folder)/", url, re.IGNORECASE):
        await send_message(message.chat.id, "⚠️ Please send a valid MEGA file/folder link.")
        return
    status = await send_message(message.chat.id, f"⏳ Processing with MEGA account <code>{escape(account_id.lower())}</code>…")
    temp_dir = tempfile.mkdtemp(prefix=f"mega_{account_id}_", dir=DOWNLOAD_DIR)
    try:
        file_path = await asyncio.to_thread(_mega_transfer_sync, url, temp_dir, account["email"], account["password"])
        if not os.path.isfile(file_path):
            raise RuntimeError("Downloaded file is no longer available.")
        await send_downloaded_file(message.chat.id, file_path, source_url=url)
        await send_message(message.chat.id, f"✅ Task completed using <code>{escape(account_id.lower())}</code>.")
    except Exception as exc:
        logger.error("MEGA account task failed: %s", exc, exc_info=True)
        await send_message(message.chat.id, f"❌ MEGA task failed: {escape(str(exc))}")
    finally:
        if status:
            try:
                await bot.delete_message(message.chat.id, status.message_id)
            except Exception:
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)


@bot.message_handler(commands=["megaconfig"])
async def handle_megaconfig(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can check MEGA configuration.")
        return

    if MEGA_EMAIL and MEGA_PASSWORD:
        masked_email = MEGA_EMAIL[:2] + "***" if "@" not in MEGA_EMAIL else MEGA_EMAIL[:2] + "***" + MEGA_EMAIL[MEGA_EMAIL.find("@"):]
        await send_message(
            message.chat.id,
            "✅ <b>MEGA is configured.</b>\n"
            f"Account: <code>{escape(masked_email)}</code>\n\n"
            "Use <code>/mega &lt;MEGA link&gt;</code> to save the file to this account and send it here.",
        )
    else:
        await send_message(
            message.chat.id,
            "⚙️ MEGA is not configured yet. Set <code>MEGA_EMAIL</code> and "
            "<code>MEGA_PASSWORD</code> as private Koyeb environment variables, then restart the service. "
            "Do not send your password in Telegram.",
        )


@bot.message_handler(commands=["mega"])
async def handle_mega_request(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can use /mega.")
        return

    parts = (message.text or "").split(maxsplit=1)
    url = parts[1].strip() if len(parts) > 1 else ""
    if not re.match(r"^https?://(?:www\.)?mega\.nz/(?:file|folder)/", url, re.IGNORECASE):
        await send_message(
            message.chat.id,
            "⚠️ Send a valid MEGA file link.\nExample: <code>/mega https://mega.nz/file/...</code>",
        )
        return

    if not MEGA_EMAIL or not MEGA_PASSWORD:
        await send_message(
            message.chat.id,
            "⚙️ MEGA account is not configured. Set <code>MEGA_EMAIL</code> and "
            "<code>MEGA_PASSWORD</code> in Koyeb Environment Variables, then restart the bot.",
        )
        return

    status = await send_message(
        message.chat.id,
        "⏳ Downloading the MEGA link, saving it to your configured MEGA account, then sending it to Telegram…",
    )
    temp_dir = tempfile.mkdtemp(prefix="mega_transfer_", dir=DOWNLOAD_DIR)
    file_path = None
    try:
        file_path = await asyncio.to_thread(_mega_transfer_sync, url, temp_dir)
        if not os.path.isfile(file_path):
            raise RuntimeError("The downloaded file is no longer available.")
        await send_downloaded_file(message.chat.id, file_path, source_url=url)
        await send_message(message.chat.id, "✅ File uploaded to your configured MEGA account and sent to Telegram.")
    except Exception as exc:
        logger.error("MEGA transfer failed: %s", exc, exc_info=True)
        await send_message(message.chat.id, f"❌ MEGA transfer failed: {escape(str(exc))}")
    finally:
        if status:
            try:
                await bot.delete_message(message.chat.id, status.message_id)
            except Exception:
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)


@bot.message_handler(commands=["start", "help"], content_types=["text"])
async def send_welcome(message):
    welcome_text = (
        "🤖 Media Download Bot 🤖\n\n"
        "Video/audio downloader with queue, retry, progress and file splitting.\n\n"
        "• YouTube / Shorts\n"
        "• Instagram / Reels / Carousels\n"
        "• Facebook\n"
        "• Twitter/X\n\n"
        "Commands:\n"
        "• Send one or multiple URLs\n"
        "• /audio <URL> - Extract audio\n"
        "• /story <username> - Download active Instagram stories\n"
        "• /dp <username> - Download Instagram HD profile picture\n"
        "• /cancel <ID> - Cancel a running download\n"
        "• /megaconfig - Check configured MEGA account\n"
        "• /mega <link> - Save MEGA file to cloud and send to Telegram\n"
        "• /clear - Delete downloaded files (admin only)\n"
        "• /trim <URL> <Start> <End>\n"
        "• /trimAudio <URL> <Start> <End>"
    )
    markup = None
    if MINIAPP_URL:
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton(
                "🔐 Connect Instagram",
                web_app=types.WebAppInfo(url=MINIAPP_URL),
            )
        )
    await bot.send_message(message.chat.id, welcome_text, reply_markup=markup)



@bot.message_handler(
    content_types=["document"],
    func=lambda message: bool(
        message.document
        and get_cookie_target(message.document.file_name or "")
    ),
)
async def handle_cookie_upload(message):
    """Allow only admins to securely replace a supported platform cookie file."""
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can update cookie files.")
        return

    # Cookies should not be uploaded into group chats where other members may see them.
    if getattr(message.chat, "type", "") != "private":
        await send_message(
            message.chat.id,
            "🔒 Please send cookie files to the bot in a private chat, not a group.",
        )
        return

    document = message.document
    filename = document.file_name or ""
    if document.file_size and document.file_size > MAX_COOKIE_BYTES:
        await send_message(message.chat.id, "⚠️ Cookie file is too large (maximum 2 MB).")
        return

    try:
        file_info = await bot.get_file(document.file_id)
        data = await bot.download_file(file_info.file_path)
        platform = install_cookie_file(filename, data)
        await send_message(
            message.chat.id,
            "✅ <b>" + escape(platform) + " cookies updated securely.</b>\n"
            "The downloader will use the new file on the next request.\n"
            "Cookie contents are never displayed in chat or written to logs.",
        )
        logger.info("%s cookies replaced by authorized admin upload.", platform)
    except ValueError as error:
        await send_message(message.chat.id, "⚠️ " + escape(str(error)))
    except Exception as error:
        logger.warning("Admin cookie upload failed: %s", type(error).__name__)
        await send_message(
            message.chat.id,
            "❌ Could not update the cookie file. Check its filename, format, and try again.",
        )


@bot.message_handler(commands=["cookiesstatus", "ytcookiesstatus"])
async def handle_cookie_status(message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await send_message(message.chat.id, "⛔ Only the bot admin can check cookie status.")
        return

    statuses = cookie_file_status()
    lines = ["🍪 <b>Cookie file status</b>"]
    for platform, status in statuses.items():
        state = "Present" if status["exists"] else "Missing"
        size = status["size"] / 1024
        lines.append(
            f"• <b>{escape(platform)}</b>: {state}"
            + (f" ({size:.1f} KB)" if status["exists"] else "")
        )
    lines.extend([
        "",
        "Send the matching file as a Telegram document in this private chat:",
        "• <code>m.youtube.com_cookies.txt</code>",
        "• <code>x.com_cookies.txt</code>",
        "• <code>facebook.txt</code>",
        "• <code>www.instagram.com_cookies.txt</code>",
        "",
        "Maximum size: 2 MB. Files must use Netscape cookies.txt format.",
    ])
    await send_message(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["instagram"])
async def handle_instagram_download_help(message):
    # This bot's /instagram command is for media downloads, not OAuth account linking.
    # The normal URL handler detects Instagram links and runs the downloader.
    await send_message(
        message.chat.id,
        "📥 <b>Instagram downloader</b>\n\n"
        "Instagram Reel, post, or video download કરવા માટે તેનો link અહીં મોકલો.\n"
        "ઉદાહરણ: <code>https://www.instagram.com/reel/...</code>\n\n"
        "આ command માટે Instagram OAuth App ID/Secret જરૂરી નથી. "
        "જો કોઈ link પર login/challenge error આવે, તો botના Instagram cookies/session તપાસવા પડશે.",
    )


async def _send_instagram_files(message, paths, caption_prefix):
    sent = 0
    for path in paths:
        try:
            await bot.send_photo(
                message.chat.id,
                types.InputFile(path),
                caption=caption_prefix if sent == 0 else None,
            )
            sent += 1
        except Exception as send_error:
            logger.warning("Instagram image send failed for %s: %s", path, send_error)
            try:
                await bot.send_document(
                    message.chat.id,
                    types.InputFile(path),
                    caption=caption_prefix if sent == 0 else None,
                )
                sent += 1
            except Exception:
                logger.exception("Could not send Instagram file: %s", path)
        finally:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
    return sent


@bot.message_handler(commands=["story"])
async def handle_instagram_story(message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await send_message(
            message.chat.id,
            "⚠️ Use: <code>/story username</code> or <code>/story https://instagram.com/username/</code>",
        )
        return

    target = parts[1].strip()
    status = await send_message(message.chat.id, "📥 Fetching Instagram stories...")
    try:
        paths = await run_blocking(download_instagram_stories, target)
        sent = await _send_instagram_files(
            message,
            paths,
            "📸 Instagram Story",
        )
        if sent:
            await send_message(message.chat.id, f"✅ Sent {sent} story item(s).")
        else:
            await send_message(message.chat.id, "❌ No story media could be sent.")
    except Exception as e:
        logger.error("Instagram story command error: %s", e, exc_info=True)
        await send_message(message.chat.id, f"❌ Story download failed: {escape(str(e))}")
    finally:
        if status:
            try:
                await bot.delete_message(message.chat.id, status.message_id)
            except Exception:
                pass


@bot.message_handler(commands=["dp"])
async def handle_instagram_dp(message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await send_message(
            message.chat.id,
            "⚠️ Use: <code>/dp username</code> or <code>/dp https://instagram.com/username/</code>",
        )
        return

    target = parts[1].strip()
    status = await send_message(message.chat.id, "🖼️ Fetching HD Instagram profile picture...")
    path = None
    try:
        path = await run_blocking(download_instagram_dp, target)
        await bot.send_photo(
            message.chat.id,
            types.InputFile(path),
            caption="🖼️ Instagram HD profile picture",
        )
    except Exception as e:
        logger.error("Instagram DP command error: %s", e, exc_info=True)
        await send_message(message.chat.id, f"❌ DP download failed: {escape(str(e))}")
    finally:
        if status:
            try:
                await bot.delete_message(message.chat.id, status.message_id)
            except Exception:
                pass
        if path:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass


@bot.message_handler(commands=["cancel"])
async def handle_cancel(message):
    download_id = message.text.replace("/cancel", "", 1).strip()

    if not download_id:
        await send_message(
            message.chat.id,
            "⚠️ Use: /cancel <Cancel ID>\n"
            "The ID is shown when a download starts.",
        )
        return

    if download_id in active_tasks:
        cancelled_downloads.add(download_id)
        await send_message(
            message.chat.id,
            "🛑 Cancellation requested. The current download will stop "
            "as soon as the active operation returns.",
        )
    else:
        await send_message(message.chat.id, "⚠️ Download ID not found or already finished.")


def cleanup_inline_requests():
    cutoff = time.time() - INLINE_REQUEST_TTL
    for store in (inline_requests, trim_requests):
        for token in [k for k, v in store.items() if v.get("created_at", 0) < cutoff]:
            store.pop(token, None)


def build_media_action_keyboard(url, chat_id, user_id):
    cleanup_inline_requests()
    token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")
    inline_requests[token] = {
        "url": url,
        "chat_id": chat_id,
        "user_id": user_id,
        "created_at": time.time(),
    }

    media_type = detect_media_type(url)
    markup = types.InlineKeyboardMarkup(row_width=2)

    # Keep both actions available, but the detected type is shown separately
    # so the bot never incorrectly assumes an Instagram /p/ post is an image.
    markup.add(
        types.InlineKeyboardButton("🎥 Video", callback_data=f"act:video:{token}"),
        types.InlineKeyboardButton("🎵 Audio", callback_data=f"act:audio:{token}"),
    )

    if detect_platform(url) == "Instagram" and media_type in {
        "image_or_video", "image", "instagram"
    }:
        markup.add(
            types.InlineKeyboardButton(
                "🖼️ Image",
                callback_data=f"act:image:{token}",
            )
        )

    markup.add(
        types.InlineKeyboardButton(
            "✂️ Trim Video",
            callback_data=f"act:trimv:{token}",
        ),
        types.InlineKeyboardButton(
            "✂️ Trim Audio",
            callback_data=f"act:trima:{token}",
        ),
    )
    return markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("act:"))
async def handle_media_action_callback(call):
    try:
        _, action, token = call.data.split(":", 2)
        request = inline_requests.pop(token, None)
        if not request or request["chat_id"] != call.message.chat.id or request["user_id"] != call.from_user.id:
            await bot.answer_callback_query(call.id, "This menu expired or belongs to another user.", show_alert=True)
            return
        url = request["url"]
        if action in ("trimv", "trima"):
            trim_token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")
            trim_requests[trim_token] = {"url": url, "chat_id": call.message.chat.id, "user_id": call.from_user.id, "is_video_trim": action == "trimv", "created_at": time.time()}
            kind = "Video" if action == "trimv" else "Audio"
            await bot.answer_callback_query(call.id, f"{kind} trim selected")
            await bot.edit_message_text(f"✂️ <b>{kind} trimming</b>\n\nSend start and end time in one message:\n<code>00:30 01:45</code>\n\nOr:\n<code>00:00:30 00:01:45</code>", call.message.chat.id, call.message.message_id)
            return
        await bot.answer_callback_query(call.id, "Selected")
        if action == "image":
            if detect_platform(url) != "Instagram":
                await bot.edit_message_text(
                    "⚠️ Image download is currently supported for Instagram links only.",
                    call.message.chat.id,
                    call.message.message_id,
                )
                return
            await bot.edit_message_text(
                "🖼️ Added to image queue.",
                call.message.chat.id,
                call.message.message_id,
            )
            await download_queue.put(
                (call.message, url, False, False, False, None, None, None, True)
            )
        elif action == "audio":
            await bot.edit_message_text("🎵 Added to audio queue.", call.message.chat.id, call.message.message_id)
            await download_queue.put((call.message, url, True, False, False, None, None, None))
        elif detect_platform(url) == "YouTube":
            await bot.edit_message_text("🎬 <b>Choose YouTube video quality:</b>", call.message.chat.id, call.message.message_id, reply_markup=build_youtube_quality_keyboard(url, call.message.chat.id, call.from_user.id))
        else:
            await bot.edit_message_text("🎥 Added to video queue.", call.message.chat.id, call.message.message_id)
            await download_queue.put((call.message, url, False, False, False, None, None, None))
    except Exception as e:
        logger.error("Media action callback error: %s", e, exc_info=True)
        await bot.answer_callback_query(call.id, "Could not process selection.", show_alert=True)


@bot.message_handler(func=lambda message: any(r["chat_id"] == message.chat.id and r["user_id"] == message.from_user.id for r in trim_requests.values()), content_types=["text"])
async def handle_trim_time_input(message):
    cleanup_inline_requests()
    matches = [(token, r) for token, r in trim_requests.items() if r["chat_id"] == message.chat.id and r["user_id"] == message.from_user.id]
    if not matches:
        return
    token, request = matches[-1]
    match = re.fullmatch(r"\s*(\d{1,2}(?::\d{1,2}){0,2})\s+(\d{1,2}(?::\d{1,2}){0,2})\s*", message.text or "")
    if not match:
        await send_message(message.chat.id, "⚠️ Invalid time format. Send <code>00:30 01:45</code>.")
        return
    start_time, end_time = match.groups()
    to_seconds = lambda value: sum(int(part) * (60 ** i) for i, part in enumerate(reversed(value.split(":"))))
    if to_seconds(start_time) >= to_seconds(end_time):
        await send_message(message.chat.id, "⚠️ End time must be greater than start time.")
        return
    trim_requests.pop(token, None)
    await download_queue.put((message, request["url"], False, request["is_video_trim"], not request["is_video_trim"], start_time, end_time, None))
    await send_message(message.chat.id, "✂️ Added to the trimming queue. Processing will start shortly.")


def cleanup_youtube_quality_requests():
    cutoff = time.time() - YOUTUBE_REQUEST_TTL
    expired = [
        token
        for token, request in youtube_quality_requests.items()
        if request.get("created_at", 0) < cutoff
    ]
    for token in expired:
        youtube_quality_requests.pop(token, None)


def build_youtube_quality_keyboard(url, chat_id, user_id):
    cleanup_youtube_quality_requests()

    token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")
    youtube_quality_requests[token] = {
        "url": url,
        "chat_id": chat_id,
        "user_id": user_id,
        "created_at": time.time(),
    }

    markup = types.InlineKeyboardMarkup(row_width=2)
    buttons = [
        ("⚡ Best", "best"),
        ("2160p", "2160"),
        ("1440p", "1440"),
        ("1080p", "1080"),
        ("720p", "720"),
        ("480p", "480"),
        ("360p", "360"),
        ("240p", "240"),
        ("144p", "144"),
    ]

    for label, quality in buttons:
        markup.add(
            types.InlineKeyboardButton(
                label,
                callback_data=f"ytq:{quality}:{token}",
            )
        )

    return markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("ytq:"))
async def handle_youtube_quality_callback(call):
    try:
        parts = call.data.split(":", 2)
        if len(parts) != 3:
            await bot.answer_callback_query(call.id, "Invalid selection.")
            return

        _, quality, token = parts
        valid_qualities = {
            "best", "2160", "1440", "1080", "720",
            "480", "360", "240", "144",
        }

        if quality not in valid_qualities:
            await bot.answer_callback_query(call.id, "Invalid quality.")
            return

        request = youtube_quality_requests.get(token)
        if not request:
            await bot.answer_callback_query(
                call.id,
                "This quality menu expired. Send the YouTube URL again.",
                show_alert=True,
            )
            return

        if request["chat_id"] != call.message.chat.id:
            await bot.answer_callback_query(call.id, "Invalid chat.")
            return

        if request["user_id"] != call.from_user.id:
            await bot.answer_callback_query(
                call.id,
                "This quality menu belongs to another user.",
                show_alert=True,
            )
            return

        url = request["url"]
        youtube_quality_requests.pop(token, None)

        selected = quality if quality == "best" else f"{quality}p"
        await bot.answer_callback_query(call.id, f"Selected {selected}")

        await bot.edit_message_text(
            f"🎬 <b>YouTube</b>\n"
            f"Quality selected: <b>{escape(selected)}</b>\n\n"
            f"📥 Added to download queue.",
            call.message.chat.id,
            call.message.message_id,
        )

        await download_queue.put(
            (call.message, url, False, False, False, None, None, quality)
        )

    except Exception as e:
        logger.error("YouTube quality callback error: %s", e, exc_info=True)
        try:
            await bot.answer_callback_query(
                call.id,
                "Could not start download.",
                show_alert=True,
            )
        except Exception:
            pass


@bot.message_handler(commands=["video"])
async def handle_video_request(message):
    parts = message.text.split()
    url = next(
        (p for p in parts[1:] if p.startswith(("http://", "https://"))),
        None,
    )

    if not url or not re.search(r"(youtube\.com|youtu\.be)", url, re.IGNORECASE):
        await send_message(message.chat.id, "⚠️ Please provide a valid YouTube URL.")
        return

    await bot.send_message(
        message.chat.id,
        "🎬 <b>Choose YouTube video quality:</b>\n\n"
        "Select the quality you want to download.",
        reply_markup=build_youtube_quality_keyboard(
            url,
            message.chat.id,
            message.from_user.id,
        ),
    )


@bot.message_handler(commands=["audio"])
async def handle_audio_request(message):
    urls = re.findall(r"https?://[^\s]+", message.text.replace("/audio", "", 1))
    if not urls:
        await send_message(message.chat.id, "⚠️ Please provide a URL.")
        return

    for url in urls:
        await download_queue.put(
            (message, url, True, False, False, None, None, None)
        )

    await send_message(
        message.chat.id,
        f"🎵 Added {len(urls)} audio download(s) to the queue!",
    )


TRIM_TIME_PATTERN = r"(?:\d{1,2}:)?(?:\d{1,2}:)?\d{1,2}(?::\d{2})?"


@bot.message_handler(commands=["trim"])
async def handle_video_trim_request(message):
    try:
        match = re.search(
            rf"(https?://[^\s]+)\s+({TRIM_TIME_PATTERN})\s+({TRIM_TIME_PATTERN})",
            message.text or "",
            re.IGNORECASE,
        )

        if not match:
            await send_message(
                message.chat.id,
                "⚠️ Invalid format.\nUse: /trim <URL> <Start> <End>\nExamples: /trim <URL> 00:30 01:45 or /trim <URL> 00:00:30 00:01:45",
            )
            return

        url, start_time, end_time = match.groups()
        await download_queue.put(
            (message, url, False, True, False, start_time, end_time, None)
        )
        await send_message(message.chat.id, "✂️🎬 Added to video trimming queue!")
    except Exception as e:
        logger.error("Video trim command error: %s", e, exc_info=True)
        await send_message(message.chat.id, f"❌ Trim command error: {escape(str(e))}")


@bot.message_handler(commands=["trimAudio"])
async def handle_audio_trim_request(message):
    try:
        match = re.search(
            rf"(https?://[^\s]+)\s+({TRIM_TIME_PATTERN})\s+({TRIM_TIME_PATTERN})",
            message.text or "",
            re.IGNORECASE,
        )

        if not match:
            await send_message(
                message.chat.id,
                "⚠️ Invalid format.\nUse: /trimAudio <URL> <Start> <End>\nExample: /trimAudio <URL> 00:30 01:45",
            )
            return

        url, start_time, end_time = match.groups()
        await download_queue.put(
            (message, url, False, False, True, start_time, end_time, None)
        )
        await send_message(
            message.chat.id,
            "✂️🎵 Added to audio segment extraction queue!",
        )
    except Exception as e:
        logger.error("Audio trim command error: %s", e, exc_info=True)
        await send_message(message.chat.id, f"❌ Trim audio command error: {escape(str(e))}")


@bot.message_handler(
    func=lambda message: not (message.text or "").strip().startswith("/"),
    content_types=["text"],
)
async def handle_message(message):
    urls = re.findall(r"https?://[^\s]+", message.text or "")

    # Deduplicate URLs within one Telegram message while preserving order.
    urls = list(dict.fromkeys(url.rstrip(".,!?)]}") for url in urls))

    if not urls:
        await send_message(message.chat.id, "⚠️ Please send a valid media URL.")
        return

    # Enqueue each URL exactly once. Previously this handler queued each URL
    # here and then queued it again in a second loop, causing duplicate jobs
    # and duplicate Telegram media sends.
    for url in urls:
        detected = media_type_label(url) if detect_platform(url) else "Media"
        await send_message(
            message.chat.id,
            f"🔎 <b>Detected:</b> {escape(detected)}\n"
            f"📥 <b>Downloading automatically...</b>",
        )
        await download_queue.put(
            (message, url, False, False, False, None, None, None)
        )

    if len(urls) == 1:
        info = await get_media_info(urls[0])
        if info:
            quality = (
                f"{info['width']}x{info['height']}"
                if info.get("width") and info.get("height")
                else "Unknown"
            )
            await send_message(
                message.chat.id,
                f"🎬 <b>{escape(str(info['title']))}</b>\n"
                f"👤 {escape(str(info['uploader']))}\n"
                f"⏱ {info['duration']}\n"
                f"📐 {quality}\n\n"
                f"📥 Added to download queue.",
            )
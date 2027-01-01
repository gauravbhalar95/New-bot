import gc
import logging
import re
import json
from pathlib import Path
from urllib.parse import urlparse

from config import COOKIES_FILE, DOWNLOAD_DIR, INSTAGRAM_CSRFTOKEN, INSTAGRAM_SESSIONID
from utils.logger import setup_logging
from utils.renamer import get_file_extension, rename_file
from utils.sanitize import sanitize_filename

logger = setup_logging(logging.DEBUG)
if hasattr(logger, "add"):
    logger.add("instagram_handler.log", rotation="10 MB", level="DEBUG")

SUPPORTED_DOMAINS = ("instagram.com", "ddinstagram.com")


def is_valid_url(url: str) -> bool:
    """Return whether URL points to a supported Instagram domain."""
    try:
        result = urlparse(url)
        host = (result.hostname or "").lower()
        return result.scheme in ("http", "https") and any(
            host == domain or host.endswith("." + domain)
            for domain in SUPPORTED_DOMAINS
        )
    except ValueError:
        return False


def is_instagram_video(url: str) -> bool:
    """Identify common Instagram video/post URLs."""
    return any(part in url for part in ("/reel/", "/reels/", "/tv/", "/video/", "/p/"))


def download_progress_hook(data: dict) -> None:
    """Log yt-dlp download progress."""
    if data.get("status") == "downloading":
        logger.info(
            "Downloading Instagram media: %s at %s, ETA %s",
            data.get("_percent_str", "0%"),
            data.get("_speed_str", "N/A"),
            data.get("_eta_str", "N/A"),
        )
    elif data.get("status") == "finished":
        logger.info("Instagram download finished: %s", data.get("filename"))


def _rename_downloaded_video(downloaded_file: Path, info_dict: dict) -> str:
    """Rename a downloaded file with the creator name and safe title."""
    ext = get_file_extension(str(downloaded_file)) or downloaded_file.suffix or ".mp4"
    if not ext.startswith("."):
        ext = "." + ext

    title = str(info_dict.get("title") or info_dict.get("id") or "media").strip()
    media_id = info_dict.get("id") or "media"
    uploader_id = str(info_dict.get("uploader_id") or "").strip()
    candidates = (
        info_dict.get("creator"),
        info_dict.get("uploader"),
        info_dict.get("channel"),
        info_dict.get("channel_id"),
    )
    uploader = next(
        (str(value).strip() for value in candidates
         if value and not str(value).strip().isdigit()),
        "",
    )
    if not uploader:
        match = re.search(
            r"\b(?:video|reel|photo)\s+by\s+@?([A-Za-z0-9._]+)",
            title,
            flags=re.IGNORECASE,
        )
        if match:
            uploader = match.group(1)
    if not uploader and uploader_id and not uploader_id.isdigit():
        uploader = uploader_id
    uploader = uploader or "Instagram"

    safe_name = sanitize_filename(f"{uploader} - {title}{ext}")
    if not safe_name.lower().endswith(ext.lower()):
        safe_name = f"{Path(safe_name).stem}{ext}"
    if not Path(safe_name).stem.strip(" ._"):
        safe_name = sanitize_filename(f"Instagram_{media_id}{ext}")

    destination = downloaded_file.parent / safe_name
    counter = 1
    while destination.exists() and destination != downloaded_file:
        destination = downloaded_file.parent / f"{Path(safe_name).stem}_{counter}{ext}"
        counter += 1
    if destination != downloaded_file:
        rename_file(str(downloaded_file), str(destination))
    return str(destination if destination.exists() else downloaded_file)


def _try_instagram_post_images(url: str) -> list[str]:
    """Try Instaloader for image posts/carousels; import it only on demand."""
    from utils.instaloader_downloader import download_instagram_post

    paths = download_instagram_post(url)
    valid_paths = [str(path) for path in paths if Path(path).is_file() and Path(path).stat().st_size]
    if valid_paths:
        logger.info("Downloaded %d Instagram post media item(s)", len(valid_paths))
        return valid_paths
    return []


def _prepare_instagram_cookie_file() -> str | None:
    """Load auth tokens from the stored cookie jar, or create one from deployment secrets."""
    import os

    global INSTAGRAM_SESSIONID, INSTAGRAM_CSRFTOKEN

    cookie_path = Path(COOKIES_FILE)
    if cookie_path.is_file() and cookie_path.stat().st_size > 0:
        # Netscape cookie files store name/value in columns 6 and 7.
        # Read the tokens for in-process compatibility, but never log their values.
        try:
            for line in cookie_path.read_text(encoding="utf-8-sig").splitlines():
                if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                    continue
                columns = line.split("\t")
                if len(columns) < 7:
                    continue
                domain = columns[0].lower().removeprefix("#httponly_").lstrip(".")
                if domain != "instagram.com" and not domain.endswith(".instagram.com"):
                    continue
                name, value = columns[5].strip(), columns[6].strip()
                if name == "sessionid" and value:
                    INSTAGRAM_SESSIONID = value
                elif name == "csrftoken" and value:
                    INSTAGRAM_CSRFTOKEN = value
        except (OSError, UnicodeError):
            logger.warning("Could not read Instagram auth tokens from cookie file.")
        return str(cookie_path)

    # Support explicit deployment secrets without ever logging their values.
    session_id = str(INSTAGRAM_SESSIONID or "").strip()
    csrf_token = str(INSTAGRAM_CSRFTOKEN or "").strip()
    if not session_id:
        return None

    cookie_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        "# Netscape HTTP Cookie File",
        f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{session_id}",
    ]
    if csrf_token:
        rows.append(
            f".instagram.com\tTRUE\t/\tTRUE\t2147483647\tcsrftoken\t{csrf_token}"
        )
    cookie_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    try:
        os.chmod(cookie_path, 0o600)
    except OSError:
        pass
    return str(cookie_path)


def _try_gallery_dl_images(url: str) -> list[str]:
    """Fallback Instagram downloader using gallery-dl, without Instaloader."""
    import shutil
    import subprocess
    import sys
    import tempfile

    output_root = Path(DOWNLOAD_DIR)
    output_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gallery_dl_instagram_") as temp_dir:
        command = [
            sys.executable, "-m", "gallery_dl",
            "--dest", temp_dir,
        ]
        cookie_file = _prepare_instagram_cookie_file()
        if cookie_file:
            command.extend(["--cookies", cookie_file])
        command.append(url)
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=180, check=False
        )
        downloaded = sorted(
            path for path in Path(temp_dir).rglob("*")
            if path.is_file()
            and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif", ".mp4"}
            and path.stat().st_size > 0
        )
        if result.returncode != 0 and not downloaded:
            detail = (result.stderr or result.stdout or "gallery-dl failed").strip()
            logger.warning("gallery-dl Instagram fallback failed: {}", detail[-1200:])
            return []

        paths = []
        for index, source in enumerate(downloaded, start=1):
            name = sanitize_filename(source.name) or f"instagram_{index}{source.suffix.lower()}"
            destination = output_root / name
            counter = 1
            while destination.exists():
                destination = output_root / f"{source.stem}_{counter}{source.suffix.lower()}"
                counter += 1
            shutil.copy2(source, destination)
            if destination.is_file() and destination.stat().st_size > 0:
                paths.append(str(destination))
        if paths:
            logger.info("gallery-dl downloaded %d Instagram media item(s)", len(paths))
        return paths


def _shortcode_from_url(url: str) -> str | None:
    match = re.search(r"/(?:p|reel|tv)/([^/?#]+)", url, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _try_graphql_image_download(url: str) -> list[str]:
    """Public GraphQL shortcode lookup + direct image download (no login required for public posts)."""
    import requests
    import tempfile
    import shutil

    shortcode = _shortcode_from_url(url)
    if not shortcode:
        return []

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "X-IG-App-ID": "936619743392459",
    })

    # Obtain a fresh csrftoken
    try:
        r = session.get("https://www.instagram.com/", timeout=20)
        csrf = session.cookies.get("csrftoken")
        if csrf:
            session.headers["X-CSRFToken"] = csrf
    except Exception as exc:
        logger.debug("GraphQL csrf fetch failed: %s", exc)

    # Current public doc_id used by Instaloader / community tools
    variables = {
        "shortcode": shortcode,
        "__relay_internal__pv__PolarisAIGMMediaWebLabelEnabledrelayprovider": False,
    }
    data = {
        "doc_id": "27128499623469141",
        "variables": json.dumps(variables),
    }

    try:
        resp = session.post("https://www.instagram.com/graphql/query", data=data, timeout=30)
        if resp.status_code != 200:
            logger.warning("GraphQL shortcode query returned %s", resp.status_code)
            return []
        payload = resp.json()
    except Exception as exc:
        logger.warning("GraphQL shortcode request failed: %s", exc)
        return []

    # Walk common response shapes for image URLs
    image_urls = []
    try:
        items = (
            payload.get("data", {})
            .get("xdt_api__v1__media__shortcode__web_info", {})
            .get("items")
            or []
        )
        for item in items:
            # Single image
            candidates = item.get("image_versions2", {}).get("candidates") or []
            if candidates:
                best = max(candidates, key=lambda c: c.get("width", 0) * c.get("height", 0))
                if best.get("url"):
                    image_urls.append(best["url"])
            # Carousel
            for child in item.get("carousel_media") or []:
                candidates = child.get("image_versions2", {}).get("candidates") or []
                if candidates:
                    best = max(candidates, key=lambda c: c.get("width", 0) * c.get("height", 0))
                    if best.get("url"):
                        image_urls.append(best["url"])
    except Exception as exc:
        logger.debug("Failed to parse GraphQL media items: %s", exc)

    if not image_urls:
        logger.info("GraphQL returned no image URLs for shortcode %s", shortcode)
        return []

    output_root = Path(DOWNLOAD_DIR)
    output_root.mkdir(parents=True, exist_ok=True)
    paths = []
    for idx, img_url in enumerate(image_urls, start=1):
        try:
            img_resp = session.get(img_url, timeout=60)
            if img_resp.status_code != 200 or not img_resp.content:
                continue
            ext = ".jpg"
            ctype = img_resp.headers.get("content-type", "").lower()
            if "png" in ctype:
                ext = ".png"
            elif "webp" in ctype:
                ext = ".webp"
            name = sanitize_filename(f"instagram_{shortcode}_{idx}{ext}")
            dest = output_root / name
            counter = 1
            while dest.exists():
                dest = output_root / f"instagram_{shortcode}_{idx}_{counter}{ext}"
                counter += 1
            dest.write_bytes(img_resp.content)
            if dest.is_file() and dest.stat().st_size > 0:
                paths.append(str(dest))
        except Exception as exc:
            logger.debug("Failed to download image %s: %s", img_url[:80], exc)

    if paths:
        logger.info("GraphQL fallback downloaded %d image(s) for %s", len(paths), shortcode)
    return paths


def process_instagram(url: str) -> str | list[str]:
    """Download an Instagram image/carousel or video. Heavy dependencies load on demand."""
    url = url.split("#", 1)[0].strip()
    if not is_valid_url(url):
        raise ValueError("Please provide a valid Instagram URL.")

    # Instagram /p/ URLs may be single images, carousels, or videos.
    # Prefer Instaloader (better for photos) then gallery-dl for every post URL.
    # Reels/videos keep the yt-dlp-first flow.
    is_post_url = bool(re.search(r"/p/[^/?#]+", url, flags=re.IGNORECASE))

    if is_post_url:
        try:
            image_paths = _try_instagram_post_images(url)
            if image_paths:
                return image_paths
        except Exception as exc:
            logger.warning("Instaloader post-first attempt failed; trying gallery-dl: %s", exc)
        try:
            image_paths = _try_gallery_dl_images(url)
            if image_paths:
                return image_paths
        except Exception as exc:
            logger.warning("gallery-dl post attempt failed; trying GraphQL: %s", exc)
        try:
            image_paths = _try_graphql_image_download(url)
            if image_paths:
                return image_paths
        except Exception as exc:
            logger.warning("GraphQL image fallback failed; trying yt-dlp: %s", exc)

    # Import yt-dlp only when a video-style download is requested.
    import yt_dlp

    download_dir = Path(DOWNLOAD_DIR)
    download_dir.mkdir(parents=True, exist_ok=True)
    ydl_opts = {
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(download_dir / "ig_%(id)s.%(ext)s"),
        "restrictfilenames": True,
        "socket_timeout": 15,
        "retries": 5,
        "progress_hooks": [download_progress_hook],
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) "
                "Gecko/20100101 Firefox/123.0"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.instagram.com/",
        },
        "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
    }

    cookie_file = _prepare_instagram_cookie_file()
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file
        logger.info("Instagram authenticated download enabled using configured cookies.")
    else:
        logger.info("No Instagram cookie jar configured; using public access only.")

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("Instagram returned no media information.")
            if info.get("entries"):
                info = next((entry for entry in info["entries"] if entry), info)

            raw_path = Path(ydl.prepare_filename(info))
            mp4_path = raw_path.with_suffix(".mp4")
            downloaded_file = mp4_path if mp4_path.exists() else raw_path
            if not downloaded_file.is_file():
                raise FileNotFoundError(f"Downloaded Instagram file not found: {raw_path}")

            final_path = _rename_downloaded_video(downloaded_file, info)
            logger.info("Instagram media ready: %s", final_path)
            return final_path
    except Exception as exc:
        err_text = str(exc).lower()
        logger.warning("Instagram yt-dlp attempt failed: %s", exc)

        # Pure image posts produce this exact message from yt-dlp.
        # Force the image download path instead of failing.
        if "no video" in err_text or "there is no video in this post" in err_text:
            logger.info("Detected pure image post; forcing image download path")
            for attempt_fn, label in (
                (_try_instagram_post_images, "Instaloader"),
                (_try_gallery_dl_images, "gallery-dl"),
                (_try_graphql_image_download, "GraphQL"),
            ):
                try:
                    paths = attempt_fn(url)
                    if paths:
                        logger.info("Image path succeeded via %s (%d file(s))", label, len(paths))
                        return paths
                except Exception as img_exc:
                    logger.warning("%s image attempt failed: %s", label, img_exc)
            raise RuntimeError(
                "This Instagram post contains only images (no video). "
                "Image download failed via Instaloader, gallery-dl and GraphQL. "
                "Try uploading a valid Instagram cookie jar or check if the post is public."
            ) from exc

        # Other yt-dlp failures: still try image fallbacks for /p/ posts
        try:
            fallback_paths = _try_gallery_dl_images(url)
            if fallback_paths:
                return fallback_paths
        except Exception as fallback_exc:
            logger.warning("gallery-dl fallback failed: %s", fallback_exc)

        if is_post_url:
            try:
                fallback_paths = _try_instagram_post_images(url)
                if fallback_paths:
                    return fallback_paths
            except Exception as fallback_exc:
                logger.warning("Instaloader fallback failed: %s", fallback_exc)
            try:
                fallback_paths = _try_graphql_image_download(url)
                if fallback_paths:
                    return fallback_paths
            except Exception as fallback_exc:
                logger.warning("GraphQL fallback failed: %s", fallback_exc)

        raise


async def send_video_to_user(bot, chat_id: int, video_path: str) -> None:
    """Send one downloaded video to a Telegram user."""
    try:
        with open(video_path, "rb") as video:
            await bot.send_video(chat_id, video, caption=Path(video_path).name)
    except Exception:
        logger.exception("Failed to send Instagram video to chat %s", chat_id)


def cleanup_video(video_path: str) -> None:
    """Delete a downloaded file after it has been sent."""
    if not video_path:
        return
    try:
        Path(video_path).unlink(missing_ok=True)
        gc.collect()
    except Exception:
        logger.exception("Failed to clean up Instagram file: %s", video_path)

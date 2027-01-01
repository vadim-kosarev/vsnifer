"""
Telegram bot for collecting and managing video content from channels.

This bot connects to specified Telegram channels and allows viewing,
downloading, and managing video posts.
"""

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import argparse
import shutil
from collections import Counter

from dotenv import load_dotenv
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.types import Message

from config import (
    ConnectionDropMonitor,
    ProxyManager,
    ProxySwitchNeeded,
    load_app_config,
)
from log_setup import log_event, logged_run, setup_logging

# Load environment variables
load_dotenv()

setup_logging(Path(__file__).stem)
logger: logging.Logger = logging.getLogger(__name__)


class TelegramCredentials(BaseModel):
    """Telegram API credentials."""

    api_id: int
    api_hash: str
    phone: Optional[str] = None  # User account phone (international format, e.g. +79001234567)
    bot_token: Optional[str] = None  # Bot token (alternative to phone auth)

    class Config:
        """Pydantic config."""

        extra = "forbid"


class ChannelPost(BaseModel):
    """Represents a post from a Telegram channel."""

    post_id: int
    text: Optional[str] = None
    has_media: bool = False
    media_type: Optional[str] = None
    date: str
    views: Optional[int] = None
    forwards: Optional[int] = None
    replies: Optional[int] = None
    reactions_total: Optional[int] = None
    reactions: Optional[dict[str, int]] = None  # {"👍": 12, "❤": 5, ...}

    class Config:
        """Pydantic config."""

        extra = "forbid"


def build_client_kwargs() -> dict:
    """
    Build TelegramClient extra kwargs from the proxy list in .env.json,
    falling back to the single-proxy settings in .env.

    Kept for backward compatibility with fetch_recent_posts.
    For download commands with rotation use ProxyManager directly.
    """
    return ProxyManager(load_app_config().proxies).build_client_kwargs()


def parse_reactions(message) -> tuple[Optional[int], Optional[dict[str, int]]]:
    """
    Extract reaction counts from a Telethon message.

    Returns:
        (reactions_total, reactions_breakdown) where breakdown maps
        emoji string → count. Custom emoji are keyed as "custom:<doc_id>".
        Both values are None if the message has no reactions.
    """
    msg_reactions = getattr(message, "reactions", None)
    if not msg_reactions or not getattr(msg_reactions, "results", None):
        return None, None

    breakdown: dict[str, int] = {}
    total: int = 0
    for r in msg_reactions.results:
        count: int = r.count
        total += count
        emoticon: Optional[str] = getattr(r.reaction, "emoticon", None)
        if emoticon:
            breakdown[emoticon] = count
        else:
            doc_id = getattr(r.reaction, "document_id", None)
            if doc_id:
                breakdown[f"custom:{doc_id}"] = count

    return total, breakdown or None


async def get_credentials() -> TelegramCredentials:
    """
    Load Telegram credentials from environment variables.

    Returns:
        TelegramCredentials: Loaded credentials.

    Raises:
        ValueError: If required environment variables are missing or invalid.
    """
    api_id: Optional[str] = os.getenv("API_ID")
    api_hash: Optional[str] = os.getenv("API_HASH")
    bot_token: Optional[str] = os.getenv("BOT_TOKEN")
    phone: Optional[str] = os.getenv("PHONE")

    if not all([api_id, api_hash]):
        raise ValueError("Missing required environment variables: API_ID, API_HASH")

    if not phone and not bot_token:
        raise ValueError("Missing auth method: set PHONE (user session) or BOT_TOKEN in .env")

    # Check for placeholder values
    placeholder_values: set[str] = {"YOUR_API_ID", "YOUR_API_HASH", "your_api_id_here", "your_api_hash_here"}
    if api_id in placeholder_values or api_hash in placeholder_values:
        raise ValueError("Placeholder values in .env")

    try:
        return TelegramCredentials(
            api_id=int(api_id),
            api_hash=api_hash,
            phone=phone,
            bot_token=bot_token,
        )
    except ValueError as e:
        raise ValueError(f"Invalid API_ID format. Must be a number, got: {api_id}") from e



async def fetch_recent_posts(
    channel_id: str, count: int = 10
) -> list[ChannelPost]:
    """
    Fetch recent posts from a Telegram channel.

    Args:
        channel_id: Channel identifier (e.g., '+otRtx2aMM0ZlMTVi').
        count: Number of recent posts to fetch.

    Returns:
        List of ChannelPost objects.
    """
    try:
        credentials: TelegramCredentials = await get_credentials()
    except ValueError as e:
        logger.error(f"Credential error: {e}")
        raise

    client: TelegramClient = TelegramClient(
        "vsnifer_session",
        credentials.api_id,
        credentials.api_hash,
        **build_client_kwargs(),
    )

    posts: list[ChannelPost] = []

    try:
        # Prefer user session (phone) over bot token — bots can't read arbitrary channels
        if credentials.phone:
            logger.info("Using user session auth (phone)")
            await asyncio.wait_for(
                client.start(phone=credentials.phone),
                timeout=120,  # Extra time for manual code entry on first run
            )
        else:
            logger.info("Using bot token auth")
            await asyncio.wait_for(
                client.start(bot_token=credentials.bot_token),
                timeout=30,
            )
        logger.info(f"Authenticated, fetching recent {count} posts from channel: {channel_id}")

        async def _collect_posts() -> list[ChannelPost]:
            # Resolve channel entity (uses cache if available)
            _work_dir = Path(os.getenv("WORK_DIR", "H:\\TEMP\\vk_vsf"))
            channel = await resolve_channel(client, channel_id, _work_dir / channel_to_folder_name(channel_id))
            result: list[ChannelPost] = []
            async for message in client.iter_messages(channel, limit=count):
                reactions_total, reactions = parse_reactions(message)
                post: ChannelPost = ChannelPost(
                    post_id=message.id,
                    text=message.text,
                    has_media=message.media is not None,
                    media_type=type(message.media).__name__ if message.media else None,
                    date=message.date.isoformat() if message.date else "Unknown",
                    views=getattr(message, "views", None),
                    forwards=getattr(message, "forwards", None),
                    replies=getattr(message.replies, "replies", None) if getattr(message, "replies", None) else None,
                    reactions_total=reactions_total,
                    reactions=reactions,
                )
                result.append(post)
                logger.debug(f"Fetched post {post.post_id}: {post.text[:50] if post.text else 'No text'}...")
            return result

        posts = await asyncio.wait_for(_collect_posts(), timeout=60)

        logger.info(f"Successfully fetched {len(posts)} posts")

    except Exception as e:
        logger.error(f"Error fetching posts: {e}")
        raise
    finally:
        await client.disconnect()

    return posts


async def display_posts(posts: list[ChannelPost]) -> None:
    """
    Display fetched posts in formatted output.

    Args:
        posts: List of ChannelPost objects to display.
    """
    if not posts:
        logger.info("No posts found")
        return

    logger.info(f"\n{'=' * 80}")
    logger.info(f"Found {len(posts)} posts")
    logger.info(f"{'=' * 80}\n")

    for i, post in enumerate(posts, 1):
        logger.info(f"Post #{i} (ID: {post.post_id})")
        logger.info(f"Date: {post.date}")
        logger.info(f"Has media: {post.has_media}")
        if post.media_type:
            logger.info(f"Media type: {post.media_type}")
        if post.views is not None:
            logger.info(f"Views: {post.views}")
        if post.forwards is not None:
            logger.info(f"Forwards: {post.forwards}")
        if post.replies is not None:
            logger.info(f"Replies: {post.replies}")
        if post.reactions_total is not None:
            breakdown: str = ""
            if post.reactions:
                breakdown = "  " + "  ".join(f"{e}×{c}" for e, c in post.reactions.items())
            logger.info(f"Reactions: {post.reactions_total}{breakdown}")
        if post.text:
            text_preview: str = post.text[:200]
            logger.info(f"Text: {text_preview}{'...' if len(post.text) > 200 else ''}")
        logger.info("-" * 80)


async def cmd_view_recent(args: argparse.Namespace) -> None:
    """
    Handle 'view-recent' command to show recent channel posts.

    Args:
        args: Parsed command arguments.
    """
    channel_id: str = args.channel or os.getenv("TARGET_CHANNEL", "+otRtx2aMM0ZlMTVi")
    channel_id = normalize_channel_id(channel_id)
    count: int = args.count

    try:
        logger.info(f"Fetching {count} recent posts from channel: {channel_id}")
        posts: list[ChannelPost] = await fetch_recent_posts(channel_id, count)
        await display_posts(posts)
    except ValueError as e:
        error_msg: str = str(e)
        if "Placeholder" in error_msg:
            logger.error(
                "Configuration error: Please update .env file with actual Telegram credentials.\n"
                "1. Go to https://my.telegram.org/apps\n"
                "2. Create application and get API_ID and API_HASH\n"
                "3. Update .env file with real values"
            )
        elif "Missing required" in error_msg:
            logger.error(f"Configuration error: {error_msg}")
        else:
            logger.error(f"Error: {error_msg}")
        raise


async def _human_delay(short: bool = False) -> None:
    """
    Sleep for a random human-like interval.

    short=True  →  0.3–1.2s  (between reading posts)
    short=False →  1.5–4.5s  (after downloading media)
    """
    delay: float = random.uniform(0.3, 1.2) if short else random.uniform(1.5, 4.5)
    logger.debug(f"Sleeping {delay:.1f}s (human delay)")
    await asyncio.sleep(delay)


def normalize_channel_id(channel_id: str) -> str:
    """
    Normalize channel identifier — only adds '@' for bare usernames.

    Leaves untouched:
      - https://t.me/... URLs
      - @username
      - +<invite_hash>
      - numeric IDs
    """
    channel_id = channel_id.strip()
    if (
        channel_id.startswith("http")        # full URL
        or channel_id.startswith("@")        # already @username
        or channel_id.startswith("+")        # private invite hash
        or channel_id.lstrip("-").isdigit()  # numeric ID
    ):
        return channel_id
    return f"@{channel_id}"


def parse_channels_env() -> list[str]:
    """
    Return the list of channel IDs to operate on.

    Priority:
      1. channels[] in .env.json  (preferred — structured, with names)
      2. CHANNELS env var         (legacy fallback)
      3. TARGET_CHANNEL env var   (single-channel fallback)
    """
    from config import load_app_config
    app_config = load_app_config()
    if app_config.channels:
        channels = [normalize_channel_id(c.url) for c in app_config.channels]
        logger.debug("Parsed channels from .env.json: %s", channels)
        return channels

    raw: str = os.getenv("CHANNELS", "").strip()
    if raw:
        channels = [normalize_channel_id(c) for c in raw.split(",") if c.strip()]
        logger.debug("Parsed CHANNELS env (legacy): %s", channels)
        return channels

    target: str = os.getenv("TARGET_CHANNEL", "").strip()
    if target:
        logger.debug("Falling back to TARGET_CHANNEL: %s", target)
        return [normalize_channel_id(target)]

    return []


def channel_to_folder_name(channel_id: str) -> str:
    """Convert any channel identifier to a safe folder name."""
    name: str = channel_id
    # Strip URL prefix: https://t.me/ or t.me/
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    # Strip leading punctuation
    name = name.lstrip("@").lstrip("+")
    # Replace characters unsafe for folder names
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "_")
    return name or "unknown_channel"


async def resolve_channel(client: TelegramClient, channel_id: str, channel_dir: Path):
    """
    Resolve channel_id to a Telethon entity, caching the numeric ID.

    On first call: calls get_entity(channel_id), saves entity.id to
    channel_dir/channel_id.txt so future calls use the stable numeric ID directly.

    Returns the resolved entity object.
    """
    cache_file: Path = channel_dir / "channel_id.txt"

    if cache_file.exists():
        cached_id: int = int(cache_file.read_text(encoding="utf-8").strip())
        logger.debug(f"Using cached channel ID: {cached_id}")
        entity = await client.get_entity(cached_id)
    else:
        logger.info(f"Resolving channel: {channel_id}")
        entity = await client.get_entity(channel_id)
        channel_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(str(entity.id), encoding="utf-8")
        logger.info(f"Resolved channel ID: {entity.id} → cached to {cache_file}")

    return entity


# Files in a post folder that are not media
POST_SERVICE_FILES: set[str] = {"meta.json", "text.txt"}
PARTIAL_DIR_NAME: str = ".partial"
# Results of later steps that stay valid when only the post metadata is refreshed
REFRESH_KEPT_META_KEYS: tuple[str, ...] = ("ad_check", "nude_check", "video_hash")

# Failed media downloads per post folder in this process
_media_failures: Counter[Path] = Counter()


class IncompleteDownloadError(Exception):
    """Some posts of a channel failed to download and should be retried."""


# Average of _human_delay(short=False)
AVG_POST_PAUSE_SEC: float = 3.0


class ChannelPlan(BaseModel):
    """What is to be downloaded from one channel, known before the download starts."""

    total_posts: int = 0
    total_bytes: int = 0
    pending: dict[int, int] = {}  # post id -> media size reported by Telegram


class ChannelStats(BaseModel):
    """Download counters of one channel in one run."""

    files: int = 0
    bytes: int = 0
    posts: int = 0
    skipped: int = 0  # in the last pass
    failed_posts: set[int] = set()
    duration_sec: float = 0.0
    download_sec: float = 0.0  # time spent on files only


class DownloadStats(BaseModel):
    """Download counters of one run."""

    proxy: str = ""
    drops: int = 0
    proxy_switches: int = 0
    retries: int = 0
    completed: set[str] = set()
    unavailable: set[str] = set()
    channels: dict[str, ChannelStats] = {}
    plan: dict[str, ChannelPlan] = {}

    def channel(self, channel_id: str) -> ChannelStats:
        return self.channels.setdefault(channel_id, ChannelStats())

    @property
    def planned_posts(self) -> int:
        return sum(p.total_posts for p in self.plan.values())

    @property
    def planned_bytes(self) -> int:
        return sum(p.total_bytes for p in self.plan.values())

    @property
    def left_posts(self) -> int:
        return sum(len(p.pending) for p in self.plan.values())

    @property
    def left_bytes(self) -> int:
        return sum(sum(p.pending.values()) for p in self.plan.values())

    def mark_done(self, channel_id: str, post_id: int) -> None:
        if channel_id in self.plan:
            self.plan[channel_id].pending.pop(post_id, None)

    def eta_sec(self) -> Optional[float]:
        """Time left by the average speed of this run plus the pauses between posts."""
        size: int = sum(c.bytes for c in self.channels.values())
        spent: float = sum(c.download_sec for c in self.channels.values())
        if not size or not spent:
            return None
        return self.left_bytes * spent / size + self.left_posts * AVG_POST_PAUSE_SEC


def _post_media_files(post_dir: Path) -> list[Path]:
    return [f for f in post_dir.iterdir() if f.is_file() and f.name not in POST_SERVICE_FILES]


def _has_downloadable_media(message: Message) -> bool:
    return bool(message.photo or message.document) and message.file is not None


def _is_media_file_valid(message: Message, path: Path) -> bool:
    """Check that a file is not empty and, for documents, has the size Telegram reports."""
    size: int = path.stat().st_size
    if size == 0:
        return False
    if message.document and message.file.size:
        return size == message.file.size
    return True


def is_post_complete(message: Message, post_dir: Path) -> bool:
    """A post is complete when meta.json exists and its media file is fully downloaded."""
    if not (post_dir / "meta.json").exists():
        return False
    if not _has_downloadable_media(message):
        return True
    return any(_is_media_file_valid(message, f) for f in _post_media_files(post_dir))


def _media_size(message: Message) -> int:
    return (message.file.size or 0) if _has_downloadable_media(message) else 0


async def plan_channel(
    client: TelegramClient, channel_id: str, count: int, work_dir: Path, since: Optional[datetime]
) -> ChannelPlan:
    """List the posts of a channel that are not downloaded yet. Downloads no media."""
    channel_dir: Path = work_dir / channel_to_folder_name(channel_id)
    channel = await resolve_channel(client, channel_id, channel_dir)
    pending: dict[int, int] = {}
    async for message in client.iter_messages(channel, limit=count):
        if since and message.date and message.date < since:
            break
        if not is_post_complete(message, channel_dir / str(message.id)):
            pending[message.id] = _media_size(message)
    return ChannelPlan(total_posts=len(pending), total_bytes=sum(pending.values()), pending=pending)


async def plan_download(
    client: TelegramClient,
    channels: list[str],
    count: int,
    work_dir: Path,
    since: Optional[datetime],
    stats: DownloadStats,
) -> None:
    """
    Fill stats.plan for channels that have no plan yet and log it.

    A channel that cannot be listed is reported and does not stop the download.
    """
    timeout: float = float(os.getenv("PLAN_TIMEOUT_SEC", "60"))
    not_planned: list[str] = []
    missing: list[str] = [ch for ch in channels if ch not in stats.plan]
    if not missing:
        return
    started: float = time.monotonic()
    for channel_id in missing:
        try:
            stats.plan[channel_id] = await asyncio.wait_for(
                plan_channel(client, channel_id, count, work_dir, since), timeout=timeout
            )
        except Exception as e:
            logger.warning(f"Cannot plan {channel_id}: {e!r}")
            not_planned.append(channel_id)

    logger.info(
        f"Plan: {len(stats.plan)} channels, {stats.left_posts} posts, "
        f"{stats.left_bytes / 1024 / 1024:.1f} MB ({time.monotonic() - started:.1f} s)"
    )
    for channel_id, plan in stats.plan.items():
        logger.info(
            f"  {channel_id}: {len(plan.pending)} posts, "
            f"{sum(plan.pending.values()) / 1024 / 1024:.1f} MB"
        )
    for channel_id in not_planned:
        logger.info(f"  {channel_id}: unknown")
    log_event(
        "download_plan",
        posts=stats.left_posts,
        bytes=stats.left_bytes,
        channels={
            ch: {"posts": len(p.pending), "bytes": sum(p.pending.values())}
            for ch, p in stats.plan.items()
        },
        not_planned=not_planned,
    )


def log_progress(stats: DownloadStats) -> None:
    """Log how much of the plan is done and the estimated time left."""
    if not stats.planned_posts:
        return
    done_posts: int = stats.planned_posts - stats.left_posts
    done_bytes: int = stats.planned_bytes - stats.left_bytes
    eta: Optional[float] = stats.eta_sec()
    eta_text: str = f", about {eta / 60:.0f} min left" if eta is not None else ""
    logger.info(
        f"Progress: {done_posts}/{stats.planned_posts} posts, "
        f"{done_bytes / 1024 / 1024:.0f}/{stats.planned_bytes / 1024 / 1024:.0f} MB{eta_text}"
    )
    log_event(
        "progress", posts_done=done_posts, posts_total=stats.planned_posts, bytes_done=done_bytes,
        bytes_total=stats.planned_bytes, eta_sec=None if eta is None else round(eta),
    )


async def download_post_media(
    client: TelegramClient, message: Message, post_dir: Path
) -> Optional[Path]:
    """
    Download media to a temporary subfolder and move it to post_dir when it is complete.

    Replaces broken media files left in post_dir by earlier interrupted runs.
    Returns None when the post has nothing to download.

    Raises:
        IncompleteDownloadError: the file is missing, empty or truncated.
    """
    partial_dir: Path = post_dir / PARTIAL_DIR_NAME
    if partial_dir.exists():
        shutil.rmtree(partial_dir)
    partial_dir.mkdir()

    downloaded: Optional[str] = await client.download_media(message, file=f"{partial_dir}/")
    if not downloaded:
        partial_dir.rmdir()
        if _has_downloadable_media(message):
            raise IncompleteDownloadError("media download returned nothing")
        return None

    source = Path(downloaded)
    if _has_downloadable_media(message) and not _is_media_file_valid(message, source):
        raise IncompleteDownloadError(
            f"got {source.stat().st_size} bytes, expected {message.file.size}"
        )

    for old_file in _post_media_files(post_dir):
        logger.info(f"Post {message.id}: removing old media file {old_file.name}")
        old_file.unlink()
    target: Path = source.replace(post_dir / source.name)
    partial_dir.rmdir()
    return target


async def download_channel_posts(
    client: TelegramClient,
    channel_id: str,
    count: int,
    work_dir: Path,
    since: Optional[datetime] = None,
    refresh_meta: bool = False,
    stats: Optional[DownloadStats] = None,
) -> None:
    """
    Download recent posts from a channel into work/<channel>/<post_id>/.

    Args:
        since: If set, skip posts older than this datetime and stop iterating
               once the boundary is crossed (posts are returned newest→oldest).
        refresh_meta: If True, re-fetch and overwrite meta.json / text.txt for
               every post (including already-downloaded ones) without touching
               existing media files.

    Each post folder contains:
      meta.json       — post metadata (id, date, media type, views, forwards)
      text.txt        — post text (if any)
      channel_id.txt  — cached numeric channel ID (channel root folder)
      <media>         — photo/video/document files (if any)

    meta.json is written last, so a post with failed media is not marked as downloaded.

    Raises:
        IncompleteDownloadError: some posts failed and have attempts left
            (MEDIA_MAX_ATTEMPTS per post in one run).
    """
    max_attempts: int = int(os.getenv("MEDIA_MAX_ATTEMPTS", "5"))
    failed_posts: list[int] = []
    stats = stats or DownloadStats()
    ch_stats: ChannelStats = stats.channel(channel_id)
    ch_stats.skipped = 0
    channel_dir: Path = work_dir / channel_to_folder_name(channel_id)
    channel_dir.mkdir(parents=True, exist_ok=True)

    # Resolve once → get stable entity, cache numeric ID
    channel = await resolve_channel(client, channel_id, channel_dir)
    mode_label: str = " [refresh-meta]" if refresh_meta else ""
    if since:
        logger.info(f"Saving posts to: {channel_dir} (since {since.isoformat()}){mode_label}")
    else:
        logger.info(f"Saving posts to: {channel_dir}{mode_label}")

    downloaded: int = 0
    skipped: int = 0
    refreshed: int = 0
    total: int = 0  # incremented as we iterate (actual messages received)
    ch: str = channel_dir.name  # short channel label for log messages

    async for message in client.iter_messages(channel, limit=count):
        total += 1

        # iter_messages returns newest→oldest; once we go past the since boundary, stop
        if since and message.date and message.date < since:
            logger.info(f"[{ch}][{total}] Post {message.id} ({message.date}) is before --since, stopping")
            break

        post_dir: Path = channel_dir / str(message.id)
        meta_exists: bool = (post_dir / "meta.json").exists()

        # In refresh-meta mode skip posts that were never downloaded
        if refresh_meta and not meta_exists:
            logger.debug(f"[{ch}][{total}/{count}] Post {message.id}: not downloaded, skipping in refresh mode")
            skipped += 1
            ch_stats.skipped += 1
            continue

        # In normal mode skip already downloaded posts
        if not refresh_meta and is_post_complete(message, post_dir):
            logger.debug(f"[{ch}][{total}/{count}] Post {message.id}: already downloaded, skipping")
            skipped += 1
            ch_stats.skipped += 1
            continue

        if refresh_meta and meta_exists:
            logger.info(f"[{ch}][{total}/{count}] Post {message.id} ({message.date}): refreshing meta")
        elif meta_exists:
            logger.warning(f"[{ch}][{total}/{count}] Post {message.id}: media is incomplete, downloading again")
        else:
            logger.info(f"[{ch}][{total}/{count}] Post {message.id} ({message.date})")

        post_dir.mkdir(exist_ok=True)

        # Build metadata (saved after media)
        reactions_total, reactions = parse_reactions(message)
        meta: dict = {
            "post_id": message.id,
            "date": message.date.isoformat() if message.date else None,
            "has_media": message.media is not None,
            "media_type": type(message.media).__name__ if message.media else None,
            # Same id when the file is forwarded to another channel: used to find repeats
            "tg_doc_id": message.document.id if message.document else None,
            "views": getattr(message, "views", None),
            "forwards": getattr(message, "forwards", None),
            "replies": getattr(message.replies, "replies", None) if getattr(message, "replies", None) else None,
            "reactions_total": reactions_total,
            "reactions": reactions,
        }

        # Save / overwrite text
        if message.text:
            (post_dir / "text.txt").write_text(message.text, encoding="utf-8")
        elif (post_dir / "text.txt").exists() and refresh_meta:
            # Post no longer has text — remove stale file
            (post_dir / "text.txt").unlink()

        if refresh_meta and meta_exists:
            # Meta-only refresh — do not download media; checks of the unchanged file stay valid
            try:
                old_meta = json.loads((post_dir / "meta.json").read_text(encoding="utf-8"))
                meta.update({k: old_meta[k] for k in REFRESH_KEPT_META_KEYS if k in old_meta})
            except (OSError, ValueError, TypeError) as e:
                logger.warning(f"[{ch}] Post {message.id}: cannot read old meta.json: {e}")
            (post_dir / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            refreshed += 1
            await _human_delay(short=True)
            continue

        # Keep the ad check of a post downloaded again; nude_check belongs to the old file
        if meta_exists:
            try:
                old_meta: dict = json.loads((post_dir / "meta.json").read_text(encoding="utf-8"))
                if "ad_check" in old_meta:
                    meta["ad_check"] = old_meta["ad_check"]
            except (OSError, ValueError, TypeError) as e:
                logger.warning(f"[{ch}] Post {message.id}: cannot read old meta.json: {e}")

        # Download media
        if message.media:
            started: float = time.monotonic()
            attempt: int = _media_failures[post_dir] + 1
            try:
                media_path: Optional[Path] = await download_post_media(client, message, post_dir)
            except Exception as e:
                _media_failures[post_dir] += 1
                attempts: int = _media_failures[post_dir]
                logger.error(
                    f"[{ch}][{total}/{count}] Post {message.id}: media download failed "
                    f"(attempt {attempts}/{max_attempts}, {time.monotonic() - started:.0f} s, "
                    f"proxy {stats.proxy}): {e!r}"
                )
                ch_stats.failed_posts.add(message.id)
                log_event(
                    "file_failed", channel=ch, post_id=message.id, attempt=attempts,
                    duration_sec=round(time.monotonic() - started, 1), proxy=stats.proxy, error=repr(e),
                )
                if attempts < max_attempts:
                    failed_posts.append(message.id)
                await _human_delay(short=False)
                continue
            if media_path:
                size: int = media_path.stat().st_size
                elapsed: float = max(time.monotonic() - started, 0.001)
                size_mb: float = size / 1024 / 1024
                logger.info(
                    f"[{ch}][{total}/{count}] Post {message.id}: saved media → {media_path.name} "
                    f"({size_mb:.2f} MB in {elapsed:.1f} s, {size_mb / elapsed:.2f} MB/s, "
                    f"proxy {stats.proxy}, attempt {attempt})"
                )
                log_event(
                    "file_downloaded", channel=ch, post_id=message.id, file=media_path.name, bytes=size,
                    duration_sec=round(elapsed, 2), mb_per_sec=round(size_mb / elapsed, 3),
                    proxy=stats.proxy, attempt=attempt,
                )
                ch_stats.files += 1
                ch_stats.bytes += size
                ch_stats.download_sec += elapsed
            else:
                logger.info(f"[{ch}][{total}/{count}] Post {message.id}: no downloadable media")

        (post_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ch_stats.failed_posts.discard(message.id)
        ch_stats.posts += 1
        stats.mark_done(channel_id, message.id)
        if message.media:
            log_progress(stats)
        await _human_delay(short=not message.media)
        downloaded += 1

    if refresh_meta:
        logger.info(f"Done: {refreshed} meta refreshed, {downloaded} new, {skipped} skipped (total seen: {total})")
    else:
        logger.info(f"Done: {downloaded} downloaded, {skipped} already existed (total seen: {total})")

    if failed_posts:
        raise IncompleteDownloadError(f"{len(failed_posts)} post(s) failed: {failed_posts}")


# Errors that no retry or proxy switch can fix: the channel itself is unavailable.
# ValueError is what Telethon get_entity() raises for an unknown or not joined channel.
PERMANENT_CHANNEL_ERRORS: tuple[type[Exception], ...] = (
    ChannelInvalidError,
    ChannelPrivateError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    ValueError,
)


async def _proxy_watchdog(monitor: ConnectionDropMonitor, check_interval: float = 15.0) -> None:
    """
    Periodically check the connection drop counter.
    Raises ProxySwitchNeeded when the threshold is exceeded.
    """
    while True:
        await asyncio.sleep(check_interval)
        if monitor.should_switch():
            raise ProxySwitchNeeded(
                f"Connection dropped {monitor.drop_count} times — proxy switch required"
            )


async def _download_with_watchdog(
    client: TelegramClient,
    channel_id: str,
    count: int,
    work_dir: Path,
    since: Optional[datetime],
    monitor: ConnectionDropMonitor,
    refresh_meta: bool = False,
    stats: Optional[DownloadStats] = None,
) -> bool:
    """
    Run download_channel_posts concurrently with a proxy watchdog task.

    Returns:
        True  — the watchdog triggered a proxy switch (download was interrupted).
        False — the download completed normally.

    Raises any exception coming from the download task (non-proxy errors).
    """
    download_task = asyncio.create_task(
        download_channel_posts(client, channel_id, count, work_dir, since, refresh_meta, stats)
    )
    watchdog_task = asyncio.create_task(_proxy_watchdog(monitor))

    done, pending = await asyncio.wait(
        {download_task, watchdog_task},
        return_when=asyncio.FIRST_COMPLETED,
    )

    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    if watchdog_task in done and not watchdog_task.cancelled():
        exc = watchdog_task.exception()
        if isinstance(exc, ProxySwitchNeeded):
            logger.warning(str(exc))
            return True
        if exc is not None:
            raise exc

    if download_task in done and not download_task.cancelled():
        exc = download_task.exception()
        if exc is not None:
            raise exc

    return False


def log_download_summary(stats: DownloadStats, total_channels: int, duration_sec: float) -> None:
    """Log the result of a run per channel and in total."""
    logger.info("=" * 60)
    logger.info("Download summary")
    for channel_id, ch in stats.channels.items():
        state: str = (
            "completed" if channel_id in stats.completed
            else "unavailable" if channel_id in stats.unavailable
            else "NOT COMPLETED"
        )
        logger.info(
            f"  {channel_id}: {state}, {ch.posts} posts, {ch.files} files, "
            f"{ch.bytes / 1024 / 1024:.1f} MB, {ch.skipped} skipped, "
            f"{len(ch.failed_posts)} failed, {ch.duration_sec:.0f} s"
        )
        log_event(
            "channel_summary", channel=channel_id, state=state.lower(), posts=ch.posts, files=ch.files,
            bytes=ch.bytes, skipped=ch.skipped, failed_posts=sorted(ch.failed_posts),
            duration_sec=round(ch.duration_sec, 1),
        )
    files: int = sum(c.files for c in stats.channels.values())
    size: int = sum(c.bytes for c in stats.channels.values())
    skipped: int = sum(c.skipped for c in stats.channels.values())
    failed: int = sum(len(c.failed_posts) for c in stats.channels.values())
    logger.info(
        f"  Total: {len(stats.completed)}/{total_channels} channels, {files} files, "
        f"{size / 1024 / 1024:.1f} MB, {skipped} skipped, {failed} failed, {stats.drops} drops, "
        f"{stats.proxy_switches} proxy switches, {stats.retries} retries, {duration_sec:.0f} s"
    )
    logger.info(
        f"  Plan: {stats.planned_posts} posts, {stats.planned_bytes / 1024 / 1024:.1f} MB; "
        f"actual: {sum(c.posts for c in stats.channels.values())} posts, {size / 1024 / 1024:.1f} MB"
    )
    logger.info("=" * 60)
    log_event(
        "download_summary", planned_posts=stats.planned_posts, planned_bytes=stats.planned_bytes, channels_total=total_channels, channels_completed=len(stats.completed),
        channels_unavailable=sorted(stats.unavailable), files=files, bytes=size, skipped=skipped,
        failed=failed, drops=stats.drops, proxy_switches=stats.proxy_switches, retries=stats.retries,
        duration_sec=round(duration_sec, 1),
    )


async def cmd_download(args: argparse.Namespace) -> None:
    """
    Handle 'download' command with retry logic.
    If not all channels download successfully, retries up to DOWNLOAD_MAX_RETRIES times, DOWNLOAD_RETRY_DELAY_MIN apart.
    """
    # Determine channel list
    if args.all_channels:
        channels: list[str] = parse_channels_env()
        if not channels:
            logger.error("--all-channels: CHANNELS is not set in .env")
            raise ValueError("CHANNELS not configured")
    elif args.channel:
        channels = [normalize_channel_id(args.channel)]
    else:
        target: str = os.getenv("TARGET_CHANNEL", "").strip()
        if not target:
            logger.error("No channel specified. Use --channel, --all-channels, or set TARGET_CHANNEL in .env")
            raise ValueError("No channel specified")
        channels = [normalize_channel_id(target)]

    if not channels:
        logger.error("No channels configured. Use --channel or set CHANNELS in .env")
        raise ValueError("No channels configured")

    work_dir: Path = Path(args.work_dir)
    count: int = args.count
    refresh_meta: bool = getattr(args, "refresh_meta", False)

    # Parse --since date filter
    since: Optional[datetime] = None
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            logger.info(f"Filtering posts since: {since.isoformat()}")
        except ValueError:
            logger.error(
                f"Invalid --since value: {args.since!r}. "
                "Use ISO format: 2026-04-01 or 2026-04-01T10:00:00"
            )
            raise ValueError(f"Invalid --since: {args.since!r}")

    logger.info(f"Downloading {count} posts per channel from {len(channels)} channel(s): {channels}")

    try:
        credentials: TelegramCredentials = await get_credentials()
    except ValueError as e:
        logger.error(f"Credential error: {e}")
        raise

    stats = DownloadStats()
    started: float = time.monotonic()
    with logged_run("download"):
        try:
            await _run_download_passes(
                channels, credentials, count, work_dir, since, refresh_meta, stats
            )
        finally:
            log_download_summary(stats, len(channels), time.monotonic() - started)


async def _run_download_passes(
    channels: list[str],
    credentials: TelegramCredentials,
    count: int,
    work_dir: Path,
    since: Optional[datetime],
    refresh_meta: bool,
    stats: DownloadStats,
) -> None:
    """Try every proxy for unfinished channels; pause and repeat until done or out of retries."""
    max_retries: int = int(os.getenv("DOWNLOAD_MAX_RETRIES", "10"))
    retry_delay_min: float = float(os.getenv("DOWNLOAD_RETRY_DELAY_MIN", "10"))
    retry_count = 0

    while True:
        app_config = load_app_config()
        proxy_manager = ProxyManager(app_config.proxies)
        monitor = ConnectionDropMonitor(
            max_drops=app_config.proxy_switch_max_drops,
            window_secs=app_config.proxy_switch_window_secs,
        )
        monitor.attach()

        completed_channels: set[str] = set()
        unavailable_channels: set[str] = set()
        stats.completed = completed_channels
        stats.unavailable = unavailable_channels
        max_attempts: int = max(proxy_manager.count, 1)

        for attempt in range(max_attempts):
            remaining: list[str] = [
                ch for ch in channels if ch not in completed_channels | unavailable_channels
            ]
            if not remaining:
                break

            if attempt > 0:
                proxy_manager.advance()

            logger.info(
                f"Proxy attempt {attempt + 1}/{max_attempts}: {proxy_manager.describe_current()}"
            )

            stats.proxy = proxy_manager.describe_current()
            drops_before: int = monitor.total_drops
            attempt_started: float = time.monotonic()
            log_event("proxy_started", proxy=stats.proxy, channels_left=len(remaining))

            client: TelegramClient = TelegramClient(
                "vsnifer_session",
                credentials.api_id,
                credentials.api_hash,
                **proxy_manager.build_client_kwargs(),
            )

            switch_triggered: bool = False
            try:
                if credentials.phone:
                    await asyncio.wait_for(client.start(phone=credentials.phone), timeout=120)
                else:
                    await asyncio.wait_for(
                        client.start(bot_token=credentials.bot_token), timeout=30
                    )

                if not refresh_meta:
                    await plan_download(client, remaining, count, work_dir, since, stats)

                for channel_id in remaining:
                    logger.info(f"--- Channel: {channel_id} ---")
                    channel_started: float = time.monotonic()
                    try:
                        switch_triggered = await _download_with_watchdog(
                            client, channel_id, count, work_dir, since, monitor, refresh_meta, stats
                        )
                    except PERMANENT_CHANNEL_ERRORS as e:
                        logger.error(f"Channel {channel_id} is unavailable, skipping: {e!r}")
                        log_event("channel_unavailable", channel=channel_id, error=repr(e))
                        unavailable_channels.add(channel_id)
                        continue
                    except Exception as e:
                        # Not completed: stays in the list for the next proxy or retry
                        logger.error(f"Failed to download from {channel_id}, will retry: {e!r}")
                        log_event("channel_failed", channel=channel_id, proxy=stats.proxy, error=repr(e))
                        continue
                    finally:
                        stats.channel(channel_id).duration_sec += time.monotonic() - channel_started

                    if switch_triggered:
                        logger.warning(
                            f"Proxy switch triggered during '{channel_id}' — "
                            f"will reconnect and resume"
                        )
                        stats.proxy_switches += 1
                        log_event("proxy_switch", channel=channel_id, proxy=stats.proxy)
                        monitor.reset()
                        break

                    completed_channels.add(channel_id)
                    if channel_id in stats.plan:
                        # Posts given up on or no longer listed must not inflate the ETA
                        stats.plan[channel_id].pending.clear()

            except Exception as e:
                logger.error(f"Client error on attempt {attempt + 1}: {e!r}")
                log_event("client_error", proxy=stats.proxy, error=repr(e))
            finally:
                drops: int = monitor.total_drops - drops_before
                stats.drops += drops
                log_event(
                    "proxy_finished", proxy=stats.proxy, drops=drops,
                    duration_sec=round(time.monotonic() - attempt_started, 1),
                )
                await client.disconnect()

        monitor.detach()

        # Done when nothing is left to retry (unavailable channels are not retried)
        if set(channels) <= completed_channels | unavailable_channels:
            logger.info(f"Download finished. Completed {len(completed_channels)}/{len(channels)} channel(s).")
            if unavailable_channels:
                logger.warning(f"Unavailable channels: {', '.join(sorted(unavailable_channels))}")
            return

        # Not all channels completed — check if we should retry
        if retry_count < max_retries:
            retry_count += 1
            stats.retries = retry_count
            log_event("retry_pause", retry=retry_count, channels_completed=len(completed_channels))
            logger.warning(
                f"Only {len(completed_channels)}/{len(channels)} channels completed. "
                f"Retry {retry_count}/{max_retries} after {retry_delay_min:g} minutes..."
            )
            await asyncio.sleep(retry_delay_min * 60)
        else:
            logger.error(
                f"FATAL: Failed to download all channels after {max_retries} retries. "
                f"Only {len(completed_channels)}/{len(channels)} channels completed. Aborting."
            )
            exit(1)


async def main() -> None:
    """Main entry point for the bot."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Telegram bot for collecting video content from channels",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python vk_vsf_bot.py view-recent
  python vk_vsf_bot.py view-recent --channel @babazoyka --count 20
  python vk_vsf_bot.py download --channel @babazoyka --count 50
  python vk_vsf_bot.py download --all-channels --count 20
  python vk_vsf_bot.py download --all-channels --since 2026-04-01
  python vk_vsf_bot.py download --all-channels --since 2026-04-01T10:00:00 --count 100
  python vk_vsf_bot.py download --all-channels --count 200 --refresh-meta
        """,
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # view-recent command
    view_recent_parser = subparsers.add_parser(
        "view-recent",
        help="View recent posts from a channel",
    )
    view_recent_parser.add_argument(
        "--channel",
        type=str,
        default=os.getenv("TARGET_CHANNEL", "+otRtx2aMM0ZlMTVi"),
        help="Channel ID or username (default from .env)",
    )
    view_recent_parser.add_argument(
        "--count",
        type=int,
        default=int(os.getenv("RECENT_POSTS_COUNT", "10")),
        help="Number of recent posts to fetch (default: 10)",
    )
    view_recent_parser.set_defaults(func=cmd_view_recent)

    # download command
    download_parser = subparsers.add_parser(
        "download",
        help="Download recent posts with media into work/<channel>/",
    )
    download_parser.add_argument(
        "--channel",
        type=str,
        default="",
        help="Single channel to download from (overrides --all-channels and TARGET_CHANNEL)",
    )
    download_parser.add_argument(
        "--all-channels",
        action="store_true",
        default=False,
        help="Download from all channels listed in CHANNELS env var",
    )
    download_parser.add_argument(
        "--count",
        type=int,
        default=int(os.getenv("RECENT_POSTS_COUNT", "10")),
        help="Number of recent posts to download (default: 10)",
    )
    download_parser.add_argument(
        "--work-dir",
        type=str,
        default=os.getenv("WORK_DIR", r"work"),
        help=r"Directory to save downloaded posts (default from .env: H:\TEMP\vk_vsf)",
    )
    download_parser.add_argument(
        "--since",
        type=str,
        default=None,
        metavar="DATE",
        help=(
            "Only download posts published on or after this date. "
            "Format: YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS (e.g. 2026-04-01 or 2026-04-01T10:00:00). "
            "Stops iteration as soon as an older post is encountered."
        ),
    )
    download_parser.add_argument(
        "--refresh-meta",
        action="store_true",
        default=False,
        dest="refresh_meta",
        help=(
            "Re-fetch and overwrite meta.json and text.txt for all posts "
            "(including already-downloaded ones). Media files are not touched."
        ),
    )
    download_parser.set_defaults(func=cmd_download)

    args: argparse.Namespace = parser.parse_args()

    # Show help if no command provided
    if not args.command:
        parser.print_help()
        return

    # Execute command
    try:
        if hasattr(args, "func"):
            await args.func(args)
        else:
            parser.print_help()
    except ValueError:
        # ValueError already logged, just exit cleanly
        exit(1)
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        exit(1)


if __name__ == "__main__":
    asyncio.run(main())


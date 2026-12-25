import logging
import re
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

MESSAGE_URL_RE = re.compile(
    r"https?://[^\s<>]*[^\s<>.,;:!?)\]]|www\.[^\s<>]*[^\s<>.,;:!?)\]]",
    re.IGNORECASE,
)
PREVIEW_EMBED_TYPES = {"link", "article", "image", "video", "gifv"}
MIRROR_JOIN_EVENT = "mirror_join"
MIRROR_MESSAGE_EVENT = "mirror_message"


def mirror_guild_room(guild_id) -> str:
    return f"mirror_guild:{int(guild_id)}"


class DashboardAuthor:
    """Minimal Discord-like author object for dashboard-originated messages."""

    def __init__(self, display_name: str, avatar_url: Optional[str] = None):
        self.display_name = str(display_name or "Dashboard user")
        self.name = self.display_name
        self.bot = False
        self.display_avatar = type("Avatar", (), {"url": avatar_url})()


@dataclass
class DashboardMirrorMessage:
    """Adapter that lets dashboard text use the same mirror pipeline as Discord."""

    id: int
    content: str
    author: DashboardAuthor
    channel: object
    guild: object
    jump_url: Optional[str] = None
    reference: object = None


@dataclass
class DashboardSendResult:
    translation: object
    origin_message: object
    mirrored_message: object


def split_message_links(text: str):
    """Split text into safe plain-text and http(s) link parts for templates."""
    source = str(text or "")
    parts = []
    last_end = 0
    for match in MESSAGE_URL_RE.finditer(source):
        if match.start() > last_end:
            parts.append({"kind": "text", "text": source[last_end : match.start()]})
        raw = match.group(0)
        href = raw if raw.casefold().startswith(("http://", "https://")) else f"https://{raw}"
        parts.append({"kind": "link", "text": raw, "href": href})
        last_end = match.end()
    if last_end < len(source) or not parts:
        parts.append({"kind": "text", "text": source[last_end:]})
    return parts


def message_to_transcript_entry(message, *, side: str, language: str):
    content = str(getattr(message, "content", "") or "")
    author = getattr(message, "author", None)
    author_name = (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or "Unknown"
    )
    jump_url = getattr(message, "jump_url", None)
    discord_url = jump_url or _discord_url_for_message(message)
    created_at = getattr(message, "created_at", None)
    timestamp = 0.0
    time_label = ""
    if created_at is not None:
        try:
            timestamp = float(created_at.timestamp())
            time_label = created_at.strftime("%b %d, %H:%M")
        except (AttributeError, TypeError, ValueError):
            timestamp = 0.0
            time_label = ""

    media = []
    for attachment in getattr(message, "attachments", None) or ():
        filename = getattr(attachment, "filename", None) or "Attachment"
        content_type = str(getattr(attachment, "content_type", "") or "").casefold()
        label = "Image" if content_type.startswith("image/") else "File"
        media.append(
            {
                "label": label,
                "name": filename,
                "href": discord_url or getattr(attachment, "url", None),
            }
        )
    for sticker in getattr(message, "stickers", None) or ():
        media.append(
            {
                "label": "Sticker",
                "name": getattr(sticker, "name", "Sticker") or "Sticker",
                "href": discord_url,
            }
        )
    for embed in getattr(message, "embeds", None) or ():
        embed_type = _embed_type(embed)
        label = "Link preview" if embed_type in PREVIEW_EMBED_TYPES else "Embed"
        media.append(
            {
                "label": label,
                "name": getattr(embed, "title", None) or label,
                "href": discord_url or getattr(embed, "url", None),
            }
        )

    return build_transcript_entry(
        message_id=getattr(message, "id", ""),
        side=side,
        language=language,
        author=author_name,
        content=content,
        media=media,
        discord_url=discord_url,
        timestamp=timestamp,
        time_label=time_label,
        is_bot=bool(getattr(author, "bot", False)),
    )


def build_transcript_entry(
    *,
    message_id=None,
    side: str,
    language: str,
    author: str,
    content: str,
    media=None,
    discord_url: Optional[str] = None,
    timestamp: float = 0.0,
    time_label: str = "",
    is_bot: bool = False,
):
    return {
        "id": str(message_id or ""),
        "side": side,
        "language": language,
        "author": str(author),
        "content": str(content or ""),
        "content_parts": split_message_links(content),
        "media": list(media or ()),
        "discord_url": discord_url,
        "timestamp": timestamp,
        "time_label": time_label,
        "is_bot": is_bot,
    }


async def fetch_channel_transcript(channel, *, side: str, language: str, limit: int = 25):
    if channel is None:
        return []
    entries = []
    try:
        async for message in channel.history(
            limit=max(1, int(limit)),
            oldest_first=False,
        ):
            entries.append(
                message_to_transcript_entry(message, side=side, language=language)
            )
    except Exception:
        log.warning("Failed to fetch dashboard mirror history.", exc_info=True)
    entries.reverse()
    return entries


def merge_transcript_entries(entries):
    return sorted(
        entries,
        key=lambda entry: entry.get("timestamp") or 0.0,
    )


def _embed_type(embed) -> str:
    value = getattr(embed, "type", None)
    return str(getattr(value, "value", value) or "").casefold()


def _discord_url_for_message(message) -> Optional[str]:
    guild = getattr(message, "guild", None)
    channel = getattr(message, "channel", None)
    guild_id = getattr(guild, "id", None)
    channel_id = getattr(channel, "id", None)
    message_id = getattr(message, "id", None)
    if not (guild_id and channel_id and message_id):
        return None
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

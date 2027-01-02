"""Internal data model for Daughter of Anton: people, messages, attachments, conversations."""

from __future__ import annotations

import base64
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from constants import BOT_NAME


# --- people ------------------------------------------------------------------

class Person:
    """A person who wrote a message."""

    def __init__(self, name: str, nick: str | None = None, user_id: str | None = None) -> None:
        self.name = name
        self.nick = nick
        self.id = user_id if user_id else str(uuid.uuid4())


# --- attachments -------------------------------------------------------------

@dataclass
class Attachment:
    """An attachment to a message. The subclass name is what gets stored and shown to the model."""

    filename: str
    data: bytes
    url: str | None = None
    mime: str | None = None

    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")

    @property
    def subtype(self) -> str:
        """'audio/mpeg' -> 'mpeg'; falls back to the file extension."""
        if self.mime and "/" in self.mime:
            return self.mime.split("/")[-1].split(";")[0]
        return self.filename.rsplit(".", 1)[-1].lower() if "." in self.filename else ""


class ImageAttachment(Attachment):
    @property
    def source(self) -> str:
        """Where an API can get the picture: its URL, or the image data itself as a data: URL."""
        if self.url:
            return self.url
        return f"data:image/{self.subtype};base64,{base64.b64encode(self.data).decode('ascii')}"


class VideoAttachment(Attachment): pass
class AudioAttachment(Attachment): pass
class TextAttachment(Attachment): pass
class PDFAttachment(Attachment): pass


ATTACHMENT_TYPES = {cls.__name__: cls for cls in
                    (ImageAttachment, VideoAttachment, AudioAttachment, TextAttachment, PDFAttachment)}


def attachment_class_for(content_type: str | None) -> type[Attachment]:
    """Pick the attachment class for a MIME type. Anything unrecognised is treated as text."""
    content_type = content_type or ""
    for prefix, cls in (("image/", ImageAttachment), ("video/", VideoAttachment),
                        ("audio/", AudioAttachment), ("text/", TextAttachment)):
        if content_type.startswith(prefix):
            return cls
    return PDFAttachment if content_type.endswith("pdf") else TextAttachment


# --- moderation --------------------------------------------------------------

# (our name, name in the /v1/moderations response, column name in the moderations table)
MODERATION_CATEGORIES = [
    ("harassment", "harassment", "harassment"),
    ("harassment_threats", "harassment/threatening", "harassment_threatening"),
    ("sexual_content", "sexual", "sexual"),
    ("hate", "hate", "hate"),
    ("hate_threat", "hate/threatening", "hate_threatening"),
    ("illicit", "illicit", "illicit"),
    ("illicit_violent", "illicit/violent", "illicit_violent"),
    ("self_harm_intent", "self-harm/intent", "self_harm_intent"),
    ("self_harm_instruction", "self-harm/instructions", "self_harm_instruction"),
    ("self_harm", "self-harm", "self_harm"),
    ("sexual_minors", "sexual/minors", "sexual_minors"),
    ("violence", "violence", "violence"),
    ("violence_graphic", "violence/graphic", "violence_graphic"),
]


@dataclass
class ModerationResult:
    """A moderation result for a message."""

    flagged: bool = False
    moderated: bool = False  # if the message has even been moderated yet
    categories: set[str] = field(default_factory=set)  # "our name"s from MODERATION_CATEGORIES
    banned_word: str | None = None

    def flagged_categories(self) -> list[str]:
        return [name for name, _, _ in MODERATION_CATEGORIES if name in self.categories]

    def reasons_as_string(self) -> str:
        reasons = self.flagged_categories() + (["banned_word"] if self.banned_word else [])
        return ", ".join(reasons)


# --- messages ----------------------------------------------------------------

class Message:
    """A message written by a person."""

    def __init__(self, content: str = "", author: Person | None = None, context: bool = False,
                 reference: Message | None = None) -> None:
        self.content = content
        self.author = author if author else Person(name="Unknown")
        self.timestamp: float = time.time()
        self.context = context  # transient channel context, never saved
        self.reference = reference  # the message this one replies to
        self.uuid = str(uuid.uuid4())
        self.attachments: list[Attachment] = []
        self.moderation = ModerationResult()

    def string_no_reply(self) -> str:
        nick = f"\\/\\{self.author.nick}" if self.author.nick else ""
        if self.moderation.flagged:
            return f"{self.author.name}{nick}: [Message moderated for: {self.moderation.reasons_as_string()}]"
        markers = "".join(f" [Attachment (type: {type(a).__name__}, filename: {a.filename})]"
                          for a in self.attachments)
        return f"{self.author.name}{nick}: {self.content} {markers}"

    def __str__(self) -> str:
        """The canonical way a message is shown to the model."""
        reply = f"(replying to: {self.reference.string_no_reply()}) " if self.reference else ""
        return reply + self.string_no_reply()

    def __repr__(self) -> str:
        return f"<Message author={self.author.name} timestamp={self.timestamp} context={self.context} content={self.content}>"


class AntonMessage(Message):
    """A message written by Daughter of Anton."""

    def __init__(self, content: str) -> None:
        super().__init__(content, author=Person(name=BOT_NAME))


class Conversation:
    """A conversation consisting of multiple messages, kept sorted by timestamp."""

    def __init__(self, messages: list[Message] | None = None) -> None:
        self.messages: list[Message] = list(messages or [])

    def add_message(self, message: Message) -> None:
        self.messages.append(message)
        self.messages.sort(key=lambda msg: msg.timestamp)

    def clear_context(self) -> None:
        """Drop all messages marked as context."""
        self.messages = [msg for msg in self.messages if not msg.context]


# --- long-term memory (memory.db) --------------------------------------------

@dataclass
class Fact:
    """Something DOA noted down. scope_id is the server it belongs to, or the channel for DMs."""
    id: int
    scope_id: int
    subject_id: int | None  # the user it is about, None = the server/chat itself
    subject_name: str | None
    content: str
    added_by: int
    added_by_name: str
    created_at: int

    def describe(self) -> dict:
        """The fact as the model sees it."""
        return {
            "id": self.id,
            "about": self.subject_name or "this server/chat",
            "fact": self.content,
            "told_by": self.added_by_name,
            "noted": datetime.fromtimestamp(self.created_at).strftime("%Y-%m-%d"),
        }


@dataclass
class ScheduledTask:
    """Something to do later, in one channel, on behalf of one user."""
    id: int
    channel_id: int
    user_id: int
    action: str  # "remind" (ping them with the text), "do" (the model carries out the text); DOA's own: "wake", "dream"
    text: str
    due_at: float  # unix timestamp
    repeat: str  # "never", "hourly", "daily", "weekly"
    timezone: str | None  # IANA name, None = the bot's local time
    attempts: int = 0


@dataclass
class DiaryEntry:
    """Something DOA wrote in her diary. scope_id 0 means she wrote it on her own time, not about one place."""
    id: int
    scope_id: int
    content: str
    created_at: int
    people: list[int]  # IDs of the users it mentions, so that /forget_me can find it


@dataclass
class Place:
    """A channel or DM where someone allowed DOA to talk unprompted."""
    id: int
    channel_id: int
    guild_id: int | None
    approved_by: int
    last_visit_at: float | None


@dataclass
class IndexedMessage:
    """A message in the total recall index (recall.db)."""
    message_id: int
    channel_id: int
    parent_id: int | None  # for public threads: the channel they are in, which decides who can see them
    guild_id: int | None  # None for DMs
    dm_user_id: int | None  # for DMs: who DOA is talking to there
    author_id: int
    author_name: str
    content: str
    created_at: int


# --- user profiles & history (users.db) --------------------------------------

@dataclass
class UserProfile:
    """Structured profile information loaded from users.db."""
    user_id: int
    name: str
    nick: str | None = None
    notes: str | None = None
    last_message_uuid: str | None = None
    last_seen_at: int | None = None
    user_data: UserData | None = None


@dataclass
class UserMessageHistoryEntry:
    """Single persisted message row authored by a user."""
    message_id: int
    conversation_id: int
    uuid: str
    content: str
    timestamp: int
    author_name: str
    author_nick: str | None


@dataclass
class UserModerationHistoryEntry:
    """Moderation record tied to one authored message."""
    message_id: int
    conversation_id: int
    uuid: str
    timestamp: int
    moderation: ModerationResult


@dataclass
class UserHistoryBundle:
    """Combined profile and historical records for one user."""
    profile: UserProfile | None
    messages: list[UserMessageHistoryEntry]
    moderations: list[UserModerationHistoryEntry]


# --- extra profile info (WIP, not wired up yet) ------------------------------

@dataclass
class Connection:
    """A single connected account (Steam, Spotify, etc.)"""
    type: str  # "steam", "spotify", "twitch", "youtube", etc.
    id: str  # Platform-specific ID (SteamID64, Spotify URI, etc.)
    name: Optional[str] = None  # Display name on that platform
    visibility: int = 0  # Discord visibility setting (0 = hidden, 1 = public)
    synced_at: Optional[datetime] = None


@dataclass
class SteamData:
    """Steam-specific data we can fetch after getting the connection"""
    steamid64: str
    persona_name: Optional[str] = None
    profile_url: Optional[str] = None
    avatar_url: Optional[str] = None
    owned_games: list[dict[str, Any]] = field(default_factory=list)  # Full game objects from API
    top_games: list[dict[str, Any]] = field(default_factory=list)  # Sorted by playtime
    recently_played: list[dict[str, Any]] = field(default_factory=list)
    last_updated: Optional[datetime] = None


@dataclass
class SpotifyData:
    """Optional: Spotify listening habits"""
    display_name: Optional[str] = None
    top_artists: list[dict] = field(default_factory=list)
    top_tracks: list[dict] = field(default_factory=list)
    last_listened: Optional[datetime] = None


@dataclass
class Activity:
    """Discord rich activity / presence"""
    type: str  # playing, listening, etc.
    name: str
    time: int  # unix timestamp
    details: Optional[str] = None
    state: Optional[str] = None
    timestamps: Optional[dict] = None


@dataclass
class UserData:
    """Main user data profile"""
    nickname_history: list[str] = field(default_factory=list)
    activity_history: list[Activity] = field(default_factory=list)
    connections: list[Connection] = field(default_factory=list)
    steam: Optional[SteamData] = None
    spotify: Optional[SpotifyData] = None

    def get_steam_connection(self) -> Optional[Connection]:
        """Helper to quickly find Steam connection"""
        return next((c for c in self.connections if c.type == "steam"), None)

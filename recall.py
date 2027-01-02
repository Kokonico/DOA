"""Total recall: keeps recall.db in step with Discord, and decides which of it may be shown where.

Servers opt in with /total_recall, DMs are indexed after the warning in privacy.py. Deleting or editing a
message does the same in the index (as long as the bot is online to notice).
"""

import asyncio
import re
import time
from datetime import datetime, timezone

import discord

import config
from classes import IndexedMessage
from constants import MAIN_LOG, Error, Info
from databases import memory_db, recall_db

# channels whose past has been read since we connected, so that from here on new messages move their cursor
_caught_up: set[int] = set()
_catching_up: dict[int, asyncio.Task] = {}  # guild ID -> the task reading its past


# --- putting messages in the index ---------------------------------------------

def _to_row(message: discord.Message, client: discord.Client) -> IndexedMessage | None:
    """The message as it goes into the index, or None if it must not (or needn't) be in there."""
    author, channel, guild = message.author, message.channel, message.guild
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return None
    if (author.bot and author.id != client.user.id) or author.id in config.BANNED_USERS:
        return None

    parent_id = dm_user_id = None
    if guild:
        if not recall_db.is_enabled(guild.id):
            return None
        if isinstance(channel, discord.Thread) and not channel.is_private():
            parent_id = channel.parent_id
    else:
        if not config.RECALL_DMS:
            return None
        if author.id != client.user.id:
            dm_user_id = author.id
        else:
            recipient = getattr(channel, "recipient", None)
            dm_user_id = recipient.id if recipient else recall_db.dm_user_of(channel.id)
        if dm_user_id is None:
            return None  # can't tell whose DM it is, so nobody could ever ask for it to be forgotten
    for person in {author.id, dm_user_id} - {None, client.user.id}:
        if memory_db.is_opted_out(person) or message.created_at.timestamp() < memory_db.forgotten_at(person):
            return None

    content = readable(message)
    if not content or any(word in content.lower() for word in config.MODERATION_WORDLIST):
        return None
    return IndexedMessage(message.id, channel.id, parent_id, guild and guild.id, dm_user_id, author.id, author.name,
                          content, int(message.created_at.timestamp()))


def readable(message: discord.Message) -> str:
    """Text of a message with @names instead of IDs, and the names of its files."""
    content = message.content
    for user in message.mentions:
        content = re.sub(rf"<@!?{user.id}>", f"@{user.name}", content)
    return " ".join([content, *(f"[file: {attachment.filename}]" for attachment in message.attachments)]).strip()


def index(message: discord.Message, client: discord.Client) -> None:
    """Add a message that was just sent."""
    row = _to_row(message, client)
    if row:
        recall_db.add([row])
    if message.guild and message.channel.id in _caught_up:
        recall_db.set_cursor(message.channel.id, message.guild.id, message.id)


def connection_lost() -> None:
    """Call on every new connection: messages may have been missed, so cursors stay put until we've caught up."""
    _caught_up.clear()


def start_catching_up(guild: discord.Guild, client: discord.Client) -> None:
    """Read a server's past in the background: everything the first time, later only what was missed."""
    running = _catching_up.get(guild.id)
    if running and not running.done():
        running.cancel()
    _catching_up[guild.id] = asyncio.create_task(_catch_up(guild, client))


async def _catch_up(guild: discord.Guild, client: discord.Client) -> None:
    channels = [channel for channel in (*guild.text_channels, *guild.voice_channels, *guild.threads)
                if (allowed := channel.permissions_for(guild.me)).view_channel and allowed.read_message_history]
    for channel in channels:
        started = time.time() - 60  # a minute of overlap, in case our clock is ahead of Discord's
        cursor = recall_db.get_cursor(channel.id)
        try:
            if cursor is None:
                history = channel.history(limit=config.RECALL_BACKFILL_PER_CHANNEL)
            else:
                history = channel.history(limit=None, after=discord.Object(cursor))
            batch: list[discord.Message] = []
            async for message in history:
                batch.append(message)
                if len(batch) == 100:
                    _add_batch(batch, client)
                    batch = []
                    if not recall_db.is_enabled(guild.id):
                        return
            _add_batch(batch, client)
            if not recall_db.is_enabled(guild.id):
                return
            # only now: if we're interrupted, this channel is simply read again next time
            newest = discord.utils.time_snowflake(datetime.fromtimestamp(started, timezone.utc))
            recall_db.set_cursor(channel.id, guild.id, max(newest, cursor or 0))
            _caught_up.add(channel.id)
        except Exception as e:
            MAIN_LOG.log(Error(f"Could not read the history of channel {channel.id}: {e}"))
    MAIN_LOG.log(Info(f"Total recall has caught up with guild {guild.id} ({len(channels)} channels)"))


def _add_batch(messages: list[discord.Message], client: discord.Client) -> None:
    recall_db.add([row for row in (_to_row(message, client) for message in messages) if row])


# --- who may see what -------------------------------------------------------------

def visible_channels(ctx, include_dms: bool = False) -> list[int]:
    """IDs of the indexed channels whose messages may be repeated where `ctx` is happening.

    The channel itself always is. Beyond that, the person asking must be able to see the source, and so
    must everyone else who can read the answer. Their own DMs count only if include_dms is set (or this is
    their DM), other people's never.
    """
    allowed = {ctx.channel.id}
    asker = ctx.author
    if ctx.guild is None and asker.id == ctx.client.user.id:
        # she came here by herself: what counts is what the person on the other side may see, not what she can
        asker = getattr(ctx.channel, "recipient", None)
        if asker is None:
            return list(allowed)
    if include_dms or ctx.guild is None:
        allowed.update(recall_db.dm_channels_of(asker.id))
    if ctx.guild:
        guilds = [ctx.guild]
    else:
        guilds = [guild for guild in ctx.client.guilds if guild.get_member(asker.id)]
    for guild in guilds:
        member = guild.get_member(asker.id)
        if member is None or not recall_db.is_enabled(guild.id):
            continue
        verdicts: dict[int, bool] = {}  # threads share their parent's verdict
        for channel_id, parent_id in recall_db.channels_of_guild(guild.id):
            source_id = parent_id or channel_id
            if source_id not in verdicts:
                source = guild.get_channel(source_id)  # None for private threads: those stay in themselves
                verdicts[source_id] = (
                        source is not None
                        and source.permissions_for(member).view_channel
                        and source.permissions_for(member).read_message_history
                        and (ctx.guild is None or _audience_can_see(source, ctx.channel))
                )
            if verdicts[source_id]:
                allowed.add(channel_id)
    return list(allowed)


def _audience_can_see(source: discord.abc.GuildChannel, here) -> bool:
    """Whether everyone who can read `here` can also read `source`."""
    here = getattr(here, "parent", None) or here
    guild = source.guild
    if here.id == source.id:
        return True
    if (source.permissions_for(guild.default_role).view_channel
            and not any(overwrite.view_channel is False for overwrite in source.overwrites.values())):
        return True  # public
    return all(source.permissions_for(member).view_channel for member in guild.members
               if not member.bot and here.permissions_for(member).view_channel)


def open_channels(guild: discord.Guild) -> list[int]:
    """Indexed channels that at least half of the people in the server can see. What DOA takes away from the
    day is shared with the whole server, so staff rooms and the like are left out."""
    people = [member for member in guild.members if not member.bot]
    verdicts: dict[int, bool] = {}
    result = []
    for channel_id, parent_id in recall_db.channels_of_guild(guild.id):
        source_id = parent_id or channel_id
        if source_id not in verdicts:
            source = guild.get_channel(source_id)
            verdicts[source_id] = source is not None and bool(people) and (
                    sum(source.permissions_for(member).view_channel for member in people) * 2 >= len(people))
        if verdicts[source_id]:
            result.append(channel_id)
    return result

"""Total recall: searching old messages. recall.py decides which ones may be shown where."""

import re
from datetime import datetime

import config
import recall
from classes import IndexedMessage
from databases import recall_db
from tools import ToolContext, tool


@tool
async def search_messages(ctx: ToolContext, query: str = "", from_user: str | None = None,
                          in_channel: str | None = None,
                          after: str | None = None, before: str | None = None,
                          include_their_dms: bool = False) -> dict | str:
    """Search every message you can remember in this server (or, in a DM, that person's DMs with you and the servers
    you share), however old. Use it for "who said that thing about...", "when did we...", "what did I miss", or whenever
    you half-remember something. Link to the message you found. It matches words, not meanings: if nothing turns up,
    try again with other words people might have used.

    Args:
        query: The words to look for. Fewer, rarer words work best. Leave empty to list the newest messages.
        from_user: Only messages by the person with this username.
        in_channel: Only messages in the channel with this name.
        after: Only messages from this ISO date (or date and time) on, in your local time.
        before: Only messages from before this ISO date.
        include_their_dms: In a server, also search the DMs of the person asking. Everyone here will see what you
            repeat from them, so only set this if they explicitly asked you to.
    """
    if ctx.guild and not recall_db.is_enabled(ctx.guild.id):
        return (
            "Total recall is switched off in this server, so you have no message history to search. Someone who can "
            "manage the server can turn it on with /total_recall.")
    channels = recall.visible_channels(ctx, include_dms=include_their_dms)
    if in_channel:
        wanted = in_channel.lstrip("#").lower()
        channels = [channel_id for channel_id in channels
                    if getattr(ctx.client.get_channel(channel_id), "name", "").lower() == wanted]
    who = {}
    if from_user:
        try:
            who["author_id"] = ctx.find_user(from_user)[0]
        except ValueError:  # not here (anymore), but maybe they once were
            who["author_name"] = from_user.strip("<@!> ")
    found = recall_db.search(re.findall(r"\w+", query), channels, **who, after=_timestamp(after),
                             before=_timestamp(before), limit=config.RECALL_MAX_RESULTS)
    return {"messages": [_describe(message, ctx) for message in found]} if found else "Nothing found."


@tool
async def read_messages_around(message_id: str, ctx: ToolContext) -> dict | str:
    """Read the conversation around a message you found with search_messages.

    Args:
        message_id: The id of the message.
    """
    message = recall_db.get(int(message_id))
    if message is None or message.channel_id not in recall.visible_channels(ctx, include_dms=ctx.guild is None):
        return "There is no such message, or it can't be shown here."
    return {"messages": [_describe(near, ctx) for near in recall_db.around(message, 10)]}


def _timestamp(date: str | None) -> float | None:
    return datetime.fromisoformat(date).timestamp() if date else None


def _describe(message: IndexedMessage, ctx: ToolContext) -> dict:
    channel = ctx.client.get_channel(message.channel_id)
    return {
        "id": str(message.message_id),
        "when": f"{datetime.fromtimestamp(message.created_at):%Y-%m-%d %H:%M}",
        "where": f"#{getattr(channel, 'name', 'an old thread')}" if message.guild_id else "a private DM",
        "who": "you" if message.author_id == ctx.client.user.id else message.author_name,
        "text": message.content[:600],
        "link": f"https://discord.com/channels/{message.guild_id or '@me'}/{message.channel_id}/{message.message_id}",
    }

"""Shared plumbing for anything that makes DOA say something in a channel: answers, scheduled tasks, visits."""

import asyncio
import io
from collections import defaultdict
from typing import Iterable

import discord

import config
from classes import AntonMessage, Conversation, Message
from constants import BOT_NAME, MAIN_LOG, Warn
from databases import conversations_db
from discord_utils import convert_message, mentions_to_ids, split_message

# one reply at a time per channel, so two quick messages can't overwrite each other's saved history
channel_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def fetch_reference(message: discord.Message, client: discord.Client, is_context: bool = False,
                          download_attachments: bool = False) -> Message | None:
    """The message this one replies to, converted to our Message class (None if there isn't one)."""
    if not message.reference or not message.reference.message_id:
        return None
    try:
        referenced = await message.channel.fetch_message(message.reference.message_id)
        return await convert_message(referenced, client, is_context, download_attachments)
    except Exception as e:
        MAIN_LOG.log(Warn(f"Failed to fetch referenced message: {e}"))
        return None


async def channel_context(channel: discord.abc.Messageable, client: discord.Client,
                          before: discord.Message | None = None) -> list[Message]:
    """Recent channel messages that don't involve the bot, as transient context for the model."""
    context = []
    async for msg in channel.history(limit=config.CONTEXT_MESSAGE_LIMIT, before=before and before.created_at):
        if msg.author == client.user or client.user in msg.mentions or msg == before:
            continue
        converted = await convert_message(msg, client, is_context=True, download_attachments=False)
        converted.reference = await fetch_reference(msg, client, is_context=True)
        context.append(converted)
    return context


async def deliver(response: AntonMessage, conversation: Conversation, channel: discord.abc.Messageable,
                  client: discord.Client, reply_to: discord.Message | None = None,
                  allowed_mentions: discord.AllowedMentions | None = None,
                  files: Iterable[tuple[str, bytes]] = ()) -> None:
    """Send DOA's response (as a reply, if reply_to is given) and save the conversation with it."""
    # because the AI model is stupid, sometimes it includes its own name in the response (even several times,
    # ex: "Daughter of Anton: Daughter of Anton: How can I help you?"), strip that out
    while response.content.startswith(f"{BOT_NAME}: "):
        response.content = response.content[len(f"{BOT_NAME}: "):].strip()
    conversation.add_message(response)

    # the stored reply keeps <@username> mentions, Discord gets real pings.
    # long replies are split to fit Discord's limit, each part replying to the one before it
    previous = reply_to
    is_dm = isinstance(channel, discord.DMChannel)
    guild = getattr(channel, "guild", None)
    for part in split_message(mentions_to_ids(response.content, client, guild)):
        previous = await channel.send(part or ".", reference=None if is_dm else previous,
                                      allowed_mentions=allowed_mentions)
    await _send_files(channel, list(files)[:10])

    conversation.clear_context()  # context messages are never saved
    conversations_db.save_conversation(channel.id, conversation)


async def _send_files(channel: discord.abc.Messageable, files: list[tuple[str, bytes]]) -> None:
    """Post the files tools made, after the reply. A failed upload must not cost us the reply itself."""
    if not files:
        return
    try:
        await channel.send(files=[discord.File(io.BytesIO(data), filename=name) for name, data in files])
    except discord.HTTPException as e:
        MAIN_LOG.log(Warn(f"Could not upload {len(files)} file(s): {e}"))
        await channel.send("(i made files for this but discord won't let me upload them here, sorry!)")

"""Daughter of Anton: entrypoint and Discord event handling."""

import asyncio
from collections import defaultdict

import discord
from discord import app_commands
from discord.ext import tasks

import agent
import config
import constants
import moderation
from classes import Conversation, Message
from commands import register_commands
from constants import BOT_NAME, MAIN_LOG, Debug, Info, Warn, Error
from databases import conversations_db
from discord_utils import convert_message, mentions_to_ids, split_message
from llm import BalanceTooLowError, create_model
from tools import ToolContext

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
model = create_model()
register_commands(tree, client, model)

# one reply at a time per channel, so two quick messages can't overwrite each other's saved history
channel_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


@tasks.loop(hours=config.HEALTH_CHECK_INTERVAL_HOURS)
async def update_status():
    """Check if the backend model is up, and update the bot's status accordingly."""
    if await asyncio.to_thread(model.health_check):
        status, text = discord.Status.online, config.STATUS_ONLINE_TEXT
    else:
        MAIN_LOG.log(Warn("Health check failed: backend model is not responding."))
        status, text = discord.Status.do_not_disturb, config.STATUS_DOWN_TEXT
    await client.change_presence(status=status, activity=discord.CustomActivity(name=text))


@client.event
async def on_ready():
    MAIN_LOG.log(Info("Bot is ready. Syncing commands..."))
    await tree.sync()
    MAIN_LOG.log(Info(f"Logged in as {client.user}"))
    if not update_status.is_running():
        update_status.start()


@client.event
async def on_guild_join(guild: discord.Guild):
    if guild.id not in config.BANNED_GUILDS:
        MAIN_LOG.log(Info(f"Joined guild {guild.name} ({guild.id})"))
        return
    MAIN_LOG.log(Warn(f"Joined banned guild {guild.name} ({guild.id}), leaving..."))
    # say why in the first channel we're allowed to talk in
    for channel in guild.text_channels:
        if channel.permissions_for(guild.me).send_messages:
            try:
                await channel.send(
                    "Hello! I'd love to be here, but it appears this server is on my blocklist! "
                    "You probably did something to me at some point. Bye!"
                )
            except Exception as e:
                MAIN_LOG.log(Warn(f"Failed to send leave message in guild {guild.name} ({guild.id}): {e}"))
            break
    await guild.leave()


async def fetch_reference(message: discord.Message, is_context: bool = False,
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


async def channel_context(message: discord.Message) -> list[Message]:
    """Recent channel messages that don't involve the bot, as transient context for the model."""
    context = []
    async for msg in message.channel.history(limit=config.CONTEXT_MESSAGE_LIMIT, before=message.created_at):
        if msg.author == client.user or client.user in msg.mentions or msg == message:
            continue
        converted = await convert_message(msg, client, is_context=True, download_attachments=False)
        converted.reference = await fetch_reference(msg, is_context=True)
        context.append(converted)
    return context


async def with_embeds(message: discord.Message) -> discord.Message:
    """Discord adds link previews shortly *after* a message arrives. If this message has a link but
    no embeds yet, give Discord a moment and fetch the finished version."""
    if not config.FEATURE_FLAGS["embed_support"] or message.embeds or "http" not in message.content:
        return message
    await asyncio.sleep(config.EMBED_WAIT_SECONDS)
    try:
        return await message.channel.fetch_message(message.id)
    except Exception as e:
        MAIN_LOG.log(Warn(f"Failed to re-fetch message for embeds: {e}"))
        return message


async def should_respond(message: discord.Message) -> bool:
    """DMs always; in servers only when mentioned or when someone replies to one of our messages."""
    if message.author == client.user or message.author.id in config.BANNED_USERS:
        return False
    if isinstance(message.channel, discord.DMChannel) or client.user in message.mentions:
        return True
    if message.reference and message.reference.message_id:
        referenced = message.reference.resolved  # filled in by Discord for replies, saves a fetch
        if not isinstance(referenced, discord.Message):
            try:
                referenced = await message.channel.fetch_message(message.reference.message_id)
            except Exception:
                return False
        return referenced.author == client.user
    return False


@client.event
async def on_message(message: discord.Message):
    if not await should_respond(message):
        return
    MAIN_LOG.log(Info(f"Received message from {message.author}: {message.content}"))
    is_dm = isinstance(message.channel, discord.DMChannel)

    async with channel_locks[message.channel.id], message.channel.typing():
        try:
            conversation = conversations_db.load_conversation(message.channel.id)
            message = await with_embeds(message)
            user_message = await convert_message(message, client)
            user_message.reference = await fetch_reference(message, download_attachments=True)
            conversation.add_message(user_message)

            if config.ENABLE_MODERATION:
                await asyncio.to_thread(moderation.moderate, conversation)
            if not is_dm:
                for context_message in await channel_context(message):
                    conversation.add_message(context_message)

            # the agent loop: the model may call tools (several rounds) before it answers
            response = await agent.respond(model, conversation, ToolContext(message=message, client=client))
        except BalanceTooLowError as e:
            MAIN_LOG.log(Warn("Balance too low to generate a response."))
            await message.channel.send(str(e), reference=None if is_dm else message)
            return
        except Exception as e:
            MAIN_LOG.log(Error("Error generating response"), e)
            await message.channel.send(
                f"an oopsies happened, sorry! here's the nerd details: ({e})",
                reference=None if is_dm else message,
            )
            return

        # because the AI model is stupid, sometimes it includes its own name in the response (even several times,
        # ex: "Daughter of Anton: Daughter of Anton: How can I help you?"), strip that out
        while response.content.startswith(f"{BOT_NAME}: "):
            response.content = response.content[len(f"{BOT_NAME}: "):].strip()
        conversation.add_message(response)

        # the stored reply keeps <@username> mentions, Discord gets real pings.
        # long replies are split to fit Discord's limit, each part replying to the one before it
        previous = message
        for part in split_message(mentions_to_ids(response.content, client, message.guild)):
            previous = await message.channel.send(part or ".", reference=None if is_dm else previous)

        conversation.clear_context()  # context messages are never saved
        conversations_db.save_conversation(message.channel.id, conversation)

    MAIN_LOG.log(Info(f"Sent response: {response.content}"))
    MAIN_LOG.log(Debug(
        f'Current conversation state: {[{"author": msg.author.name, "content": msg.content} for msg in conversation.messages]}'
    ))


if __name__ == "__main__":
    try:
        client.run(constants.DISCORD_BOT_TOKEN)
    except KeyboardInterrupt:
        print("Cleaning up...")
    # close logs with grace
    constants.MAIN_LOG.await_finish()
    constants.REMOTE_LOG.await_finish()
    constants.OLLAMA_LOG.await_finish()

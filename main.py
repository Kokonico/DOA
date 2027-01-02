"""Daughter of Anton: entrypoint and Discord event handling."""

import asyncio

import discord
from discord import app_commands
from discord.ext import tasks

import agent
import config
import constants
import moderation
import privacy
import recall
import scheduler
from classes import Message, Person, ScheduledTask
from commands import register_commands
from constants import MAIN_LOG, Debug, Info, Warn, Error
from databases import conversations_db, recall_db
from discord_utils import convert_message
from dreams import dream
from llm import BalanceTooLowError, Models
from mind import Mind
from replies import channel_context, channel_locks, deliver, fetch_reference
from tools import ToolContext

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
models = Models()
register_commands(tree, client, models)
mind = Mind(client, models)


@tasks.loop(hours=config.HEALTH_CHECK_INTERVAL_HOURS)
async def update_status():
    """Check if a model is up, and update the bot's status accordingly."""
    if await asyncio.to_thread(models.health_check):
        status, text = discord.Status.online, config.STATUS_ONLINE_TEXT
    else:
        MAIN_LOG.log(Warn("Health check failed: no model can be used."))
        status, text = discord.Status.do_not_disturb, config.STATUS_DOWN_TEXT
    await client.change_presence(status=status, activity=discord.CustomActivity(name=text))


@client.event
async def on_ready():
    MAIN_LOG.log(Info("Bot is ready. Syncing commands..."))
    await tree.sync()
    MAIN_LOG.log(Info(f"Logged in as {client.user}"))
    if not update_status.is_running():
        update_status.start()
    mind.ensure_schedule()
    if not run_scheduled_tasks.is_running():
        run_scheduled_tasks.start()
    for guild in client.guilds:
        if recall_db.is_enabled(guild.id):
            recall.start_catching_up(guild, client)


@client.event
async def on_connect():
    recall.connection_lost()


# --- keeping the total recall index in step with what people delete and edit ---

@client.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    recall_db.delete([payload.message_id])


@client.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    recall_db.delete(list(payload.message_ids))


@client.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
    recall_db.update(payload.message_id, recall.readable(payload.message))


@client.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    recall_db.delete_channel(channel.id)


@client.event
async def on_raw_thread_delete(payload: discord.RawThreadDeleteEvent):
    recall_db.delete_channel(payload.thread_id)


@client.event
async def on_guild_remove(guild: discord.Guild):
    recall_db.disable_guild(guild.id)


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


async def perform_task(task: ScheduledTask, channel: discord.abc.Messageable,
                       owner: discord.User | discord.Member) -> None:
    """Carry out a scheduled "do" task: like answering a message, except that nobody just wrote one."""
    pings = scheduler.only_ping(owner)
    async with channel_locks[task.channel_id], channel.typing():
        # says whose task this is, and gives the reply (and reactions) a message to attach to
        announcement = await channel.send(f"⏰ <@{owner.id}> time for the thing you scheduled!", allowed_mentions=pings)
        try:
            conversation = conversations_db.load_conversation(task.channel_id)
            if announcement.guild:
                for context_message in await channel_context(channel, client, before=announcement):
                    conversation.add_message(context_message)
            conversation.add_message(Message(
                f"[Scheduled task, due now. {owner.name} set this up earlier and isn't necessarily around, so don't "
                f"ask questions back. Carry it out and reply with the result: {task.text}]",
                author=Person(owner.name, owner.display_name, str(owner.id)),
                context=True,  # never saved, only the result is
            ))
            ctx = ToolContext(message=announcement, client=client, requester=owner, scheduled=True)
            response = await agent.respond(models, conversation, ctx, "scheduled_task")
        except BalanceTooLowError as e:
            await channel.send(str(e))
            return
        except Exception as e:
            MAIN_LOG.log(Error(f"Error carrying out scheduled task {task.id}"), e)
            await channel.send(f"i tried to do your scheduled task but an oopsies happened, sorry! ({e})")
            return
        await deliver(response, conversation, channel, client, reply_to=announcement, allowed_mentions=pings,
                      files=ctx.files)


task_scheduler = scheduler.Scheduler(client, perform_task, own={
    "wake": mind.wake,
    "dream": lambda task: dream(client, models),
})


@tasks.loop(seconds=config.SCHEDULE_CHECK_SECONDS)
async def run_scheduled_tasks():
    await task_scheduler.run_due()


@client.event
async def on_message(message: discord.Message):
    is_dm = isinstance(message.channel, discord.DMChannel)
    will_respond = await should_respond(message)
    if is_dm and will_respond:
        await privacy.warn_first_dm(message)  # before anything they say is remembered
    recall.index(message, client)
    if not will_respond:
        return
    MAIN_LOG.log(Info(f"Received message from {message.author}: {message.content}"))

    async with channel_locks[message.channel.id], message.channel.typing():
        try:
            conversation = conversations_db.load_conversation(message.channel.id)
            message = await with_embeds(message)
            user_message = await convert_message(message, client)
            user_message.reference = await fetch_reference(message, client, download_attachments=True)
            conversation.add_message(user_message)

            if config.ENABLE_MODERATION:
                await asyncio.to_thread(moderation.moderate, conversation)
                if user_message.moderation.flagged:
                    recall_db.delete([message.id])
            if not is_dm:
                for context_message in await channel_context(message.channel, client, before=message):
                    conversation.add_message(context_message)

            # the agent loop: the model may call tools (several rounds) before it answers
            ctx = ToolContext(message=message, client=client)
            response = await agent.respond(models, conversation, ctx, "reply")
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

        await deliver(response, conversation, message.channel, client, reply_to=message, files=ctx.files)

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

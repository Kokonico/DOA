"""Things DOA does later: reminders, tasks people gave her, and her own wake-ups and dreams.

Tasks live in memory.db, so they survive restarts; whatever came due while the bot was off runs at
the next check. `tools/schedule.py` creates them, `Scheduler.run_due()` is called every few seconds.
"""

import asyncio
import time
from datetime import datetime, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import discord

import config
from classes import ScheduledTask
from constants import MAIN_LOG, Error, Info, Warn
from databases import memory_db
from discord_utils import mentions_to_ids

MAX_ATTEMPTS = 5  # how often a reminder is retried when Discord has a hiccup


def parse_when(delay_minutes: float | None, at: str | None, timezone: str | None) -> float:
    """Turn "in N minutes" or an ISO date/time into a unix timestamp. Without a timezone, `at` is in
    the bot's own local time."""
    now = time.time()
    if (delay_minutes is None) == (at is None):
        raise ValueError("give either delay_minutes or at, not both")
    if delay_minutes is not None:
        due = now + delay_minutes * 60
    else:
        moment = datetime.fromisoformat(at)
        if moment.tzinfo is None and timezone:
            moment = moment.replace(tzinfo=ZoneInfo(timezone))
        due = moment.timestamp()
    if not now < due < now + config.SCHEDULE_MAX_DAYS * 86400:
        raise ValueError(f"the time must be in the future and within {config.SCHEDULE_MAX_DAYS} days "
                         f"(it is now {datetime.now().astimezone().isoformat(timespec='minutes')})")
    return due


def next_due(task: ScheduledTask, now: float) -> float | None:
    """When a repeating task runs next (None if it doesn't repeat). Runs missed while offline are
    skipped. Daily/weekly tasks keep their wall-clock time when daylight saving changes."""
    if task.repeat == "never":
        return None
    if task.repeat == "hourly":
        return task.due_at + 3600 * (max(0, int((now - task.due_at) // 3600)) + 1)
    step = timedelta(days=7 if task.repeat == "weekly" else 1)
    moment = datetime.fromtimestamp(task.due_at, ZoneInfo(task.timezone) if task.timezone else None) + step
    while moment.timestamp() <= now:
        moment += step
    return moment.timestamp()


# carries out a "do" task: (task, channel, the person who set it up)
Perform = Callable[[ScheduledTask, discord.abc.Messageable, discord.User | discord.Member], Awaitable[None]]


class Scheduler:
    def __init__(self, client: discord.Client, perform: Perform,
                 own: dict[str, Callable[[ScheduledTask], Awaitable[None]]]) -> None:
        """own: what to run for tasks that are DOA's own ("wake", "dream") instead of someone's."""
        self.client = client
        self.perform = perform
        self.own = own
        self._running: set[asyncio.Task] = set()  # asyncio only keeps weak references to tasks

    async def run_due(self) -> None:
        """Run everything that is due. Never raises: that would stop the loop calling it."""
        try:
            due = memory_db.due_tasks(time.time())
        except Exception as e:
            MAIN_LOG.log(Error(f"Could not read scheduled tasks: {e}"))
            return
        for task in due:
            try:
                await self._run(task)
            except (discord.NotFound, discord.Forbidden) as e:
                MAIN_LOG.log(Warn(f"Dropping scheduled task {task.id}, its channel or owner is out of reach: {e}"))
                memory_db.delete_task(task.id)
            except Exception as e:
                MAIN_LOG.log(Error(f"Scheduled task {task.id} failed (attempt {task.attempts + 1}): {e}"))
                if task.attempts + 1 >= MAX_ATTEMPTS:
                    self._finish(task)
                else:
                    memory_db.retry_task(task.id, time.time() + 60 * 2 ** task.attempts)

    async def _run(self, task: ScheduledTask) -> None:
        if task.action in self.own:
            self._finish(task)
            self._start(task, self.own[task.action](task))
            return
        if task.user_id in config.BANNED_USERS:
            memory_db.delete_task(task.id)
            return
        channel = self.client.get_channel(task.channel_id) or await self.client.fetch_channel(task.channel_id)
        guild = getattr(channel, "guild", None)
        if guild:
            owner = guild.get_member(task.user_id) or await guild.fetch_member(task.user_id)
        else:
            owner = self.client.get_user(task.user_id) or await self.client.fetch_user(task.user_id)

        MAIN_LOG.log(Info(f"Running scheduled task {task.id} ({task.action}) for {owner.name}"))
        if task.action == "remind":
            text = mentions_to_ids(task.text, self.client, guild)
            await channel.send(f"⏰ <@{owner.id}> {text}", allowed_mentions=only_ping(owner))
            self._finish(task)
        else:
            # finished first, and in the background: a slow job must not run twice or hold up reminders
            self._finish(task)
            self._start(task, self.perform(task, channel, owner))

    def _start(self, task: ScheduledTask, work: Awaitable[None]) -> None:
        job = asyncio.create_task(self._work(task, work))
        self._running.add(job)
        job.add_done_callback(self._running.discard)

    @staticmethod
    async def _work(task: ScheduledTask, work: Awaitable[None]) -> None:
        try:
            await work
        except Exception as e:
            MAIN_LOG.log(Error(f"Scheduled task {task.id} could not be carried out: {e}"))

    @staticmethod
    def _finish(task: ScheduledTask) -> None:
        """Remove the task, or move it to its next run if it repeats."""
        upcoming = next_due(task, time.time())
        if upcoming is None:
            memory_db.delete_task(task.id)
        else:
            memory_db.reschedule_task(task.id, upcoming)


def only_ping(user: discord.abc.Snowflake) -> discord.AllowedMentions:
    """Scheduled messages may ping the person who asked for them, and nobody else."""
    return discord.AllowedMentions(everyone=False, roles=False, users=[user], replied_user=False)

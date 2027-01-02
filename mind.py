"""A mind of her own: DOA wakes up on a schedule she edits herself and does whatever she feels like.

A wake-up (`Mind.wake`) happens nowhere in particular: no channel, and only the tools that work without one.
To talk to someone she has to *visit* a place where a person allowed it with /free_will. A visit is a separate
run of the agent loop inside that channel, with that place's memories only.
"""

import json
import random
import time
from datetime import datetime, timedelta

import discord

import agent
import budget
import config
import memory
from classes import Message, Person, Place, ScheduledTask
from constants import MAIN_LOG, Error, Info
from databases import ALONE, OWN_TASKS, conversations_db, memory_db
from llm import Models
from prompt import system_prompt
from replies import channel_context, channel_locks, deliver
from tools import ToolContext

SILENT = "<silent>"

_WAKE = """## Right now: time to yourself
You just woke up on your own. Nobody messaged you and nobody is waiting; this time is yours. Follow your curiosity. You can \
write in your diary, look something up, try something in the sandbox, drop by one of your places and say something, or change \
when you wake up next. Do one or two things you actually feel like, or nothing at all: that's fine too, and cheaper.

- Nobody sees your final answer here. To talk to people, use `visit`.
- Visit someone only if you have something worth saying: a follow-up on something they told you, a thing you found that \
they'd like, a joke that lands. "Just checking in" is not worth a ping-sized interruption.
- What you know from one place stays there. Don't carry what someone said in one place to another, least of all from a DM.
- `plan_wakeup` and `cancel_wakeup` edit your own schedule. Make it fit your life: more when something is going on, less \
when it's quiet. Your budget is limited, `check_budget` tells you how much is left."""

_VISIT = """[You decided to drop by here on your own; nobody asked you anything. Your reason: {why}
Look at the recent messages first. If you still have something worth saying, write that one message: short, casual, \
fitting what's going on, without explaining that you "woke up" or were "visiting". Don't ping anyone. If the moment is wrong \
or people are in the middle of something serious, answer exactly {silent} and nothing is sent.]"""


class Mind:
    def __init__(self, client: discord.Client, models: Models) -> None:
        self.client = client
        self.models = models

    # --- her schedule ---

    def ensure_schedule(self) -> None:
        """Make sure she wakes up (and dreams) at all: fills in whatever is missing."""
        own = {task.action for task in memory_db.get_tasks(OWN_TASKS, OWN_TASKS)}
        if config.ENABLE_DREAMS and "dream" not in own:
            self._plan_daily("dream", config.DREAM_TIME, "sleep")
        if config.ENABLE_MIND and "wake" not in own:
            for clock in config.MIND_DEFAULT_WAKEUPS:
                self._plan_daily("wake", clock, "whatever you feel like")

    @staticmethod
    def _plan_daily(action: str, clock: str, reason: str) -> None:
        hour, minute = map(int, clock.split(":"))
        due = datetime.now().replace(hour=hour, minute=minute, second=0, microsecond=0)
        if due <= datetime.now():
            due += timedelta(days=1)
        memory_db.add_task(OWN_TASKS, OWN_TASKS, action, reason, due.timestamp(), "daily", None)

    # --- waking up ---

    async def wake(self, task: ScheduledTask) -> None:
        """Run one wake-up. Everything she does happens through tools."""
        if not config.ENABLE_MIND:
            return
        self.ensure_schedule()  # in case that was the last one she had planned
        today = f"wakeups:{datetime.now():%Y-%m-%d}"
        count = int(memory_db.get_state(today, "0"))
        if count >= config.MIND_MAX_WAKEUPS_PER_DAY or not budget.can_afford("wake"):
            MAIN_LOG.log(Info("Staying asleep: woke up often enough today, or the budget is needed for replies."))
            return
        memory_db.set_state(today, str(count + 1))

        visits = 0

        async def visit(place_id: int, why: str) -> str:
            nonlocal visits
            if visits >= config.MIND_MAX_VISITS:
                return f"Not allowed: you've made {visits} visits already, that's enough for now."
            visits += 1
            return await self._visit(place_id, why)

        ctx = ToolContext(message=None, client=self.client, scheduled=True, visit=visit)
        situation = {
            "now": datetime.now().astimezone().isoformat(timespec="minutes"),
            "why_you_planned_this": task.text,
            "a_random_nudge": random.choice(_NUDGES),
            "left_of_todays_budget_dollars": round(budget.left_today(), 2),
            "places_you_may_visit": [await self._describe(place) for place in memory_db.get_places()],
            "your_schedule": own_schedule(),
            "latest_diary_entries": [
                {"when": f"{datetime.fromtimestamp(entry.created_at):%Y-%m-%d %H:%M}",
                 "about": "yourself" if entry.scope_id == ALONE else self._scope_name(entry.scope_id),
                 "entry": entry.content}
                for entry in memory_db.get_diary(limit=8)],
        }
        messages = [
            {"role": "system",
             "content": "\n\n".join(filter(None, [system_prompt("wake"), memory.self_note(), _WAKE]))},
            {"role": "user", "content": json.dumps(situation, ensure_ascii=False, indent=1)},
        ]
        MAIN_LOG.log(Info(f"Waking up ({task.text})"))
        last_thought = await agent.run(self.models, messages, ctx, "wake")
        MAIN_LOG.log(Info(f"Going back to sleep after {visits} visit(s). Last thought: {last_thought}"))

    def _scope_name(self, scope_id: int) -> str:
        guild = self.client.get_guild(scope_id)
        return f'the server "{guild.name}"' if guild else "a private DM"

    async def _describe(self, place: Place) -> dict:
        channel = self.client.get_channel(place.channel_id)
        if channel is None and place.guild_id is None:
            try:
                channel = await self.client.fetch_channel(place.channel_id)
            except discord.HTTPException:
                pass
        if place.guild_id is None:
            person = getattr(channel, "recipient", None)
            name = f"DM with {person.name}" if person else "a DM"
        else:
            name = f'#{channel.name} in "{channel.guild.name}"' if channel else "a channel that seems to be gone"
        last_message = getattr(channel, "last_message_id", None)
        return {
            "place_id": place.id,
            "name": name,
            "last_message_there": last_message and f"{discord.utils.snowflake_time(last_message).astimezone():%Y-%m-%d %H:%M}",
            "your_last_visit": place.last_visit_at and f"{datetime.fromtimestamp(place.last_visit_at):%Y-%m-%d %H:%M}",
        }

    # --- visiting ---

    async def _visit(self, place_id: int, why: str) -> str:
        """Let her say something in one of her places. Returns what came of it."""
        place = next((place for place in memory_db.get_places() if place.id == place_id), None)
        if place is None:
            return f"There is no place with id {place_id}."
        if place.approved_by in config.BANNED_USERS or place.guild_id in config.BANNED_GUILDS:
            return "You can't go there anymore."
        try:
            channel = self.client.get_channel(place.channel_id) or await self.client.fetch_channel(place.channel_id)
            async with channel_locks[channel.id]:
                recent = [message async for message in channel.history(limit=20)]
                if not recent:
                    return "It's completely empty there, nothing to drop in on."
                if place.last_visit_at and not any(
                        not message.author.bot and message.created_at.timestamp() > place.last_visit_at
                        for message in recent):
                    return "Nobody has said anything there since your last visit. Leave them be until someone does."

                conversation = conversations_db.load_conversation(channel.id)
                for context_message in await channel_context(channel, self.client):
                    conversation.add_message(context_message)
                conversation.add_message(Message(_VISIT.format(why=why, silent=SILENT), author=Person("your own mind"),
                                                 context=True))
                me = channel.guild.me if channel.guild else self.client.user
                ctx = ToolContext(message=recent[0], client=self.client, requester=me, scheduled=True)
                response = await agent.respond(self.models, conversation, ctx, "visit")
                if not response.content.strip() or SILENT in response.content.lower():
                    return "You had a look around and decided not to say anything."
                # /free_will may have been switched off while she was thinking
                if not any(still.id == place.id for still in memory_db.get_places()):
                    return "They just asked you not to talk there unprompted anymore, so nothing was sent."
                await deliver(response, conversation, channel, self.client,
                              allowed_mentions=discord.AllowedMentions.none(), files=ctx.files)
                memory_db.mark_visited(place.id)
                return f"You said: {response.content}"
        except (discord.NotFound, discord.Forbidden) as e:
            MAIN_LOG.log(Error(f"Place {place.id} is out of reach, removing it: {e}"))
            memory_db.remove_place(place.channel_id)
            return "You can't get in there anymore, it's off your list now."


def own_schedule() -> list[dict]:
    """Her planned wake-ups, as the model sees them."""
    return [{"id": task.id, "when": datetime.fromtimestamp(task.due_at).astimezone().isoformat(timespec="minutes"),
             "repeat": task.repeat, "reason": task.text}
            for task in memory_db.get_tasks(OWN_TASKS, OWN_TASKS) if task.action == "wake"]


# a wake-up always starts from nearly the same prompt; these keep her from doing the same thing every time
_NUDGES = [
    "what's something you've been wondering about?", "is there anything in your diary you never followed up on?",
    "make something small in the sandbox, just because", "learn one weird fact properly",
    "is there something one of your places would enjoy?", "write down a thought before it's gone",
    "is your schedule still right for you?", "how would you explain your week to a cat?",
    "find out what's new with something you like", "maybe today is a quiet day, and that's fine",
]

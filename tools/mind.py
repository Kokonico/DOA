"""DOA's diary, and the tools she only has when she wakes up by herself (see mind.py)."""

from datetime import datetime
from typing import Literal

import config
import mind
import scheduler
from databases import ALONE, OWN_TASKS, memory_db
from privacy import people_mentioned
from tools import ToolContext, tool


@tool(where="both")
async def write_diary(entry: str, ctx: ToolContext) -> str:
    """Write something in your diary: a thought, something funny, how your day is going. It's yours, write in it when
    you feel like it. Anyone can ask you about it, so leave out what people told you in confidence.

    Args:
        entry: What to write, in your own voice (at most 2000 characters).
    """
    entry = entry.strip()
    if not 1 <= len(entry) <= 2000:
        raise ValueError("entry must be 1-2000 characters")
    users = ctx.guild.members if ctx.guild else ctx.client.users
    memory_db.add_diary_entry(ctx.scope_id, entry, people_mentioned(entry, users))
    return "Written."


@tool(where="both")
async def read_diary(ctx: ToolContext) -> list[dict] | str:
    """Read the latest entries of your diary."""
    scopes = None if ctx.alone else [ctx.scope_id, ALONE]  # what she wrote about other places stays out of this one
    return [{"when": f"{datetime.fromtimestamp(entry.created_at):%Y-%m-%d %H:%M}", "entry": entry.content}
            for entry in memory_db.get_diary(scopes, limit=10)] or "Your diary is still empty."


@tool(where="alone")
async def visit(place_id: int, why: str, ctx: ToolContext) -> str:
    """Drop by one of your places to say something. You'll see what's going on there first and can still decide to
    keep quiet.

    Args:
        place_id: The place_id from the list of places you may visit.
        why: What you want to say or do there, and why (at most 500 characters).
    """
    return await ctx.visit(place_id, why[:500])


@tool(where="alone")
async def plan_wakeup(reason: str, ctx: ToolContext, delay_minutes: float | None = None, at: str | None = None,
                      repeat: Literal["never", "daily", "weekly"] = "never") -> dict:
    """Plan another time to wake up by yourself. Give either delay_minutes or at.

    Args:
        reason: A note to your future self about why, e.g. "see how alex's exam went" or "free time".
        delay_minutes: How many minutes from now.
        at: ISO date and time, in your local time.
        repeat: How often to repeat it.
    """
    if repeat not in ("never", "daily", "weekly"):
        raise ValueError("repeat must be never, daily or weekly")
    if len(mind.own_schedule()) >= config.MIND_MAX_WAKEUPS_PLANNED:
        return {"not_planned": "your schedule is full, cancel something first", "your_schedule": mind.own_schedule()}
    due = scheduler.parse_when(delay_minutes, at, None)
    if due < datetime.now().timestamp() + config.MIND_MIN_MINUTES_AHEAD * 60:
        raise ValueError(f"that's too soon, sleep for at least {config.MIND_MIN_MINUTES_AHEAD} minutes")
    memory_db.add_task(OWN_TASKS, OWN_TASKS, "wake", reason.strip()[:300] or "free time", due, repeat, None)
    return {"your_schedule": mind.own_schedule()}


@tool(where="alone")
async def cancel_wakeup(wakeup_id: int, ctx: ToolContext) -> dict:
    """Take one of your planned wake-ups off your schedule.

    Args:
        wakeup_id: Its id.
    """
    planned = [wakeup["id"] for wakeup in mind.own_schedule()]
    if wakeup_id not in planned:
        return {"not_cancelled": "there is no such wake-up", "your_schedule": mind.own_schedule()}
    if len(planned) == 1:
        return {"not_cancelled": "it's your last one, and you'd never wake up again. Plan another one first."}
    memory_db.delete_task(wakeup_id)
    return {"your_schedule": mind.own_schedule()}

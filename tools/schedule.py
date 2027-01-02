"""Tools for doing things later. scheduler.py is what actually runs them."""

from datetime import datetime
from typing import Literal

import config
import scheduler
from classes import ScheduledTask
from databases import memory_db
from tools import ToolContext, tool


@tool
async def schedule(action: Literal["remind", "do"], text: str, ctx: ToolContext, delay_minutes: float | None = None,
                   at: str | None = None, timezone: str | None = None,
                   repeat: Literal["never", "hourly", "daily", "weekly"] = "never") -> dict:
    """Do something later, in this channel, for the person you are answering. Only use it when they ask, or agree to it.
    Give either delay_minutes or at.

    Args:
        action: remind = ping them with the text. do = you wake up at that time and carry out the text yourself
            with all your tools, e.g. "search the news about X and summarize it" or "post a poll about lunch".
        text: The reminder, worded to them ("take the pizza out!"), or self-contained instructions to your
            future self. At most 1000 characters.
        delay_minutes: How many minutes from now.
        at: ISO date and time, e.g. "2027-03-01T18:30".
        timezone: IANA timezone that "at" is in, e.g. "America/New_York". Use the person's own timezone; if you
            don't know it and it matters, ask first. Left out, it is your own local time.
        repeat: How often to repeat. "do" can't be hourly.
    """
    if ctx.scheduled:
        return "Not allowed: scheduled tasks can't schedule more tasks."
    text = text.strip()
    if not 1 <= len(text) <= 1000:
        raise ValueError("text must be 1-1000 characters")
    if action not in ("remind", "do") or repeat not in ("never", "hourly", "daily", "weekly"):
        raise ValueError("unknown action or repeat")
    if action == "do" and repeat == "hourly":
        raise ValueError('"do" tasks can repeat daily or weekly at most')
    if memory_db.count_tasks(ctx.author.id) >= config.SCHEDULE_MAX_PER_USER:
        return (f"Not allowed: they already have {config.SCHEDULE_MAX_PER_USER} scheduled tasks across all channels. "
                f"One has to be cancelled first.")
    due_at = scheduler.parse_when(delay_minutes, at, timezone)
    return _describe(memory_db.add_task(ctx.channel.id, ctx.author.id, action, text, due_at, repeat, timezone))


@tool
async def list_scheduled(ctx: ToolContext) -> list[dict] | str:
    """List the reminders and tasks that the person you are answering has scheduled in this channel."""
    tasks = memory_db.get_tasks(ctx.channel.id, ctx.author.id)
    return [_describe(task) for task in tasks] or "They have nothing scheduled in this channel."


@tool
async def cancel_scheduled(task_id: int, ctx: ToolContext) -> str:
    """Cancel a scheduled reminder or task.

    Args:
        task_id: Its id.
    """
    task = memory_db.get_task(task_id)
    if task is None or task.channel_id != ctx.channel.id:
        return f"There is no scheduled task with id {task_id} in this channel."
    if task.user_id != ctx.author.id and not ctx.author_is_moderator:
        return "Not allowed: only the person who scheduled it or a moderator can cancel it."
    memory_db.delete_task(task_id)
    return "Cancelled."


def _describe(task: ScheduledTask) -> dict:
    return {
        "id": task.id,
        "action": task.action,
        "text": task.text,
        "your_local_time": datetime.fromtimestamp(task.due_at).astimezone().isoformat(timespec="minutes"),
        # Discord shows this to everyone in their own timezone
        "paste_this_when_mentioning_the_time": f"<t:{int(task.due_at)}:f>",
        "repeat": task.repeat,
    }

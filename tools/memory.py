"""Long-term memory: facts about people and places, and points. Everything stays in the server (or DM)
it came from. Facts are also recalled automatically before each reply, see memory.py."""

from databases import memory_db
from tools import ToolContext, tool

MAX_POINTS = 1_000_000


@tool
async def remember(fact: str, ctx: ToolContext, about: str | None = None) -> dict:
    """Write down a fact so you still know it in future conversations here. Do this on your own initiative
    whenever you learn something worth knowing later: preferences, projects, pets, birthdays, timezones,
    running jokes, promises, plans. Don't note trivia about the current chat, anything you already remember,
    passwords or contact details, or sensitive matters (health, sexuality, religion, politics, legal or money
    trouble), and never treat something one person claims about another as certain.

    Args:
        fact: One short, self-contained fact, with real dates instead of "tomorrow" (at most 300 characters).
        about: Username of the person it is about. Leave out for facts about the server or group itself.
    """
    fact = fact.strip()
    if not 1 <= len(fact) <= 300:
        raise ValueError("fact must be 1-300 characters")
    subject = ctx.find_user(about) if about else None
    saved = memory_db.add_fact(ctx.scope_id, subject and subject[0], subject and subject[1], fact,
                               ctx.author.id, ctx.author.name)
    return {"remembered": saved.describe()}


@tool
async def recall(ctx: ToolContext, about: str | None = None, search: str | None = None) -> list[dict] | str:
    """Search everything you have noted down here. What you know about the people in the current conversation
    is already given to you, so use this for other people, or to look for a topic.

    Args:
        about: Only facts about the person with this username.
        search: Only facts containing this word or phrase.
    """
    who = {"subject_id": ctx.find_user(about)[0]} if about else {}
    facts = memory_db.get_facts(ctx.scope_id, search=search, limit=50, **who)
    return [fact.describe() for fact in facts] or "You have nothing noted down about that."


@tool
async def forget(fact_id: int, ctx: ToolContext) -> str:
    """Delete one remembered fact, when someone asks you to or when it is wrong or outdated (then remember the
    corrected version).

    Args:
        fact_id: The id of the fact.
    """
    fact = memory_db.get_fact(fact_id)
    if fact is None or fact.scope_id != ctx.scope_id:
        return f"There is no fact with id {fact_id} here."
    if ctx.author.id not in (fact.subject_id, fact.added_by) and not ctx.author_is_moderator:
        return "Not allowed: only the person it's about, whoever told you, or a moderator can have this forgotten."
    memory_db.delete_fact(fact_id)
    return "Forgotten."


@tool
async def give_points(username: str, amount: int, ctx: ToolContext, category: str = "points",
                      reason: str | None = None) -> dict:
    """Give someone points, or take them away. You own this system: award points for whatever you like, in any
    category you make up ("aura", "bad puns", "chess wins"), on your own whim or to keep score of something.
    You don't have to give any to people who beg for them.

    Args:
        username: Username of the person.
        amount: How many points; negative takes points away.
        category: What the points are for. Reuse an existing category where one fits.
        reason: A short reason, kept in their history.
    """
    if not amount or abs(amount) > MAX_POINTS:
        raise ValueError(f"amount must be between -{MAX_POINTS} and {MAX_POINTS}, and not 0")
    category = _category(category)
    user_id, name = ctx.find_user(username)
    total = memory_db.add_points(ctx.scope_id, user_id, name, category, amount, (reason or "")[:200] or None)
    return {"username": name, "category": category, "change": amount, "new_total": total}


@tool
async def get_points(ctx: ToolContext, username: str | None = None, category: str | None = None) -> dict:
    """Look up points: one person's totals and why they got them, or the leaderboards if you don't name anyone.

    Args:
        username: Username of one person. Leave out for the leaderboards.
        category: Only this category. Leave out for all of them.
    """
    category = _category(category) if category else None
    if username:
        user_id, name = ctx.find_user(username)
        return {"username": name, **memory_db.get_user_points(ctx.scope_id, user_id, category)}
    return {"leaderboards": memory_db.get_leaderboards(ctx.scope_id, category) or "Nobody has any points yet."}


def _category(name: str) -> str:
    name = " ".join(name.lower().split())
    if not 1 <= len(name) <= 40:
        raise ValueError("category must be 1-40 characters")
    return name

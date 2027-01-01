"""DOA's built-in tools. Use these as examples; see tools/__init__.py for how @tool works."""

import random
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from exa_py import Exa

import config
from constants import EXA_API_KEY
from databases import conversations_db, users_db
from tools import ToolContext, tool


@tool
def get_current_time(timezone: str = "UTC") -> str:
    """Get the current date and time in a specific timezone.

    Args:
        timezone: IANA timezone name, e.g. "America/Los_Angeles" or "Europe/Berlin".
    """
    return datetime.now(ZoneInfo(timezone)).strftime("%A, %B %d, %Y at %I:%M:%S %p %Z")


@tool
def roll_dice(sides: int = 6, count: int = 1) -> dict:
    """Roll dice with a real random number generator. Use this instead of making up rolls. For more precise randomness, use the `rng` tool.

    Args:
        sides: Number of sides on each die (2 to 1000).
        count: How many dice to roll (1 to 100).
    """
    if not (2 <= sides <= 1000 and 1 <= count <= 100):
        raise ValueError("sides must be 2-1000 and count must be 1-100")
    rolls = [random.randint(1, sides) for _ in range(count)]
    return {"rolls": rolls, "total": sum(rolls)}

@tool
def rng(lower_bound: float = 0.0, upper_bound: float = 1.0) -> dict:
    """Roll a random floating-point number within lower_bound and upper_bound, inclusive. Use this instead of making up numbers. For more dice-roll-like randomness, use the `roll_dice` tool.

    Args:
        lower_bound: The lower bound of the range (inclusive).
        upper_bound: The upper bound of the range (inclusive).
    """
    if lower_bound > upper_bound:
        raise ValueError("lower_bound must be less than or equal to upper_bound")
    value = random.uniform(lower_bound, upper_bound)
    return {"value": value, "lower_bound": lower_bound, "upper_bound": upper_bound}


@tool
async def get_server_info(ctx: ToolContext) -> dict | str:
    """Get information about the Discord server and channel this conversation is happening in."""
    if ctx.guild is None:
        return "This conversation is a direct message, there is no server."
    return {
        "server_name": ctx.guild.name,
        "member_count": ctx.guild.member_count,
        "server_created": ctx.guild.created_at,
        "channel_name": ctx.channel.name,
        "channel_topic": getattr(ctx.channel, "topic", None),
    }


@tool
async def look_up_user(username: str, ctx: ToolContext) -> dict | str:
    """Look up what you know about a Discord user you have talked to before: their nickname,
    when they last talked to you, how many messages they've sent you, and your notes about them.

    Args:
        username: The user's Discord username (the part before \\/\\ in messages), without the @.
    """
    user_id = users_db.get_user_by_name(username.lstrip("@"))
    profile = users_db.get_user_profile(user_id) if user_id else None
    if profile is None:
        return f"You have no record of a user named '{username}'."
    return {
        "username": profile.name,
        "nickname": profile.nick,
        "last_seen": datetime.fromtimestamp(profile.last_seen_at) if profile.last_seen_at else None,
        "messages_sent_to_you": len(conversations_db.get_all_message_history_for_user(user_id)),
        "your_notes": profile.notes,
    }


@tool
async def react_to_message(emojis: str, ctx: ToolContext) -> str:
    """Add emoji reactions to the message you are replying to, one after another in order. Use sparingly, when a reaction fits.

    Args:
        emojis: One or more emojis written back to back, e.g. "👍" or "🔥💯😂". Custom server emojis
            look like <:name:id>. Bare digits and letters become keycap / letter emojis, so "1234" reacts
            1️⃣ 2️⃣ 3️⃣ 4️⃣. Each emoji can only be used once per message (max 20 reactions).
    """
    reactions = _split_emojis(emojis)
    if not reactions:
        return "No emojis given, nothing reacted."
    done, failed = [], []
    for emoji in reactions[:_MAX_REACTIONS]:
        try:
            await ctx.message.add_reaction(emoji)
            done.append(emoji)
        except Exception as e:  # keep going, one bad emoji shouldn't stop the rest
            failed.append(f"{emoji} ({e})")
    result = f"Reacted with {' '.join(done)}." if done else "No reactions were added."
    if failed:
        result += f" Failed: {', '.join(failed)}."
    if len(reactions) > _MAX_REACTIONS:
        result += f" Skipped {len(reactions) - _MAX_REACTIONS} past Discord's {_MAX_REACTIONS}-reaction limit."
    return result


_MAX_REACTIONS = 20  # Discord's per-message limit on distinct reactions
_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+>")
_ZWJ = "\u200d"


def _is_modifier(char: str) -> bool:
    """Code points that attach to the emoji before them (variation selectors, skin tones, keycap, tags)."""
    code = ord(char)
    return (code in (0xFE0E, 0xFE0F, 0x20E3) or 0x1F3FB <= code <= 0x1F3FF
            or 0xE0020 <= code <= 0xE007F)


def _is_regional_indicator(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _split_emojis(text: str) -> list[str]:
    """Split a run of emojis into single reactions, keeping multi-codepoint emojis (flags, ZWJ
    sequences, skin tones, keycaps) and custom <:name:id> emojis whole."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char.isspace() or char == ",":
            i += 1
            continue
        if custom := _CUSTOM_EMOJI.match(text, i):
            out.append(custom.group())
            i = custom.end()
            continue

        end = i + 1
        if _is_regional_indicator(char) and end < len(text) and _is_regional_indicator(text[end]):
            end += 1  # flag
        while end < len(text):
            if _is_modifier(text[end]):
                end += 1
            elif text[end] == _ZWJ and end + 1 < len(text):
                end += 2  # joiner plus the emoji it joins on
            else:
                break
        cluster = text[i:end]
        i = end

        if cluster in "0123456789#*":
            cluster += "\ufe0f\u20e3"  # keycap
        elif cluster.isascii() and cluster.isalpha():
            cluster = chr(0x1F1E6 + ord(cluster.lower()) - ord("a"))  # regional indicator letter
        out.append(cluster)
    return out


# --- web search (Exa) ----------------------------------------------------------

_exa_client: Exa | None = None


def _exa() -> Exa:
    """The Exa client, created on first use so a missing key only breaks the search tools."""
    global _exa_client
    if _exa_client is None:
        if not EXA_API_KEY:
            raise RuntimeError("web search is not configured (DOA_EXA_API_KEY is not set)")
        _exa_client = Exa(api_key=EXA_API_KEY, base_url=config.EXA_SOURCE_URL.rstrip("/"))
        # Exa itself reads x-api-key; proxies in front of it usually want a bearer token
        _exa_client.headers["Authorization"] = f"Bearer {EXA_API_KEY}"
    return _exa_client


def _clamp_results(num_results: int) -> int:
    return max(1, min(num_results, config.EXA_MAX_RESULTS))


def _page(result, text_limit: int | None = None) -> dict:
    """One Exa result, reduced to the fields worth showing the model."""
    page = {
        "title": result.title,
        "url": result.url,
        "published": result.published_date,
        "author": result.author,
        "highlights": getattr(result, "highlights", None),
        "summary": getattr(result, "summary", None),
        "text": (getattr(result, "text", None) or "")[:text_limit] if text_limit else None,
    }
    return {key: value for key, value in page.items() if value}


@tool
def web_search(query: str, num_results: int = config.EXA_DEFAULT_RESULTS) -> list[dict] | str:
    """Search the web. Returns matching pages with their title, URL and the most relevant excerpts.
    Use this for current events or facts you don't know; use read_webpages if you need a full page.

    Args:
        query: What to search for, phrased naturally.
        num_results: How many results to return.
    """
    response = _exa().search(query, num_results=_clamp_results(num_results), contents={"highlights": True})
    return [_page(result) for result in response.results] or "No results found."


@tool
def find_similar_pages(url: str, num_results: int = config.EXA_DEFAULT_RESULTS) -> list[dict] | str:
    """Find web pages similar to a given page (related articles, alternatives, more of the same).

    Args:
        url: The full URL of the page to find similar pages for.
        num_results: How many results to return.
    """
    response = _exa().find_similar(url, num_results=_clamp_results(num_results), contents={"highlights": True},
                                   exclude_source_domain=True)
    return [_page(result) for result in response.results] or "No similar pages found."


@tool
def read_webpages(urls: list[str]) -> list[dict] | str:
    """Read the text content of one or more web pages, e.g. a link someone posted or a search result.

    Args:
        urls: Full URLs of the pages to read (at most 5).
    """
    response = _exa().get_contents(urls[:5], text={"max_characters": config.EXA_PAGE_MAX_CHARS})
    return [_page(result, config.EXA_PAGE_MAX_CHARS) for result in response.results] or "Could not read those pages."


@tool
def web_answer(question: str) -> dict:
    """Ask a question and get a direct answer researched from the web, with the sources it came from.
    Good for quick factual questions; use web_search when you want to look through results yourself.

    Args:
        question: The question to answer.
    """
    response = _exa().answer(question)
    return {"answer": response.answer, "sources": [_page(citation) for citation in response.citations]}

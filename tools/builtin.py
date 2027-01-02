"""DOA's built-in tools. Use these as examples; see tools/__init__.py for how @tool works."""

import base64
import random
import re
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import discord
from exa_py import Exa

import budget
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


# --- fun stuff -----------------------------------------------------------------

_EIGHT_BALL_ANSWERS = {
    "yes": ["It is certain.", "It is decidedly so.", "Without a doubt.", "Yes definitely.", "You may rely on it.",
            "As I see it, yes.", "Most likely.", "Outlook good.", "Yes.", "Signs point to yes."],
    "unclear": ["Reply hazy, try again.", "Ask again later.", "Better not tell you now.", "Cannot predict now.",
                "Concentrate and ask again."],
    "no": ["Don't count on it.", "My reply is no.", "My sources say no.", "Outlook not so good.", "Very doubtful."],
}


@tool
def magic_8_ball() -> dict:
    """Shake a real magic 8 ball. Use it when someone asks for the 8 ball or wants fate to settle a silly yes/no question."""
    # pick from all 20 answers, so the odds match the real toy (10 yes, 5 unclear, 5 no)
    leaning, answer = random.choice([(leaning, answer) for leaning, answers in _EIGHT_BALL_ANSWERS.items()
                                     for answer in answers])
    return {"answer": answer, "leaning": leaning}


@tool
def pick_random(options: list[str], count: int = 1) -> list[str]:
    """Fairly pick from a list of options, in random order. Use this instead of choosing yourself when
    someone wants a random choice. Set count to the number of options to shuffle the whole list.

    Args:
        options: The things to pick from.
        count: How many to pick, without repeats.
    """
    if not 1 <= count <= len(options):
        raise ValueError(f"count must be between 1 and the number of options ({len(options)})")
    return random.sample(options, count)


_TAROT_MAJOR = ["The Fool", "The Magician", "The High Priestess", "The Empress", "The Emperor", "The Hierophant",
                "The Lovers", "The Chariot", "Strength", "The Hermit", "Wheel of Fortune", "Justice",
                "The Hanged Man", "Death", "Temperance", "The Devil", "The Tower", "The Star", "The Moon",
                "The Sun", "Judgement", "The World"]
_TAROT_RANKS = ["Ace", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Page", "Knight",
                "Queen", "King"]
_TAROT_DECK = _TAROT_MAJOR + [f"{rank} of {suit}" for suit in ("Wands", "Cups", "Swords", "Pentacles")
                              for rank in _TAROT_RANKS]


@tool
def draw_tarot_cards(count: int = 3) -> list[dict]:
    """Draw tarot cards from a shuffled 78-card deck, for a lighthearted reading that you interpret yourself.

    Args:
        count: How many cards to draw (1 to 10). 3 is the classic past/present/future spread.
    """
    if not 1 <= count <= 10:
        raise ValueError("count must be 1-10")
    return [{"card": card, "reversed": random.random() < 0.5} for card in random.sample(_TAROT_DECK, count)]


_LOWERCASE = "abcdefghijklmnopqrstuvwxyz"
_SMALL_CAPS = str.maketrans(_LOWERCASE, "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ")
_UPSIDE_DOWN = str.maketrans(_LOWERCASE + "?!.,'()[]<>_&", "ɐqɔpǝɟƃɥᴉɾʞlɯuodbɹsʇnʌʍxʎz" + "¿¡˙',)(][><‾⅋")
_FULLWIDTH = str.maketrans({code: code + 0xFEE0 for code in range(0x21, 0x7F)} | {0x20: 0x3000})
_ZALGO_MARKS = [chr(code) for code in range(0x0300, 0x0315)]


@tool
def stylize_text(text: str, style: Literal["mocking", "vaporwave", "upside_down", "small_caps", "clap", "zalgo"]) -> str:
    """Restyle text letter by letter, more reliably than doing it by hand. Put the result in your reply unchanged.

    Args:
        text: The text to restyle (at most 500 characters).
        style: mocking = sPoNgEbOb CaSe, vaporwave = wide letters, clap = an emoji between words, zalgo = cursed glitchy text.
    """
    if len(text) > 500:
        raise ValueError("text must be at most 500 characters")
    if style == "mocking":
        upper, out = False, []
        for char in text:
            out.append(char.upper() if upper else char.lower())
            if char.isalpha():
                upper = not upper
        return "".join(out)
    if style == "vaporwave":
        return text.translate(_FULLWIDTH)
    if style == "upside_down":
        return text.lower().translate(_UPSIDE_DOWN)[::-1]
    if style == "small_caps":
        return text.lower().translate(_SMALL_CAPS)
    if style == "clap":
        return " 👏 ".join(text.split())
    if style == "zalgo":
        return "".join(char + "".join(random.choices(_ZALGO_MARKS, k=2)) if char.isalnum() else char for char in text)
    raise ValueError(f"unknown style '{style}'")


_MORSE = dict(zip(
    "abcdefghijklmnopqrstuvwxyz0123456789.,?!/@-",
    (".- -... -.-. -.. . ..-. --. .... .. .--- -.- .-.. -- -. --- .--. --.- .-. ... - ..- ...- .-- -..- -.-- --.. "
     "----- .---- ..--- ...-- ....- ..... -.... --... ---.. ----. .-.-.- --..-- ..--.. -.-.-- -..-. .--.-. -....-").split()))
_FROM_MORSE = {code: char for char, code in _MORSE.items()}


def _shift_letters(text: str, shift: int) -> str:
    return "".join(
        chr((ord(char) - base + shift) % 26 + base)
        if char.isascii() and char.isalpha() and (base := ord("a" if char.islower() else "A")) else char
        for char in text)


@tool
def secret_code(text: str, code: Literal["morse", "binary", "base64", "caesar"],
                direction: Literal["encode", "decode"], shift: int = 13) -> str:
    """Encode or decode a secret message exactly. Use this instead of working codes out by hand.

    Args:
        text: The message. Morse uses . and -, with spaces between letters and / between words.
        code: Which code to use.
        direction: Whether to encode or decode the text.
        shift: Caesar cipher only: how many letters to shift by. 13 is ROT13.
    """
    encoding = direction == "encode"
    if code == "caesar":
        return _shift_letters(text, shift if encoding else -shift)
    if code == "base64":
        if encoding:
            return base64.b64encode(text.encode()).decode()
        return base64.b64decode("".join(text.split()), validate=True).decode()
    if code == "binary":
        if encoding:
            return " ".join(f"{byte:08b}" for byte in text.encode())
        bits = "".join(text.split())
        if not bits or len(bits) % 8 or set(bits) - {"0", "1"}:
            raise ValueError("binary must be 0s and 1s in groups of 8")
        return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)).decode()
    if code == "morse":  # characters without a code become "?" when decoding and are kept as they are when encoding
        if encoding:
            return " / ".join(" ".join(_MORSE.get(char, char) for char in word) for word in text.lower().split())
        return " ".join("".join(_FROM_MORSE.get(letter, "?") for letter in word.split()) for word in text.split("/"))
    raise ValueError(f"unknown code '{code}'")


@tool
async def create_poll(question: str, answers: list[str], ctx: ToolContext, hours: int = 24,
                      multiple_choice: bool = False) -> str:
    """Post a real Discord poll in this channel. Only use it when someone asks for a poll or vote.

    Args:
        question: The poll question (at most 300 characters).
        answers: 2 to 10 answers to vote on (at most 55 characters each).
        hours: How long the poll stays open, 1 to 768 hours.
        multiple_choice: Whether people can vote for more than one answer.
    """
    if not 1 <= len(question) <= 300:
        raise ValueError("question must be 1-300 characters")
    if not 2 <= len(answers) <= 10 or not all(1 <= len(answer) <= 55 for answer in answers):
        raise ValueError("there must be 2-10 answers of 1-55 characters each")
    if not 1 <= hours <= 768:
        raise ValueError("hours must be 1-768")
    poll = discord.Poll(question=question, duration=timedelta(hours=hours), multiple=multiple_choice)
    for answer in answers:
        poll.add_answer(text=answer)
    await ctx.channel.send(poll=poll)
    return "The poll is posted in the channel. Don't repeat its question and answers in your reply."


@tool
async def list_server_emojis(ctx: ToolContext) -> list[str] | str:
    """List this server's custom emojis. Each comes in the exact form to paste into a reply or give to react_to_message."""
    if ctx.guild is None:
        return "This conversation is a direct message, there are no server emojis."
    return [str(emoji) for emoji in ctx.guild.emojis if emoji.is_usable()] or "This server has no custom emojis you can use."


@tool
async def pick_random_member(ctx: ToolContext, count: int = 1) -> list[dict] | str:
    """Pick random people (never bots) who can see this channel, e.g. for "who's most likely to..." or choosing
    a winner. Refer to them by nickname; only ping them if someone asked you to.

    Args:
        count: How many different people to pick (1 to 10).
    """
    if ctx.guild is None:
        return "This conversation is a direct message, there is nobody else to pick."
    if not 1 <= count <= 10:
        raise ValueError("count must be 1-10")
    # a thread's own member list is only the people who joined it, so use its parent channel
    channel = getattr(ctx.channel, "parent", None) or ctx.channel
    people = [member for member in ctx.guild.members if not member.bot and member.id not in config.BANNED_USERS
              and channel.permissions_for(member).view_channel]
    return [{"username": member.name, "nickname": member.display_name}
            for member in random.sample(people, min(count, len(people)))] or "Found nobody to pick."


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


def _paid(response):
    """Note down what an Exa request cost, and pass its response on."""
    cost = getattr(response, "cost_dollars", None)
    budget.ledger.record("web search", getattr(cost, "total", None))
    return response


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
    response = _paid(_exa().search(query, num_results=_clamp_results(num_results), contents={"highlights": True}))
    return [_page(result) for result in response.results] or "No results found."


@tool
def find_similar_pages(url: str, num_results: int = config.EXA_DEFAULT_RESULTS) -> list[dict] | str:
    """Find web pages similar to a given page (related articles, alternatives, more of the same).

    Args:
        url: The full URL of the page to find similar pages for.
        num_results: How many results to return.
    """
    response = _paid(_exa().find_similar(url, num_results=_clamp_results(num_results),
                                         contents={"highlights": True}, exclude_source_domain=True))
    return [_page(result) for result in response.results] or "No similar pages found."


@tool
def read_webpages(urls: list[str]) -> list[dict] | str:
    """Read the text content of one or more web pages, e.g. a link someone posted or a search result.

    Args:
        urls: Full URLs of the pages to read (at most 5).
    """
    response = _paid(_exa().get_contents(urls[:5], text={"max_characters": config.EXA_PAGE_MAX_CHARS}))
    return [_page(result, config.EXA_PAGE_MAX_CHARS) for result in response.results] or "Could not read those pages."


@tool
def web_answer(question: str) -> dict:
    """Ask a question and get a direct answer researched from the web, with the sources it came from.
    Good for quick factual questions; use web_search when you want to look through results yourself.

    Args:
        question: The question to answer.
    """
    response = _paid(_exa().answer(question))
    return {"answer": response.answer, "sources": [_page(citation) for citation in response.citations]}

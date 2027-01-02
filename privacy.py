"""Warning people about what DOA remembers, and making her forget them."""

import re
from typing import Iterable

import discord

from constants import MAIN_LOG, Error, Info
from databases import conversations_db, memory_db, recall_db, users_db

DM_WARNING = (
    "hey, quick heads up since this is our first time DMing: **i remember what people tell me, and i might leak it "
    "outside of this DM.** i try not to, but i'm an AI and i'm not reliable at keeping secrets, so please don't tell me "
    "anything sensitive.\n"
    "- `/memories` shows what i've noted down about you\n"
    "- `/forget_me` wipes it (set `from_now_on` to True and i'll stop remembering you entirely)"
)


async def warn_first_dm(message: discord.Message) -> None:
    """The first time someone DMs DOA, tell them their DMs aren't a secret, before anything is remembered."""
    user = message.author
    if user.bot or memory_db.was_dm_warned(user.id):
        return
    memory_db.set_dm_warned(user.id, True)  # before sending, so two quick messages don't get two warnings
    try:
        await message.channel.send(DM_WARNING)
    except Exception as e:
        memory_db.set_dm_warned(user.id, False)
        MAIN_LOG.log(Error(f"Could not send the DM warning to {user}: {e}"))
        raise


async def forget(user: discord.User | discord.Member, from_now_on: bool) -> dict[str, int]:
    """Delete what DOA remembers about someone, everywhere. Returns how much of each there was.

    Points and scheduled tasks stay, and so do the conversations in servers (they are shared with everyone
    else there; /induce_dementia clears those).
    """
    if from_now_on:
        memory_db.set_opted_out(user.id, True)
    memory_db.mark_forgotten(user.id)  # first, so that indexing or dreams in progress can't bring anything back

    dm = user.dm_channel or await user.create_dm()  # (this doesn't message them)
    entries = [entry.id for entry in memory_db.get_diary(limit=-1) if
               entry.scope_id == dm.id or user.id in entry.people]
    memory_db.delete_diary_entries(entries)
    # usernames only from here on: they are unique, while anyone could nickname themselves "the" and wipe everything
    usernames = {user.name} | recall_db.known_names(user.id)
    if mentions_name(memory_db.get_state("self_note"), usernames):
        memory_db.set_state("self_note", "")
    conversations_db.delete_conversation(dm.id)
    users_db.clear_notes(user.id)  # the blurb from /get_profile

    facts = memory_db.delete_facts_about(user.id)
    for fact in memory_db.get_facts(dm.id):  # everything else noted down in their DMs came from them too
        memory_db.delete_fact(fact.id)
        facts += 1
    facts += sum(memory_db.delete_facts_mentioning(name) for name in usernames if len(name) > 2)
    counts = {"facts": facts, "messages": recall_db.delete_person(user.id), "diary entries": len(entries)}
    MAIN_LOG.log(Info(f"Forgot user {user.id}: {counts}"))
    return counts


def people_mentioned(text: str, users: Iterable[discord.abc.User]) -> list[int]:
    """IDs of the users whose username or current nickname is in the text."""
    lowered = text.lower()
    return [user.id for user in users
            if any(name and name.lower() in lowered and mentions_name(text, {name})
                   for name in (user.name, user.global_name, user.display_name))]


def mentions_name(text: str, names: set[str]) -> bool:
    """Whether any of the names (longer than two letters) is in the text as a whole word."""
    return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE)
               for name in names if len(name) > 2)

"""Slash commands."""

import asyncio
from collections import Counter

import discord
from discord import app_commands

import privacy
import recall
from constants import MAIN_LOG, Info, Warn
from databases import conversations_db, memory_db, recall_db, users_db
from discord_utils import split_message
from llm import Models


def register_commands(tree: app_commands.CommandTree, client: discord.Client, models: Models) -> None:
    @tree.command(
        name="induce_dementia",
        description="Make DOA forget the conversation history for this channel.",
    )
    async def induce_dementia(interaction: discord.Interaction):
        conversations_db.delete_conversation(interaction.channel_id)
        await interaction.response.send_message(
            "I've forgotten our conversation history. Let's start fresh!", ephemeral=True
        )

    @tree.command(
        name="nuke_bot_messages",
        description="Completely delete the bot's conversation history and messages for this channel.",
    )
    async def nuke_bot_messages(interaction: discord.Interaction):
        if isinstance(interaction.channel, discord.DMChannel):
            await interaction.response.send_message(
                "This command cannot be used in direct messages.", ephemeral=True
            )
            return
        if not interaction.channel.permissions_for(interaction.guild.me).manage_messages:
            await interaction.response.send_message(
                "I don't have permission to manage messages in this channel.", ephemeral=True
            )
            return
        conversations_db.delete_conversation(interaction.channel_id)
        deleted = await interaction.channel.purge(check=lambda msg: msg.author == client.user)
        # no confirmation message, just silently delete, it'll be obvious
        MAIN_LOG.log(Info(f"Nuked {len(deleted)} bot messages"))

    @tree.command(
        name="memories",
        description="See what DOA remembers about you here (only you can see the answer).",
    )
    async def memories(interaction: discord.Interaction):
        facts = memory_db.get_facts(interaction.guild_id or interaction.channel_id, subject_id=interaction.user.id)
        text = "\n".join(f"`#{fact.id}` {fact.content} (told by {fact.added_by_name})" for fact in facts)
        await interaction.response.defer(ephemeral=True)
        text = text or "I haven't noted down anything about you here."
        if indexed := recall_db.count_by(interaction.user.id):
            text += f"\n\nI can also search {indexed} of your messages (all servers and DMs)."
        if memory_db.is_opted_out(interaction.user.id):
            text += "\n\nYou asked me not to remember you. `/remember_me` undoes that."
        for part in split_message(text):
            await interaction.followup.send(part, ephemeral=True)

    @tree.command(
        name="forget_me",
        description="Make DOA forget what she remembers about you, everywhere: facts, messages, DMs, diary entries.",
    )
    @app_commands.describe(from_now_on="Also never remember anything about you again (default: no)")
    async def forget_me(interaction: discord.Interaction, from_now_on: bool = False):
        await interaction.response.defer(ephemeral=True)
        forgotten = await privacy.forget(interaction.user, from_now_on)
        text = "Done. I forgot " + ", ".join(f"{count} {what}" for what, count in forgotten.items()) + \
               " about or from you, and our DM history."
        if from_now_on:
            text += " From now on I won't remember anything about you (`/remember_me` undoes that)."
        else:
            text += " I'll remember new things though; use `from_now_on` if you don't want that."
        text += ("\n-# Your points and reminders are still there, and so is my recent chat history in server channels "
                 "(`/induce_dementia` clears that).")
        await interaction.followup.send(text, ephemeral=True)

    @tree.command(
        name="remember_me",
        description="Allow DOA to remember you again, after /forget_me from_now_on.",
    )
    async def remember_me(interaction: discord.Interaction):
        memory_db.set_opted_out(interaction.user.id, False)
        memory_db.mark_forgotten(interaction.user.id)  # what they wrote while opted out stays out
        await interaction.response.send_message("Okay, I'll remember you from now on :)", ephemeral=True)

    @tree.command(
        name="total_recall",
        description="Let DOA read and search every message in this server (or stop, and delete what she has).",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def total_recall(interaction: discord.Interaction, enabled: bool):
        if not interaction.permissions.manage_guild:  # the default above can be overridden in server settings
            await interaction.response.send_message("You need the Manage Server permission for that.", ephemeral=True)
            return
        if not enabled:
            recall_db.disable_guild(interaction.guild_id)
            await interaction.response.send_message(
                "Total recall is off, and I deleted every message I had indexed here.")
            return
        recall_db.enable_guild(interaction.guild_id)
        recall.start_catching_up(interaction.guild, client)
        # not ephemeral: everyone here should get to know
        await interaction.response.send_message(
            "**Total recall is on.** I'm now reading and remembering the messages in every channel I can see, old ones "
            "too, so you can ask me things like \"who said that thing about the raccoon?\". I only repeat messages "
            "to people who could read them anyway.\n"
            "Don't want to be part of it? `/forget_me from_now_on:True` deletes your messages from my memory and keeps them "
            "out. Messages you delete on Discord are deleted from my memory too."
        )

    @tree.command(
        name="free_will",
        description="Let DOA talk here on her own, whenever she feels like it (or stop her).",
    )
    async def free_will(interaction: discord.Interaction, enabled: bool):
        if interaction.guild and not interaction.permissions.manage_channels:
            await interaction.response.send_message(
                "You need the Manage Channels permission for that. In our DMs you can always use it!", ephemeral=True)
            return
        if enabled:
            memory_db.add_place(interaction.channel_id, interaction.guild_id, interaction.user.id)
            text = "Yay! I'll drop by here when I feel like it. `/free_will enabled:False` if I get annoying :P"
        else:
            memory_db.remove_place(interaction.channel_id)
            text = "Okay, I'll only talk here when someone talks to me."
        await interaction.response.send_message(text)

    @tree.command(
        name="get_profile",
        description="Get a user's profile, statistics & moderation history.",
    )
    @app_commands.describe(user="User to look up (optional)")
    async def get_profile(interaction: discord.Interaction, user: discord.User = None):
        await interaction.response.defer(thinking=True)

        target = user or interaction.user
        member = interaction.guild.get_member(target.id) if interaction.guild else None

        history = conversations_db.get_user_history(target.id)
        profile, messages = history.profile, history.messages
        flagged = [entry.moderation for entry in history.moderations if entry.moderation.flagged]

        category_counts = Counter(category for moderation in flagged for category in moderation.flagged_categories())
        breakdown = [
            f"{count}x({category.replace('_', ' ').title()})"
            for category, count in sorted(category_counts.items(), key=lambda item: (-item[1], item[0]))
        ]

        # (re)write DOA's notes when there are none, or the user has said something new since they were written
        latest_uuid = messages[-1].uuid if messages else None
        notes_are_stale = (
            profile is None
            or not (profile.notes or "").strip()
            or (latest_uuid and profile.last_message_uuid != latest_uuid)
        )
        if notes_are_stale and not memory_db.is_opted_out(target.id):
            recent = "\n".join(f"- {msg.content.replace(chr(10), ' ')[:180]}" for msg in messages[-8:])
            prompt = (
                "Write a concise, friendly profile blurb (2-4 sentences) for a Discord user based on activity stats. "
                "Avoid sensitive assumptions and keep tone neutral but personable.\n\n"
                f"Username: {target.name}\n"
                f"Display name: {target.display_name}\n"
                f"Total messages: {len(messages)}\n"
                f"Times flagged: {len(flagged)}\n"
                f"Moderation categories: {', '.join(breakdown) or 'None'}\n"
                "Recent messages:\n"
                f"{recent or '- No message history available.'}"
            )
            notes = ""
            try:
                notes = (await asyncio.to_thread(
                    models.basic_chat, "profile", prompt,
                    "You generate short user profile blurbs for a Discord bot command."
                )).strip()
            except Exception as e:
                MAIN_LOG.log(Warn(f"Failed to generate profile notes for user {target.id}: {e}"))

            users_db.upsert_user(
                user_id=target.id,
                user_name=target.name,
                nick=member.nick if member else None,
                notes=notes or (profile and profile.notes) or "No notes available yet for this user.",
                last_message_uuid=latest_uuid,
                last_seen_at=int(messages[-1].timestamp) if messages else None,
            )
            profile = users_db.get_user_profile(target.id)

        embed = discord.Embed(
            title=f"{(member or target).display_name}'s Profile",
            description="DOA's Notes:\n" + ((profile and profile.notes) or "No profile notes available yet."),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Total Messages", value=str(len(messages)), inline=True)
        embed.add_field(name="Times Flagged", value=str(len(flagged)), inline=True)
        embed.add_field(name="Moderation Breakdown", value=" ".join(breakdown) or "None", inline=False)
        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.followup.send(embed=embed)

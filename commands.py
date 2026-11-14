"""Slash commands."""

import asyncio
from collections import Counter

import discord
from discord import app_commands

from constants import MAIN_LOG, Info, Warn
from databases import conversations_db, users_db
from llm import ChatModel


def register_commands(tree: app_commands.CommandTree, client: discord.Client, model: ChatModel) -> None:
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
        if notes_are_stale:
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
                    model.basic_chat, prompt, "You generate short user profile blurbs for a Discord bot command."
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
            description="DOA's Notes:\n" + (profile.notes or "No profile notes available yet."),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Total Messages", value=str(len(messages)), inline=True)
        embed.add_field(name="Times Flagged", value=str(len(flagged)), inline=True)
        embed.add_field(name="Moderation Breakdown", value=" ".join(breakdown) or "None", inline=False)
        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.followup.send(embed=embed)

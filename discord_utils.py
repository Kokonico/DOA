"""The edge between Discord and our internal model: mentions, message conversion, message splitting."""

import re

import discord

import config
import media
from classes import Attachment, ImageAttachment, Message, Person, VideoAttachment, attachment_class_for
from constants import MAIN_LOG, Warn
from databases import users_db

ID_MENTION = re.compile(r"<@!?(\d+)>")  # what Discord uses: <@123456789>
NAME_MENTION = re.compile(r"<@([a-zA-Z0-9_.]+)>")  # what the model reads and writes: <@username>


async def mentions_to_names(content: str, client: discord.Client) -> str:
    """Incoming text: turn Discord's numeric mentions into the <@username> form the model uses."""
    for user_id in set(ID_MENTION.findall(content)):
        if int(user_id) == client.user.id:
            name = client.user.name
        else:
            name = users_db.get_user_by_id(int(user_id))
            if not name:
                try:
                    name = (await client.fetch_user(int(user_id))).name
                    users_db.upsert_user(int(user_id), name)
                except discord.NotFound:
                    MAIN_LOG.log(Warn(f"User with ID {user_id} not found for mention swap."))
                    continue
        content = re.sub(rf"<@!?{user_id}>", f"<@{name}>", content)
    return content.strip()


def mentions_to_ids(content: str, client: discord.Client, guild: discord.Guild | None) -> str:
    """Outgoing text: turn the model's <@username> mentions into real Discord pings."""
    for name in set(NAME_MENTION.findall(content)):
        if name.isdigit():
            continue  # already a real mention
        user_id = users_db.get_user_by_name(name)
        if not user_id:
            user = discord.utils.get(guild.members if guild else client.users, name=name)
            if not user:
                continue  # unknown name, leave the text alone
            user_id = user.id
            users_db.upsert_user(user_id, name)
        content = content.replace(f"<@{name}>", f"<@{user_id}>")
    return content.strip()


async def _attachment_from_gif(filename: str, data: bytes) -> Attachment | None:
    """A gif as the model should see it: an mp4 video if it's animated, a png image if it's really
    just a still picture. None if it couldn't be converted (the caller then keeps it as it is)."""
    converted = await media.convert_gif(data)
    if not converted:
        return None
    kind, new_data = converted
    if kind == "video":
        return VideoAttachment(filename=filename + ".mp4", data=new_data, mime="video/mp4")
    return ImageAttachment(filename=filename + ".png", data=new_data, mime="image/png")  # no url: sent as data


async def _attachment_from_upload(upload: discord.Attachment, download_data: bool) -> Attachment | None:
    """An uploaded file. Animated gifs become mp4 videos so the model can actually watch them."""
    try:
        data = await upload.read() if download_data else b""
    except Exception as e:
        MAIN_LOG.log(Warn(f"Failed to read attachment {upload.filename}: {e}"))
        return None
    if data and media.is_gif(upload.filename, upload.content_type):
        converted = await _attachment_from_gif(upload.filename, data)
        if converted:
            return converted
    cls = attachment_class_for(upload.content_type)
    return cls(filename=upload.filename, data=data, url=upload.url, mime=upload.content_type)


def embed_text(embed: discord.Embed) -> str:
    """The readable parts of an embed as one `[Embed (...)]` marker, or "" if it has no text."""
    parts = {
        "from": embed.provider.name,
        "author": embed.author.name,
        "title": embed.title,
        "url": embed.url,
        "description": embed.description,
        "fields": "; ".join(f"{field.name}: {field.value}" for field in embed.fields),
        "footer": embed.footer.text,
    }
    if not (embed.title or embed.description or embed.fields):
        return ""  # a bare image/gif/video link: the media says it all
    text = ", ".join(f"{key}: {value}" for key, value in parts.items() if value)
    if len(text) > config.EMBED_TEXT_MAX_CHARS:
        text = text[:config.EMBED_TEXT_MAX_CHARS] + "..."
    return f"[Embed ({text})]"


async def _attachment_from_embed(embed: discord.Embed, download_data: bool) -> Attachment | None:
    """The main picture/video/gif of an embed, if it has one.

    Anything we download ourselves comes through Discord's media proxy (`proxy_url`); plain images
    are passed to the model by URL like uploaded images are.
    """
    # videos and "gifv" (Tenor/Giphy, which are really mp4s). YouTube & co. have no proxied file, so
    # those fall through to their thumbnail picture.
    video_url = embed.video.proxy_url if embed.video else None
    if video_url:
        filename = media.filename_from_url(embed.video.url or video_url, "embed_video.mp4")
        if not download_data:
            return VideoAttachment(filename=filename, data=b"")
        downloaded = await media.download(video_url)
        if downloaded and downloaded[1].startswith("video/"):
            return VideoAttachment(filename=filename, data=downloaded[0], mime=downloaded[1])

    image = embed.image if embed.image and embed.image.url else embed.thumbnail
    if not image or not image.url:
        return None
    filename = media.filename_from_url(image.url, "embed_image")
    if download_data and media.is_gif(image.url) and image.proxy_url:
        downloaded = await media.download(image.proxy_url)
        converted = await _attachment_from_gif(filename, downloaded[0]) if downloaded else None
        if converted:
            return converted
    return ImageAttachment(filename=filename, data=b"", url=image.url)


async def convert_message(message: discord.Message, client: discord.Client, is_context: bool = False,
                          download_attachments: bool = True) -> Message:
    """Convert a discord.Message into our Message class.

    Embeds are folded in: their text is appended to the content as `[Embed (...)]` and their media
    becomes attachments. With download_attachments=False attachments keep their name and type
    (enough for the `[Attachment (...)]` marker the model sees) but their contents aren't fetched.
    """
    author = message.author
    member = message.guild.get_member(author.id) if message.guild else None
    embeds = message.embeds if config.FEATURE_FLAGS["embed_support"] else []

    content = await mentions_to_names(message.content, client)
    content = "\n".join([content, *filter(None, map(embed_text, embeds))]).strip()
    msg = Message(
        content=content,
        author=Person(name=author.name, nick=(member or author).display_name, user_id=str(author.id)),
        context=is_context,
    )
    msg.timestamp = message.created_at.timestamp()

    attachments = [await _attachment_from_upload(upload, download_attachments) for upload in message.attachments]
    attachments += [await _attachment_from_embed(embed, download_attachments) for embed in embeds]
    msg.attachments = [attachment for attachment in attachments if attachment]
    return msg


def split_message(content: str, max_length: int = 2000) -> list[str]:
    """Split text into chunks that fit Discord's message limit, joined visually with "..."."""
    if len(content) <= max_length:
        return [content]

    parts: list[str] = []
    first = True
    remaining = content

    while remaining:
        prefix = "" if first else "..."
        # if the rest fits with the prefix, it's the last chunk
        if len(remaining) <= max_length - len(prefix):
            parts.append(prefix + remaining)
            break

        # reserve space for prefix and trailing "..."
        suffix = "..."
        body_max = max_length - len(prefix) - len(suffix)
        # try to split at the last space within body_max
        cut = remaining.rfind(" ", 0, body_max + 1)
        if cut == -1:
            cut = body_max
        chunk_body = remaining[:cut].rstrip()
        parts.append(prefix + chunk_body + suffix)
        remaining = remaining[cut:].lstrip()
        first = False
    return parts

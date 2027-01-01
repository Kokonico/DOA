"""Message moderation: a local wordlist first, then the remote /v1/moderations endpoint."""

import requests

import config
from classes import MODERATION_CATEGORIES, AntonMessage, Conversation, ImageAttachment, TextAttachment
from constants import REMOTE_AUTH_API_KEY, REMOTE_LOG, Debug, Info, Warn, Error


def moderate(conversation: Conversation) -> None:
    """Moderate every user message in the conversation that hasn't been moderated yet (blocking)."""
    pending = [msg for msg in conversation.messages
               if not msg.moderation.moderated and not isinstance(msg, AntonMessage)]
    inputs: list[dict] = []  # flat list of things to check...
    owners = []  # ...and the message each one belongs to

    for msg in pending:
        msg.moderation.moderated = True  # prevents re-moderation next time

        banned = next((word for word in config.MODERATION_WORDLIST if word in msg.content.lower()), None)
        if banned:
            REMOTE_LOG.log(Warn(f"Message flagged by wordlist moderation. Flagged word: {banned}"))
            msg.moderation.flagged = True
            msg.moderation.banned_word = banned
            continue  # already flagged, no need to ask the API

        # the message text and each supported attachment are separate inputs
        parts = [{"type": "text", "text": msg.content}]
        for attachment in msg.attachments:
            if isinstance(attachment, TextAttachment):
                parts.append({"type": "text", "text": attachment.text()})
            elif isinstance(attachment, ImageAttachment):
                parts.append({"type": "image_url", "image_url": {"url": attachment.source}})
        inputs += parts
        owners += [msg] * len(parts)

    if not inputs:
        return

    REMOTE_LOG.log(Info(f"Sending {len(inputs)} items to Moderations API for moderation."))
    response = requests.post(
        config.REMOTE_SOURCE_URL + "/v1/moderations",
        headers={"Authorization": f"Bearer {REMOTE_AUTH_API_KEY}"},
        json={"input": inputs},
        timeout=config.REMOTE_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        REMOTE_LOG.log(Error(f"Error from Moderations API: {response.status_code} - {response.text}"))
        raise Exception(f"Moderations API error: {response.status_code}")

    results = response.json()["results"]
    REMOTE_LOG.log(Debug(f"Moderation results: {results}"))
    for msg, result in zip(owners, results):
        if not result["flagged"]:
            continue
        msg.moderation.flagged = True
        msg.moderation.categories |= {name for name, api_name, _ in MODERATION_CATEGORIES
                                      if result["categories"].get(api_name)}
        REMOTE_LOG.log(Warn(f"Message flagged by Moderations API: {msg.moderation.flagged_categories()}"))

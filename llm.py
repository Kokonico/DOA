"""The model backend: a small client for any OpenAI-compatible /v1/chat/completions API.

The remote proxy and a local Ollama server both speak this protocol, so one class covers both.
All methods here block; call them through `asyncio.to_thread` from async code.
"""

import base64

import requests

import config
from classes import (
    AntonMessage, AudioAttachment, Conversation, ImageAttachment, Message, PDFAttachment, TextAttachment,
    VideoAttachment,
)
from constants import OLLAMA_LOG, REMOTE_AUTH_API_KEY, REMOTE_LOG, Debug, Info, Warn, Error
from prompt import system_prompt


class BalanceTooLowError(Exception):
    """The backend refuses to generate even a very short reply with the balance that's left."""

    def __init__(self) -> None:
        super().__init__(config.LOW_BALANCE_MESSAGE)


class ChatModel:
    def __init__(self, name: str, base_url: str, api_key: str | None = None, log=REMOTE_LOG,
                 uptime_url: str | None = None) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.log = log
        self.uptime_url = uptime_url

    def complete(self, messages: list[dict], tools: list[dict] | None = None,
                 tool_choice: str | None = None) -> dict:
        """Send chat messages (OpenAI format) and return the assistant's message dict.

        The returned dict has "content" and, if the model wants to use tools, "tool_calls".
        If the balance can't cover the reply (HTTP 402), retries with an ever smaller token limit and
        raises BalanceTooLowError once that gets too small to be useful.
        """
        payload: dict = {"model": self.name, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = True  # let the model ask for several tools in one round
            if tool_choice:
                payload["tool_choice"] = tool_choice

        response = self._post(payload)
        if response.status_code == 402:
            response = self._retry_with_token_limit(payload)
        if response.status_code != 200:
            self.log.log(Error(f"Error from chat completions API: {response.status_code} - {response.text}"))
            raise Exception(f"Chat Completions API error: {response.status_code}")
        data = response.json()
        self.log.log(Debug(f"Chat completions response: {data}"))
        choice = data["choices"][0]
        reply = choice["message"]
        if ("max_tokens" in payload and choice.get("finish_reason") == "length"
                and not reply.get("content") and not reply.get("tool_calls")):
            # the whole limit went to reasoning, there is no answer to show
            self.log.log(Warn(f"Empty reply with max_tokens={payload['max_tokens']}, balance too low."))
            raise BalanceTooLowError()
        return reply

    def _post(self, payload: dict) -> requests.Response:
        # note: DON'T LOG THE PAYLOAD, IT'S HUGE!
        self.log.log(Info(f"Sending request to {self.base_url} ({self.name})"))
        return requests.post(
            self.base_url + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
            json=payload,
            timeout=config.REMOTE_TIMEOUT_SECONDS,
        )

    def _retry_with_token_limit(self, payload: dict) -> requests.Response:
        """After a 402: halve `max_tokens` (set on `payload`) until the backend stops answering 402."""
        if not self.health_check():
            self.log.log(Error("Got a 402 and the backend is down or out of credits, not retrying."))
            raise BalanceTooLowError()
        limit = config.LOW_BALANCE_START_TOKENS
        while limit >= config.LOW_BALANCE_MIN_TOKENS:
            self.log.log(Warn(f"Balance can't cover the request (402), retrying with max_tokens={limit}."))
            payload["max_tokens"] = limit
            # inform the model of it's limited budget, so it can try to give a shorter answer (or no answer at all)
            payload["messages"].append({"role": "system", "content": f"Your budget is running low! token limit for this reply is {limit} tokens. Answer the previous message."})
            response = self._post(payload)
            if response.status_code != 402:
                return response
            self.log.log(Warn(f"Still 402 with max_tokens={limit}: {response.text}"))
            limit //= 2
        self.log.log(Error("Token limit got too low, giving up."))
        raise BalanceTooLowError()

    def basic_chat(self, message: str, appended_system_prompt: str | None = None) -> str:
        """Send a single message (no history, no tools) and return the reply text."""
        messages = [{"role": "system", "content": system_prompt()}]
        if appended_system_prompt:
            messages.append({"role": "system", "content": appended_system_prompt})
        messages.append({"role": "user", "content": message})
        return self.complete(messages).get("content") or ""

    def health_check(self) -> bool:
        """Check that the backend is reachable (and, for the remote proxy, still has balance)."""
        try:
            if self.uptime_url:
                return float(requests.get(self.uptime_url, timeout=5).json()["balanceRemaining"]) > 0
            return requests.get(self.base_url + "/v1/models", timeout=5).ok
        except Exception as e:
            self.log.log(Error(f"Health check failed: {e}"))
            return False


def create_model() -> ChatModel:
    """Build the backend selected by config.USE_REMOTE."""
    if config.USE_REMOTE:
        return ChatModel(config.REMOTE_MODEL_NAME, config.REMOTE_SOURCE_URL, REMOTE_AUTH_API_KEY,
                         log=REMOTE_LOG, uptime_url=config.REMOTE_SOURCE_UPTIME_URL)
    return ChatModel(config.OLLAMA_MODEL_NAME, config.OLLAMA_URL, log=OLLAMA_LOG)


# --- turning our Conversation into API messages -------------------------------

def _attachment_part(attachment) -> dict | None:
    """The API content part for one attachment, or None if its type is switched off / unknown."""
    flags = config.FEATURE_FLAGS
    if not attachment.data and not (isinstance(attachment, ImageAttachment) and attachment.url):
        return None  # only the name is known (contents were never downloaded)
    b64 = lambda: base64.b64encode(attachment.data).decode("utf-8")

    if isinstance(attachment, ImageAttachment) and flags["image_support"]:
        return {"type": "image_url", "image_url": {"url": attachment.source}}
    if isinstance(attachment, TextAttachment) and flags["text_attachment_support"]:
        return {"type": "text", "text": attachment.text()}
    if isinstance(attachment, AudioAttachment) and flags["audio_support"]:
        return {"type": "input_audio", "input_audio": {"data": b64(), "format": attachment.subtype}}
    if isinstance(attachment, VideoAttachment) and flags["video_support"]:
        return {"type": "video_url", "video_url": {"url": f"data:video/{attachment.subtype};base64,{b64()}"}}
    if isinstance(attachment, PDFAttachment) and flags["pdf_support"]:
        return {"type": "file", "file": {"file_data": b64(), "filename": attachment.filename}}
    REMOTE_LOG.log(Warn(f"Skipping unsupported attachment {attachment.filename} ({type(attachment).__name__})"))
    return None


def _to_api_message(message: Message, include_attachments: bool) -> dict:
    if isinstance(message, AntonMessage):
        return {"role": "assistant", "content": str(message)}
    # the newest message also carries the media of the message it replies to ("@DOA what is this?")
    attachments = message.attachments + (message.reference.attachments if message.reference else [])
    if message.moderation.flagged:
        attachments = []  # the model doesn't get to see moderated messages, media included
    parts = [_attachment_part(a) for a in attachments] if include_attachments else []
    parts = [part for part in parts if part]
    if not parts:
        return {"role": "user", "content": str(message)}
    return {"role": "user", "content": [{"type": "text", "text": str(message)}, *parts]}


def build_messages(conversation: Conversation) -> list[dict]:
    """System prompt + the whole conversation. Only the newest message (plus the one it replies to)
    carries real attachment data, and only on the remote backend; older ones just keep their
    `[Attachment (...)]` text marker."""
    newest = conversation.messages[-1] if conversation.messages and config.USE_REMOTE else None
    return [{"role": "system", "content": system_prompt()}] + [
        _to_api_message(message, include_attachments=message is newest) for message in conversation.messages
    ]

"""The model backend: clients for any OpenAI-compatible /v1/chat/completions API, sorted into three tiers.

The remote proxy and a local Ollama server both speak this protocol, so one class (`ChatModel`) covers both.
`Models` holds the high/medium/low models from config.py and falls back to another one when a model can't be used.
All methods here block; call them through `asyncio.to_thread` from async code.
"""

import base64

import requests

import budget
import config
from classes import (
    AntonMessage, AudioAttachment, Conversation, ImageAttachment, Message, PDFAttachment, TextAttachment,
    VideoAttachment,
)
from constants import OLLAMA_LOG, REMOTE_AUTH_API_KEY, REMOTE_LOG, Debug, Info, Warn, Error
from prompt import system_prompt

TIERS = ["high", "medium", "low"]


class BalanceTooLowError(Exception):
    """The backend refuses to generate even a very short reply with the balance that's left."""

    def __init__(self) -> None:
        super().__init__(config.LOW_BALANCE_MESSAGE)


class ModelUnavailableError(Exception):
    """The model can't be reached, or (locally) can't do what was asked of it."""


class ChatModel:
    """One model on one server."""

    def __init__(self, tier: str) -> None:
        settings = config.MODELS[tier]
        self.tier = tier
        self.name: str = settings["name"]
        self.local: bool = settings["local"]
        self.effort: str | None = settings.get("effort")
        self.attachments: bool = settings.get("attachments", not self.local)
        self.base_url = (config.OLLAMA_URL if self.local else config.REMOTE_SOURCE_URL).rstrip("/")
        self.api_key = None if self.local else REMOTE_AUTH_API_KEY
        self.uptime_url = None if self.local else config.REMOTE_SOURCE_UPTIME_URL
        self.log = OLLAMA_LOG if self.local else REMOTE_LOG

    def complete(self, messages: list[dict], tools: list[dict] | None = None, tool_choice: str | None = None,
                 squeeze: bool = False) -> dict:
        """Send chat messages (OpenAI format) and return the assistant's message dict.

        The returned dict has "content" and, if the model wants to use tools, "tool_calls".
        If the balance can't cover the reply (HTTP 402), raises BalanceTooLowError. With squeeze=True it first
        retries with an ever smaller token limit, until that gets too small to be useful.
        """
        payload: dict = {"model": self.name, "messages": self._adapted(messages)}
        if self.effort:
            payload["reasoning_effort"] = self.effort
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = True  # let the model ask for several tools in one round
            if tool_choice:
                payload["tool_choice"] = tool_choice

        response = self._post(payload)
        if response.status_code == 402:
            budget.ledger.record(self.tier, None, refused=True)
            if not squeeze:
                raise BalanceTooLowError()
            response = self._retry_with_token_limit(payload)
        if response.status_code != 200:
            self.log.log(Error(f"Error from chat completions API: {response.status_code} - {response.text}"))
            if self.local:  # not installed, or doesn't support tools, or...
                raise ModelUnavailableError(f"{self.name}: {response.text[:200]}")
            raise Exception(f"Chat Completions API error: {response.status_code}")
        data = response.json()
        if not self.local:
            budget.ledger.record(self.tier, (data.get("usage") or {}).get("cost"))
        self.log.log(Debug(f"Chat completions response: {data}"))
        choice = data["choices"][0]
        reply = choice["message"]
        if ("max_tokens" in payload and choice.get("finish_reason") == "length"
                and not reply.get("content") and not reply.get("tool_calls")):
            # the whole limit went to reasoning, there is no answer to show
            self.log.log(Warn(f"Empty reply with max_tokens={payload['max_tokens']}, balance too low."))
            raise BalanceTooLowError()
        return {**reply, "_model": self.name}

    def _adapted(self, messages: list[dict]) -> list[dict]:
        """The messages in a form this model accepts (always a new list)."""
        adapted = []
        for message in messages:
            author = message.get("_model")
            message = {key: value for key, value in message.items() if key != "_model"}
            if author and author != self.name:
                # extra fields (like signed reasoning) must go back to the model they came from, and only there
                message = {key: message[key] for key in ("role", "content", "tool_calls") if message.get(key)}
                message.setdefault("content", "")
                if "tool_calls" in message:
                    message["tool_calls"] = [{"id": call.get("id"), "type": "function", "function": call["function"]}
                                             for call in message["tool_calls"]]
            if not self.attachments and isinstance(message.get("content"), list):
                message["content"] = "\n".join(part["text"] for part in message["content"] if part["type"] == "text")
            adapted.append(message)
        return adapted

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

    def health_check(self) -> bool:
        """Check that the backend is reachable (and, for the remote proxy, still has balance)."""
        try:
            if self.uptime_url:
                return float(requests.get(self.uptime_url, timeout=5).json()["balanceRemaining"]) > 0
            return requests.get(self.base_url + "/v1/models", timeout=5).ok
        except Exception as e:
            self.log.log(Error(f"Health check failed: {e}"))
            return False


class Models:
    """The three models, and who steps in for whom."""

    def __init__(self) -> None:
        self.tiers = {tier: ChatModel(tier) for tier in TIERS}

    def complete(self, tier: str, messages: list[dict], tools: list[dict] | None = None,
                 tool_choice: str | None = None) -> dict:
        """`ChatModel.complete()` on the model of this tier, or if that one can't be used, on another: cheaper
        ones first, then better ones (unless the problem is money and they cost some)."""
        position = TIERS.index(tier)
        broke: ChatModel | None = None  # the cheapest model we couldn't afford
        problem: Exception | None = None
        for candidate in TIERS[position:] + TIERS[:position][::-1]:
            model = self.tiers[candidate]
            if broke and not model.local and TIERS.index(candidate) < position:
                continue
            try:
                return model.complete(messages, tools, tool_choice)
            except BalanceTooLowError as e:
                broke, problem = model, e
            except (ModelUnavailableError, requests.ConnectionError) as e:
                problem = e
            model.log.log(Warn(f"The {candidate} model ({model.name}) can't be used, trying another: {problem}"))
        if broke:
            return broke.complete(messages, tools, tool_choice, squeeze=True)
        raise problem

    def basic_chat(self, job: str, message: str, appended_system_prompt: str | None = None) -> str:
        """Send a single message (no history, no tools) and return the reply text."""
        messages = [{"role": "system", "content": system_prompt(job)}]
        if appended_system_prompt:
            messages.append({"role": "system", "content": appended_system_prompt})
        messages.append({"role": "user", "content": message})
        return self.complete(config.JOBS[job], messages).get("content") or ""

    def health_check(self) -> bool:
        """Check that at least one of the models can be used."""
        servers = {model.base_url: model for model in self.tiers.values()}  # one check per server is enough
        return any(model.health_check() for model in servers.values())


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


def build_messages(conversation: Conversation, job: str) -> list[dict]:
    """System prompt + the whole conversation. Only the newest message (plus the one it replies to)
    carries real attachment data (models that can't take it get the message without, see
    `ChatModel._adapted()`); older ones just keep their `[Attachment (...)]` text marker."""
    newest = conversation.messages[-1] if conversation.messages else None
    return [{"role": "system", "content": system_prompt(job)}] + [
        _to_api_message(message, include_attachments=message is newest) for message in conversation.messages
    ]

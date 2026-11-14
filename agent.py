"""The agent loop: let the model call tools as many times as it needs, then return its answer."""

import asyncio

import config
import tools
from classes import AntonMessage, Conversation
from constants import MAIN_LOG, Info, Warn
from llm import ChatModel, build_messages


async def respond(model: ChatModel, conversation: Conversation, ctx: tools.ToolContext) -> AntonMessage:
    """Generate DOA's reply to the conversation.

    Each round the model either answers (we're done) or asks for tool calls; we run those, hand
    the results back, and go again. Tool calls and results only live for this one reply; they are
    not stored in the conversation.
    """
    messages = build_messages(conversation)
    tool_schemas = tools.schemas() if config.ENABLE_TOOLS else []

    for round_number in range(1, config.MAX_TOOL_ROUNDS + 1):
        reply = await asyncio.to_thread(model.complete, messages, tool_schemas)
        tool_calls = reply.get("tool_calls")
        if not tool_calls:
            return AntonMessage(content=reply.get("content") or "")

        MAIN_LOG.log(Info(f"Model requested {len(tool_calls)} tool call(s) (round {round_number})."))
        messages.append(reply)  # sent back untouched, some providers need their extra fields returned
        # all calls of one round run concurrently; results go back in the order they were requested
        results = await asyncio.gather(*(
            tools.run(call.get("function", {}).get("name", ""), call.get("function", {}).get("arguments"), ctx)
            for call in tool_calls
        ))
        for call, result in zip(tool_calls, results):
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})

    # Out of rounds. The tool definitions stay (the history refers to them) but the model must answer now.
    MAIN_LOG.log(Warn(f"Hit MAX_TOOL_ROUNDS ({config.MAX_TOOL_ROUNDS}), forcing a final answer."))
    reply = await asyncio.to_thread(model.complete, messages, tool_schemas, "none")
    return AntonMessage(content=reply.get("content") or "")

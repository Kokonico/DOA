"""The agent loop: let the model call tools as many times as it needs, then return its answer."""

import asyncio

import config
import memory
import tools
from classes import AntonMessage, Conversation
from constants import MAIN_LOG, Info, Warn
from llm import Models, build_messages


async def respond(models: Models, conversation: Conversation, ctx: tools.ToolContext, job: str) -> AntonMessage:
    """Generate DOA's reply to the conversation. job: what this is, see config.JOBS."""
    messages = build_messages(conversation, job)
    if memories := memory.recall_for(conversation, ctx):
        messages.insert(1, {"role": "system", "content": memories})  # right after the system prompt
    return AntonMessage(content=await run(models, messages, ctx, job))


async def run(models: Models, messages: list[dict], ctx: tools.ToolContext, job: str) -> str:
    """The loop itself: returns the model's final text, after as many tool calls as it wanted.

    Each round the model either answers (we're done) or asks for tool calls; we run those, hand
    the results back, and go again. Tool calls and results only live for this one reply; they are
    not stored in the conversation. The `think_harder` tool can move the remaining rounds to a better model.
    """
    ctx.tier = config.JOBS[job]
    tool_schemas = tools.schemas(ctx) if config.ENABLE_TOOLS else []

    for round_number in range(1, config.MAX_TOOL_ROUNDS + 1):
        reply = await asyncio.to_thread(models.complete, ctx.tier, messages, tool_schemas)
        tool_calls = reply.get("tool_calls")
        if not tool_calls:
            return reply.get("content") or ""

        MAIN_LOG.log(Info(f"Model requested {len(tool_calls)} tool call(s) (round {round_number})."))
        messages.append(reply)  # whole, some providers need their extra fields returned
        # all calls of one round run concurrently; results go back in the order they were requested
        results = await asyncio.gather(*(
            tools.run(call.get("function", {}).get("name", ""), call.get("function", {}).get("arguments"), ctx)
            for call in tool_calls
        ))
        for call, result in zip(tool_calls, results):
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})

    # Out of rounds. The tool definitions stay (the history refers to them) but the model must answer now.
    MAIN_LOG.log(Warn(f"Hit MAX_TOOL_ROUNDS ({config.MAX_TOOL_ROUNDS}), forcing a final answer."))
    reply = await asyncio.to_thread(models.complete, ctx.tier, messages, tool_schemas, "none")
    return reply.get("content") or ""

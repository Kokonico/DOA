"""Tools the AI can call.

To add a tool, write a function in any file in this folder (a new file is fine, it gets picked up
automatically) and put `@tool` on it:

    from tools import tool

    @tool
    def roll_dice(sides: int = 6, count: int = 1) -> str:
        '''Roll some dice and return the results.

        Args:
            sides: How many sides each die has.
            count: How many dice to roll.
        '''
        return str([random.randint(1, sides) for _ in range(count)])

That's it. What the model is told about the tool comes straight from the function:

- the function name is the tool name                     (override: `@tool(name="...")`)
- the docstring (before `Args:`) is the description      (override: `@tool(description="...")`)
- type hints become the parameter types: str, int, float, bool, list[...], Literal["a", "b"]
- lines under `Args:` become the parameter descriptions
- parameters with a default value are optional
- whatever you return is sent back to the model (non-strings are turned into JSON);
  raise an exception and the model sees the error message instead

Two extras:

- Add a parameter annotated `ToolContext` (any name) to learn where the tool was called from:
  `ctx.message` is the Discord message being answered, `ctx.client` is the bot. The model never
  sees this parameter.
- `def` tools run in a worker thread, so slow/blocking code (HTTP requests, etc.) is fine.
  `async def` tools run on the bot's event loop: use those for anything that touches Discord
  (`await ctx.message.add_reaction(...)`) or the databases.
"""

import asyncio
import importlib
import inspect
import json
import pkgutil
import re
import types
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Literal, Union, get_args, get_origin, get_type_hints

import discord

import config
from constants import MAIN_LOG, Debug, Info, Error


@dataclass
class ToolContext:
    """Where a tool call came from. Ask for it by adding a `ctx: ToolContext` parameter."""

    message: discord.Message  # the message DOA is currently answering
    client: discord.Client

    @property
    def channel(self):
        return self.message.channel

    @property
    def guild(self) -> discord.Guild | None:
        return self.message.guild  # None in DMs

    @property
    def author(self) -> discord.User | discord.Member:
        return self.message.author


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON schema of the arguments
    func: Callable
    context_param: str | None  # name of the ToolContext parameter, if the function has one

    def schema(self) -> dict:
        """The tool as the chat completions API wants it."""
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


TOOLS: dict[str, Tool] = {}


def tool(func: Callable | None = None, *, name: str | None = None, description: str | None = None):
    """Register a function as a tool the AI can call. Use as `@tool` or `@tool(name=..., description=...)`."""

    def register(f: Callable) -> Callable:
        doc_description, param_docs = _parse_docstring(f.__doc__ or "")
        try:
            hints = get_type_hints(f, include_extras=True)
        except Exception:
            hints = dict(getattr(f, "__annotations__", {}))

        properties, required, context_param = {}, [], None
        for param in inspect.signature(f).parameters.values():
            hint = hints.get(param.name, str)
            if hint is ToolContext:
                context_param = param.name
                continue
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            properties[param.name] = _json_schema(hint)
            if param.name in param_docs:
                properties[param.name].setdefault("description", param_docs[param.name])
            if param.default is param.empty:
                required.append(param.name)

        registered = Tool(
            name=name or f.__name__,
            description=description or doc_description or f.__name__.replace("_", " "),
            parameters={"type": "object", "properties": properties, "required": required},
            func=f,
            context_param=context_param,
        )
        if registered.name in TOOLS:
            MAIN_LOG.log(Error(f"Tool name '{registered.name}' is defined twice, the newer one replaces the older."))
        TOOLS[registered.name] = registered
        return f  # the function itself is untouched, you can still call it normally

    return register(func) if func is not None else register


def schemas() -> list[dict]:
    """All registered tools, in the format the chat completions API expects."""
    return [t.schema() for t in TOOLS.values()]


async def run(name: str, arguments: str | dict | None, ctx: ToolContext) -> str:
    """Run one tool call from the model. Never raises: failures come back as text the model can read."""
    registered = TOOLS.get(name)
    if registered is None:
        return f"Error: there is no tool named '{name}'. Available tools: {', '.join(TOOLS) or 'none'}."
    try:
        kwargs = json.loads(arguments or "{}") if isinstance(arguments, str) else dict(arguments or {})
        if not isinstance(kwargs, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as e:
        return f"Error: could not read the arguments for '{name}': {e}"

    MAIN_LOG.log(Info(f"Tool call: {name}({kwargs})"))
    if registered.context_param:
        kwargs[registered.context_param] = ctx
    try:
        if inspect.iscoroutinefunction(registered.func):
            result = await registered.func(**kwargs)
        else:
            result = await asyncio.to_thread(registered.func, **kwargs)
    except Exception as e:
        MAIN_LOG.log(Error(f"Tool '{name}' failed: {type(e).__name__}: {e}"))
        return f"Error: {type(e).__name__}: {e}"

    if result is None:
        text = "Done."
    elif isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, default=str, ensure_ascii=False)
    if len(text) > config.TOOL_RESULT_MAX_CHARS:
        text = text[:config.TOOL_RESULT_MAX_CHARS] + "\n[...result cut off, it was too long]"
    MAIN_LOG.log(Debug(f"Tool result from {name}: {text}"))
    return text


# --- turning a Python function into a tool description -------------------------

_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}


def _json_schema(hint: Any) -> dict:
    """JSON schema for one type hint. Anything exotic is described as a string."""
    origin, args = get_origin(hint), get_args(hint)
    if origin is Annotated:  # Annotated[int, "description"]
        schema = _json_schema(args[0])
        if isinstance(args[1], str):
            schema["description"] = args[1]
        return schema
    if origin in (Union, types.UnionType):  # Optional[X] / X | None -> X
        return _json_schema(next((arg for arg in args if arg is not type(None)), str))
    if origin is Literal:
        return {"type": _JSON_TYPES.get(type(args[0]), "string"), "enum": list(args)}
    if origin in (list, tuple, set):
        return {"type": "array", "items": _json_schema(args[0]) if args else {}}
    return {"type": _JSON_TYPES.get(origin or hint, "string")}


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """Split a docstring into (description, {parameter: description}) using its `Args:` section."""
    doc = inspect.cleandoc(doc)
    params: dict[str, str] = {}
    match = re.search(r"^(?:Args|Arguments|Parameters):\s*$", doc, re.M)
    description = doc[:match.start()] if match else doc
    if match:
        current = None
        for line in doc[match.end():].splitlines():
            if re.match(r"^\S.*:\s*$", line):  # next section, e.g. "Returns:"
                break
            entry = re.match(r"^\s+(\w+)\s*(?:\([^)]*\))?:\s*(.*)$", line)
            if entry:
                current = entry.group(1)
                params[current] = entry.group(2).strip()
            elif current and line.strip():  # continuation of the previous parameter
                params[current] += " " + line.strip()
    return " ".join(description.split()), params


# --- load every module in this folder so their @tool functions get registered ---

for _module in pkgutil.iter_modules(__path__):
    try:
        importlib.import_module(f"{__name__}.{_module.name}")
    except Exception as _error:
        MAIN_LOG.log(Error(f"Could not load tools from tools/{_module.name}.py: {type(_error).__name__}: {_error}"))
MAIN_LOG.log(Info(f"Loaded {len(TOOLS)} tools: {', '.join(TOOLS)}"))

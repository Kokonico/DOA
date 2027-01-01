# Daughter of Anton
> stupid ai bot for discord

## Features
- Talking to people
- Searching the web and reading pages (Exa)
- Reading embeds, and watching gifs (converted to video, needs `ffmpeg` installed)
- Using tools: the AI can call Python functions (several in a row if it needs to) before it answers

## How to set up
1. Install [Python and pip](https://www.python.org/downloads/)
2. (Only for local models) Install [Ollama](https://ollama.com/download) and run the `ollama serve` command to start the local API server.
3. Install poetry
4. Install dependencies
    ```bash
    poetry install
    ```
5. Create a Discord bot and get its token from the [Discord Developer Portal](https://discord.com/developers/applications)
6. Create a `.env` file in the project root with the following content:
   ```env
   DOA_DISCORD_BOT_TOKEN=your_bot_token_here
   DOA_REMOTE_API_KEY=your_openai_api_key_here
   DOA_EXA_API_KEY=your_exa_api_key_here   # optional, for web search; falls back to DOA_REMOTE_API_KEY
    ```
7. edit `config.py` to set your model, remote URL, and other settings (the bot's personality is in `prompt.py`).
8. apply the .env and run the bot
    ```bash
    poetry run python main.py
    ```
9. Invite the bot to your Discord server using the OAuth2 URL generated in the Discord Developer Portal.
10. Enjoy chatting with your new bot!

## Commands
`/induce_dementia` - Resets the bot's knowledge
`/nuke_bot_messages` - Deletes all messages sent by the bot in the current channel
`/get_profile` - Shows a user's profile, statistics & moderation history

## Adding tools
Put a function in any file inside `tools/` (new files are picked up automatically) and decorate it with `@tool`:

```python
from tools import tool, ToolContext

@tool
def add(a: float, b: float) -> float:
    """Add two numbers.

    Args:
        a: The first number.
        b: The second number.
    """
    return a + b

@tool
async def pin_this(ctx: ToolContext) -> str:
    """Pin the message you are replying to."""
    await ctx.message.pin()
    return "Pinned."
```

The name, docstring, type hints and `Args:` lines are what the AI is told about the tool. See the top of
`tools/__init__.py` for the details and `tools/builtin.py` for more examples. Tool settings
(`ENABLE_TOOLS`, `MAX_TOOL_ROUNDS`) are in `config.py`.

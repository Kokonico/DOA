# Daughter of Anton
> stupid ai bot for discord

## Features
- Talking to people
- Searching the web and reading pages (Exa)
- Reading embeds, and watching gifs (converted to video, needs `ffmpeg` installed)
- Long-term memory: remembers facts about people and brings them up later (per server)
- Reminders and scheduled tasks: "remind me in 2 hours", "every morning, look up the news and summarize it"
- Points for whatever she feels like keeping track of
- Total recall: searches every message in a server, old ones included (opt-in per server)
- Dreams: every night she rereads the day, tidies up her memories and writes her diary
- Free will: she wakes up on a schedule she edits herself, and talks unprompted where that's allowed
- A sandbox to write and run Python in, with any package from PyPI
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
7. edit `config.py` to set your models, remote URL, and other settings (the bot's personality is in `prompt.py`). There
   are
   three models (high, medium, low), each remote or local, and `JOBS` decides which one does what.
8. (Only for the code sandbox) Install [Podman](https://podman.io/docs/installation) (or Docker, and change
   `SANDBOX_RUNTIME`
   in `config.py`). On macOS and Windows also run `podman machine init` once, and `podman machine start` after every
   restart. The sandbox image is built the first time she uses it, which takes a few minutes.
9. apply the .env and run the bot
    ```bash
    poetry run python main.py
    ```
10. Invite the bot to your Discord server using the OAuth2 URL generated in the Discord Developer Portal.
11. Enjoy chatting with your new bot!

## Commands
`/induce_dementia` - Resets the bot's knowledge
`/nuke_bot_messages` - Deletes all messages sent by the bot in the current channel
`/memories` - Shows what the bot remembers about you in this server (privately)
`/forget_me` - Deletes what the bot remembers about you, everywhere (`from_now_on`: and never remember you again)
`/remember_me` - Undoes `from_now_on`
`/total_recall` - Turns message search on or off for a server (needs Manage Server)
`/free_will` - Lets the bot talk unprompted in a channel (needs Manage Channels) or in your DMs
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

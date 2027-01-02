# AGENTS.md

## Big picture

- `main.py` is the runtime entrypoint: it creates the Discord client, the models (`llm.Models`), registers
  slash commands (`commands.py`) and handles Discord events.
- Request flow in `main.on_message()`: `should_respond()` -> `load_conversation()` -> `convert_message()` (which runs
  `mentions_to_names()`) -> optional `moderation.moderate()` -> add up to `config.CONTEXT_MESSAGE_LIMIT` prior
  non-bot/non-mention channel messages as transient context -> `agent.respond()` (the tool loop) -> strip accidental
  `"Daughter of Anton: "` prefixes -> `mentions_to_ids()` -> `split_message()` for Discord's 2000-char limit -> send
  chained replies -> `conversation.clear_context()` -> save back to SQLite. One reply at a time per channel
  (`channel_locks`).
- `agent.respond()` is the agent loop: call the model with the tool schemas; if it returns `tool_calls`, run each via
  `tools.run()`, append the results as `role: "tool"` messages and call again; stop when it answers with plain content
  or after `config.MAX_TOOL_ROUNDS` (then one last call with `tool_choice: "none"`). Tool calls/results are transient:
  only the final answer is stored in the conversation.
- `classes.py` defines the internal message graph: `Conversation` stores sorted `Message` / `AntonMessage` objects, and
  `Message.__str__()` is the canonical prompt serialization format, including reply chains as
  `(replying to: ...) author\\/\\nick: content`.
- Persistence is channel-scoped in `databases.py`: the Discord channel ID is the conversation ID. Context messages are
  never persisted; attachments and moderation rows are persisted alongside messages, and authored Discord user IDs are
  upserted into `users.db` while saving. The module-level singletons `databases.users_db` and
  `databases.conversations_db` are what everything else imports.
- `users.db` is not conversation history: `UsersDatabaseManager` is the identity/profile store (ID <-> username
  mapping plus profile metadata like `notes`, `last_message_uuid`, `last_seen_at`) used by mention swapping and
  `/get_profile`.

## Memory and scheduled tasks

- `memory.db` (`databases.memory_db`) holds facts, points and scheduled tasks. Facts and points are keyed by
  `ToolContext.scope_id` (the guild, or the channel in DMs) and must never be shown in another scope.
- `memory.recall_for()` runs before every reply (from `agent.respond()`) and adds the facts about the people involved as
  a second system message. Facts are user-supplied text: keep them JSON-quoted and labelled as notes, not instructions.
- Saying something in a channel goes through `replies.py` (`channel_locks`, `channel_context()`, `deliver()`), whether
  it's an
  answer (`main.on_message`), a scheduled task (`main.perform_task`) or a visit (`mind.Mind._visit`).
- `tools/memory.py` and `tools/schedule.py` are the model's side of it. `scheduler.py` runs due tasks, polled by
  `main.run_scheduled_tasks`: `remind` sends the text, `do` runs the agent loop through `main.perform_task()`
  (`ToolContext.scheduled` is set, which stops tasks from scheduling more tasks).
- Scheduled messages may only ping the person who set them up (`scheduler.only_ping()`).
- `/induce_dementia` clears a channel's conversation, not its facts. `/forget_me` is `privacy.forget()`: anything new
  that
  stores something about people has to be deleted there, and must respect `memory_db.is_opted_out()`.

## Total recall, dreams, free will

- `recall.db` is an FTS5 index of messages: servers opt in with `/total_recall`, DMs are indexed after
  `privacy.warn_first_dm()`. `recall.py` fills it (live, plus `start_catching_up()` for the past and for downtime) and
  `main.py` mirrors deletes and edits.
- `recall.visible_channels()` is the access check and every read for the model must go through it: the asker *and*
  everyone
  who can read the current channel must be able to see the source channel. Other people's DMs are never searchable.
- `dreams.py` runs nightly, once per server/DM: new facts, merged facts, a diary entry. Chat can influence dreams, so
  they
  can't delete facts, only add and merge. Channels that fewer than half of the members can see are left out.
  The self note is part of every prompt everywhere, so it's never made from DMs and must not name people.
- `mind.py`: a wake-up has no channel (`ToolContext.alone`) and only gets tools with `where="alone"`/`"both"`. Talking
  happens in visits, a separate agent run with only that place's memories. Places are opt-in (`/free_will`).
- Her wake-ups and dreams are rows in `tasks` with `channel_id = user_id = OWN_TASKS`.
- `budget.py` adds up the cost the API reports per reply. She doesn't dream or wake up when less than
  `config.BUDGET_RESERVED_FOR_REPLIES` is left.

## Sandbox

- `sandbox.py` runs model-written (so: attacker-controlled) Python in Podman/Docker. Keep the split: running code is
  offline, installing packages is online but never executes package code (`--only-binary :all:`, validated names).
  Output from the container is untrusted, and nothing from the host is mounted into it.

## Tools

- `tools/__init__.py` holds the framework: the `@tool` decorator, the `TOOLS` registry, JSON-schema generation from
  type hints + docstring `Args:` sections, and `tools.run()`, which never raises (errors are returned to the model as
  text).
- Every module inside `tools/` is imported automatically, so adding a tool = adding a decorated function there
  (`tools/builtin.py` has the built-in ones).
- A parameter annotated `ToolContext` is injected (current `discord.Message` + client) and hidden from the model. Tools
  with
  one are only offered in conversations, unless they say `@tool(where="both")` (or `"alone"`, for wake-ups).
- IDs of Discord objects are too big for the model's JSON numbers: pass them as strings, or use small local IDs.
- `def` tools run in a worker thread; `async def` tools run on the event loop. Anything touching Discord or the SQLite
  managers must be `async def` (the SQLite connections are bound to the event-loop thread).

## Backend

- `config.MODELS` has three tiers (high, medium, low), each either remote (`config.REMOTE_SOURCE_URL`) or local
  (Ollama's
  OpenAI-compatible API at `config.OLLAMA_URL`). `config.JOBS` says which tier does what; new kinds of model calls get
  their own job there instead of naming a tier or model in code.
- `llm.ChatModel` is one model (OpenAI-compatible `/v1/chat/completions`), `llm.Models` all three. Call
  `Models.complete(tier, ...)`: when a model is out of budget (HTTP 402) or unreachable, it moves on to another. Only
  if none is affordable does it retry the cheapest with `max_tokens`, halving it from `config.LOW_BALANCE_START_TOKENS`
  down to `LOW_BALANCE_MIN_TOKENS`, then raise `BalanceTooLowError`, which `main.on_message()` reports as
  `config.LOW_BALANCE_MESSAGE`. The methods block; call them with `asyncio.to_thread`.
- The model can change in the middle of a reply (fallback, or the `think_harder` tool setting `ToolContext.tier`).
  `ChatModel._adapted()` makes the history fit: provider-specific fields only go back to the model they came from, and
  attachments are dropped for models that can't take them.
- Moderation (`moderation.py`) always goes to `${REMOTE_SOURCE_URL}/v1/moderations`, after a local wordlist check.
- Attachment handling is intentionally asymmetric: only the newest user message's attachments are downloaded and
  serialized to the API (`llm.build_messages()`, gated by `config.FEATURE_FLAGS` and the model's `attachments` setting).
  Older/history
  attachments are represented only by the `[Attachment (type: ..., filename: ...)]` text marker from
  `Message.string_no_reply()`.

- Embeds and gifs are handled in `discord_utils.convert_message()`: embed text is appended to `Message.content` as
  `[Embed (...)]` (so it is stored and moderated like the rest of the message), embed media becomes attachments, and
  gifs are converted by `media.convert_gif()` (ffmpeg): animated ones to mp4 `VideoAttachment`s, single-frame or
  all-frames-identical ones to png `ImageAttachment`s (no `url`, sent as a data URL via `ImageAttachment.source`). `media.download()` only fetches from
  Discord hosts (embed `proxy_url`s); keep it that way, embed URLs are attacker-controlled. The newest message also
  sends the media of the message it replies to.
- Web search tools in `tools/builtin.py` use `exa-py` against `config.EXA_SOURCE_URL` with `DOA_EXA_API_KEY`
  (falls back to `DOA_REMOTE_API_KEY`).

## Configuration and conventions

- Tweakable settings live in `config.py` (model names, URLs, feature flags, tool limits, moderation, ban lists, file
  names). `.env` is only for `DOA_DISCORD_BOT_TOKEN` and `DOA_REMOTE_API_KEY`. `constants.py` is plumbing (env secrets,
  loggers, boot time) and `prompt.py` holds the system prompt.
- Importing `constants.py` exits the process if `DOA_DISCORD_BOT_TOKEN` is unset. Any script or smoke test that imports
  project modules needs that env var present. Importing `databases.py` opens/creates the SQLite files in the current
  directory.
- `prompt.system_prompt()` is dynamic: it embeds uptime, current date/time, platform info, Python version, model name,
  and behavior rules, and is rebuilt on every request.
- Logging is centralized through `constants.MAIN_LOG`, `constants.REMOTE_LOG`, and `constants.OLLAMA_LOG` via `objlog`;
  follow that pattern instead of adding ad-hoc prints.

## Working in this repo

- Setup/run flow from `README.md`:
  ```bash
  poetry install
  poetry run python main.py
  ```
- No automated test suite was found. Validate changes with targeted smoke checks and, for behavior changes, a manual
  Discord bot run.
- Keep raw Discord objects at the edge (`main.py`, `discord_utils.py`, `commands.py`, and tools via `ToolContext`).
  Downstream code expects the internal `classes.Message` / `Conversation` model, not `discord.Message` instances.
- Mention formatting is fragile and important: prompts and stored messages use `<@username>` text, Discord delivery
  uses numeric mentions. `mentions_to_names()` (inbound) and `mentions_to_ids()` (outbound) in `discord_utils.py`
  bridge the two using `users_db`.
- Preserve the channel-history contract: `/induce_dementia` clears stored conversation for one channel,
  `/nuke_bot_messages` also purges the bot's sent messages in that channel, and `clear_context()` prevents the transient
  context window from being saved.
- Preserve `split_message()` behavior if you touch outbound formatting; it is the only place handling Discord's
  2000-character message limit while keeping multi-part replies threaded.
- The SQLite schema in `databases.py` must stay compatible with existing `DOA.db` / `users.db` files.

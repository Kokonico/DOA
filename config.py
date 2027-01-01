"""Everything you'd normally want to tweak lives here.

Secrets (bot token, API key) stay in `.env`; the persona lives in `prompt.py`.
"""

# --- model backend -----------------------------------------------------------

USE_REMOTE = True  # False = talk to a local Ollama server instead

REMOTE_MODEL_NAME = "google/gemini-helium"
REMOTE_SOURCE_URL = "https://ai.hackclub.com/proxy"
REMOTE_SOURCE_UPTIME_URL = "https://ai.hackclub.com/up"
REMOTE_TIMEOUT_SECONDS = 600  # 10 minutes, some AI models take a while to respond

# when the remaining balance can't cover a full-length reply (HTTP 402), retry with a max token limit,
# halving it from START until the request is accepted; below MIN, give up and say the balance is too low
LOW_BALANCE_START_TOKENS = 16384
LOW_BALANCE_MIN_TOKENS = 256
LOW_BALANCE_MESSAGE = "my balance is too low to reply right now, sorry! try again later."

OLLAMA_MODEL_NAME = "deepseek-r1:8b"
OLLAMA_URL = "http://localhost:11434"

# --- tools (the agentic bit) -------------------------------------------------

ENABLE_TOOLS = True  # turn off if your model doesn't support tool calling
MAX_TOOL_ROUNDS = 8  # how many times the model may call tools before it must answer
TOOL_RESULT_MAX_CHARS = 20000  # longer tool results are cut off before the model sees them

# --- web search (Exa) --------------------------------------------------------
# key: DOA_EXA_API_KEY in .env (falls back to DOA_REMOTE_API_KEY, handy if you point this at a proxy)

EXA_SOURCE_URL = "https://ai.hackclub.com/proxy/v1/exa"
EXA_DEFAULT_RESULTS = 5  # results per search when the model doesn't ask for a number
EXA_MAX_RESULTS = 10
EXA_PAGE_MAX_CHARS = 4000  # how much text of each page read_webpages hands to the model

# --- conversation ------------------------------------------------------------

CONTEXT_MESSAGE_LIMIT = 10  # recent channel messages given to the model as (unsaved) context

FEATURE_FLAGS = {
    "image_support": True,
    "video_support": True,
    "text_attachment_support": True,
    "audio_support": True,
    "pdf_support": True,
    "embed_support": True,  # read embeds (link previews, bot embeds) and the images/videos/gifs inside them
    "gif_support": True,  # animated gifs -> mp4 so the model can watch them, still gifs -> png (needs ffmpeg)
}

EMBED_WAIT_SECONDS = 1.5  # Discord attaches link previews a moment after a message is sent, so wait for them
EMBED_TEXT_MAX_CHARS = 1500  # per embed
MEDIA_DOWNLOAD_MAX_MB = 25  # embed videos/gifs bigger than this are not downloaded
FFMPEG_PATH = "ffmpeg"

# --- moderation --------------------------------------------------------------

ENABLE_MODERATION = True

# other than these words (ones that aren't caught by v1/moderations), all messages are passed through to
# v1/moderations for content filtering
MODERATION_WORDLIST = [
    "goon",
    "gooning",
    "reggin",  # i cant trust people
]

# guilds DOA will not engage with, if added, will leave.
BANNED_GUILDS = [
    1495366738970153080,  # some stupid people who kept making DOA get stuck in an infinite recursion loop
]

# users DOA will not engage with, if referenced, will ignore
BANNED_USERS = [
    1469108697233100972,  # stupid bot
]

# --- discord presence --------------------------------------------------------

STATUS_ONLINE_TEXT = "Hello :)"
STATUS_DOWN_TEXT = "I'm dead right now :(, will be back soon!"
HEALTH_CHECK_INTERVAL_HOURS = 1

# --- files -------------------------------------------------------------------

LOG_FILE = "doa.log"
DATABASE_FILE = "DOA.db"
USERS_DATABASE_FILE = "users.db"

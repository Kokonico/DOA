"""Everything you'd normally want to tweak lives here.

Secrets (bot token, API key) stay in `.env`; the persona lives in `prompt.py`.
"""

# --- models ------------------------------------------------------------------

# Three models, from smartest to cheapest. Each one is either remote (the API below) or local (your Ollama server),
# in any combination. Optional settings per model:
#   "effort": how long it thinks first: "minimal", "low", "medium", "high"... (left out: the model's default)
#   "attachments": whether it can take images, video, audio and files (left out: remote yes, local no)
# Remote ones should take everything people post: text, image, video, audio and file input, plus tools (check "input_modalities"
# and "supported_parameters" at https://ai.hackclub.com/proxy/v1/models).
# An example of a local one: {"name": "qwen3:1.7b", "local": True}
# Ollama cuts prompts off at a small context by default, and hers are long: start it with OLLAMA_CONTEXT_LENGTH=32768.
MODELS = {
    "high": {"name": "google/gemini-helium", "local": False},
    "medium": {"name": "google/gemini-3.5-flash-lite", "local": False},
    "low": {"name": "meta/muse-ember-1.1", "local": False, "effort": "low"},
}

# Which of them does what. When a model can't be used (daily budget used up, Ollama not running), the next cheaper one
# takes over.
JOBS = {
    "reply": "medium",  # answering people; she can switch to "high" herself for hard questions (think_harder)
    "scheduled_task": "medium",  # things people asked her to do later
    "wake": "high",  # waking up by herself and deciding what to do...
    "visit": "high",  # ...and whether and how to talk to someone unprompted: needs judgement, and is rare
    "dream": "medium",  # rereading the day: a lot of text, but not difficult
    "self_note": "high",  # the note about herself that goes into every prompt: tiny, but everything depends on it
    "profile": "low",  # the blurb in /get_profile
}

REMOTE_SOURCE_URL = "https://ai.hackclub.com/proxy"
REMOTE_SOURCE_UPTIME_URL = "https://ai.hackclub.com/up"
REMOTE_TIMEOUT_SECONDS = 600  # 10 minutes, some AI models take a while to respond
OLLAMA_URL = "http://localhost:11434"

# when the remaining balance can't cover a full-length reply (HTTP 402) on any model, retry with a max token limit,
# halving it from START until the request is accepted; below MIN, give up and say the balance is too low
LOW_BALANCE_START_TOKENS = 16384
LOW_BALANCE_MIN_TOKENS = 256
LOW_BALANCE_MESSAGE = "my balance is too low to reply right now, sorry! try again later."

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

# --- long-term memory & scheduled tasks ---------------------------------------

MEMORY_MAX_FACTS_PER_SUBJECT = 50  # how much DOA can remember about one person (or the server itself)
MEMORY_RECALL_PER_SUBJECT = 15  # how many of those (newest first) are put in front of her for every reply
MEMORY_RECENT_MESSAGES = 20  # whoever wrote one of the last N messages gets their facts recalled...
MEMORY_MAX_PEOPLE = 8  # ...up to this many people

RECALL_DMS = True  # index DMs for total recall too (people are warned, see privacy.py). Servers opt in with /total_recall
RECALL_BACKFILL_PER_CHANNEL = 10000  # how many old messages to read per channel when a server turns it on
RECALL_MAX_RESULTS = 15

SCHEDULE_CHECK_SECONDS = 15
SCHEDULE_MAX_PER_USER = 10
SCHEDULE_MAX_DAYS = 366

# --- dreams & free will --------------------------------------------------------

ENABLE_DREAMS = True  # nightly: reread the day, tidy up memories, write the diary
DREAM_TIME = "04:00"  # bot's local time
DREAM_MIN_MESSAGES = 5  # quieter places than this are not dreamed about
DREAM_MAX_MESSAGES = 400  # per place, newest ones win
DREAM_MAX_PLACES = 10  # per night, busiest first

ENABLE_MIND = True  # DOA wakes up by herself now and then, and does what she wants
MIND_DEFAULT_WAKEUPS = ["11:00", "16:00", "20:30"]  # her first schedule (bot's local time); she edits it herself
MIND_MAX_WAKEUPS_PLANNED = 10
MIND_MAX_WAKEUPS_PER_DAY = 6
MIND_MIN_MINUTES_AHEAD = 30
MIND_MAX_VISITS = 3  # how many channels/people she may talk to per wake-up (only ones that ran /free_will)

# --- budget --------------------------------------------------------------------

DAILY_BUDGET_DOLLARS = 3.0  # the API's limit per account, resets at 00:00 UTC
BUDGET_RESERVED_FOR_REPLIES = 1.0  # she doesn't dream or wake up when less than this is left

# --- code sandbox ----------------------------------------------------------------

ENABLE_SANDBOX = True
SANDBOX_RUNTIME = "podman"  # or "docker"
SANDBOX_IMAGE = "doa-sandbox"  # built from sandbox_image/ on first use
SANDBOX_TIMEOUT_SECONDS = 30
SANDBOX_INSTALL_TIMEOUT_SECONDS = 180
SANDBOX_MEMORY = "512m"
SANDBOX_MAX_PARALLEL = 2
SANDBOX_MAX_PACKAGES_MB = 1000  # installed packages per server/DM; past this they are wiped
SANDBOX_FILE_TYPES = {"png", "jpg", "jpeg", "gif", "webp", "svg", "pdf", "txt", "md", "csv", "json", "py", "wav",
                      "mp3", "mp4", "xlsx"}  # what she may post from it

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
MEMORY_DATABASE_FILE = "memory.db"
RECALL_DATABASE_FILE = "recall.db"
BUDGET_DATABASE_FILE = "budget.db"

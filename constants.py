"""Runtime plumbing: secrets from .env, loggers, boot time. Tweakable settings live in config.py."""

import os
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from objlog import LogNode
from objlog.LogMessages import Debug, Info, Warn, Error, Fatal  # re-exported for convenience

import config

load_dotenv(Path(__file__).resolve().parent / ".env")

LOG_FILE = os.path.abspath(config.LOG_FILE)  # objlog can't create a new log file from a bare filename
MAIN_LOG = LogNode("MAIN", log_file=LOG_FILE, print_to_console=True, asynchronous=True)
OLLAMA_LOG = LogNode("OLLAMA", log_file=LOG_FILE, print_to_console=True, asynchronous=True)
REMOTE_LOG = LogNode("REMOTE", log_file=LOG_FILE, print_to_console=True, asynchronous=True)

DISCORD_BOT_TOKEN = os.getenv("DOA_DISCORD_BOT_TOKEN")
REMOTE_AUTH_API_KEY = os.getenv("DOA_REMOTE_API_KEY")
EXA_API_KEY = os.getenv("DOA_EXA_API_KEY") or REMOTE_AUTH_API_KEY

BOOTUP_TIME = datetime.now()
BOT_NAME = "Daughter of Anton"

if not DISCORD_BOT_TOKEN:
    MAIN_LOG.log(Fatal("DOA_DISCORD_BOT_TOKEN is not set. Exiting."))
    exit(1)

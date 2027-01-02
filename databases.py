"""SQLite persistence for Daughter of Anton.

`users_db` (users.db) is the identity/profile store; `conversations_db` (DOA.db) holds one
conversation per Discord channel; `memory_db` (memory.db) holds facts, points, scheduled tasks
and her diary; `recall_db` (recall.db) is the searchable index of messages. All are only ever used from the bot's event-loop thread.
"""

import json
import re
import sqlite3
import time

import config
from classes import (
    ATTACHMENT_TYPES,
    MODERATION_CATEGORIES,
    AntonMessage,
    Conversation,
    DiaryEntry,
    Fact,
    IndexedMessage,
    Message,
    ModerationResult,
    Person,
    Place,
    ScheduledTask,
    UserHistoryBundle,
    UserMessageHistoryEntry,
    UserModerationHistoryEntry,
    UserProfile,
)
from constants import BOT_NAME, MAIN_LOG, Info, Error

MODERATION_COLUMNS = ["flagged", "moderated", *(column for _, _, column in MODERATION_CATEGORIES), "banned_word"]


def _moderation_from_row(row: tuple) -> ModerationResult:
    """Build a ModerationResult from a row selected in MODERATION_COLUMNS order."""
    flagged, moderated, *category_values, banned_word = row
    return ModerationResult(
        flagged=bool(flagged),
        moderated=bool(moderated),
        categories={name for (name, _, _), value in zip(MODERATION_CATEGORIES, category_values) if value},
        banned_word=banned_word,
    )


class DatabaseManager:
    """Opens a SQLite file and creates its tables."""

    schema: str = ""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        try:
            self.connection = sqlite3.connect(db_path)
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.executescript(self.schema)
        except sqlite3.Error as e:
            MAIN_LOG.log(Error(f"Could not open database {db_path}: {e}"))
            raise
        MAIN_LOG.log(Info(f"Connected to database at {db_path}"))

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self.connection.execute(sql, params)

    def close(self) -> None:
        self.connection.close()
        MAIN_LOG.log(Info(f"Database connection closed: {self.db_path}"))


class UsersDatabaseManager(DatabaseManager):
    """Single source of truth for Discord user identity cache + profile metadata."""

    schema = """
        CREATE TABLE IF NOT EXISTS users
        (
            id                INTEGER PRIMARY KEY,
            name              TEXT NOT NULL,
            nick              TEXT,
            notes             TEXT,
            last_message_uuid TEXT,
            last_seen_at      INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_name ON users (name);
    """

    def upsert_user(self, user_id: int, user_name: str, nick: str | None = None, notes: str | None = None,
                    last_message_uuid: str | None = None, last_seen_at: int | None = None) -> None:
        """Insert/update one user row. Passing None for notes/last_* keeps the stored value."""
        with self.connection:
            self.execute(
                """
                INSERT INTO users (id, name, nick, notes, last_message_uuid, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name              = excluded.name,
                                              nick              = excluded.nick,
                                              notes             = COALESCE(excluded.notes, users.notes),
                                              last_message_uuid = COALESCE(excluded.last_message_uuid, users.last_message_uuid),
                                              last_seen_at      = COALESCE(excluded.last_seen_at, users.last_seen_at)
                """,
                (user_id, user_name, nick, notes, last_message_uuid, last_seen_at),
            )

    def get_user_by_id(self, user_id: int) -> str | None:
        """Get a Discord user's name by their ID."""
        row = self.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
        return row[0] if row else None

    def get_user_by_name(self, user_name: str) -> int | None:
        """Get a Discord user's ID by username."""
        row = self.execute("SELECT id FROM users WHERE name = ?", (user_name,)).fetchone()
        return row[0] if row else None

    def clear_notes(self, user_id: int) -> None:
        with self.connection:
            self.execute("UPDATE users SET notes = NULL, last_message_uuid = NULL WHERE id = ?", (user_id,))

    def get_user_profile(self, user_id: int) -> UserProfile | None:
        row = self.execute(
            "SELECT id, name, nick, notes, last_message_uuid, last_seen_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return UserProfile(*row) if row else None


class ConversationDatabaseManager(DatabaseManager):
    """Conversation history persistence. The Discord channel ID is the conversation ID."""

    schema = """
        CREATE TABLE IF NOT EXISTS conversations
        (
            id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS messages
        (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL,
            author_id       INTEGER,
            author          TEXT    NOT NULL,
            nick            TEXT,
            reply_to        INTEGER,
            content         TEXT    NOT NULL,
            timestamp       INTEGER NOT NULL,
            uuid            TEXT    NOT NULL,
            UNIQUE (uuid) ON CONFLICT REPLACE,
            FOREIGN KEY (conversation_id) REFERENCES conversations (id) ON DELETE CASCADE,
            FOREIGN KEY (reply_to) REFERENCES messages (id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_conversation_timestamp ON messages (conversation_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_messages_author_id ON messages (author_id);
        CREATE TABLE IF NOT EXISTS attachments
        (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER NOT NULL,
            type       TEXT    NOT NULL,
            filename   TEXT    NOT NULL,
            url        TEXT,
            data       BLOB,
            FOREIGN KEY (message_id) REFERENCES messages (id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS moderations
        (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id             INTEGER NOT NULL,
            flagged                BOOLEAN NOT NULL,
            moderated              BOOLEAN NOT NULL,
            harassment             BOOLEAN NOT NULL,
            harassment_threatening BOOLEAN NOT NULL,
            sexual                 BOOLEAN NOT NULL,
            hate                   BOOLEAN NOT NULL,
            hate_threatening       BOOLEAN NOT NULL,
            illicit                BOOLEAN NOT NULL,
            illicit_violent        BOOLEAN NOT NULL,
            self_harm_intent       BOOLEAN NOT NULL,
            self_harm_instruction  BOOLEAN NOT NULL,
            self_harm              BOOLEAN NOT NULL,
            sexual_minors          BOOLEAN NOT NULL,
            violence               BOOLEAN NOT NULL,
            violence_graphic       BOOLEAN NOT NULL,
            banned_word            TEXT,
            FOREIGN KEY (message_id) REFERENCES messages (id) ON DELETE CASCADE
        );
    """

    def __init__(self, db_path: str, users_manager: UsersDatabaseManager) -> None:
        super().__init__(db_path)
        self.users_manager = users_manager

    # --- loading ---

    def _load_message(self, message_id: int | None, _seen: frozenset = frozenset()) -> Message | None:
        """Load one message, plus the chain of messages it replies to."""
        if message_id is None or message_id in _seen:
            return None
        row = self.execute(
            "SELECT author_id, author, nick, content, timestamp, uuid, reply_to FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if not row:
            return None
        author_id, author, nick, content, timestamp, uuid_value, reply_to = row

        if author == BOT_NAME:
            message = AntonMessage(content=content)
        else:
            message = Message(content, author=Person(author, nick, str(author_id) if author_id else None))
        message.uuid = uuid_value
        message.timestamp = timestamp
        message.reference = self._load_message(reply_to, _seen | {message_id})

        for type_name, filename, url, data in self.execute(
                "SELECT type, filename, url, data FROM attachments WHERE message_id = ?", (message_id,)):
            if type_name in ATTACHMENT_TYPES:
                message.attachments.append(ATTACHMENT_TYPES[type_name](filename=filename, data=data, url=url))
            else:
                MAIN_LOG.log(Error(f"Unknown attachment type: {type_name}"))

        moderation_row = self.execute(
            f"SELECT {', '.join(MODERATION_COLUMNS)} FROM moderations WHERE message_id = ?", (message_id,)
        ).fetchone()
        if moderation_row:
            message.moderation = _moderation_from_row(moderation_row)
        return message

    def load_conversation(self, channel_id: int) -> Conversation:
        rows = self.execute(
            "SELECT id FROM messages WHERE conversation_id = ? ORDER BY timestamp", (channel_id,)
        ).fetchall()
        conversation = Conversation()
        for (message_id,) in rows:
            conversation.add_message(self._load_message(message_id))
        MAIN_LOG.log(Info(f"Conversation loaded for channel {channel_id} ({len(rows)} messages)"))
        return conversation

    # --- saving ---

    def save_conversation(self, channel_id: int, conversation: Conversation) -> None:
        """Replace the stored conversation for a channel with the given one."""
        latest_by_author: dict[int, Message] = {}
        try:
            with self.connection:  # one transaction: commit on success, roll back on error
                self.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (channel_id,))
                # attachments and moderations go with their messages (ON DELETE CASCADE)
                self.execute("DELETE FROM messages WHERE conversation_id = ?", (channel_id,))

                uuid_to_id: dict[str, int] = {}
                for message in conversation.messages:
                    author_id = self._author_id(message)
                    if author_id is not None:
                        latest_by_author[author_id] = message  # messages are sorted, so the last one wins

                    message_id = self.execute(
                        """
                        INSERT INTO messages (conversation_id, author_id, author, nick, content, timestamp, uuid)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (channel_id, author_id, message.author.name, message.author.nick,
                         message.content, int(message.timestamp), message.uuid),
                    ).lastrowid
                    uuid_to_id[message.uuid] = message_id

                    for attachment in message.attachments:
                        self.execute(
                            "INSERT INTO attachments (message_id, type, filename, url, data) VALUES (?, ?, ?, ?, ?)",
                            (message_id, type(attachment).__name__, attachment.filename, attachment.url,
                             attachment.data),
                        )

                    moderation = message.moderation
                    self.execute(
                        f"""
                        INSERT INTO moderations (message_id, {', '.join(MODERATION_COLUMNS)})
                        VALUES ({', '.join('?' * (len(MODERATION_COLUMNS) + 1))})
                        """,
                        (message_id, int(moderation.flagged), int(moderation.moderated),
                         *(int(name in moderation.categories) for name, _, _ in MODERATION_CATEGORIES),
                         moderation.banned_word),
                    )

                # link replies now that every message has a row id
                for message in conversation.messages:
                    reply_to = message.reference and uuid_to_id.get(message.reference.uuid)
                    if reply_to:
                        self.execute("UPDATE messages SET reply_to = ? WHERE id = ?",
                                     (reply_to, uuid_to_id[message.uuid]))
        except sqlite3.Error as e:
            MAIN_LOG.log(Error(f"Error saving conversation: {e}"))
            raise

        for author_id, message in latest_by_author.items():
            self.users_manager.upsert_user(author_id, message.author.name, message.author.nick,
                                           last_seen_at=int(message.timestamp))
        MAIN_LOG.log(Info(f"Conversation saved for channel {channel_id}"))

    @staticmethod
    def _author_id(message: Message) -> int | None:
        """The author's Discord ID, or None for the bot / authors without a real ID."""
        if isinstance(message, AntonMessage) or not str(message.author.id).isdigit():
            return None
        return int(message.author.id)

    def delete_conversation(self, channel_id: int) -> None:
        with self.connection:
            self.execute("DELETE FROM conversations WHERE id = ?", (channel_id,))  # cascades to everything else
        MAIN_LOG.log(Info(f"Conversation deleted for channel {channel_id}"))

    # --- per-user history ---

    def get_all_message_history_for_user(self, user_id: int) -> list[UserMessageHistoryEntry]:
        """Return all persisted conversation messages authored by one user ID."""
        rows = self.execute(
            """
            SELECT id, conversation_id, uuid, content, timestamp, author, nick
            FROM messages
            WHERE author_id = ?
            ORDER BY timestamp
            """,
            (user_id,),
        )
        return [UserMessageHistoryEntry(*row) for row in rows]

    def get_all_moderation_history_for_user(self, user_id: int) -> list[UserModerationHistoryEntry]:
        """Return moderation records for every persisted message authored by one user ID."""
        rows = self.execute(
            f"""
            SELECT m.id, m.conversation_id, m.uuid, m.timestamp, {', '.join('md.' + c for c in MODERATION_COLUMNS)}
            FROM messages m
                     INNER JOIN moderations md ON md.message_id = m.id
            WHERE m.author_id = ?
            ORDER BY m.timestamp
            """,
            (user_id,),
        )
        return [UserModerationHistoryEntry(*row[:4], moderation=_moderation_from_row(row[4:])) for row in rows]

    def get_user_history(self, user_id: int) -> UserHistoryBundle:
        """Return profile + full message/moderation history for one user ID."""
        return UserHistoryBundle(
            profile=self.users_manager.get_user_profile(user_id),
            messages=self.get_all_message_history_for_user(user_id),
            moderations=self.get_all_moderation_history_for_user(user_id),
        )


OWN_TASKS = 0  # user and channel ID of the tasks that belong to DOA herself
ALONE = 0  # scope ID of what she does on her own time

_ANY = object()  # "don't filter on this", where None already means something


class MemoryDatabaseManager(DatabaseManager):
    """Long-term memory: facts, points, and things to do later.

    Facts and points belong to a scope (the server, or the channel for DMs) and never leave it.
    """

    schema = """
             CREATE TABLE IF NOT EXISTS facts
             (
                 id
                 INTEGER
                 PRIMARY
                 KEY
                 AUTOINCREMENT,
                 scope_id
                 INTEGER
                 NOT
                 NULL,
                 subject_id
                 INTEGER,
                 subject_name
                 TEXT,
                 content
                 TEXT
                 NOT
                 NULL,
                 added_by
                 INTEGER
                 NOT
                 NULL,
                 added_by_name
                 TEXT
                 NOT
                 NULL,
                 created_at
                 INTEGER
                 NOT
                 NULL
             );
             CREATE INDEX IF NOT EXISTS idx_facts_scope_subject ON facts (scope_id, subject_id);
             CREATE TABLE IF NOT EXISTS points
             (
                 id
                 INTEGER
                 PRIMARY
                 KEY
                 AUTOINCREMENT,
                 scope_id
                 INTEGER
                 NOT
                 NULL,
                 user_id
                 INTEGER
                 NOT
                 NULL,
                 user_name
                 TEXT
                 NOT
                 NULL,
                 category
                 TEXT
                 NOT
                 NULL,
                 amount
                 INTEGER
                 NOT
                 NULL,
                 reason
                 TEXT,
                 created_at
                 INTEGER
                 NOT
                 NULL
             );
             CREATE INDEX IF NOT EXISTS idx_points_scope ON points (scope_id, category, user_id);
             CREATE TABLE IF NOT EXISTS tasks
             (
                 id
                 INTEGER
                 PRIMARY
                 KEY
                 AUTOINCREMENT,
                 channel_id
                 INTEGER
                 NOT
                 NULL,
                 user_id
                 INTEGER
                 NOT
                 NULL,
                 action
                 TEXT
                 NOT
                 NULL,
                 text
                 TEXT
                 NOT
                 NULL,
                 due_at
                 REAL
                 NOT
                 NULL,
                 repeat
                 TEXT
                 NOT
                 NULL,
                 timezone
                 TEXT,
                 attempts
                 INTEGER
                 NOT
                 NULL
                 DEFAULT
                 0,
                 retry_at
                 REAL
             );
             CREATE TABLE IF NOT EXISTS diary
             (
                 id
                 INTEGER
                 PRIMARY
                 KEY
                 AUTOINCREMENT,
                 scope_id
                 INTEGER
                 NOT
                 NULL,
                 content
                 TEXT
                 NOT
                 NULL,
                 created_at
                 INTEGER
                 NOT
                 NULL,
                 people
                 TEXT
                 NOT
                 NULL
                 DEFAULT
                 '[]'
             );
             CREATE TABLE IF NOT EXISTS people
             (
                 user_id
                 INTEGER
                 PRIMARY
                 KEY,
                 dm_warned
                 INTEGER
                 NOT
                 NULL
                 DEFAULT
                 0,
                 opted_out
                 INTEGER
                 NOT
                 NULL
                 DEFAULT
                 0,
                 forgotten_at
                 INTEGER
                 NOT
                 NULL
                 DEFAULT
                 0
             );
             CREATE TABLE IF NOT EXISTS places
             (
                 id
                 INTEGER
                 PRIMARY
                 KEY
                 AUTOINCREMENT,
                 channel_id
                 INTEGER
                 NOT
                 NULL
                 UNIQUE,
                 guild_id
                 INTEGER,
                 approved_by
                 INTEGER
                 NOT
                 NULL,
                 last_visit_at
                 REAL
             );
             CREATE TABLE IF NOT EXISTS state
             (
                 key
                 TEXT
                 PRIMARY
                 KEY,
                 value
                 TEXT
                 NOT
                 NULL
             );
             PRAGMA
             secure_delete = ON; \
             """

    # --- facts ---

    _FACT_COLUMNS = "id, scope_id, subject_id, subject_name, content, added_by, added_by_name, created_at"

    def add_fact(self, scope_id: int, subject_id: int | None, subject_name: str | None, content: str,
                 added_by: int, added_by_name: str) -> Fact:
        """Save a fact. Saving the same one twice returns the existing one."""
        if subject_id is not None and self.is_opted_out(subject_id):
            raise ValueError("they asked you not to remember anything about them")
        existing = self.get_facts(scope_id, subject_id=subject_id)
        for fact in existing:
            if fact.content.lower() == content.lower():
                return fact
        if len(existing) >= config.MEMORY_MAX_FACTS_PER_SUBJECT:
            raise ValueError("too many facts about this already, forget an outdated one first")
        with self.connection:
            fact_id = self.execute(
                "INSERT INTO facts (scope_id, subject_id, subject_name, content, added_by, added_by_name, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope_id, subject_id, subject_name, content, added_by, added_by_name, int(time.time())),
            ).lastrowid
        return self.get_fact(fact_id)

    def get_fact(self, fact_id: int) -> Fact | None:
        row = self.execute(f"SELECT {self._FACT_COLUMNS} FROM facts WHERE id = ?", (fact_id,)).fetchone()
        return Fact(*row) if row else None

    def get_facts(self, scope_id: int, subject_id=_ANY, search: str | None = None, limit: int = -1) -> list[Fact]:
        """Facts of one scope, newest first. subject_id=None means facts about the place itself."""
        sql, params = f"SELECT {self._FACT_COLUMNS} FROM facts WHERE scope_id = ?", [scope_id]
        if subject_id is not _ANY:
            sql += " AND subject_id IS ?"
            params.append(subject_id)
        if search:
            sql += " AND instr(lower(content), lower(?))"
            params.append(search)
        rows = self.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit))
        return [Fact(*row) for row in rows]

    def delete_fact(self, fact_id: int) -> None:
        with self.connection:
            self.execute("DELETE FROM facts WHERE id = ?", (fact_id,))

    def delete_facts_about(self, user_id: int) -> int:
        """Forget everything about one user, in every scope. Returns how many facts that was."""
        with self.connection:
            return self.execute("DELETE FROM facts WHERE subject_id = ?", (user_id,)).rowcount

    def delete_facts_mentioning(self, name: str) -> int:
        """Forget facts (about anyone) that contain a name as a whole word."""
        ids = [(fact_id,) for fact_id, content in self.execute(
            "SELECT id, content FROM facts WHERE instr(lower(content), lower(?))", (name,))
               if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", content, re.IGNORECASE)]
        with self.connection:
            self.connection.executemany("DELETE FROM facts WHERE id = ?", ids)
        return len(ids)

    def merge_facts(self, facts: list[Fact], content: str, merged_by: int, merged_by_name: str) -> None:
        """Replace several facts about the same subject with one."""
        first = facts[0]
        tellers = {(fact.added_by, fact.added_by_name) for fact in facts}
        teller = tellers.pop() if len(tellers) == 1 else (merged_by, merged_by_name)
        with self.connection:
            self.connection.executemany("DELETE FROM facts WHERE id = ?", [(fact.id,) for fact in facts])
            self.execute(
                "INSERT INTO facts (scope_id, subject_id, subject_name, content, added_by, added_by_name, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (first.scope_id, first.subject_id, first.subject_name, content, *teller, int(time.time())))

    # --- people ---

    def _set_person(self, user_id: int, column: str, value: int) -> None:
        with self.connection:
            self.execute(f"INSERT INTO people (user_id, {column}) VALUES (?, ?) "
                         f"ON CONFLICT (user_id) DO UPDATE SET {column} = excluded.{column}", (user_id, value))

    def _get_person(self, user_id: int, column: str) -> int:
        row = self.execute(f"SELECT {column} FROM people WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else 0

    def was_dm_warned(self, user_id: int) -> bool:
        return bool(self._get_person(user_id, "dm_warned"))

    def set_dm_warned(self, user_id: int, warned: bool) -> None:
        self._set_person(user_id, "dm_warned", int(warned))

    def is_opted_out(self, user_id: int) -> bool:
        return bool(self._get_person(user_id, "opted_out"))

    def set_opted_out(self, user_id: int, opted_out: bool) -> None:
        self._set_person(user_id, "opted_out", int(opted_out))

    def forgotten_at(self, user_id: int) -> int:
        """Messages they wrote before this moment must never be indexed (again)."""
        return self._get_person(user_id, "forgotten_at")

    def mark_forgotten(self, user_id: int) -> None:
        self._set_person(user_id, "forgotten_at", int(time.time()) + 1)

    # --- diary ---

    def add_diary_entry(self, scope_id: int, content: str, people: list[int]) -> None:
        with self.connection:
            self.execute("INSERT INTO diary (scope_id, content, created_at, people) VALUES (?, ?, ?, ?)",
                         (scope_id, content, int(time.time()), json.dumps(people)))

    def get_diary(self, scope_ids: list[int] | None = None, since: float = 0, limit: int = 10) -> list[DiaryEntry]:
        """Newest entries first; scope_ids=None means the whole diary."""
        where = f"AND scope_id IN ({', '.join('?' * len(scope_ids))})" if scope_ids is not None else ""
        rows = self.execute(
            f"SELECT id, scope_id, content, created_at, people FROM diary WHERE created_at >= ? {where} ORDER BY id DESC LIMIT ?",
            (since, *(scope_ids or []), limit))
        return [DiaryEntry(*row[:4], people=json.loads(row[4])) for row in rows]

    def delete_diary_entries(self, ids: list[int]) -> None:
        with self.connection:
            self.connection.executemany("DELETE FROM diary WHERE id = ?", [(entry_id,) for entry_id in ids])

    # --- places she may talk in unprompted ---

    def add_place(self, channel_id: int, guild_id: int | None, approved_by: int) -> None:
        with self.connection:
            self.execute("INSERT OR IGNORE INTO places (channel_id, guild_id, approved_by) VALUES (?, ?, ?)",
                         (channel_id, guild_id, approved_by))

    def remove_place(self, channel_id: int) -> None:
        with self.connection:
            self.execute("DELETE FROM places WHERE channel_id = ?", (channel_id,))

    def get_places(self) -> list[Place]:
        return [Place(*row) for row in self.execute(
            "SELECT id, channel_id, guild_id, approved_by, last_visit_at FROM places ORDER BY id")]

    def mark_visited(self, place_id: int) -> None:
        with self.connection:
            self.execute("UPDATE places SET last_visit_at = ? WHERE id = ?", (time.time(), place_id))

    # --- small things to remember about herself ---

    def get_state(self, key: str, default: str = "") -> str:
        row = self.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self.connection:
            self.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value))

    # --- points ---

    def add_points(self, scope_id: int, user_id: int, user_name: str, category: str, amount: int,
                   reason: str | None) -> int:
        """Record a change in points and return the new total."""
        with self.connection:
            self.execute(
                "INSERT INTO points (scope_id, user_id, user_name, category, amount, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope_id, user_id, user_name, category, amount, reason, int(time.time())),
            )
        return self.execute("SELECT SUM(amount) FROM points WHERE scope_id = ? AND user_id = ? AND category = ?",
                            (scope_id, user_id, category)).fetchone()[0]

    def get_user_points(self, scope_id: int, user_id: int, category: str | None = None) -> dict:
        """One user's totals per category, and the latest changes."""
        where, params = "scope_id = ? AND user_id = ? AND (? IS NULL OR category = ?)", \
            (scope_id, user_id, category, category)
        totals = self.execute(f"SELECT category, SUM(amount) FROM points WHERE {where} GROUP BY category", params)
        recent = self.execute(
            f"SELECT category, amount, reason FROM points WHERE {where} ORDER BY id DESC LIMIT 10", params)
        return {
            "totals": dict(totals.fetchall()),
            "latest_changes": [dict(zip(("category", "amount", "reason"), row)) for row in recent],
        }

    def get_leaderboards(self, scope_id: int, category: str | None = None, top: int = 10) -> dict[str, list[dict]]:
        """The highest totals of each category."""
        # SQLite takes the bare user_name column from the row with MAX(id): the latest known name
        rows = self.execute(
            """
            SELECT category, user_name, SUM(amount) AS total, MAX(id)
            FROM points
            WHERE scope_id = ?
              AND (? IS NULL OR category = ?)
            GROUP BY category, user_id
            ORDER BY category, total DESC
            """,
            (scope_id, category, category),
        )
        boards: dict[str, list[dict]] = {}
        for category_name, user_name, total, _ in rows:
            board = boards.setdefault(category_name, [])
            if len(board) < top:
                board.append({"username": user_name, "total": total})
        return boards

    # --- scheduled tasks ---

    _TASK_COLUMNS = "id, channel_id, user_id, action, text, due_at, repeat, timezone, attempts"

    def _tasks(self, where: str, params: tuple) -> list[ScheduledTask]:
        rows = self.execute(f"SELECT {self._TASK_COLUMNS} FROM tasks WHERE {where} ORDER BY due_at", params)
        return [ScheduledTask(*row) for row in rows]

    def add_task(self, channel_id: int, user_id: int, action: str, text: str, due_at: float, repeat: str,
                 timezone: str | None) -> ScheduledTask:
        with self.connection:
            task_id = self.execute(
                "INSERT INTO tasks (channel_id, user_id, action, text, due_at, repeat, timezone) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (channel_id, user_id, action, text, due_at, repeat, timezone),
            ).lastrowid
        return self.get_task(task_id)

    def get_task(self, task_id: int) -> ScheduledTask | None:
        return next(iter(self._tasks("id = ?", (task_id,))), None)

    def get_tasks(self, channel_id: int, user_id: int) -> list[ScheduledTask]:
        return self._tasks("channel_id = ? AND user_id = ?", (channel_id, user_id))

    def count_tasks(self, user_id: int) -> int:
        return self.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ?", (user_id,)).fetchone()[0]

    def due_tasks(self, now: float) -> list[ScheduledTask]:
        return self._tasks("COALESCE(retry_at, due_at) <= ?", (now,))

    def retry_task(self, task_id: int, retry_at: float) -> None:
        """Try again later, without losing the time it was meant for (repeats are counted from that)."""
        with self.connection:
            self.execute("UPDATE tasks SET attempts = attempts + 1, retry_at = ? WHERE id = ?", (retry_at, task_id))

    def reschedule_task(self, task_id: int, due_at: float) -> None:
        with self.connection:
            self.execute("UPDATE tasks SET due_at = ?, attempts = 0, retry_at = NULL WHERE id = ?", (due_at, task_id))

    def delete_task(self, task_id: int) -> None:
        with self.connection:
            self.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


class RecallDatabaseManager(DatabaseManager):
    """Total recall: a full-text index of the messages DOA could see. What may be *shown* to whom is
    decided in recall.py, every query here takes the channels it may look in."""

    schema = """
        PRAGMA secure_delete = ON;
        CREATE TABLE IF NOT EXISTS messages
        (
            message_id  INTEGER PRIMARY KEY,
            channel_id  INTEGER NOT NULL,
            parent_id   INTEGER,
            guild_id    INTEGER,
            dm_user_id  INTEGER,
            author_id   INTEGER NOT NULL,
            author_name TEXT    NOT NULL,
            content     TEXT    NOT NULL,
            created_at  INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages (channel_id, message_id);
        CREATE INDEX IF NOT EXISTS idx_messages_guild ON messages (guild_id, message_id);
        CREATE INDEX IF NOT EXISTS idx_messages_author ON messages (author_id);
        CREATE INDEX IF NOT EXISTS idx_messages_dm_user ON messages (dm_user_id);
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
            USING fts5(content, content='messages', content_rowid='message_id', tokenize='porter unicode61');
        CREATE TRIGGER IF NOT EXISTS messages_added AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, content) VALUES (new.message_id, new.content);
        END;
        CREATE TRIGGER IF NOT EXISTS messages_removed AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.message_id, old.content);
        END;
        CREATE TRIGGER IF NOT EXISTS messages_edited AFTER UPDATE OF content ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.message_id, old.content);
            INSERT INTO messages_fts(rowid, content) VALUES (new.message_id, new.content);
        END;
        CREATE TABLE IF NOT EXISTS guilds
        (
            guild_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS cursors
        (
            channel_id INTEGER PRIMARY KEY,
            guild_id   INTEGER NOT NULL,
            last_id    INTEGER NOT NULL
        );
    """

    _COLUMNS = ("message_id, channel_id, parent_id, guild_id, dm_user_id, author_id, author_name, messages.content, "
                "created_at")

    def __init__(self, db_path: str) -> None:
        super().__init__(db_path)
        if sqlite3.sqlite_version_info >= (3, 42):  # older ones (Raspberry Pi OS 12) don't know this setting
            with self.connection:  # really remove deleted words from the search index, instead of just hiding them
                self.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('secure-delete', 1)")

    # --- which servers, and how far each channel has been read ---

    def is_enabled(self, guild_id: int) -> bool:
        return self.execute("SELECT 1 FROM guilds WHERE guild_id = ?", (guild_id,)).fetchone() is not None

    def enable_guild(self, guild_id: int) -> None:
        with self.connection:
            self.execute("INSERT OR IGNORE INTO guilds (guild_id) VALUES (?)", (guild_id,))

    def disable_guild(self, guild_id: int) -> None:
        """Stop indexing a server and delete everything from it."""
        with self.connection:
            for table in ("guilds", "cursors", "messages"):
                self.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,))

    def get_cursor(self, channel_id: int) -> int | None:
        row = self.execute("SELECT last_id FROM cursors WHERE channel_id = ?", (channel_id,)).fetchone()
        return row[0] if row else None

    def set_cursor(self, channel_id: int, guild_id: int, last_id: int) -> None:
        with self.connection:
            self.execute("INSERT OR REPLACE INTO cursors (channel_id, guild_id, last_id) VALUES (?, ?, ?)",
                         (channel_id, guild_id, last_id))

    # --- keeping the index in step with Discord ---

    def add(self, messages: list[IndexedMessage]) -> None:
        with self.connection:
            self.connection.executemany(
                "INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(m.message_id, m.channel_id, m.parent_id, m.guild_id, m.dm_user_id, m.author_id, m.author_name,
                  m.content, m.created_at) for m in messages])

    def update(self, message_id: int, content: str) -> None:
        with self.connection:
            self.execute("UPDATE messages SET content = ? WHERE message_id = ? AND content != ?",
                         (content, message_id, content))

    def delete(self, message_ids: list[int]) -> None:
        with self.connection:
            self.connection.executemany("DELETE FROM messages WHERE message_id = ?", [(i,) for i in message_ids])

    def delete_channel(self, channel_id: int) -> None:
        with self.connection:
            self.execute("DELETE FROM messages WHERE channel_id = ? OR parent_id = ?", (channel_id, channel_id))

    def delete_person(self, user_id: int) -> int:
        """Delete everything they wrote, and both sides of their DMs. Returns how many messages that was."""
        with self.connection:
            return self.execute("DELETE FROM messages WHERE author_id = ? OR dm_user_id = ?",
                                (user_id, user_id)).rowcount

    # --- reading ---

    def known_names(self, user_id: int) -> set[str]:
        return {name for (name,) in self.execute(
            "SELECT DISTINCT author_name FROM messages WHERE author_id = ?", (user_id,))}

    def count_by(self, user_id: int) -> int:
        return self.execute("SELECT COUNT(*) FROM messages WHERE author_id = ?", (user_id,)).fetchone()[0]

    def dm_user_of(self, channel_id: int) -> int | None:
        row = self.execute("SELECT dm_user_id FROM messages WHERE channel_id = ? LIMIT 1", (channel_id,)).fetchone()
        return row[0] if row else None

    def channels_of_guild(self, guild_id: int) -> list[tuple[int, int | None]]:
        """(channel_id, parent_id) of every channel with indexed messages."""
        return self.execute("SELECT DISTINCT channel_id, parent_id FROM messages WHERE guild_id = ?",
                            (guild_id,)).fetchall()

    def dm_channels_of(self, user_id: int) -> list[int]:
        return [row[0] for row in self.execute(
            "SELECT DISTINCT channel_id FROM messages WHERE dm_user_id = ?", (user_id,))]

    def get(self, message_id: int) -> IndexedMessage | None:
        row = self.execute(f"SELECT {self._COLUMNS} FROM messages WHERE message_id = ?", (message_id,)).fetchone()
        return IndexedMessage(*row) if row else None

    def around(self, message: IndexedMessage, count: int) -> list[IndexedMessage]:
        """The messages before and after one, oldest first, including itself."""
        before = self.execute(f"SELECT {self._COLUMNS} FROM messages WHERE channel_id = ? AND message_id <= ? "
                              f"ORDER BY message_id DESC LIMIT ?",
                              (message.channel_id, message.message_id, count + 1)).fetchall()
        after = self.execute(f"SELECT {self._COLUMNS} FROM messages WHERE channel_id = ? AND message_id > ? "
                             f"ORDER BY message_id LIMIT ?",
                             (message.channel_id, message.message_id, count)).fetchall()
        return [IndexedMessage(*row) for row in before[::-1] + after]

    def newest(self, channel_ids: list[int], after_id: int, since: float, limit: int) -> list[IndexedMessage]:
        """The newest messages of some channels, oldest first."""
        rows = self.execute(
            f"SELECT {self._COLUMNS} FROM messages WHERE channel_id IN (SELECT value FROM json_each(?)) "
            f"AND message_id > ? AND created_at >= ? ORDER BY message_id DESC LIMIT ?",
            (json.dumps(channel_ids), after_id, since, limit)).fetchall()
        return [IndexedMessage(*row) for row in rows[::-1]]

    def active_places(self, since: float) -> list[tuple[int | None, int | None]]:
        """(guild_id, DM channel_id) with recent messages, busiest first; one of the two is None."""
        return self.execute(
            "SELECT guild_id, CASE WHEN guild_id IS NULL THEN channel_id END AS dm FROM messages "
            "WHERE created_at >= ? GROUP BY guild_id, dm ORDER BY COUNT(*) DESC", (since,)).fetchall()

    def search(self, words: list[str], channel_ids: list[int], author_id: int | None = None,
               author_name: str | None = None, after: float | None = None, before: float | None = None,
               limit: int = 15) -> list[IndexedMessage]:
        """Messages with all of the words (or any of them, if none have all), best match first. Without
        words: the newest messages that fit the other filters."""
        where, params = ["channel_id IN (SELECT value FROM json_each(?))"], [json.dumps(channel_ids)]
        for condition, value in (("author_id = ?", author_id), ("author_name = ? COLLATE NOCASE", author_name),
                                 ("created_at >= ?", after), ("created_at < ?", before)):
            if value is not None:
                where.append(condition)
                params.append(value)
        if not words:
            rows = self.execute(f"SELECT {self._COLUMNS} FROM messages WHERE {' AND '.join(where)} "
                                f"ORDER BY message_id DESC LIMIT ?", (*params, limit)).fetchall()
            return [IndexedMessage(*row) for row in rows]
        quoted = ['"' + word.replace('"', '""') + '"' for word in words]  # quoted = no FTS query syntax
        for joiner in (" AND ", " OR "):
            rows = self.execute(
                f"SELECT {self._COLUMNS} FROM messages_fts JOIN messages ON message_id = messages_fts.rowid "
                f"WHERE messages_fts MATCH ? AND {' AND '.join(where)} ORDER BY bm25(messages_fts) LIMIT ?",
                (joiner.join(quoted), *params, limit)).fetchall()
            if rows:
                break
        return [IndexedMessage(*row) for row in rows]


users_db = UsersDatabaseManager(config.USERS_DATABASE_FILE)
conversations_db = ConversationDatabaseManager(config.DATABASE_FILE, users_manager=users_db)
memory_db = MemoryDatabaseManager(config.MEMORY_DATABASE_FILE)
recall_db = RecallDatabaseManager(config.RECALL_DATABASE_FILE)

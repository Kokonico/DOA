"""SQLite persistence for Daughter of Anton.

`users_db` (users.db) is the identity/profile store; `conversations_db` (DOA.db) holds one
conversation per Discord channel. Both are only ever used from the bot's event-loop thread.
"""

import sqlite3

import config
from classes import (
    ATTACHMENT_TYPES,
    MODERATION_CATEGORIES,
    AntonMessage,
    Conversation,
    Message,
    ModerationResult,
    Person,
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


users_db = UsersDatabaseManager(config.USERS_DATABASE_FILE)
conversations_db = ConversationDatabaseManager(config.DATABASE_FILE, users_manager=users_db)

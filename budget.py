"""What DOA has spent today. The API has a daily limit but no way to ask how much of it is left, so every
reply's reported cost is added up here. Only her own spending is known, not that of other apps on the account."""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import config


class Ledger:
    """Costs per (UTC) day. Model and search requests run in worker threads, hence the lock."""

    def __init__(self, db_path: str) -> None:
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(db_path, check_same_thread=False)
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS spending (day TEXT NOT NULL, kind TEXT NOT NULL, requests INTEGER NOT NULL, "
            "dollars REAL NOT NULL, refused INTEGER NOT NULL, PRIMARY KEY (day, kind))")

    def record(self, kind: str, dollars: float | None, refused: bool = False) -> None:
        """Add one request. refused = the API turned it down because the daily limit couldn't cover it."""
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO spending VALUES (?, ?, 1, ?, ?) ON CONFLICT (day, kind) DO UPDATE SET "
                "requests = requests + 1, dollars = dollars + excluded.dollars, refused = refused + excluded.refused",
                (self._today(), kind, dollars or 0.0, int(refused)))

    def spent_today(self) -> dict[str, dict]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT kind, requests, dollars, refused FROM spending WHERE day = ?", (self._today(),)).fetchall()
        return {kind: {"requests": requests, "dollars": round(dollars, 4), "refused": refused}
                for kind, requests, dollars, refused in rows}

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


ledger = Ledger(config.BUDGET_DATABASE_FILE)


def left_today() -> float:
    """Roughly how many dollars are left until the daily limit resets."""
    return max(0.0, config.DAILY_BUDGET_DOLLARS - sum(kind["dollars"] for kind in ledger.spent_today().values()))


def can_afford(job: str) -> bool:
    """Whether she should do this on top of answering people: it's free, or enough is left for replies anyway."""
    return config.MODELS[config.JOBS[job]]["local"] or left_today() > config.BUDGET_RESERVED_FOR_REPLIES


def summary() -> dict:
    now = datetime.now(timezone.utc)
    reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "daily_limit_dollars": config.DAILY_BUDGET_DOLLARS,
        "left_today_dollars": round(left_today(), 4),
        "spent_today": ledger.spent_today(),
        "resets_in_minutes": int((reset - now).total_seconds() // 60),
        "kept_for_replies_dollars": config.BUDGET_RESERVED_FOR_REPLIES,
        "models": {tier: model["name"] + (" (local, free)" if model["local"] else "")
                   for tier, model in config.MODELS.items()},
        "note": "An estimate from your own requests; other apps on the same account aren't counted.",
    }

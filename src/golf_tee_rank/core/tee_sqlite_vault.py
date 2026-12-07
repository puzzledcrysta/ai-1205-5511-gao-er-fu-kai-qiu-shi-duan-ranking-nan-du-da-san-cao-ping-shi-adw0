from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any


class GolfTeeFault(RuntimeError):
    """Domain fault raised across golf tee ranking subsystems."""


class VersionConflictFault(GolfTeeFault):
    """Raised when optimistic epoch check rejects a stale config mutation."""


class CorruptTeeSlotFault(GolfTeeFault):
    """Raised when incoming tee slot records contain malformed or non-finite values."""


def sha256_canonical(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_json_dict(file_path: Path | str) -> dict[str, Any]:
    path_obj = Path(file_path)
    content = path_obj.read_text(encoding="utf-8")
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise CorruptTeeSlotFault(f"JSON root must be dict in {path_obj}")
    return parsed


def write_json_atomic(destination: Path | str, data: dict[str, Any]) -> Path:
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_suffix(f".{os.getpid()}.staging")
    serialized = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
    fd = os.open(str(staging), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, (serialized + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(staging, dest)
    return dest


class TeeVaultStore:
    """Explicit-connection SQLite WAL store for golf course epochs and rerank ledgers."""

    def __init__(self, sqlite_file: Path | str) -> None:
        self.sqlite_file = Path(sqlite_file)
        self.sqlite_file.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.sqlite_file), timeout=12.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_tables(self) -> None:
        conn = self.open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tee_config_epochs (
                    course_id TEXT NOT NULL,
                    epoch_num INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    author_tag TEXT NOT NULL,
                    active_flag INTEGER NOT NULL DEFAULT 0,
                    recorded_ts INTEGER NOT NULL,
                    PRIMARY KEY (course_id, epoch_num)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tee_rerank_ledger_rows (
                    ledger_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    sheet_id TEXT NOT NULL,
                    course_id TEXT NOT NULL,
                    epoch_num INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    bucket_status TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    ordered_tees_json TEXT NOT NULL,
                    recorded_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def query_journal_mode(self) -> str:
        conn = self.open_conn()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

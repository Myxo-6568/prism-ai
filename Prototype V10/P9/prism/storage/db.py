"""SQLite database setup and forward-only schema migrations."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from PyQt6.QtCore import QStandardPaths

import threading
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QStandardPaths

CURRENT_SCHEMA_VERSION = 4
_PATH_LOCKS: dict[Path, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for_path(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved] = lock
        return lock


def default_app_data_dir() -> Path:
    """Return Prism's OS app-data directory even when running without a GUI."""
    if not QCoreApplication.organizationName():
        QCoreApplication.setOrganizationName("Prism")
    if not QCoreApplication.applicationName():
        QCoreApplication.setApplicationName("Prism")
    data_dir = Path(
        QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation
        )
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


class Database:
    """Provide initialized SQLite connections for Prism's app-data database."""

    def __init__(self, path: str | Path | None = None):
        if path is None:
            data_dir = default_app_data_dir()
            path = data_dir / "prism.sqlite3"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        """Open a configured connection with foreign keys and busy timeout enabled."""
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize in-process writes and run an IMMEDIATE transaction."""
        with _lock_for_path(self.path):
            connection = self.connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    def initialize(self) -> None:
        """Create the schema and apply any pending forward migrations."""
        with closing(self.connect()) as probe:
            try:
                row = probe.execute(
                    "SELECT version FROM schema_version WHERE id = 1"
                ).fetchone()
                if row is not None and (
                    (
                        int(row["version"]) == CURRENT_SCHEMA_VERSION
                        and self._supports_older_application(probe)
                    )
                    or (
                        int(row["version"]) > CURRENT_SCHEMA_VERSION
                        and self._supports_older_application(probe)
                    )
                ):
                    return
            except sqlite3.OperationalError:
                pass

        with _lock_for_path(self.path):
            with closing(self.connect()) as wal_conn:
                mode_row = wal_conn.execute("PRAGMA journal_mode").fetchone()
                if mode_row is None or str(mode_row[0]).lower() != "wal":
                    wal_conn.execute("PRAGMA journal_mode = WAL")

            with self.write_transaction() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_version (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        version INTEGER NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_version (id, version) VALUES (1, 0)"
                )
                row = connection.execute(
                    "SELECT version FROM schema_version WHERE id = 1"
                ).fetchone()
                version = int(row["version"])
                while version < CURRENT_SCHEMA_VERSION:
                    next_version = version + 1
                    self._apply_migration(connection, next_version)
                    connection.execute(
                        "UPDATE schema_version SET version = ? WHERE id = 1",
                        (next_version,),
                    )
                    version = next_version
                if version > CURRENT_SCHEMA_VERSION:
                    if not self._supports_older_application(connection):
                        raise RuntimeError(
                            f"Database schema {version} is newer than supported schema "
                            f"{CURRENT_SCHEMA_VERSION} and is not backward-compatible."
                        )
                else:
                    self._ensure_current_schema(connection)

    @staticmethod
    def _supports_older_application(connection: sqlite3.Connection) -> bool:
        """Allow newer additive schemas when this app's required columns remain."""
        required_columns = {
            "distillations": {
                "id", "created_at", "title", "mode", "markdown", "html",
            },
            "distillation_sources": {"id", "distillation_id", "url", "title"},
            "spectrums": {
                "id", "created_at", "updated_at", "title", "source_url",
            },
            "spectrum_blocks": {
                "id", "spectrum_id", "position", "kind", "content", "source_url",
            },
            "spectrum_annotations": {
                "id", "spectrum_id", "block_id", "data_json",
            },
            "chat_messages": {
                "id", "spectrum_id", "role", "content", "image_paths_json",
                "created_at",
            },
            "settings": {"key", "value"},
            "sync_manifest": {
                "entity_type", "entity_key", "s3_key", "local_hash",
                "remote_hash", "s3_etag", "last_synced_at",
            },
            "sync_tombstones": {
                "id", "entity_type", "entity_key", "s3_key", "deleted_at",
            },
            "synced_files": {
                "relative_path", "sha256", "size_bytes", "s3_key",
                "s3_etag", "updated_at",
            },
            "sync_diff_log": {
                "id", "recorded_at", "user_id", "entity_type", "entity_key",
                "s3_key", "diff_kind", "action_taken", "local_hash",
                "remote_hash", "details_json",
            },
            "browsing_history": {
                "id", "sync_id", "username", "url", "title", "visited_at",
                "visit_count", "updated_at",
            },
        }
        for table, required in required_columns.items():
            columns = list(connection.execute(f'PRAGMA table_info("{table}")'))
            names = {column["name"] for column in columns}
            if not required.issubset(names):
                return False
            for column in columns:
                if (
                    column["name"] not in required
                    and column["notnull"]
                    and column["dflt_value"] is None
                    and not (column["type"].upper() == "INTEGER" and column["pk"])
                ):
                    return False
        return True

    @staticmethod
    def _ensure_current_schema(connection: sqlite3.Connection) -> None:
        """Repair missing additive tables/columns without resetting stored data."""
        Database._apply_migration_v1(connection)
        Database._apply_migration_v2(connection)
        Database._apply_migration_v3(connection)
        Database._apply_migration_v4(connection)

    @staticmethod
    def _apply_migration(connection: sqlite3.Connection, version: int) -> None:
        """Apply one versioned schema migration."""
        if version == 1:
            Database._apply_migration_v1(connection)
            return
        if version == 2:
            Database._apply_migration_v2(connection)
            return
        if version == 3:
            Database._apply_migration_v3(connection)
            return
        if version == 4:
            Database._apply_migration_v4(connection)
            return
        raise RuntimeError(f"No database migration is defined for version {version}.")

    @staticmethod
    def _apply_migration_v1(connection: sqlite3.Connection) -> None:
        """Create the initial Prism v1 tables."""
        statements = (
            """
            CREATE TABLE IF NOT EXISTS distillations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                title TEXT NOT NULL,
                mode TEXT NOT NULL,
                markdown TEXT NOT NULL,
                html TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS distillation_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                distillation_id INTEGER NOT NULL
                    REFERENCES distillations(id) ON DELETE CASCADE,
                url TEXT NOT NULL,
                title TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spectrums (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                title TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spectrum_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spectrum_id INTEGER NOT NULL
                    REFERENCES spectrums(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('text', 'image', 'quote', 'heading')),
                content TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS spectrum_annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spectrum_id INTEGER NOT NULL
                    REFERENCES spectrums(id) ON DELETE CASCADE,
                block_id INTEGER REFERENCES spectrum_blocks(id) ON DELETE SET NULL,
                data_json TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                spectrum_id INTEGER REFERENCES spectrums(id) ON DELETE SET NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                image_paths_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)

    @staticmethod
    def _apply_migration_v2(connection: sqlite3.Connection) -> None:
        """Add sync identifiers, timestamps, and S3 sync tracking tables."""
        alter_columns = (
            ("distillations", "sync_id", "TEXT"),
            ("distillations", "updated_at", "TEXT"),
            ("spectrums", "sync_id", "TEXT"),
            ("spectrum_blocks", "sync_id", "TEXT"),
            ("chat_messages", "sync_id", "TEXT"),
            ("settings", "updated_at", "TEXT"),
        )
        for table, column, col_type in alter_columns:
            existing_cols = {
                row["name"]
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in existing_cols:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"
                )

        connection.execute(
            "UPDATE distillations SET updated_at = created_at WHERE updated_at IS NULL"
        )
        connection.execute(
            "UPDATE settings SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL"
        )

        for table in ("distillations", "spectrums", "spectrum_blocks", "chat_messages"):
            rows = connection.execute(
                f"SELECT id FROM {table} WHERE sync_id IS NULL OR sync_id = ''"
            ).fetchall()
            for row in rows:
                connection.execute(
                    f"UPDATE {table} SET sync_id = ? WHERE id = ?",
                    (uuid.uuid4().hex, int(row["id"])),
                )
            connection.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_sync_id "
                f"ON {table}(sync_id)"
            )

        sync_tables = (
            """
            CREATE TABLE IF NOT EXISTS sync_manifest (
                entity_type TEXT NOT NULL,
                entity_key TEXT NOT NULL,
                s3_key TEXT NOT NULL,
                local_hash TEXT NOT NULL,
                remote_hash TEXT NOT NULL,
                s3_etag TEXT NOT NULL DEFAULT '',
                last_synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (entity_type, entity_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sync_tombstones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL,
                entity_key TEXT NOT NULL,
                s3_key TEXT NOT NULL DEFAULT '',
                deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(entity_type, entity_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS synced_files (
                relative_path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                s3_key TEXT NOT NULL DEFAULT '',
                s3_etag TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sync_diff_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                user_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_key TEXT NOT NULL,
                s3_key TEXT NOT NULL DEFAULT '',
                diff_kind TEXT NOT NULL,
                action_taken TEXT NOT NULL,
                local_hash TEXT NOT NULL DEFAULT '',
                remote_hash TEXT NOT NULL DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
        )
        for statement in sync_tables:
            connection.execute(statement)

    @staticmethod
    def _apply_migration_v3(connection: sqlite3.Connection) -> None:
        """Add synced browsing history table."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS browsing_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sync_id TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                visited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                visit_count INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_browsing_history_visited_at
            ON browsing_history(visited_at DESC, id DESC)
            """
        )

    @staticmethod
    def _apply_migration_v4(connection: sqlite3.Connection) -> None:
        """Scope browsing history entries per username."""
        existing_cols = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(browsing_history)").fetchall()
        }
        if "username" not in existing_cols:
            connection.execute("DROP TABLE IF EXISTS browsing_history_v4")
            connection.execute(
                """
                CREATE TABLE browsing_history_v4 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_id TEXT NOT NULL UNIQUE,
                    username TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    visited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    visit_count INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(username, url)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO browsing_history_v4 (
                    id, sync_id, username, url, title, visited_at, visit_count, updated_at
                )
                SELECT id, sync_id, '', url, title, visited_at, visit_count, updated_at
                FROM browsing_history
                """
            )
            connection.execute("DROP TABLE browsing_history")
            connection.execute("ALTER TABLE browsing_history_v4 RENAME TO browsing_history")
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_browsing_history_user_visited
            ON browsing_history(username, visited_at DESC, id DESC)
            """
        )

"""Repository operations for saved distillations, Spectrums, and sync state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .db import Database


@dataclass(frozen=True)
class DistillationRecord:
    """A saved distillation and its first recorded source."""

    id: int
    created_at: str
    title: str
    mode: str
    markdown: str
    html: str
    source_url: str = ""
    source_title: str = ""


@dataclass(frozen=True)
class SpectrumBlockRecord:
    """One editable block saved inside a Spectrum."""

    id: int
    position: int
    kind: str
    content: str
    source_url: str


@dataclass(frozen=True)
class SpectrumRecord:
    """A saved Spectrum and its ordered blocks."""

    id: int
    created_at: str
    updated_at: str
    title: str
    source_url: str
    blocks: list[SpectrumBlockRecord]


@dataclass(frozen=True)
class SpectrumChatMessage:
    """A persisted message in a Spectrum's AI conversation."""

    id: int
    role: str
    content: str
    image_paths: list[str]
    created_at: str


@dataclass(frozen=True)
class SyncDiffRecord:
    """A recorded comparison or sync action between S3 and SQLite."""

    id: int
    recorded_at: str
    user_id: str
    entity_type: str
    entity_key: str
    s3_key: str
    diff_kind: str
    action_taken: str
    local_hash: str
    remote_hash: str
    details_json: str


@dataclass(frozen=True)
class SyncedFileRecord:
    """Metadata for a local file tracked against S3 backup."""

    relative_path: str
    sha256: str
    size_bytes: int
    s3_key: str
    s3_etag: str
    updated_at: str


@dataclass(frozen=True)
class HistoryRecord:
    """A persisted browsing history entry scoped to a user."""

    id: int
    sync_id: str
    username: str
    url: str
    title: str
    visited_at: str
    visit_count: int
    updated_at: str


def _record_tombstone(
    connection: sqlite3.Connection,
    entity_type: str,
    entity_key: str,
    default_s3_key: str = "",
) -> None:
    """Record a local deletion so the next cloud sync deletes it from S3."""
    if not entity_key:
        return
    manifest_row = connection.execute(
        """
        SELECT s3_key FROM sync_manifest
        WHERE entity_type = ? AND entity_key = ?
        """,
        (entity_type, entity_key),
    ).fetchone()
    s3_key = str(manifest_row["s3_key"]) if manifest_row else default_s3_key
    connection.execute(
        """
        INSERT INTO sync_tombstones (entity_type, entity_key, s3_key, deleted_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(entity_type, entity_key) DO UPDATE SET
            s3_key = COALESCE(NULLIF(excluded.s3_key, ''), sync_tombstones.s3_key),
            deleted_at = CURRENT_TIMESTAMP
        """,
        (entity_type, entity_key, s3_key),
    )


class LibraryRepository:
    """Encapsulate queries used by the distillation library UI."""

    def __init__(self, database: Database):
        self.database = database

    def save_distillation(
        self,
        title: str,
        mode: str,
        markdown: str,
        html: str,
        sources: list[dict[str, str]],
    ) -> int:
        """Persist a distillation and all of its source metadata."""
        sync_id = uuid.uuid4().hex
        with self.database.write_transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO distillations (
                    title, mode, markdown, html, sync_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (title, mode, markdown, html, sync_id),
            )
            distillation_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO distillation_sources (distillation_id, url, title)
                VALUES (?, ?, ?)
                """,
                [
                    (
                        distillation_id,
                        source.get("url", ""),
                        source.get("title", ""),
                    )
                    for source in sources
                ],
            )
            return distillation_id

    def search_distillations(self, query: str = "") -> list[DistillationRecord]:
        """Search saved titles, Markdown, and source URLs."""
        pattern = f"%{query.strip()}%"
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT d.id, d.created_at, d.title, d.mode, d.markdown, d.html,
                       COALESCE(s.url, '') AS source_url,
                       COALESCE(s.title, '') AS source_title
                FROM distillations AS d
                LEFT JOIN distillation_sources AS s ON s.id = (
                    SELECT MIN(s2.id)
                    FROM distillation_sources AS s2
                    WHERE s2.distillation_id = d.id
                )
                WHERE ? = ''
                   OR d.title LIKE ?
                   OR d.markdown LIKE ?
                   OR EXISTS (
                       SELECT 1 FROM distillation_sources AS matched
                       WHERE matched.distillation_id = d.id AND matched.url LIKE ?
                   )
                ORDER BY d.created_at DESC, d.id DESC
                """,
                (query.strip(), pattern, pattern, pattern),
            ).fetchall()
        return [DistillationRecord(**dict(row)) for row in rows]

    def get_distillation(self, distillation_id: int) -> DistillationRecord | None:
        """Fetch one saved distillation by its database ID."""
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                """
                SELECT d.id, d.created_at, d.title, d.mode, d.markdown, d.html,
                       COALESCE(s.url, '') AS source_url,
                       COALESCE(s.title, '') AS source_title
                FROM distillations AS d
                LEFT JOIN distillation_sources AS s ON s.id = (
                    SELECT MIN(s2.id)
                    FROM distillation_sources AS s2
                    WHERE s2.distillation_id = d.id
                )
                WHERE d.id = ?
                """,
                (distillation_id,),
            ).fetchone()
        return DistillationRecord(**dict(row)) if row else None

    def delete_distillation(self, distillation_id: int) -> bool:
        """Delete a distillation and record a cloud-sync tombstone if needed."""
        with self.database.write_transaction() as connection:
            row = connection.execute(
                "SELECT sync_id FROM distillations WHERE id = ?",
                (distillation_id,),
            ).fetchone()
            cursor = connection.execute(
                "DELETE FROM distillations WHERE id = ?", (distillation_id,)
            )
            if cursor.rowcount > 0 and row and row["sync_id"]:
                _record_tombstone(connection, "distillation", str(row["sync_id"]))
            return cursor.rowcount > 0

    def get_setting(self, key: str, default: str = "") -> str:
        """Return a setting value, or the supplied default when unset."""
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        """Insert or update a persisted application setting."""
        with self.database.write_transaction() as connection:
            connection.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value),
            )
            connection.execute(
                """
                DELETE FROM sync_tombstones
                WHERE entity_type = 'setting' AND entity_key = ?
                """,
                (key,),
            )

    def delete_setting(self, key: str) -> bool:
        """Delete an application setting and record a cloud-sync tombstone."""
        with self.database.write_transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM settings WHERE key = ?", (key,)
            )
            if cursor.rowcount > 0:
                _record_tombstone(connection, "setting", key)
            return cursor.rowcount > 0

    def list_settings(self) -> dict[str, str]:
        """Return all persisted settings as a key-value mapping."""
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                "SELECT key, value FROM settings ORDER BY key"
            ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def list_sync_diffs(self, limit: int = 100) -> list[SyncDiffRecord]:
        """Return recent cloud-vs-SQLite diff and sync log entries."""
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT id, recorded_at, user_id, entity_type, entity_key,
                       s3_key, diff_kind, action_taken, local_hash,
                       remote_hash, details_json
                FROM sync_diff_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [SyncDiffRecord(**dict(row)) for row in rows]

    def list_synced_files(self) -> list[SyncedFileRecord]:
        """Return metadata for local files tracked in SQLite."""
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT relative_path, sha256, size_bytes, s3_key, s3_etag, updated_at
                FROM synced_files
                ORDER BY relative_path
                """
            ).fetchall()
        return [SyncedFileRecord(**dict(row)) for row in rows]


class SpectrumRepository:
    """Encapsulate persistent Spectrum and ordered block operations."""

    BLOCK_KINDS = {"text", "image", "quote", "heading"}

    def __init__(self, database: Database):
        self.database = database

    def save_spectrum(
        self,
        spectrum_id: int | None,
        title: str,
        source_url: str,
        blocks: list[dict[str, object]],
    ) -> int:
        """Create or update a Spectrum, retaining IDs for existing blocks."""
        normalized_title = title.strip() or "Untitled Spectrum"
        with self.database.write_transaction() as connection:
            if spectrum_id is None:
                cursor = connection.execute(
                    """
                    INSERT INTO spectrums (title, source_url, sync_id)
                    VALUES (?, ?, ?)
                    """,
                    (normalized_title, source_url, uuid.uuid4().hex),
                )
                spectrum_id = int(cursor.lastrowid)
            else:
                cursor = connection.execute(
                    """
                    UPDATE spectrums
                    SET title = ?, source_url = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (normalized_title, source_url, spectrum_id),
                )
                if cursor.rowcount == 0:
                    raise ValueError(f"Spectrum {spectrum_id} does not exist.")

            existing_rows = connection.execute(
                "SELECT id FROM spectrum_blocks WHERE spectrum_id = ?",
                (spectrum_id,),
            ).fetchall()
            existing_ids = {int(row["id"]) for row in existing_rows}
            requested_ids: set[int] = set()
            for position, block in enumerate(blocks):
                kind = str(block.get("kind", "text"))
                if kind not in self.BLOCK_KINDS:
                    raise ValueError(f"Unsupported Spectrum block kind: {kind}")
                content = str(block.get("content", ""))
                source = str(block.get("source_url", ""))
                raw_id = block.get("id")
                block_id = int(raw_id) if raw_id not in (None, "") else None
                if block_id is not None:
                    if block_id not in existing_ids or block_id in requested_ids:
                        raise ValueError("Spectrum block ID is invalid or duplicated.")
                    requested_ids.add(block_id)
                    connection.execute(
                        """
                        UPDATE spectrum_blocks
                        SET position = ?, kind = ?, content = ?, source_url = ?
                        WHERE id = ? AND spectrum_id = ?
                        """,
                        (position, kind, content, source, block_id, spectrum_id),
                    )
                else:
                    cursor = connection.execute(
                        """
                        INSERT INTO spectrum_blocks
                            (spectrum_id, position, kind, content, source_url, sync_id)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            spectrum_id,
                            position,
                            kind,
                            content,
                            source,
                            uuid.uuid4().hex,
                        ),
                    )
                    requested_ids.add(int(cursor.lastrowid))

            removed_ids = existing_ids - requested_ids
            if removed_ids:
                placeholders = ",".join("?" for _ in removed_ids)
                connection.execute(
                    f"DELETE FROM spectrum_blocks WHERE spectrum_id = ? "
                    f"AND id IN ({placeholders})",
                    (spectrum_id, *sorted(removed_ids)),
                )
            connection.execute(
                "UPDATE spectrums SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (spectrum_id,),
            )
        return spectrum_id

    def get_spectrum(self, spectrum_id: int) -> SpectrumRecord | None:
        """Fetch a Spectrum and its blocks in saved order."""
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                """
                SELECT id, created_at, updated_at, title, source_url
                FROM spectrums WHERE id = ?
                """,
                (spectrum_id,),
            ).fetchone()
            if row is None:
                return None
            block_rows = connection.execute(
                """
                SELECT id, position, kind, content, source_url
                FROM spectrum_blocks
                WHERE spectrum_id = ?
                ORDER BY position, id
                """,
                (spectrum_id,),
            ).fetchall()
        return SpectrumRecord(
            id=int(row["id"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            title=str(row["title"]),
            source_url=str(row["source_url"]),
            blocks=[SpectrumBlockRecord(**dict(block)) for block in block_rows],
        )

    def list_spectrums(self) -> list[SpectrumRecord]:
        """Return saved Spectrums newest-updated first."""
        with closing(self.database.connect()) as connection:
            ids = connection.execute(
                "SELECT id FROM spectrums ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        records = [self.get_spectrum(int(row["id"])) for row in ids]
        return [record for record in records if record is not None]

    def delete_spectrum(self, spectrum_id: int) -> bool:
        """Delete a Spectrum and record a cloud-sync tombstone if needed."""
        with self.database.write_transaction() as connection:
            row = connection.execute(
                "SELECT sync_id FROM spectrums WHERE id = ?",
                (spectrum_id,),
            ).fetchone()
            cursor = connection.execute(
                "DELETE FROM spectrums WHERE id = ?", (spectrum_id,)
            )
            if cursor.rowcount > 0 and row and row["sync_id"]:
                _record_tombstone(connection, "spectrum", str(row["sync_id"]))
            return cursor.rowcount > 0

    def get_annotations(self, spectrum_id: int) -> list[dict[str, object]]:
        """Return persisted drawing and text-highlight annotation payloads."""
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT block_id, data_json FROM spectrum_annotations
                WHERE spectrum_id = ? ORDER BY id
                """,
                (spectrum_id,),
            ).fetchall()
        annotations: list[dict[str, object]] = []
        for row in rows:
            try:
                data = json.loads(row["data_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                data["block_id"] = row["block_id"]
                annotations.append(data)
        return annotations

    def save_annotations(
        self, spectrum_id: int, annotations: list[dict[str, object]]
    ) -> None:
        """Replace a Spectrum's annotations in one validated transaction."""
        with self.database.write_transaction() as connection:
            exists = connection.execute(
                "SELECT 1 FROM spectrums WHERE id = ?", (spectrum_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"Spectrum {spectrum_id} does not exist.")
            block_ids = {
                int(row["id"])
                for row in connection.execute(
                    "SELECT id FROM spectrum_blocks WHERE spectrum_id = ?",
                    (spectrum_id,),
                ).fetchall()
            }
            connection.execute(
                "DELETE FROM spectrum_annotations WHERE spectrum_id = ?",
                (spectrum_id,),
            )
            for annotation in annotations:
                if not isinstance(annotation, dict):
                    raise ValueError("Spectrum annotations must be objects.")
                block_id = annotation.get("block_id")
                if block_id is not None:
                    try:
                        block_id = int(block_id)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("Annotation block ID is invalid.") from exc
                    if block_id not in block_ids:
                        raise ValueError(
                            "Annotation references a block outside this Spectrum."
                        )
                payload = {
                    key: value
                    for key, value in annotation.items()
                    if key != "block_id"
                }
                connection.execute(
                    """
                    INSERT INTO spectrum_annotations
                        (spectrum_id, block_id, data_json)
                    VALUES (?, ?, ?)
                    """,
                    (
                        spectrum_id,
                        block_id,
                        json.dumps(payload, separators=(",", ":")),
                    ),
                )
            connection.execute(
                "UPDATE spectrums SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (spectrum_id,),
            )

    def save_chat_message(
        self,
        spectrum_id: int,
        role: str,
        content: str,
        image_paths: list[str] | None = None,
    ) -> int:
        """Persist a user or assistant message with optional app-data image paths."""
        if role not in {"user", "assistant"}:
            raise ValueError("Chat message role must be user or assistant.")
        with self.database.write_transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO chat_messages
                    (spectrum_id, role, content, image_paths_json, sync_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    spectrum_id,
                    role,
                    content,
                    json.dumps(image_paths or []),
                    uuid.uuid4().hex,
                ),
            )
            connection.execute(
                "UPDATE spectrums SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (spectrum_id,),
            )
            return int(cursor.lastrowid)

    def list_chat_messages(self, spectrum_id: int) -> list[SpectrumChatMessage]:
        """Return the chronological persisted chat for a Spectrum."""
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT id, role, content, image_paths_json, created_at
                FROM chat_messages WHERE spectrum_id = ?
                ORDER BY id
                """,
                (spectrum_id,),
            ).fetchall()
        messages = []
        for row in rows:
            try:
                image_paths = json.loads(row["image_paths_json"])
            except (TypeError, ValueError):
                image_paths = []
            if not isinstance(image_paths, list):
                image_paths = []
            messages.append(
                SpectrumChatMessage(
                    id=int(row["id"]),
                    role=str(row["role"]),
                    content=str(row["content"]),
                    image_paths=[str(path) for path in image_paths],
                    created_at=str(row["created_at"]),
                )
            )
        return messages


class HistoryRepository:
    """Encapsulate user-scoped browsing history queries and cloud-sync tombstones."""

    def __init__(
        self,
        database: Database,
        username_file: str | Path | None = None,
    ):
        self.database = database
        self.username_file = username_file

    def active_username(self, username: str | None = None) -> str:
        """Resolve explicit, persistent, or temporarily stored username."""
        if username is not None:
            return username.strip()
        from .s3_sync import load_temp_username

        with closing(self.database.connect()) as connection:
            row = connection.execute(
                "SELECT value FROM settings WHERE key = 'cloud_username'"
            ).fetchone()
        if row and str(row["value"]).strip():
            return str(row["value"]).strip()
        try:
            return load_temp_username(self.username_file)
        except (ValueError, OSError):
            return ""

    def set_active_username(self, username: str) -> None:
        """Persist the chosen username for history and cloud sync across launches."""
        from .s3_sync import save_temp_username

        cleaned = save_temp_username(username, self.username_file)
        value = cleaned.read_text(encoding="utf-8")
        with self.database.write_transaction() as connection:
            connection.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('cloud_username', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (value,),
            )

    @staticmethod
    def normalize_web_url(url: str) -> str:
        """Return a trimmed HTTP(S) URL or '' if the URL is not trackable web history."""
        cleaned = url.strip()
        if not cleaned or len(cleaned) > 4096:
            return ""
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        return cleaned

    @classmethod
    def sync_id_for_url(cls, url: str, username: str = "") -> str:
        """Return a deterministic SHA-256 sync key scoped by username and URL."""
        key_material = f"{username}\0{url}" if username else url
        return hashlib.sha256(key_material.encode("utf-8")).hexdigest()

    def record_visit(
        self, url: str, title: str = "", username: str | None = None
    ) -> int | None:
        """Insert or update a visited web URL for the active user."""
        normalized_url = self.normalize_web_url(url)
        if not normalized_url:
            return None
        user = self.active_username(username)
        normalized_title = title.strip()[:500]
        sync_id = self.sync_id_for_url(normalized_url, user)
        with self.database.write_transaction() as connection:
            connection.execute(
                """
                INSERT INTO browsing_history (
                    sync_id, username, url, title, visited_at, visit_count, updated_at
                )
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(username, url) DO UPDATE SET
                    sync_id = excluded.sync_id,
                    title = COALESCE(NULLIF(excluded.title, ''), browsing_history.title),
                    visited_at = CURRENT_TIMESTAMP,
                    visit_count = browsing_history.visit_count + 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (sync_id, user, normalized_url, normalized_title),
            )
            connection.execute(
                "DELETE FROM sync_tombstones WHERE entity_type = 'history' AND entity_key = ?",
                (sync_id,),
            )
            row = connection.execute(
                "SELECT id FROM browsing_history WHERE username = ? AND url = ?",
                (user, normalized_url),
            ).fetchone()
            return int(row["id"]) if row else None

    def update_title(
        self, url: str, title: str, username: str | None = None
    ) -> bool:
        """Update the saved title of an already-recorded URL for the active user."""
        normalized_url = self.normalize_web_url(url)
        normalized_title = title.strip()[:500]
        if not normalized_url or not normalized_title:
            return False
        user = self.active_username(username)
        with self.database.write_transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE browsing_history
                SET title = ?, updated_at = CURRENT_TIMESTAMP
                WHERE username = ? AND url = ? AND title != ?
                """,
                (normalized_title, user, normalized_url, normalized_title),
            )
            return cursor.rowcount > 0

    def search_history(
        self,
        query: str = "",
        limit: int = 500,
        username: str | None = None,
    ) -> list[HistoryRecord]:
        """Search the active user's browsing history by title or URL, newest first."""
        user = self.active_username(username)
        term = query.strip()
        pattern = f"%{term}%"
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT id, sync_id, username, url, title, visited_at, visit_count, updated_at
                FROM browsing_history
                WHERE username = ? AND (? = '' OR title LIKE ? OR url LIKE ?)
                ORDER BY visited_at DESC, id DESC
                LIMIT ?
                """,
                (user, term, pattern, pattern, max(1, limit)),
            ).fetchall()
        return [HistoryRecord(**dict(row)) for row in rows]

    def delete_entry(self, history_id: int) -> bool:
        """Delete one browsing history entry and record a user-scoped cloud tombstone."""
        with self.database.write_transaction() as connection:
            row = connection.execute(
                "SELECT sync_id, username FROM browsing_history WHERE id = ?",
                (history_id,),
            ).fetchone()
            cursor = connection.execute(
                "DELETE FROM browsing_history WHERE id = ?",
                (history_id,),
            )
            if cursor.rowcount > 0 and row and row["sync_id"]:
                sync_id = str(row["sync_id"])
                user = str(row["username"] or "")
                default_s3_key = f"{user}/data/history/{sync_id}.json" if user else ""
                _record_tombstone(connection, "history", sync_id, default_s3_key)
            return cursor.rowcount > 0

    def clear_history(self, username: str | None = None) -> int:
        """Clear the active user's browsing history and record cloud tombstones."""
        user = self.active_username(username)
        with self.database.write_transaction() as connection:
            rows = connection.execute(
                "SELECT sync_id FROM browsing_history WHERE username = ?",
                (user,),
            ).fetchall()
            cursor = connection.execute(
                "DELETE FROM browsing_history WHERE username = ?",
                (user,),
            )
            for row in rows:
                if row["sync_id"]:
                    sync_id = str(row["sync_id"])
                    default_s3_key = f"{user}/data/history/{sync_id}.json" if user else ""
                    _record_tombstone(connection, "history", sync_id, default_s3_key)
            return cursor.rowcount

    def claim_guest_history(self, username: str) -> int:
        """Attach unowned ('') history entries to a newly entered username."""
        target_user = username.strip()
        if not target_user:
            return 0
        moved = 0
        with self.database.write_transaction() as connection:
            guest_rows = connection.execute(
                """
                SELECT id, url, title, visited_at, visit_count, updated_at
                FROM browsing_history
                WHERE username = ''
                ORDER BY id
                """
            ).fetchall()
            for row in guest_rows:
                url = str(row["url"])
                new_sync_id = self.sync_id_for_url(url, target_user)
                connection.execute(
                    """
                    INSERT INTO browsing_history (
                        sync_id, username, url, title, visited_at, visit_count, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(username, url) DO UPDATE SET
                        sync_id = excluded.sync_id,
                        title = COALESCE(NULLIF(excluded.title, ''), browsing_history.title),
                        visited_at = CASE
                            WHEN excluded.visited_at >= browsing_history.visited_at
                            THEN excluded.visited_at
                            ELSE browsing_history.visited_at
                        END,
                        visit_count = browsing_history.visit_count + excluded.visit_count,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        new_sync_id,
                        target_user,
                        url,
                        str(row["title"]),
                        str(row["visited_at"]),
                        int(row["visit_count"]),
                        str(row["updated_at"]),
                    ),
                )
                connection.execute(
                    "DELETE FROM browsing_history WHERE id = ?",
                    (int(row["id"]),),
                )
                moved += 1
        return moved

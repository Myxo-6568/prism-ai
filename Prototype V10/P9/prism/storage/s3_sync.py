"""AWS S3 cloud backup, retrieval, comparison, and deletion sync for Prism storage."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import boto3
from botocore.exceptions import ClientError
from dotenv import dotenv_values

if __package__ in (None, ""):
    _PACKAGE_PARENT = str(Path(__file__).resolve().parents[2])
    if _PACKAGE_PARENT not in sys.path:
        sys.path.insert(0, _PACKAGE_PARENT)
    from prism.storage.db import Database, default_app_data_dir
else:
    from .db import Database, default_app_data_dir

DEFAULT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
DEFAULT_USERNAME_FILE = Path(tempfile.gettempdir()) / "prism_username.txt"
DEFAULT_S3_BUCKET = "phalguna-01"
DEFAULT_AWS_REGION = "ap-south-1"
APPDATA_URI_PREFIX = "appdata://"
EXCLUDED_FILE_NAMES = {
    "prism.sqlite3",
    "prism.sqlite3-wal",
    "prism.sqlite3-shm",
    "prism.sqlite3-journal",
}
EXCLUDED_TOP_DIRS = {"web-profile", "http-cache"}
VALID_USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")


def _validate_user_id(user_id: str) -> str:
    """Validate and normalize the username used as the S3 key prefix."""
    cleaned = user_id.strip()
    if not cleaned or ".." in cleaned or not VALID_USER_ID_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "Username must be 1-128 characters of letters, digits, '.', '_', '-', or '@'."
        )
    return cleaned


def save_temp_username(
    username: str, username_file: str | Path | None = None
) -> Path:
    """Validate and temporarily store the user-entered username in a text file."""
    cleaned = _validate_user_id(username)
    target = Path(username_file) if username_file is not None else DEFAULT_USERNAME_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(cleaned, encoding="utf-8")
    return target


def load_temp_username(username_file: str | Path | None = None) -> str:
    """Read the temporarily stored username from its text file, or '' if unset."""
    target = Path(username_file) if username_file is not None else DEFAULT_USERNAME_FILE
    if not target.is_file():
        return ""
    raw = target.read_text(encoding="utf-8").strip()
    return _validate_user_id(raw) if raw else ""


def _validate_relative_path(relative_path: str) -> Path:
    """Reject empty, absolute, or path-escaping relative file paths."""
    normalized = relative_path.replace("\\", "/").strip("/")
    if not normalized:
        raise ValueError("Relative file path cannot be empty.")
    parts = Path(normalized).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe relative file path: {relative_path}")
    if ":" in parts[0]:
        raise ValueError(f"Absolute or drive-qualified path is not allowed: {relative_path}")
    if parts[0] in EXCLUDED_TOP_DIRS or parts[-1] in EXCLUDED_FILE_NAMES:
        raise ValueError(f"Managed internal file cannot be synced as user file: {relative_path}")
    if parts[-1].endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal")):
        raise ValueError(f"SQLite database files are synced by record, not raw blob: {relative_path}")
    return Path(*parts)


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize a dictionary canonically for stable cross-platform hashing."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def canonical_hash(payload: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of a canonical JSON payload."""
    clean = {k: v for k, v in payload.items() if k != "content_hash"}
    return hashlib.sha256(_canonical_json_bytes(clean)).hexdigest()


def file_sha256(path: Path) -> tuple[str, int]:
    """Compute a file's SHA-256 hex digest and byte size."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(65_536):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _to_portable_path(raw_path: str, app_data_dir: Path) -> str:
    """Convert an app-data local path to a portable appdata:// URI."""
    if not raw_path:
        return ""
    if raw_path.startswith(APPDATA_URI_PREFIX):
        return raw_path
    lowered = raw_path.lower()
    if lowered.startswith(("http://", "https://", "data:")):
        return raw_path
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return raw_path
    try:
        rel = candidate.resolve().relative_to(app_data_dir.resolve())
    except ValueError:
        return raw_path
    return f"{APPDATA_URI_PREFIX}{rel.as_posix()}"


def _from_portable_path(value: str, app_data_dir: Path) -> str:
    """Resolve an appdata:// URI back to an OS path inside app_data_dir."""
    if not value or not value.startswith(APPDATA_URI_PREFIX):
        return value
    rel_text = value[len(APPDATA_URI_PREFIX) :]
    rel_path = _validate_relative_path(rel_text)
    target = (app_data_dir / rel_path).resolve()
    target.relative_to(app_data_dir.resolve())
    return str(target)


@dataclass(frozen=True)
class S3StorageConfig:
    """Configuration for cloud backup loaded from .env and environment."""

    user_id: str
    bucket: str = DEFAULT_S3_BUCKET
    region: str = DEFAULT_AWS_REGION
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_session_token: str = ""
    endpoint_url: str = ""
    base_prefix: str = ""

    @property
    def user_prefix(self) -> str:
        """Return the S3 key prefix scoped to this user."""
        if self.base_prefix:
            return f"{self.base_prefix}/{self.user_id}"
        return self.user_id

    @classmethod
    def from_env(
        cls,
        env_file: str | Path | None = None,
        username_override: str | None = None,
        usernumber_override: str | None = None,
        user_id_override: str | None = None,
        bucket_override: str | None = None,
        username_file: str | Path | None = None,
    ) -> S3StorageConfig:
        """Load AWS config from .env/env and username from the temp text file."""
        candidates: list[Path] = []
        if env_file is not None:
            candidates.append(Path(env_file))
        else:
            candidates.append(DEFAULT_ENV_FILE)
            cwd_env = Path.cwd() / ".env"
            if cwd_env.resolve() != DEFAULT_ENV_FILE.resolve():
                candidates.append(cwd_env)

        file_values: dict[str, str] = {}
        for candidate in candidates:
            if candidate.is_file():
                try:
                    loaded = dotenv_values(candidate, interpolate=False)
                except OSError:
                    if env_file is not None:
                        raise
                    continue
                for key, val in loaded.items():
                    if val is not None:
                        file_values[key.upper()] = str(val)
                break

        values = dict(file_values)
        for key, val in os.environ.items():
            if val:
                values[key.upper()] = val

        raw_user_id = (
            username_override
            or usernumber_override
            or user_id_override
            or load_temp_username(username_file)
        )
        if not raw_user_id:
            raise ValueError(
                "Username is not set. Enter your username to save it temporarily and sync with cloud storage."
            )
        user_id = _validate_user_id(raw_user_id)

        bucket = (
            bucket_override
            or values.get("AWS_S3_BUCKET")
            or values.get("S3_BUCKET")
            or values.get("S3_BUCKET_NAME")
            or values.get("AWS_BUCKET_NAME")
            or DEFAULT_S3_BUCKET
        ).strip()
        if not bucket:
            raise ValueError(
                "AWS S3 bucket is missing from .env (set AWS_S3_BUCKET or S3_BUCKET)."
            )

        base_prefix = (
            values.get("S3_PREFIX") or values.get("AWS_S3_PREFIX") or ""
        ).strip("/")
        return cls(
            user_id=user_id,
            bucket=bucket,
            region=(
                values.get("AWS_REGION")
                or values.get("AWS_DEFAULT_REGION")
                or DEFAULT_AWS_REGION
            ).strip(),
            aws_access_key_id=values.get("AWS_ACCESS_KEY_ID", "").strip(),
            aws_secret_access_key=values.get("AWS_SECRET_ACCESS_KEY", "").strip(),
            aws_session_token=values.get("AWS_SESSION_TOKEN", "").strip(),
            endpoint_url=(
                values.get("AWS_ENDPOINT_URL") or values.get("S3_ENDPOINT_URL") or ""
            ).strip(),
            base_prefix=base_prefix,
        )

    def create_client(self):
        """Construct a boto3 S3 client from configured credentials or default chain."""
        kwargs: dict[str, Any] = {}
        if self.region:
            kwargs["region_name"] = self.region
        if self.aws_access_key_id and self.aws_secret_access_key:
            kwargs["aws_access_key_id"] = self.aws_access_key_id
            kwargs["aws_secret_access_key"] = self.aws_secret_access_key
        if self.aws_session_token:
            kwargs["aws_session_token"] = self.aws_session_token
        if self.endpoint_url:
            kwargs["endpoint_url"] = self.endpoint_url
        return boto3.client("s3", **kwargs)


@dataclass(frozen=True)
class StorageItemSummary:
    """Human-friendly item summary shown in the Cloud Sync dialog."""

    entity_type: str
    entity_key: str
    label: str
    category: str


@dataclass(frozen=True)
class StorageOverview:
    """Snapshot of items stored locally and items stored on the cloud."""

    username: str
    local_items: list[StorageItemSummary]
    cloud_items: list[StorageItemSummary]


@dataclass(frozen=True)
class DiffItem:
    """Single detected difference between local storage and S3."""

    entity_type: str
    entity_key: str
    s3_key: str
    diff_kind: str
    action_taken: str = "pending"
    local_hash: str = ""
    remote_hash: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class SyncReport:
    """Summary of a comparison, pull, push, or bidirectional sync run."""

    user_id: str
    bucket: str
    user_prefix: str
    mode: str
    diffs: list[DiffItem] = field(default_factory=list)
    pulled_to_sqlite: int = 0
    pulled_files: int = 0
    pushed_to_s3: int = 0
    deleted_from_s3: int = 0
    deleted_locally: int = 0
    in_sync_count: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a JSON-friendly dictionary."""
        return {
            "usernumber": self.user_id,
            "user_id": self.user_id,
            "bucket": self.bucket,
            "user_prefix": self.user_prefix,
            "mode": self.mode,
            "pulled_to_sqlite": self.pulled_to_sqlite,
            "pulled_files": self.pulled_files,
            "pushed_to_s3": self.pushed_to_s3,
            "deleted_from_s3": self.deleted_from_s3,
            "deleted_locally": self.deleted_locally,
            "in_sync_count": self.in_sync_count,
            "errors": list(self.errors),
            "diffs": [
                {
                    "entity_type": item.entity_type,
                    "entity_key": item.entity_key,
                    "s3_key": item.s3_key,
                    "diff_kind": item.diff_kind,
                    "action_taken": item.action_taken,
                    "local_hash": item.local_hash,
                    "remote_hash": item.remote_hash,
                    "details": item.details,
                }
                for item in self.diffs
            ],
        }


class S3StorageSync:
    """Compare, retrieve, upload, and delete-sync Prism SQLite data and files with S3."""

    def __init__(
        self,
        database: Database,
        config: S3StorageConfig,
        app_data_dir: str | Path | None = None,
        s3_client: Any = None,
    ):
        self.database = database
        self.config = config
        self.app_data_dir = (
            Path(app_data_dir)
            if app_data_dir is not None
            else self.database.path.parent
        )
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        self.s3 = s3_client if s3_client is not None else config.create_client()

    # ------------------------------------------------------------------
    # S3 key mapping
    # ------------------------------------------------------------------
    def _s3_key_for(self, entity_type: str, entity_key: str) -> str:
        prefix = self.config.user_prefix
        if entity_type == "distillation":
            return f"{prefix}/data/distillations/{entity_key}.json"
        if entity_type == "spectrum":
            return f"{prefix}/data/spectrums/{entity_key}.json"
        if entity_type == "setting":
            return f"{prefix}/data/settings/{quote(entity_key, safe='')}.json"
        if entity_type == "history":
            return f"{prefix}/data/history/{entity_key}.json"
        if entity_type == "file":
            rel = _validate_relative_path(entity_key)
            return f"{prefix}/files/{rel.as_posix()}"
        raise ValueError(f"Unsupported entity type: {entity_type}")

    def _parse_s3_key(self, s3_key: str) -> tuple[str, str] | None:
        prefix = f"{self.config.user_prefix}/"
        if not s3_key.startswith(prefix):
            return None
        rest = s3_key[len(prefix) :]
        if rest.startswith("data/distillations/") and rest.endswith(".json"):
            entity_key = rest[len("data/distillations/") : -len(".json")]
            if entity_key and "/" not in entity_key:
                return ("distillation", entity_key)
        elif rest.startswith("data/spectrums/") and rest.endswith(".json"):
            entity_key = rest[len("data/spectrums/") : -len(".json")]
            if entity_key and "/" not in entity_key:
                return ("spectrum", entity_key)
        elif rest.startswith("data/settings/") and rest.endswith(".json"):
            encoded = rest[len("data/settings/") : -len(".json")]
            if encoded and "/" not in encoded:
                return ("setting", unquote(encoded))
        elif rest.startswith("data/history/") and rest.endswith(".json"):
            entity_key = rest[len("data/history/") : -len(".json")]
            if entity_key and "/" not in entity_key:
                return ("history", entity_key)
        elif rest.startswith("files/"):
            rel_text = rest[len("files/") :]
            try:
                rel = _validate_relative_path(rel_text)
            except ValueError:
                return None
            return ("file", rel.as_posix())
        return None

    # ------------------------------------------------------------------
    # Local SQLite and file state extraction
    # ------------------------------------------------------------------
    def _load_local_entities(
        self,
    ) -> dict[tuple[str, str], tuple[str, dict[str, Any] | Path]]:
        """Return all local SQLite records and files keyed by (entity_type, entity_key)."""
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]] = {}
        with closing(self.database.connect()) as connection:
            self._collect_distillations(connection, entities)
            self._collect_spectrums(connection, entities)
            self._collect_settings(connection, entities)
            self._collect_history(connection, entities)
        self._collect_local_files(entities)
        return entities

    def _collect_distillations(
        self,
        connection: sqlite3.Connection,
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
        only_key: str | None = None,
    ) -> None:
        sql = """
            SELECT id, sync_id, created_at, COALESCE(updated_at, created_at) AS updated_at,
                   title, mode, markdown, html
            FROM distillations
        """
        params: tuple[object, ...] = ()
        if only_key is not None:
            sql += " WHERE sync_id = ?"
            params = (only_key,)
        sql += " ORDER BY id"
        rows = connection.execute(sql, params).fetchall()
        for row in rows:
            sync_id = str(row["sync_id"] or "")
            if not sync_id:
                continue
            source_rows = connection.execute(
                """
                SELECT url, title
                FROM distillation_sources
                WHERE distillation_id = ?
                ORDER BY id
                """,
                (int(row["id"]),),
            ).fetchall()
            payload: dict[str, Any] = {
                "sync_id": sync_id,
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "title": str(row["title"]),
                "mode": str(row["mode"]),
                "markdown": str(row["markdown"]),
                "html": str(row["html"]),
                "sources": [
                    {"url": str(src["url"]), "title": str(src["title"])}
                    for src in source_rows
                ],
            }
            digest = canonical_hash(payload)
            payload["content_hash"] = digest
            entities[("distillation", sync_id)] = (digest, payload)

    def _collect_spectrums(
        self,
        connection: sqlite3.Connection,
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
        only_key: str | None = None,
    ) -> None:
        sql = """
            SELECT id, sync_id, created_at, updated_at, title, source_url
            FROM spectrums
        """
        params: tuple[object, ...] = ()
        if only_key is not None:
            sql += " WHERE sync_id = ?"
            params = (only_key,)
        sql += " ORDER BY id"
        rows = connection.execute(sql, params).fetchall()
        for row in rows:
            spectrum_id = int(row["id"])
            sync_id = str(row["sync_id"] or "")
            if not sync_id:
                continue
            block_rows = connection.execute(
                """
                SELECT id, sync_id, position, kind, content, source_url
                FROM spectrum_blocks
                WHERE spectrum_id = ?
                ORDER BY position, id
                """,
                (spectrum_id,),
            ).fetchall()
            block_sync_by_id = {
                int(b["id"]): str(b["sync_id"])
                for b in block_rows
                if b["sync_id"]
            }
            blocks = []
            for block in block_rows:
                content = str(block["content"])
                if str(block["kind"]) == "image":
                    content = _to_portable_path(content, self.app_data_dir)
                blocks.append(
                    {
                        "sync_id": str(block["sync_id"]),
                        "position": int(block["position"]),
                        "kind": str(block["kind"]),
                        "content": content,
                        "source_url": str(block["source_url"]),
                    }
                )

            annotation_rows = connection.execute(
                """
                SELECT block_id, data_json
                FROM spectrum_annotations
                WHERE spectrum_id = ?
                ORDER BY id
                """,
                (spectrum_id,),
            ).fetchall()
            annotations = []
            for ann in annotation_rows:
                try:
                    data = json.loads(ann["data_json"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                raw_block_id = ann["block_id"]
                block_sync_id = (
                    block_sync_by_id.get(int(raw_block_id))
                    if raw_block_id is not None
                    else None
                )
                annotations.append(
                    {"block_sync_id": block_sync_id, "data": data}
                )

            chat_rows = connection.execute(
                """
                SELECT sync_id, role, content, image_paths_json, created_at
                FROM chat_messages
                WHERE spectrum_id = ?
                ORDER BY id
                """,
                (spectrum_id,),
            ).fetchall()
            chat_messages = []
            for msg in chat_rows:
                try:
                    raw_paths = json.loads(msg["image_paths_json"])
                except (TypeError, ValueError):
                    raw_paths = []
                if not isinstance(raw_paths, list):
                    raw_paths = []
                chat_messages.append(
                    {
                        "sync_id": str(msg["sync_id"] or ""),
                        "role": str(msg["role"]),
                        "content": str(msg["content"]),
                        "image_paths": [
                            _to_portable_path(str(p), self.app_data_dir)
                            for p in raw_paths
                        ],
                        "created_at": str(msg["created_at"]),
                    }
                )

            payload: dict[str, Any] = {
                "sync_id": sync_id,
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "title": str(row["title"]),
                "source_url": str(row["source_url"]),
                "blocks": blocks,
                "annotations": annotations,
                "chat_messages": chat_messages,
            }
            digest = canonical_hash(payload)
            payload["content_hash"] = digest
            entities[("spectrum", sync_id)] = (digest, payload)

    def _collect_settings(
        self,
        connection: sqlite3.Connection,
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
        only_key: str | None = None,
    ) -> None:
        sql = """
            SELECT key, value, COALESCE(updated_at, CURRENT_TIMESTAMP) AS updated_at
            FROM settings
            WHERE key NOT IN ('cloud_username', 'frame_color')
        """
        params: tuple[object, ...] = ()
        if only_key is not None:
            sql += " AND key = ?"
            params = (only_key,)
        sql += " ORDER BY key"
        rows = connection.execute(sql, params).fetchall()
        for row in rows:
            key = str(row["key"])
            value = str(row["value"])
            if key == "home_background":
                value = _to_portable_path(value, self.app_data_dir)
            payload: dict[str, Any] = {
                "key": key,
                "value": value,
                "updated_at": str(row["updated_at"]),
            }
            digest = canonical_hash(payload)
            payload["content_hash"] = digest
            entities[("setting", key)] = (digest, payload)

    def _collect_history(
        self,
        connection: sqlite3.Connection,
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
        only_key: str | None = None,
    ) -> None:
        sql = """
            SELECT sync_id, username, url, title, visited_at, visit_count, updated_at
            FROM browsing_history
            WHERE username = ?
        """
        params: list[object] = [self.config.user_id]
        if only_key is not None:
            sql += " AND sync_id = ?"
            params.append(only_key)
        sql += " ORDER BY id"
        rows = connection.execute(sql, tuple(params)).fetchall()
        for row in rows:
            sync_id = str(row["sync_id"] or "")
            if not sync_id:
                continue
            payload: dict[str, Any] = {
                "sync_id": sync_id,
                "username": str(row["username"]),
                "url": str(row["url"]),
                "title": str(row["title"]),
                "visited_at": str(row["visited_at"]),
                "visit_count": int(row["visit_count"]),
                "updated_at": str(row["updated_at"]),
            }
            digest = canonical_hash(payload)
            payload["content_hash"] = digest
            entities[("history", sync_id)] = (digest, payload)

    def _collect_local_files(
        self,
        entities: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
    ) -> None:
        if not self.app_data_dir.is_dir():
            return
        for path in sorted(self.app_data_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.app_data_dir)
            if rel.parts and rel.parts[0] in EXCLUDED_TOP_DIRS:
                continue
            if rel.name in EXCLUDED_FILE_NAMES or rel.name.endswith(
                (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal", ".tmp", ".lock")
            ):
                continue
            rel_posix = rel.as_posix()
            digest, _size = file_sha256(path)
            entities[("file", rel_posix)] = (digest, path)

    def _load_manifest(self) -> dict[tuple[str, str], dict[str, str]]:
        user_prefix = f"{self.config.user_prefix}/"
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """
                SELECT entity_type, entity_key, s3_key, local_hash, remote_hash, s3_etag
                FROM sync_manifest
                """
            ).fetchall()
        result: dict[tuple[str, str], dict[str, str]] = {}
        for r in rows:
            entity_type = str(r["entity_type"])
            s3_key = str(r["s3_key"])
            if entity_type == "history" and s3_key and not s3_key.startswith(user_prefix):
                continue
            result[(entity_type, str(r["entity_key"]))] = {
                "s3_key": s3_key,
                "local_hash": str(r["local_hash"]),
                "remote_hash": str(r["remote_hash"]),
                "s3_etag": str(r["s3_etag"]),
            }
        return result

    def _load_tombstones(self) -> dict[tuple[str, str], str]:
        user_prefix = f"{self.config.user_prefix}/"
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                "SELECT entity_type, entity_key, s3_key FROM sync_tombstones"
            ).fetchall()
        result: dict[tuple[str, str], str] = {}
        for r in rows:
            entity_type = str(r["entity_type"])
            s3_key = str(r["s3_key"])
            if entity_type == "history" and s3_key and not s3_key.startswith(user_prefix):
                continue
            result[(entity_type, str(r["entity_key"]))] = s3_key
        return result

    # ------------------------------------------------------------------
    # S3 listing & object I/O
    # ------------------------------------------------------------------
    def _list_s3_objects(self) -> dict[tuple[str, str], dict[str, Any]]:
        prefix = f"{self.config.user_prefix}/"
        remote: dict[tuple[str, str], dict[str, Any]] = {}
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.config.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = str(obj["Key"])
                parsed = self._parse_s3_key(key)
                if parsed is None:
                    continue
                remote[parsed] = {
                    "s3_key": key,
                    "etag": str(obj.get("ETag", "")).strip('"'),
                    "size": int(obj.get("Size", 0)),
                }
        return remote

    def _get_s3_json(self, s3_key: str) -> tuple[dict[str, Any], str, str]:
        response = self.s3.get_object(Bucket=self.config.bucket, Key=s3_key)
        raw = response["Body"].read()
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"S3 object {s3_key} is not a JSON object.")
        etag = str(response.get("ETag", "")).strip('"')
        digest = canonical_hash(payload)
        return payload, digest, etag

    def _head_or_get_s3_file_hash(
        self, s3_key: str, etag: str
    ) -> tuple[str, bytes | None, str]:
        """Return (sha256, optional_downloaded_bytes, etag) for an S3 file object."""
        head = self.s3.head_object(Bucket=self.config.bucket, Key=s3_key)
        resolved_etag = str(head.get("ETag", etag)).strip('"')
        metadata = head.get("Metadata") or {}
        meta_sha = str(metadata.get("sha256", "")).strip()
        if meta_sha and len(meta_sha) == 64:
            return meta_sha, None, resolved_etag
        response = self.s3.get_object(Bucket=self.config.bucket, Key=s3_key)
        data = response["Body"].read()
        resolved_etag = str(response.get("ETag", resolved_etag)).strip('"')
        return hashlib.sha256(data).hexdigest(), data, resolved_etag

    def _put_s3_json(
        self, entity_type: str, entity_key: str, payload: dict[str, Any]
    ) -> tuple[str, str, str]:
        s3_key = self._s3_key_for(entity_type, entity_key)
        digest = canonical_hash(payload)
        body_payload = dict(payload)
        body_payload["content_hash"] = digest
        body = _canonical_json_bytes(body_payload)
        response = self.s3.put_object(
            Bucket=self.config.bucket,
            Key=s3_key,
            Body=body,
            ContentType="application/json; charset=utf-8",
            Metadata={"sha256": digest, "user_id": self.config.user_id},
        )
        etag = str(response.get("ETag", "")).strip('"')
        return s3_key, digest, etag

    def _put_s3_file(self, rel_posix: str, path: Path) -> tuple[str, str, str]:
        s3_key = self._s3_key_for("file", rel_posix)
        digest, _size = file_sha256(path)
        data = path.read_bytes()
        response = self.s3.put_object(
            Bucket=self.config.bucket,
            Key=s3_key,
            Body=data,
            Metadata={"sha256": digest, "user_id": self.config.user_id},
        )
        etag = str(response.get("ETag", "")).strip('"')
        return s3_key, digest, etag

    def _delete_s3_object(self, s3_key: str) -> None:
        self.s3.delete_object(Bucket=self.config.bucket, Key=s3_key)

    # ------------------------------------------------------------------
    # SQLite upsert / delete helpers
    # ------------------------------------------------------------------
    def _upsert_distillation_to_sqlite(
        self, connection: sqlite3.Connection, payload: dict[str, Any]
    ) -> None:
        sync_id = str(payload["sync_id"])
        created_at = str(payload.get("created_at") or "")
        updated_at = str(payload.get("updated_at") or created_at)
        title = str(payload.get("title") or "")
        mode = str(payload.get("mode") or "summary")
        markdown_text = str(payload.get("markdown") or "")
        html_text = str(payload.get("html") or "")
        sources = payload.get("sources") or []

        existing = connection.execute(
            "SELECT id FROM distillations WHERE sync_id = ?", (sync_id,)
        ).fetchone()
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO distillations (
                    sync_id, created_at, updated_at, title, mode, markdown, html
                )
                VALUES (
                    ?, COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                    COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP), ?, ?, ?, ?
                )
                """,
                (sync_id, created_at, updated_at, title, mode, markdown_text, html_text),
            )
            distillation_id = int(cursor.lastrowid)
        else:
            distillation_id = int(existing["id"])
            connection.execute(
                """
                UPDATE distillations
                SET created_at = COALESCE(NULLIF(?, ''), created_at),
                    updated_at = COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                    title = ?, mode = ?, markdown = ?, html = ?
                WHERE id = ?
                """,
                (
                    created_at,
                    updated_at,
                    title,
                    mode,
                    markdown_text,
                    html_text,
                    distillation_id,
                ),
            )
            connection.execute(
                "DELETE FROM distillation_sources WHERE distillation_id = ?",
                (distillation_id,),
            )

        connection.executemany(
            """
            INSERT INTO distillation_sources (distillation_id, url, title)
            VALUES (?, ?, ?)
            """,
            [
                (
                    distillation_id,
                    str(src.get("url", "")),
                    str(src.get("title", "")),
                )
                for src in sources
                if isinstance(src, dict)
            ],
        )
        connection.execute(
            "DELETE FROM sync_tombstones WHERE entity_type = 'distillation' AND entity_key = ?",
            (sync_id,),
        )

    def _upsert_spectrum_to_sqlite(
        self, connection: sqlite3.Connection, payload: dict[str, Any]
    ) -> None:
        sync_id = str(payload["sync_id"])
        created_at = str(payload.get("created_at") or "")
        updated_at = str(payload.get("updated_at") or created_at)
        title = str(payload.get("title") or "Untitled Spectrum")
        source_url = str(payload.get("source_url") or "")

        existing = connection.execute(
            "SELECT id FROM spectrums WHERE sync_id = ?", (sync_id,)
        ).fetchone()
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO spectrums (sync_id, created_at, updated_at, title, source_url)
                VALUES (
                    ?, COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                    COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP), ?, ?
                )
                """,
                (sync_id, created_at, updated_at, title, source_url),
            )
            spectrum_id = int(cursor.lastrowid)
        else:
            spectrum_id = int(existing["id"])
            connection.execute(
                """
                UPDATE spectrums
                SET created_at = COALESCE(NULLIF(?, ''), created_at),
                    updated_at = COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                    title = ?, source_url = ?
                WHERE id = ?
                """,
                (created_at, updated_at, title, source_url, spectrum_id),
            )

        existing_block_rows = connection.execute(
            "SELECT id, sync_id FROM spectrum_blocks WHERE spectrum_id = ?",
            (spectrum_id,),
        ).fetchall()
        block_id_by_sync = {
            str(r["sync_id"]): int(r["id"])
            for r in existing_block_rows
            if r["sync_id"]
        }
        kept_block_ids: set[int] = set()
        for position, block in enumerate(payload.get("blocks") or []):
            if not isinstance(block, dict):
                continue
            b_sync_id = str(block.get("sync_id") or uuid.uuid4().hex)
            kind = str(block.get("kind") or "text")
            content = str(block.get("content") or "")
            if kind == "image":
                content = _from_portable_path(content, self.app_data_dir)
            b_source = str(block.get("source_url") or "")
            b_pos = int(block.get("position", position))

            existing_block_id = block_id_by_sync.get(b_sync_id)
            if existing_block_id is not None:
                connection.execute(
                    """
                    UPDATE spectrum_blocks
                    SET position = ?, kind = ?, content = ?, source_url = ?
                    WHERE id = ?
                    """,
                    (b_pos, kind, content, b_source, existing_block_id),
                )
                kept_block_ids.add(existing_block_id)
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO spectrum_blocks
                        (spectrum_id, position, kind, content, source_url, sync_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (spectrum_id, b_pos, kind, content, b_source, b_sync_id),
                )
                new_block_id = int(cursor.lastrowid)
                block_id_by_sync[b_sync_id] = new_block_id
                kept_block_ids.add(new_block_id)

        removed_block_ids = set(block_id_by_sync.values()) - kept_block_ids
        if removed_block_ids:
            placeholders = ",".join("?" for _ in removed_block_ids)
            connection.execute(
                f"DELETE FROM spectrum_blocks WHERE spectrum_id = ? AND id IN ({placeholders})",
                (spectrum_id, *sorted(removed_block_ids)),
            )

        connection.execute(
            "DELETE FROM spectrum_annotations WHERE spectrum_id = ?",
            (spectrum_id,),
        )
        for ann in payload.get("annotations") or []:
            if not isinstance(ann, dict):
                continue
            data = ann.get("data")
            if not isinstance(data, dict):
                continue
            block_sync_id = ann.get("block_sync_id")
            block_id = (
                block_id_by_sync.get(str(block_sync_id))
                if block_sync_id
                else None
            )
            connection.execute(
                """
                INSERT INTO spectrum_annotations (spectrum_id, block_id, data_json)
                VALUES (?, ?, ?)
                """,
                (spectrum_id, block_id, json.dumps(data, separators=(",", ":"))),
            )

        connection.execute(
            "DELETE FROM chat_messages WHERE spectrum_id = ?", (spectrum_id,)
        )
        for msg in payload.get("chat_messages") or []:
            if not isinstance(msg, dict):
                continue
            m_sync_id = str(msg.get("sync_id") or uuid.uuid4().hex)
            role = str(msg.get("role") or "user")
            if role not in {"user", "assistant"}:
                continue
            m_content = str(msg.get("content") or "")
            raw_paths = msg.get("image_paths") or []
            resolved_paths = [
                _from_portable_path(str(p), self.app_data_dir)
                for p in raw_paths
                if isinstance(p, str)
            ]
            m_created = str(msg.get("created_at") or "")
            connection.execute(
                """
                INSERT INTO chat_messages
                    (spectrum_id, role, content, image_paths_json, created_at, sync_id)
                VALUES (?, ?, ?, ?, COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP), ?)
                """,
                (
                    spectrum_id,
                    role,
                    m_content,
                    json.dumps(resolved_paths),
                    m_created,
                    m_sync_id,
                ),
            )

        connection.execute(
            "DELETE FROM sync_tombstones WHERE entity_type = 'spectrum' AND entity_key = ?",
            (sync_id,),
        )

    def _upsert_setting_to_sqlite(
        self, connection: sqlite3.Connection, payload: dict[str, Any]
    ) -> None:
        key = str(payload["key"])
        value = str(payload.get("value") or "")
        if key == "home_background":
            value = _from_portable_path(value, self.app_data_dir)
        updated_at = str(payload.get("updated_at") or "")
        connection.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP))
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = COALESCE(NULLIF(excluded.updated_at, ''), CURRENT_TIMESTAMP)
            """,
            (key, value, updated_at),
        )
        connection.execute(
            "DELETE FROM sync_tombstones WHERE entity_type = 'setting' AND entity_key = ?",
            (key,),
        )

    def _upsert_history_to_sqlite(
        self, connection: sqlite3.Connection, payload: dict[str, Any]
    ) -> None:
        username = self.config.user_id
        url = str(payload["url"])
        sync_id = str(payload.get("sync_id") or "")
        if not sync_id:
            sync_id = hashlib.sha256(f"{username}\0{url}".encode("utf-8")).hexdigest()
        title = str(payload.get("title") or "")
        visited_at = str(payload.get("visited_at") or "")
        visit_count = max(1, int(payload.get("visit_count", 1)))
        updated_at = str(payload.get("updated_at") or visited_at)
        connection.execute(
            """
            INSERT INTO browsing_history (
                sync_id, username, url, title, visited_at, visit_count, updated_at
            )
            VALUES (
                ?, ?, ?, ?,
                COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                ?,
                COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP)
            )
            ON CONFLICT(username, url) DO UPDATE SET
                sync_id = excluded.sync_id,
                title = COALESCE(NULLIF(excluded.title, ''), browsing_history.title),
                visited_at = CASE
                    WHEN excluded.visited_at >= browsing_history.visited_at
                    THEN excluded.visited_at
                    ELSE browsing_history.visited_at
                END,
                visit_count = MAX(browsing_history.visit_count, excluded.visit_count),
                updated_at = COALESCE(NULLIF(excluded.updated_at, ''), CURRENT_TIMESTAMP)
            """,
            (sync_id, username, url, title, visited_at, visit_count, updated_at),
        )
        connection.execute(
            "DELETE FROM sync_tombstones WHERE entity_type = 'history' AND entity_key = ?",
            (sync_id,),
        )

    def _delete_entity_from_sqlite(
        self, connection: sqlite3.Connection, entity_type: str, entity_key: str
    ) -> None:
        if entity_type == "distillation":
            connection.execute(
                "DELETE FROM distillations WHERE sync_id = ?", (entity_key,)
            )
        elif entity_type == "spectrum":
            connection.execute(
                "DELETE FROM spectrums WHERE sync_id = ?", (entity_key,)
            )
        elif entity_type == "setting":
            connection.execute(
                "DELETE FROM settings WHERE key = ?", (entity_key,)
            )
        elif entity_type == "history":
            connection.execute(
                "DELETE FROM browsing_history WHERE username = ? AND sync_id = ?",
                (self.config.user_id, entity_key),
            )
        elif entity_type == "file":
            rel_path = _validate_relative_path(entity_key)
            target = (self.app_data_dir / rel_path).resolve()
            target.relative_to(self.app_data_dir.resolve())
            if target.is_file():
                target.unlink()
            connection.execute(
                "DELETE FROM synced_files WHERE relative_path = ?", (entity_key,)
            )

    def _upsert_manifest(
        self,
        connection: sqlite3.Connection,
        entity_type: str,
        entity_key: str,
        s3_key: str,
        local_hash: str,
        remote_hash: str,
        s3_etag: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO sync_manifest (
                entity_type, entity_key, s3_key, local_hash,
                remote_hash, s3_etag, last_synced_at
            )
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(entity_type, entity_key) DO UPDATE SET
                s3_key = excluded.s3_key,
                local_hash = excluded.local_hash,
                remote_hash = excluded.remote_hash,
                s3_etag = excluded.s3_etag,
                last_synced_at = CURRENT_TIMESTAMP
            """,
            (entity_type, entity_key, s3_key, local_hash, remote_hash, s3_etag),
        )

    def _upsert_synced_file(
        self,
        connection: sqlite3.Connection,
        rel_posix: str,
        sha256: str,
        size_bytes: int,
        s3_key: str,
        s3_etag: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO synced_files (
                relative_path, sha256, size_bytes, s3_key, s3_etag, updated_at
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(relative_path) DO UPDATE SET
                sha256 = excluded.sha256,
                size_bytes = excluded.size_bytes,
                s3_key = excluded.s3_key,
                s3_etag = excluded.s3_etag,
                updated_at = CURRENT_TIMESTAMP
            """,
            (rel_posix, sha256, size_bytes, s3_key, s3_etag),
        )

    def _log_diff(
        self,
        connection: sqlite3.Connection,
        item: DiffItem,
    ) -> None:
        connection.execute(
            """
            INSERT INTO sync_diff_log (
                user_id, entity_type, entity_key, s3_key, diff_kind,
                action_taken, local_hash, remote_hash, details_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.config.user_id,
                item.entity_type,
                item.entity_key,
                item.s3_key,
                item.diff_kind,
                item.action_taken,
                item.local_hash,
                item.remote_hash,
                json.dumps(item.details, sort_keys=True),
            ),
        )

    # ------------------------------------------------------------------
    # Comparison & Reconciliation Engine
    # ------------------------------------------------------------------
    def _inspect_differences(
        self,
    ) -> tuple[
        list[DiffItem],
        int,
        dict[tuple[str, str], tuple[str, dict[str, Any] | Path]],
        dict[tuple[str, str], dict[str, Any]],
        dict[tuple[str, str], dict[str, str]],
        dict[tuple[str, str], str],
    ]:
        """Compare all local SQLite data and files against S3 under user_prefix."""
        local_entities = self._load_local_entities()
        remote_objects = self._list_s3_objects()
        manifest = self._load_manifest()
        tombstones = self._load_tombstones()

        all_keys = (
            set(local_entities.keys())
            | set(remote_objects.keys())
            | set(manifest.keys())
            | set(tombstones.keys())
        )
        diffs: list[DiffItem] = []
        in_sync_count = 0

        for key in sorted(all_keys):
            entity_type, entity_key = key
            local_entry = local_entities.get(key)
            remote_meta = remote_objects.get(key)
            manifest_entry = manifest.get(key)
            tombstone_s3_key = tombstones.get(key)
            s3_key = (
                remote_meta["s3_key"]
                if remote_meta
                else (tombstone_s3_key or self._s3_key_for(entity_type, entity_key))
            )

            # 1. Local deletion detection (explicit tombstone or disappeared since manifest)
            if local_entry is None and (
                tombstone_s3_key is not None or manifest_entry is not None
            ):
                if remote_meta is not None:
                    diffs.append(
                        DiffItem(
                            entity_type=entity_type,
                            entity_key=entity_key,
                            s3_key=s3_key,
                            diff_kind="deleted_local",
                            remote_hash=(manifest_entry or {}).get("remote_hash", ""),
                        )
                    )
                else:
                    diffs.append(
                        DiffItem(
                            entity_type=entity_type,
                            entity_key=entity_key,
                            s3_key=s3_key,
                            diff_kind="deleted_both",
                        )
                    )
                continue

            # 2. Remote-only (present in S3, missing locally and not locally deleted)
            if local_entry is None and remote_meta is not None:
                if entity_type == "file":
                    remote_hash, raw_bytes, resolved_etag = self._head_or_get_s3_file_hash(
                        s3_key, remote_meta["etag"]
                    )
                    remote_meta["resolved_hash"] = remote_hash
                    remote_meta["etag"] = resolved_etag
                    if raw_bytes is not None:
                        remote_meta["cached_bytes"] = raw_bytes
                else:
                    payload, remote_hash, resolved_etag = self._get_s3_json(s3_key)
                    remote_meta["resolved_hash"] = remote_hash
                    remote_meta["etag"] = resolved_etag
                    remote_meta["cached_payload"] = payload
                diffs.append(
                    DiffItem(
                        entity_type=entity_type,
                        entity_key=entity_key,
                        s3_key=s3_key,
                        diff_kind="remote_only",
                        remote_hash=remote_hash,
                    )
                )
                continue

            # 3. Local exists, missing on S3
            if local_entry is not None and remote_meta is None:
                local_hash, _obj = local_entry
                diff_kind = (
                    "deleted_remote" if manifest_entry is not None else "local_only"
                )
                diffs.append(
                    DiffItem(
                        entity_type=entity_type,
                        entity_key=entity_key,
                        s3_key=s3_key,
                        diff_kind=diff_kind,
                        local_hash=local_hash,
                    )
                )
                continue

            # 4. Both local and S3 exist
            assert local_entry is not None and remote_meta is not None
            local_hash, _obj = local_entry
            if (
                manifest_entry is not None
                and manifest_entry["s3_etag"]
                and manifest_entry["s3_etag"] == remote_meta["etag"]
                and manifest_entry["local_hash"] == local_hash
            ):
                in_sync_count += 1
                continue

            if entity_type == "file":
                remote_hash, raw_bytes, resolved_etag = self._head_or_get_s3_file_hash(
                    s3_key, remote_meta["etag"]
                )
                remote_meta["resolved_hash"] = remote_hash
                remote_meta["etag"] = resolved_etag
                if raw_bytes is not None:
                    remote_meta["cached_bytes"] = raw_bytes
            else:
                payload, remote_hash, resolved_etag = self._get_s3_json(s3_key)
                remote_meta["resolved_hash"] = remote_hash
                remote_meta["etag"] = resolved_etag
                remote_meta["cached_payload"] = payload

            if local_hash == remote_hash:
                in_sync_count += 1
                continue

            if manifest_entry is not None:
                local_changed = local_hash != manifest_entry["local_hash"]
                remote_changed = remote_hash != manifest_entry["remote_hash"]
                if remote_changed and not local_changed:
                    diff_kind = "modified_remote"
                elif local_changed and not remote_changed:
                    diff_kind = "modified_local"
                else:
                    diff_kind = "conflict"
            else:
                diff_kind = "conflict"

            diffs.append(
                DiffItem(
                    entity_type=entity_type,
                    entity_key=entity_key,
                    s3_key=s3_key,
                    diff_kind=diff_kind,
                    local_hash=local_hash,
                    remote_hash=remote_hash,
                )
            )

        return diffs, in_sync_count, local_entities, remote_objects, manifest, tombstones

    def compare(self, record_diffs: bool = False) -> SyncReport:
        """Compare local SQLite data and files with S3 without mutating S3."""
        diffs, in_sync_count, local_entities, remote_objects, _manifest, _tombstones = (
            self._inspect_differences()
        )
        report = SyncReport(
            user_id=self.config.user_id,
            bucket=self.config.bucket,
            user_prefix=self.config.user_prefix,
            mode="compare",
            diffs=diffs,
            in_sync_count=in_sync_count,
        )
        if record_diffs:
            with self.database.write_transaction() as connection:
                for item in diffs:
                    self._log_diff(connection, item)
                for (entity_type, entity_key), (local_hash, obj) in local_entities.items():
                    if entity_type == "file" and isinstance(obj, Path):
                        remote_meta = remote_objects.get(("file", entity_key), {})
                        self._upsert_synced_file(
                            connection,
                            entity_key,
                            local_hash,
                            obj.stat().st_size,
                            remote_meta.get("s3_key", self._s3_key_for("file", entity_key)),
                            remote_meta.get("etag", ""),
                        )
        return report

    def _apply_pull_item(
        self,
        entity_type: str,
        entity_key: str,
        remote_meta: dict[str, Any],
        report: SyncReport,
        diff_kind: str,
    ) -> None:
        s3_key = str(remote_meta["s3_key"])
        if entity_type == "file":
            data = remote_meta.get("cached_bytes")
            if data is None:
                response = self.s3.get_object(Bucket=self.config.bucket, Key=s3_key)
                data = response["Body"].read()
                remote_meta["etag"] = str(response.get("ETag", remote_meta.get("etag", ""))).strip('"')
            rel_path = _validate_relative_path(entity_key)
            target = (self.app_data_dir / rel_path).resolve()
            target.relative_to(self.app_data_dir.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            etag = str(remote_meta.get("etag", ""))
            item = DiffItem(
                entity_type=entity_type,
                entity_key=entity_key,
                s3_key=s3_key,
                diff_kind=diff_kind,
                action_taken="pulled_file",
                remote_hash=digest,
                details={"size_bytes": len(data)},
            )
            with self.database.write_transaction() as connection:
                self._upsert_synced_file(
                    connection, entity_key, digest, len(data), s3_key, etag
                )
                self._upsert_manifest(
                    connection, "file", entity_key, s3_key, digest, digest, etag
                )
                connection.execute(
                    "DELETE FROM sync_tombstones WHERE entity_type = 'file' AND entity_key = ?",
                    (entity_key,),
                )
                self._log_diff(connection, item)
            report.pulled_files += 1
            report.diffs.append(item)
            return

        payload = remote_meta.get("cached_payload")
        if payload is None:
            payload, remote_hash, etag = self._get_s3_json(s3_key)
        else:
            remote_hash = str(remote_meta.get("resolved_hash") or canonical_hash(payload))
            etag = str(remote_meta.get("etag", ""))

        item = DiffItem(
            entity_type=entity_type,
            entity_key=entity_key,
            s3_key=s3_key,
            diff_kind=diff_kind,
            action_taken="pulled_to_sqlite",
            remote_hash=remote_hash,
        )
        with self.database.write_transaction() as connection:
            if entity_type == "distillation":
                self._upsert_distillation_to_sqlite(connection, payload)
            elif entity_type == "spectrum":
                self._upsert_spectrum_to_sqlite(connection, payload)
            elif entity_type == "setting":
                self._upsert_setting_to_sqlite(connection, payload)
            elif entity_type == "history":
                self._upsert_history_to_sqlite(connection, payload)
            else:
                raise ValueError(f"Unsupported entity type: {entity_type}")

            single: dict[tuple[str, str], tuple[str, dict[str, Any] | Path]] = {}
            if entity_type == "distillation":
                self._collect_distillations(connection, single, only_key=entity_key)
            elif entity_type == "spectrum":
                self._collect_spectrums(connection, single, only_key=entity_key)
            elif entity_type == "setting":
                self._collect_settings(connection, single, only_key=entity_key)
            elif entity_type == "history":
                self._collect_history(connection, single, only_key=entity_key)
            local_hash = (
                single[(entity_type, entity_key)][0]
                if (entity_type, entity_key) in single
                else remote_hash
            )
            self._upsert_manifest(
                connection, entity_type, entity_key, s3_key, local_hash, remote_hash, etag
            )
            self._log_diff(connection, item)
        report.pulled_to_sqlite += 1
        report.diffs.append(item)

    def _apply_push_item(
        self,
        entity_type: str,
        entity_key: str,
        local_obj: dict[str, Any] | Path,
        report: SyncReport,
        diff_kind: str,
    ) -> None:
        if entity_type == "file":
            assert isinstance(local_obj, Path)
            file_size = local_obj.stat().st_size
            s3_key, digest, etag = self._put_s3_file(entity_key, local_obj)
        else:
            assert isinstance(local_obj, dict)
            file_size = 0
            s3_key, digest, etag = self._put_s3_json(entity_type, entity_key, local_obj)

        item = DiffItem(
            entity_type=entity_type,
            entity_key=entity_key,
            s3_key=s3_key,
            diff_kind=diff_kind,
            action_taken="pushed_to_s3",
            local_hash=digest,
        )
        with self.database.write_transaction() as connection:
            if entity_type == "file":
                self._upsert_synced_file(
                    connection,
                    entity_key,
                    digest,
                    file_size,
                    s3_key,
                    etag,
                )
            self._upsert_manifest(
                connection, entity_type, entity_key, s3_key, digest, digest, etag
            )
            connection.execute(
                "DELETE FROM sync_tombstones WHERE entity_type = ? AND entity_key = ?",
                (entity_type, entity_key),
            )
            self._log_diff(connection, item)
        report.pushed_to_s3 += 1
        report.diffs.append(item)

    def _apply_cloud_delete(
        self,
        entity_type: str,
        entity_key: str,
        s3_key: str,
        report: SyncReport,
        diff_kind: str,
        remote_exists: bool,
    ) -> None:
        if remote_exists:
            self._delete_s3_object(s3_key)
            report.deleted_from_s3 += 1

        item = (
            DiffItem(
                entity_type=entity_type,
                entity_key=entity_key,
                s3_key=s3_key,
                diff_kind=diff_kind,
                action_taken="deleted_from_s3",
            )
            if remote_exists
            else None
        )
        with self.database.write_transaction() as connection:
            connection.execute(
                "DELETE FROM sync_tombstones WHERE entity_type = ? AND entity_key = ?",
                (entity_type, entity_key),
            )
            connection.execute(
                "DELETE FROM sync_manifest WHERE entity_type = ? AND entity_key = ?",
                (entity_type, entity_key),
            )
            if entity_type == "file":
                connection.execute(
                    "DELETE FROM synced_files WHERE relative_path = ?", (entity_key,)
                )
            if item is not None:
                self._log_diff(connection, item)
        if item is not None:
            report.diffs.append(item)

    def _apply_local_delete(
        self,
        entity_type: str,
        entity_key: str,
        s3_key: str,
        report: SyncReport,
        diff_kind: str,
    ) -> None:
        item = DiffItem(
            entity_type=entity_type,
            entity_key=entity_key,
            s3_key=s3_key,
            diff_kind=diff_kind,
            action_taken="deleted_locally",
        )
        with self.database.write_transaction() as connection:
            self._delete_entity_from_sqlite(connection, entity_type, entity_key)
            connection.execute(
                "DELETE FROM sync_manifest WHERE entity_type = ? AND entity_key = ?",
                (entity_type, entity_key),
            )
            self._log_diff(connection, item)
        report.deleted_locally += 1
        report.diffs.append(item)

    def pull(
        self, delete_missing_local: bool = False, restore_all: bool = False
    ) -> SyncReport:
        """Retrieve S3 objects under user_prefix and store any differences into SQLite3."""
        diffs, in_sync_count, _local_entities, remote_objects, _manifest, _tombstones = (
            self._inspect_differences()
        )
        report = SyncReport(
            user_id=self.config.user_id,
            bucket=self.config.bucket,
            user_prefix=self.config.user_prefix,
            mode="pull",
            in_sync_count=in_sync_count,
        )
        pull_kinds = {"remote_only", "modified_remote", "conflict"}
        if restore_all:
            pull_kinds |= {"modified_local", "deleted_local"}

        for diff in diffs:
            key = (diff.entity_type, diff.entity_key)
            if diff.diff_kind in pull_kinds and key in remote_objects:
                self._apply_pull_item(
                    diff.entity_type,
                    diff.entity_key,
                    remote_objects[key],
                    report,
                    diff.diff_kind,
                )
            elif diff.diff_kind == "deleted_remote" and delete_missing_local:
                self._apply_local_delete(
                    diff.entity_type,
                    diff.entity_key,
                    diff.s3_key,
                    report,
                    diff.diff_kind,
                )
            else:
                skipped = DiffItem(
                    entity_type=diff.entity_type,
                    entity_key=diff.entity_key,
                    s3_key=diff.s3_key,
                    diff_kind=diff.diff_kind,
                    action_taken="skipped",
                    local_hash=diff.local_hash,
                    remote_hash=diff.remote_hash,
                )
                report.diffs.append(skipped)
        return report

    def push(self, delete_on_cloud: bool = True) -> SyncReport:
        """Compare local SQLite data and files with S3, push changes under user_id prefix, and propagate deletions."""
        diffs, in_sync_count, local_entities, _remote_objects, _manifest, _tombstones = (
            self._inspect_differences()
        )
        report = SyncReport(
            user_id=self.config.user_id,
            bucket=self.config.bucket,
            user_prefix=self.config.user_prefix,
            mode="push",
            in_sync_count=in_sync_count,
        )
        for diff in diffs:
            key = (diff.entity_type, diff.entity_key)
            if diff.diff_kind in {
                "local_only",
                "modified_local",
                "deleted_remote",
                "conflict",
            }:
                local_entry = local_entities.get(key)
                if local_entry is not None:
                    self._apply_push_item(
                        diff.entity_type,
                        diff.entity_key,
                        local_entry[1],
                        report,
                        diff.diff_kind,
                    )
            elif diff.diff_kind == "deleted_local":
                if delete_on_cloud:
                    self._apply_cloud_delete(
                        diff.entity_type,
                        diff.entity_key,
                        diff.s3_key,
                        report,
                        diff.diff_kind,
                        remote_exists=True,
                    )
                else:
                    report.diffs.append(
                        DiffItem(
                            entity_type=diff.entity_type,
                            entity_key=diff.entity_key,
                            s3_key=diff.s3_key,
                            diff_kind=diff.diff_kind,
                            action_taken="skipped",
                            remote_hash=diff.remote_hash,
                        )
                    )
            elif diff.diff_kind == "deleted_both":
                self._apply_cloud_delete(
                    diff.entity_type,
                    diff.entity_key,
                    diff.s3_key,
                    report,
                    diff.diff_kind,
                    remote_exists=False,
                )
            else:
                report.diffs.append(
                    DiffItem(
                        entity_type=diff.entity_type,
                        entity_key=diff.entity_key,
                        s3_key=diff.s3_key,
                        diff_kind=diff.diff_kind,
                        action_taken="skipped",
                        local_hash=diff.local_hash,
                        remote_hash=diff.remote_hash,
                    )
                )
        return report

    def sync(
        self,
        conflict_policy: str = "s3",
        propagate_remote_deletes: bool = False,
    ) -> SyncReport:
        """Compare S3 and SQLite/files: store S3 diffs in SQLite, push local diffs, and delete local deletions on S3."""
        if conflict_policy not in {"s3", "local"}:
            raise ValueError("conflict_policy must be 's3' or 'local'.")
        diffs, in_sync_count, local_entities, remote_objects, _manifest, _tombstones = (
            self._inspect_differences()
        )
        report = SyncReport(
            user_id=self.config.user_id,
            bucket=self.config.bucket,
            user_prefix=self.config.user_prefix,
            mode="sync",
            in_sync_count=in_sync_count,
        )
        for diff in diffs:
            key = (diff.entity_type, diff.entity_key)
            if diff.diff_kind == "deleted_local":
                self._apply_cloud_delete(
                    diff.entity_type,
                    diff.entity_key,
                    diff.s3_key,
                    report,
                    diff.diff_kind,
                    remote_exists=True,
                )
            elif diff.diff_kind == "deleted_both":
                self._apply_cloud_delete(
                    diff.entity_type,
                    diff.entity_key,
                    diff.s3_key,
                    report,
                    diff.diff_kind,
                    remote_exists=False,
                )
            elif diff.diff_kind in {"remote_only", "modified_remote"}:
                self._apply_pull_item(
                    diff.entity_type,
                    diff.entity_key,
                    remote_objects[key],
                    report,
                    diff.diff_kind,
                )
            elif diff.diff_kind in {"local_only", "modified_local"}:
                self._apply_push_item(
                    diff.entity_type,
                    diff.entity_key,
                    local_entities[key][1],
                    report,
                    diff.diff_kind,
                )
            elif diff.diff_kind == "deleted_remote":
                if propagate_remote_deletes:
                    self._apply_local_delete(
                        diff.entity_type,
                        diff.entity_key,
                        diff.s3_key,
                        report,
                        diff.diff_kind,
                    )
                else:
                    self._apply_push_item(
                        diff.entity_type,
                        diff.entity_key,
                        local_entities[key][1],
                        report,
                        diff.diff_kind,
                    )
            elif diff.diff_kind == "conflict":
                if conflict_policy == "s3":
                    self._apply_pull_item(
                        diff.entity_type,
                        diff.entity_key,
                        remote_objects[key],
                        report,
                        diff.diff_kind,
                    )
                else:
                    self._apply_push_item(
                        diff.entity_type,
                        diff.entity_key,
                        local_entities[key][1],
                        report,
                        diff.diff_kind,
                    )

        file_updates = [
            (
                entity_key,
                local_hash,
                obj.stat().st_size,
                remote_objects[("file", entity_key)]["s3_key"],
                remote_objects[("file", entity_key)].get("etag", ""),
            )
            for (entity_type, entity_key), (local_hash, obj) in local_entities.items()
            if entity_type == "file"
            and isinstance(obj, Path)
            and ("file", entity_key) in remote_objects
        ]
        if file_updates:
            with self.database.write_transaction() as connection:
                for entity_key, local_hash, size_bytes, s3_key, etag in file_updates:
                    self._upsert_synced_file(
                        connection, entity_key, local_hash, size_bytes, s3_key, etag
                    )
        return report

    @staticmethod
    def _friendly_setting_label(key: str, value: str) -> str:
        friendly_names = {
            "theme": "Theme",
            "accent": "Accent Color",
            "home_background": "Homepage Background",
            "sidebar_width": "Sidebar Width",
            "last_opened_spectrum_id": "Last Opened Note",
            "last_closed_distillation_id": "Last Closed Summary",
        }
        title = friendly_names.get(key, key.replace("_", " ").strip().title())
        if key in {"theme", "accent"} and value:
            return f"{title}: {value.title()}"
        if key == "home_background":
            return f"{title}: {Path(value).name}" if value else f"{title}: Default"
        return title

    @classmethod
    def _summarize_entity(
        cls,
        entity_type: str,
        entity_key: str,
        payload: dict[str, Any] | Path | None = None,
    ) -> StorageItemSummary:
        if entity_type == "distillation":
            title = (
                str(payload.get("title") or "").strip()
                if isinstance(payload, dict)
                else ""
            ) or "Untitled Summary"
            mode = (
                str(payload.get("mode") or "")
                if isinstance(payload, dict)
                else ""
            )
            category = "Comparison" if mode == "compare" else "Summary"
            return StorageItemSummary(entity_type, entity_key, title, category)

        if entity_type == "spectrum":
            title = (
                str(payload.get("title") or "").strip()
                if isinstance(payload, dict)
                else ""
            ) or "Untitled Research Note"
            block_count = (
                len(payload.get("blocks") or [])
                if isinstance(payload, dict)
                else 0
            )
            category = (
                f"Research Note ({block_count} blocks)"
                if block_count
                else "Research Note"
            )
            return StorageItemSummary(entity_type, entity_key, title, category)

        if entity_type == "setting":
            value = (
                str(payload.get("value") or "")
                if isinstance(payload, dict)
                else ""
            )
            return StorageItemSummary(
                entity_type,
                entity_key,
                cls._friendly_setting_label(entity_key, value),
                "Preference",
            )

        if entity_type == "history":
            title = (
                str(payload.get("title") or "").strip()
                if isinstance(payload, dict)
                else ""
            )
            url = (
                str(payload.get("url") or "").strip()
                if isinstance(payload, dict)
                else ""
            )
            label = title or url or "Visited Page"
            return StorageItemSummary(entity_type, entity_key, label, "History")

        name = Path(entity_key).name
        ext = Path(entity_key).suffix.lower()
        category = (
            "Image"
            if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".svg"}
            else "File"
        )
        return StorageItemSummary(entity_type, entity_key, name, category)

    @classmethod
    def list_local_overview(
        cls,
        database: Database,
        app_data_dir: str | Path | None = None,
        username: str | None = None,
    ) -> list[StorageItemSummary]:
        """Return human-readable local items without contacting S3."""
        resolved_dir = (
            Path(app_data_dir)
            if app_data_dir is not None
            else database.path.parent
        )
        active_user = (
            username.strip()
            if username is not None
            else (load_temp_username() or "")
        )
        helper = cls(
            database=database,
            config=S3StorageConfig(
                user_id=active_user,
                bucket=DEFAULT_S3_BUCKET,
            ),
            app_data_dir=resolved_dir,
            s3_client=object(),
        )
        local_entities = helper._load_local_entities()
        return [
            cls._summarize_entity(entity_type, entity_key, obj)
            for (entity_type, entity_key), (_digest, obj) in sorted(
                local_entities.items(),
                key=lambda item: (item[0][0], item[0][1]),
            )
        ]

    def get_storage_overview(self, fetch_remote: bool = True) -> StorageOverview:
        """Return human-readable lists of items stored locally and on the cloud."""
        local_entities = self._load_local_entities()
        local_items = [
            self._summarize_entity(entity_type, entity_key, obj)
            for (entity_type, entity_key), (_digest, obj) in sorted(
                local_entities.items(),
                key=lambda item: (item[0][0], item[0][1]),
            )
        ]

        cloud_items: list[StorageItemSummary] = []
        if fetch_remote:
            remote_objects = self._list_s3_objects()
            manifest = self._load_manifest()
            for (entity_type, entity_key), meta in sorted(
                remote_objects.items(),
                key=lambda item: (item[0][0], item[0][1]),
            ):
                payload: dict[str, Any] | Path | None = None
                if entity_type != "file":
                    manifest_entry = manifest.get((entity_type, entity_key))
                    local_entry = local_entities.get((entity_type, entity_key))
                    if (
                        manifest_entry is not None
                        and manifest_entry["s3_etag"]
                        and manifest_entry["s3_etag"] == meta["etag"]
                        and local_entry is not None
                        and isinstance(local_entry[1], dict)
                    ):
                        payload = local_entry[1]
                    else:
                        payload, _digest, _etag = self._get_s3_json(meta["s3_key"])
                cloud_items.append(
                    self._summarize_entity(entity_type, entity_key, payload)
                )

        return StorageOverview(
            username=self.config.user_id,
            local_items=local_items,
            cloud_items=cloud_items,
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for cloud comparison and backup sync."""
    parser = argparse.ArgumentParser(
        description=(
            "Compare, retrieve, upload, and delete-sync Prism SQLite data "
            "and local files with cloud backup using a temporary username text file."
        )
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="sync",
        choices=("sync", "compare", "pull", "push"),
        help="Operation to run (default: sync).",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Path to .env file (defaults to PrototypeV3/.env).",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional SQLite database path (defaults to Prism AppDataLocation).",
    )
    parser.add_argument(
        "--app-data-dir",
        default=None,
        help="Optional app-data directory containing images/ (defaults to DB parent).",
    )
    parser.add_argument(
        "--username",
        "--usernumber",
        "--user-id",
        dest="username",
        default=None,
        help="Username to save temporarily and use as the cloud prefix.",
    )
    parser.add_argument(
        "--username-file",
        default=None,
        help=f"Path to temporary username text file (defaults to {DEFAULT_USERNAME_FILE}).",
    )
    parser.add_argument(
        "--bucket",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--conflict-policy",
        choices=("s3", "local"),
        default="s3",
        help="Which side wins on conflict during sync (default: s3).",
    )
    parser.add_argument(
        "--record-compare-diffs",
        action="store_true",
        help="Record compare-mode differences into SQLite sync_diff_log.",
    )
    parser.add_argument(
        "--propagate-remote-deletes",
        action="store_true",
        help="Delete local records/files if they were deleted from cloud backup.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the sync report as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for comparing and syncing Prism storage with cloud backup."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        entered_username = args.username
        if entered_username:
            save_temp_username(entered_username, args.username_file)
        elif not load_temp_username(args.username_file) and sys.stdin.isatty():
            entered_username = input("Enter username: ").strip()
            if entered_username:
                save_temp_username(entered_username, args.username_file)

        config = S3StorageConfig.from_env(
            env_file=args.env_file,
            username_file=args.username_file,
            bucket_override=args.bucket,
        )
        database = Database(path=args.db_path)
        app_data_dir = (
            Path(args.app_data_dir) if args.app_data_dir else database.path.parent
        )
        syncer = S3StorageSync(
            database=database,
            config=config,
            app_data_dir=app_data_dir,
        )
        if args.action == "compare":
            report = syncer.compare(record_diffs=args.record_compare_diffs)
        elif args.action == "pull":
            report = syncer.pull(
                delete_missing_local=args.propagate_remote_deletes
            )
        elif args.action == "push":
            report = syncer.push(delete_on_cloud=True)
        else:
            report = syncer.sync(
                conflict_policy=args.conflict_policy,
                propagate_remote_deletes=args.propagate_remote_deletes,
            )
    except (ValueError, ClientError, sqlite3.Error, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"[{report.mode.upper()}] username={report.user_id}")
        print(
            f"  in_sync={report.in_sync_count} "
            f"pulled_to_sqlite={report.pulled_to_sqlite} "
            f"pulled_files={report.pulled_files} "
            f"pushed_to_cloud={report.pushed_to_s3} "
            f"deleted_from_cloud={report.deleted_from_s3} "
            f"deleted_locally={report.deleted_locally}"
        )
        for item in report.diffs:
            print(
                f"  - {item.entity_type}:{item.entity_key} "
                f"({item.diff_kind} -> {item.action_taken})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

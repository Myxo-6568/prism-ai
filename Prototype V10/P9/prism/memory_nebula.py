"""Direct browsing-history visualization data and local Memory Nebula cache."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal, pyqtSlot

from prism.storage import HistoryRepository
from prism.telemetry import track_event

HISTORY_DISPLAY_LIMIT = 500
MAX_VISIBLE_URL_LENGTH = 250


def sanitize_history_url(value: str) -> str:
    """Keep useful URL context while dropping credentials, query strings, and fragments."""
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        if parsed.scheme.lower() not in {"http", "https"} or not hostname:
            return ""
        host = hostname.encode("idna").decode("ascii")
        if ":" in host:
            host = f"[{host}]"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urlunsplit(
            (parsed.scheme.lower(), host, parsed.path[:MAX_VISIBLE_URL_LENGTH], "", "")
        )
    except (UnicodeError, ValueError):
        return ""


def history_payload(records: list[Any]) -> list[dict[str, Any]]:
    """Represent every History-dialog record as an independent graph datapoint."""
    payload: list[dict[str, Any]] = []
    for record in records:
        url = sanitize_history_url(str(record.url))
        try:
            parsed = urlsplit(url)
            domain = parsed.hostname or "Other"
        except ValueError:
            domain = "Other"
        title = re.sub(r"\s+", " ", str(record.title)).strip()
        name = title or (parsed.path.rstrip("/").rsplit("/", 1)[-1] if url else "")
        name = name[:180] or domain
        try:
            visits = max(1, int(record.visit_count))
        except (TypeError, ValueError, OverflowError):
            visits = 1
        history_id = str(record.id)
        payload.append(
            {
                "id": f"history-{history_id}",
                "history_id": history_id,
                "domain": domain,
                "name": name,
                "title": title[:500],
                "url": url,
                "visits": visits,
                "last_visited": str(record.visited_at)[:40],
                "weight": min(10, max(1, visits)),
                "summary": title or url or domain,
                "urls": [url] if url else [],
            }
        )
    return payload


def history_fingerprint(history: list[dict[str, Any]]) -> str:
    """Return a stable fingerprint for the exact History-dialog snapshot."""
    encoded = json.dumps(history, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_history_graph(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Build one node per saved history row, grouped only by its domain."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in history:
        grouped.setdefault(record["domain"], []).append(record)

    categories: list[dict[str, Any]] = []
    for domain, entities in grouped.items():
        category_id = "domain-" + hashlib.sha256(domain.encode("utf-8")).hexdigest()[:16]
        categories.append(
            {"id": category_id, "name": domain, "entities": entities}
        )

    edges = [
        {
            "source": "me",
            "target": entity["id"],
            "style": "solid",
        }
        for category in categories
        for entity in category["entities"]
    ]
    return {
        "root": {"id": "me", "name": "Me"},
        "categories": categories,
        "edges": edges,
        "generated_at": int(time.time()),
        "history_count": len(history),
    }


def _cache_path(repository: HistoryRepository, username: str) -> Path:
    user_hash = hashlib.sha256(username.strip().encode("utf-8")).hexdigest()[:20]
    return repository.database.path.with_name(f"memory-nebula-{user_hash}.json")


def _read_cache(path: Path, fingerprint: str) -> dict[str, Any] | None:
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(cached, dict)
        or cached.get("history_fingerprint") != fingerprint
        or not isinstance(cached.get("graph"), dict)
    ):
        return None
    graph = cached["graph"]
    if (
        not isinstance(graph.get("root"), dict)
        or graph["root"].get("id") != "me"
        or not isinstance(graph.get("categories"), list)
        or not isinstance(graph.get("edges"), list)
    ):
        return None
    entities = [
        entity
        for category in graph["categories"]
        if isinstance(category, dict) and isinstance(category.get("entities"), list)
        for entity in category["entities"]
        if isinstance(entity, dict)
    ]
    if (
        len(entities) != graph.get("history_count")
        or len({entity.get("id") for entity in entities}) != len(entities)
    ):
        return None
    return graph


def _write_cache(path: Path, fingerprint: str, graph: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    temporary_path.write_text(
        json.dumps(
            {
                "cached_at": int(time.time()),
                "history_fingerprint": fingerprint,
                "graph": graph,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    temporary_path.replace(path)


def analyze_history(
    repository: HistoryRepository, force_refresh: bool = False
) -> tuple[dict[str, Any], bool]:
    """Load every row displayed in History and return its direct graph representation."""
    username = repository.active_username()
    records = repository.search_history(
        limit=HISTORY_DISPLAY_LIMIT, username=username
    )
    history = history_payload(records)
    fingerprint = history_fingerprint(history)
    cache_path = _cache_path(repository, username)
    if not force_refresh:
        cached_graph = _read_cache(cache_path, fingerprint)
        if cached_graph is not None:
            return cached_graph, True
    graph = build_history_graph(history)
    _write_cache(cache_path, fingerprint, graph)
    return graph, False


class MemoryNebulaSignals(QObject):
    """Signals for background graph loading."""

    finished = pyqtSignal(object, bool)
    error = pyqtSignal(str)


class MemoryNebulaBridge(QObject):
    """Expose the explicit history refresh action to the local Nebula document."""

    refreshRequested = pyqtSignal()

    @pyqtSlot()
    def refresh_history(self) -> None:
        self.refreshRequested.emit()


class MemoryNebulaWorker(QRunnable):
    """Load and cache the current user's history graph off the UI thread."""

    def __init__(
        self, repository: HistoryRepository, force_refresh: bool = False
    ) -> None:
        super().__init__()
        self.repository = repository
        self.force_refresh = force_refresh
        self.signals = MemoryNebulaSignals()

    def run(self) -> None:
        try:
            with track_event("memory_nebula"):
                graph, from_cache = analyze_history(
                    self.repository, force_refresh=self.force_refresh
                )
        except Exception as exc:
            self.signals.error.emit(str(exc))
            return
        self.signals.finished.emit(graph, from_cache)

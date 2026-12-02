"""Best-effort, non-blocking telemetry for Prism."""

from __future__ import annotations

import json
import math
import ssl
import threading
import time
import uuid
from contextlib import closing, contextmanager
from typing import Any, Iterator
from urllib.request import Request, urlopen

import certifi
from PyQt6.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

BASE_URL = "https://browser-dashboard.onrender.com"
DEVICE_ID_SETTING = "telemetry_device_id"


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    rank = max(1, math.ceil(percentile * len(values)))
    return values[rank - 1]


class TelemetryClient(QObject):
    """Send browser telemetry without waiting for network requests."""

    BASE_URL = BASE_URL
    testEventFinished = pyqtSignal(bool, str)
    requestCountChanged = pyqtSignal(int)
    requestTallyFailed = pyqtSignal(str)
    aiRequestStatsChanged = pyqtSignal(int, int)
    aiRequestTallyFailed = pyqtSignal(str)

    def __init__(self, database=None, parent: QObject | None = None):
        super().__init__(parent)
        self.database = database
        self._device_id: str | None = None
        self._device_id_lock = threading.Lock()
        self._request_count = 0
        self._request_count_lock = threading.Lock()
        self._ai_request_count = 0
        self._ai_request_count_lock = threading.Lock()
        self._heartbeat_timer: QTimer | None = None
        self._load_device_id()

    def _load_device_id(self) -> None:
        if self.database is None:
            return
        try:
            with self.database.write_transaction() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_identity (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        device_id TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_request_tally (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        total_requests INTEGER NOT NULL DEFAULT 0,
                        telemetry_requests INTEGER NOT NULL DEFAULT 0,
                        heartbeat_requests INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_request_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        endpoint TEXT NOT NULL,
                        requested_at REAL NOT NULL,
                        duration_sec REAL,
                        accepted INTEGER
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_telemetry_request_time
                    ON telemetry_request_log(requested_at)
                    """
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_request_tally (id)
                    VALUES (1)
                    """
                )
                tally = connection.execute(
                    """
                    SELECT total_requests FROM telemetry_request_tally WHERE id = 1
                    """
                ).fetchone()
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_ai_tally (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        total_requests INTEGER NOT NULL DEFAULT 0,
                        distill_requests INTEGER NOT NULL DEFAULT 0,
                        spectrum_requests INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_ai_tally (id)
                    VALUES (1)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_ai_request_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        feature TEXT NOT NULL,
                        requested_at REAL NOT NULL,
                        duration_sec REAL,
                        succeeded INTEGER
                    )
                    """
                )
                ai_log_columns = {
                    row["name"]
                    for row in connection.execute(
                        "PRAGMA table_info(telemetry_ai_request_log)"
                    ).fetchall()
                }
                if "duration_sec" not in ai_log_columns:
                    connection.execute(
                        "ALTER TABLE telemetry_ai_request_log ADD COLUMN duration_sec REAL"
                    )
                if "succeeded" not in ai_log_columns:
                    connection.execute(
                        "ALTER TABLE telemetry_ai_request_log ADD COLUMN succeeded INTEGER"
                    )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_telemetry_ai_request_time
                    ON telemetry_ai_request_log(requested_at)
                    """
                )
                row = connection.execute(
                    "SELECT device_id FROM telemetry_identity WHERE id = 1"
                ).fetchone()
                ai_tally = connection.execute(
                    "SELECT total_requests FROM telemetry_ai_tally WHERE id = 1"
                ).fetchone()
                try:
                    stored_id = uuid.UUID(str(row["device_id"])) if row else None
                except (ValueError, TypeError, AttributeError):
                    stored_id = None
                if stored_id is None or stored_id.version != 4:
                    stored_id = uuid.uuid4()
                    connection.execute(
                        """
                        INSERT INTO telemetry_identity (id, device_id)
                        VALUES (1, ?)
                        ON CONFLICT(id) DO UPDATE SET device_id = excluded.device_id
                        """,
                        (str(stored_id),),
                    )
                with self._device_id_lock:
                    self._device_id = str(stored_id)
                with self._request_count_lock:
                    self._request_count = int(tally["total_requests"])
                with self._ai_request_count_lock:
                    self._ai_request_count = int(ai_tally["total_requests"])
        except Exception:
            with self._device_id_lock:
                self._device_id = None

    @property
    def device_id(self) -> str | None:
        with self._device_id_lock:
            return self._device_id

    @property
    def request_count(self) -> int:
        with self._request_count_lock:
            return self._request_count

    @property
    def ai_request_count(self) -> int:
        with self._ai_request_count_lock:
            return self._ai_request_count

    def get_ai_request_stats(self) -> tuple[int, int]:
        """Return lifetime AI requests and requests started in the last minute."""
        if self.database is None:
            return self.ai_request_count, 0
        now = time.time()
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                "SELECT total_requests FROM telemetry_ai_tally WHERE id = 1"
            ).fetchone()
            recent = connection.execute(
                """
                SELECT COUNT(*) AS request_count
                FROM telemetry_ai_request_log
                WHERE requested_at >= ?
                """,
                (now - 60,),
            ).fetchone()
        total = int(row["total_requests"]) if row else self.ai_request_count
        per_minute = int(recent["request_count"]) if recent else 0
        with self._ai_request_count_lock:
            self._ai_request_count = total
        return total, per_minute

    def record_ai_request(self, feature: str) -> int:
        """Persist the start of one actual Gemini API attempt and return its row ID."""
        counter_column = {
            "tab_distill": "distill_requests",
            "spectrum": "spectrum_requests",
        }.get(feature)
        if counter_column is None:
            raise ValueError(f"Unknown AI request feature: {feature}")
        if self.database is None:
            raise RuntimeError("AI request tally database is unavailable.")
        now = time.time()
        with self.database.write_transaction() as connection:
            connection.execute(
                f"""
                UPDATE telemetry_ai_tally
                SET total_requests = total_requests + 1,
                    {counter_column} = {counter_column} + 1
                WHERE id = 1
                """
            )
            cursor = connection.execute(
                """
                INSERT INTO telemetry_ai_request_log (feature, requested_at)
                VALUES (?, ?)
                """,
                (feature, now),
            )
            request_id = int(cursor.lastrowid)
            connection.execute(
                "DELETE FROM telemetry_ai_request_log WHERE requested_at < ?",
                (now - 86_400,),
            )
            total_row = connection.execute(
                "SELECT total_requests FROM telemetry_ai_tally WHERE id = 1"
            ).fetchone()
            recent_row = connection.execute(
                """
                SELECT COUNT(*) AS request_count
                FROM telemetry_ai_request_log
                WHERE requested_at >= ?
                """,
                (now - 60,),
            ).fetchone()
        total = int(total_row["total_requests"])
        per_minute = int(recent_row["request_count"])
        with self._ai_request_count_lock:
            self._ai_request_count = total
        self.aiRequestStatsChanged.emit(total, per_minute)
        return request_id

    def complete_ai_request(
        self, request_id: int | None, duration_sec: float, succeeded: bool
    ) -> None:
        """Persist measured latency and outcome for a Gemini API attempt."""
        if request_id is None or self.database is None:
            return
        with self.database.write_transaction() as connection:
            connection.execute(
                """
                UPDATE telemetry_ai_request_log
                SET duration_sec = ?, succeeded = ?
                WHERE id = ?
                """,
                (duration_sec, int(succeeded), request_id),
            )
        self.aiRequestStatsChanged.emit(*self.get_ai_request_stats()[:2])

    def _record_request(
        self,
        endpoint: str,
        duration_sec: float | None = None,
        accepted: bool | None = None,
        requested_at: float | None = None,
    ) -> int | None:
        if self.database is None:
            return None
        column = {
            "telemetry": "telemetry_requests",
            "heartbeat": "heartbeat_requests",
        }.get(endpoint)
        if column is None:
            raise ValueError(f"Unknown telemetry endpoint: {endpoint}")
        with self.database.write_transaction() as connection:
            connection.execute(
                f"""
                UPDATE telemetry_request_tally
                SET total_requests = total_requests + 1,
                    {column} = {column} + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = 1
                """
            )
            row = connection.execute(
                "SELECT total_requests FROM telemetry_request_tally WHERE id = 1"
            ).fetchone()
            connection.execute(
                """
                INSERT INTO telemetry_request_log (
                    endpoint, requested_at, duration_sec, accepted
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    endpoint,
                    time.time() if requested_at is None else requested_at,
                    duration_sec,
                    None if accepted is None else int(accepted),
                ),
            )
            connection.execute(
                "DELETE FROM telemetry_request_log WHERE requested_at < ?",
                (time.time() - 86_400,),
            )
            count = int(row["total_requests"])
        with self._request_count_lock:
            self._request_count = count
        self.requestCountChanged.emit(count)
        return count

    def _request(self, endpoint: str, payload: dict) -> tuple[bool, str]:
        requested_at = time.time()
        started = time.perf_counter()
        result = self._post(endpoint, payload)
        duration = time.perf_counter() - started
        try:
            self._record_request(
                endpoint,
                duration_sec=duration,
                accepted=result[0],
                requested_at=requested_at,
            )
        except Exception as exc:
            self.requestTallyFailed.emit(type(exc).__name__)
        return result

    def get_dashboard_stats(self) -> dict[str, Any]:
        """Load locally persisted request totals, rates, outcomes, and latencies."""
        if self.database is None:
            raise RuntimeError("Telemetry database is unavailable.")
        now = time.time()
        cutoff = now - 60
        daily_cutoff = now - 86_400
        with closing(self.database.connect()) as connection:
            telemetry_total = connection.execute(
                "SELECT total_requests FROM telemetry_request_tally WHERE id = 1"
            ).fetchone()
            ai_total = connection.execute(
                "SELECT total_requests FROM telemetry_ai_tally WHERE id = 1"
            ).fetchone()
            telemetry_recent = connection.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN accepted = 0 THEN 1 ELSE 0 END) AS failed
                FROM telemetry_request_log
                WHERE requested_at >= ?
                """,
                (cutoff,),
            ).fetchone()
            telemetry_latency_rows = connection.execute(
                """
                SELECT duration_sec, accepted
                FROM telemetry_request_log
                WHERE duration_sec IS NOT NULL AND requested_at >= ?
                ORDER BY requested_at DESC
                """,
                (daily_cutoff,),
            ).fetchall()
            ai_recent = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM telemetry_ai_request_log
                WHERE requested_at >= ?
                """,
                (cutoff,),
            ).fetchone()
            ai_latency_rows = connection.execute(
                """
                SELECT duration_sec, succeeded
                FROM telemetry_ai_request_log
                WHERE duration_sec IS NOT NULL AND requested_at >= ?
                ORDER BY requested_at DESC
                """,
                (daily_cutoff,),
            ).fetchall()
            telemetry_failures = connection.execute(
                """
                SELECT COUNT(*) AS total FROM telemetry_request_log
                WHERE accepted = 0 AND requested_at >= ?
                """,
                (daily_cutoff,),
            ).fetchone()
            ai_failures = connection.execute(
                """
                SELECT COUNT(*) AS total FROM telemetry_ai_request_log
                WHERE succeeded = 0 AND requested_at >= ?
                """,
                (daily_cutoff,),
            ).fetchone()
            recent_events = connection.execute(
                """
                SELECT source, feature, requested_at, duration_sec, succeeded
                FROM (
                    SELECT 'AI' AS source, feature, requested_at, duration_sec,
                           succeeded
                    FROM telemetry_ai_request_log
                    UNION ALL
                    SELECT 'Telemetry' AS source, endpoint AS feature,
                           requested_at, duration_sec, accepted AS succeeded
                    FROM telemetry_request_log
                )
                ORDER BY requested_at DESC
                LIMIT 20
                """
            ).fetchall()
        telemetry_durations = [
            float(row["duration_sec"]) for row in telemetry_latency_rows
        ]
        ai_durations = [float(row["duration_sec"]) for row in ai_latency_rows]
        ai_latency_values = sorted(ai_durations)
        telemetry_latency_values = sorted(telemetry_durations)
        stats: dict[str, Any] = {
            "telemetry_requests": int(telemetry_total["total_requests"])
            if telemetry_total
            else 0,
            "telemetry_requests_per_minute": int(telemetry_recent["total"] or 0),
            "telemetry_failed_requests": int(telemetry_failures["total"]),
            "telemetry_avg_latency_sec": (
                sum(telemetry_durations) / len(telemetry_durations)
                if telemetry_durations
                else 0.0
            ),
            "telemetry_p95_latency_sec": _percentile(telemetry_latency_values, 0.95),
            "ai_requests": int(ai_total["total_requests"]) if ai_total else 0,
            "ai_requests_per_minute": int(ai_recent["total"] or 0),
            "ai_failed_requests": int(ai_failures["total"]),
            "ai_avg_latency_sec": (
                sum(ai_durations) / len(ai_durations) if ai_durations else 0.0
            ),
            "ai_p95_latency_sec": _percentile(ai_latency_values, 0.95),
            "recent_events": [
                {
                    "source": str(row["source"]),
                    "feature": str(row["feature"]),
                    "time": time.strftime(
                        "%Y-%m-%d %H:%M:%S",
                        time.localtime(float(row["requested_at"])),
                    ),
                    "latency_sec": (
                        float(row["duration_sec"])
                        if row["duration_sec"] is not None
                        else None
                    ),
                    "status": (
                        "Pending"
                        if row["succeeded"] is None
                        else "Success"
                        if row["succeeded"]
                        else "Failed"
                    ),
                }
                for row in recent_events
            ],
        }
        return stats

    def _post(self, endpoint: str, payload: dict) -> tuple[bool, str]:
        try:
            request = Request(
                f"{self.BASE_URL}/{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            context = ssl.create_default_context(cafile=certifi.where())
            with urlopen(request, timeout=5, context=context) as response:
                status = int(response.status)
            return 200 <= status < 300, f"HTTP {status}"
        except Exception as exc:
            status = getattr(exc, "code", None)
            if status is not None:
                if status == 422 and endpoint == "telemetry":
                    return False, (
                        "HTTP 422: dashboard schema rejects nullable telemetry fields"
                    )
                return False, f"HTTP {status}"
            reason = getattr(exc, "reason", None)
            if reason is not None:
                return False, f"{type(exc).__name__} ({type(reason).__name__})"
            return False, type(exc).__name__

    def _post_silently(self, endpoint: str, payload: dict) -> None:
        try:
            self._request(endpoint, payload)
        except Exception:
            pass

    def _post_test_event(self) -> None:
        payload = {
            "device_id": self.device_id,
            "feature": "telemetry_test",
            "duration_sec": None,
            "status": None,
            "error_type": None,
        }
        try:
            delivered, detail = self._request("telemetry", payload)
        except Exception as exc:
            delivered, detail = False, type(exc).__name__
        self.testEventFinished.emit(delivered, detail)

    def _send(self, endpoint: str, payload: dict) -> None:
        try:
            threading.Thread(
                target=self._post_silently,
                args=(endpoint, payload),
                daemon=True,
            ).start()
        except Exception:
            pass

    def send_test_event(self) -> None:
        """Send a privacy-minimal diagnostic event and report server acceptance."""
        try:
            threading.Thread(target=self._post_test_event, daemon=True).start()
        except Exception as exc:
            self.testEventFinished.emit(False, type(exc).__name__)

    def send_event(
        self,
        feature: str | None = None,
        duration_sec: float | None = None,
        status: str | None = None,
        error_type: str | None = None,
    ) -> None:
        self._send(
            "telemetry",
            {
                "device_id": self.device_id,
                "feature": feature,
                "duration_sec": duration_sec,
                "status": status,
                "error_type": error_type,
            },
        )

    def send_heartbeat(self) -> None:
        self._send("heartbeat", {"device_id": self.device_id})

    def start_heartbeat(
        self, parent_qobject: QObject, interval_ms: int = 30_000
    ) -> None:
        if self._heartbeat_timer is not None:
            try:
                if self._heartbeat_timer.isActive():
                    return
            except RuntimeError:
                self._heartbeat_timer = None
        timer = QTimer(parent_qobject)
        timer.setObjectName("telemetryHeartbeatTimer")
        timer.setInterval(interval_ms)
        timer.timeout.connect(self.send_heartbeat)
        self._heartbeat_timer = timer
        self.send_heartbeat()
        timer.start()


_default_client: TelemetryClient | None = None
_default_client_lock = threading.Lock()


def get_telemetry_client(database=None) -> TelemetryClient:
    """Return the shared client, attaching the app database when available."""
    global _default_client
    with _default_client_lock:
        if _default_client is None:
            _default_client = TelemetryClient(database)
        elif database is not None and _default_client.database is None:
            _default_client.database = database
            _default_client._load_device_id()
        return _default_client


def record_ai_request(feature: str) -> int | None:
    """Persist the start of one Gemini request without interrupting the operation."""
    client = get_telemetry_client()
    try:
        return client.record_ai_request(feature)
    except Exception as exc:
        client.aiRequestTallyFailed.emit(type(exc).__name__)
        return None


def complete_ai_request(
    request_id: int | None, duration_sec: float, succeeded: bool
) -> None:
    """Persist measured Gemini latency and outcome without affecting the request."""
    client = get_telemetry_client()
    try:
        client.complete_ai_request(request_id, duration_sec, succeeded)
    except Exception as exc:
        client.aiRequestTallyFailed.emit(type(exc).__name__)


class TelemetryDashboardBridge(QObject):
    """Provide persisted local request metrics to the dashboard web view."""

    statsReady = pyqtSignal(str)
    statsFailed = pyqtSignal(str)

    def __init__(self, client: TelemetryClient, parent: QObject | None = None):
        super().__init__(parent)
        self.client = client

    @pyqtSlot()
    def refresh(self) -> None:
        try:
            stats = self.client.get_dashboard_stats()
            self.statsReady.emit(json.dumps(stats))
        except Exception as exc:
            self.statsFailed.emit(type(exc).__name__)


@contextmanager
def track_event(feature: str | None) -> Iterator[None]:
    """Record an operation outcome while preserving its original exceptions."""
    try:
        started = time.perf_counter()
    except Exception:
        started = None
    try:
        yield
    except Exception as exc:
        try:
            duration = time.perf_counter() - started if started is not None else None
        except Exception:
            duration = None
        get_telemetry_client().send_event(
            feature=feature,
            duration_sec=duration,
            status="error",
            error_type=type(exc).__name__,
        )
        raise
    else:
        try:
            duration = time.perf_counter() - started if started is not None else None
        except Exception:
            duration = None
        get_telemetry_client().send_event(
            feature=feature,
            duration_sec=duration,
            status="success",
            error_type=None,
        )

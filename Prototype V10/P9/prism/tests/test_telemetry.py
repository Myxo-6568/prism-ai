"""Tests for nullable, non-blocking telemetry payloads."""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from PyQt6.QtCore import QCoreApplication, QObject
from PyQt6.QtTest import QSignalSpy

from prism.storage import Database
from prism.telemetry import (
    BASE_URL,
    TelemetryClient,
    TelemetryDashboardBridge,
    track_event,
)


class TelemetryClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_dir.name) / "prism.sqlite3")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_device_id_is_a_persistent_uuid4(self):
        first = TelemetryClient(self.database).device_id
        second = TelemetryClient(self.database).device_id
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        self.assertEqual(uuid.UUID(first).version, 4)

    def test_request_tally_persists_telemetry_and_heartbeat_attempts(self):
        client = TelemetryClient(self.database)
        changed = QSignalSpy(client.requestCountChanged)
        self.assertEqual(client.request_count, 0)

        self.assertEqual(client._record_request("telemetry"), 1)
        self.assertEqual(client._record_request("heartbeat"), 2)

        restored = TelemetryClient(self.database)
        self.assertEqual(restored.request_count, 2)
        with self.database.write_transaction() as connection:
            row = connection.execute(
                """
                SELECT total_requests, telemetry_requests, heartbeat_requests
                FROM telemetry_request_tally WHERE id = 1
                """
            ).fetchone()
        self.assertEqual(tuple(row), (2, 1, 1))
        self.assertEqual([changed[i][0] for i in range(len(changed))], [1, 2])

    def test_ai_request_counter_persists_and_reports_rolling_requests_per_minute(self):
        client = TelemetryClient(self.database)
        changed = QSignalSpy(client.aiRequestStatsChanged)
        with patch("prism.telemetry.time.time", side_effect=[1_000, 1_000, 1_050, 1_050, 1_050]):
            first = client.record_ai_request("tab_distill")
            client.complete_ai_request(first, 1.0, True)
            second = client.record_ai_request("spectrum")
            client.complete_ai_request(second, 3.0, False)
            self.assertEqual(client.get_ai_request_stats(), (2, 2))

        restored = TelemetryClient(self.database)
        self.assertEqual(restored.ai_request_count, 2)
        with self.database.write_transaction() as connection:
            row = connection.execute(
                """
                SELECT total_requests, distill_requests, spectrum_requests
                FROM telemetry_ai_tally WHERE id = 1
                """
            ).fetchone()
        self.assertEqual(tuple(row), (2, 1, 1))
        self.assertGreaterEqual(len(changed), 2)

    def test_ai_requests_per_minute_excludes_requests_older_than_60_seconds(self):
        client = TelemetryClient(self.database)
        with patch("prism.telemetry.time.time", side_effect=[1_000, 1_000, 1_061, 1_061, 1_061]):
            request_id = client.record_ai_request("tab_distill")
            client.complete_ai_request(request_id, 0.5, True)
            request_id = client.record_ai_request("spectrum")
            client.complete_ai_request(request_id, 0.7, True)
            self.assertEqual(client.get_ai_request_stats(), (2, 1))

    def test_dashboard_stats_include_total_rate_failures_and_percentiles(self):
        client = TelemetryClient(self.database)
        with patch("prism.telemetry.time.time", return_value=1_020):
            ai_first = client.record_ai_request("tab_distill")
            client.complete_ai_request(ai_first, 1.0, True)
            ai_second = client.record_ai_request("spectrum")
            client.complete_ai_request(ai_second, 3.0, False)
            client._record_request(
                "telemetry", duration_sec=0.1, accepted=True, requested_at=1_000
            )
            client._record_request(
                "heartbeat", duration_sec=0.3, accepted=False, requested_at=1_010
            )
            stats = client.get_dashboard_stats()
        self.assertEqual(stats["ai_requests"], 2)
        self.assertEqual(stats["ai_requests_per_minute"], 2)
        self.assertEqual(stats["ai_failed_requests"], 1)
        self.assertEqual(stats["ai_avg_latency_sec"], 2.0)
        self.assertEqual(stats["ai_p95_latency_sec"], 3.0)
        self.assertEqual(stats["telemetry_requests"], 2)
        self.assertEqual(stats["telemetry_requests_per_minute"], 2)
        self.assertEqual(stats["telemetry_failed_requests"], 1)
        self.assertAlmostEqual(stats["telemetry_avg_latency_sec"], 0.2)
        self.assertEqual(stats["telemetry_p95_latency_sec"], 0.3)
        self.assertEqual(len(stats["recent_events"]), 4)

    def test_dashboard_bridge_emits_database_metrics_as_json(self):
        import json

        client = TelemetryClient(self.database)
        bridge = TelemetryDashboardBridge(client)
        ready = QSignalSpy(bridge.statsReady)
        bridge.refresh()
        self.assertEqual(len(ready), 1)
        stats = json.loads(ready[0][0])
        self.assertEqual(stats["ai_requests"], 0)
        self.assertEqual(stats["telemetry_requests"], 0)

    def test_each_outbound_request_is_tallied_before_post(self):
        client = TelemetryClient(self.database)
        with patch.object(client, "_post", return_value=(False, "HTTP 422")) as post:
            client._post_silently(
                "telemetry",
                {
                    "device_id": client.device_id,
                    "feature": None,
                    "duration_sec": None,
                    "status": None,
                    "error_type": None,
                },
            )
        self.assertEqual(client.request_count, 1)
        post.assert_called_once()

    def test_event_posts_all_keys_and_preserves_null_values(self):
        client = TelemetryClient(self.database)
        with patch("prism.telemetry.urlopen") as urlopen:
            client._post(
                "telemetry",
                {
                    "device_id": None,
                    "feature": None,
                    "duration_sec": None,
                    "status": None,
                    "error_type": None,
                },
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, f"{client.BASE_URL}/telemetry")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(
            json.loads(request.data),
            {
                "device_id": None,
                "feature": None,
                "duration_sec": None,
                "status": None,
                "error_type": None,
            },
        )
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)
        self.assertIsNotNone(urlopen.call_args.kwargs["context"])

    def test_strict_backend_422_is_reported_as_nullable_schema_error(self):
        client = TelemetryClient(self.database)
        error = HTTPError(
            f"{client.BASE_URL}/telemetry", 422, "Unprocessable Entity", {}, None
        )
        with patch("prism.telemetry.urlopen", side_effect=error):
            delivered, detail = client._post(
                "telemetry",
                {
                    "device_id": None,
                    "feature": None,
                    "duration_sec": None,
                    "status": None,
                    "error_type": None,
                },
            )
        self.assertFalse(delivered)
        self.assertIn("nullable telemetry fields", detail)

    def test_send_uses_a_daemon_thread(self):
        client = TelemetryClient(self.database)
        with patch("prism.telemetry.threading.Thread") as thread:
            client.send_heartbeat()

        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs["daemon"])
        self.assertEqual(thread.return_value.start.call_count, 1)

    def test_test_event_is_nullable_and_reports_acceptance(self):
        client = TelemetryClient(self.database)
        with patch.object(client, "_post", return_value=(True, "HTTP 200")) as post:
            with patch("prism.telemetry.threading.Thread") as thread:
                client.send_test_event()

            self.assertTrue(thread.call_args.kwargs["daemon"])
            thread.call_args.kwargs["target"]()

        payload = post.call_args.args[1]
        self.assertEqual(payload["feature"], "telemetry_test")
        self.assertIsNone(payload["duration_sec"])
        self.assertIsNone(payload["status"])
        self.assertIsNone(payload["error_type"])

    def test_test_event_failure_reports_reason(self):
        client = TelemetryClient(self.database)
        result = QSignalSpy(client.testEventFinished)
        with patch.object(client, "_post", return_value=(False, "HTTP 503")):
            client._post_test_event()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], [False, "HTTP 503"])

    def test_heartbeat_starts_timer_and_sends_immediately(self):
        client = TelemetryClient(self.database)
        parent = QObject()
        with patch.object(client, "send_heartbeat") as send_heartbeat:
            client.start_heartbeat(parent, interval_ms=1234)

        send_heartbeat.assert_called_once_with()
        self.assertTrue(client._heartbeat_timer.isActive())
        self.assertEqual(client._heartbeat_timer.interval(), 1234)
        client._heartbeat_timer.stop()

    def test_feature_event_records_success_and_exception_type(self):
        client = TelemetryClient(self.database)
        with patch("prism.telemetry.get_telemetry_client", return_value=client):
            with patch.object(client, "send_event") as send_event:
                with track_event("memory_nebula"):
                    pass
                send_event.assert_called_once()
                self.assertEqual(send_event.call_args.kwargs["feature"], "memory_nebula")
                self.assertEqual(send_event.call_args.kwargs["status"], "success")
                self.assertIsNone(send_event.call_args.kwargs["error_type"])
                self.assertIsInstance(send_event.call_args.kwargs["duration_sec"], float)

            with patch.object(client, "send_event") as send_event:
                with self.assertRaisesRegex(ValueError, "test failure"):
                    with track_event("spectrum"):
                        raise ValueError("test failure")
                self.assertEqual(send_event.call_args.kwargs["status"], "error")
                self.assertEqual(send_event.call_args.kwargs["error_type"], "ValueError")

    def test_distill_api_attempt_increments_ai_request_tally(self):
        from prism.distill.core import _generate_with_retry

        client = TelemetryClient(self.database)
        model = SimpleNamespace(generate_content=Mock(return_value=SimpleNamespace(text="ok")))
        with patch("prism.telemetry.get_telemetry_client", return_value=client):
            self.assertEqual(
                _generate_with_retry(SimpleNamespace(models=model), "prompt"), "ok"
            )
        self.assertEqual(client.get_ai_request_stats(), (1, 1))

    def test_spectrum_api_attempt_increments_ai_request_tally(self):
        from prism.spectrum.worker import SpectrumChatWorker

        client = TelemetryClient(self.database)
        models = SimpleNamespace(generate_content_stream=Mock(return_value=iter([])))
        worker = SpectrumChatWorker([], "")
        with patch("prism.telemetry.get_telemetry_client", return_value=client):
            result = worker._stream_request(
                SimpleNamespace(models=models), [], "instruction", False
            )
        self.assertEqual(result, ("", []))
        self.assertEqual(client.get_ai_request_stats(), (1, 1))

    def test_dashboard_action_opens_local_metrics_tab(self):
        from test import MainWindow

        view = Mock()
        page = Mock()
        view.page.return_value = page
        channels = Mock()
        fake_window = SimpleNamespace(
            _telemetry_dashboard_bridges={},
            _telemetry_dashboard_channels={},
            views=[view],
            add_new_tab=Mock(return_value=view),
            telemetry=TelemetryClient(self.database),
        )
        with patch("test.QWebChannel", return_value=channels), patch(
            "test.TelemetryDashboardBridge"
        ) as bridge_type:
            MainWindow.open_telemetry_dashboard(fake_window)
        self.assertEqual(
            fake_window.add_new_tab.call_args.args[1], "Request Dashboard"
        )
        channels.registerObject.assert_called_once_with(
            "telemetryDashboard", bridge_type.return_value
        )
        page.setWebChannel.assert_called_once_with(channels)
        view.load.assert_called_once()
        self.assertEqual(
            view.load.call_args.args[0].toLocalFile(),
            str(Path(__file__).resolve().parents[1] / "assets" / "telemetry_dashboard.html"),
        )

    def test_dashboard_shortcut_is_positioned_at_bottom_right(self):
        from test import MainWindow

        button = Mock()
        button.width.return_value = 50
        button.height.return_value = 50
        root = SimpleNamespace(width=lambda: 800, height=lambda: 600)
        fake_window = SimpleNamespace(
            dashboard_button=button,
            root_widget=root,
        )
        MainWindow._position_dashboard_button(fake_window)
        button.move.assert_called_once_with(726, 526)
        button.raise_.assert_called_once_with()

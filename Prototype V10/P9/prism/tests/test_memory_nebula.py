"""Tests for one-to-one Memory Nebula history points and local caching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from prism.memory_nebula import (
    HISTORY_DISPLAY_LIMIT,
    analyze_history,
    build_history_graph,
    history_payload,
    sanitize_history_url,
)
from prism.storage import Database, HistoryRepository


class MemoryNebulaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.history = HistoryRepository(
            Database(root / "prism.sqlite3"),
            username_file=root / "username.txt",
        )
        self.history.set_active_username("nebula-test")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_sanitize_history_url_removes_secrets_and_non_web_urls(self):
        self.assertEqual(
            sanitize_history_url(
                "https://person:password@example.com/private?q=secret#fragment"
            ),
            "https://example.com/private",
        )
        self.assertEqual(sanitize_history_url("file:///private/data"), "")

    def test_each_history_record_stays_a_distinct_point(self):
        records = [
            SimpleNamespace(
                id=10,
                url="https://example.com/docs?token=one",
                title="  Example   Docs ",
                visit_count=2,
                visited_at="2025-01-01",
            ),
            SimpleNamespace(
                id=11,
                url="https://example.com/docs?token=two",
                title="Example Docs",
                visit_count=7,
                visited_at="2024-01-01",
            ),
        ]
        points = history_payload(records)
        graph = build_history_graph(points)
        entities = graph["categories"][0]["entities"]
        self.assertEqual(graph["history_count"], 2)
        self.assertEqual([point["id"] for point in entities], ["history-10", "history-11"])
        self.assertEqual([point["visits"] for point in entities], [2, 7])
        self.assertEqual([point["name"] for point in entities], ["Example Docs", "Example Docs"])
        self.assertEqual(
            [edge["target"] for edge in graph["edges"]],
            ["history-10", "history-11"],
        )
        self.assertNotIn("token", str(graph))

    def test_history_points_keep_history_dialog_order(self):
        for index in range(4):
            self.history.record_visit(
                f"https://example.com/page-{index}",
                f"Page {index}",
                username="nebula-test",
            )
        expected = self.history.search_history(
            limit=HISTORY_DISPLAY_LIMIT,
            username="nebula-test",
        )
        graph, _ = analyze_history(self.history)
        points = graph["categories"][0]["entities"]
        self.assertEqual(
            [point["history_id"] for point in points],
            [str(record.id) for record in expected],
        )

    def test_graph_cache_is_reused_and_invalidated_by_history_changes(self):
        self.history.record_visit(
            "https://example.com/article?private=value",
            "Article",
            username="nebula-test",
        )
        graph, from_cache = analyze_history(self.history)
        cached, cached_flag = analyze_history(self.history)
        self.assertFalse(from_cache)
        self.assertTrue(cached_flag)
        self.assertEqual(graph, cached)

        self.history.record_visit(
            "https://example.org/new",
            "New entry",
            username="nebula-test",
        )
        updated, updated_from_cache = analyze_history(self.history)
        self.assertFalse(updated_from_cache)
        self.assertEqual(updated["history_count"], 2)
        self.assertEqual(
            sum(len(category["entities"]) for category in updated["categories"]),
            2,
        )

    def test_graph_cache_is_scoped_to_active_user(self):
        self.history.record_visit(
            "https://example.com/alice",
            "Alice page",
            username="alice",
        )
        self.history.record_visit(
            "https://example.org/bob",
            "Bob page",
            username="bob",
        )
        self.history.set_active_username("alice")
        alice_graph, _ = analyze_history(self.history)
        self.history.set_active_username("bob")
        bob_graph, _ = analyze_history(self.history)
        self.assertEqual(alice_graph["history_count"], 1)
        self.assertEqual(bob_graph["history_count"], 1)
        self.assertNotEqual(alice_graph["categories"][0]["name"], bob_graph["categories"][0]["name"])


if __name__ == "__main__":
    unittest.main()

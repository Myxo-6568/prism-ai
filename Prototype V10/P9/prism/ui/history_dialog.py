"""Searchable browsing history dialog with cloud-sync loading."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from PyQt6.QtCore import QThreadPool, Qt, pyqtSlot
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from prism.storage import (
    HistoryRecord,
    HistoryRepository,
)
from prism.ui.sync_dialog import SyncWorker


class HistoryDialog(QDialog):
    """Browse, search, open, delete, and load browsing history from cloud backup."""

    def __init__(
        self,
        repository: HistoryRepository,
        thread_pool: QThreadPool | None = None,
        parent=None,
        username_file: str | Path | None = None,
    ):
        super().__init__(parent)
        self.repository = repository
        self.thread_pool = thread_pool or QThreadPool.globalInstance()
        self.username_file = username_file
        self._active_worker: SyncWorker | None = None
        self.selected_url: str = ""
        self.cloud_updated: bool = False
        self.setWindowTitle("Prism History")
        self.resize(680, 500)

        layout = QVBoxLayout(self)
        header_row = QHBoxLayout()
        header_row.addWidget(QLabel("Browsing history"))
        header_row.addStretch()
        self.user_label = QLabel()
        self.switch_user_button = QPushButton("Switch User")
        self.switch_user_button.clicked.connect(self.switch_user)
        header_row.addWidget(self.user_label)
        header_row.addWidget(self.switch_user_button)
        layout.addLayout(header_row)

        self.search_field = QLineEdit()
        self.search_field.setPlaceholderText("Search page titles or URLs")
        self.search_field.textChanged.connect(self.refresh_results)
        layout.addWidget(self.search_field)

        self.result_list = QListWidget()
        self.result_list.itemDoubleClicked.connect(self.open_selected)
        layout.addWidget(self.result_list, 1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        actions = QHBoxLayout()
        self.open_button = QPushButton("Open")
        self.open_button.clicked.connect(self.open_selected)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self.delete_selected)
        self.clear_button = QPushButton("Clear History")
        self.clear_button.clicked.connect(self.clear_all)
        self.load_cloud_button = QPushButton("Load from Cloud")
        self.load_cloud_button.clicked.connect(self.load_from_cloud)
        actions.addWidget(self.open_button)
        actions.addWidget(self.delete_button)
        actions.addWidget(self.clear_button)
        actions.addWidget(self.load_cloud_button)
        actions.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        actions.addWidget(buttons)
        layout.addLayout(actions)

        self.refresh_results()

    def _refresh_user_label(self) -> str:
        username = self.repository.active_username()
        self.user_label.setText(f"User: {username}" if username else "User: Guest")
        return username

    def switch_user(self) -> None:
        """Set or switch the active user and refresh user-scoped history."""
        current = self.repository.active_username()
        entered, accepted = QInputDialog.getText(
            self,
            "Switch User",
            "Enter your username:",
            text=current,
        )
        if not accepted or not entered.strip():
            return
        username = entered.strip()
        try:
            self.repository.set_active_username(username)
            self.repository.claim_guest_history(username)
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "Invalid username", str(exc))
            return
        self.refresh_results()

    def refresh_results(self, _query: str = "") -> None:
        """Reload history entries matching the current user and search query."""
        username = self._refresh_user_label()
        self.result_list.clear()
        try:
            records: list[HistoryRecord] = self.repository.search_history(
                self.search_field.text(),
                username=username,
            )
        except sqlite3.Error as exc:
            QMessageBox.warning(self, "History error", str(exc))
            return

        if not records:
            empty = QListWidgetItem("No browsing history recorded yet.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.result_list.addItem(empty)
            self.status_label.setText("0 entries")
            return

        for record in records:
            title = record.title or record.url
            visit_word = "visit" if record.visit_count == 1 else "visits"
            detail = f"{record.url}  ·  {record.visited_at}  ·  {record.visit_count} {visit_word}"
            item = QListWidgetItem(f"{title}\n{detail}")
            item.setData(Qt.ItemDataRole.UserRole, (record.id, record.url))
            item.setToolTip(record.url)
            self.result_list.addItem(item)
        self.status_label.setText(
            f"{len(records)} entry" if len(records) == 1 else f"{len(records)} entries"
        )

    def open_selected(self, _item=None) -> None:
        """Accept the dialog with the selected URL."""
        item = self.result_list.currentItem()
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        self.selected_url = str(data[1])
        if self.selected_url:
            self.accept()

    def delete_selected(self) -> None:
        """Delete the selected history entry locally and queue cloud deletion."""
        item = self.result_list.currentItem()
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        history_id = int(data[0])
        try:
            self.repository.delete_entry(history_id)
        except sqlite3.Error as exc:
            QMessageBox.warning(self, "History error", str(exc))
            return
        self.refresh_results()

    def clear_all(self) -> None:
        """Delete all local history entries and queue cloud deletions."""
        answer = QMessageBox.question(
            self,
            "Clear browsing history",
            "Delete all saved browsing history on this device?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.repository.clear_history()
        except sqlite3.Error as exc:
            QMessageBox.warning(self, "History error", str(exc))
            return
        self.refresh_results()

    def load_from_cloud(self) -> None:
        """Load browsing history and cloud items onto this machine."""
        if self._active_worker is not None:
            return
        try:
            username = self.repository.active_username()
        except (ValueError, OSError):
            username = ""
        if not username:
            entered, accepted = QInputDialog.getText(
                self,
                "Cloud History",
                "Enter your username to load history from cloud:",
            )
            if not accepted or not entered.strip():
                return
            try:
                username = entered.strip()
                self.repository.set_active_username(username)
                self.repository.claim_guest_history(entered.strip())
            except (ValueError, OSError, sqlite3.Error) as exc:
                QMessageBox.warning(self, "Invalid username", str(exc))
                return
            self._refresh_user_label()
        else:
            try:
                self.repository.set_active_username(username)
            except (ValueError, OSError, sqlite3.Error) as exc:
                QMessageBox.warning(self, "Invalid username", str(exc))
                return

        self.load_cloud_button.setEnabled(False)
        self.load_cloud_button.setText("Loading…")
        self.status_label.setText("Loading browsing history from cloud…")
        worker = SyncWorker(
            db_path=self.repository.database.path,
            action="load_all",
            username_file=self.username_file,
        )
        self._active_worker = worker
        worker.signals.finished.connect(self._on_cloud_loaded)
        worker.signals.error.connect(self._on_cloud_load_error)
        self.thread_pool.start(worker)

    @pyqtSlot(object, object)
    def _on_cloud_loaded(self, report, _overview) -> None:
        self._active_worker = None
        self.load_cloud_button.setEnabled(True)
        self.load_cloud_button.setText("Load from Cloud")
        if report.pulled_to_sqlite > 0 or report.pulled_files > 0:
            self.cloud_updated = True
        self.refresh_results()
        loaded_count = report.pulled_to_sqlite + report.pulled_files
        self.status_label.setText(
            f"Loaded {loaded_count} item(s) from cloud."
            if loaded_count
            else "History is already up to date with cloud."
        )

    @pyqtSlot(str)
    def _on_cloud_load_error(self, message: str) -> None:
        self._active_worker = None
        self.load_cloud_button.setEnabled(True)
        self.load_cloud_button.setText("Load from Cloud")
        self.status_label.setText(f"Could not load from cloud: {message}")
        QMessageBox.warning(self, "Cloud History Error", message)

"""Minimal, end-user-friendly Cloud Sync dialog and background worker."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError
from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from prism.storage import (
    Database,
    HistoryRepository,
    LibraryRepository,
    S3StorageConfig,
    S3StorageSync,
    StorageItemSummary,
    StorageOverview,
    SyncReport,
    load_temp_username,
)

ACCENTS = {
    "violet": "#6d5ce7",
    "blue": "#3478e5",
    "green": "#23966b",
}

CATEGORY_ICONS = {
    "Summary": "✦",
    "Comparison": "✦",
    "Image": "🖼",
    "File": "📎",
    "Preference": "⚙",
    "History": "🕒",
}


class SyncSignals(QObject):
    """Signals emitted by a background cloud storage task."""

    overviewReady = pyqtSignal(object)
    finished = pyqtSignal(object, object)
    error = pyqtSignal(str)


class SyncWorker(QRunnable):
    """Load cloud items or run pull/push off the GUI thread."""

    def __init__(
        self,
        db_path: Path,
        action: str,
        username_override: str | None = None,
        username_file: str | Path | None = None,
    ):
        super().__init__()
        self.db_path = Path(db_path)
        self.action = action
        self.username_override = username_override or None
        self.username_file = username_file
        self.signals = SyncSignals()

    @pyqtSlot()
    def run(self) -> None:
        try:
            config = S3StorageConfig.from_env(
                username_override=self.username_override,
                username_file=self.username_file,
            )
            database = Database(self.db_path)
            syncer = S3StorageSync(
                database=database,
                config=config,
                app_data_dir=self.db_path.parent,
            )
            if self.action == "overview":
                overview = syncer.get_storage_overview(fetch_remote=True)
                self.signals.overviewReady.emit(overview)
                return
            if self.action == "pull":
                report = syncer.pull()
            elif self.action == "load_all":
                report = syncer.pull(restore_all=True)
            elif self.action == "push":
                report = syncer.push(delete_on_cloud=True)
            else:
                raise ValueError(f"Unsupported sync action: {self.action}")
            overview = syncer.get_storage_overview(fetch_remote=True)
        except (ValueError, ClientError, BotoCoreError, sqlite3.Error, OSError) as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.finished.emit(report, overview)


class SyncDialog(QDialog):
    """Simple cloud backup dialog showing username, local items, cloud items, pull & push."""

    dataUpdated = pyqtSignal()

    def __init__(
        self,
        repository: LibraryRepository,
        thread_pool: QThreadPool | None = None,
        parent=None,
        username_file: str | Path | None = None,
    ):
        super().__init__(parent)
        self.repository = repository
        self.thread_pool = thread_pool or QThreadPool.globalInstance()
        self.username_file = username_file
        self._active_worker: SyncWorker | None = None
        self.setWindowTitle("Cloud Sync")
        self.resize(740, 520)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 18)
        root.setSpacing(14)

        header_row = QVBoxLayout()
        header_row.setSpacing(3)
        title_label = QLabel("Cloud Sync")
        title_label.setObjectName("dialogTitle")
        subtitle_label = QLabel(
            "View what is saved on this device and in your cloud backup."
        )
        subtitle_label.setObjectName("dialogSubtitle")
        header_row.addWidget(title_label)
        header_row.addWidget(subtitle_label)
        root.addLayout(header_row)

        user_card = QFrame()
        user_card.setObjectName("card")
        user_layout = QHBoxLayout(user_card)
        user_layout.setContentsMargins(14, 12, 14, 12)
        user_layout.setSpacing(10)
        username_title = QLabel("Username")
        username_title.setObjectName("fieldLabel")
        self.username_input = QLineEdit()
        self.username_input.setObjectName("usernameInput")
        self.username_input.setPlaceholderText("Enter your username")
        self.username_input.returnPressed.connect(self._refresh_overview)
        user_layout.addWidget(username_title)
        user_layout.addWidget(self.username_input, 1)
        root.addWidget(user_card)

        columns = QHBoxLayout()
        columns.setSpacing(14)

        local_card, self.local_count_label, self.local_list = self._build_storage_card(
            "Stored Locally"
        )
        cloud_card, self.cloud_count_label, self.cloud_list = self._build_storage_card(
            "Stored on Cloud"
        )
        columns.addWidget(local_card, 1)
        columns.addWidget(cloud_card, 1)
        root.addLayout(columns, 1)

        self.status_label = QLabel("Loading your local and cloud items…")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.pull_button = QPushButton("Pull from Cloud")
        self.pull_button.setObjectName("secondaryAction")
        self.pull_button.clicked.connect(lambda: self._start_action("pull"))
        self.push_button = QPushButton("Push to Cloud")
        self.push_button.setObjectName("primaryAction")
        self.push_button.clicked.connect(lambda: self._start_action("push"))
        self.close_button = QPushButton("Close")
        self.close_button.setObjectName("ghostAction")
        self.close_button.clicked.connect(self.reject)
        footer.addWidget(self.pull_button)
        footer.addWidget(self.push_button)
        footer.addStretch()
        footer.addWidget(self.close_button)
        root.addLayout(footer)

        self._apply_theme()
        self._populate_local_immediately()
        self._load_username_and_overview()

    @staticmethod
    def _build_storage_card(title: str) -> tuple[QFrame, QLabel, QListWidget]:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        header = QHBoxLayout()
        title_label = QLabel(title)
        title_label.setObjectName("cardTitle")
        count_label = QLabel("0 items")
        count_label.setObjectName("countBadge")
        header.addWidget(title_label)
        header.addStretch()
        header.addWidget(count_label)
        layout.addLayout(header)

        items_list = QListWidget()
        items_list.setObjectName("storageList")
        items_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        items_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(items_list, 1)
        return card, count_label, items_list

    def _apply_theme(self) -> None:
        theme = self.repository.get_setting("theme", "system")
        accent_key = self.repository.get_setting("accent", "violet")
        accent = ACCENTS.get(accent_key, ACCENTS["violet"])
        if theme in {"light", "dark"}:
            dark = theme == "dark"
        else:
            dark = QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark

        if dark:
            bg = "#191a20"
            card_bg = "#22232b"
            input_bg = "#2a2b35"
            text = "#f0f0f5"
            muted = "#a3a6b4"
            border = "#353744"
            badge_bg = "#2e3040"
            hover = "#2c2e39"
        else:
            bg = "#f6f7fb"
            card_bg = "#ffffff"
            input_bg = "#f9f9fc"
            text = "#1f2029"
            muted = "#6e7180"
            border = "#e4e6ee"
            badge_bg = "#eef0f8"
            hover = "#f2f3f9"

        self.setStyleSheet(
            f"""
            QDialog {{ background: {bg}; color: {text}; }}
            QLabel#dialogTitle {{ font-size: 20px; font-weight: 700; color: {text}; }}
            QLabel#dialogSubtitle {{ font-size: 13px; color: {muted}; }}
            QLabel#fieldLabel {{ font-size: 13px; font-weight: 600; color: {text}; }}
            QLabel#cardTitle {{ font-size: 14px; font-weight: 700; color: {text}; }}
            QLabel#countBadge {{
                font-size: 11px; font-weight: 600; color: {muted};
                background: {badge_bg}; border-radius: 10px; padding: 3px 9px;
            }}
            QLabel#statusLabel {{ font-size: 12px; color: {muted}; padding: 2px 2px; }}
            QFrame#card {{
                background: {card_bg}; border: 1px solid {border}; border-radius: 12px;
            }}
            QLineEdit#usernameInput {{
                background: {input_bg}; border: 1px solid {border}; border-radius: 8px;
                padding: 7px 11px; color: {text}; font-size: 13px;
            }}
            QLineEdit#usernameInput:focus {{ border: 1px solid {accent}; }}
            QListWidget#storageList {{
                background: transparent; border: 0; outline: 0; color: {text}; font-size: 13px;
            }}
            QListWidget#storageList::item {{
                padding: 8px 10px; border-radius: 8px; margin: 2px 0;
            }}
            QListWidget#storageList::item:hover {{ background: {hover}; }}
            QPushButton#primaryAction {{
                background: {accent}; color: #ffffff; border: 0; border-radius: 9px;
                padding: 8px 18px; min-height: 20px; font-size: 13px; font-weight: 600;
            }}
            QPushButton#primaryAction:disabled {{ background: {muted}; }}
            QPushButton#secondaryAction {{
                background: {card_bg}; color: {text}; border: 1px solid {border};
                border-radius: 9px; padding: 8px 18px; min-height: 20px;
                font-size: 13px; font-weight: 600;
            }}
            QPushButton#secondaryAction:hover {{ background: {hover}; }}
            QPushButton#secondaryAction:disabled {{ color: {muted}; }}
            QPushButton#ghostAction {{
                background: transparent; color: {muted}; border: 1px solid {border};
                border-radius: 9px; padding: 8px 16px; min-height: 20px; font-size: 13px;
            }}
            QPushButton#ghostAction:hover {{ background: {hover}; color: {text}; }}
            """
        )

    def _populate_local_immediately(self) -> None:
        try:
            username = (
                self.username_input.text().strip()
                or HistoryRepository(
                    self.repository.database, username_file=self.username_file
                ).active_username()
            )
            local_items = S3StorageSync.list_local_overview(
                self.repository.database, username=username
            )
        except (sqlite3.Error, ValueError, OSError) as exc:
            local_items = []
            self.status_label.setText(f"Could not read local storage: {exc}")
        self._render_item_list(
            self.local_list,
            self.local_count_label,
            local_items,
            empty_text="Nothing stored locally yet.",
        )

    def _load_username_and_overview(self) -> None:
        try:
            username = self.repository.get_setting("cloud_username", "")
            if not username:
                username = load_temp_username(self.username_file)
        except (ValueError, OSError):
            username = ""
        if not username:
            self._render_item_list(
                self.cloud_list,
                self.cloud_count_label,
                [],
                empty_text="Enter your username to view cloud items.",
            )
            self.status_label.setText(
                "Enter your username above, then pull from or push to the cloud."
            )
            return
        self.username_input.setText(username)
        self._refresh_overview()

    def _refresh_overview(self) -> None:
        if self._active_worker is not None:
            return
        username = self.username_input.text().strip()
        if not username:
            self.status_label.setText("Please enter a username first.")
            return
        self._start_worker("overview", "Checking your cloud backup…", username)

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self.pull_button.setEnabled(not busy)
        self.push_button.setEnabled(not busy)
        self.username_input.setEnabled(not busy)
        if message:
            self.status_label.setText(message)

    def _start_action(self, action: str) -> None:
        if self._active_worker is not None:
            return
        username = self.username_input.text().strip()
        if not username:
            QMessageBox.information(
                self, "Username required", "Please enter your username first."
            )
            self.username_input.setFocus()
            return
        labels = {
            "pull": "Pulling your items from the cloud…",
            "push": "Pushing your local items to the cloud…",
        }
        self._start_worker(action, labels.get(action, "Working…"), username)

    def _start_worker(self, action: str, status_text: str, username: str) -> None:
        try:
            HistoryRepository(
                self.repository.database, username_file=self.username_file
            ).set_active_username(username)
            HistoryRepository(
                self.repository.database, username_file=self.username_file
            ).claim_guest_history(username)
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "Invalid Username", str(exc))
            self.username_input.setFocus()
            return
        self._set_busy(True, status_text)
        worker = SyncWorker(
            db_path=self.repository.database.path,
            action=action,
            username_file=self.username_file,
        )
        self._active_worker = worker
        worker.signals.overviewReady.connect(self._on_overview_ready)
        worker.signals.finished.connect(self._on_sync_finished)
        worker.signals.error.connect(self._on_sync_error)
        self.thread_pool.start(worker)

    @pyqtSlot(object)
    def _on_overview_ready(self, overview: StorageOverview) -> None:
        self._active_worker = None
        self._apply_overview(overview)
        self._set_busy(
            False,
            f"Ready — {self._count_text(len(overview.local_items))} local, "
            f"{self._count_text(len(overview.cloud_items))} on cloud.",
        )

    @pyqtSlot(object, object)
    def _on_sync_finished(self, report: SyncReport, overview: StorageOverview) -> None:
        self._active_worker = None
        self._apply_overview(overview)
        if report.mode == "pull":
            retrieved = report.pulled_to_sqlite + report.pulled_files
            summary = (
                f"Pulled {self._count_text(retrieved)} from the cloud."
                if retrieved
                else "Everything locally is already up to date with the cloud."
            )
        else:
            parts = []
            if report.pushed_to_s3:
                parts.append(f"pushed {self._count_text(report.pushed_to_s3)}")
            if report.deleted_from_s3:
                parts.append(
                    f"removed {self._count_text(report.deleted_from_s3)} deleted item(s)"
                )
            summary = (
                "Cloud updated: " + ", ".join(parts) + "."
                if parts
                else "Cloud backup is already up to date."
            )
        self._set_busy(False, summary)
        if report.pulled_to_sqlite > 0 or report.pulled_files > 0:
            self.dataUpdated.emit()

    @pyqtSlot(str)
    def _on_sync_error(self, message: str) -> None:
        self._active_worker = None
        self._set_busy(False, f"Could not complete sync: {message}")
        QMessageBox.warning(self, "Cloud Sync", message)

    def _apply_overview(self, overview: StorageOverview) -> None:
        self._render_item_list(
            self.local_list,
            self.local_count_label,
            overview.local_items,
            empty_text="Nothing stored locally yet.",
        )
        self._render_item_list(
            self.cloud_list,
            self.cloud_count_label,
            overview.cloud_items,
            empty_text="Nothing stored on cloud yet.",
        )

    @classmethod
    def _render_item_list(
        cls,
        widget: QListWidget,
        count_label: QLabel,
        items: list[StorageItemSummary],
        empty_text: str,
    ) -> None:
        widget.clear()
        count_label.setText(cls._count_text(len(items)))
        if not items:
            placeholder = QListWidgetItem(empty_text)
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            widget.addItem(placeholder)
            return
        for item in items:
            icon = CATEGORY_ICONS.get(item.category, "◈")
            row = QListWidgetItem(f"{icon}  {item.label}\n     {item.category}")
            widget.addItem(row)

    @staticmethod
    def _count_text(count: int) -> str:
        return "1 item" if count == 1 else f"{count} items"

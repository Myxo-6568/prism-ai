"""Source-tab selection dialog for summary and comparison distillations."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)
from PyQt6.QtWebEngineWidgets import QWebEngineView


class DistillDialog(QDialog):
    """Choose one or more open web tabs and a distillation mode."""

    def __init__(
        self, views: list[QWebEngineView], current: QWebEngineView | None, parent=None
    ):
        super().__init__(parent)
        self.setWindowTitle("Distill tabs")
        self.resize(760, 640)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        title = QLabel("Build a distilled brief")
        title.setObjectName("distillTitle")
        subtitle = QLabel(
            "Bring useful pages together into a focused, source-linked research view."
        )
        subtitle.setObjectName("distillSubtitle")
        layout.addWidget(title)
        layout.addWidget(subtitle)

        source_label = QLabel("SOURCE PAGES")
        source_label.setObjectName("distillSection")
        layout.addWidget(source_label)

        self.tab_list = QListWidget()
        for view in views:
            if view.url().scheme().lower() not in {"http", "https"}:
                continue
            title = view.title().strip() or view.url().host() or "Untitled page"
            item = QListWidgetItem(f"{title}\n{view.url().host() or view.url().toString()}")
            item.setIcon(view.icon())
            item.setToolTip(view.url().toString())
            item.setData(Qt.ItemDataRole.UserRole, view)
            item.setFlags(
                item.flags()
                | Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsEnabled
            )
            item.setCheckState(
                Qt.CheckState.Checked if view is current else Qt.CheckState.Unchecked
            )
            self.tab_list.addItem(item)
        self.tab_list.setStyleSheet(
            "QListWidget::item { padding: 10px 12px; margin: 3px 2px; "
            "border-radius: 12px; }"
        )
        self.tab_list.setObjectName("sourceSelection")
        layout.addWidget(self.tab_list, 1)

        focus_label = QLabel("RESEARCH GOAL")
        focus_label.setObjectName("distillSection")
        layout.addWidget(focus_label)
        self.research_focus_input = QLineEdit()
        self.research_focus_input.setObjectName("researchGoal")
        self.research_focus_input.setPlaceholderText(
            "e.g. Compare price, battery life, and performance"
        )
        self.research_focus_input.setMaxLength(1000)
        layout.addWidget(self.research_focus_input)

        mode_label = QLabel("OUTPUT STYLE")
        mode_label.setObjectName("distillSection")
        layout.addWidget(mode_label)
        self.mode_selector = QComboBox()
        self.mode_selector.setObjectName("distillMode")
        self.mode_selector.addItem("Summarize together", "summary")
        self.mode_selector.addItem("Compare", "compare")
        layout.addWidget(self.mode_selector)

        buttons = QDialogButtonBox()
        buttons.setObjectName("distillActions")
        self.distill_button = buttons.addButton(
            "✦  Create distilled brief", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.distill_button.setObjectName("distillCreate")
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setStyleSheet(
            """
            QDialog { background: #f5f6fa; color: #24252b; }
            QLabel#distillTitle { font-size: 23px; font-weight: 700; color: #24252b; }
            QLabel#distillSubtitle { color: #747784; font-size: 13px; padding-bottom: 4px; }
            QLabel#distillSection { color: #747784; font-size: 10px; font-weight: 700; letter-spacing: 1px; }
            QListWidget#sourceSelection {
                background: #fff; border: 1px solid #e3e5ec; border-radius: 14px;
                outline: 0; padding: 6px; color: #292a32;
            }
            QListWidget#sourceSelection::item {
                border: 1px solid transparent; font-size: 12px; line-height: 1.4;
            }
            QListWidget#sourceSelection::item:hover { background: #f3f2fb; }
            QListWidget#sourceSelection::item:selected {
                background: #eeecff; border: 1px solid #c9c3ff; color: #4236a5;
            }
            QLineEdit#researchGoal, QComboBox#distillMode {
                background: #fff; border: 1px solid #e3e5ec; border-radius: 10px;
                padding: 10px 12px; color: #292a32; font-size: 13px;
            }
            QLineEdit#researchGoal:focus, QComboBox#distillMode:focus {
                border-color: #6d5ce7;
            }
            QPushButton {
                background: #fff; border: 1px solid #e0e1e8; border-radius: 9px;
                padding: 9px 14px; color: #373843; font-weight: 600;
            }
            QPushButton:hover { background: #f0effb; }
            QPushButton#distillCreate {
                color: #fff; background: #6d5ce7; border: 0; padding: 10px 18px;
            }
            """
        )

    @property
    def mode(self) -> str:
        """Return the selected worker mode."""
        return str(self.mode_selector.currentData())

    @property
    def research_focus(self) -> str:
        """Return the optional research question for relevance filtering."""
        return self.research_focus_input.text().strip()

    def selected_views(self) -> list[QWebEngineView]:
        """Return checked source views in their visible tab-list order."""
        selected = []
        for index in range(self.tab_list.count()):
            item = self.tab_list.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                view = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(view, QWebEngineView):
                    selected.append(view)
        return selected

    def _accept_if_valid(self) -> None:
        selected = self.selected_views()
        if not selected:
            QMessageBox.information(
                self, "Select a source", "Choose at least one open web tab."
            )
            return
        if self.mode == "compare" and len(selected) < 2:
            QMessageBox.information(
                self, "Select more tabs", "Compare mode needs at least two tabs."
            )
            return
        self.accept()

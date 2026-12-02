"""Prism appearance and homepage settings dialog."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QComboBox,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QTabWidget,
    QPushButton,
    QWidget,
    QVBoxLayout,
)


class SettingsDialog(QDialog):
    """Edit theme, accent color, and homepage background image preferences."""

    frameColorPreviewChanged = pyqtSignal(str)

    def __init__(
        self,
        theme: str,
        accent: str,
        background_path: str,
        parent=None,
        frame_color: str = "#f0f0f2",
    ):
        super().__init__(parent)
        self.setWindowTitle("Prism Settings")
        self.resize(500, 360)
        self.background_path = background_path
        color = QColor(frame_color)
        self.frame_color = color.name() if color.isValid() else "#f0f0f2"

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("settingsTabs")

        appearance_page = QWidget()
        appearance_layout = QVBoxLayout(appearance_page)
        form = QFormLayout()
        self.theme_selector = QComboBox()
        self.theme_selector.addItem("System", "system")
        self.theme_selector.addItem("Light", "light")
        self.theme_selector.addItem("Dark", "dark")
        self._select_data(self.theme_selector, theme)
        form.addRow("Theme", self.theme_selector)

        self.accent_selector = QComboBox()
        for label, value in (
            ("Prism violet", "violet"),
            ("Ocean blue", "blue"),
            ("Forest green", "green"),
        ):
            self.accent_selector.addItem(label, value)
        self._select_data(self.accent_selector, accent)
        form.addRow("Accent color", self.accent_selector)
        appearance_layout.addLayout(form)

        color_row = QFormLayout()
        self.frame_color_preview = QLabel(" ")
        self.frame_color_preview.setObjectName("frameColorPreview")
        self.frame_color_label = QLabel(self.frame_color.upper())
        self.frame_color_label.setObjectName("frameColorValue")
        self.choose_color_button = QPushButton("Choose frame color…")
        self.choose_color_button.clicked.connect(self.choose_frame_color)
        self.reset_color_button = QPushButton("Reset")
        self.reset_color_button.clicked.connect(self.reset_frame_color)
        color_buttons = QWidget()
        color_controls = QHBoxLayout(color_buttons)
        color_controls.setContentsMargins(0, 0, 0, 0)
        color_controls.addWidget(self.frame_color_preview)
        color_controls.addWidget(self.frame_color_label)
        color_controls.addWidget(self.choose_color_button)
        color_controls.addWidget(self.reset_color_button)
        color_row.addRow("Browser frame", color_buttons)
        appearance_layout.addLayout(color_row)
        appearance_layout.addStretch(1)
        self.tabs.addTab(appearance_page, "Appearance / Theme")

        homepage_page = QWidget()
        homepage_layout = QVBoxLayout(homepage_page)
        self.background_label = QLabel()
        self._update_background_label()
        choose_button = QPushButton("Choose homepage background…")
        choose_button.clicked.connect(self.choose_background)
        reset_button = QPushButton("Reset to default gradient")
        reset_button.clicked.connect(self.reset_background)
        homepage_layout.addWidget(self.background_label)
        homepage_layout.addWidget(choose_button)
        homepage_layout.addWidget(reset_button)
        homepage_layout.addStretch(1)
        self.tabs.addTab(homepage_page, "Homepage")
        layout.addWidget(self.tabs, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update_frame_color_preview()
        self.setStyleSheet(
            """
            QDialog { background: #f7f7f9; color: #292932; }
            QDialog QWidget { color: #292932; }
            QTabWidget::pane {
                background: #f7f7f9; border: 1px solid #e3e3e9;
                border-radius: 9px; top: -1px;
            }
            QTabBar::tab {
                background: transparent; color: #656671;
                padding: 8px 13px;
            }
            QTabBar::tab:selected {
                color: #4439a9; border-bottom: 2px solid #6d5ce7;
            }
            QComboBox {
                color: #292932; background: #ffffff;
                border: 1px solid #d9d9e0; border-radius: 6px;
                padding: 5px 8px; min-width: 120px;
            }
            QComboBox QAbstractItemView {
                color: #292932; background: #ffffff;
                selection-color: #292932; selection-background-color: #e9e6ff;
            }
            QLabel#frameColorPreview { min-width: 46px; max-width: 46px; min-height: 28px; border: 1px solid #c9c9d0; border-radius: 7px; }
            QLabel#frameColorValue { font-size: 11px; color: #777984; }
            QPushButton {
                color: #292932; background: #ffffff;
                border: 1px solid #d9d9e0; border-radius: 7px;
                padding: 7px 10px;
            }
            QPushButton:hover { background: #efeff4; }
            QPushButton:pressed { background: #e4e3eb; }
            """
        )

    @staticmethod
    def _select_data(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)

    @property
    def theme(self) -> str:
        """Return the chosen theme key."""
        return str(self.theme_selector.currentData())

    @property
    def accent(self) -> str:
        """Return the chosen accent preset key."""
        return str(self.accent_selector.currentData())

    @property
    def selected_frame_color(self) -> str:
        """Return the confirmed native browser frame color."""
        return self.frame_color

    def choose_frame_color(self) -> None:
        """Preview QColorDialog changes immediately and revert them on cancel."""
        original_color = self.frame_color
        dialog = QColorDialog(QColor(original_color), self)
        dialog.setWindowTitle("Choose browser frame color")
        dialog.setOption(QColorDialog.ColorDialogOption.ShowAlphaChannel, False)
        dialog.currentColorChanged.connect(self._preview_color)
        if dialog.exec() == QColorDialog.DialogCode.Accepted:
            self._preview_color(dialog.selectedColor())
        else:
            self._preview_color(QColor(original_color))

    def _preview_color(self, color: QColor) -> None:
        if not color.isValid():
            return
        self.frame_color = color.name()
        self._update_frame_color_preview()
        self.frameColorPreviewChanged.emit(self.frame_color)

    def reset_frame_color(self) -> None:
        """Reset the frame to the default tint for the selected theme."""
        color = "#202127" if self.theme == "dark" else "#f0f0f2"
        self._preview_color(QColor(color))

    def _update_frame_color_preview(self) -> None:
        self.frame_color_preview.setStyleSheet(
            f"background: {self.frame_color};"
        )
        self.frame_color_label.setText(self.frame_color.upper())

    def choose_background(self) -> None:
        """Select a local image to be copied into Prism app-data on save."""
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "Choose homepage background",
            "",
            "Images (*.png *.jpg *.jpeg *.webp *.bmp)",
        )
        if path:
            self.background_path = path
            self._update_background_label()

    def reset_background(self) -> None:
        """Remove the custom image selection."""
        self.background_path = ""
        self._update_background_label()

    def _update_background_label(self) -> None:
        self.background_label.setText(
            f"Current background: {self.background_path or 'Default gradient'}"
        )

"""Open or resume a HEC-RAS project."""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.icons import icon
from ras_parallel_runner.ui.workflow_layout import ElidingLabel

_SETTINGS_ORG = "RASParallelRunner"
_SETTINGS_APP = "RAS Parallel Runner"
_RECENT_PROJECTS_KEY = "welcome/recent_projects"
_MAX_RECENT_PROJECTS = 4
_DROP_HINT = "or drop a .prj file here"

# Palette tokens aligned with ui.design (intentional light theme)
_MUTED = "#526B7B"
_TEAL = "#00766F"

_WELCOME_STYLESHEET = """
QWidget#welcomeRoot,
QScrollArea#welcomeScroll,
QWidget#welcomeViewport {
    background-color: #F4F7FA;
}

QFrame#surface[dragState="valid"] {
    border: 2px solid #00766F;
    background-color: #FAFDFD;
}

QFrame#surface[dragState="invalid"] {
    border: 2px solid #C98A2E;
    background-color: #FFFDF8;
}

QLabel#openProjectDescription {
    font-size: 14px;
    color: #526B7B;
}

QPushButton#primary:focus {
    outline: none;
}

QFrame#welcomeNotice {
    border-radius: 8px;
}

QFrame#welcomeNotice[tone="error"] {
    background-color: #FDF3F2;
    border: 1px solid #ECC4C0;
}

QFrame#welcomeNotice[tone="guidance"] {
    background-color: #FEF9EE;
    border: 1px solid #EBD5A3;
}

QLabel#welcomeNoticeLabel[tone="error"] {
    color: #8A2C27;
    font-size: 13px;
}

QLabel#welcomeNoticeLabel[tone="guidance"] {
    color: #7A5210;
    font-size: 13px;
}

QPushButton#quiet[welcomeRole="clearRecents"] {
    font-size: 12px;
    min-height: 26px;
    padding: 0px 8px;
}

QFrame#surface[welcomeRole="recentList"] {
    background-color: #FFFFFF;
    border: 1px solid #DCE5EB;
    border-radius: 10px;
}

QPushButton#recentProjectRow {
    background-color: transparent;
    border: none;
    border-radius: 0px;
    text-align: left;
    padding: 0px;
    min-height: 36px;
}

QPushButton#recentProjectRow:hover {
    background-color: #F4F8FA;
    border: none;
}

QPushButton#recentProjectRow:pressed {
    background-color: #EAF2F5;
    border: none;
}

QPushButton#recentProjectRow:focus {
    background-color: #F0F7F7;
    border: none;
    outline: none;
}

QPushButton#recentProjectRow:disabled {
    background-color: transparent;
    border: none;
}

QPushButton#recentProjectRow[rowPos="first"] {
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
}

QPushButton#recentProjectRow[rowPos="last"] {
    border-bottom-left-radius: 9px;
    border-bottom-right-radius: 9px;
}

QPushButton#recentProjectRow[rowPos="only"] {
    border-radius: 9px;
}

QFrame#recentRowDivider {
    background-color: #EEF3F6;
    border: none;
    max-height: 1px;
    min-height: 1px;
}

QLabel#recentProjectName {
    color: #142D43;
    font-size: 13px;
    font-weight: 600;
    background: transparent;
}
"""


def _is_test_runtime() -> bool:
    """Return True when running inside pytest so synthetic fixtures never touch QSettings."""
    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def _lexical_key(path: Path) -> str:
    """Return a lexically normalized comparison key without touching the filesystem."""
    return os.path.normcase(os.path.normpath(str(path)))


def _is_temp_path_lexical(path: Path) -> bool:
    """Check lexically whether path sits under the local temp directory (no network I/O)."""
    candidate_key = _lexical_key(path)
    raw_temp = tempfile.gettempdir()
    temp_keys = {os.path.normcase(os.path.normpath(raw_temp))}
    try:
        temp_keys.add(os.path.normcase(os.path.normpath(str(Path(raw_temp).resolve()))))
    except OSError:
        pass

    sep = os.path.normcase(os.sep)
    for root in temp_keys:
        if candidate_key == root or candidate_key.startswith(root.rstrip(sep) + sep):
            return True
    return False


def _is_persistable_recent_lexical(path: Path) -> bool:
    """Lexical guard for remembered paths: must be a .prj path outside the temp directory."""
    if not str(path).strip() or path.suffix.lower() != ".prj":
        return False
    return not _is_temp_path_lexical(path)


class _RecentProjectRow(QPushButton):
    """Single-click recent project item with file icon, elided path, and chevron."""

    project_selected = Signal(object)

    def __init__(self, path: Path, *, row_position: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._path = path
        self.setObjectName("recentProjectRow")
        self.setProperty("rowPos", row_position)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(str(path))
        self.setAccessibleName(f"Open recent project {path}")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 4, 14, 4)
        layout.setSpacing(12)

        badge = QLabel(self)
        badge.setPixmap(icon("file", color=_TEAL, size=16).pixmap(QSize(16, 16)))
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)

        for text, role, stretch in (
            (path.name, "recentProjectName", 2),
            (str(path.parent), "muted", 3),
        ):
            label = ElidingLabel(text, self, elide_mode=Qt.TextElideMode.ElideMiddle)
            label.setObjectName(role)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(label, stretch)

        chevron = QLabel(self)
        chevron.setPixmap(icon("chevron-right", color="#7B91A0", size=16).pixmap(QSize(16, 16)))
        chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        self.clicked.connect(self._emit_selected)

    def _emit_selected(self) -> None:
        self.project_selected.emit(self._path)


class WelcomePage(QWidget):
    """Project picker with drag-and-drop and recent project shortcuts."""

    browse_requested = Signal()
    project_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("welcomeRoot")
        self.setAcceptDrops(True)
        self.setStyleSheet(_WELCOME_STYLESHEET)

        self._loading: bool = False
        self._recent_projects: list[Path] = []
        self._persistable_keys: set[str] = set()
        self._recent_rows: list[_RecentProjectRow] = []

        self._build_ui()
        self.setFocusProxy(self._open_button)
        self._load_recent_projects()
        self._refresh_recent_section()

    # ------------------------------------------------------------------
    # Public contract
    # ------------------------------------------------------------------

    def set_hardware(self, physical_cores: int, total_ram_gb: float) -> None:
        cores = "core" if physical_cores == 1 else "cores"
        self._hardware_label.setText(
            f"This computer: {physical_cores} physical {cores}  ·  {total_ram_gb:.0f} GB RAM"
        )
        self._hardware_row.show()

    def remember_project(self, path: Path) -> None:
        """Record a successfully loaded HEC-RAS project path in recent projects."""
        project_path = Path(os.path.normpath(str(path)))
        key = _lexical_key(project_path)
        if _is_persistable_recent_lexical(project_path):
            try:
                if project_path.is_file():
                    self._persistable_keys.add(key)
            except OSError:
                pass
        updated = [project_path]
        for existing in self._recent_projects:
            if _lexical_key(existing) != key:
                updated.append(existing)
            if len(updated) >= _MAX_RECENT_PROJECTS:
                break
        self._recent_projects = updated
        self._persist_recent_projects()
        self._refresh_recent_section()

    def set_loading(self, loading: bool) -> None:
        """Toggle busy state while a project is being loaded."""
        self._loading = bool(loading)
        if self._loading:
            self.show_error("")
            self._set_drag_state("idle")
            self._open_button.setText("Opening…")
        else:
            self._open_button.setText("Open project")
        self._open_button.setEnabled(not self._loading)
        self._clear_recents_button.setEnabled(not self._loading)
        for row in self._recent_rows:
            row.setEnabled(not self._loading)

    def show_error(self, message: str) -> None:
        """Show an inline error message, or clear it when message is empty."""
        cleaned = message.strip()
        if not cleaned:
            self._notice_frame.hide()
            self._notice_label.setText("")
            return
        self._show_notice(cleaned, tone="error")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("welcomeScroll")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        outer.addWidget(self._scroll)

        viewport_container = QWidget()
        viewport_container.setObjectName("welcomeViewport")
        self._scroll.setWidget(viewport_container)

        page_layout = QVBoxLayout(viewport_container)
        page_layout.setContentsMargins(20, 8, 20, 8)
        page_layout.setSpacing(0)
        page_layout.addStretch(2)

        center_row = QHBoxLayout()
        center_row.setSpacing(0)
        center_row.addStretch()

        content_col = QWidget(viewport_container)
        content_col.setMaximumWidth(960)
        col_layout = QVBoxLayout(content_col)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(12)

        self._picker = self._build_picker(content_col)
        col_layout.addWidget(self._picker)
        self._notice_frame = self._build_notice(content_col)
        col_layout.addWidget(self._notice_frame)

        self._recent_section = self._build_recent_section(content_col)
        col_layout.addWidget(self._recent_section)

        center_row.addWidget(content_col, 1)
        center_row.addStretch()
        page_layout.addLayout(center_row)
        page_layout.addStretch(3)

    def _build_picker(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("surface")
        card.setProperty("dragState", "idle")
        card_layout = QHBoxLayout(card)
        card_layout.setContentsMargins(10, 10, 10, 10)
        card_layout.setSpacing(0)

        left_layout = QVBoxLayout()
        left_layout.setContentsMargins(26, 24, 32, 24)
        left_layout.setSpacing(0)
        left_layout.addStretch(1)
        card_layout.addLayout(left_layout, 1)

        title = QLabel("Open a HEC-RAS project", card)
        title.setObjectName("pageTitle")
        title.setWordWrap(True)
        left_layout.addWidget(title)
        left_layout.addSpacing(12)

        body = QLabel(
            "Choose which plans to run in parallel.\n"
            "Results go to a working copy by default.",
            card,
        )
        body.setObjectName("openProjectDescription")
        body.setWordWrap(True)
        left_layout.addWidget(body)
        left_layout.addSpacing(24)

        cta_row = QHBoxLayout()
        cta_row.setSpacing(14)
        self._open_button = QPushButton("Open project", card)
        self._open_button.setObjectName("primary")
        self._open_button.setAccessibleName("Open HEC-RAS project")
        self._open_button.setToolTip("Open a HEC-RAS project (.prj)  Ctrl+O")
        self._open_button.setIcon(icon("folder-open", color="#FFFFFF", size=18))
        self._open_button.setIconSize(QSize(18, 18))
        self._open_button.setFixedHeight(40)
        self._open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_button.clicked.connect(self._on_browse_clicked)
        cta_row.addWidget(self._open_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self._drop_hint = QLabel(_DROP_HINT, card)
        self._drop_hint.setObjectName("muted")
        self._drop_hint.setWordWrap(True)
        cta_row.addWidget(self._drop_hint, 1)
        left_layout.addLayout(cta_row)
        self._hardware_row = QWidget(card)
        hardware = QVBoxLayout(self._hardware_row)
        hardware.setContentsMargins(0, 32, 0, 0)
        hardware.setSpacing(14)
        rule = QFrame(self._hardware_row)
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFixedHeight(1)
        hardware.addWidget(rule)
        specs = QHBoxLayout()
        specs.setSpacing(8)
        cpu = QLabel(self._hardware_row)
        cpu.setPixmap(icon("cpu", color=_MUTED, size=16).pixmap(QSize(16, 16)))
        specs.addWidget(cpu)
        self._hardware_label = QLabel(self._hardware_row)
        self._hardware_label.setObjectName("muted")
        self._hardware_label.setWordWrap(True)
        specs.addWidget(self._hardware_label, 1)
        hardware.addLayout(specs)
        self._hardware_row.hide()
        left_layout.addWidget(self._hardware_row)
        left_layout.addStretch(1)

        # USACE Baxter.g02.hdf, Upper Reach, RS 75654–68774. Keep the terrain,
        # centerline, cut lines, bank stations and scale together at all DPIs.
        self.example_map = QLabel(card)
        image = QPixmap(str(Path(__file__).with_name("baxter_upper.png")))
        image.setDevicePixelRatio(3)
        self.example_map.setPixmap(image)
        self.example_map.setVisible(not image.isNull())
        self.example_map.setAccessibleName("Baxter River, Upper Reach — HEC-RAS example geometry")
        self.example_map.setToolTip(
            "USACE Baxter RAS Mapper example · Upper Reach\n"
            "Blue: river centerline and flow direction\n"
            "Green: cross sections labeled by river station\n"
            "Red: left and right bank stations"
        )
        card_layout.addWidget(self.example_map, 0, Qt.AlignmentFlag.AlignVCenter)
        return card

    def _build_notice(self, parent: QWidget) -> QFrame:
        frame = QFrame(parent)
        frame.setObjectName("welcomeNotice")
        frame.setProperty("tone", "error")
        frame.hide()
        notice_layout = QHBoxLayout(frame)
        notice_layout.setContentsMargins(12, 8, 6, 8)
        notice_layout.setSpacing(8)

        self._notice_label = QLabel("", frame)
        self._notice_label.setObjectName("welcomeNoticeLabel")
        self._notice_label.setProperty("tone", "error")
        self._notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._notice_label.setWordWrap(True)
        notice_layout.addWidget(self._notice_label, 1)

        dismiss_btn = QPushButton(frame)
        dismiss_btn.setObjectName("iconButton")
        dismiss_btn.setIcon(icon("close", color=_MUTED, size=14))
        dismiss_btn.setIconSize(QSize(14, 14))
        dismiss_btn.setFixedSize(28, 28)
        dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss_btn.setAccessibleName("Dismiss message")
        dismiss_btn.setToolTip("Dismiss")
        dismiss_btn.clicked.connect(lambda: self.show_error(""))
        notice_layout.addWidget(dismiss_btn, 0, Qt.AlignmentFlag.AlignTop)

        return frame

    def _build_recent_section(self, parent: QWidget) -> QWidget:
        section = QWidget(parent)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(6)

        heading = QLabel("Recent projects", section)
        heading.setObjectName("fieldLabel")
        header.addWidget(heading, 0, Qt.AlignmentFlag.AlignVCenter)

        header.addStretch(1)

        self._clear_recents_button = QPushButton("Clear list", section)
        self._clear_recents_button.setObjectName("quiet")
        self._clear_recents_button.setProperty("welcomeRole", "clearRecents")
        self._clear_recents_button.setAccessibleName("Clear recent projects")
        self._clear_recents_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_recents_button.clicked.connect(self._clear_recent_projects)
        header.addWidget(self._clear_recents_button, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(header)

        self._recent_list_frame = QFrame(section)
        self._recent_list_frame.setObjectName("surface")
        self._recent_list_frame.setProperty("welcomeRole", "recentList")
        self._recent_list_layout = QVBoxLayout(self._recent_list_frame)
        self._recent_list_layout.setContentsMargins(0, 0, 0, 0)
        self._recent_list_layout.setSpacing(0)
        layout.addWidget(self._recent_list_frame)

        return section

    # ------------------------------------------------------------------
    # Internal state & QSettings persistence
    # ------------------------------------------------------------------

    def _settings(self) -> QSettings:
        return QSettings(_SETTINGS_ORG, _SETTINGS_APP)

    def _load_recent_projects(self) -> None:
        """Load remembered paths using lexical normalization only (zero filesystem I/O)."""
        if _is_test_runtime():
            self._recent_projects = []
            return
        raw = self._settings().value(_RECENT_PROJECTS_KEY, [])
        if isinstance(raw, str):
            entries = [raw] if raw.strip() else []
        elif isinstance(raw, list):
            entries = [str(item) for item in raw if item]
        else:
            entries = []

        loaded: list[Path] = []
        seen: set[str] = set()
        for entry in entries:
            cleaned = entry.strip()
            if not cleaned:
                continue
            candidate = Path(os.path.normpath(cleaned))
            if not _is_persistable_recent_lexical(candidate):
                continue
            key = _lexical_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            loaded.append(candidate)
            if len(loaded) >= _MAX_RECENT_PROJECTS:
                break
        self._recent_projects = loaded
        self._persistable_keys = set(seen)

    def _persist_recent_projects(self) -> None:
        if _is_test_runtime():
            return
        persistable = [
            str(p)
            for p in self._recent_projects
            if _lexical_key(p) in self._persistable_keys and _is_persistable_recent_lexical(p)
        ]
        settings = self._settings()
        if persistable:
            settings.setValue(_RECENT_PROJECTS_KEY, persistable[:_MAX_RECENT_PROJECTS])
        else:
            settings.remove(_RECENT_PROJECTS_KEY)

    def _clear_recent_projects(self) -> None:
        if self._loading:
            return
        self._recent_projects = []
        self._persistable_keys.clear()
        if not _is_test_runtime():
            self._settings().remove(_RECENT_PROJECTS_KEY)
        self._refresh_recent_section()

    def _refresh_recent_section(self) -> None:
        while self._recent_list_layout.count():
            item = self._recent_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._recent_rows.clear()

        has_recents = bool(self._recent_projects)
        self._recent_section.setVisible(has_recents)

        total = len(self._recent_projects)
        for index, path in enumerate(self._recent_projects):
            if total == 1:
                row_pos = "only"
            elif index == 0:
                row_pos = "first"
            elif index == total - 1:
                row_pos = "last"
            else:
                row_pos = "middle"

            row = _RecentProjectRow(path, row_position=row_pos, parent=self._recent_list_frame)
            row.setEnabled(not self._loading)
            row.project_selected.connect(self._on_recent_clicked)
            self._recent_list_layout.addWidget(row)
            self._recent_rows.append(row)

            if index < total - 1:
                divider = QFrame(self._recent_list_frame)
                divider.setObjectName("recentRowDivider")
                self._recent_list_layout.addWidget(divider)

    def _show_notice(self, message: str, *, tone: str) -> None:
        self._notice_frame.setProperty("tone", tone)
        self._notice_label.setProperty("tone", tone)
        # QLabel otherwise treats a long unbroken Windows path as the minimum page width.
        self._notice_label.setText(re.sub(r"(\S{64})(?=\S)", r"\1" + "\u200b", message))
        self._repolish(self._notice_frame)
        self._repolish(self._notice_label)
        self._notice_frame.show()

    def _set_drag_state(self, state: str) -> None:
        if self._picker.property("dragState") != state:
            self._picker.setProperty("dragState", state)
            self._repolish(self._picker)
            hints = {
                "valid": "Release to open project",
                "invalid": "Drop one .prj file",
            }
            self._drop_hint.setText(hints.get(state, _DROP_HINT))

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)
        widget.update()

    # ------------------------------------------------------------------
    # User actions & drag-and-drop
    # ------------------------------------------------------------------

    def _on_browse_clicked(self) -> None:
        if self._loading:
            return
        self.show_error("")
        self.browse_requested.emit()

    def _on_recent_clicked(self, path: object) -> None:
        if self._loading or not isinstance(path, Path):
            return
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        if not exists or path.suffix.lower() != ".prj":
            self._show_notice(
                f"Could not open “{path.name}”. Check that the file still exists "
                "or its network drive is connected.",
                tone="guidance",
            )
            return
        self.show_error("")
        self.project_requested.emit(path)

    def _classify_dropped_urls(self, urls: list[object]) -> tuple[Path | None, str | None]:
        local_paths = [
            Path(url.toLocalFile())
            for url in urls
            if hasattr(url, "isLocalFile") and url.isLocalFile() and url.toLocalFile()
        ]
        if not local_paths:
            return None, "Drop a local HEC-RAS project file (.prj) to open it."
        if len(local_paths) > 1:
            return None, "Please drop one HEC-RAS project file (.prj) at a time."

        candidate = local_paths[0]
        if candidate.is_dir():
            return (
                None,
                f"“{candidate.name}” is a folder. Drop a .prj file from inside it, "
                "or click Open project to browse.",
            )
        if candidate.suffix.lower() != ".prj":
            return (
                None,
                f"“{candidate.name}” is not a HEC-RAS project file. "
                "Drop a .prj file or click Open project to browse.",
            )
        if not candidate.exists():
            return (
                None,
                f"Could not find “{candidate.name}”. Drop an existing .prj file "
                "or click Open project to browse.",
            )
        return candidate, None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if self._loading:
            event.ignore()
            return
        mime = event.mimeData()
        if mime is not None and (mime.hasUrls() or mime.hasText()):
            valid_path, _ = self._classify_dropped_urls(list(mime.urls()) if mime.hasUrls() else [])
            self._set_drag_state("valid" if valid_path is not None else "invalid")
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        self._set_drag_state("idle")
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._set_drag_state("idle")
        if self._loading:
            event.ignore()
            return
        mime = event.mimeData()
        urls = list(mime.urls()) if (mime is not None and mime.hasUrls()) else []
        valid_path, guidance = self._classify_dropped_urls(urls)
        event.acceptProposedAction()
        if guidance is not None:
            self._show_notice(guidance, tone="guidance")
            return
        if valid_path is not None:
            self.show_error("")
            self.project_requested.emit(valid_path)

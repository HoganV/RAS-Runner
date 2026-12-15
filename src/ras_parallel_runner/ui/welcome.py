"""Calm, focused start view for opening a HEC-RAS project in RAS Parallel Runner."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFontMetrics,
    QPainter,
    QPaintEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.icons import icon
from ras_parallel_runner.ui.river_map import RiverMapIllustration

_SETTINGS_ORG = "RASParallelRunner"
_SETTINGS_APP = "RAS Parallel Runner"
_RECENT_PROJECTS_KEY = "welcome/recent_projects"
_MAX_RECENT_PROJECTS = 4

# Palette tokens aligned with ui.design (intentional light theme)
_MUTED = "#526B7B"
_TEAL = "#00766F"

_WELCOME_STYLESHEET = """
QWidget#welcomeRoot,
QScrollArea#welcomeScroll,
QWidget#welcomeViewport {
    background-color: #F4F7FA;
}

QFrame#surface[welcomeRole="hero"] {
    background-color: #FFFFFF;
    border: 1px solid #DCE5EB;
    border-radius: 12px;
}

QFrame#surface[welcomeRole="hero"][dragState="valid"] {
    border: 1.5px solid #00766F;
    background-color: #FAFDFD;
}

QFrame#surface[welcomeRole="hero"][dragState="invalid"] {
    border: 1.5px solid #C98A2E;
    background-color: #FFFDF8;
}

QLabel#pageTitle[welcomeRole="heroTitle"] {
    font-size: 30px;
    font-weight: 600;
    color: #142D43;
    letter-spacing: -0.3px;
}

QLabel#muted[welcomeRole="heroBody"] {
    font-size: 14px;
    color: #526B7B;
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
    min-height: 52px;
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

QLabel#recentFileBadge {
    background-color: #EEF6F5;
    border-radius: 7px;
}

QLabel#recentProjectName {
    color: #142D43;
    font-size: 14px;
    font-weight: 600;
    background: transparent;
}

QLabel#stepBadge {
    background-color: #E6EFF3;
    color: #142D43;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 600;
}

QLabel#stepLabel {
    color: #526B7B;
    font-size: 13px;
    font-weight: 500;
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


class _ElidedPathLabel(QLabel):
    """Single-line label that middle-elides long filesystem paths without layout jitter."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setObjectName("small")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(48)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.update()

    def full_text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:
        metrics = QFontMetrics(self.font())
        return QSize(min(metrics.horizontalAdvance(self._full_text), 420), metrics.height() + 2)

    def minimumSizeHint(self) -> QSize:
        metrics = QFontMetrics(self.font())
        return QSize(48, metrics.height() + 2)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = self.contentsRect()
        metrics = QFontMetrics(self.font())
        elided = metrics.elidedText(
            self._full_text,
            Qt.TextElideMode.ElideMiddle,
            max(0, rect.width()),
        )
        painter.setPen(QColor(_MUTED))
        painter.drawText(
            rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )
        painter.end()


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
        self.setMinimumHeight(52)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(str(path))
        self.setAccessibleName(f"Open recent project {path.name}")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 14, 8)
        layout.setSpacing(12)

        badge = QLabel(self)
        badge.setObjectName("recentFileBadge")
        badge.setFixedSize(32, 32)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setPixmap(icon("file", color=_TEAL, size=16).pixmap(QSize(16, 16)))
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        title = QLabel(path.name, self)
        title.setObjectName("recentProjectName")
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addWidget(title)

        parent_display = str(path.parent) if str(path.parent) else str(path)
        self._path_label = _ElidedPathLabel(parent_display, self)
        self._path_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addWidget(self._path_label)

        layout.addLayout(text_col, 1)

        chevron = QLabel(self)
        chevron.setPixmap(icon("chevron-right", color="#7B91A0", size=16).pixmap(QSize(16, 16)))
        chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        self.clicked.connect(self._emit_selected)

    def _emit_selected(self) -> None:
        self.project_selected.emit(self._path)


class WelcomePage(QWidget):
    """Focused, calm start view for opening a HEC-RAS project or reopening recent work."""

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
        self._load_recent_projects()
        self._refresh_recent_section()

    # ------------------------------------------------------------------
    # Public contract
    # ------------------------------------------------------------------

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
            self._open_button.setText("Opening project...")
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
            self._notice_slot.setVisible(False)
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
        page_layout.setContentsMargins(36, 28, 36, 28)
        page_layout.setSpacing(0)

        # Slightly higher than mathematical center for calm optical balance
        page_layout.addStretch(2)

        center_row = QHBoxLayout()
        center_row.setContentsMargins(0, 0, 0, 0)
        center_row.setSpacing(0)
        center_row.addItem(
            QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        )

        content_col = QWidget(viewport_container)
        content_col.setMaximumWidth(900)
        content_col.setMinimumWidth(640)
        content_col.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        col_layout = QVBoxLayout(content_col)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(22)

        self._hero_card = self._build_hero_card(content_col)
        col_layout.addWidget(self._hero_card)

        self._recent_section = self._build_recent_section(content_col)
        col_layout.addWidget(self._recent_section)

        self._workflow_strip = self._build_workflow_strip(content_col)
        col_layout.addWidget(self._workflow_strip)

        center_row.addWidget(content_col, 1)
        center_row.addItem(
            QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        )
        page_layout.addLayout(center_row)

        page_layout.addStretch(3)

    def _build_hero_card(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("surface")
        card.setProperty("welcomeRole", "hero")
        card.setProperty("dragState", "idle")
        card.setMinimumHeight(308)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        card_layout = QHBoxLayout(card)
        card_layout.setContentsMargins(1, 1, 1, 1)
        card_layout.setSpacing(0)

        # Left editorial invitation (~61%)
        left_pane = QWidget(card)
        left_pane.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(44, 36, 36, 36)
        left_layout.setSpacing(0)

        left_layout.addStretch(1)

        eyebrow = QLabel("NEW BATCH", left_pane)
        eyebrow.setObjectName("eyebrow")
        left_layout.addWidget(eyebrow)
        left_layout.addSpacing(8)

        title = QLabel("Open a HEC-RAS project", left_pane)
        title.setObjectName("pageTitle")
        title.setProperty("welcomeRole", "heroTitle")
        title.setWordWrap(True)
        left_layout.addWidget(title)
        left_layout.addSpacing(12)

        body = QLabel(
            "Choose a .prj file to run plans in parallel.\nYour original project stays untouched.",
            left_pane,
        )
        body.setObjectName("muted")
        body.setProperty("welcomeRole", "heroBody")
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setWordWrap(True)
        left_layout.addWidget(body)
        left_layout.addSpacing(28)

        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 0, 0, 0)
        cta_row.setSpacing(16)

        self._open_button = QPushButton("Open project", left_pane)
        self._open_button.setObjectName("primary")
        self._open_button.setAccessibleName("Open HEC-RAS project")
        self._open_button.setIcon(icon("folder-open", color="#FFFFFF", size=18))
        self._open_button.setIconSize(QSize(18, 18))
        self._open_button.setFixedHeight(40)
        self._open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_button.clicked.connect(self._on_browse_clicked)
        cta_row.addWidget(self._open_button, 0, Qt.AlignmentFlag.AlignVCenter)

        drop_hint_row = QHBoxLayout()
        drop_hint_row.setContentsMargins(0, 0, 0, 0)
        drop_hint_row.setSpacing(6)

        drop_icon = QLabel(left_pane)
        drop_icon.setPixmap(icon("upload", color="#6F8694", size=15).pixmap(QSize(15, 15)))
        drop_hint_row.addWidget(drop_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        drop_hint = QLabel("or drop a .prj file anywhere", left_pane)
        drop_hint.setObjectName("small")
        drop_hint_row.addWidget(drop_hint, 0, Qt.AlignmentFlag.AlignVCenter)

        cta_row.addLayout(drop_hint_row)
        cta_row.addStretch(1)
        left_layout.addLayout(cta_row)

        # Inline calm error / drop-guidance notice (hidden by default; no extra gap when hidden)
        self._notice_slot = QWidget(left_pane)
        self._notice_slot.setVisible(False)
        notice_slot_layout = QVBoxLayout(self._notice_slot)
        notice_slot_layout.setContentsMargins(0, 16, 0, 0)
        notice_slot_layout.setSpacing(0)

        self._notice_frame = QFrame(self._notice_slot)
        self._notice_frame.setObjectName("welcomeNotice")
        self._notice_frame.setProperty("tone", "error")
        notice_layout = QHBoxLayout(self._notice_frame)
        notice_layout.setContentsMargins(12, 8, 6, 8)
        notice_layout.setSpacing(8)

        self._notice_label = QLabel("", self._notice_frame)
        self._notice_label.setObjectName("welcomeNoticeLabel")
        self._notice_label.setProperty("tone", "error")
        self._notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self._notice_label.setWordWrap(True)
        notice_layout.addWidget(self._notice_label, 1)

        dismiss_btn = QPushButton(self._notice_frame)
        dismiss_btn.setObjectName("iconButton")
        dismiss_btn.setIcon(icon("close", color=_MUTED, size=14))
        dismiss_btn.setIconSize(QSize(14, 14))
        dismiss_btn.setFixedSize(28, 28)
        dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss_btn.setAccessibleName("Dismiss message")
        dismiss_btn.setToolTip("Dismiss")
        dismiss_btn.clicked.connect(lambda: self.show_error(""))
        notice_layout.addWidget(dismiss_btn, 0, Qt.AlignmentFlag.AlignTop)

        notice_slot_layout.addWidget(self._notice_frame)
        left_layout.addWidget(self._notice_slot)
        left_layout.addStretch(1)

        card_layout.addWidget(left_pane, 61)

        # Right vector GIS river illustration (~39%)
        self._map_illustration = RiverMapIllustration(card)
        card_layout.addWidget(self._map_illustration, 39)

        return card

    def _build_recent_section(self, parent: QWidget) -> QWidget:
        section = QWidget(parent)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(6)

        clock_icon = QLabel(section)
        clock_icon.setPixmap(icon("clock", color=_MUTED, size=14).pixmap(QSize(14, 14)))
        header.addWidget(clock_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        heading = QLabel("RECENT PROJECTS", section)
        heading.setObjectName("eyebrow")
        header.addWidget(heading, 0, Qt.AlignmentFlag.AlignVCenter)

        header.addStretch(1)

        self._clear_recents_button = QPushButton("Clear", section)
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

    def _build_workflow_strip(self, parent: QWidget) -> QWidget:
        """Restrained 4-stage orientation strip shown only when no recent projects exist."""
        strip = QWidget(parent)
        layout = QHBoxLayout(strip)
        layout.setContentsMargins(4, 4, 4, 0)
        layout.setSpacing(12)
        layout.addStretch(1)

        steps = ("Plans", "Run setup", "Monitor", "Results")
        for idx, label_text in enumerate(steps, start=1):
            badge = QLabel(str(idx), strip)
            badge.setObjectName("stepBadge")
            badge.setFixedSize(20, 20)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)

            step_lbl = QLabel(label_text, strip)
            step_lbl.setObjectName("stepLabel")
            layout.addWidget(step_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

            if idx < len(steps):
                arrow = QLabel(strip)
                arrow.setPixmap(icon("arrow-right", color="#93A6B3", size=14).pixmap(QSize(14, 14)))
                layout.addSpacing(4)
                layout.addWidget(arrow, 0, Qt.AlignmentFlag.AlignVCenter)
                layout.addSpacing(4)

        layout.addStretch(1)
        return strip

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
        self._workflow_strip.setVisible(not has_recents)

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
        self._notice_label.setText(message)
        self._repolish(self._notice_frame)
        self._repolish(self._notice_label)
        self._notice_slot.setVisible(True)

    def _set_drag_state(self, state: str) -> None:
        if self._hero_card.property("dragState") != state:
            self._hero_card.setProperty("dragState", state)
            self._repolish(self._hero_card)
        self._map_illustration.set_drag_state(state)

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

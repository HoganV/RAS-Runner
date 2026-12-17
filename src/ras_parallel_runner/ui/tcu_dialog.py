"""Read-only HEC-RAS Terms & Conditions of Use (TCU) preflight guidance dialog."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.icons import icon, pixmap


class TcuStatusDialog(QDialog):
    """Explains TCU preflight status and lets the user re-check after manual acceptance.

    Does not automatically launch HEC-RAS or accept Terms & Conditions on the user's behalf.
    """

    def __init__(
        self,
        *,
        ras_exe: Path,
        ras_version: str,
        accepted: bool,
        message: str,
        recheck_fn: Callable[[Path, str], tuple[bool, str]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ras_exe = ras_exe
        self._ras_version = ras_version
        self._recheck_fn = recheck_fn
        self.accepted_status = accepted
        self.status_message = message
        t = tokens()

        self.setWindowTitle("HEC-RAS Terms & Conditions (TCU)")
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        # Header
        header_row = QHBoxLayout()
        header_row.setSpacing(12)

        shield_pm = pixmap("shield", color=t.accent, size=22)
        if not shield_pm.isNull():
            shield_lbl = QLabel(self)
            shield_lbl.setPixmap(shield_pm)
            header_row.addWidget(shield_lbl, 0, Qt.AlignmentFlag.AlignTop)

        header_text = QVBoxLayout()
        header_text.setContentsMargins(0, 0, 0, 0)
        header_text.setSpacing(2)

        title = QLabel(f"Accept HEC-RAS {ras_version} Terms & Conditions", self)
        title.setObjectName("sectionTitle")
        title.setWordWrap(True)
        header_text.addWidget(title)

        exe_lbl = QLabel(str(ras_exe), self)
        exe_lbl.setObjectName("small")
        exe_lbl.setWordWrap(True)
        exe_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header_text.addWidget(exe_lbl)

        header_row.addLayout(header_text, 1)
        layout.addLayout(header_row)

        # Semantic status callout
        self._status_card = QFrame(self)
        self._status_card.setObjectName("tcuStatusCard")
        status_layout = QHBoxLayout(self._status_card)
        status_layout.setContentsMargins(12, 10, 12, 10)
        status_layout.setSpacing(10)

        self._status_icon = QLabel(self._status_card)
        status_layout.addWidget(self._status_icon, 0, Qt.AlignmentFlag.AlignTop)

        self.status_label = QLabel(self._status_card)
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label, 1)
        layout.addWidget(self._status_card)

        # Simple manual steps card
        guidance_card = QFrame(self)
        guidance_card.setObjectName("surface")
        guidance_layout = QVBoxLayout(guidance_card)
        guidance_layout.setContentsMargins(16, 14, 16, 14)
        guidance_layout.setSpacing(10)

        why_lbl = QLabel(
            "Headless HEC-RAS runs can stall on a hidden prompt until the Terms & Conditions "
            "have been accepted once on this Windows user profile.",
            guidance_card,
        )
        why_lbl.setObjectName("muted")
        why_lbl.setWordWrap(True)
        guidance_layout.addWidget(why_lbl)

        steps = (
            f"Open HEC-RAS {ras_version} from the Start Menu or File Explorer.",
            "Review and accept the Terms & Conditions dialog, then close HEC-RAS.",
            "Return here and click Re-check TCU Status.",
        )
        for idx, text in enumerate(steps, start=1):
            step_row = QHBoxLayout()
            step_row.setContentsMargins(0, 0, 0, 0)
            step_row.setSpacing(10)

            badge = QLabel(str(idx), guidance_card)
            badge.setFixedSize(22, 22)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setStyleSheet(
                f"background-color: {t.accent_soft};"
                f" color: {t.accent_ink};"
                f" border-radius: 11px;"
                f" font-size: 12px;"
                f" font-weight: 600;"
            )
            step_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

            step_lbl = QLabel(text, guidance_card)
            step_lbl.setWordWrap(True)
            step_lbl.setStyleSheet(f"color: {t.ink}; font-size: 13px;")
            step_row.addWidget(step_lbl, 1)
            guidance_layout.addLayout(step_row)

        layout.addWidget(guidance_card)

        # Footer action row
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)
        footer.addStretch(1)

        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("secondary")
        close_btn.clicked.connect(self.reject)
        footer.addWidget(close_btn)

        self.recheck_btn = QPushButton("Re-check TCU Status", self)
        self.recheck_btn.setObjectName("primary")
        self.recheck_btn.setDefault(True)
        refresh_icon = icon("refresh", color=t.on_accent, size=16)
        if not refresh_icon.isNull():
            self.recheck_btn.setIcon(refresh_icon)
            self.recheck_btn.setIconSize(QSize(16, 16))
        self.recheck_btn.clicked.connect(self._recheck)
        footer.addWidget(self.recheck_btn)

        layout.addLayout(footer)

        self._render_status()

    def _recheck(self) -> None:
        try:
            accepted, msg = self._recheck_fn(self._ras_exe, self._ras_version)
        except Exception as exc:  # pragma: no cover - defensive UI guard
            accepted, msg = False, f"TCU check error: {exc}"
        self.accepted_status = accepted
        self.status_message = msg
        self._render_status()
        if accepted:
            self.accept()

    def _render_status(self) -> None:
        t = tokens()
        if self.accepted_status:
            fg, bg, border, icon_name = t.success_fg, t.success_bg, t.success_border, "circle-check"
            self.status_label.setText(f"ACCEPTED — {self.status_message}")
        else:
            fg, bg, border, icon_name = t.danger_fg, t.danger_bg, t.danger_border, "warning"
            self.status_label.setText(f"NOT ACCEPTED — {self.status_message}")

        pm = pixmap(icon_name, color=fg, size=18)
        if not pm.isNull():
            self._status_icon.setPixmap(pm)
            self._status_icon.show()
        else:
            self._status_icon.hide()

        self._status_card.setStyleSheet(
            f"QFrame#tcuStatusCard {{"
            f" background-color: {bg};"
            f" border: 1px solid {border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self.status_label.setStyleSheet(
            f"color: {fg}; font-size: 13px; font-weight: 600; background: transparent;"
        )
        # Re-check messages can wrap to a different number of lines.
        if (layout := self.layout()) is not None:
            self.setMinimumHeight(layout.totalHeightForWidth(self.minimumWidth()))

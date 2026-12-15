"""Read-only HEC-RAS Terms & Conditions of Use (TCU) preflight guidance dialog."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.theme import badge_stylesheet, callout_stylesheet, current_theme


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

        self.setWindowTitle("HEC-RAS Terms & Conditions (TCU) Preflight")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header = QLabel(
            f"Selected installation: HEC-RAS {ras_version}\nExecutable: {ras_exe}",
            self,
        )
        header.setWordWrap(True)
        header.setStyleSheet("font-weight: 600;")
        layout.addWidget(header)

        self.status_label = QLabel(self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        guidance = QLabel(
            "Headless HEC-RAS runs (Ras.exe -c) can hang indefinitely on a hidden modal "
            "dialog if the Terms & Conditions of Use have not been accepted for this "
            "installation on your Windows user profile.\n\n"
            "To resolve this manually:\n"
            "1. Open the selected HEC-RAS version directly from the Start Menu or Explorer.\n"
            "2. Review and accept the Terms & Conditions prompt once, then close HEC-RAS.\n"
            "3. Click 'Re-check TCU Status' below.",
            self,
        )
        theme = current_theme(self)
        guidance.setWordWrap(True)
        guidance.setStyleSheet(callout_stylesheet(theme, padding="10px"))
        layout.addWidget(guidance)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.recheck_btn = QPushButton("Re-check TCU Status", self)
        self.recheck_btn.clicked.connect(self._recheck)
        buttons.addButton(self.recheck_btn, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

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
        theme = current_theme(self)
        if self.accepted_status:
            self.status_label.setText(f"Status: ACCEPTED — {self.status_message}")
            self.status_label.setStyleSheet(
                badge_stylesheet(
                    fg=theme.badge_ok_fg,
                    bg=theme.badge_ok_bg,
                    border=theme.badge_ok_border,
                    padding="8px",
                    font_size_px=12,
                )
            )
        else:
            self.status_label.setText(f"Status: NOT ACCEPTED — {self.status_message}")
            self.status_label.setStyleSheet(
                badge_stylesheet(
                    fg=theme.badge_err_fg,
                    bg=theme.badge_err_bg,
                    border=theme.badge_err_border,
                    padding="8px",
                    font_size_px=12,
                )
            )

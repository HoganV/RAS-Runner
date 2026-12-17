"""Desktop appearance: contrast, user settings and live workflow transitions."""

from functools import lru_cache
from itertools import product
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyle, QWidget

from ras_parallel_runner.models import (
    BatchFinishedEvent,
    LogEvent,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui import MainWindow, main_window, welcome
from ras_parallel_runner.ui.design import (
    DARK_TOKENS,
    LIGHT_TOKENS,
    DesignTokens,
    apply_design,
    build_palette,
    tokens,
)
from ras_parallel_runner.ui.formatting import state_palette
from ras_parallel_runner.ui.icons import ICON_NAMES, icon

from .test_open_results_ras import _run_batch, _setup_loaded_window
from .test_ui_main_window import _FakeEngineServices, _FakeScheduler, _make_hardware
from .test_ui_workflow import _load_project, _setup_window, _visible_plan_numbers, _wait_until

pytestmark = pytest.mark.gui


def _contrast(foreground: str, background: str) -> float:
    def luminance(color: str) -> float:
        rgb = QColor(color).getRgbF()[:3]
        linear = [
            channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            for channel in rgb
        ]
        return sum(w * c for w, c in zip((0.2126, 0.7152, 0.0722), linear, strict=True))

    low, high = sorted((luminance(foreground), luminance(background)))
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("t", [LIGHT_TOKENS, DARK_TOKENS], ids=["light", "dark"])
def test_appearance_contrast(qapp, t: DesignTokens) -> None:
    # Themes are switched in place, so every status must work on every row,
    # card and interaction fill, including an inactive selection and disabled text.
    surfaces = (
        t.canvas, t.surface, t.surface_subtle, t.surface_hover, t.soft_surface,
        t.quiet_hover, t.quiet_pressed, t.disabled_bg, t.accent_soft, t.accent_selection,
        t.inactive_selection, t.success_bg, t.notice_bg, t.danger_bg, t.danger_pressed,
    )
    text = (
        t.ink, t.ink_secondary, t.muted, t.subtle, t.disabled_fg,
        t.accent, t.accent_ink, t.success_fg, t.notice_fg, t.danger_fg,
    )
    palette = build_palette(t)
    role = QPalette.ColorRole
    qt_pairs = (
        (role.WindowText, role.Window), (role.ButtonText, role.Button),
        (role.Text, role.Base), (role.PlaceholderText, role.Base),
        (role.HighlightedText, role.Highlight), (role.ToolTipText, role.ToolTipBase),
    )
    groups = QPalette.ColorGroup
    text_pairs = [
        *product(text, surfaces),
        *product((t.on_accent,), (t.accent, t.accent_pressed, t.accent_hover, t.disabled_fg)),
        *(state_palette(state, dark=t.dark) for state in PlanState),
    ]
    for group in (groups.Active, groups.Inactive, groups.Disabled):
        for fg_role, bg_role in qt_pairs:
            text_pairs.append((
                palette.color(group, fg_role).name(), palette.color(group, bg_role).name()
            ))
    for fg, bg in text_pairs:
        assert _contrast(fg, bg) >= 4.5, (fg, bg)
    indicator_pairs = [
        *product((t.control_border, t.accent, t.accent_hover), surfaces),
        *product(
            (t.control_border, t.accent, t.accent_hover, t.success_fg, t.notice_fg, t.danger_fg,
             t.muted), (t.track,),
        ),
        (t.danger_border, t.surface), (t.danger_border_hover, t.danger_bg),
    ]
    for fg, bg in indicator_pairs:
        assert _contrast(fg, bg) >= 3.0, (fg, bg)


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_small_icons_contrast_after_rasterization(qapp, dark):
    # Thin strokes and Fusion's disabled tint can disappear at 1× even when
    # the source color passes. Require at least ten clearly visible pixels.
    original = tokens().dark
    host = QWidget()
    contrast = lru_cache(maxsize=None)(_contrast)
    try:
        apply_design(host, dark=dark)
        sp = QStyle.StandardPixmap
        for size in (14, 15, 16, 18):
            icons = {name: icon(name, size=size) for name in ICON_NAMES}
            if size == 16:
                for entry in (sp.SP_ArrowBack, sp.SP_ArrowForward, sp.SP_FileDialogToParent):
                    icons[entry.name] = host.style().standardIcon(entry)
            for mode, bg in (
                (QIcon.Mode.Normal, tokens().surface),
                (QIcon.Mode.Disabled, tokens().disabled_bg),
            ):
                for name, glyph in icons.items():
                    pixels = QPixmap(size, size)
                    pixels.fill(QColor(bg))
                    with QPainter(pixels) as painter:
                        glyph.paint(painter, pixels.rect(), mode=mode)
                    image = pixels.toImage()
                    visible = sum(
                        contrast(image.pixelColor(x, y).name(), bg) >= 3.0
                        for x in range(size)
                        for y in range(size)
                    )
                    assert visible >= 10, (name, size, mode, visible)
    finally:
        apply_design(host, dark=original)
        host.close()


def test_header_and_menu_persist_appearance_across_launches(qapp, tmp_path, monkeypatch):
    def settings(*_args):
        return QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)

    services = _FakeEngineServices(hardware=_make_hardware(), installations=[])
    monkeypatch.setattr(main_window, "EngineServices", lambda: services)
    monkeypatch.setattr(main_window, "QSettings", settings)
    monkeypatch.setattr(welcome, "QSettings", settings)
    monkeypatch.setattr(welcome, "_is_test_runtime", lambda: False)
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    original = tokens().dark
    settings().setValue("welcome/recent_projects", ["project.prj"])
    for launch, dark in enumerate([False, True, False, False]):
        if launch == 3:
            settings().setValue("appearance/theme", "unknown")
        win = MainWindow()
        try:
            win.show()
            qapp.processEvents()
            menu = win.shell.menu_btn.menu()
            assert win.act_dark_mode in menu.actions()
            assert win.act_dark_mode.isChecked() is dark
            assert tokens().dark is dark
            assert win.palette().window().color() == QColor(tokens().canvas)
            assert win.welcome_page.recent_projects() == [Path("project.prj")]
            if launch == 0:
                win.resource_panel.workers_spin.setValue(3)
                QTest.mouseClick(win.shell.theme_btn, Qt.MouseButton.LeftButton)
                assert win.act_dark_mode.isChecked()
                assert win.shell.theme_btn.accessibleName() == "Switch to light mode"
            elif launch == 1:
                assert win.resource_panel.max_workers == 3
                menu.popup(win.shell.menu_btn.mapToGlobal(win.shell.menu_btn.rect().bottomLeft()))
                menu.setActiveAction(win.act_dark_mode)
                QTest.keyClick(menu, Qt.Key.Key_Return)
                assert not menu.isVisible()
                assert win.shell.theme_btn.accessibleName() == "Switch to dark mode"
        finally:
            win.close()
            # Discard the in-memory theme so a launch must use the persisted choice.
            apply_design(win, dark=original if launch == 3 else dark)
    assert settings().value("welcome/recent_projects") == ["project.prj"]


def test_keyboard_switch_during_project_loading(qapp, tmp_path):
    original = tokens().dark
    win, services, prj, _ = _setup_window(qapp, tmp_path, "LoadingAppearance")
    release = Event()
    services.load_hooks[prj] = lambda: release.wait(15)
    try:
        win.load_project_async(prj)
        win.shell.theme_btn.setFocus()
        QTest.keyClick(win.shell.theme_btn, Qt.Key.Key_Space)
        assert tokens().dark and win.act_dark_mode.isChecked()
        assert win._is_loading and not win.act_open.isEnabled()
        assert not win.welcome_page._open_button.isEnabled()
        release.set()
        _wait_until(qapp, lambda: win._stage == "plans")
        assert win._loaded_prj_path == prj and win.act_open.isEnabled()
        assert tokens().dark and win.plan_table.palette().base().color() == QColor(tokens().surface)
    finally:
        release.set()
        _wait_until(qapp, lambda: not win._is_loading)
        win.set_dark_mode(original)
        win.close()


def test_switch_keeps_selection_and_paused_run_with_modeless_log(qapp, tmp_path, monkeypatch):
    original = tokens().dark
    win, services, prj, _ = _setup_window(qapp, tmp_path, "LiveAppearance")
    release = Event()
    monkeypatch.setattr(_FakeScheduler, "pause_all", lambda _: True, raising=False)
    monkeypatch.setattr(_FakeScheduler, "resume_all", lambda _: True, raising=False)

    def simulate(scheduler, emit):
        emit(WorkerStatusEvent(1, "02", "Running"))
        emit(PlanStateEvent("02", PlanState.RUNNING, worker_id=1))
        emit(PlanProgressEvent("02", 1, "Unsteady", 63))
        emit(LogEvent("12:10:00", "WARNING", "Check results", worker_id=1, plan_number="02"))
        release.wait(15)
        for number in scheduler.config.selected_plans:
            metrics = PlanQaMetrics(completion_verified=True)
            emit(PlanFinishedEvent(number, PlanState.COMPLETED, metrics))
        emit(BatchFinishedEvent(None, {"completed": len(scheduler.config.selected_plans)}))

    services.scheduler_on_run = simulate
    try:
        _load_project(qapp, win, prj)
        win.plan_filter_edit.setText("yr")
        win.plan_table.selectRow(1)
        selected = win.plan_model.selected_plan_numbers()
        current = win.plan_table.currentIndex()
        win.shell.theme_btn.click()
        assert tokens().dark
        assert win.plan_filter_edit.text() == "yr"
        assert win.plan_table.currentIndex() == current
        assert win.plan_model.selected_plan_numbers() == selected
        win._clear_plan_filters()
        assert not win.table_page._clear_filter_action.isVisible()

        win.setup_btn.click()
        win.resource_panel.workers_spin.setValue(2)
        win.act_dark_mode.trigger()
        assert not tokens().dark and win.resource_panel.max_workers == 2
        assert win.start_run()
        _wait_until(qapp, lambda: "Check results" in win.log_console.text_edit.toPlainText())
        win.shell.theme_btn.click()
        assert tokens().dark and win._stage == "monitor"
        assert win.plan_model.job_for_plan("02").progress_percent == 63
        win.pause_btn.click()
        QTest.mouseClick(win.worker_strip._cards[1], Qt.MouseButton.LeftButton)
        win.open_log_dialog()
        checks = list(services.tcu_checks)
        for dark in (False, True):
            assert win.shell.theme_btn.isEnabled() and win.act_dark_mode.isEnabled()
            win.act_dark_mode.trigger()
            qapp.processEvents()
            assert tokens().dark is dark
            assert win._stage == "monitor" and win.pause_btn.text() == "Resume all"
            assert win._active_scheduler is services.created_schedulers[0]
            assert _visible_plan_numbers(win) == {"02"}
            assert win.plan_model.job_for_plan("02").progress_percent == 63
            assert win.log_dialog.isVisible()
            assert win.log_console.worker_combo.currentData() == 1
            assert win.log_console.text_edit.palette().base().color() == QColor(tokens().surface)
            assert services.tcu_checks == checks

        release.set()
        _wait_until(qapp, lambda: win._stage == "results")
        assert _visible_plan_numbers(win) == set(selected)
        win.shell.theme_btn.click()
        assert not tokens().dark and win._stage == "results"
        assert win.batch_progress_bar.value() == len(selected)
    finally:
        release.set()
        _wait_until(qapp, lambda: not win._is_running)
        win.set_dark_mode(original)
        win.close()


def test_skipped_results_keep_neutral_status_across_theme_changes(qapp, tmp_path):
    original = tokens().dark
    win, services, *_ = _setup_loaded_window(qapp, tmp_path, "SkippedAppearance")
    page = win.table_page
    completed = page.pill_completed
    try:
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"02": PlanState.SKIPPED, "03": PlanState.SKIPPED},
            create_dest_prj=False,
        )
        for dark in (False, True):
            win.set_dark_mode(dark)
            qapp.processEvents()
            assert page.results_headline.text() == "All 2 plans skipped"
            assert completed.text() == "0 completed"
            assert completed.palette().windowText().color() == QColor(tokens().ink_secondary)
            assert page.pill_skipped.text() == "2 skipped"

        _run_batch(
            qapp,
            win,
            services,
            plan_states={"02": PlanState.COMPLETED, "03": PlanState.SKIPPED},
        )
        for dark in (True, False):
            win.set_dark_mode(dark)
            qapp.processEvents()
            assert page.results_headline.text() == "1 completed, 1 skipped"
            assert completed.palette().windowText().color() == QColor(tokens().success_fg)
    finally:
        win.set_dark_mode(original)
        win.close()

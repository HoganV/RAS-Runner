"""Focused GUI regressions for 4-decimal WSEL threshold input and display."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QLabel

from ras_parallel_runner.models import (
    ExistingResultStatus,
    PlanDescriptor,
    PlanJob,
    PlanQaMetrics,
    PlanState,
)
from ras_parallel_runner.ui.formatting import format_wsel
from ras_parallel_runner.ui.preferences import restore_unit_threshold, save_preferences
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog
from ras_parallel_runner.ui.resource_panel import ResourcePanel
from ras_parallel_runner.ui.settings_dialog import AdvancedRunSettings, AdvancedSettingsDialog


@pytest.mark.parametrize(
    ("value", "is_metric", "expected"),
    [
        (None, False, "--"),
        (float("nan"), True, "--"),
        (float("inf"), False, "--"),
        (float("-inf"), True, "--"),
        (0.0, False, "0.0000 ft"),
        (-0.0, True, "0.0000 m"),
        (0.00999765, False, "0.00999765 ft"),
        (-0.00999765, True, "-0.00999765 m"),
        (0.00999, False, "0.00999 ft"),
        (0.1234, False, "0.1234 ft"),
        (0.1234, True, "0.1234 m"),
        (0.055, True, "0.0550 m"),
        (0.0001, False, "0.0001 ft"),
        (0.000123456, True, "0.000123456 m"),
        (1e-5, False, "1e-05 ft"),
        (-2.5e-6, True, "-2.5e-06 m"),
        (1.234567, False, "1.23457 ft"),
        (12.34567, True, "12.3457 m"),
    ],
)
def test_format_wsel_precision_and_edge_cases(
    value: float | None, is_metric: bool, expected: str
) -> None:
    formatted = format_wsel(value, is_metric)
    assert formatted == expected
    if value is not None and value == value and value != 0.0 and expected != "--":
        assert not formatted.startswith("0.0000 ")
        assert not formatted.startswith("-0.0000 ")


@pytest.mark.gui
@pytest.mark.parametrize(
    ("is_metric", "expected_min", "expected_step", "sample_value"),
    [
        (False, 0.0, 0.01, 0.1234),
        (True, 0.001, 0.005, 0.0125),
    ],
)
def test_wsel_spin_precision_range_step_and_roundtrip(
    qapp,
    is_metric: bool,
    expected_min: float,
    expected_step: float,
    sample_value: float,
) -> None:
    initial = AdvancedRunSettings(
        max_wsel_error_warn=sample_value,
        wsel_customized=True,
    )
    dlg = AdvancedSettingsDialog(initial, is_metric=is_metric)
    try:
        assert dlg.wsel_spin.decimals() == 4
        assert dlg.wsel_spin.minimum() == pytest.approx(expected_min)
        assert dlg.wsel_spin.maximum() == pytest.approx(50.0)
        assert dlg.wsel_spin.singleStep() == pytest.approx(expected_step)
        assert dlg.wsel_spin.value() == pytest.approx(sample_value, abs=1e-9)

        saved = dlg.result_settings()
        assert saved.max_wsel_error_warn == pytest.approx(sample_value, abs=1e-9)
        assert saved.wsel_customized is True
    finally:
        dlg.close()

    reopened = AdvancedSettingsDialog(saved, is_metric=is_metric)
    try:
        assert reopened.wsel_spin.value() == pytest.approx(sample_value, abs=1e-9)
        assert reopened.result_settings().max_wsel_error_warn == pytest.approx(
            sample_value, abs=1e-9
        )
    finally:
        reopened.close()


@pytest.mark.gui
def test_us_zero_wsel_threshold_roundtrip(qapp) -> None:
    dlg = AdvancedSettingsDialog(
        AdvancedRunSettings(max_wsel_error_warn=0.0, wsel_customized=True),
        is_metric=False,
    )
    try:
        assert dlg.wsel_spin.value() == pytest.approx(0.0, abs=1e-9)
        assert dlg.result_settings().max_wsel_error_warn == pytest.approx(0.0, abs=1e-9)
    finally:
        dlg.close()


@pytest.mark.gui
def test_non_round_wsel_threshold_preserved_in_panel_preferences_and_qa_dialog(
    qapp, tmp_path: Path
) -> None:
    prefs = tmp_path / "preferences.json"
    prj_us = tmp_path / "us_model.prj"
    prj_si = tmp_path / "si_model.prj"
    prj_us.touch()
    prj_si.touch()

    panel = ResourcePanel()
    try:
        panel.set_project_context(prj_us, is_metric=False)
        assert "WSEL > 0.1 ft" in panel.thresholds_label.text()

        panel.advanced_settings.max_wsel_error_warn = 0.1234
        panel.advanced_settings.wsel_customized = True
        panel._refresh_thresholds_label()
        assert "WSEL > 0.1234 ft" in panel.thresholds_label.text()
        save_preferences(panel, None, path=prefs)

        panel.set_project_context(prj_si, is_metric=True)
        restore_unit_threshold(panel, is_metric=True, path=prefs)
        assert "WSEL > 0.03 m" in panel.thresholds_label.text()

        panel.advanced_settings.max_wsel_error_warn = 1.2345
        panel.advanced_settings.wsel_customized = True
        panel._refresh_thresholds_label()
        assert "WSEL > 1.2345 m" in panel.thresholds_label.text()
        save_preferences(panel, None, path=prefs)
    finally:
        panel.close()

    restored = ResourcePanel()
    try:
        restored.set_project_context(prj_us, is_metric=False)
        restore_unit_threshold(restored, is_metric=False, path=prefs)
        assert restored.advanced_settings.max_wsel_error_warn == pytest.approx(0.1234, abs=1e-9)
        assert "WSEL > 0.1234 ft" in restored.thresholds_label.text()

        restored.set_project_context(prj_si, is_metric=True)
        restore_unit_threshold(restored, is_metric=True, path=prefs)
        assert restored.advanced_settings.max_wsel_error_warn == pytest.approx(1.2345, abs=1e-9)
        assert "WSEL > 1.2345 m" in restored.thresholds_label.text()
    finally:
        restored.close()

    desc = PlanDescriptor(
        plan_number="01",
        plan_file=tmp_path / "us_model.p01",
        plan_title="Plan 01",
        short_id="P01",
        existing_status=ExistingResultStatus.MISSING,
    )
    job = PlanJob(
        descriptor=desc,
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(
            completion_verified=True,
            volume_error_pct=0.05,
            max_wsel_error=0.25,
        ),
    )
    qa_dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1234)
    try:
        labels = [lbl.text() for lbl in qa_dlg.findChildren(QLabel)]
        assert any("Limit ≤ 0.1234 ft" in text for text in labels)
        assert any("exceeded 0.1234 ft" in text for text in labels)
    finally:
        qa_dlg.close()

"""Unit tests for desktop project launch arguments and QTimer handoff in app.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner import app as app_module


def _parse(argv: list[str]) -> tuple[Path | None, list[str]]:
    parser = app_module._build_arg_parser()
    args, remaining = parser.parse_known_args(argv)
    return app_module._resolve_launch_project(args.project, remaining)


def test_no_args_yields_no_default_project() -> None:
    project, qt_args = _parse([])
    assert project is None
    assert qt_args == []


def test_qt_option_value_not_consumed_as_project() -> None:
    project, qt_args = _parse(["-platform", "offscreen", "-style", "fusion"])
    assert project is None
    assert qt_args == ["-platform", "offscreen", "-style", "fusion"]


def test_qt_option_value_ending_in_prj_not_stolen() -> None:
    project, qt_args = _parse(["-title", "demo.prj"])
    assert project is None
    assert qt_args == ["-title", "demo.prj"]


def test_project_flag_preserves_spaces_and_qt_args(tmp_path: Path) -> None:
    spaced = tmp_path / "My River Study" / "Big Creek Model.prj"
    project, qt_args = _parse(["-platform", "offscreen", "--project", str(spaced)])
    assert project == spaced.resolve()
    assert qt_args == ["-platform", "offscreen"]


def test_sole_positional_prj_preserves_spaces_and_qt_args(tmp_path: Path) -> None:
    spaced = tmp_path / "Dropped Models" / "Case 01.PRJ"
    project, qt_args = _parse(["-platform", "offscreen", str(spaced)])
    assert project == spaced.resolve()
    assert qt_args == ["-platform", "offscreen"]


def test_sole_positional_prj_with_boolean_qt_flag(tmp_path: Path) -> None:
    spaced = tmp_path / "Dropped Models" / "Case 02.prj"
    project, qt_args = _parse(["-reverse", str(spaced)])
    assert project == spaced.resolve()
    assert qt_args == ["-reverse"]


def test_multiple_or_non_prj_positionals_are_not_loaded(tmp_path: Path) -> None:
    first = str(tmp_path / "one.prj")
    second = str(tmp_path / "two.prj")
    assert _parse([first, second]) == (None, [first, second])
    assert _parse([first, "extra"]) == (None, [first, "extra"])
    note = str(tmp_path / "readme.txt")
    assert _parse([note]) == (None, [note])


@pytest.mark.parametrize("use_flag", [True, False])
def test_main_schedules_load_project_async_after_show_via_qtimer(
    qapp: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_flag: bool,
) -> None:
    """Verify QTimer.singleShot(0, ...) calls load_project_async after show(), without auto-run."""
    events: list[tuple[str, Any]] = []
    captured_qt_argv: list[list[str]] = []

    class FakeMainWindow:
        def show(self) -> None:
            events.append(("show", None))

        def load_project_async(self, project_prj: Path) -> None:
            events.append(("load_project_async", project_prj))

    class AppProxy:
        def exec(self) -> int:
            events.append(("exec_start", None))
            # Process the queued QTimer.singleShot(0, ...) callback on the real Qt loop.
            qapp.processEvents()
            return 0

    def fake_create_application(argv: list[str] | None = None) -> AppProxy:
        captured_qt_argv.append(list(argv or []))
        return AppProxy()

    import ras_parallel_runner.ui.main_window as main_window_mod

    monkeypatch.setattr(app_module, "configure_logging", lambda log_file=None: None)
    monkeypatch.setattr(app_module, "create_application", fake_create_application)
    monkeypatch.setattr(main_window_mod, "MainWindow", FakeMainWindow)

    # Deliberately nonexistent path with spaces to confirm app.py does not bypass UI validation.
    target = tmp_path / "Folder With Spaces" / "Synthetic Study.prj"
    argv = (
        ["-platform", "offscreen", "--project", str(target)]
        if use_flag
        else ["-platform", "offscreen", str(target)]
    )

    rc = app_module.main(argv)

    assert rc == 0
    assert captured_qt_argv and captured_qt_argv[0][1:] == ["-platform", "offscreen"]
    assert events == [
        ("show", None),
        ("exec_start", None),
        ("load_project_async", target.expanduser().resolve()),
    ]


def test_main_without_project_does_not_call_load_project_async(
    qapp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeMainWindow:
        def show(self) -> None:
            events.append("show")

        def load_project_async(self, project_prj: Path) -> None:
            events.append(f"load:{project_prj}")

    class AppProxy:
        def exec(self) -> int:
            qapp.processEvents()
            return 0

    import ras_parallel_runner.ui.main_window as main_window_mod

    monkeypatch.setattr(app_module, "configure_logging", lambda log_file=None: None)
    monkeypatch.setattr(app_module, "create_application", lambda argv=None: AppProxy())
    monkeypatch.setattr(main_window_mod, "MainWindow", FakeMainWindow)

    rc = app_module.main(["-platform", "offscreen"])

    assert rc == 0
    assert events == ["show"]


def test_main_self_test_behavior_preserved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    recorded: dict[str, Any] = {}

    def fake_run_self_test(report_path: Path, argv: list[str] | None = None) -> int:
        recorded["report_path"] = report_path
        recorded["argv"] = list(argv or [])
        return 0

    import ras_parallel_runner.self_test as self_test_mod

    monkeypatch.setattr(app_module, "configure_logging", lambda log_file=None: None)
    monkeypatch.setattr(self_test_mod, "run_self_test", fake_run_self_test)

    report = tmp_path / "self_test.json"
    rc = app_module.main(["--self-test", str(report), "-platform", "offscreen"])

    assert rc == 0
    assert recorded["report_path"] == report
    assert recorded["argv"][1:] == ["-platform", "offscreen"]

"""Focused unit tests for PlanTableModel flow tags and PlanFilterProxyModel."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from ras_parallel_runner.models import ExistingResultStatus, PlanDescriptor
from ras_parallel_runner.ui.plan_table_model import (
    PLAN_NUMBER_ROLE,
    PlanFilterProxyModel,
    PlanTableModel,
)

pytestmark = pytest.mark.gui


def _visible_plan_numbers(proxy: PlanFilterProxyModel) -> list[str]:
    return [
        str(proxy.data(proxy.index(row, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE))
        for row in range(proxy.rowCount())
    ]


def test_flow_tag_uses_audited_primary_suffix_and_preserves_leading_zeros(qapp) -> None:
    proj = Path("C:/models/river")
    other = Path("C:/models/external")
    descriptors = [
        # Audited quasi-unsteady .q01 should display q01 (not invented u01)
        PlanDescriptor(
            plan_number="01",
            plan_title="Sediment Quasi-Unsteady",
            flow_number="01",
            is_steady=False,
            plan_file=proj / "My.River.p01",
            input_files=(
                other / "external.u01",
                proj / "My.River.p01",
                proj / "My.River.g01",
                proj / "My.River.q01",
                proj / "My.River.q01.hdf",
            ),
        ),
        # Leading zeros (3-digit) preserved and uppercase suffix normalized
        PlanDescriptor(
            plan_number="02",
            plan_title="Three-Digit Quasi",
            flow_number="007",
            is_steady=False,
            plan_file=proj / "My.River.p02",
            input_files=(
                proj / "My.River.p02",
                proj / "My.River.q07",  # different number (07 != 007)
                proj / "My.River.Q007",
            ),
        ),
        # Mismatched number or non-primary external file falls back to legacy f/u logic
        PlanDescriptor(
            plan_number="03",
            plan_title="Mismatched Input Fallback",
            flow_number="05",
            is_steady=False,
            plan_file=proj / "My.River.p03",
            input_files=(
                other / "other.q05",
                proj / "OtherStem.q05",
                proj / "My.River.q005",
                proj / "My.River.q04",
            ),
        ),
        # plan_file=None still resolves audited flow suffix from input_files
        PlanDescriptor(
            plan_number="04",
            plan_title="Missing Plan File Audited Flow",
            flow_number="02",
            is_steady=False,
            plan_file=None,
            input_files=(proj / "My.River.q02",),
        ),
        # Legacy descriptors without input_files keep existing fallback behavior
        PlanDescriptor(
            plan_number="05",
            plan_title="Legacy Steady",
            flow_number="03",
            is_steady=True,
        ),
        PlanDescriptor(
            plan_number="06",
            plan_title="No Flow",
            flow_number="",
            is_steady=False,
        ),
    ]

    model = PlanTableModel()
    model.set_plans(descriptors)

    flow_tags = [
        model.data(model.index(row, PlanTableModel.COL_FLOW))
        for row in range(model.rowCount())
    ]
    assert flow_tags == ["q01", "q007", "u05", "q02", "f03", "--"]

    proxy = PlanFilterProxyModel()
    proxy.setSourceModel(model)

    proxy.set_text_filter("q01")
    assert _visible_plan_numbers(proxy) == ["01"]

    proxy.set_text_filter("u01")
    assert _visible_plan_numbers(proxy) == []

    proxy.set_text_filter("q007")
    assert _visible_plan_numbers(proxy) == ["02"]

    proxy.set_text_filter("q02")
    assert _visible_plan_numbers(proxy) == ["04"]

    proxy.set_text_filter("u05")
    assert _visible_plan_numbers(proxy) == ["03"]

    proxy.set_text_filter("f03")
    assert _visible_plan_numbers(proxy) == ["05"]


@pytest.mark.parametrize(
    ("query", "expected_plans"),
    [
        ("No results", ["01"]),
        ("no results", ["01"]),
        ("missing", ["01"]),
        ("Current", ["02"]),
        ("complete", ["02", "04"]),
        ("Outdated", ["03"]),
        ("stale", ["03"]),
        ("Incomplete", ["04"]),
    ],
)
def test_filter_matches_new_and_legacy_existing_result_labels(
    qapp, query: str, expected_plans: list[str]
) -> None:
    model = PlanTableModel()
    model.set_plans(
        [
            PlanDescriptor(
                plan_number="01",
                plan_title="Alpha",
                existing_status=ExistingResultStatus.MISSING,
            ),
            PlanDescriptor(
                plan_number="02",
                plan_title="Beta",
                existing_status=ExistingResultStatus.COMPLETE,
            ),
            PlanDescriptor(
                plan_number="03",
                plan_title="Gamma",
                existing_status=ExistingResultStatus.STALE,
            ),
            PlanDescriptor(
                plan_number="04",
                plan_title="Delta",
                existing_status=ExistingResultStatus.INCOMPLETE,
            ),
        ]
    )

    proxy = PlanFilterProxyModel()
    proxy.setSourceModel(model)
    proxy.set_text_filter(query)
    assert _visible_plan_numbers(proxy) == expected_plans


def test_filter_change_uses_modern_api_and_supports_qt67_fallback(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PlanTableModel()
    model.set_plans(
        [
            PlanDescriptor(
                plan_number="01",
                plan_title="Alpha",
                existing_status=ExistingResultStatus.COMPLETE,
            ),
            PlanDescriptor(
                plan_number="02",
                plan_title="Beta",
                existing_status=ExistingResultStatus.MISSING,
            ),
        ]
    )

    proxy = PlanFilterProxyModel()
    proxy.setSourceModel(model)

    # Modern Qt 6.10+ branch should emit no deprecation warnings
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        proxy.set_text_filter("alpha")
        proxy.set_status_filter("stale_missing")
    assert _visible_plan_numbers(proxy) == []
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]

    # Older Qt 6.7-6.9 fallback branch when endFilterChange is unavailable
    invalidate_calls = 0
    real_invalidate = proxy.invalidateFilter

    def _spy_invalidate() -> None:
        nonlocal invalidate_calls
        invalidate_calls += 1
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            real_invalidate()

    monkeypatch.setattr(proxy, "endFilterChange", None)
    monkeypatch.setattr(proxy, "invalidateFilter", _spy_invalidate)

    proxy.set_status_filter("all")
    proxy.set_text_filter("beta")
    assert invalidate_calls == 2
    assert _visible_plan_numbers(proxy) == ["02"]

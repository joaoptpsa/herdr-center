"""Unit tests for BSP ratio math, narrow clamping, and tree helpers."""

from __future__ import annotations

import pytest

from herdr_center.engine import (
    MAX_SPLIT_RATIO,
    MIN_SPLIT_RATIO,
    build_isolation_origin,
    clamp_ratio,
    compute_split_ratios,
    current_split_ratio,
    extract_split_ratios,
    has_expected_centered_tree,
    should_collapse,
)
from herdr_center.state import SplitRatioRecord


@pytest.mark.parametrize(
    ("area_width", "target_width"),
    [
        (240, 103),
        (200, 100),
        (160, 103),
        (320, 120),
        (130, 103),
    ],
)
def test_compute_split_ratios_exact_centering(area_width: int, target_width: int) -> None:
    outer, inner = compute_split_ratios(area_width, target_width)
    assert MIN_SPLIT_RATIO <= outer <= MAX_SPLIT_RATIO
    assert MIN_SPLIT_RATIO <= inner <= MAX_SPLIT_RATIO

    left_width = area_width * outer * inner
    center_width = area_width * outer * (1.0 - inner)
    right_width = area_width * (1.0 - outer)

    assert center_width == pytest.approx(target_width, abs=1e-6)
    assert left_width == pytest.approx(right_width, abs=1e-6)
    assert left_width + center_width + right_width == pytest.approx(area_width, abs=1e-6)


def test_compute_split_ratios_clamps_tight_viewports() -> None:
    # W=120, T=103 -> raw outer=0.929 > 0.9, raw inner=0.076 < 0.1
    outer, inner = compute_split_ratios(120, 103)
    assert outer == MAX_SPLIT_RATIO
    assert inner == MIN_SPLIT_RATIO


@pytest.mark.parametrize("area_width", [103, 90, 20, 0, -5])
def test_compute_split_ratios_narrow_or_non_positive(area_width: int) -> None:
    assert should_collapse(area_width, 103) is True
    outer, inner = compute_split_ratios(area_width, 103)
    assert outer == MAX_SPLIT_RATIO
    assert inner == MIN_SPLIT_RATIO


def test_clamp_ratio_bounds() -> None:
    assert clamp_ratio(0.0) == MIN_SPLIT_RATIO
    assert clamp_ratio(0.05) == MIN_SPLIT_RATIO
    assert clamp_ratio(0.5) == 0.5
    assert clamp_ratio(0.95) == MAX_SPLIT_RATIO
    assert clamp_ratio(2.0) == MAX_SPLIT_RATIO


def test_extract_and_lookup_split_ratios() -> None:
    tree = {
        "type": "split",
        "direction": "right",
        "ratio": 0.35,
        "first": {"type": "pane", "pane_id": "w1:p1"},
        "second": {
            "type": "split",
            "direction": "down",
            "ratio": 0.6,
            "first": {"type": "pane", "pane_id": "w1:p2"},
            "second": {"type": "pane", "pane_id": "w1:p3"},
        },
    }
    assert extract_split_ratios(tree) == (
        SplitRatioRecord(path=(), ratio=0.35),
        SplitRatioRecord(path=(True,), ratio=0.6),
    )
    assert current_split_ratio(tree, ()) == 0.35
    assert current_split_ratio(tree, (True,)) == 0.6
    assert current_split_ratio(tree, (False,)) is None
    assert current_split_ratio(tree, (True, False)) is None


def test_build_isolation_origin_selects_touching_neighbor() -> None:
    tree = {
        "type": "split",
        "direction": "right",
        "ratio": 0.3,
        "first": {"type": "pane", "pane_id": "w1:p1"},
        "second": {
            "type": "split",
            "direction": "down",
            "ratio": 0.5,
            "first": {"type": "pane", "pane_id": "w1:p2"},
            "second": {"type": "pane", "pane_id": "w1:p3"},
        },
    }
    origin_p1 = build_isolation_origin(tree, "w1:p1", "w1:t1", "w1")
    assert origin_p1 is not None
    assert origin_p1.was_first is True
    assert origin_p1.split_direction == "right"
    assert origin_p1.neighbor_pane_id == "w1:p2"
    assert origin_p1.fallback_sibling_ids == ("w1:p3",)
    assert origin_p1.parent_ratio == 0.3

    origin_p3 = build_isolation_origin(tree, "w1:p3", "w1:t1", "w1")
    assert origin_p3 is not None
    assert origin_p3.was_first is False
    assert origin_p3.split_direction == "down"
    assert origin_p3.neighbor_pane_id == "w1:p2"
    assert origin_p3.fallback_sibling_ids == ("w1:p1",)


def test_has_expected_centered_tree() -> None:
    valid = {
        "type": "split",
        "direction": "right",
        "ratio": 0.7,
        "first": {
            "type": "split",
            "direction": "right",
            "ratio": 0.4,
            "first": {"type": "pane", "pane_id": "w1:p3"},
            "second": {"type": "pane", "pane_id": "w1:p1"},
        },
        "second": {"type": "pane", "pane_id": "w1:p2"},
    }
    assert has_expected_centered_tree(valid, "w1:p3", "w1:p1", "w1:p2") is True
    assert has_expected_centered_tree(valid, "w1:p2", "w1:p1", "w1:p3") is False
    assert has_expected_centered_tree({"type": "pane", "pane_id": "w1:p1"}, "a", "b", "c") is False

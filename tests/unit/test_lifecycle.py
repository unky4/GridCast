"""Labelled synthetic monitoring outcomes."""

from datetime import UTC, datetime

import pytest

from gridcast.jobs.lifecycle import summarize, targets


def test_targets_strictly_follow_boundary():
    issue = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    values = targets(issue)
    assert len(set(values)) == 48
    assert values[0] > issue
    assert values[-1] == issue.replace(day=26)


def test_known_errors_and_constant_shift():
    rows = [
        dict(actual_mw=12, baseline_mw=10, prediction_mw=10),
        dict(actual_mw=14, baseline_mw=10, prediction_mw=10),
        dict(actual_mw=None, baseline_mw=10, prediction_mw=10),
    ]
    result = summarize(rows, minimum=2, shift_threshold=2, mae_threshold=100)
    assert result["expected"] == 3
    assert result["missing"] == 1
    assert result["mae_mw"] == 3
    assert result["rmse_mw"] == pytest.approx(10**0.5)
    assert result["bias_mw"] == -3
    assert result["drift"] is True
    assert result["status"] == "advisory"


def test_no_labels_never_zero_error():
    result = summarize([], minimum=48, shift_threshold=2, mae_threshold=100)
    assert result["mae_mw"] is None
    assert result["status"] == "insufficient_data"

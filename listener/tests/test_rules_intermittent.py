from dataclasses import replace
from datetime import timedelta

import pytest

from chase.config import ConfigError, _validate_rules
from chase.rules import finalized, find_episodes, settle_seconds
from tests.conftest import T0, make_windows

HOP = 0.48
MIN = 60


def barking_minutes(minutes: list[int], burst_seconds: float = 4.0):
    """A short burst at the start of each listed minute after T0 (T0 is on a minute boundary)."""
    out = []
    for m in minutes:
        out += make_windows(T0 + timedelta(minutes=m), burst_seconds)
    return out


def test_15_of_30_minutes_is_an_intermittent_episode(sa_full):
    ws = barking_minutes(list(range(0, 30, 2)))  # 15 minutes, every other one
    eps = find_episodes(ws, sa_full, HOP)
    assert len(eps) == 1
    e = eps[0]
    assert e.triggers == ("intermittent",)
    assert e.barking_minutes == 15
    assert e.start == T0
    assert e.end == ws[-1].end


def test_14_of_30_minutes_is_not(sa_full):
    ws = barking_minutes(list(range(0, 28, 2)))  # 14 minutes
    assert find_episodes(ws, sa_full, HOP) == []


def test_15_minutes_spread_over_31_is_not(sa_full):
    ws = barking_minutes([*range(0, 28, 2), 30])  # 15 minutes, but only 14 inside any 30
    assert len({w.start.minute for w in ws}) == 15
    assert find_episodes(ws, sa_full, HOP) == []


def test_off_when_unset(sa_rules):
    ws = barking_minutes(list(range(0, 30, 2)))
    assert find_episodes(ws, sa_rules, HOP) == []


def test_continuous_inside_intermittent_is_one_episode_with_both_triggers(sa_full):
    ws = barking_minutes(list(range(0, 10, 2))) + make_windows(T0 + timedelta(minutes=10), 11 * MIN)
    eps = find_episodes(ws, sa_full, HOP)
    assert len(eps) == 1
    assert eps[0].triggers == ("continuous", "intermittent")
    assert eps[0].start == T0
    assert eps[0].merged_from == 1


def test_long_stretch_is_one_episode(sa_full):
    # Every other minute for 90 minutes: one long episode, not three.
    ws = barking_minutes(list(range(0, 90, 2)))
    eps = find_episodes(ws, sa_full, HOP)
    assert len(eps) == 1
    assert eps[0].barking_minutes == 45


def test_separate_stretches_merge_within_separation(sa_full):
    first = list(range(0, 30, 2))  # ends minute 28
    second = [m + 28 + 8 for m in range(0, 30, 2)]  # starts 8 minutes after the first ends
    eps = find_episodes(barking_minutes(first + second), sa_full, HOP)
    assert len(eps) == 1


def test_settle_covers_the_intermittent_window(sa_full, sa_rules):
    assert settle_seconds(sa_rules) == 600
    assert settle_seconds(sa_full) == (10 + 30 + 1) * 60


def test_finalized_waits_for_intermittent_settle(sa_full):
    eps = find_episodes(barking_minutes(list(range(0, 30, 2))), sa_full, HOP)
    end = eps[0].end
    assert finalized(eps, end + timedelta(minutes=40), sa_full) == []
    assert finalized(eps, end + timedelta(minutes=41), sa_full) == eps


@pytest.mark.parametrize(
    ("w", "n"), [(30, None), (None, 15), (30, 31), (30, 0), (0, 1), (30, 15.5)]
)
def test_config_rejects_bad_intermittent_keys(sa_rules, w, n):
    with pytest.raises(ConfigError):
        _validate_rules(
            replace(sa_rules, intermittent_window_minutes=w, intermittent_min_minutes=n)
        )

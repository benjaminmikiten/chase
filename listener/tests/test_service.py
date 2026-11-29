import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from prometheus_client import CollectorRegistry

from chase.audio import Spool
from chase.config import Settings, load_settings
from chase.metrics import Metrics
from chase.service import Service
from chase.store import BarkLog
from tests.conftest import PRESETS, T0

RATE = 16000
HOP = 0.48
WIN = 0.96


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class ScriptedDetector:
    """Scores 0.9 inside barking intervals, 0.1 outside."""

    def __init__(self, intervals: list[tuple[datetime, datetime]]):
        self.intervals = intervals
        self.current: datetime | None = None

    def score(self, audio_16k: np.ndarray) -> float:
        assert self.current is not None
        return 0.9 if any(a <= self.current < b for a, b in self.intervals) else 0.1


class Rig:
    def __init__(self, tmp: Path, settings: Settings, detector: ScriptedDetector, clock: Clock):
        self.settings, self.detector, self.clock = settings, detector, clock
        self.log = BarkLog(settings.data_dir / "chase.sqlite")
        self.spool = Spool(settings.data_dir / "spool", RATE)
        self.registry = CollectorRegistry()
        self.metrics = Metrics(self.registry)
        self.service = Service(settings, self.log, detector, self.spool, self.metrics, clock)

    def feed(
        self,
        start: datetime,
        seconds: float,
        loudness_amp: float = 0.1,
        tick_every: float | None = None,
    ) -> None:
        """Feed windows every hop across [start, start+seconds], advancing the clock.

        With tick_every, call tick() whenever that much clock time has passed (like run()).
        """
        audio = (loudness_amp * np.ones(int(WIN * RATE))).astype(np.float32)
        t = 0.0
        next_tick = start + timedelta(seconds=tick_every) if tick_every else None
        while t + WIN <= seconds + 1e-9:
            s = start + timedelta(seconds=t)
            self.detector.current = s
            self.clock.t = s + timedelta(seconds=WIN)
            self.service.on_window(s, s + timedelta(seconds=WIN), audio, audio)
            if next_tick is not None and self.clock.t >= next_tick:
                self.service.tick()
                next_tick += timedelta(seconds=tick_every or 0)
            t += HOP

    def idle(self, until: datetime, tick_every: float = 10.0) -> None:
        """Silence: advance the clock to `until`, ticking every tick_every seconds."""
        while self.clock.t < until:
            self.clock.t = min(until, self.clock.t + timedelta(seconds=tick_every))
            self.service.tick()

    def tick_at(self, t: datetime) -> None:
        self.clock.t = t
        self.service.tick()

    def value(self, name: str, labels: dict | None = None) -> float | None:
        return self.registry.get_sample_value(name, labels or {})


@pytest.fixture
def make_rig(tmp_path):
    def _make(
        intervals, extra: str = "", clock: Clock | None = None, intermittent: bool = False
    ) -> Rig:
        # Most tests exercise the continuous rule alone; intermittent=True keeps the preset's.
        off = (
            ""
            if intermittent
            else ("  intermittent_window_minutes: null\n  intermittent_min_minutes: null\n")
        )
        cfg = tmp_path / "chase.yaml"
        cfg.write_text(
            f"rules:\n  preset: san-antonio\n{off}{extra}capture_rate: {RATE}\n"
            f"data_dir: {tmp_path / 'data'}\n"
        )
        settings = load_settings(cfg, PRESETS)
        return Rig(tmp_path, settings, ScriptedDetector(intervals), clock or Clock(T0))

    return _make


def outbox(rig: Rig) -> Path:
    return rig.settings.data_dir / "outbox"


def events(capsys, name: str) -> list[dict]:
    out = []
    for line in capsys.readouterr().out.splitlines():
        rec = json.loads(line)
        if rec["event"] == name:
            out.append(rec)
    return out


def test_episode_written_once_after_separation(make_rig, capsys):
    end = T0 + timedelta(minutes=11)
    rig = make_rig([(T0, end)])
    rig.feed(T0, 11 * 60)
    rig.tick_at(end + timedelta(minutes=9))
    assert not (outbox(rig) / "episodes").exists() or not any((outbox(rig) / "episodes").iterdir())
    rig.tick_at(end + timedelta(minutes=10, seconds=1))
    dirs = list((outbox(rig) / "episodes").iterdir())
    assert [d.name for d in dirs] == ["ep-20261108T120000Z"]
    assert rig.value("chase_episodes_total") == 1
    rig.tick_at(end + timedelta(minutes=11))
    assert rig.value("chase_episodes_total") == 1
    assert len(events(capsys, "episode")) == 1


def test_two_episodes_make_violation_manifest(make_rig, capsys):
    a = (T0, T0 + timedelta(minutes=11))
    b = (T0 + timedelta(hours=12), T0 + timedelta(hours=12, minutes=11))
    rig = make_rig([a, b])
    rig.feed(a[0], 11 * 60)
    rig.tick_at(a[1] + timedelta(minutes=11))
    rig.feed(b[0], 11 * 60)
    rig.tick_at(b[1] + timedelta(minutes=11))
    rev1 = outbox(rig) / "violations" / "v-20261108T120000Z" / "rev-1.json"
    m = json.loads(rev1.read_text())
    assert m["episode_ids"] == ["ep-20261108T120000Z", "ep-20261109T000000Z"]
    assert len(m["hourly_history"]) == 720
    assert rig.value("chase_violations_total") == 1
    assert len(events(capsys, "violation")) == 1


def test_restart_mid_episode(make_rig, capsys):
    end = T0 + timedelta(minutes=11)
    clock = Clock(T0)
    rig = make_rig([(T0, end)], clock=clock)
    rig.feed(T0, 6 * 60)
    rig.tick_at(T0 + timedelta(minutes=6))
    rig.log.close()
    rig2 = make_rig([(T0, end)], clock=clock)
    rig2.feed(T0 + timedelta(minutes=6), 5 * 60)
    rig2.tick_at(end + timedelta(minutes=11))
    rig2.tick_at(end + timedelta(minutes=12))
    dirs = list((outbox(rig2) / "episodes").iterdir())
    assert [d.name for d in dirs] == ["ep-20261108T120000Z"]
    meta = json.loads((dirs[0] / "metadata.json").read_text())
    assert meta["end"].startswith("2026-11-08T12:10:5") or meta["end"].startswith(
        "2026-11-08T12:11"
    )
    assert len(events(capsys, "episode")) == 1


def test_restart_after_violation_no_new_revision(make_rig):
    a = (T0, T0 + timedelta(minutes=11))
    b = (T0 + timedelta(hours=2), T0 + timedelta(hours=2, minutes=11))
    clock = Clock(T0)
    rig = make_rig([a, b], clock=clock)
    rig.feed(a[0], 11 * 60)
    rig.feed(b[0], 11 * 60)
    rig.tick_at(b[1] + timedelta(minutes=11))
    rig.log.close()
    rig2 = make_rig([a, b], clock=clock)
    rig2.tick_at(b[1] + timedelta(minutes=12))
    files = sorted(p.name for p in (outbox(rig2) / "violations").rglob("*.json"))
    assert files == ["rev-1.json"]


def test_capture_timeout_counts_and_heartbeat_stalls(make_rig, capsys):
    rig = make_rig([])
    rig.feed(T0, 2.0)
    beat = rig.value("chase_heartbeat_timestamp_seconds")
    assert beat is not None
    for i in range(3):
        rig.clock.t = T0 + timedelta(seconds=10 + i)
        rig.service.on_capture_timeout()
    assert rig.value("chase_audio_errors_total", {"reason": "capture"}) == 3
    assert rig.value("chase_heartbeat_timestamp_seconds") == beat
    assert len(events(capsys, "capture_error")) == 3


def test_episode_clip_includes_pre_post_roll(make_rig):
    end = T0 + timedelta(minutes=11)
    rig = make_rig([(T0, end)])
    pre = T0 - timedelta(minutes=1)
    block = np.full(RATE, 0.05, dtype=np.float32)
    for s in range(13 * 60):
        rig.spool.write(pre + timedelta(seconds=s), block)
    rig.feed(T0, 11 * 60)
    rig.tick_at(end + timedelta(minutes=11))
    d = next((outbox(rig) / "episodes").iterdir())
    info = sf.info(str(d / "audio.flac"))
    meta = json.loads((d / "metadata.json").read_text())
    episode_len = (
        datetime.fromisoformat(meta["end"]) - datetime.fromisoformat(meta["start"])
    ).total_seconds()
    assert info.duration == pytest.approx(episode_len + 60, abs=WIN)
    data, _ = sf.read(str(d / "audio.flac"))
    assert np.abs(data).max() > 0.04  # real audio, not zero-fill


def test_loudness_gate(make_rig):
    rig = make_rig([(T0, T0 + timedelta(minutes=1))], extra="  min_loudness_dbfs: -30\n")
    rig.feed(T0, 5.0, loudness_amp=0.01)  # -40 dBFS
    assert rig.value("chase_barking_windows_total") == 0
    rig2 = make_rig([(T0, T0 + timedelta(minutes=1))])
    rig2.feed(T0 + timedelta(seconds=10), 5.0, loudness_amp=0.01)
    assert rig2.value("chase_barking_windows_total") > 0


def test_gauges_during_run(make_rig):
    rig = make_rig([(T0, T0 + timedelta(minutes=30))])
    rig.feed(T0, 7 * 60 + 42)
    rig.tick_at(rig.clock.t + timedelta(seconds=2))
    assert rig.value("chase_barking_now") == 1
    assert rig.value("chase_current_run_seconds") == pytest.approx(462, abs=1)
    assert rig.value("chase_seconds_until_episode") == pytest.approx(138, abs=1)
    assert rig.value("chase_in_episode") == 0
    assert rig.value("chase_episodes_per_window") == 2
    rig.tick_at(rig.clock.t + timedelta(minutes=1))
    assert rig.value("chase_barking_now") == 0


def test_prune_keeps_audio_for_long_unfinalized_episode(make_rig):
    # A 3-hour bout has ended but isn't finalized yet; spool_minutes is 120. The spool must still
    # hold its pre-roll so the clip is complete.
    end = T0 + timedelta(hours=3)
    rig = make_rig([(T0, end)], extra="spool_minutes: 120\n")
    first = T0 - timedelta(seconds=30)
    rig.spool.write(first, np.full(RATE * 60, 0.05, dtype=np.float32))
    rig.spool.flush()
    rig.feed(T0, 3 * 3600, loudness_amp=0.1)
    rig.tick_at(end + timedelta(minutes=5))  # run over, episode not yet final
    seg = rig.spool.extract(first, first + timedelta(seconds=30))
    assert np.abs(seg).max() > 0.04


def _replay(rig: Rig):
    from chase.rules import assign_violations, find_episodes

    ws = rig.log.windows_between(T0 - timedelta(days=1), T0 + timedelta(days=5))
    eps = find_episodes(ws, rig.settings.rules, HOP)
    return eps, assign_violations([], eps, rig.settings.rules)


def _live(rig: Rig):
    eps = rig.log.episodes_between(T0 - timedelta(days=1), T0 + timedelta(days=5))
    vs = rig.log.latest_violations(T0 - timedelta(days=1))
    return eps, vs


def test_live_matches_replay_when_runs_merge(make_rig):
    # Episode A (11 min); run B starts 8 min after A ends and lasts 11 min. They must merge.
    a_end = T0 + timedelta(minutes=11)
    b_start = a_end + timedelta(minutes=8)
    rig = make_rig([(T0, a_end), (b_start, b_start + timedelta(minutes=11))])
    rig.feed(T0, 11 * 60, tick_every=10)
    rig.idle(b_start)
    rig.feed(b_start, 11 * 60, tick_every=10)
    rig.idle(rig.clock.t + timedelta(minutes=15))
    live_eps, live_vs = _live(rig)
    replay_eps, replay_vs = _replay(rig)
    assert [e.id for e in live_eps] == [e.id for e in replay_eps] == ["ep-20261108T120000Z"]
    assert live_eps[0].merged_from == 2
    assert live_vs == replay_vs == []


@pytest.mark.parametrize("seed", range(6))
def test_live_matches_replay_random_with_restarts(make_rig, seed):
    import random

    rng = random.Random(seed)
    clock = Clock(T0)
    intervals = []
    t = T0
    for _ in range(rng.randint(2, 4)):
        t += timedelta(minutes=rng.choice([3, 8, 12, 40, 200]))
        length = timedelta(minutes=rng.choice([4, 9, 11, 14]))
        intervals.append((t, t + length))
        t += length
    rig = make_rig(intervals, clock=clock)
    for start, end in intervals:
        rig.idle(start)
        rig.feed(start, (end - start).total_seconds(), tick_every=10)
        if rng.random() < 0.5:  # restart: new Service on the same log/spool/outbox
            rig.log.close()
            rig = make_rig(intervals, clock=clock)
    rig.idle(rig.clock.t + timedelta(minutes=15))
    live_eps, live_vs = _live(rig)
    replay_eps, replay_vs = _replay(rig)
    assert [e.id for e in live_eps] == [e.id for e in replay_eps]
    assert [(v.id, v.episode_ids) for v in live_vs] == [(v.id, v.episode_ids) for v in replay_vs]


def test_failed_episode_write_is_retried_after_restart(make_rig, monkeypatch):
    from chase import service as service_mod

    a = (T0, T0 + timedelta(minutes=11))
    b = (T0 + timedelta(hours=1), T0 + timedelta(hours=1, minutes=11))
    clock = Clock(T0)
    rig = make_rig([a, b], clock=clock)
    real = service_mod.write_episode
    calls = {"fail": True}

    def flaky(outbox, episode, *args, **kwargs):
        if calls["fail"] and episode.start == a[0]:
            raise OSError("disk hiccup")
        return real(outbox, episode, *args, **kwargs)

    monkeypatch.setattr(service_mod, "write_episode", flaky)
    rig.feed(a[0], 11 * 60)
    rig.tick_at(a[1] + timedelta(minutes=11))  # A fails
    rig.feed(b[0], 11 * 60)
    rig.tick_at(b[1] + timedelta(minutes=11))  # B saved; A still failing
    calls["fail"] = False
    rig.log.close()
    rig2 = make_rig([a, b], clock=clock)
    rig2.tick_at(b[1] + timedelta(minutes=12))
    ids = [e.id for e in rig2.log.episodes_between(T0 - timedelta(hours=1), T0 + timedelta(days=1))]
    assert ids == ["ep-20261108T120000Z", "ep-20261108T130000Z"]
    assert rig2.log.latest_violations(T0 - timedelta(days=1))[0].episode_ids == tuple(ids)


def test_backlog_one_short_clip_per_burst(make_rig):
    bursts = [(T0 + timedelta(seconds=s), T0 + timedelta(seconds=s + 3)) for s in (0, 6, 12)]
    long_start = T0 + timedelta(seconds=30)
    bursts.append((long_start, long_start + timedelta(seconds=130)))
    rig = make_rig(bursts)
    rig.service._backlog_cursor = T0 - timedelta(minutes=1)
    block = np.full(RATE, 0.05, dtype=np.float32)
    for s in range(-10, 200):
        rig.spool.write(T0 + timedelta(seconds=s), block)
    rig.feed(T0, 170)
    rig.tick_at(T0 + timedelta(seconds=200))
    clips = sorted((rig.settings.data_dir / "backlog").rglob("*.flac"))
    # 3 short bursts -> 3 clips; the 130 s burst -> clips at +0, +60, +120 s.
    assert len(clips) == 6
    assert all(sf.info(str(c)).duration <= 5.0 + 1e-6 for c in clips)
    rig.tick_at(T0 + timedelta(seconds=210))
    assert len(sorted((rig.settings.data_dir / "backlog").rglob("*.flac"))) == 6


def test_no_backlog_clip_per_window(make_rig):
    rig = make_rig([(T0, T0 + timedelta(minutes=1))])
    rig.feed(T0, 30)
    assert not (rig.settings.data_dir / "backlog").exists() or not any(
        (rig.settings.data_dir / "backlog").rglob("*.flac")
    )


def test_live_status_follows_windows_between_ticks(make_rig):
    """The live page sees barking as each window is scored, without waiting for a tick."""
    rig = make_rig([(T0, T0 + timedelta(minutes=3))])
    rig.feed(T0, 3 * 60)
    snap = rig.service.live.snapshot()
    assert snap["state"] == "barking"
    assert snap["run"]["duration_seconds"] == pytest.approx(3 * 60, abs=1)
    assert rig.value("chase_barking_now") in (None, 0.0)  # the gauge waits for a tick


def test_live_status_survives_a_restart_mid_bout(make_rig, tmp_path):
    rig = make_rig([(T0, T0 + timedelta(minutes=5))])
    rig.feed(T0, 5 * 60)
    rig.log.close()
    clock = Clock(rig.clock.t + timedelta(seconds=3))
    again = make_rig([], clock=clock)
    again.service.live.scored(clock.t, 0.1)
    snap = again.service.live.snapshot()
    assert snap["run"]["start"] == "2026-11-08T12:00:00Z"
    assert snap["run"]["duration_seconds"] > 4 * 60


def _intermittent_intervals(rng, start):
    """Short bursts every 40 s to 2.5 min, in bouts of varying length and spacing."""
    out = []
    t = start
    for _ in range(rng.randint(2, 3)):
        t += timedelta(minutes=rng.choice([5, 12, 25, 60]))
        bout_end = t + timedelta(minutes=rng.choice([10, 20, 35]))
        while t < bout_end:
            out.append((t, t + timedelta(seconds=rng.choice([2, 5, 9]))))
            t += timedelta(seconds=rng.choice([40, 70, 100, 150]))
    return out


@pytest.mark.parametrize("seed", range(4))
def test_live_matches_replay_intermittent_with_restarts(make_rig, seed):
    import random

    rng = random.Random(seed)
    clock = Clock(T0)
    intervals = _intermittent_intervals(rng, T0)
    rig = make_rig(intervals, clock=clock, intermittent=True)
    for start, end in intervals:
        rig.idle(start)
        rig.feed(start, (end - start).total_seconds() + WIN, tick_every=10)
        if rng.random() < 0.05:  # restart: new Service on the same log/spool/outbox
            rig.log.close()
            rig = make_rig(intervals, clock=clock, intermittent=True)
    rig.idle(rig.clock.t + timedelta(minutes=45))
    live_eps, live_vs = _live(rig)
    replay_eps, replay_vs = _replay(rig)
    assert [(e.id, e.end, e.triggers) for e in live_eps] == [
        (e.id, e.end, e.triggers) for e in replay_eps
    ]
    assert [(v.id, v.episode_ids) for v in live_vs] == [(v.id, v.episode_ids) for v in replay_vs]


def test_intermittent_episode_written_with_triggers(make_rig):
    intervals = [
        (T0 + timedelta(minutes=m), T0 + timedelta(minutes=m, seconds=4)) for m in range(0, 30, 2)
    ]
    rig = make_rig(intervals, intermittent=True)
    for a, b in intervals:
        rig.idle(a)
        rig.feed(a, (b - a).total_seconds() + WIN, tick_every=10)
    rig.idle(rig.clock.t + timedelta(minutes=40))
    assert not (outbox(rig) / "episodes").exists()  # still inside the settle time
    rig.idle(rig.clock.t + timedelta(minutes=2))
    (ep,) = (outbox(rig) / "episodes").iterdir()
    meta = json.loads((ep / "metadata.json").read_text())
    assert meta["triggers"] == ["intermittent"]
    assert meta["barking_minutes"] == 15


def test_mic_silence_gauge_and_events(make_rig, capsys):
    rig = make_rig([])
    rig.feed(T0, 10, loudness_amp=0.1)
    assert rig.value("chase_mic_silent_seconds") == 0
    rig.feed(rig.clock.t, 90, loudness_amp=0.0)  # muted: exact zeros
    assert rig.value("chase_mic_silent_seconds") == pytest.approx(90, abs=2)
    rig.feed(rig.clock.t, 10, loudness_amp=0.1)
    assert rig.value("chase_mic_silent_seconds") == 0
    rig.feed(rig.clock.t, 30, loudness_amp=1e-5)  # -100 dBFS: dither from a muted mic
    assert rig.value("chase_mic_silent_seconds") == pytest.approx(30, abs=2)
    rig.feed(rig.clock.t, 10, loudness_amp=0.01)  # -40 dBFS: a quiet yard is still sound
    assert rig.value("chase_mic_silent_seconds") == 0
    out = capsys.readouterr().out
    names = [json.loads(line)["event"] for line in out.splitlines()]
    assert names.count("mic_silent") == 1
    assert names.count("mic_sound_resumed") == 1


def _stretch(start, minutes=30):
    """A 4 s burst every other minute for `minutes`: 15 barking minutes per 30."""
    return [
        (start + timedelta(minutes=m), start + timedelta(minutes=m, seconds=4))
        for m in range(0, minutes, 2)
    ]


@pytest.mark.parametrize(("pause", "expected"), [(8, 1), (13, 2)])
def test_live_matches_replay_when_late_qualifying_stretch_merges(make_rig, pause, expected):
    # Episode A, then bursts that start `pause` minutes after A ends but only add up to an
    # intermittent episode ~28 minutes later. Within min_separation they must merge into A, which
    # live can only get right if it waits the full intermittent settle before finalizing A.
    a = _stretch(T0)
    a_end = a[-1][1] + timedelta(seconds=WIN)
    b = _stretch(a_end + timedelta(minutes=pause))
    intervals = a + b
    rig = make_rig(intervals, intermittent=True)
    for start, end in intervals:
        rig.idle(start)
        rig.feed(start, (end - start).total_seconds() + WIN, tick_every=10)
    rig.idle(rig.clock.t + timedelta(minutes=45))
    live_eps, live_vs = _live(rig)
    replay_eps, replay_vs = _replay(rig)
    assert len(replay_eps) == expected
    assert [(e.id, e.end, e.merged_from) for e in live_eps] == [
        (e.id, e.end, e.merged_from) for e in replay_eps
    ]
    if expected == 1:
        assert live_eps[0].merged_from == 2
    assert [(v.id, v.episode_ids) for v in live_vs] == [(v.id, v.episode_ids) for v in replay_vs]

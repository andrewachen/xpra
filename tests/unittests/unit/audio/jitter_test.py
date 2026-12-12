#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.
# ABOUTME: Tests for the exponential-decay jitter histogram and the sink-side
# ABOUTME: jitter measurement used by the adaptive audio buffer, including
# ABOUTME: out-of-order / duplicate packet handling on lossy transports.

import unittest
from collections import deque
from time import monotonic
from unittest.mock import patch

from xpra.audio.jitter import (
    DelayHistogram,
    JITTER_MIN_SAMPLES, JITTER_PERCENTILE, MAX_JITTER_BUFFER,
    JITTER_FORGET_FACTOR, JITTER_BUCKET_MS, JITTER_NUM_BUCKETS,
    PEAK_HOLD_SECONDS,
)


class TestDelayHistogram(unittest.TestCase):

    def test_empty_histogram(self):
        h = DelayHistogram()
        assert h.count == 0
        assert h.percentile(0.5) == 0.0
        assert h.percentile(0.97) == 0.0

    def test_single_sample(self):
        h = DelayHistogram()
        h.add(10.0)
        assert h.count == 1
        # 10ms → bucket 2 (index 2, range 10–15ms), centroid = 12.5ms
        p50 = h.percentile(0.5)
        assert p50 == 12.5, f"expected 12.5, got {p50}"

    def test_uniform_low_jitter(self):
        h = DelayHistogram()
        # add 100 samples all at ~5ms jitter:
        for _ in range(100):
            h.add(5.0)
        assert h.count == 100
        p97 = h.percentile(0.97)
        # all samples in bucket 1 (5–10ms), centroid = 7.5:
        assert p97 == 7.5, f"expected 7.5, got {p97}"

    def test_high_jitter_spike(self):
        h = DelayHistogram()
        # 80 low-jitter samples, then 20 high-jitter:
        for _ in range(80):
            h.add(5.0)
        for _ in range(20):
            h.add(100.0)
        p97 = h.percentile(0.97)
        # with 20% high jitter, p97 should be in the high bucket:
        assert p97 > 50, f"expected >50, got {p97}"

    def test_exponential_decay(self):
        h = DelayHistogram()
        # add old high-jitter samples:
        for _ in range(50):
            h.add(200.0)
        old_p97 = h.percentile(0.97)
        # now add many low-jitter samples to decay the old ones:
        for _ in range(200):
            h.add(5.0)
        new_p97 = h.percentile(0.97)
        assert new_p97 < old_p97, f"decay failed: old={old_p97}, new={new_p97}"
        # should be back near the low bucket:
        assert new_p97 < 50, f"expected <50 after decay, got {new_p97}"

    def test_clear(self):
        h = DelayHistogram()
        for _ in range(50):
            h.add(10.0)
        h.clear()
        assert h.count == 0
        assert h.percentile(0.5) == 0.0

    def test_max_bucket_clamp(self):
        h = DelayHistogram()
        h.add(9999.0)  # far beyond MAX_JITTER_BUFFER
        p50 = h.percentile(0.5)
        # should land in the last bucket:
        expected = (JITTER_NUM_BUCKETS - 1 + 0.5) * JITTER_BUCKET_MS
        assert p50 == expected, f"expected {expected}, got {p50}"

    def test_negative_sample_clamped(self):
        # a negative delay must not index outside the histogram:
        h = DelayHistogram()
        h.add(-50.0)
        assert h.count == 1
        assert h.percentile(0.5) == 2.5, f"expected first bucket centroid 2.5, got {h.percentile(0.5)}"


class FakeQueueElement:
    """ records GStreamer element property access for controller tests

    Enforces the guint64 property range the way the real GstQueue does:
    a negative value raises TypeError ("could not convert to guint64"),
    which is what made a bad controller interaction abort add_data.
    The default initial max matches the pipeline's QUEUE_TIME (450ms).
    """
    MS_TO_NS = 1_000_000
    GUINT64_MAX = 2 ** 64 - 1

    def __init__(self, max_ms=450):
        self.props = {
            "max-size-time": max_ms * self.MS_TO_NS,
            "min-threshold-time": 0,
            "current-level-time": 0,
        }
        self.set_calls: list[tuple[str, object]] = []

    def get_property(self, name):
        return self.props[name]

    def set_property(self, name, value):
        if not 0 <= value <= self.GUINT64_MAX:
            raise TypeError(f"property '{name}' could not convert {value} to guint64")
        self.set_calls.append((name, value))
        self.props[name] = value

    def max_ms(self) -> int:
        return self.props["max-size-time"] // self.MS_TO_NS

    def min_ms(self) -> int:
        return self.props["min-threshold-time"] // self.MS_TO_NS


def make_sink():
    """Construct a real AudioSink without starting a GStreamer pipeline."""
    from xpra.audio.sink import AudioSink
    with patch("xpra.audio.sink.get_default_sink_plugin", return_value="fakesink"), \
            patch("xpra.audio.sink.get_sink_plugins", return_value=["fakesink"]), \
            patch("xpra.audio.sink.get_decoders", return_value={"opus": object()}), \
            patch("xpra.audio.sink.CODEC_ORDER", ("opus",)), \
            patch("xpra.audio.sink.get_decoder_elements", return_value=("", "", "")), \
            patch("xpra.audio.sink.DEFAULT_SINK_PLUGIN_OPTIONS", {}), \
            patch.object(AudioSink, "setup_pipeline_and_bus", return_value=False):
        return AudioSink("fakesink", {}, ["opus"], {})


class FakeClock:
    """ monotonic() replacement the tests can advance """
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestSinkJitterMeasurement(unittest.TestCase):
    """ Drive the real AudioSink._measure_jitter with a controllable clock """

    @staticmethod
    def measure(sink, metadata: dict, clock: FakeClock, at: float | None = None) -> None:
        if at is not None:
            clock.now = at
        with patch("xpra.audio.sink.monotonic", clock):
            sink._measure_jitter(metadata)

    def make_state(self):
        sink = make_sink()
        clock = FakeClock()
        return sink, clock

    def test_no_timestamp(self):
        sink, clock = self.make_state()
        self.measure(sink, {}, clock)
        assert sink._delay_histogram.count == 0

    def test_first_packet_no_jitter(self):
        sink, clock = self.make_state()
        self.measure(sink, {"timestamp": 1_000_000_000}, clock)
        # first packet establishes baseline, no jitter sample:
        assert sink._delay_histogram.count == 0
        assert sink._last_audio_server_time == 1000

    def test_steady_stream(self):
        """20ms frames arriving at steady 20ms intervals produce near-zero jitter."""
        sink, clock = self.make_state()
        for i in range(50):
            self.measure(sink, {"timestamp": (1000 + i * 20) * 1_000_000}, clock)
            clock.advance(0.020)
        # 49 jitter samples (first packet is baseline):
        assert sink._delay_histogram.count == 49
        p97 = sink._delay_histogram.percentile(0.97)
        assert p97 < 10, f"expected near-zero jitter, got {p97}"

    def test_network_jitter(self):
        """Packets arriving at 5-35ms intervals against a steady 20ms PTS produce jitter."""
        sink, clock = self.make_state()
        for i in range(60):
            jitter = 5 + (i * 7 % 30)  # 5-35ms arrivals
            self.measure(sink, {"timestamp": (1000 + i * 20) * 1_000_000}, clock)
            clock.advance(jitter / 1000.0)
        p97 = sink._delay_histogram.percentile(0.97)
        assert p97 > 5, f"expected measurable jitter, got {p97}"

    def test_fallback_to_time_key(self):
        """Falls back to 'time' (monotonic ms) when no PTS."""
        sink, clock = self.make_state()
        self.measure(sink, {"time": 5000}, clock)
        self.measure(sink, {"time": 5020}, clock, at=clock.now + 0.020)
        assert sink._delay_histogram.count == 1

    def test_gap_filter(self):
        """Gaps > 2s are filtered out (outage recovery)."""
        sink, clock = self.make_state()
        self.measure(sink, {"timestamp": 1_000_000_000}, clock)
        # 3 second gap:
        self.measure(sink, {"timestamp": 4_000_000_000}, clock, at=clock.now + 3.0)
        assert sink._delay_histogram.count == 0

    def test_peak_detection(self):
        """Large spikes should be recorded in _delay_peaks."""
        sink, clock = self.make_state()
        sink._cached_p97 = 10.0  # pretend p97 is 10ms
        self.measure(sink, {"timestamp": 1_000_000_000}, clock)
        # next packet arrives 50ms late (D = 30ms, > 2×10 = 20ms threshold):
        self.measure(sink, {"timestamp": 1_020_000_000}, clock, at=clock.now + 0.050)
        assert len(sink._delay_peaks) == 1
        _, peak_amp = sink._delay_peaks[0]
        assert abs(peak_amp - 30.0) < 0.1, f"expected ~30.0, got {peak_amp}"


class TestReorderedPackets(unittest.TestCase):
    """
    On lossy datagram transports packets can arrive out of order or duplicated.
    A reordered packet has a server timestamp older than the previous one:
    the measurement must ignore it WITHOUT stepping the high-water mark
    backwards (which would inflate the next D and falsely trigger peak hold).
    """

    def setUp(self):
        self.sink, self.clock = self.make_sink_and_clock()

    @staticmethod
    def make_sink_and_clock():
        sink = make_sink()
        clock = FakeClock()
        # establish a baseline: server t=1000 at clock.now:
        with patch("xpra.audio.sink.monotonic", clock):
            sink._measure_jitter({"timestamp": 1_000_000_000})
        return sink, clock

    def test_out_of_order_ignored(self):
        """A packet with an older server timestamp must not add a jitter sample."""
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 980_000_000})
        assert self.sink._delay_histogram.count == 0, "reordered packet must not feed the histogram"
        assert self.sink._last_audio_server_time == 1000, "high-water mark stepped backwards"
        assert self.sink._delay_peaks == deque(maxlen=8), "reordered packet must not record a peak"

    def test_out_of_order_arrival_reference_kept(self):
        """Ignoring a reordered packet must also keep the arrival reference."""
        arrival = self.sink._last_audio_arrival
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 980_000_000})
        assert self.sink._last_audio_arrival == arrival

    def test_duplicate_ignored(self):
        """A duplicate (same server timestamp) must not add a jitter sample."""
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 1_000_000_000})
        assert self.sink._delay_histogram.count == 0
        assert self.sink._last_audio_server_time == 1000

    def test_stream_continues_after_reorder(self):
        """After a reorder, the next in-order packet resumes measurement."""
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 980_000_000})
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 1_020_000_000})
        assert self.sink._delay_histogram.count == 1
        assert self.sink._last_audio_server_time == 1020

    def test_no_false_peak_hold_after_reorder(self):
        """A reorder must not trigger peak hold on the following packets."""
        self.sink._cached_p97 = 5.0
        # steady packets (D=0) at 20ms intervals:
        for i in range(1, 6):
            self.clock.advance(0.020)
            with patch("xpra.audio.sink.monotonic", self.clock):
                self.sink._measure_jitter({"timestamp": (1000 + i * 20) * 1_000_000})
        # a reordered packet (older timestamp) arrives:
        self.clock.advance(0.020)
        with patch("xpra.audio.sink.monotonic", self.clock):
            self.sink._measure_jitter({"timestamp": 1_000_000_000})
        # followed by in-order packets:
        for i in range(6, 10):
            self.clock.advance(0.020)
            with patch("xpra.audio.sink.monotonic", self.clock):
                self.sink._measure_jitter({"timestamp": (1000 + i * 20) * 1_000_000})
        assert self.sink._delay_peaks == deque(maxlen=8), f"false peak: {self.sink._delay_peaks}"
        # server reference never moved backwards:
        assert self.sink._last_audio_server_time == 1180


class TestControllerGating(unittest.TestCase):
    """ Only one writer may own the queue's size properties per mode """

    @staticmethod
    def seeded_histogram(sink, delay_ms=200.0):
        for _ in range(50):
            sink._delay_histogram.add(delay_ms)

    def make_queue_sink(self):
        sink = make_sink()
        sink.queue = FakeQueueElement()
        sink.tempo_element = None
        return sink

    def test_max_level_defers_to_controller(self):
        """ while a controller is active, legacy set_max_level must not touch max-size-time """
        for target_attr, value in (("av_sync_target", 50), ("_jitter_target", 40)):
            sink = self.make_queue_sink()
            setattr(sink, target_attr, value)
            sink.set_max_level()
            assert not sink.queue.set_calls, \
                f"set_max_level wrote {sink.queue.set_calls} while {target_attr}={value}"

    def test_min_level_refill_retained_without_tempo(self):
        """ without a tempo backend the legacy underrun refill must still run """
        sink = self.make_queue_sink()
        sink.av_sync_target = 50
        sink.refill = True
        sink.last_min_update = monotonic() - 10
        now = monotonic()
        sink.levels = deque((now - 5.0, v) for v in range(20))
        sink.set_min_level()
        # lrange=19 → mrange=max(119, UNDERRUN_MIN_LEVEL), mtt=min(max-50, mrange) > 0:
        assert sink.queue.min_ms() > 0, \
            f"legacy refill lost: min-threshold-time={sink.queue.min_ms()}"

    def test_min_level_gated_with_tempo(self):
        """ with a tempo element, the controller owns buffering: min-threshold stays 0 """
        sink = self.make_queue_sink()
        sink.tempo_element = object()  # any non-None element
        sink.av_sync_target = 50
        sink.refill = True
        sink.last_min_update = monotonic() - 10
        now = monotonic()
        sink.levels = deque((now - 5.0, v) for v in range(20))
        sink.set_min_level()
        assert sink.queue.min_ms() == 0
        assert not sink.queue.set_calls

    def test_low_video_target_without_tempo_does_not_crash(self):
        """ a small LAN video target (15ms → max-size-time 45ms) must not
        drive max-size-time below what legacy refill needs (mst >= mtt+50):
        a negative min-threshold-time raises TypeError from GstQueue and
        aborted every subsequent add_data """
        sink = self.make_queue_sink()
        sink.refill = True
        sink.levels = deque((monotonic() - 5.0, v) for v in range(20))
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0), \
                patch("xpra.audio.sink.GLib.source_remove"):
            sink.set_av_sync_target(15)
        # refill floor: UNDERRUN_MIN_LEVEL(150) + the 50ms min/max gap —
        # the controller must not shrink max-size-time below it:
        assert sink.queue.max_ms() >= 200, f"max={sink.queue.max_ms()}"
        sink.last_min_update = monotonic() - 10
        sink.set_min_level()  # must not raise
        assert sink.queue.min_ms() > 0, "refill must still be able to set a threshold"
        assert sink.queue.min_ms() < sink.queue.max_ms(), "min/max gap must stay positive"

    def test_tick_shrink_respects_refill_min_threshold(self):
        """ while refill is active the tick must not shrink max-size-time
        below the live min-threshold-time (+50ms margin) — a max at or
        below the min stalls the queue """
        sink = self.make_queue_sink()
        sink.refill = True
        sink.queue_state = "running"
        sink.av_sync_target = 15
        sink.queue.props["min-threshold-time"] = 150 * sink.queue.MS_TO_NS
        sink.queue.props["max-size-time"] = 220 * sink.queue.MS_TO_NS
        with patch("xpra.audio.sink.monotonic", FakeClock()):
            sink._av_sync_tick()
        # a plain 30ms shrink step would land at 190, below min(150)+50:
        assert sink.queue.max_ms() >= 200, \
            f"shrunk below the refill floor: {sink.queue.max_ms()}"

    def test_max_converges_to_jitter_headroom_without_tempo(self):
        """ once refill has completed, the controller may shrink to the
        jitter target + headroom (20+30=50ms here) — convergence stops
        inside the dead band above the target, never below it """
        sink = self.make_queue_sink()
        sink.refill = False
        sink.queue_state = "running"
        for _ in range(50):
            sink._delay_histogram.add(5.0)
        sink.queue.props["max-size-time"] = 220 * sink.queue.MS_TO_NS
        with patch("xpra.audio.sink.monotonic", FakeClock()):
            for _ in range(12):
                sink._av_sync_tick()
        from xpra.audio.sink import AV_SYNC_DEAD_BAND_MS, AV_SYNC_HEADROOM_MS
        steady = sink.queue.max_ms()
        assert 50 <= steady <= 50 + AV_SYNC_DEAD_BAND_MS, \
            f"expected convergence to ~50ms (dead band {AV_SYNC_DEAD_BAND_MS}), got {steady}"
        assert steady >= AV_SYNC_HEADROOM_MS

    def test_first_target_does_not_zero_min_threshold_without_tempo(self):
        """ zeroing min-threshold-time is a tempo-mode move (PreemptiveExpand
        needs a drainable queue) — a first video target must not wipe the
        legacy refill threshold when no tempo element exists """
        sink = self.make_queue_sink()
        sink.refill = True
        sink.queue.props["min-threshold-time"] = 150 * sink.queue.MS_TO_NS
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0), \
                patch("xpra.audio.sink.GLib.source_remove"):
            sink.set_av_sync_target(100)
        assert sink.queue.min_ms() == 150, "first video target wiped the refill threshold"
        assert sink.queue.max_ms() >= 200

    def test_floor_follows_live_threshold_without_refill_flag(self):
        """ a threshold installed on the queue keeps the shrink floor
        engaged even if the refill flag has not been cleared yet (the two
        are cleared at different moments) """
        sink = self.make_queue_sink()
        sink.refill = False
        sink.queue_state = "running"
        sink.av_sync_target = 15
        sink.queue.props["min-threshold-time"] = 150 * sink.queue.MS_TO_NS
        sink.queue.props["max-size-time"] = 220 * sink.queue.MS_TO_NS
        with patch("xpra.audio.sink.monotonic", FakeClock()):
            sink._av_sync_tick()
        assert sink.queue.max_ms() >= 200, \
            f"shrunk below the live threshold: {sink.queue.max_ms()}"

    def test_refill_completion_clears_threshold(self):
        """ once the level catches up with the threshold, refill must end
        AND the threshold must return to 0 — a threshold left installed
        adds its latency permanently and holds stale audio back """
        sink = self.make_queue_sink()
        sink.refill = True
        sink.queue_state = "running"
        sink.src = object()
        sink.can_push_buffer = lambda: True
        sink.do_add_data = lambda data, metadata: True
        sink.rec_queue_level = lambda data: None
        sink.emit_info = lambda: None
        sink.queue.props["min-threshold-time"] = 150 * sink.queue.MS_TO_NS
        sink.queue.props["current-level-time"] = 150 * sink.queue.MS_TO_NS
        # set_min_level / set_max_update are rate-limited to once a second
        # and their last-update stamps are fresh from construction, so this
        # exercises only the refill-exit branch:
        sink.add_data(b"\0" * 4, {})
        assert sink.refill is False, "refill never exited (clt > qmin is unreachable at the threshold)"
        assert sink.queue.min_ms() == 0, \
            f"threshold left installed after refill: {sink.queue.min_ms()}ms"


class TestSetAvSyncTarget(unittest.TestCase):

    @staticmethod
    def make_queue_sink():
        sink = make_sink()
        sink.queue = FakeQueueElement()
        return sink

    def test_jump_uses_combined_target(self):
        """ the immediate queue jump must use max(video target, jitter target) """
        from xpra.audio.gstreamer_util import MS_TO_NS
        sink = self.make_queue_sink()
        for _ in range(50):
            sink._delay_histogram.add(200.0)
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0), \
                patch("xpra.audio.sink.GLib.source_remove"):
            sink.set_av_sync_target(50)
        # jitter target = int(p97 of 200ms samples) = 202 (bucket centroid 202.5),
        # video target 50 → combined 202 + 30ms headroom (NOT 50+30=80):
        assert sink.queue.max_ms() == 232, f"expected 232ms, got {sink.queue.max_ms()}"
        assert sink.queue.props["max-size-time"] == 232 * MS_TO_NS

    def test_pending_jitter_timer_not_cancelled(self):
        """ a zero video target must not cancel the pending jitter controller """
        sink = self.make_queue_sink()
        for _ in range(JITTER_MIN_SAMPLES + 1):
            sink._delay_histogram.add(30.0)
        sink.av_sync_timer = 987654
        with patch("xpra.audio.sink.GLib.source_remove") as remove:
            sink.set_av_sync_target(0)
        assert sink.av_sync_timer == 987654, "jitter controller timer was cancelled"
        assert remove.call_args_list == [], f"source_remove called: {remove.call_args_list}"

    def test_timer_cancelled_without_jitter_data(self):
        sink = self.make_queue_sink()
        sink.av_sync_timer = 987654
        with patch("xpra.audio.sink.GLib.source_remove") as remove:
            sink.set_av_sync_target(0)
        assert sink.av_sync_timer == 0
        remove.assert_called_once_with(987654)

    def test_first_target_deferred_when_takeover_contended(self):
        """ a first target with a tempo element must complete the same
        takeover add_data requires: no timer, no queue writes while the
        level lock is contended (a stuck threshold + gated set_min_level
        would freeze the legacy buffering state) """
        sink = self.make_queue_sink()
        sink.tempo_element = object()
        sink.refill = True
        sink.queue.props["min-threshold-time"] = 100 * sink.queue.MS_TO_NS
        for _ in range(JITTER_MIN_SAMPLES + 1):
            sink._delay_histogram.add(30.0)
        with sink.level_lock:  # simulate the streaming thread holding the lock
            with patch("xpra.audio.sink.GLib.timeout_add") as timeout_add, \
                    patch("xpra.audio.sink.GLib.source_remove"):
                sink.set_av_sync_target(50)
                assert timeout_add.call_count == 0, "timer installed during contention"
        assert sink.queue.min_ms() == 100, "threshold cleared without the lock"
        assert sink.refill is True
        # the deferred update must leave the target unset: assigning it
        # would gate set_min_level/set_max_level with no timer running:
        assert sink.av_sync_target == 0, "target assigned despite the deferral"
        # and the retry must still take the first-target jump path:
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0) as timeout_add, \
                patch("xpra.audio.sink.GLib.source_remove"):
            sink.set_av_sync_target(50)
        assert sink.av_sync_target == 50
        # jitter target from 30ms samples is 32 < 50 → jump = 50 + 30 headroom:
        assert sink.queue.max_ms() == 80, f"first-target jump lost: {sink.queue.max_ms()}"
        # once the lock is free, add_data completes the takeover:
        sink.src = object()
        sink.can_push_buffer = lambda: True
        sink.do_add_data = lambda data, metadata: True
        sink.rec_queue_level = lambda data: None
        sink.emit_info = lambda: None
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0) as timeout_add:
            sink.add_data(b"\0" * 4, {})
            assert timeout_add.call_count == 1, "takeover never completed"
        assert sink.queue.min_ms() == 0
        assert sink.refill is False


class TestJitterControllerTakeover(unittest.TestCase):
    """ starting the controller must not leave legacy refill state behind,
    and must not start at all until that state has been cleared """

    @staticmethod
    def make_takeover_sink():
        sink = make_sink()
        sink.queue = FakeQueueElement()
        sink.tempo_element = object()
        sink.queue_state = "running"
        sink.refill = True
        sink.queue.props["min-threshold-time"] = 100 * sink.queue.MS_TO_NS
        for _ in range(JITTER_MIN_SAMPLES + 1):
            sink._delay_histogram.add(30.0)
        return sink

    def test_takeover_clears_refill_state(self):
        sink = self.make_takeover_sink()
        assert sink._ready_for_jitter_controller() is True
        assert sink.queue.min_ms() == 0, "refill threshold survived the takeover"
        assert sink.refill is False, "stale refill flag survived the takeover"

    def test_takeover_deferred_while_level_lock_busy(self):
        sink = self.make_takeover_sink()
        with sink.level_lock:  # simulate the streaming thread holding the lock
            assert sink._ready_for_jitter_controller() is False
        assert sink.queue.min_ms() == 100, "threshold cleared without the lock"
        assert sink.refill is True
        # once the lock is free the takeover completes:
        assert sink._ready_for_jitter_controller() is True
        assert sink.queue.min_ms() == 0
        assert sink.refill is False

    def test_add_data_defers_timer_until_takeover_succeeds(self):
        """ installing the controller timer before the min-threshold clear
        succeeded would leave the threshold stuck: the first tick makes the
        jitter target positive, which gates set_min_level forever """
        sink = self.make_takeover_sink()
        sink.src = object()
        sink.can_push_buffer = lambda: True
        sink.do_add_data = lambda data, metadata: True
        sink.rec_queue_level = lambda data: None
        sink.emit_info = lambda: None
        with patch("xpra.audio.sink.GLib.timeout_add") as timeout_add:
            with sink.level_lock:
                sink.add_data(b"\0" * 4, {})
                assert timeout_add.call_count == 0, \
                    "timer installed before the min-threshold clear succeeded"
            sink.add_data(b"\0" * 4, {})
            assert timeout_add.call_count == 1, "takeover never completed"


class TestComputeJitterTarget(unittest.TestCase):
    """ Drive the real AudioSink._compute_jitter_target """

    @staticmethod
    def compute(sink, histogram, peaks):
        sink._delay_histogram = histogram
        sink._delay_peaks = peaks
        return sink._compute_jitter_target()

    def test_insufficient_samples(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(JITTER_MIN_SAMPLES - 1):
            h.add(50.0)
        assert self.compute(sink, h, deque()) == 0

    def test_low_jitter_target(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(50):
            h.add(5.0)
        # p97 of 5ms samples → ~7.5ms, but minimum target is 20:
        assert self.compute(sink, h, deque()) == 20

    def test_moderate_jitter_target(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(50):
            h.add(80.0)
        target = self.compute(sink, h, deque())
        assert 75 <= target <= 85, f"expected ~80, got {target}"

    def test_peak_raises_target(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(50):
            h.add(30.0)
        peaks = deque(maxlen=8)
        peaks.append((monotonic(), 200.0))
        assert self.compute(sink, h, peaks) >= 200

    def test_expired_peak_ignored(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(50):
            h.add(30.0)
        peaks = deque(maxlen=8)
        peaks.append((monotonic() - PEAK_HOLD_SECONDS - 1, 200.0))
        assert self.compute(sink, h, peaks) < 100

    def test_cap_at_max(self):
        sink = make_sink()
        h = DelayHistogram()
        for _ in range(50):
            h.add(999.0)
        assert self.compute(sink, h, deque()) <= MAX_JITTER_BUFFER


class TestConcurrentReads(unittest.TestCase):
    """ the histogram and peak deque are written from the streaming thread
    and read from the GLib thread: a torn or interrupted read must not
    raise (killing the av-sync timer for the whole session) or spike """

    def test_compute_jitter_target_survives_concurrent_appends(self):
        import sys
        import threading
        sink = make_sink()
        for _ in range(JITTER_MIN_SAMPLES + 1):
            sink._delay_histogram.add(5.0)
        errors: list[Exception] = []
        results: list[int] = []
        done = threading.Event()
        # barrier so the reader is inside its loop before the first append,
        # and a tiny switch interval so preemption actually lands inside the
        # iteration window:
        start = threading.Barrier(2)
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            def appender():
                try:
                    start.wait()
                    now = monotonic()
                    for i in range(200000):
                        sink._delay_peaks.append((now + (i % 1000) / 1000.0, 30.0))
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
                finally:
                    done.set()

            def reader():
                try:
                    start.wait()
                    while not done.is_set():
                        results.append(sink._compute_jitter_target())
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=appender), threading.Thread(target=reader)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            sys.setswitchinterval(old_interval)
        assert not errors, f"concurrent append/iterate raised: {errors}"
        assert results, "reader never ran"
        assert all(r <= MAX_JITTER_BUFFER for r in results)

    def test_percentile_survives_concurrent_adds(self):
        """ a concurrent add() first decays every bucket: a read that spans
        adds must not return a spurious MAX_JITTER_BUFFER — with mass spread
        across buckets, the decay can shrink the live sum below the
        snapshot-based threshold, and the loop then falls off the end """
        import sys
        import threading
        h = DelayHistogram()
        errors: list[Exception] = []
        torn: list[float] = []
        done = threading.Event()
        # only true bucket centroids are legal results; MAX_JITTER_BUFFER
        # (500) is the fall-off-the-end tear value:
        valid = {(i + 0.5) * JITTER_BUCKET_MS for i in range(JITTER_NUM_BUCKETS)}
        # CPython's 5ms switch interval almost never lands inside the tiny
        # read/add windows — force frequent switches to make the race
        # observable:
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            start = threading.Barrier(2)

            def adder():
                try:
                    start.wait()
                    for i in range(50000):
                        # spread the mass: p97 sits in a high bucket, so the
                        # vulnerable window (sum → crossing bucket) is wide
                        h.add(400.0 if i % 20 == 0 else 5.0)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
                finally:
                    done.set()

            def reader():
                try:
                    start.wait()
                    while not done.is_set():
                        p = h.percentile(0.97)
                        # 0.0 is the legitimate empty-histogram result;
                        # anything else must be a true bucket centroid
                        if p != 0.0 and p not in valid:
                            torn.append(p)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=adder), threading.Thread(target=reader)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            sys.setswitchinterval(old_interval)
        assert not errors, f"concurrent add/read raised: {errors}"
        assert not torn, f"torn percentile reads: {torn[:5]}"


class TestRealGstQueueDifferential(unittest.TestCase):
    """ the fake queue must match the real GstQueue: run the critical
    scenarios against the real element when GStreamer is available """

    @classmethod
    def setUpClass(cls):
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
            Gst.init([])
            cls.Gst = Gst
            cls.queue = Gst.ElementFactory.make("queue")
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest(f"GStreamer not usable: {e}")
        if cls.queue is None:
            raise unittest.SkipTest("no queue element available")

    def test_negative_threshold_raises_typeerror(self):
        try:
            self.queue.set_property("min-threshold-time", -5)
        except TypeError:
            pass
        else:
            self.fail("real GstQueue accepted a negative guint64")

    def test_low_target_scenario_on_real_queue(self):
        """ the round-2 CRITICAL scenario on the real element: a small
        video target with refill active must not raise and must leave a
        workable min/max pair """
        sink = make_sink()
        sink.queue = self.queue
        sink.tempo_element = None
        sink.refill = True
        sink.levels = deque((monotonic() - 5.0, v) for v in range(20))
        with patch("xpra.audio.sink.GLib.timeout_add", return_value=0), \
                patch("xpra.audio.sink.GLib.source_remove"):
            sink.set_av_sync_target(15)
        sink.last_min_update = monotonic() - 10
        sink.set_min_level()
        mst = self.queue.get_property("max-size-time") // 1_000_000
        mtt = self.queue.get_property("min-threshold-time") // 1_000_000
        assert mst >= 200, f"max-size-time={mst} below the refill floor"
        assert mtt > 0, "refill could not install a threshold"
        assert mtt < mst, f"min {mtt} >= max {mst}: queue would stall"


def main():
    unittest.main()


if __name__ == '__main__':
    main()

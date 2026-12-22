"""Tests for exact rational time (Fraction time-base representation)."""

from __future__ import annotations

from fractions import Fraction

import pytest

from nexus_ai_agent.creative.composition import (
    RATE_23_976,
    RATE_29_97,
    RATE_30,
    RATE_59_94,
    RATE_48000,
    RATE_96000,
    RateMismatchError,
    RationalTime,
    RationalTimeError,
    TimeRange,
    common_time_base,
    frames_per_second,
)

FPS24_BASE = Fraction(1, 24)
FPS25_BASE = Fraction(1, 25)
NTSC_BASE = Fraction(1001, 24000)


def test_ntsc_time_base_is_exact() -> None:
    t = RationalTime.at_fps(100_000, RATE_23_976)
    # 100000 frames at 24000/1001 fps = 100000*1001/24000 s exactly
    assert t.seconds == Fraction(100_000 * 1001, 24000)
    assert t.seconds != Fraction(100_000, 24)


def test_no_drift_over_100000_frames_29_97() -> None:
    t = RationalTime.at_fps(100_000, RATE_29_97)
    assert t.seconds == Fraction(100_000 * 1001, 30000)


def test_frames_per_second_round_trip() -> None:
    assert frames_per_second(Fraction(1, 24)) == Fraction(24, 1)
    assert frames_per_second(NTSC_BASE) == RATE_23_976


def test_exact_conversion_23_976_to_60() -> None:
    # 24000 frames at 23.976 fps == 1001 s exactly; at 60 fps that is 60060 frames
    t = RationalTime(24000, NTSC_BASE)
    assert t.seconds == 1001
    assert t.rescale(Fraction(1, 60)).value == 60060


def test_mixed_rate_addition_is_exact() -> None:
    a = RationalTime(24, FPS24_BASE)  # 1 s
    b = RationalTime(25, FPS25_BASE)  # 1 s
    s = a + b
    assert s.seconds == 2
    assert s.time_base == common_time_base(FPS24_BASE, FPS25_BASE)


def test_subtraction() -> None:
    a = RationalTime(90, Fraction(1, 30))
    b = RationalTime(30, Fraction(1, 30))
    assert (a - b).value == 60


def test_rescale_refuses_fractional_tick() -> None:
    with pytest.raises(RateMismatchError):
        RationalTime(1, FPS25_BASE).rescale(FPS24_BASE)


def test_from_seconds_requires_exact_landing() -> None:
    # 1001 s is exactly 24000 ticks at the 23.976 time base
    assert RationalTime.from_seconds(Fraction(1001), NTSC_BASE).value == 24000
    # 1 s does not land on a whole 23.976 frame
    with pytest.raises(RateMismatchError):
        RationalTime.from_seconds(Fraction(1), NTSC_BASE)


def test_invalid_inputs() -> None:
    with pytest.raises(RationalTimeError):
        RationalTime(1, Fraction(0))
    with pytest.raises(RationalTimeError):
        RationalTime(1.5, FPS24_BASE)  # type: ignore[arg-type]
    with pytest.raises(RationalTimeError):
        RationalTime.at_fps(1, Fraction(-1))


def test_comparisons() -> None:
    assert RationalTime(1, FPS24_BASE) < RationalTime(2, FPS24_BASE)
    assert RationalTime(24, FPS24_BASE) <= RationalTime(1, Fraction(1, 1))
    assert RationalTime(30, FPS24_BASE) > RationalTime(1, Fraction(1, 1))
    assert RationalTime(48, FPS24_BASE) >= RationalTime(2, Fraction(1, 1))


def test_common_time_base_and_errors() -> None:
    assert common_time_base(FPS24_BASE, FPS25_BASE) == Fraction(1, 600)
    with pytest.raises(RationalTimeError):
        common_time_base(Fraction(0), FPS24_BASE)


def test_rate_property() -> None:
    assert RationalTime(1, FPS24_BASE).rate == Fraction(24, 1)


def test_time_range_overlap_and_end() -> None:
    r1 = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(24, FPS24_BASE))
    r2 = TimeRange(RationalTime(12, FPS24_BASE), RationalTime(24, FPS24_BASE))
    ov = r1.overlap(r2)
    assert ov is not None
    assert ov.duration.seconds == Fraction(1, 2)
    assert r1.end == RationalTime(24, FPS24_BASE)


def test_time_range_disjoint() -> None:
    r1 = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(12, FPS24_BASE))
    r2 = TimeRange(RationalTime(24, FPS24_BASE), RationalTime(12, FPS24_BASE))
    assert r1.overlap(r2) is None


def test_time_range_union_touching_and_gap() -> None:
    r1 = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(12, FPS24_BASE))
    r2 = TimeRange(RationalTime(12, FPS24_BASE), RationalTime(12, FPS24_BASE))
    assert r1.union(r2).duration.seconds == 1
    r3 = TimeRange(RationalTime(48, FPS24_BASE), RationalTime(12, FPS24_BASE))
    with pytest.raises(RationalTimeError):
        r1.union(r3)


def test_time_range_contains_and_clamp() -> None:
    bounds = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(24, FPS24_BASE))
    inner = TimeRange(RationalTime(6, FPS24_BASE), RationalTime(6, FPS24_BASE))
    assert bounds.contains(RationalTime(12, FPS24_BASE))
    assert bounds.contains(RationalTime(24, FPS24_BASE)) is False
    assert inner.clamp(bounds) == inner
    outside = TimeRange(RationalTime(48, FPS24_BASE), RationalTime(6, FPS24_BASE))
    assert outside.clamp(bounds) is None


def test_time_range_negative_duration_refused() -> None:
    with pytest.raises(RationalTimeError):
        TimeRange(RationalTime(10, FPS24_BASE), RationalTime(-1, FPS24_BASE))


def test_split_on_frame() -> None:
    r = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(4, FPS24_BASE))
    ticks = r.split_on_frame(1)
    assert len(ticks) == 4
    with pytest.raises(RationalTimeError):
        r.split_on_frame(0)


def test_canonical_rate_constants() -> None:
    assert RATE_59_94 == Fraction(60000, 1001)
    assert RATE_48000 == 48000
    assert RATE_96000 == 96000
    assert RATE_30 == 30


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_mixed_grid_touching_is_exact_and_symmetric(reverse: bool) -> None:
    a = TimeRange(
        RationalTime(0, Fraction(1, 24)),
        RationalTime(1, Fraction(1, 24)),
    )
    b = TimeRange(
        RationalTime(2000, Fraction(1, 48000)),
        RationalTime(1, Fraction(1, 48000)),
    )
    assert a.end.seconds == b.start.seconds == Fraction(1, 24)
    assert a.end != b.start

    first, second = (b, a) if reverse else (a, b)
    result = first.union(second)
    assert (result.start.seconds, result.end.seconds, result.duration.seconds) == (
        Fraction(0),
        Fraction(2001, 48000),
        Fraction(667, 16000),
    )
    assert result.duration.time_base == Fraction(1, 48000)


def test_time_range_union_is_physically_symmetric_and_keeps_left_representation() -> None:
    frame = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    sample = TimeRange(
        RationalTime(0, Fraction(1, 48000)),
        RationalTime(2000, Fraction(1, 48000)),
    )
    assert (frame.start.seconds, frame.end.seconds) == (
        sample.start.seconds,
        sample.end.seconds,
    )
    assert frame.start != sample.start

    frame_then_sample = frame.union(sample)
    sample_then_frame = sample.union(frame)
    assert (frame_then_sample.start.seconds, frame_then_sample.end.seconds) == (
        sample_then_frame.start.seconds,
        sample_then_frame.end.seconds,
    )
    # Representation is not canonicalized: on a physical tie the left operand wins.
    assert frame_then_sample.start == frame.start
    assert frame_then_sample.end == frame.end
    assert sample_then_frame.start == sample.start
    assert sample_then_frame.end == sample.end
    assert frame_then_sample != sample_then_frame


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_mixed_grid_positive_audio_sample_gap_is_refused(
    reverse: bool,
) -> None:
    a = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    b = TimeRange(
        RationalTime(2001, Fraction(1, 48000)),
        RationalTime(1, Fraction(1, 48000)),
    )
    assert b.start.seconds - a.end.seconds == Fraction(1, 48000)
    first, second = (b, a) if reverse else (a, b)
    with pytest.raises(RationalTimeError):
        first.union(second)


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_same_grid_one_tick_gap_is_refused(reverse: bool) -> None:
    a = TimeRange(RationalTime(0, FPS24_BASE), RationalTime(12, FPS24_BASE))
    b = TimeRange(RationalTime(13, FPS24_BASE), RationalTime(1, FPS24_BASE))
    first, second = (b, a) if reverse else (a, b)
    with pytest.raises(RationalTimeError):
        first.union(second)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("empty_tick", "should_union"),
    [(0, True), (2000, True), (1000, False), (-1, False), (2001, False)],
)
def test_time_range_union_positioned_empty_policy(
    reverse: bool, empty_tick: int, should_union: bool
) -> None:
    a = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    empty = TimeRange(
        RationalTime(empty_tick, Fraction(1, 48000)),
        RationalTime(0, Fraction(1, 48000)),
    )
    first, second = (empty, a) if reverse else (a, empty)
    if should_union:
        result = first.union(second)
        assert (result.start.seconds, result.end.seconds, result.duration.seconds) == (
            Fraction(0),
            Fraction(1, 24),
            Fraction(1, 24),
        )
    else:
        with pytest.raises(RationalTimeError):
            first.union(second)


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_colocated_empty_ranges_on_different_grids(reverse: bool) -> None:
    a = TimeRange(RationalTime(1, Fraction(1, 24)), RationalTime(0, Fraction(1, 24)))
    b = TimeRange(
        RationalTime(2000, Fraction(1, 48000)),
        RationalTime(0, Fraction(1, 48000)),
    )
    first, second = (b, a) if reverse else (a, b)
    result = first.union(second)
    assert result.start.seconds == result.end.seconds == Fraction(1, 24)
    assert result.duration.seconds == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_distinct_empty_positions_remain_refused(reverse: bool) -> None:
    a = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(0, Fraction(1, 24)))
    b = TimeRange(
        RationalTime(1, Fraction(1, 48000)),
        RationalTime(0, Fraction(1, 48000)),
    )
    first, second = (b, a) if reverse else (a, b)
    with pytest.raises(RationalTimeError):
        first.union(second)


def test_time_range_union_mixed_grid_overlap_containment_and_identity() -> None:
    whole = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    identical = TimeRange(
        RationalTime(0, Fraction(1, 48000)),
        RationalTime(2000, Fraction(1, 48000)),
    )
    contained = TimeRange(
        RationalTime(1000, Fraction(1, 48000)),
        RationalTime(500, Fraction(1, 48000)),
    )
    partial = TimeRange(
        RationalTime(1000, Fraction(1, 48000)),
        RationalTime(2000, Fraction(1, 48000)),
    )

    for left, right, expected_end in (
        (whole, identical, Fraction(1, 24)),
        (whole, contained, Fraction(1, 24)),
        (whole, partial, Fraction(1, 16)),
    ):
        forward = left.union(right)
        backward = right.union(left)
        assert (forward.start.seconds, forward.end.seconds) == (Fraction(0), expected_end)
        assert (backward.start.seconds, backward.end.seconds) == (Fraction(0), expected_end)
        assert forward.duration.seconds == backward.duration.seconds


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_negative_and_zero_crossing_mixed_grid(reverse: bool) -> None:
    left = TimeRange(RationalTime(-1, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    right = TimeRange(RationalTime(0, Fraction(1, 48000)), RationalTime(1, Fraction(1, 48000)))
    first, second = (right, left) if reverse else (left, right)
    result = first.union(second)
    assert result.start.seconds == Fraction(-1, 24)
    assert result.end.seconds == Fraction(1, 48000)
    assert result.duration.seconds == Fraction(2001, 48000)


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_large_exact_mixed_grid_endpoints(reverse: bool) -> None:
    n = 2**53 + 123
    left = TimeRange(RationalTime(n, Fraction(1)), RationalTime(1, Fraction(1)))
    right = TimeRange(
        RationalTime((n + 1) * 48000, Fraction(1, 48000)),
        RationalTime(1, Fraction(1, 48000)),
    )
    first, second = (right, left) if reverse else (left, right)
    result = first.union(second)
    assert result.start.seconds == n
    assert result.end.seconds == Fraction(n + 1) + Fraction(1, 48000)
    assert result.duration.seconds == Fraction(48001, 48000)


def test_time_range_union_rejects_exact_gap_collapsed_by_float() -> None:
    n = 2**53
    left = TimeRange(RationalTime(n - 1, Fraction(1)), RationalTime(1, Fraction(1)))
    right = TimeRange(
        RationalTime(n * 48000 + 1, Fraction(1, 48000)),
        RationalTime(1, Fraction(1, 48000)),
    )
    assert right.start.seconds - left.end.seconds == Fraction(1, 48000)
    assert float(left.end.seconds) == float(right.start.seconds)
    with pytest.raises(RationalTimeError):
        left.union(right)


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_ntsc_frame_audio_sample_contacts(reverse: bool) -> None:
    cases = (
        (Fraction(1001, 24000), 1, 2002),
        (Fraction(1001, 30000), 5, 8008),
        (Fraction(1001, 60000), 5, 4004),
    )
    for frame_base, frames, samples in cases:
        video = TimeRange(RationalTime(0, frame_base), RationalTime(frames, frame_base))
        audio = TimeRange(
            RationalTime(samples, Fraction(1, 48000)),
            RationalTime(1, Fraction(1, 48000)),
        )
        assert video.end.seconds == audio.start.seconds
        first, second = (audio, video) if reverse else (video, audio)
        result = first.union(second)
        assert result.start.seconds == 0
        assert result.end.seconds == Fraction(samples + 1, 48000)
        assert result.duration.seconds == Fraction(samples + 1, 48000)


@pytest.mark.parametrize("reverse", [False, True])
def test_time_range_union_coprime_grid_denominators(reverse: bool) -> None:
    video = TimeRange(RationalTime(0, Fraction(1, 44101)), RationalTime(44101, Fraction(1, 44101)))
    audio = TimeRange(
        RationalTime(48000, Fraction(1, 48000)),
        RationalTime(1, Fraction(1, 48000)),
    )
    assert video.end.seconds == audio.start.seconds == 1
    first, second = (audio, video) if reverse else (video, audio)
    result = first.union(second)
    assert result.start.seconds == 0
    assert result.end.seconds == Fraction(48001, 48000)
    assert result.duration.seconds == Fraction(48001, 48000)


def test_time_range_union_preserves_structural_equality_hash_and_keys() -> None:
    frame_time = RationalTime(1, Fraction(1, 24))
    sample_time = RationalTime(2000, Fraction(1, 48000))
    assert frame_time.seconds == sample_time.seconds
    assert frame_time != sample_time
    assert len({frame_time, sample_time}) == 2
    keyed = {frame_time: "frame", sample_time: "sample"}
    assert len(keyed) == 2
    assert keyed[frame_time] == "frame"
    assert keyed[sample_time] == "sample"

    a = TimeRange(RationalTime(0, Fraction(1, 24)), RationalTime(1, Fraction(1, 24)))
    result = a.union(a)
    assert (result.start.seconds, result.end.seconds, result.duration.seconds) == (
        a.start.seconds,
        a.end.seconds,
        a.duration.seconds,
    )

from src.clip_assembly import (
    AssemblyPreferences,
    assemble_smooth_clips,
    candidate_windows,
    find_more_clips,
    select_windows,
)
from src.models import FrameScore


def frame(
    timestamp,
    smoothness,
    sharpness=8.0,
    exposure=8.0,
    contrast=8.0,
    scene_id=1,
    turn_rate=0.0,
):
    return FrameScore(
        timestamp=timestamp,
        frame_path=f"/tmp/frame_{timestamp}.jpg",
        motion_stability=smoothness,
        smoothness_score=smoothness,
        sharpness_score=sharpness,
        exposure_score=exposure,
        contrast_score=contrast,
        visual_interest_score=0.0,
        overall_score=smoothness,
        blur_score=sharpness,
        brightness=exposure / 10,
        contrast=contrast / 10,
        scene_id=scene_id,
        is_keyframe=True,
        turn_rate_deg_per_sec=turn_rate,
    )


def test_assemble_smooth_clips_finds_ranked_segments_with_reason():
    frames = [
        frame(0, 5),
        frame(1, 8.2),
        frame(2, 8.5),
        frame(3, 8.4),
        frame(4, 8.1),
        frame(5, 4),
        frame(6, 9.1, scene_id=2),
        frame(7, 9.0, scene_id=2),
        frame(8, 9.2, scene_id=2),
        frame(9, 9.0, scene_id=2),
    ]

    result = assemble_smooth_clips(
        file_id="file-1",
        file_name="DJI_0001.MP4",
        frames=frames,
        preferences=AssemblyPreferences(
            min_clip_duration_sec=3,
            max_clip_duration_sec=15,
            smoothness_threshold=7.0,
            target_duration_sec=20,
        ),
    )

    assert len(result.clips) == 2
    assert result.clips[0].start_sec == 6
    assert result.clips[0].end_sec == 9
    assert result.clips[0].overall_score > result.clips[1].overall_score
    assert result.clips[0].sharpness_score == 8.0
    assert result.clips[0].exposure_score == 8.0
    assert result.clips[0].contrast_score == 8.0
    assert "Stable" in result.clips[0].ai_reason
    assert result.sequence.clips == [clip.clip_id for clip in result.clips]


def test_assemble_smooth_clips_respects_duration_and_thresholds():
    frames = [frame(second, 8.0) for second in range(20)]

    result = assemble_smooth_clips(
        file_id="file-1",
        file_name="DJI_0001.MP4",
        frames=frames,
        preferences=AssemblyPreferences(
            min_clip_duration_sec=3,
            max_clip_duration_sec=5,
            smoothness_threshold=7.0,
            target_duration_sec=8,
            max_clips_per_scene=2,
        ),
    )

    assert [clip.duration_sec for clip in result.clips] == [5, 5]
    assert result.sequence.total_duration_sec == 10


def test_clip_ids_are_stable_for_the_same_source_range():
    frames = [frame(second, 8.0) for second in range(5)]

    first = assemble_smooth_clips("file-1", "DJI_0001.MP4", frames)
    second = assemble_smooth_clips("file-1", "DJI_0001.MP4", frames)

    assert first.clips[0].clip_id == second.clips[0].clip_id


def test_abrupt_turn_splits_candidates_but_slow_turn_is_allowed():
    frames = [
        frame(0, 9, turn_rate=2),
        frame(1, 9, turn_rate=4),
        frame(2, 9, turn_rate=30),
        frame(3, 9, turn_rate=4),
        frame(4, 9, turn_rate=2),
    ]

    result = assemble_smooth_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        AssemblyPreferences(min_clip_duration_sec=1, max_turn_rate_deg_per_sec=12),
    )

    assert [(clip.start_sec, clip.end_sec) for clip in result.clips] == [(0, 1), (3, 4)]


def test_candidates_never_straddle_scene_boundaries():
    frames = [
        frame(0, 9, scene_id=1),
        frame(1, 9, scene_id=1),
        frame(2, 9, scene_id=1),
        frame(3, 9, scene_id=2),
        frame(4, 9, scene_id=2),
        frame(5, 9, scene_id=2),
    ]

    result = assemble_smooth_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        AssemblyPreferences(min_clip_duration_sec=2, max_clip_duration_sec=10),
    )

    assert [(clip.start_sec, clip.end_sec, clip.scene_id) for clip in result.clips] == [
        (0, 2, 1),
        (3, 5, 2),
    ]


def test_assembly_picks_highest_scoring_window_in_scene():
    frames = [
        frame(0, 7.1),
        frame(1, 7.2),
        frame(2, 9.7),
        frame(3, 9.8),
        frame(4, 9.9),
        frame(5, 7.1),
    ]

    result = assemble_smooth_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        AssemblyPreferences(min_clip_duration_sec=2, max_clip_duration_sec=2),
    )

    assert (result.clips[0].start_sec, result.clips[0].end_sec) == (2, 4)


def test_scene_cap_bounds_windows_from_one_run():
    frames = [frame(second, 8 + (second % 3) / 10, scene_id=1) for second in range(20)]

    result = assemble_smooth_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        AssemblyPreferences(
            min_clip_duration_sec=2,
            max_clip_duration_sec=3,
            max_clips_per_scene=2,
            target_duration_sec=60,
        ),
    )

    assert len(result.clips) == 2


def test_candidate_pool_keeps_each_scene_and_counts_sample_interval_at_boundary():
    frames = [
        *[frame(second, 9.0, scene_id=1) for second in range(0, 19)],
        *[frame(second, 9.0, scene_id=2) for second in range(34, 38)],
        *[frame(second, 9.0, scene_id=3) for second in range(38, 41)],
        *[frame(second, 2.0, scene_id=3, turn_rate=20) for second in range(41, 49)],
    ]

    result = assemble_smooth_clips(
        "file-1",
        "IMG_0888.MOV",
        frames,
        AssemblyPreferences(
            min_clip_duration_sec=3,
            max_clip_duration_sec=10,
            max_clips_per_scene=4,
            max_candidates_per_video=12,
        ),
        scene_bounds={1: (0.0, 21.21), 2: (21.21, 37.21), 3: (37.21, 49.03)},
        source_duration_sec=49.03,
    )

    assert {clip.scene_id for clip in result.clips} == {1, 2, 3}
    scene_three = [clip for clip in result.clips if clip.scene_id == 3]
    assert any(clip.start_sec == 38 and clip.end_sec == 41 for clip in scene_three)
    assert all(clip.duration_sec >= 3 for clip in result.clips)
    assert len(result.clips) <= 12


def test_candidate_pool_keeps_one_honestly_scored_fallback_for_weak_scene():
    frames = [frame(second, 3.0, scene_id=4, turn_rate=18) for second in range(10, 16)]

    result = assemble_smooth_clips(
        "file-1",
        "weak.MOV",
        frames,
        AssemblyPreferences(
            min_clip_duration_sec=3,
            max_clip_duration_sec=10,
            max_clips_per_scene=4,
            max_candidates_per_video=12,
        ),
        scene_bounds={4: (10.0, 16.0)},
        source_duration_sec=16.0,
    )

    assert len(result.clips) == 1
    assert result.clips[0].scene_id == 4
    assert result.clips[0].smoothness_score == 3.0
    assert "fallback" in result.clips[0].tags


def test_windows_in_one_run_never_overlap():
    # A smooth 30 s run yields back-to-back windows, not the O(n^2) family of
    # overlapping ones.
    frames = [frame(second, 9.0, scene_id=0, turn_rate=1.0) for second in range(31)]

    result = assemble_smooth_clips(
        "file-1",
        "DJI.MP4",
        frames,
        AssemblyPreferences(min_clip_duration_sec=3.0, max_clip_duration_sec=10.0),
        source_duration_sec=30.0,
    )

    assert sorted((clip.start_sec, clip.end_sec) for clip in result.clips) == [
        (0, 10),
        (10, 20),
        (20, 30),
    ]


def test_candidate_pool_skips_scene_shorter_than_minimum_duration():
    result = assemble_smooth_clips(
        "file-1",
        "short.MOV",
        [frame(0, 9.0, scene_id=1), frame(1, 9.0, scene_id=1)],
        AssemblyPreferences(min_clip_duration_sec=3),
        scene_bounds={1: (0.0, 2.0)},
        source_duration_sec=2.0,
    )

    assert result.clips == []


def ranges(windows):
    return [(window.start_sec, window.end_sec) for window in windows]


def test_select_windows_returns_non_overlapping_windows_longest_first():
    windows = candidate_windows([frame(second, 9.0) for second in range(31)], 3, 10)

    assert ranges(select_windows(windows, limit=4)) == [(0, 10), (10, 20), (20, 30)]


def test_select_windows_skips_excluded_ranges():
    windows = candidate_windows([frame(second, 9.0) for second in range(31)], 3, 10)

    picked = select_windows(windows, limit=4, exclude=[(0.0, 12.0)])

    assert ranges(picked) == [(12, 22), (22, 30)]


def test_select_windows_prefers_longer_window_within_tolerance():
    frames = [frame(second, 9.0 if second in (10, 11, 12) else 8.0) for second in range(21)]

    picked = select_windows(candidate_windows(frames, 3, 10), limit=1)

    assert len(picked) == 1
    assert picked[0].end_sec - picked[0].start_sec == 10
    # The 3 s peak is the samples at 10, 11 and 12 s.
    assert picked[0].start_sec <= 10 and picked[0].end_sec >= 12


def test_select_windows_keeps_short_peak_when_longer_windows_fall_outside_tolerance():
    frames = [frame(second, 9.0 if second in (10, 11, 12) else 5.0) for second in range(21)]

    picked = select_windows(candidate_windows(frames, 3, 10), limit=1)

    assert len(picked) == 1
    assert picked[0].end_sec - picked[0].start_sec < 10
    # The 3 s peak is the samples at 10, 11 and 12 s.
    assert picked[0].start_sec <= 10 and picked[0].end_sec >= 12


def test_scene_cap_scales_with_scene_length():
    frames = [frame(second, 9.0) for second in range(151)]

    result = assemble_smooth_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        AssemblyPreferences(max_clip_duration_sec=10),
        scene_bounds={1: (0.0, 150.0)},
        source_duration_sec=150.0,
    )

    assert len(result.clips) == 12
    assert result.metadata["generation_stats"]["scenes_at_cap"] == 1
    spans = sorted((clip.start_sec, clip.end_sec) for clip in result.clips)
    assert all(earlier[1] <= later[0] for earlier, later in zip(spans, spans[1:]))


FIND_MORE_PREFERENCES = AssemblyPreferences(
    min_clip_duration_sec=3,
    max_clip_duration_sec=10,
    max_clips_per_scene=1,
)
FIND_MORE_BOUNDS = {0: (0.0, 61.0)}


def two_steady_runs():
    """61 s in one Scene: steady at 0-19 and 26-60, shaky at 20-25."""
    return [frame(second, 4.0 if 20 <= second <= 25 else 9.0, scene_id=0) for second in range(61)]


def library_ranges(frames):
    library = assemble_smooth_clips(
        "file-1", "DJI_0001.MP4", frames, FIND_MORE_PREFERENCES, scene_bounds=FIND_MORE_BOUNDS
    )
    return ranges(library.clips)


def find_more(frames, *, mode="more", exclude=()):
    return find_more_clips(
        "file-1",
        "DJI_0001.MP4",
        frames,
        FIND_MORE_PREFERENCES,
        mode=mode,
        exclude=exclude,
        scene_bounds=FIND_MORE_BOUNDS,
    )


def overlaps(first, second):
    return first[0] < second[1] and first[1] > second[0]


def assert_disjoint(spans):
    spans = sorted(spans)
    assert all(not overlaps(earlier, later) for earlier, later in zip(spans, spans[1:]))


def test_find_more_returns_up_to_three_ranges_outside_the_library():
    frames = two_steady_runs()
    existing = library_ranges(frames)
    assert existing == [(0, 10), (26, 36)]

    clips = find_more(frames, exclude=existing)

    assert ranges(clips) == [(36, 46), (46, 56), (10, 19)]
    assert all("fallback" not in clip.tags for clip in clips)
    assert not any(overlaps(found, old) for found in ranges(clips) for old in existing)
    assert_disjoint(ranges(clips))
    assert {(clip.file_id, clip.file_name) for clip in clips} == {("file-1", "DJI_0001.MP4")}
    assert [clip.clip_id for clip in find_more(frames, exclude=existing)] == [clip.clip_id for clip in clips]


def test_find_more_tops_up_with_honest_fallback_windows():
    clips = find_more(two_steady_runs(), exclude=[(0.0, 20.0), (25.0, 61.0)])

    assert ranges(clips) == [(20, 25)]
    assert "fallback" in clips[0].tags
    assert clips[0].smoothness_score == 4.0


def test_find_more_returns_nothing_when_footage_is_exhausted():
    assert find_more(two_steady_runs(), exclude=[(0.0, 61.0)]) == []


def test_find_longer_returns_windows_longer_than_max_and_overlaps_short_clips():
    frames = two_steady_runs()
    existing = library_ranges(frames)

    clips = find_more(frames, mode="longer", exclude=existing)

    assert set(ranges(clips)) == {(0, 19), (26, 46), (46, 60)}
    assert all(10 < clip.duration_sec <= 20 for clip in clips)
    assert any(overlaps(found, old) for found in ranges(clips) for old in existing)
    assert_disjoint(ranges(clips))
    # Earlier Longer results do block a window; the short library clips do not.
    assert find_more(frames, mode="longer", exclude=existing + ranges(clips)) == []


def test_find_longer_returns_nothing_without_long_steady_runs():
    frames = [frame(second, 4.0 if second % 8 == 0 else 9.0, scene_id=0) for second in range(61)]

    assert find_more(frames, mode="longer") == []

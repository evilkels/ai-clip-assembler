import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .assembly_profiles import (
    FORMATS,
    build_draft_timeline,
    recommend_assembly_profile,
    recommend_format,
)
from .clip_assembly import AssemblyPreferences, assemble_smooth_clips
from .clip_diversity import assign_look_groups
from .embeddings import EmbeddingProvider, default_embedding_provider, embed_candidate
from .frame_extraction import FFmpegError, FFmpegUnavailableError, extract_frames
from .harness_utils import sample_frames_for_clip
from .models import AssemblyResult, ClipSuggestion, FrameSample, FrameScore, TimelineSequence
from .motion_analysis import (
    FFmpegVidstabError,
    FFmpegVidstabUnavailableError,
    parse_trf,
    run_vidstabdetect,
)
from .ai_engines import get_engine
from .ai_engines.engine import AiEngine
from .ai_engines.messages import provider_name
from .ai_engines.types import AiFailure
from .ai_scoring import ScoringOutcome, enhance_clips
from .quality_scoring import score_samples_from_images
from .scene_detection import assign_scene_ids, detect_scenes

logger = logging.getLogger("uvicorn.error")


class AnalysisDependencyUnavailableError(RuntimeError):
    """A tool the early pipeline stages depend on (FFmpeg/vidstab) is unavailable."""


class AnalysisInputError(RuntimeError):
    """FFmpeg rejected the Source Video during the early pipeline stages."""


@dataclass
class AnalysisPipelineResult:
    per_file_results: list[dict]
    per_file_frames: dict
    per_video_metadata: list[dict]
    timings: list[dict]
    pipeline_total_sec: float
    notices: list[dict]


MOTION_ANALYSIS_NOTICE = {
    "code": "motion_analysis_unavailable",
    "level": "warning",
    "message": "Motion-stability analysis was skipped because ffmpeg lacks vidstabdetect.",
}


def _append_notice_once(notices: list[dict], notice: dict) -> None:
    if not any(item.get("code") == notice["code"] for item in notices):
        notices.append(dict(notice))


def _embed_candidates(
    embedding_provider: Optional[EmbeddingProvider],
    clips: list,
    frame_scores: list,
    *,
    file_name: str,
) -> dict:
    """Embed each Candidate Clip from its already-sampled frame JPEGs.

    Returns a cache entry per clip with its source time region and vector.
    Region metadata lets cached re-derives reuse an embedding when preference
    changes alter the generated clip id but preserve most of the footage span.
    Empty when there's no provider, or when embedding raises for any reason: a
    provider/session error must degrade to unique look groups, not fail analysis.
    """
    if embedding_provider is None:
        return {}
    embeddings: dict = {}
    try:
        for clip in clips:
            frame_paths = [
                frame.frame_path
                for frame in frame_scores
                if clip.start_sec <= frame.timestamp <= clip.end_sec
            ]
            vector = embed_candidate(embedding_provider, frame_paths)
            if vector is not None:
                embeddings[clip.clip_id] = {
                    "start_sec": clip.start_sec,
                    "end_sec": clip.end_sec,
                    "vector": vector,
                }
    except Exception as exc:
        logger.warning(
            "Embedding failed for %s, degrading to unique look groups: %s",
            file_name,
            exc,
        )
        return {}
    return embeddings


def selected_videos(project: dict, request: Any) -> list[dict]:
    """Source Videos to analyze: the requested subset, or all when unfiltered."""
    videos = project["videos"]
    if request.file_ids is None:
        return list(videos)
    wanted = set(request.file_ids)
    return [video for video in videos if video["file_id"] in wanted]


def run_analysis_pipeline(
    project: dict,
    request: Any,
    *,
    project_id: str,
    analysis_path: Path,
    samples_path: Path,
    preferences: AssemblyPreferences,
    sample_fps: float,
    cancellable_runner: Callable,
    check_cancelled: Callable[[], None],
    set_progress: Callable[..., None],
    run_vidstabdetect_fn: Callable = run_vidstabdetect,
    extract_frames_fn: Callable = extract_frames,
    detect_scenes_fn: Callable = detect_scenes,
    assign_scene_ids_fn: Callable = assign_scene_ids,
    score_samples_fn: Callable = None,
    assemble_clips_fn: Callable = assemble_smooth_clips,
    enhance_clips_fn: Callable = enhance_clips,
    parse_transforms_fn: Callable = parse_trf,
    motion_analysis_enabled: bool = True,
    motion_analysis_unavailable_reason: Optional[str] = None,
    embedding_provider_fn: Callable[[], Optional[EmbeddingProvider]] = default_embedding_provider,
    engine_fn: Callable[[], AiEngine] = get_engine,
) -> AnalysisPipelineResult:
    pipeline_started = time.monotonic()
    per_video_results = []
    per_file_results = []
    timings = []
    per_file_frames = {}
    notices = []
    score_samples = score_samples_fn or score_samples_rule_based
    try:
        embedding_provider = embedding_provider_fn()
    except Exception as exc:
        logger.warning("Embedding provider unavailable, degrading to unique look groups: %s", exc)
        embedding_provider = None
    videos_to_analyze = selected_videos(project, request)
    total_videos = len(videos_to_analyze)
    scoring_failure: Optional[AiFailure] = None
    for index, video in enumerate(videos_to_analyze, start=1):
        check_cancelled()
        video_started = time.monotonic()
        video_timing = {"file_name": video["file_name"]}
        set_progress(
            video_index=index,
            file_name=video["file_name"],
            clip_index=0,
            clip_total=0,
            message=f"Preparing video {index}/{total_videos}: {video['file_name']}",
        )
        # Only the FFmpeg-driven stages (motion, frames, scenes) map to typed
        # analysis errors; failures in later stages propagate untranslated.
        transforms_path = analysis_path / "motion" / f"{video['file_id']}.trf"

        def skip_motion_analysis(
            reason: object,
            transforms_path: Path = transforms_path,
            index: int = index,
            video: Any = video,
            video_timing: Any = video_timing,
        ) -> None:
            if transforms_path.exists():
                transforms_path.unlink()
            logger.warning(
                "Analyze %d/%d %s: skipping motion analysis: %s",
                index,
                total_videos,
                video["file_name"],
                reason,
            )
            _append_notice_once(notices, MOTION_ANALYSIS_NOTICE)
            set_progress(
                step="motion_analysis",
                message=(
                    f"Video {index}/{total_videos}: skipping motion-stability analysis "
                    "(ffmpeg lacks vidstabdetect)"
                ),
                notices=notices,
            )
            video_timing["motion_analysis_skipped"] = True

        try:
            logger.info(
                "Analyze %d/%d %s: motion analysis (vidstabdetect)",
                index,
                total_videos,
                video["file_name"],
            )
            phase_started = time.monotonic()
            if motion_analysis_enabled:
                set_progress(
                    step="motion_analysis",
                    message=(
                        f"Video {index}/{total_videos}: running FFmpeg motion analysis "
                        "(this can take a while on long clips)"
                    ),
                )
                try:
                    run_vidstabdetect_fn(
                        input_path=Path(video["file_path"]),
                        transforms_path=transforms_path,
                        runner=cancellable_runner,
                    )
                except FFmpegVidstabUnavailableError as exc:
                    skip_motion_analysis(exc)
            else:
                skip_motion_analysis(motion_analysis_unavailable_reason or "vidstabdetect unavailable")
            video_timing["motion_analysis_sec"] = round(time.monotonic() - phase_started, 2)
            logger.info(
                "Analyze %d/%d %s: extracting frame samples",
                index,
                total_videos,
                video["file_name"],
            )
            set_progress(
                step="frame_extraction",
                message=f"Video {index}/{total_videos}: extracting frame samples",
            )
            phase_started = time.monotonic()
            samples = extract_frames_fn(
                input_path=Path(video["file_path"]),
                frames_dir=samples_path / video["file_id"],
                file_id=video["file_id"],
                sample_fps=sample_fps,
                max_width=int(request.preferences.get("max_width", 960)),
                runner=cancellable_runner,
            )
            video_timing["frame_extraction_sec"] = round(time.monotonic() - phase_started, 2)
            logger.info(
                "Analyze %d/%d %s: detecting scenes",
                index,
                total_videos,
                video["file_name"],
            )
            set_progress(
                step="scene_detection",
                message=f"Video {index}/{total_videos}: detecting scene boundaries",
            )
            phase_started = time.monotonic()
            scenes = detect_scenes_fn(Path(video["file_path"]))
            samples = assign_scene_ids_fn(samples, scenes)
            video_timing["scene_detection_sec"] = round(time.monotonic() - phase_started, 2)
        except FFmpegUnavailableError as exc:
            raise AnalysisDependencyUnavailableError(str(exc)) from exc
        except (FFmpegVidstabError, FFmpegError) as exc:
            raise AnalysisInputError(str(exc)) from exc

        phase_started = time.monotonic()
        if transforms_path.exists():
            fps = float((video.get("metadata") or {}).get("fps") or 30.0)
            frame_scores = score_samples(samples, parse_transforms_fn(transforms_path, fps=fps))
        else:
            frame_scores = score_samples(samples)
        scene_bounds = {scene.scene_id: (scene.start_sec, scene.end_sec) for scene in scenes}
        source_duration_sec = float(
            (video.get("metadata") or {}).get("duration_sec") or 0.0
        ) or None
        result = assemble_clips_fn(
            file_id=video["file_id"],
            file_name=video["file_name"],
            frames=frame_scores,
            preferences=preferences,
            scene_bounds=scene_bounds,
            source_duration_sec=source_duration_sec,
        )
        clip_embeddings = _embed_candidates(
            embedding_provider,
            result.clips,
            frame_scores,
            file_name=video["file_name"],
        )
        per_file_frames[video["file_id"]] = {
            "frames": [frame.model_dump() for frame in frame_scores],
            "scene_bounds": {
                str(scene_id): [start, end]
                for scene_id, (start, end) in scene_bounds.items()
            },
            "source_duration_sec": source_duration_sec,
            "fps": float((video.get("metadata") or {}).get("fps") or 30.0),
            "embeddings": clip_embeddings,
        }
        video_timing["assembly_sec"] = round(time.monotonic() - phase_started, 2)
        video_timing["ai_scoring_sec"] = 0.0
        logger.info(
            "Analyze %d/%d %s: %d candidate clip(s) assembled",
            index,
            total_videos,
            video["file_name"],
            len(result.clips),
        )
        video_metadata = {}
        if request.harness_id == "pi_agent":
            engine = None
            if scoring_failure:
                provider = provider_name(scoring_failure.provider)
            else:
                engine = engine_fn()
                provider = provider_name(engine.provider)
            logger.info(
                "Analyze %d/%d %s: scoring %d clip(s) with %s",
                index,
                total_videos,
                video["file_name"],
                len(result.clips),
                provider,
            )
            set_progress(
                step="scoring_clips",
                clip_index=0,
                clip_total=len(result.clips),
                message=(
                    f"Video {index}/{total_videos}: scoring {len(result.clips)} clip(s) "
                    f"with {provider}"
                ),
            )
            phase_started = time.monotonic()

            def scoring_progress(done, total, _index=index, _provider=provider):
                check_cancelled()
                set_progress(
                    clip_index=done,
                    clip_total=total,
                    message=f"Video {_index}/{total_videos}: {_provider} scored {done}/{total} clip(s)",
                )
            if scoring_failure:
                outcome = ScoringOutcome(
                    result=result, used_ai=False, failure=scoring_failure,
                    clips_scored=0,
                    clips_left=sum(bool(sample_frames_for_clip(clip, frame_scores)) for clip in result.clips),
                )
            else:
                outcome = enhance_clips_fn(
                    engine, result, frame_scores, samples_dir=samples_path,
                    progress_callback=scoring_progress,
                    cache_dir=analysis_path / "ai-scores",
                )
            result = outcome.result
            scoring_failure = outcome.failure
            video_timing["ai_scoring_sec"] = round(time.monotonic() - phase_started, 2)
            video_metadata["used_ai"] = outcome.used_ai
            video_metadata["model_used"] = result.metadata.get("model_used")
            video_metadata["file_id"] = video["file_id"]
            video_metadata["file_name"] = video["file_name"]
            video_metadata["clips_left"] = outcome.clips_left
            if outcome.failure:
                video_metadata["failure"] = outcome.failure.model_dump(exclude_none=True)
            if result.metadata.get("scoring_seconds_per_clip"):
                video_metadata["scoring_seconds_per_clip"] = result.metadata[
                    "scoring_seconds_per_clip"
                ]
        per_video_results.append(video_metadata)
        source_meta = video.get("metadata") or {}
        source_created_at = source_meta.get("created_at")
        source_duration_sec = source_meta.get("duration_sec")
        clips = []
        for clip in result.clips:
            clip_dict = clip.model_dump()
            clip_dict["source_created_at"] = source_created_at
            clip_dict["source_duration_sec"] = source_duration_sec
            clips.append(clip_dict)
        per_file_results.append({"file_id": video["file_id"], "clips": clips, "result": result})
        video_timing["video_total_sec"] = round(time.monotonic() - video_started, 2)
        timings.append(video_timing)

    return AnalysisPipelineResult(
        per_file_results=per_file_results,
        per_file_frames=per_file_frames,
        per_video_metadata=per_video_results,
        timings=timings,
        pipeline_total_sec=round(time.monotonic() - pipeline_started, 2),
        notices=notices,
    )


def aggregate_generation_stats(per_file_results: list[dict]) -> dict:
    per_file = {}
    totals = {
        "candidates_generated": 0,
        "candidates_kept": 0,
        "scenes_total": 0,
        "scenes_at_cap": 0,
    }
    effective_preferences = None
    max_candidates_per_video = None
    for result in per_file_results:
        stats = (result.get("result").metadata or {}).get("generation_stats", {})
        file_stats = {
            "candidates_generated": int(stats.get("candidates_generated", 0)),
            "candidates_kept": int(stats.get("candidates_kept", 0)),
            "scenes_total": int(stats.get("scenes_total", 0)),
            "scenes_at_cap": int(stats.get("scenes_at_cap", 0)),
            "preferences": stats.get("preferences") or {},
        }
        per_file[result["file_id"]] = file_stats
        for key in totals:
            totals[key] += file_stats[key]
        if effective_preferences is None:
            effective_preferences = file_stats["preferences"]
            max_candidates_per_video = effective_preferences.get("max_candidates_per_video")
    return {
        "per_file": per_file,
        "totals": {
            **totals,
            "videos": len(per_file_results),
            "max_candidates_per_video": max_candidates_per_video,
        },
        "preferences": effective_preferences or {},
    }


def _cached_embedding_for_clip(clip: dict, cached: dict) -> Optional[list]:
    exact = cached.get(clip.get("clip_id"))
    if isinstance(exact, list):
        # Schema v2 stored vectors directly under the generated clip id.
        return exact
    if isinstance(exact, dict) and isinstance(exact.get("vector"), list):
        return exact["vector"]

    clip_start = float(clip.get("start_sec", 0.0))
    clip_end = float(clip.get("end_sec", clip_start))
    clip_duration = clip_end - clip_start
    if clip_duration <= 0:
        return None

    best_match = None
    best_overlap = 0.0
    for entry in cached.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("vector"), list):
            continue
        try:
            cached_start = float(entry["start_sec"])
            cached_end = float(entry["end_sec"])
        except (KeyError, TypeError, ValueError):
            continue
        intersection = max(0.0, min(clip_end, cached_end) - max(clip_start, cached_start))
        union = max(clip_end, cached_end) - min(clip_start, cached_start)
        overlap = intersection / union if union > 0 else 0.0
        if overlap >= 0.5 and overlap > best_overlap:
            best_match = entry["vector"]
            best_overlap = overlap
    return best_match


def assign_cached_look_groups(clips: list[dict], project: dict) -> None:
    """Attach each clip's persisted embedding (if any), cluster into Look
    Groups, then drop the transient "embedding" key from the clip dicts.

    Reuses embeddings already persisted in ``project["frame_scores"]``
    (Task B4) — never re-embeds and never needs FFmpeg, so this is safe to
    call from a cached re-derive as well as a fresh analysis.
    """
    frame_scores_by_file = (project.get("frame_scores") or {}).get("per_file", {})
    for clip in clips:
        entry = frame_scores_by_file.get(clip.get("file_id")) or {}
        embedding = _cached_embedding_for_clip(clip, entry.get("embeddings") or {})
        if embedding is not None:
            clip["embedding"] = embedding
    assign_look_groups(clips)
    for clip in clips:
        clip.pop("embedding", None)


def finalize_clip_set(
    project: dict,
    per_file_results: list[dict],
    *,
    preserve_manual_timeline: bool,
    enrich_clips: Callable[[dict], list],
) -> dict:
    analyzed_file_ids = {result["file_id"] for result in per_file_results}
    all_clips = [clip for result in per_file_results for clip in result["clips"]]
    all_clips.extend(
        clip
        for clip in project.get("clips", [])
        if clip.get("file_id") not in analyzed_file_ids
    )
    enrich_clips({"clips": all_clips, "videos": project["videos"]})
    assign_cached_look_groups(all_clips, project)
    ranked_clips = sorted(all_clips, key=lambda clip: clip["overall_score"], reverse=True)
    existing_timeline = project.get("timeline")
    existing_clips = project.get("clips", [])
    if (
        preserve_manual_timeline
        and isinstance(existing_timeline, dict)
        and existing_timeline.get("source") == "manual"
    ):
        accepted_ids = {
            entry["clip_id"]
            for entry in existing_timeline.get("clips", [])
            if isinstance(entry, dict) and entry.get("clip_id")
        }
        new_ids = {clip["clip_id"] for clip in ranked_clips}
        ranked_clips.extend(
            clip
            for clip in existing_clips
            if clip.get("clip_id") in accepted_ids and clip.get("clip_id") not in new_ids
        )
        timeline = existing_timeline
    else:
        # Build only the recommended format's draft on analyze; the others are
        # built on demand via POST /projects/{id}/draft.
        recommended_format = FORMATS[recommend_format(ranked_clips)]
        timeline = build_draft_timeline(
            ranked_clips,
            profile=recommended_format["profile"],
            target_duration_sec=recommended_format["target_duration_sec"],
        )

    recommendation = recommend_assembly_profile(ranked_clips)
    recommendation["format"] = recommend_format(ranked_clips)
    generation_stats = aggregate_generation_stats(per_file_results)
    # A partial run (explicit file_ids) keeps clips from the other files, so
    # carry their previous per-file stats forward instead of dropping them.
    previous_per_file = (project.get("generation_stats") or {}).get("per_file", {})
    video_ids = {video["file_id"] for video in project.get("videos", [])}
    carried = {
        file_id: file_stats
        for file_id, file_stats in previous_per_file.items()
        if file_id in video_ids and file_id not in analyzed_file_ids
    }
    if carried:
        merged = {**carried, **generation_stats["per_file"]}
        generation_stats = {
            "per_file": merged,
            "totals": {
                **{
                    key: sum(int(file_stats.get(key, 0)) for file_stats in merged.values())
                    for key in (
                        "candidates_generated",
                        "candidates_kept",
                        "scenes_total",
                        "scenes_at_cap",
                    )
                },
                "videos": len(merged),
                "max_candidates_per_video": generation_stats["totals"].get(
                    "max_candidates_per_video"
                ),
            },
            "preferences": generation_stats.get("preferences") or {},
        }
    return {
        "clips": ranked_clips,
        "timeline": timeline,
        "recommendation": recommendation,
        "generation_stats": generation_stats,
    }


def score_samples_rule_based(samples: list, transforms=None) -> list:
    frame_samples = [
        sample if isinstance(sample, FrameSample) else FrameSample.model_validate(sample)
        for sample in samples
    ]
    return score_samples_from_images(frame_samples, transforms=transforms)


def resume_ai_scoring(
    project: dict,
    *,
    samples_path: Path,
    cache_dir: Path,
    engine_fn: Callable[[], AiEngine],
    enhance_clips_fn: Callable = enhance_clips,
) -> tuple[list[dict], list[dict]]:
    """Score previously analyzed clips from their saved frame samples."""
    ai_scoring = project.get("ai_scoring") or {}
    failed_files = {
        item.get("file_id"): item for item in ai_scoring.get("per_video", [])
        if item.get("failure") or int(item.get("clips_left", 0)) > 0
    }
    stored_frames = (project.get("frame_scores") or {}).get("per_file", {})
    generation = (project.get("generation_stats") or {}).get("per_file", {})
    results, metadata = [], []
    first_failure = None
    clips_by_file = {}
    for clip in project.get("clips", []):
        clips_by_file.setdefault(clip.get("file_id"), []).append(clip)
    videos_by_id = {video["file_id"]: video for video in project.get("videos", [])}
    for file_id, _previous in failed_files.items():
        video = videos_by_id.get(file_id)
        if not video:
            continue
        clips = [ClipSuggestion.model_validate(clip) for clip in clips_by_file.get(file_id, [])]
        frames = [FrameScore.model_validate(frame) for frame in stored_frames.get(file_id, {}).get("frames", [])]
        if first_failure is not None:
            sampled_count = sum(bool(sample_frames_for_clip(clip, frames)) for clip in clips)
            entry = {
                "used_ai": False,
                "model_used": None,
                "file_id": file_id,
                "file_name": video["file_name"],
                "clips_left": sampled_count,
                "failure": first_failure,
            }
            metadata.append(entry)
            continue
        manual = AssemblyResult(
            clips=clips,
            sequence=TimelineSequence(total_duration_sec=sum(c.duration_sec for c in clips), clips=[c.clip_id for c in clips]),
            metadata={"generation_stats": generation.get(file_id, {})},
        )
        outcome = enhance_clips_fn(
            engine_fn(), manual, frames, samples_dir=samples_path,
            cache_dir=cache_dir, only_clip_ids={clip.clip_id for clip in clips},
        )
        clips_by_file[file_id] = [clip.model_dump() for clip in outcome.result.clips]
        entry = {
            "used_ai": outcome.used_ai,
            "model_used": outcome.result.metadata.get("model_used"),
            "file_id": file_id,
            "file_name": video["file_name"],
            "clips_left": outcome.clips_left,
        }
        if outcome.failure:
            entry["failure"] = outcome.failure.model_dump(exclude_none=True)
            first_failure = entry["failure"]
        metadata.append(entry)
        results.append({"file_id": file_id, "clips": clips_by_file[file_id], "result": outcome.result})
    return results, metadata

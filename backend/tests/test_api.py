import asyncio
import json
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from src import api, review_agent
from src.clip_assembly import AssemblyPreferences
from src.frame_extraction import FFmpegUnavailableError
from src.models import (
    FindMoreClipsResponse,
    AssemblyResult,
    ClipSuggestion,
    FrameSample,
    FrameScore,
    TimelineDocument,
    TimelineItem,
    TimelineSequence,
    VideoMetadata,
)
from support import FakeEmbeddingProvider, assert_valid_fcpxml, fake_engine
from src.ai_engines.pi import PiEngine
from src.review_state import sequence_fingerprint
from src.timeline_script import ScriptResult


def create_folder_project_with_video(tmp_path, content=b"folder video bytes", filename="DJI_0042.MP4"):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    source_video = project_folder / filename
    source_video.write_bytes(content)
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    return client, project_id, source_video


def scored_frame(timestamp, smoothness=8.0, scene_id=1, turn_rate=0.0):
    return FrameScore(
        timestamp=timestamp,
        frame_path=f"/tmp/{timestamp}.jpg",
        motion_stability=smoothness,
        smoothness_score=smoothness,
        sharpness_score=8.0,
        exposure_score=8.0,
        contrast_score=8.0,
        visual_interest_score=0.0,
        overall_score=smoothness,
        blur_score=8.0,
        brightness=0.8,
        contrast=0.8,
        scene_id=scene_id,
        is_keyframe=True,
        turn_rate_deg_per_sec=turn_rate,
    )


def stub_expensive_analysis(monkeypatch, frame_scores, scenes=None):
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "extract_frames", lambda **kwargs: [
        FrameSample(timestamp=score.timestamp, frame_path=score.frame_path, scene_id=score.scene_id)
        for score in frame_scores
    ])
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: scenes or [])
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: frame_scores)


def test_create_project_from_folder_registers_source_videos_without_copying(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "sunset-drone-footage"
    project_folder.mkdir()
    source_video = project_folder / "DJI_0042.MP4"
    source_video.write_bytes(b"original")
    client = TestClient(api.app)

    response = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["project"]["name"] == "sunset-drone-footage"
    assert body["project"]["harness"] == "manual"
    assert body["project"]["cloud_ai_consent"] is False
    assert body["project"]["source_videos"][0]["filename"] == "DJI_0042.MP4"
    project = api.projects[body["project_id"]]
    assert project["project_folder"] == str(project_folder)
    assert project["videos"] == [
        {
            "file_id": "DJI_0042.MP4",
            "file_name": "DJI_0042.MP4",
            "file_path": str(source_video),
            "status": "ready",
            "metadata": None,
        }
    ]
    assert not (project_folder / "videos").exists()


def test_persist_selected_harness_updates_existing_manifest(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    api.persist_selected_harness(project_id, "pi_agent")

    assert api.projects[project_id]["project"]["harness"] == "pi_agent"
    saved = json.loads((project_folder / "clipassembler" / "project.json").read_text(encoding="utf-8"))
    assert saved["harness"] == "pi_agent"


def test_update_selected_harness_persists_without_running_analysis(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    response = client.put(
        f"/projects/{project_id}/selected-harness",
        json={"harness_id": "pi_agent"},
    )

    assert response.status_code == 200
    assert response.json()["selected_harness"] == "pi_agent"
    assert api.projects[project_id]["project"]["harness"] == "pi_agent"
    saved = json.loads((project_folder / "clipassembler" / "project.json").read_text(encoding="utf-8"))
    assert saved["harness"] == "pi_agent"


def test_update_cloud_ai_consent_persists_in_folder_project(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    response = client.put(
        f"/projects/{project_id}/cloud-ai-consent",
        json={"consented": True},
    )

    assert response.status_code == 200
    assert response.json()["project"]["cloud_ai_consent"] is True
    saved = json.loads((project_folder / "clipassembler" / "project.json").read_text(encoding="utf-8"))
    assert saved["cloud_ai_consent"] is True

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()
    assert reopened["project"]["cloud_ai_consent"] is True


def test_update_cloud_ai_consent_keeps_memory_unchanged_when_persist_fails(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    def fail_write(*_args, **_kwargs):
        raise api.ProjectStoreError("manifest write failed")

    monkeypatch.setattr(api, "write_project_manifest", fail_write)

    response = client.put(
        f"/projects/{project_id}/cloud-ai-consent",
        json={"consented": True},
    )

    assert response.status_code == 400
    assert api.projects[project_id]["cloud_ai_consent"] is False
    assert api.projects[project_id]["project"]["cloud_ai_consent"] is False


def test_analyze_refuses_pi_agent_without_cloud_ai_consent(monkeypatch, tmp_path):
    api.projects.clear()
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("pi harness must not run without cloud AI consent")

    monkeypatch.setattr(api, "get_engine", fail_if_called)

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "pi_agent", "preferences": {}},
    )

    assert response.status_code == 403
    assert "Cloud AI consent is required" in response.json()["detail"]


def test_create_project_from_folder_opens_existing_manifest_without_rescan(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"original")
    client = TestClient(api.app)
    first = client.post("/projects/from-folder", json={"folder_path": str(project_folder)})
    (project_folder / "DJI_0043.MP4").write_bytes(b"new")

    second = client.post("/projects/from-folder", json={"folder_path": str(project_folder)})

    assert second.status_code == 200
    assert first.json()["project"]["source_videos"] == second.json()["project"]["source_videos"]
    assert [video["file_name"] for video in api.projects[second.json()["project_id"]]["videos"]] == [
        "DJI_0042.MP4"
    ]


def test_create_project_from_folder_rejects_empty_folder_without_mutation(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "empty"
    project_folder.mkdir()
    client = TestClient(api.app)

    response = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    )

    assert response.status_code == 422
    assert "No supported source videos" in response.json()["detail"]
    assert not (project_folder / "clipassembler").exists()


def test_rescan_folder_project_adds_new_source_videos(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    (project_folder / "DJI_0043.MP4").write_bytes(b"video")

    response = client.post(f"/projects/{project_id}/rescan")

    assert response.status_code == 200
    assert [video["file_name"] for video in response.json()["videos"]] == [
        "DJI_0042.MP4",
        "DJI_0043.MP4",
    ]
    assert [
        video["filename"]
        for video in response.json()["project"]["source_videos"]
    ] == ["DJI_0042.MP4", "DJI_0043.MP4"]


def test_delete_folder_project_files_keeps_source_video(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    source_video = project_folder / "DJI_0042.MP4"
    source_video.write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    (project_folder / "exports").mkdir()
    (project_folder / "exports" / "timeline.edl").write_text("export", encoding="utf-8")

    response = client.delete(f"/projects/{project_id}/files")

    assert response.status_code == 200
    assert source_video.read_bytes() == b"video"
    assert not (project_folder / "clipassembler").exists()
    assert not (project_folder / "exports").exists()
    assert project_id not in api.projects


def test_delete_active_folder_project_clears_runtime_descriptor(monkeypatch, tmp_path):
    api.projects.clear()
    api._active_project_id = None
    runtime_path = tmp_path / "runtime.json"
    monkeypatch.setenv("CLIP_ASSEMBLER_RUNTIME_FILE", str(runtime_path))
    monkeypatch.setenv("CLIP_ASSEMBLER_PORT", "8765")
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    activate_response = client.post(f"/projects/{project_id}/activate")
    delete_response = client.delete(f"/projects/{project_id}/files")

    assert activate_response.status_code == 200
    assert delete_response.status_code == 200
    payload = json.loads(runtime_path.read_text(encoding="utf-8"))
    assert payload["port"] == 8765
    assert payload["active_project_id"] is None


def test_activate_project_records_runtime_descriptor(monkeypatch, tmp_path):
    api.projects.clear()
    api._active_project_id = None
    runtime_path = tmp_path / "runtime.json"
    monkeypatch.setenv("CLIP_ASSEMBLER_RUNTIME_FILE", str(runtime_path))
    monkeypatch.setenv("CLIP_ASSEMBLER_PORT", "8765")
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]

    response = client.post(f"/projects/{project_id}/activate")

    assert response.status_code == 200
    assert response.json() == {"project_id": project_id, "active": True}
    payload = json.loads(runtime_path.read_text(encoding="utf-8"))
    assert payload["port"] == 8765
    assert payload["active_project_id"] == project_id


def test_activate_missing_project_returns_404(tmp_path, monkeypatch):
    api.projects.clear()
    api._active_project_id = None
    monkeypatch.setenv("CLIP_ASSEMBLER_RUNTIME_FILE", str(tmp_path / "runtime.json"))
    client = TestClient(api.app)

    response = client.post("/projects/missing/activate")

    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found"


def test_analyze_folder_project_writes_work_files_under_clipassembler(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    paths = {}

    def fake_vidstab(**kwargs):
        paths["transforms_path"] = kwargs["transforms_path"]

    def fake_extract(**kwargs):
        paths["frames_dir"] = kwargs["frames_dir"]
        return [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")]

    monkeypatch.setattr(api, "run_vidstabdetect", fake_vidstab)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(api, "extract_frames", fake_extract)
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: [])
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[],
            sequence=TimelineSequence(total_duration_sec=0, clips=[]),
        ),
    )

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 200
    assert paths["transforms_path"] == (
        project_folder / "clipassembler" / "analysis" / "motion" / "DJI_0042.MP4.trf"
    )
    assert paths["frames_dir"] == (
        project_folder / "clipassembler" / "samples" / "DJI_0042.MP4"
    )


def analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id):
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")],
    )
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: [])
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[
                ClipSuggestion(
                    clip_id="clip-1",
                    file_id=file_id,
                    file_name=file_name,
                    start_sec=0,
                    end_sec=4,
                    duration_sec=4,
                    smoothness_score=8,
                    visual_interest_score=0,
                    overall_score=8,
                    ai_reason="Stable 8.0/10",
                )
            ],
            sequence=TimelineSequence(total_duration_sec=4, clips=["clip-1"]),
        ),
    )
    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )
    assert response.status_code == 200
    return response


def test_analyze_folder_project_persists_results_json(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)

    results_path = project_folder / "clipassembler" / "analysis" / "results.json"
    assert results_path.exists()
    results = json.loads(results_path.read_text(encoding="utf-8"))
    assert results["schema_version"] == 2
    assert results["harness_id"] == "manual"
    assert results["clips"][0]["clip_id"] == "clip-1"
    assert results["timeline"]["source"] == "draft"
    assert results["timeline"]["clips"][0]["clip_id"] == "clip-1"
    assert "generation_stats" in results


def test_reopen_folder_project_restores_clips_and_timeline(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()

    assert reopened["clips"][0]["clip_id"] == "clip-1"
    clips = client.get(f"/projects/{reopened['project_id']}/clips").json()["clips"]
    assert clips[0]["clip_id"] == "clip-1"
    assert api.projects[reopened["project_id"]]["timeline"]["clips"][0]["clip_id"] == "clip-1"


def test_analyze_folder_project_persists_and_reloads_frame_scores(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    frames = [scored_frame(second, scene_id=1) for second in range(5)]
    scenes = [api.SceneBoundary(scene_id=1, start_sec=0.0, end_sec=5.0)]
    stub_expensive_analysis(monkeypatch, frames, scenes)

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 200
    assert response.json()["generation_stats"]["totals"]["candidates_kept"] == 1
    scores_path = project_folder / "clipassembler" / "analysis" / "frame_scores.json"
    assert scores_path.exists()
    cached = json.loads(scores_path.read_text(encoding="utf-8"))
    assert cached["per_file"]["DJI_0042.MP4"]["frames"][0]["timestamp"] == 0

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()

    frame_scores = api.projects[reopened["project_id"]]["frame_scores"]
    assert frame_scores["per_file"]["DJI_0042.MP4"]["frames"][0]["timestamp"] == 0
    assert api.projects[reopened["project_id"]]["generation_stats"]["totals"]["candidates_kept"] == 1


def test_rederive_clips_reuses_cached_frame_scores_and_changes_generation_stats(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    frames = [scored_frame(second, scene_id=1) for second in range(8)]
    scenes = [api.SceneBoundary(scene_id=1, start_sec=0.0, end_sec=8.0)]
    stub_expensive_analysis(monkeypatch, frames, scenes)
    prefs = {
        "min_clip_duration_sec": 2,
        "max_clip_duration_sec": 3,
        "max_clips_per_scene": 1,
        "max_candidates_per_video": 10,
    }
    analyzed = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": prefs},
    )
    assert analyzed.status_code == 200
    original_ids = [clip["clip_id"] for clip in analyzed.json()["clips"]]

    same = client.post(f"/projects/{project_id}/clips/rederive", json=prefs)

    assert same.status_code == 200
    assert [clip["clip_id"] for clip in same.json()["clips"]] == original_ids
    assert same.json()["generation_stats"]["totals"]["candidates_kept"] == 1

    changed = client.post(
        f"/projects/{project_id}/clips/rederive",
        json={**prefs, "max_clips_per_scene": 3},
    )

    assert changed.status_code == 200
    assert changed.json()["generation_stats"]["totals"]["candidates_kept"] == 3


def test_rederive_clips_returns_422_without_cached_frame_scores(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    response = client.post(f"/projects/{project_id}/clips/rederive", json={})

    assert response.status_code == 422
    assert "Analyze once" in response.json()["detail"]


def test_rederive_clips_reuses_persisted_embeddings_without_reembedding(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    frame_path = tmp_path / "frame.jpg"
    frame_path.write_bytes(b"a-frame-worth-of-bytes")
    frames = [
        FrameScore(
            timestamp=float(second),
            frame_path=str(frame_path),
            motion_stability=8.0,
            smoothness_score=8.0,
            sharpness_score=8.0,
            exposure_score=8.0,
            contrast_score=8.0,
            visual_interest_score=0.0,
            overall_score=8.0,
            blur_score=8.0,
            brightness=0.8,
            contrast=0.8,
            scene_id=1,
            is_keyframe=True,
            turn_rate_deg_per_sec=0.0,
        )
        for second in range(8)
    ]
    scenes = [api.SceneBoundary(scene_id=1, start_sec=0.0, end_sec=8.0)]
    stub_expensive_analysis(monkeypatch, frames, scenes)

    embed_calls = []
    real_embed_images = FakeEmbeddingProvider.embed_images

    def counting_embed_images(self, paths):
        embed_calls.append(list(paths))
        return real_embed_images(self, paths)

    monkeypatch.setattr(FakeEmbeddingProvider, "embed_images", counting_embed_images)
    monkeypatch.setattr(api, "default_embedding_provider", lambda: FakeEmbeddingProvider(dim=4))

    prefs = {
        "min_clip_duration_sec": 2,
        "max_clip_duration_sec": 3,
        "max_clips_per_scene": 1,
        "max_candidates_per_video": 10,
    }
    analyzed = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": prefs},
    )

    assert analyzed.status_code == 200
    analyzed_clips = analyzed.json()["clips"]
    assert len(analyzed_clips) == 1
    assert isinstance(analyzed_clips[0]["look_group"], int)
    calls_after_analyze = len(embed_calls)
    assert calls_after_analyze > 0

    rederived = client.post(f"/projects/{project_id}/clips/rederive", json=prefs)

    assert rederived.status_code == 200
    rederived_clips = rederived.json()["clips"]
    assert rederived_clips[0]["look_group"] == analyzed_clips[0]["look_group"]
    # No re-embedding: rederive must reuse the persisted vector, not call the
    # embedding provider again (no FFmpeg, no re-embedding invariant).
    assert len(embed_calls) == calls_after_analyze


def test_reopen_folder_project_restores_edited_timeline(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)

    update = client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 1.0, "end_sec": 3.0, "included": True}]},
    )
    assert update.status_code == 200

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()

    timeline = api.projects[reopened["project_id"]]["timeline"]
    assert timeline["clips"][0]["clip_id"] == "clip-1"
    assert timeline["clips"][0]["start_sec"] == 1.0
    assert timeline["clips"][0]["end_sec"] == 3.0


def test_reanalysis_preserves_manual_timeline(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)
    client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 1.0, "end_sec": 3.0}]},
    )

    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)

    timeline = api.projects[project_id]["timeline"]
    assert timeline["source"] == "manual"
    assert timeline["clips"][0]["clip_id"] == "clip-1"
    assert timeline["clips"][0]["start_sec"] == 1.0


def test_get_timeline_returns_saved_timeline(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)
    client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 1.0, "end_sec": 3.0, "included": True}]},
    )

    response = client.get(f"/projects/{project_id}/timeline")

    assert response.status_code == 200
    timeline = response.json()["timeline"]
    assert timeline["clips"][0]["clip_id"] == "clip-1"
    assert timeline["clips"][0]["start_sec"] == 1.0


def test_reopen_folder_project_tolerates_corrupt_results_json(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    client.post("/projects/from-folder", json={"folder_path": str(project_folder)})
    results_path = project_folder / "clipassembler" / "analysis" / "results.json"
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text("{not json", encoding="utf-8")

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    )

    assert reopened.status_code == 200
    assert api.projects[reopened.json()["project_id"]]["clips"] == []


def test_upload_video_stores_file_and_returns_metadata(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)

    def fake_probe(path):
        return VideoMetadata(
            file_id="ignored",
            file_path=str(path),
            file_name=path.name,
            duration_sec=10.0,
            fps=29.97,
            resolution=[1920, 1080],
            codec="h264",
        )

    monkeypatch.setattr(api, "probe_video", fake_probe)
    client = TestClient(api.app)

    project_id = client.post("/projects").json()["project_id"]
    response = client.post(
        f"/projects/{project_id}/videos",
        files={"file": ("DJI_0001.MP4", b"fake video bytes", "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["metadata"]["file_name"] == "DJI_0001.MP4"
    assert body["metadata"]["resolution"] == [1920, 1080]
    assert api.projects[project_id]["videos"][0]["file_path"].endswith("_DJI_0001.MP4")


def test_upload_video_uses_unique_paths_for_duplicate_filenames(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)

    def fake_probe(path):
        return VideoMetadata(
            file_id="ignored",
            file_path=str(path),
            file_name=path.name,
            duration_sec=10.0,
            fps=29.97,
            resolution=[1920, 1080],
            codec="h264",
        )

    monkeypatch.setattr(api, "probe_video", fake_probe)
    client = TestClient(api.app)

    project_id = client.post("/projects").json()["project_id"]
    for content in [b"first", b"second"]:
        response = client.post(
            f"/projects/{project_id}/videos",
            files={"file": ("DJI_0001.MP4", content, "video/mp4")},
        )
        assert response.status_code == 200

    paths = [video["file_path"] for video in api.projects[project_id]["videos"]]
    assert len(paths) == 2
    assert paths[0] != paths[1]
    assert Path(paths[0]).read_bytes() == b"first"
    assert Path(paths[1]).read_bytes() == b"second"


def test_upload_video_removes_saved_file_when_probe_fails(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)

    def failing_probe(path):
        raise api.FFprobeError("not a video")

    monkeypatch.setattr(api, "probe_video", failing_probe)
    client = TestClient(api.app)

    project_id = client.post("/projects").json()["project_id"]
    response = client.post(
        f"/projects/{project_id}/videos",
        files={"file": ("broken.mp4", b"broken", "video/mp4")},
    )

    assert response.status_code == 422
    assert list((tmp_path / project_id / "videos").glob("*")) == []


def test_project_video_media_returns_uploaded_project_file(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)

    def fake_probe(path):
        return VideoMetadata(
            file_id="ignored",
            file_path=str(path),
            file_name=path.name,
            duration_sec=10.0,
            fps=29.97,
            resolution=[1920, 1080],
            codec="h264",
        )

    monkeypatch.setattr(api, "probe_video", fake_probe)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    upload = client.post(
        f"/projects/{project_id}/videos",
        files={"file": ("DJI_0001.MP4", b"uploaded video bytes", "video/mp4")},
    )
    file_id = upload.json()["file_id"]

    response = client.get(f"/projects/{project_id}/videos/{file_id}/media")

    assert response.status_code == 200
    assert response.content == b"uploaded video bytes"
    assert response.headers["content-type"].startswith("video/mp4")
    assert response.headers["content-disposition"].startswith("inline")


def test_project_video_media_returns_folder_project_file(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    response = client.get(f"/projects/{project_id}/videos/DJI_0042.MP4/media")

    assert response.status_code == 200
    assert response.content == b"folder video bytes"
    assert response.headers["content-type"].startswith("video/mp4")


def test_project_video_poster_returns_nearest_sampled_frame(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)
    sample_dir = api.samples_dir(project_id) / "DJI_0042.MP4"
    sample_dir.mkdir()
    (sample_dir / "DJI_0042.MP4_000000.jpg").write_bytes(b"first jpeg")
    (sample_dir / "DJI_0042.MP4_001000.jpg").write_bytes(b"second jpeg")
    (sample_dir / "DJI_0042.MP4_raw_000500.jpg").write_bytes(b"raw jpeg")

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/poster",
        params={"at_ms": 760},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.content == b"second jpeg"
    assert "max-age" in response.headers["cache-control"]


def test_project_video_poster_returns_404_without_samples_or_for_unknown_resources(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    missing_samples = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/poster",
        params={"at_ms": 0},
    )
    unknown_file = client.get(
        f"/projects/{project_id}/videos/missing.MP4/poster",
        params={"at_ms": 0},
    )
    unknown_project = client.get(
        "/projects/missing/videos/DJI_0042.MP4/poster",
        params={"at_ms": 0},
    )

    assert missing_samples.status_code == 404
    assert unknown_file.status_code == 404
    assert unknown_project.status_code == 404


@pytest.mark.parametrize("at_ms", [-1, "not-a-number"])
def test_project_video_poster_rejects_invalid_timestamp(tmp_path, at_ms):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/poster",
        params={"at_ms": at_ms},
    )

    assert response.status_code == 422


def test_project_video_poster_cannot_traverse_outside_samples(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)
    outside = tmp_path / "etc" / "passwd"
    outside.parent.mkdir()
    outside.write_bytes(b"outside samples")

    response = client.get(
        f"/projects/{project_id}/videos/{quote('../../etc/passwd', safe='')}/poster",
        params={"at_ms": 0},
    )

    assert response.status_code == 404
    assert response.content != outside.read_bytes()


def test_project_video_media_supports_byte_range_requests(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/media",
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-3/18"
    assert response.content == b"fold"
    assert response.headers["accept-ranges"] == "bytes"


def test_project_video_media_supports_unicode_filename_byte_range(tmp_path):
    filename = "č😀.MP4"
    client, project_id, _source_video = create_folder_project_with_video(
        tmp_path,
        content=b"unicode video bytes",
        filename=filename,
    )

    response = client.get(
        f"/projects/{project_id}/videos/{quote(filename)}/media",
        headers={"Range": "bytes=0-3"},
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-3/19"
    assert response.content == b"unic"
    assert "content-disposition" not in response.headers


def test_project_video_media_supports_open_ended_byte_range_without_full_read(monkeypatch, tmp_path):
    content = b"0123456789"
    client, project_id, source_video = create_folder_project_with_video(tmp_path, content=content)
    original_open = Path.open
    read_sizes = []

    class ReadGuard:
        def __init__(self, file_obj):
            self.file_obj = file_obj

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            self.file_obj.close()

        def seek(self, *args, **kwargs):
            return self.file_obj.seek(*args, **kwargs)

        def read(self, size=-1):
            read_sizes.append(size)
            if size == len(content):
                raise AssertionError("range response read the whole requested range")
            return self.file_obj.read(size)

    def guarded_open(path, *args, **kwargs):
        opened = original_open(path, *args, **kwargs)
        if path == source_video and args and args[0] == "rb":
            return ReadGuard(opened)
        return opened

    monkeypatch.setattr(api, "VIDEO_STREAM_CHUNK_SIZE", 4)
    monkeypatch.setattr(Path, "open", guarded_open)

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/media",
        headers={"Range": "bytes=0-"},
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-9/10"
    assert response.content == content
    assert response.headers["accept-ranges"] == "bytes"
    assert len(read_sizes) > 1


def test_project_video_media_supports_suffix_byte_range(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(
        tmp_path,
        content=b"folder video bytes",
    )

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/media",
        headers={"Range": "bytes=-4"},
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 14-17/18"
    assert response.content == b"ytes"
    assert response.headers["accept-ranges"] == "bytes"


def test_project_video_media_rejects_unsatisfiable_byte_range(tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(
        tmp_path,
        content=b"folder video bytes",
    )

    response = client.get(
        f"/projects/{project_id}/videos/DJI_0042.MP4/media",
        headers={"Range": "bytes=18-30"},
    )

    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */18"
    assert response.headers["accept-ranges"] == "bytes"


def test_project_video_media_rejects_unknown_project():
    api.projects.clear()
    client = TestClient(api.app)

    response = client.get("/projects/missing/videos/file-1/media")

    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found"


def test_project_video_media_rejects_unknown_file(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]

    response = client.get(f"/projects/{project_id}/videos/missing/media")

    assert response.status_code == 404
    assert response.json()["detail"] == "Video not found"


def test_project_video_media_rejects_missing_registered_file(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "missing.mp4"),
            "status": "ready",
            "metadata": None,
        }
    )

    response = client.get(f"/projects/{project_id}/videos/file-1/media")

    assert response.status_code == 404
    assert response.json()["detail"] == "Video file not found"


def test_media_type_for_video_uses_video_suffix():
    assert api.media_type_for_video(Path("clip.mp4")) == "video/mp4"
    assert api.media_type_for_video(Path("clip.mov")) == "video/quicktime"
    assert api.media_type_for_video(Path("clip.mkv")) == "video/x-matroska"


def test_analyze_manual_harness_extracts_scores_and_stores_clips(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])

    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg"), FrameSample(timestamp=1, frame_path="/tmp/1.jpg")],
    )
    monkeypatch.setattr(
        api,
        "score_samples_rule_based",
        lambda samples: [
            FrameScore(
                timestamp=0,
                frame_path="/tmp/0.jpg",
                motion_stability=8,
                smoothness_score=8,
                sharpness_score=8,
                exposure_score=8,
                contrast_score=8,
                overall_score=8,
                blur_score=8,
                brightness=0.5,
                contrast=0.5,
            )
        ],
    )
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[
                ClipSuggestion(
                    clip_id="clip-1",
                    file_id=file_id,
                    file_name=file_name,
                    start_sec=0,
                    end_sec=3,
                    duration_sec=3,
                    smoothness_score=8,
                    visual_interest_score=0,
                    overall_score=8,
                    ai_reason="Stable 8.0/10",
                )
            ],
            sequence=TimelineSequence(total_duration_sec=3, clips=["clip-1"]),
        ),
    )

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {"smoothness_threshold": 7}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "complete"
    assert body["clips"][0]["clip_id"] == "clip-1"
    assert api.projects[project_id]["clips"][0]["clip_id"] == "clip-1"
    assert body["recommendation"]["format"] == "short"


def test_analyze_runs_motion_and_scene_detection_before_scoring(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    calls = {"vidstab": False}

    def fake_vidstab(**kwargs):
        calls["vidstab"] = True

    monkeypatch.setattr(api, "run_vidstabdetect", fake_vidstab)
    monkeypatch.setattr(
        api,
        "detect_scenes",
        lambda video_path: [api.SceneBoundary(scene_id=7, start_sec=0, end_sec=5)],
    )
    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: [FrameSample(timestamp=1, frame_path="/tmp/1.jpg")],
    )

    def fake_score(samples):
        assert samples[0].scene_id == 7
        return []

    monkeypatch.setattr(api, "score_samples_rule_based", fake_score)
    assembled_with = {}

    def fake_assemble(file_id, file_name, frames, preferences, **kwargs):
        assembled_with.update(kwargs)
        return AssemblyResult(
            clips=[],
            sequence=TimelineSequence(total_duration_sec=0, clips=[]),
        )

    monkeypatch.setattr(api, "assemble_smooth_clips", fake_assemble)

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 200
    assert calls["vidstab"] is True
    assert assembled_with["scene_bounds"] == {7: (0, 5)}
    assert assembled_with["source_duration_sec"] == 10.0


def test_analyze_rejects_invalid_sample_fps(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {"sample_fps": 0}},
    )

    assert response.status_code == 422
    assert "sample_fps" in response.json()["detail"]


def test_default_analysis_preferences_cap_candidate_windows_at_twenty_seconds():
    preferences = api.preferences_from_request({})

    assert preferences.min_clip_duration_sec == 3.0
    assert preferences.max_clip_duration_sec == 20.0
    assert preferences.max_candidates_per_video == 30


def test_default_preferences_match_dataclass():
    assert api.preferences_from_request({}) == AssemblyPreferences()


def test_analyze_returns_clear_error_when_ffmpeg_is_missing(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "extract_frames", lambda **kwargs: (_ for _ in ()).throw(FFmpegUnavailableError("ffmpeg missing")))

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "ffmpeg missing"


def test_analyze_ranks_clips_globally_across_videos(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].extend(
        [
            {"file_id": "low", "file_name": "low.mp4", "file_path": str(tmp_path / "low.mp4"), "status": "ready"},
            {"file_id": "high", "file_name": "high.mp4", "file_path": str(tmp_path / "high.mp4"), "status": "ready"},
        ]
    )

    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(api, "extract_frames", lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")])
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: [])

    def fake_assemble(file_id, file_name, frames, preferences, **_kwargs):
        score = 9 if file_id == "high" else 7
        clip_id = f"{file_id}-clip"
        return AssemblyResult(
            clips=[
                ClipSuggestion(
                    clip_id=clip_id,
                    file_id=file_id,
                    file_name=file_name,
                    start_sec=0,
                    end_sec=3,
                    duration_sec=3,
                    smoothness_score=score,
                    visual_interest_score=0,
                    overall_score=score,
                    ai_reason=f"Stable {score}/10",
                )
            ],
            sequence=TimelineSequence(total_duration_sec=3, clips=[clip_id]),
        )

    monkeypatch.setattr(api, "assemble_smooth_clips", fake_assemble)

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 200
    assert [clip["clip_id"] for clip in response.json()["clips"]] == ["high-clip", "low-clip"]
    assert [clip["clip_id"] for clip in response.json()["sequence"]["clips"]] == ["high-clip", "low-clip"]


def test_export_timeline_writes_requested_format(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0, "fps": 30, "resolution": [1920, 1080]},
            "status": "ready",
        }
    )
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}

    response = client.post(f"/projects/{project_id}/export?format=edl")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "generated"
    assert body["file_path"].endswith("timeline.edl")
    assert "TITLE:" in Path(body["file_path"]).read_text()


def test_folder_export_uses_project_folder_name_for_handoff_titles(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "Bike Ride — 2026-10-10"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    api.projects[project_id]["videos"][0]["metadata"] = {
        "duration_sec": 10.0,
        "fps": 30,
        "resolution": [1920, 1080],
    }
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "DJI_0042.MP4",
            "file_name": "DJI_0042.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}
    title = "Bike Ride — 2026-10-10"

    edl_response = client.post(f"/projects/{project_id}/export?format=edl")
    fcpxml_response = client.post(f"/projects/{project_id}/export?format=fcpxml")
    resolve_response = client.post(f"/projects/{project_id}/export?format=resolve_xml")

    assert edl_response.status_code == 200
    assert fcpxml_response.status_code == 200
    assert resolve_response.status_code == 200
    edl = Path(edl_response.json()["file_path"]).read_text(encoding="utf-8")
    assert f"TITLE: {title}" in edl

    fcpxml = Path(fcpxml_response.json()["file_path"]).read_text(encoding="utf-8")
    assert_valid_fcpxml(fcpxml)
    fcpxml_root = ET.fromstring(fcpxml)
    event = fcpxml_root.find("./library/event")
    project = fcpxml_root.find("./library/event/project")
    assert event is not None and event.attrib["name"] == title
    assert project is not None and project.attrib["name"] == title

    resolve_xml = Path(resolve_response.json()["file_path"]).read_text(encoding="utf-8")
    resolve_root = ET.fromstring(resolve_xml)
    assert resolve_root.findtext("./sequence/name") == title


def test_export_folder_project_writes_inside_project_exports(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    source_video = project_folder / "DJI_0042.MP4"
    source_video.write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    api.projects[project_id]["videos"][0]["metadata"] = {
        "duration_sec": 10.0,
        "fps": 30,
        "resolution": [1920, 1080],
    }
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "DJI_0042.MP4",
            "file_name": "DJI_0042.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}

    response = client.post(f"/projects/{project_id}/export?format=fcpxml")

    assert response.status_code == 200
    body = response.json()
    export_path = Path(body["file_path"])
    assert export_path == project_folder / "exports" / "fcp" / "timeline.fcpxml"
    assert f'src="file://{quote(str(source_video.absolute()))}"' in export_path.read_text(encoding="utf-8")


def test_export_folder_project_resolve_xml_writes_davinci_timeline(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    api.projects[project_id]["videos"][0]["metadata"] = {
        "duration_sec": 10.0,
        "fps": 30,
        "resolution": [1920, 1080],
    }
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "DJI_0042.MP4",
            "file_name": "DJI_0042.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}

    response = client.post(f"/projects/{project_id}/export?format=resolve_xml")

    assert response.status_code == 200
    body = response.json()
    export_path = Path(body["file_path"])
    assert export_path == project_folder / "exports" / "davinci" / "timeline.xml"
    content = export_path.read_text(encoding="utf-8")
    assert '<xmeml version="5">' in content
    assert f"<pathurl>file://localhost{quote(str((project_folder / 'DJI_0042.MP4').absolute()))}</pathurl>" in content


def test_export_folder_project_requires_overwrite_flag_for_existing_export(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    api.projects[project_id]["videos"][0]["metadata"] = {
        "duration_sec": 10.0,
        "fps": 30,
        "resolution": [1920, 1080],
    }
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "DJI_0042.MP4",
            "file_name": "DJI_0042.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}
    first = client.post(f"/projects/{project_id}/export?format=edl")

    blocked = client.post(f"/projects/{project_id}/export?format=edl")
    overwritten = client.post(f"/projects/{project_id}/export?format=edl&overwrite=true")

    assert first.status_code == 200
    assert blocked.status_code == 409
    assert "already exists" in blocked.json()["detail"]
    assert overwritten.status_code == 200


def test_analyze_pi_agent_harness_returns_enhanced_clips(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")],
    )
    monkeypatch.setattr(
        api,
        "score_samples_rule_based",
        lambda samples: [
            FrameScore(
                timestamp=0,
                frame_path="/tmp/0.jpg",
                motion_stability=8,
                smoothness_score=8,
                sharpness_score=8,
                exposure_score=8,
                contrast_score=8,
                overall_score=8,
                blur_score=8,
                brightness=0.5,
                contrast=0.5,
            )
        ],
    )
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[
                ClipSuggestion(
                    clip_id="clip-1",
                    file_id=file_id,
                    file_name=file_name,
                    start_sec=0,
                    end_sec=3,
                    duration_sec=3,
                    smoothness_score=8,
                    visual_interest_score=0,
                    overall_score=8,
                    ai_reason="Stable 8.0/10",
                )
            ],
            sequence=TimelineSequence(total_duration_sec=3, clips=["clip-1"]),
        ),
    )

    from src.ai_scoring import ScoringOutcome

    def fake_enhance(engine, result, frames, **kwargs):
        enhanced = result.model_copy(
            update={
                "clips": [
                    result.clips[0].model_copy(
                        update={
                            "visual_interest_score": 9.0,
                            "overall_score": 8.3,
                            "ai_reason": "Stable 8.0/10 | AI: great composition",
                        }
                    )
                ],
                "metadata": {"model_used": "gpt-5.4-mini", "local": False, "used_ai": True, "clips_enhanced": 1, "clips_total": 1},
                "harness_id": "pi_agent",
            }
        )
        return ScoringOutcome(enhanced, True, None, 1, 0)

    monkeypatch.setattr("src.api.analysis_service.enhance_clips", fake_enhance)
    api.projects[project_id]["cloud_ai_consent"] = True

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "pi_agent", "preferences": {}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "complete"
    assert body["harness_id"] == "pi_agent"
    assert body["selected_harness"] == "pi_agent"
    assert body["effective_harness"] == "pi_agent"
    assert body["clips"][0]["clip_id"] == "clip-1"
    assert body["metadata"]["model_used"] == "gpt-5.4-mini"
    assert body["metadata"]["local"] is False
    assert body["metadata"]["used_ai"] is True
    assert "warning" not in body["metadata"]
    assert api.projects[project_id]["selected_harness"] == "pi_agent"
    assert api.projects[project_id]["harness_id"] == "pi_agent"


def test_analyze_pi_agent_fallback_when_cli_unavailable(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")],
    )
    monkeypatch.setattr(
        api,
        "score_samples_rule_based",
        lambda samples: [
            FrameScore(
                timestamp=0,
                frame_path="/tmp/0.jpg",
                motion_stability=8,
                smoothness_score=8,
                sharpness_score=8,
                exposure_score=8,
                contrast_score=8,
                overall_score=8,
                blur_score=8,
                brightness=0.5,
                contrast=0.5,
            )
        ],
    )
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[
                ClipSuggestion(
                    clip_id="clip-1",
                    file_id=file_id,
                    file_name=file_name,
                    start_sec=0,
                    end_sec=3,
                    duration_sec=3,
                    smoothness_score=8,
                    visual_interest_score=0,
                    overall_score=8,
                    ai_reason="Stable 8.0/10",
                )
            ],
            sequence=TimelineSequence(total_duration_sec=3, clips=["clip-1"]),
        ),
    )

    from src.ai_engines.messages import make_failure
    from src.ai_scoring import ScoringOutcome

    def fake_enhance(engine, result, frames, **kwargs):
        return ScoringOutcome(result, False, make_failure("engine_error", "chatgpt"), 0, 1)

    monkeypatch.setattr("src.api.analysis_service.enhance_clips", fake_enhance)
    api.projects[project_id]["cloud_ai_consent"] = True

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "pi_agent", "preferences": {}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "complete"
    assert body["harness_id"] == "pi_agent"
    assert body["selected_harness"] == "pi_agent"
    assert body["effective_harness"] == "manual"
    assert body["clips"][0]["overall_score"] == 8
    assert body["metadata"]["used_ai"] is False
    assert body["metadata"]["failure"]["kind"] == "engine_error"
    assert body["metadata"]["clips_left"] == 1
    assert api.projects[project_id]["harness_id"] == "manual"
    assert api.projects[project_id]["selected_harness"] == "pi_agent"

    rederived = client.post(f"/projects/{project_id}/clips/rederive", json={})

    assert rederived.status_code == 200
    assert rederived.json()["harness_id"] == "manual"
    assert rederived.json()["selected_harness"] == "pi_agent"
    assert rederived.json()["effective_harness"] == "manual"


def _prepare_batched_ai_project(monkeypatch, tmp_path):
    api.projects.clear()
    client, project_id, _ = create_folder_project_with_video(tmp_path, filename="DJI_0001.MP4")
    project = api.projects[project_id]
    project["selected_harness"] = "pi_agent"
    project["cloud_ai_consent"] = True
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **_kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda _path: [])

    saved_samples = []

    def extract(**kwargs):
        frames_dir = Path(kwargs["frames_dir"])
        frames_dir.mkdir(parents=True, exist_ok=True)
        samples = []
        for index in range(6):
            path = frames_dir / f"frame-{index}.jpg"
            path.write_bytes(f"frame-{index}".encode())
            sample = FrameSample(timestamp=index * 10 + 1, frame_path=str(path))
            samples.append(sample)
            saved_samples.append(sample)
        return samples

    monkeypatch.setattr(api, "extract_frames", extract)
    monkeypatch.setattr(api, "score_samples_rule_based", lambda _samples: [
        scored_frame(sample.timestamp).model_copy(update={"frame_path": sample.frame_path})
        for sample in saved_samples
    ])

    def assemble(file_id, file_name, **_kwargs):
        clips = [ClipSuggestion(
            clip_id=f"clip-{index}", file_id=file_id, file_name=file_name,
            start_sec=index * 10, end_sec=index * 10 + 3, duration_sec=3,
            smoothness_score=8, visual_interest_score=0, overall_score=8,
            ai_reason="Stable 8.0/10",
        ) for index in range(6)]
        return AssemblyResult(
            clips=clips,
            sequence=TimelineSequence(total_duration_sec=18, clips=[clip.clip_id for clip in clips]),
        )

    monkeypatch.setattr(api, "assemble_smooth_clips", assemble)
    return client, project_id


def test_analyze_records_ai_failure_and_reopen(monkeypatch, tmp_path):
    client, project_id = _prepare_batched_ai_project(monkeypatch, tmp_path)
    bin_path, _log = fake_engine(tmp_path / "initial", scenario="usage_limit")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(bin_path), "openai-codex", "fake"))

    response = client.post(f"/projects/{project_id}/analyze", json={
        "project_id": project_id, "harness_id": "pi_agent", "preferences": {},
    })

    assert response.status_code == 200
    body = response.json()
    assert body["metadata"]["per_video"][0]["failure"]["kind"] == "usage_limit"
    assert body["effective_harness"] == "manual"
    reopened = client.post("/projects/from-folder", json={
        "folder_path": api.projects[project_id]["project_folder"],
    })
    assert reopened.status_code == 200
    assert reopened.json()["metadata"] == body["metadata"]


def test_ai_scoring_resume_scores_only_uncached_clips(monkeypatch, tmp_path):
    client, project_id = _prepare_batched_ai_project(monkeypatch, tmp_path)
    first_bin, first_log = fake_engine(tmp_path / "initial", scenario="ok,usage_limit")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(first_bin), "openai-codex", "fake"))
    response = client.post(f"/projects/{project_id}/analyze", json={
        "project_id": project_id, "harness_id": "pi_agent", "preferences": {},
    })
    assert response.status_code == 200
    assert first_log.exists(), response.json().get("metadata")
    assert len(first_log.read_text().splitlines()) == 2

    resume_bin, resume_log = fake_engine(tmp_path / "resume", scenario="ok")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(resume_bin), "openai-codex", "fake"))

    def unexpected(**_kwargs):
        raise AssertionError("resume must use saved analysis data")

    monkeypatch.setattr(api, "run_vidstabdetect", unexpected)
    monkeypatch.setattr(api, "extract_frames", unexpected)
    resumed = client.post(f"/projects/{project_id}/ai-scoring/resume")

    assert resumed.status_code == 200
    assert resumed.json()["effective_harness"] == "pi_agent"
    assert resumed.json()["metadata"]["clips_left"] == 0
    records = [json.loads(line) for line in resume_log.read_text().splitlines()]
    assert len(records) == 1
    assert len(records[0]["opened"]) == 1
    assert any("clip-1-frame-1.jpg" in arg for arg in records[0]["argv"])
    assert api.projects[project_id]["analysis_progress"]["phase"] == "complete"


def test_ai_scoring_resume_requires_project_ai_permission_for_manual_selection(monkeypatch, tmp_path):
    client, project_id = _prepare_batched_ai_project(monkeypatch, tmp_path)
    project = api.projects[project_id]
    project["ai_scoring"] = {"failure": {"kind": "usage_limit"}, "clips_left": 1, "per_video": []}
    project["selected_harness"] = "manual"
    project["cloud_ai_consent"] = False
    bin_path, log_path = fake_engine(tmp_path / "resume", scenario="ok")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(bin_path), "openai-codex", "fake"))

    response = client.post(f"/projects/{project_id}/ai-scoring/resume")

    assert response.status_code == 403
    assert response.json()["detail"] == "AI is off for this project. Turn it on in Settings › AI."
    assert not log_path.exists()


def test_ai_scoring_resume_rejects_existing_analysis_progress(monkeypatch, tmp_path):
    client, project_id = _prepare_batched_ai_project(monkeypatch, tmp_path)
    api.projects[project_id]["ai_scoring"] = {"failure": {"kind": "usage_limit"}, "clips_left": 1}
    api.projects[project_id]["analysis_progress"] = {"phase": "analyzing"}

    response = client.post(f"/projects/{project_id}/ai-scoring/resume")

    assert response.status_code == 409
    assert response.json()["detail"] == "Analysis already in progress for this project"


def test_rederive_clips_changes_effective_harness_without_changing_selected(monkeypatch, tmp_path):
    client, project_id, _source_video = create_folder_project_with_video(tmp_path)
    api.projects[project_id]["selected_harness"] = "pi_agent"
    api.projects[project_id]["harness_id"] = "pi_agent"
    api.projects[project_id]["frame_scores"] = {
        "per_file": {
            "DJI_0042.MP4": {
                "frames": [],
                "scene_bounds": {},
            }
        }
    }
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[],
            sequence=TimelineSequence(total_duration_sec=0, clips=[]),
        ),
    )

    response = client.post(f"/projects/{project_id}/clips/rederive", json={})

    assert response.status_code == 200
    assert response.json()["selected_harness"] == "pi_agent"
    assert response.json()["effective_harness"] == "manual"
    assert api.projects[project_id]["selected_harness"] == "pi_agent"
    assert api.projects[project_id]["harness_id"] == "manual"


def test_reopen_folder_project_restores_selected_and_effective_harness(monkeypatch, tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]

    analyze_folder_project_with_one_clip(monkeypatch, client, project_folder, project_id)
    selected = client.put(
        f"/projects/{project_id}/selected-harness",
        json={"harness_id": "pi_agent"},
    )
    assert selected.status_code == 200
    api.projects[project_id]["harness_id"] = "pi_agent"
    rederived = client.post(f"/projects/{project_id}/clips/rederive", json={})
    assert rederived.status_code == 200

    api.projects.clear()
    reopened = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()

    assert reopened["selected_harness"] == "pi_agent"
    assert reopened["effective_harness"] == "manual"
    reopened_project = api.projects[reopened["project_id"]]
    assert reopened_project["selected_harness"] == "pi_agent"
    assert reopened_project["harness_id"] == "manual"


def test_reopen_folder_project_saved_with_removed_local_qwen_harness_resolves_to_manual(tmp_path):
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    client.post("/projects/from-folder", json={"folder_path": str(project_folder)})
    manifest_path = project_folder / "clipassembler" / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["harness"] = "local_qwen"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    api.projects.clear()
    response = client.post("/projects/from-folder", json={"folder_path": str(project_folder)})

    assert response.status_code == 200
    body = response.json()
    assert body["selected_harness"] == "manual"
    assert body["project"]["harness"] == "manual"
    assert api.projects[body["project_id"]]["selected_harness"] == "manual"


def test_update_timeline_replaces_order_and_trims(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration_sec": 5.0,
            "overall_score": 8,
        },
        {
            "clip_id": "clip-2",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 10.0,
            "end_sec": 14.0,
            "duration_sec": 4.0,
            "overall_score": 7,
        },
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1", "clip-2"], "total_duration_sec": 9.0}

    response = client.put(
        f"/projects/{project_id}/timeline",
        json={
            "clips": [
                {"clip_id": "clip-2", "start_sec": 11.0, "end_sec": 13.5, "included": True},
                {"clip_id": "clip-1", "start_sec": 1.0, "end_sec": 4.0, "included": True},
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [clip["clip_id"] for clip in body["clips"]] == ["clip-2", "clip-1"]
    assert body["clips"][0]["duration_sec"] == 2.5
    assert body["clips"][1]["duration_sec"] == 3.0
    assert body["total_duration_sec"] == 5.5


def test_regenerate_draft_uses_requested_profile(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 20.0,
            "duration_sec": 20.0,
            "overall_score": 9,
        }
    ]

    response = client.post(
        f"/projects/{project_id}/draft",
        json={"profile": "short_social", "target_duration_sec": 30},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "short_social"
    assert body["timeline"]["clips"][0]["duration_sec"] == 7


def test_regenerate_draft_accepts_a_format(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 20.0,
            "duration_sec": 20.0,
            "overall_score": 9,
        }
    ]

    response = client.post(f"/projects/{project_id}/draft", json={"format": "short"})

    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "short_social"
    assert body["format"] == "short"
    assert body["timeline"]["profile"] == "short_social"
    assert body["timeline"]["total_duration_sec"] <= 60


def test_regenerate_draft_rejects_unknown_format(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 20.0,
            "duration_sec": 20.0,
            "overall_score": 9,
        }
    ]

    response = client.post(f"/projects/{project_id}/draft", json={"format": "giant"})

    assert response.status_code == 422
    # Framework-level validation error (same shape as an invalid `profile`),
    # not a silent fallback to a default format.
    assert response.json()["detail"][0]["loc"][-1] == "format"


def test_regenerate_draft_requires_format_or_profile(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 20.0,
            "duration_sec": 20.0,
            "overall_score": 9,
        }
    ]

    response = client.post(f"/projects/{project_id}/draft", json={})

    assert response.status_code == 422


def analyze_folder_project_with_two_scenes(monkeypatch, tmp_path):
    for existing_project_id in list(api.projects):
        api._timeline_lifecycle.invalidate(existing_project_id)
    monkeypatch.setattr(
        api,
        "probe_video",
        lambda path: VideoMetadata(
            file_id=path.name,
            file_path=str(path),
            file_name=path.name,
            duration_sec=160.0,
            fps=30,
            resolution=[1920, 1080],
            codec="h264",
        ),
    )
    client, project_id, source_video = create_folder_project_with_video(tmp_path)
    stub_expensive_analysis(
        monkeypatch,
        [
            scored_frame(float(second), smoothness=9.0 - scene / 10, scene_id=scene + 1)
            for scene in range(2)
            for second in range(scene * 40, scene * 40 + 26)
        ],
    )
    # Two 25 s candidates: Medium is recommended, and Long's 22 s cut trims one.
    response = client.post(
        f"/projects/{project_id}/analyze",
        json={
            "project_id": project_id,
            "harness_id": "manual",
            "preferences": {"max_clip_duration_sec": 25},
        },
    )
    assert response.status_code == 200
    first_clip_id = api.projects[project_id]["clips"][0]["clip_id"]
    assert _op(client, project_id, "include", clip_id=first_clip_id).status_code == 200
    return client, project_id, source_video.parent


def draft_items(document):
    return [
        (item["source_clip_id"], item["start_sec"], item["end_sec"], item["speed"])
        for item in document["items"]
    ]


def test_draft_format_switch_replaces_saved_timeline_document(monkeypatch, tmp_path):
    client, project_id, _folder = analyze_folder_project_with_two_scenes(monkeypatch, tmp_path)
    before = client.get(f"/projects/{project_id}/timeline/document").json()["document"]

    response = client.post(f"/projects/{project_id}/draft", json={"format": "long"})

    assert response.status_code == 200
    draft = response.json()["timeline"]
    document = client.get(f"/projects/{project_id}/timeline/document").json()["document"]
    assert document["profile"] == "long_scenic"
    assert document["target_duration_sec"] == 480
    assert draft_items(document) == [
        (clip["clip_id"], clip["start_sec"], clip["end_sec"], 1.0) for clip in draft["clips"]
    ]
    assert [clip["duration_sec"] for clip in draft["clips"]] == [25, 22]
    undone = client.post(f"/projects/{project_id}/timeline/undo").json()["document"]
    assert undone["items"] == before["items"]
    assert (undone["profile"], undone["target_duration_sec"]) == (
        before["profile"],
        before["target_duration_sec"],
    )


def test_draft_format_switch_survives_reload(monkeypatch, tmp_path):
    client, project_id, folder = analyze_folder_project_with_two_scenes(monkeypatch, tmp_path)
    draft = client.post(f"/projects/{project_id}/draft", json={"format": "long"}).json()["timeline"]

    api._timeline_lifecycle.invalidate(project_id)
    api.projects.clear()
    reopened_id = client.post("/projects/from-folder", json={"folder_path": str(folder)}).json()[
        "project_id"
    ]

    document = client.get(f"/projects/{reopened_id}/timeline/document").json()["document"]
    assert document["profile"] == "long_scenic"
    assert document["target_duration_sec"] == 480
    assert draft_items(document) == [
        (clip["clip_id"], clip["start_sec"], clip["end_sec"], 1.0) for clip in draft["clips"]
    ]


def test_draft_format_switch_works_when_the_source_video_could_not_be_probed(monkeypatch, tmp_path):
    client, project_id, source_video = create_folder_project_with_video(tmp_path)
    analyze_folder_project_with_one_clip(monkeypatch, client, source_video.parent, project_id)
    assert api.projects[project_id]["videos"][0]["metadata"] is None

    response = client.post(f"/projects/{project_id}/draft", json={"format": "short"})

    assert response.status_code == 200
    document = client.get(f"/projects/{project_id}/timeline/document").json()["document"]
    assert [item["source_clip_id"] for item in document["items"]] == ["clip-1"]


def test_regenerate_draft_rejects_a_non_positive_target_duration(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 20.0,
            "duration_sec": 20.0,
            "overall_score": 9,
        }
    ]

    response = client.post(
        f"/projects/{project_id}/draft",
        json={"profile": "short_social", "target_duration_sec": 0},
    )

    assert response.status_code == 422


def test_update_timeline_rejects_unknown_clip_id(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration_sec": 5.0,
            "overall_score": 8,
        }
    ]

    response = client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "missing", "start_sec": 0.0, "end_sec": 2.0, "included": True}]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Unknown clip_id: missing"


def test_update_timeline_rejects_duplicate_clip_ids(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration_sec": 5.0,
            "overall_score": 8,
        }
    ]

    response = client.put(
        f"/projects/{project_id}/timeline",
        json={
            "clips": [
                {"clip_id": "clip-1", "start_sec": 0.5, "end_sec": 2.0, "included": True},
                {"clip_id": "clip-1", "start_sec": 2.0, "end_sec": 4.0, "included": True},
            ]
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Duplicate clip_id: clip-1"


def test_update_timeline_rejects_invalid_trim_range(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration_sec": 5.0,
            "overall_score": 8,
        }
    ]

    response = client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 2.0, "end_sec": 2.0, "included": True}]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Timeline clip must satisfy start_sec < end_sec for clip-1"


def test_update_timeline_rejects_missing_project(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)

    response = client.put(
        "/projects/missing/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 0.0, "end_sec": 1.0, "included": True}]},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found"


def test_update_timeline_rejects_clip_trim_outside_original_bounds(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 3.0,
            "end_sec": 5.0,
            "duration_sec": 2.0,
            "overall_score": 8,
        }
    ]

    response = client.put(
        f"/projects/{project_id}/timeline",
        json={"clips": [{"clip_id": "clip-1", "start_sec": 2.5, "end_sec": 4.0, "included": True}]},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Timeline trim is outside original clip bounds for clip-1"


def test_export_uses_updated_timeline_order_and_trimmed_timings(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 20.0, "fps": 30, "resolution": [1920, 1080]},
            "status": "ready",
        }
    )
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration_sec": 5.0,
            "overall_score": 8,
        },
        {
            "clip_id": "clip-2",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 10.0,
            "end_sec": 14.0,
            "duration_sec": 4.0,
            "overall_score": 7,
        },
    ]
    api.projects[project_id]["timeline"] = {
        "clips": [
            {"clip_id": "clip-2", "start_sec": 11.0, "end_sec": 13.5, "duration_sec": 2.5, "included": True},
            {"clip_id": "clip-1", "start_sec": 1.0, "end_sec": 4.0, "duration_sec": 3.0, "included": True},
        ],
        "total_duration_sec": 5.5,
    }

    response = client.post(f"/projects/{project_id}/export?format=edl")

    assert response.status_code == 200
    body = response.json()
    assert body["clip_count"] == 2
    assert body["total_duration_sec"] == 5.5
    edl = Path(body["file_path"]).read_text()
    assert "00:00:11:00 00:00:13:15 00:00:00:00 00:00:02:15" in edl
    assert "00:00:01:00 00:00:04:00 00:00:02:15 00:00:05:15" in edl


def test_export_timeline_keeps_present_but_empty_edited_timeline_empty(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0, "fps": 30, "resolution": [1920, 1080]},
            "status": "ready",
        }
    )
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 0,
            "end_sec": 3,
            "duration_sec": 3,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": [], "total_duration_sec": 0}

    response = client.post(f"/projects/{project_id}/export?format=edl")

    assert response.status_code == 200
    body = response.json()
    assert body["clip_count"] == 0
    assert body["total_duration_sec"] == 0
    assert Path(body["file_path"]).read_text() == "TITLE: AI Clip Assembler\nFCM: NON-DROP FRAME\n"


def test_export_empty_timeline_document_does_not_fall_back_to_legacy_clips(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    item_id = _op(client, project_id, "include", clip_id="clip-1").json()["document"]["items"][0]["item_id"]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 3}
    assert _op(client, project_id, "remove_item", item_id=item_id).status_code == 200
    assert api.get_timeline_controller(project_id).document.items == []

    empty_warning = "The Timeline is empty, so this export has no clips."
    for export_format in ("fcpxml", "resolve_xml", "edl"):
        response = client.post(f"/projects/{project_id}/export?format={export_format}")

        assert response.status_code == 200
        body = response.json()
        assert body["clip_count"] == 0
        assert empty_warning in body["warnings"]


def test_export_timeline_uses_source_fps_for_edl_timecode(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0, "fps": 59.94, "resolution": [1920, 1080]},
            "status": "ready",
        }
    )
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1",
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "start_sec": 1,
            "end_sec": 2,
            "duration_sec": 1,
            "overall_score": 8,
        }
    ]
    api.projects[project_id]["timeline"] = {"clips": ["clip-1"], "total_duration_sec": 1}

    response = client.post(f"/projects/{project_id}/export?format=edl")

    assert response.status_code == 200
    assert "00:00:01:00 00:00:02:00 00:00:00:00 00:00:01:00" in Path(response.json()["file_path"]).read_text()


def test_list_harnesses_shows_pi_agent_enabled():
    client = TestClient(api.app)
    response = client.get("/harnesses")
    assert response.status_code == 200
    harnesses = {h["id"]: h for h in response.json()["harnesses"]}
    assert harnesses["manual"]["enabled"] is True
    assert harnesses["pi_agent"]["enabled"] is True
    assert "local_qwen" not in harnesses


def _project_with_one_video(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": 10.0},
            "status": "ready",
        }
    )
    return client, project_id


def test_analysis_status_is_idle_before_analyze(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)

    response = client.get(f"/projects/{project_id}/analyze/status")

    assert response.status_code == 200
    assert response.json() == {"phase": "idle"}


def test_analysis_status_includes_message_and_elapsed_time(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)
    api.projects[project_id]["analysis_progress"] = {
        "phase": "analyzing",
        "step": "motion_analysis",
        "message": "Running motion analysis",
        "started_at": 100.0,
        "updated_at": 100.0,
    }
    monkeypatch.setattr(api.time, "time", lambda: 104.25)

    response = client.get(f"/projects/{project_id}/analyze/status")

    assert response.status_code == 200
    body = response.json()
    assert body["message"] == "Running motion analysis"
    assert body["elapsed_sec"] == 4.25
    assert body["updated_at"] == 100.0


def test_analysis_status_complete_after_successful_analyze(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(api, "extract_frames", lambda **kwargs: [])
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: [])
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[], sequence=TimelineSequence(total_duration_sec=0, clips=[])
        ),
    )

    analyze = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )
    status = client.get(f"/projects/{project_id}/analyze/status")

    assert analyze.status_code == 200
    body = status.json()
    assert body["phase"] == "complete"
    assert body["video_index"] == 1
    assert body["video_total"] == 1
    assert body["file_name"] == "DJI_0001.MP4"
    assert body["error"] is None
    assert body["timings"] == analyze.json()["timings"]
    assert body["timings"]["pipeline_total_sec"] >= 0
    timing = body["timings"]["per_video"][0]
    assert timing["file_name"] == "DJI_0001.MP4"
    for key in [
        "motion_analysis_sec",
        "frame_extraction_sec",
        "scene_detection_sec",
        "assembly_sec",
        "ai_scoring_sec",
        "video_total_sec",
    ]:
        assert timing[key] >= 0
    assert timing["ai_scoring_sec"] == 0.0


def test_analysis_response_and_status_include_motion_degradation_notice(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)
    monkeypatch.setattr(
        api,
        "_motion_analysis_capability",
        SimpleNamespace(available=False, reason="ffmpeg lacks vidstabdetect"),
    )
    monkeypatch.setattr(
        api,
        "run_vidstabdetect",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("should skip vidstab")),
    )
    monkeypatch.setattr(api, "detect_scenes", lambda video_path: [])
    monkeypatch.setattr(api, "extract_frames", lambda **kwargs: [FrameSample(timestamp=0, frame_path="/tmp/0.jpg")])
    monkeypatch.setattr(api, "score_samples_rule_based", lambda samples: [scored_frame(0)])
    monkeypatch.setattr(
        api,
        "assemble_smooth_clips",
        lambda file_id, file_name, frames, preferences, **_kwargs: AssemblyResult(
            clips=[], sequence=TimelineSequence(total_duration_sec=0, clips=[])
        ),
    )

    analyze = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )
    status = client.get(f"/projects/{project_id}/analyze/status")

    assert analyze.status_code == 200
    notice = {
        "code": "motion_analysis_unavailable",
        "level": "warning",
        "message": "Motion-stability analysis was skipped because ffmpeg lacks vidstabdetect.",
    }
    assert analyze.json()["notices"] == [notice]
    assert status.json()["notices"] == [notice]
    assert status.json()["timings"]["per_video"][0]["motion_analysis_skipped"] is True


def test_analysis_status_error_after_failed_analyze(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "run_vidstabdetect", lambda **kwargs: None)
    monkeypatch.setattr(
        api,
        "extract_frames",
        lambda **kwargs: (_ for _ in ()).throw(FFmpegUnavailableError("ffmpeg missing")),
    )

    analyze = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )
    status = client.get(f"/projects/{project_id}/analyze/status")

    assert analyze.status_code == 503
    body = status.json()
    assert body["phase"] == "error"
    assert body["error"] == "ffmpeg missing"


def test_analyze_returns_409_when_analysis_already_in_progress(monkeypatch, tmp_path):
    client, project_id = _project_with_one_video(monkeypatch, tmp_path)
    api.projects[project_id]["analysis_progress"] = {"phase": "analyzing"}

    response = client.post(
        f"/projects/{project_id}/analyze",
        json={"project_id": project_id, "harness_id": "manual", "preferences": {}},
    )

    assert response.status_code == 409


def test_analysis_status_returns_404_for_unknown_project():
    api.projects.clear()
    client = TestClient(api.app)
    response = client.get("/projects/nope/analyze/status")
    assert response.status_code == 404


# --- A2: Timeline operations core over HTTP + SSE ---------------------------


def _seed_analyzed_project(monkeypatch, tmp_path, *, duration=10.0):
    """A folderless project with one source video and two candidate clips."""
    for existing_project_id in list(api.projects):
        api._timeline_lifecycle.invalidate(existing_project_id)
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    project_id = client.post("/projects").json()["project_id"]
    api.projects[project_id]["videos"].append(
        {
            "file_id": "file-1",
            "file_name": "DJI_0001.MP4",
            "file_path": str(tmp_path / "DJI_0001.MP4"),
            "metadata": {"duration_sec": duration, "fps": 30, "resolution": [1920, 1080]},
            "status": "ready",
        }
    )
    api.projects[project_id]["clips"] = [
        {
            "clip_id": "clip-1", "file_id": "file-1", "file_name": "DJI_0001.MP4",
            "start_sec": 1.0, "end_sec": 4.0, "duration_sec": 3.0, "overall_score": 8,
        },
        {
            "clip_id": "clip-2", "file_id": "file-1", "file_name": "DJI_0001.MP4",
            "start_sec": 5.0, "end_sec": 7.0, "duration_sec": 2.0, "overall_score": 7,
        },
    ]
    return client, project_id


def _op(client, project_id, operation, **args):
    return client.post(
        f"/projects/{project_id}/timeline/op",
        json={"operation": operation, "args": args},
    )


def test_timeline_op_include_seeds_item_from_candidate(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    response = _op(client, project_id, "include", clip_id="clip-1")
    assert response.status_code == 200
    document = response.json()["document"]
    assert len(document["items"]) == 1
    item = document["items"][0]
    assert item["source_clip_id"] == "clip-1"
    assert (item["start_sec"], item["end_sec"]) == (1.0, 4.0)


def test_timeline_endpoints_return_enriched_snapshots(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)

    fetched = client.get(f"/projects/{project_id}/timeline/document").json()
    applied = _op(client, project_id, "include", clip_id="clip-1").json()
    undone = client.post(f"/projects/{project_id}/timeline/undo").json()
    redone = client.post(f"/projects/{project_id}/timeline/redo").json()

    for snapshot in (fetched, applied, undone, redone):
        assert snapshot["sequence_fingerprint"] == sequence_fingerprint(
            snapshot["document"]["items"]
        )
        assert len(snapshot["review_context_fingerprint"]) == 64


def test_timeline_stale_expected_revision_returns_409_current_snapshot(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")

    response = client.post(
        f"/projects/{project_id}/timeline/op",
        json={
            "operation": "include",
            "args": {"clip_id": "clip-2"},
            "expected_revision": 0,
        },
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["expected_revision"] == 0
    assert detail["current_revision"] == 1
    assert detail["current_snapshot"]["document"]["revision"] == 1


def test_timeline_op_set_bounds_clamps_to_source_duration(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path, duration=10.0)
    item_id = _op(client, project_id, "include", clip_id="clip-1").json()["document"]["items"][0]["item_id"]
    response = _op(client, project_id, "set_bounds", item_id=item_id, start_sec=-5.0, end_sec=100.0)
    item = response.json()["document"]["items"][0]
    assert (item["start_sec"], item["end_sec"]) == (0.0, 10.0)


def test_timeline_op_undo_and_redo(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    _op(client, project_id, "include", clip_id="clip-2")
    assert len(client.get(f"/projects/{project_id}/timeline/document").json()["document"]["items"]) == 2

    undo = client.post(f"/projects/{project_id}/timeline/undo")
    assert undo.status_code == 200
    assert len(undo.json()["document"]["items"]) == 1

    redo = client.post(f"/projects/{project_id}/timeline/redo")
    assert redo.status_code == 200
    assert len(redo.json()["document"]["items"]) == 2


def test_timeline_undo_with_stale_expected_revision_returns_409_and_keeps_document(
    monkeypatch, tmp_path
):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    _op(client, project_id, "include", clip_id="clip-2")

    response = client.post(
        f"/projects/{project_id}/timeline/undo", json={"expected_revision": 1}
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["expected_revision"] == 1
    assert detail["current_revision"] == 2
    assert detail["current_snapshot"]["document"]["revision"] == 2
    document = client.get(f"/projects/{project_id}/timeline/document").json()["document"]
    assert (document["revision"], len(document["items"])) == (2, 2)


def test_timeline_undo_with_current_expected_revision_undoes(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    _op(client, project_id, "include", clip_id="clip-2")

    response = client.post(
        f"/projects/{project_id}/timeline/undo", json={"expected_revision": 2}
    )

    assert response.status_code == 200
    document = response.json()["document"]
    assert (document["revision"], len(document["items"])) == (3, 1)


def test_timeline_op_split_and_set_speed(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    item_id = _op(client, project_id, "include", clip_id="clip-1").json()["document"]["items"][0]["item_id"]
    _op(client, project_id, "set_speed", item_id=item_id, speed=2.0)
    document = _op(client, project_id, "split_item", item_id=item_id, at_sec=2.5).json()["document"]
    assert len(document["items"]) == 2
    assert all(i["speed"] == 2.0 for i in document["items"])


def test_timeline_op_invalid_returns_422(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    assert _op(client, project_id, "remove_item", item_id="nope").status_code == 422
    assert _op(client, project_id, "frobnicate").status_code == 422


def test_timeline_op_unknown_project_returns_404(monkeypatch, tmp_path):
    client, _ = _seed_analyzed_project(monkeypatch, tmp_path)
    assert _op(client, "missing-project", "include", clip_id="clip-1").status_code == 404


@pytest.mark.asyncio
async def test_timeline_events_endpoint_returns_sse_stream(monkeypatch, tmp_path):
    # Call the handler directly: a live HTTP stream would block on the
    # never-ending event generator. Event *emission* is covered in
    # test_timeline_service.py; here we assert the endpoint is wired as SSE.
    _seed_analyzed_project(monkeypatch, tmp_path)
    project_id = next(iter(api.projects))
    response = await api.timeline_events(project_id)
    assert response.media_type == "text/event-stream"


def test_export_reflects_timeline_document_speed_and_transform(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    item_id = _op(client, project_id, "include", clip_id="clip-1").json()["document"]["items"][0]["item_id"]
    _op(client, project_id, "set_speed", item_id=item_id, speed=0.5)
    _op(client, project_id, "set_transform", item_id=item_id, transform={"scale": 1.5, "x": 0.1, "y": 0.0})

    resolve = client.post(f"/projects/{project_id}/export?format=resolve_xml")
    assert resolve.status_code == 200
    assert "Basic Motion" in Path(resolve.json()["file_path"]).read_text()

    edl = client.post(f"/projects/{project_id}/export?format=edl")
    assert edl.status_code == 200
    assert edl.json()["warnings"], "EDL export should warn that speed/transform were flattened"


def test_mcp_endpoint_lists_tools_and_applies_operation(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._mcp_server = None  # rebuild against this test's project registry

    listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed.status_code == 200
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert {"include", "split_item", "list_candidates", "get_frame_paths"} <= names

    called = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "include", "arguments": {"project_id": project_id, "clip_id": "clip-1"}},
        },
    )
    assert called.status_code == 200
    assert called.json()["result"].get("isError") is not True
    # The MCP edit went through the same core, so the HTTP document reflects it.
    document = client.get(f"/projects/{project_id}/timeline/document").json()["document"]
    assert [i["source_clip_id"] for i in document["items"]] == ["clip-1"]


def test_review_turn_proposes_then_accept_applies(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda context: {
            "message": "Accept the first clip.",
            "operations": [{"operation": "include", "args": {"clip_id": "clip-1"}}],
        },
    )

    turn = client.post(f"/projects/{project_id}/review/turn", json={"message": "make it good"})
    assert turn.status_code == 200
    body = turn.json()
    assert body["message"].startswith("Accept")
    proposal_id = body["proposal"]["proposal_id"]
    # Not applied yet.
    assert client.get(f"/projects/{project_id}/timeline/document").json()["document"]["items"] == []

    accepted = client.post(f"/projects/{project_id}/proposals/{proposal_id}/accept")
    assert accepted.status_code == 200
    assert [i["source_clip_id"] for i in accepted.json()["document"]["items"]] == ["clip-1"]


def test_excluded_clips_are_hidden_from_the_review_agent(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    seen_candidate_ids: list[str] = []

    def capture_agent(context):
        seen_candidate_ids.extend(c["clip_id"] for c in context["candidates"])
        return {"message": "ok", "operations": [], "versions": []}

    monkeypatch.setattr(api, "_review_agent", capture_agent)

    # Exclude clip-2 on the review board, then run a turn.
    _op(client, project_id, "exclude", clip_id="clip-2")
    turn = client.post(f"/projects/{project_id}/review/turn", json={"message": "propose a cut"})

    assert turn.status_code == 200
    assert "clip-1" in seen_candidate_ids
    assert "clip-2" not in seen_candidate_ids


def test_review_turn_uses_consented_agent_for_manual_selected_harness(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    api.projects[project_id]["cloud_ai_consent"] = True
    api.projects[project_id]["selected_harness"] = "manual"
    reply = '{"message": "The review agent is ready.", "operations": [], "versions": []}'
    bin_path, log_path = fake_engine(tmp_path / "fake", reply=reply)
    monkeypatch.setattr(
        api, "get_engine", lambda: PiEngine(str(bin_path), "openai-codex", "fake")
    )
    monkeypatch.setattr(api, "_review_agent", api._DEFAULT_ENGINE_AGENT)

    turn = client.post(f"/projects/{project_id}/review/turn", json={"message": "make it good"})

    assert turn.status_code == 200
    assert api.projects[project_id]["selected_harness"] == "manual"
    assert turn.json()["message"] == "The review agent is ready."
    assert turn.json()["proposal"] is None
    assert len(log_path.read_text().splitlines()) == 1


def test_review_turn_requires_consent_for_both_surfaces(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    api.projects[project_id]["cloud_ai_consent"] = False

    def cloud_agent_must_not_run(_context):
        raise AssertionError("default review agent must not run without cloud AI consent")

    monkeypatch.setattr(api, "_review_agent", api._DEFAULT_ENGINE_AGENT)
    monkeypatch.setattr(
        api, "get_engine", lambda: (_ for _ in ()).throw(AssertionError("engine must not run"))
    )

    turn = client.post(f"/projects/{project_id}/review/turn", json={"message": "make it good"})

    assert turn.status_code == 200
    assert turn.json()["message"] == "AI is off for this project. Turn it on in Settings › AI."
    assert turn.json()["proposal"] is None


def test_proposal_accept_is_atomic_and_rejects_stale_baseline(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda _context: {
            "message": "Add both.",
            "operations": [
                {"operation": "include", "args": {"clip_id": "clip-1"}},
                {"operation": "include", "args": {"clip_id": "clip-2"}},
            ],
        },
    )
    proposal = client.post(
        f"/projects/{project_id}/review/turn",
        json={"message": "Go", "client_message_id": "3b686ab6-e329-4cb7-bf2f-61398af50422"},
    ).json()["proposal"]
    _op(client, project_id, "include", clip_id="clip-2")

    response = client.post(
        f"/projects/{project_id}/proposals/{proposal['proposal_id']}/accept"
    )

    assert response.status_code == 409
    assert response.json()["detail"]["expected_revision"] == 0
    document = client.get(f"/projects/{project_id}/timeline/document").json()["document"]
    assert [item["source_clip_id"] for item in document["items"]] == ["clip-2"]


def test_review_turn_is_idempotent_by_client_message_id(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    calls = []
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda context: calls.append(context["user_message"])
        or {"message": "One reply.", "operations": []},
    )
    message_id = "af2d6684-c209-427f-a6f9-c24d314138ce"

    first = client.post(
        f"/projects/{project_id}/review/turn",
        json={"message": "Faster", "client_message_id": message_id},
    )
    second = client.post(
        f"/projects/{project_id}/review/turn",
        json={"message": "Faster", "client_message_id": message_id},
    )

    assert first.status_code == second.status_code == 200
    assert first.json()["agent_message"]["message_id"] == second.json()["agent_message"]["message_id"]
    assert [m["message_id"] for m in second.json()["session"]["messages"]].count(message_id) == 1
    assert second.json()["agent_message"]["reply_to_message_id"] == message_id
    assert calls == ["Faster"]


def test_review_turn_rejects_reusing_an_id_for_different_text(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda _context: {"message": "One reply.", "operations": []},
    )
    message_id = "9db7bdab-921c-4472-8288-a7b10e252fd1"
    client.post(
        f"/projects/{project_id}/review/turn",
        json={"message": "Faster", "client_message_id": message_id},
    )

    response = client.post(
        f"/projects/{project_id}/review/turn",
        json={"message": "Slower", "client_message_id": message_id},
    )

    assert response.status_code == 409
    assert "already used" in response.json()["detail"]


def test_review_turn_reject_leaves_timeline_unchanged(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda context: {
            "message": "Consider clip 2.",
            "operations": [{"operation": "include", "args": {"clip_id": "clip-2"}}],
        },
    )
    proposal_id = client.post(f"/projects/{project_id}/review/turn", json={"message": "?"}).json()["proposal"]["proposal_id"]

    rejected = client.post(f"/projects/{project_id}/proposals/{proposal_id}/reject")
    assert rejected.status_code == 200
    assert rejected.json()["proposal"]["status"] == "rejected"
    assert client.get(f"/projects/{project_id}/timeline/document").json()["document"]["items"] == []


def test_review_kickoff_runs_a_proactive_turn(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    seen = {}
    def agent(context):
        seen["user_message"] = context["user_message"]
        return {"message": "Welcome — here's my take.", "operations": []}
    monkeypatch.setattr(api, "_review_agent", agent)

    kicked = client.post(f"/projects/{project_id}/review/kickoff")
    assert kicked.status_code == 200
    assert kicked.json()["message"].startswith("Welcome")
    assert "Analysis just finished" in seen["user_message"]


def test_review_kickoff_stages_extracted_frames_for_engine(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    api.projects[project_id]["cloud_ai_consent"] = True
    project_samples = api.samples_dir(project_id)
    project_samples.mkdir(parents=True, exist_ok=True)
    frame_path = project_samples / "sample.jpg"
    frame_path.write_bytes(b"jpg")
    bin_path, log_path = fake_engine(tmp_path / "engine", reply='{"message":"Ready.","operations":[]}')
    engine = PiEngine(str(bin_path), "openai-codex", "fake")
    monkeypatch.setattr(api, "get_engine", lambda: engine)
    monkeypatch.setattr(api, "mcp_frame_paths", lambda _project_id, _clip_id: [str(frame_path)])

    response = client.post(f"/projects/{project_id}/review/kickoff")

    assert response.status_code == 200
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(records) == 1
    assert any("frame-01.jpg" in arg for arg in records[0]["argv"])


def test_review_kickoff_retries_failed_opening_turn_but_keeps_success_idempotent(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    api.projects[project_id]["cloud_ai_consent"] = True
    bin_path, log_path = fake_engine(tmp_path / "retry", scenario="usage_limit,ok")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(bin_path), "openai-codex", "fake"))

    first = client.post(f"/projects/{project_id}/review/kickoff")
    assert first.status_code == 200
    first_agent_message = first.json()["agent_message"]
    assert first_agent_message["payload"]["failure"]["kind"] == "usage_limit"

    second = client.post(f"/projects/{project_id}/review/kickoff")
    assert second.status_code == 200
    second_agent_message = second.json()["agent_message"]
    assert second_agent_message["message_id"] != first_agent_message["message_id"]
    assert second_agent_message["payload"].get("failure") is None

    third = client.post(f"/projects/{project_id}/review/kickoff")
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert third.status_code == 200
    assert third.json()["agent_message"]["message_id"] == second_agent_message["message_id"]
    assert len(records) == 2


def test_clear_review_session_starts_a_fresh_transcript(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    monkeypatch.setattr(
        api,
        "_review_agent",
        lambda context: {"message": "On it.", "operations": []},
    )

    client.post(f"/projects/{project_id}/review/turn", json={"message": "make it good"})
    before = client.get(f"/projects/{project_id}/review/session").json()
    assert len(before["messages"]) > 0

    cleared = client.delete(f"/projects/{project_id}/review/session")
    assert cleared.status_code == 200
    assert cleared.json()["messages"] == []
    assert cleared.json()["session_id"] != before["session_id"]

    after = client.get(f"/projects/{project_id}/review/session").json()
    assert after["messages"] == []


def test_clear_review_session_unknown_project_returns_404(monkeypatch, tmp_path):
    api.projects.clear()
    monkeypatch.setattr(api, "PROJECTS_DIR", tmp_path)
    client = TestClient(api.app)
    assert client.delete("/projects/missing/review/session").status_code == 404


def test_review_session_persists_across_folder_reopen_and_kickoff_is_idempotent(
    monkeypatch, tmp_path
):
    api.projects.clear()
    api._proposal_store = api.ProposalStore()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    first_project_id = client.post(
        "/projects/from-folder", json={"folder_path": str(project_folder)}
    ).json()["project_id"]
    calls = []

    def agent(context):
        calls.append(context["user_message"])
        return {"message": "Opening review.", "operations": []}

    monkeypatch.setattr(api, "_review_agent", agent)

    first = client.post(f"/projects/{first_project_id}/review/kickoff")
    second = client.post(f"/projects/{first_project_id}/review/kickoff")
    session = client.get(f"/projects/{first_project_id}/review/session")

    assert first.status_code == 200
    assert second.status_code == 200
    assert session.status_code == 200
    assert len(calls) == 1
    assert [(message["role"], message["text"]) for message in session.json()["messages"]] == [
        ("agent", "Opening review.")
    ]

    api.projects.clear()
    api._proposal_store = api.ProposalStore()
    second_project_id = client.post(
        "/projects/from-folder", json={"folder_path": str(project_folder)}
    ).json()["project_id"]
    restored = client.get(f"/projects/{second_project_id}/review/session")

    assert restored.status_code == 200
    assert restored.json()["messages"][0]["message_id"] == session.json()["messages"][0]["message_id"]


def test_review_turn_rejects_blank_message(monkeypatch, tmp_path):
    client, project_id, _source = create_folder_project_with_video(tmp_path)

    response = client.post(f"/projects/{project_id}/review/turn", json={"message": "  "})

    assert response.status_code == 422


# --- Review scripts (plan 034 S4) -------------------------------------------


def _script_project(monkeypatch, tmp_path):
    """An analyzed project with consent off and an agent that must never run."""
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    api.projects[project_id]["cloud_ai_consent"] = False

    def agent_must_not_run(_context):
        raise AssertionError("running a script must not call the review agent")

    monkeypatch.setattr(api, "_review_agent", agent_must_not_run)
    return client, project_id


def _run_script(client, project_id, source, **extra):
    return client.post(f"/projects/{project_id}/review/script", json={"source": source, **extra})


def _timeline_items(client, project_id):
    return client.get(f"/projects/{project_id}/timeline/document").json()["document"]["items"]


def test_editor_script_becomes_a_proposal_without_consent_or_an_agent_call(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)

    response = _run_script(client, project_id, 'timeline:add("clip-2")\ntimeline:add("clip-1")')

    assert response.status_code == 200
    body = response.json()
    message = body["message"]
    assert message["role"] == "editor"
    assert message["script"]["author"] == "editor"
    assert message["script"]["error"] is None
    assert message["script"]["operation_count"] == 2
    assert message["script"]["based_on_timeline_revision"] == 0
    assert body["proposal"]["status"] == "pending"
    assert body["proposal"]["summary"] == [
        "Add DJI_0001.MP4 5.0–7.0 s at the end",
        "Add DJI_0001.MP4 1.0–4.0 s at the end",
    ]
    assert (body["proposal"]["before_duration_sec"], body["proposal"]["after_duration_sec"]) == (0.0, 5.0)
    assert message["script"]["proposal_id"] == body["proposal"]["proposal_id"]
    assert message["proposal"]["proposal_id"] == body["proposal"]["proposal_id"]
    assert body["session"]["messages"][-1]["message_id"] == message["message_id"]
    assert _timeline_items(client, project_id) == []


def test_accepting_a_script_proposal_is_one_revision_and_one_undo(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    before = _timeline_items(client, project_id)
    run = _run_script(
        client,
        project_id,
        'local added = timeline:add("clip-2", 1)\n'
        "local a, b = timeline:item(2):split(2.5)\n"
        "b:set_speed(2)\n"
        "log(added:id()); log(a:id()); log(b:id())",
    ).json()
    dry_run_ids = run["message"]["script"]["log"]

    accepted = client.post(f"/projects/{project_id}/proposals/{run['proposal']['proposal_id']}/accept")

    assert accepted.status_code == 200
    document = accepted.json()["document"]
    assert document["revision"] == 2
    assert [(i["source_clip_id"], i["start_sec"], i["end_sec"], i["speed"]) for i in document["items"]] == [
        ("clip-2", 5.0, 7.0, 1.0),
        ("clip-1", 1.0, 2.5, 1.0),
        ("clip-1", 2.5, 4.0, 2.0),
    ]
    assert [item["item_id"] for item in document["items"]] == dry_run_ids
    client.post(f"/projects/{project_id}/timeline/undo")
    assert _timeline_items(client, project_id) == before


_RESTORE_EXCLUDED = 'for _, c in ipairs(library:clips{decision="excluded"}) do library:include(c.id) end'


def test_editor_script_sees_excluded_clips_and_can_restore_them(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)
    _op(client, project_id, "exclude", clip_id="clip-1")

    proposal = _run_script(client, project_id, _RESTORE_EXCLUDED).json()["proposal"]

    assert proposal["operations"] == [{"operation": "include", "args": {"clip_id": "clip-1"}}]


def test_agent_script_sees_excluded_clips_while_its_candidates_stay_filtered(monkeypatch, tmp_path):
    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api._proposal_store = api.ProposalStore()
    seen_candidate_ids = []

    def scripting_agent(context):
        seen_candidate_ids.extend(candidate["clip_id"] for candidate in context["candidates"])
        return {"message": "Bringing it back.", "script": _RESTORE_EXCLUDED}

    monkeypatch.setattr(api, "_review_agent", scripting_agent)
    _op(client, project_id, "exclude", clip_id="clip-1")

    turn = client.post(f"/projects/{project_id}/review/turn", json={"message": "restore"}).json()

    assert seen_candidate_ids == ["clip-2"]
    assert turn["proposal"]["operations"] == [{"operation": "include", "args": {"clip_id": "clip-1"}}]


def test_script_syntax_error_reports_its_line_and_stages_nothing(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)

    response = _run_script(client, project_id, 'timeline:add("clip-1")\nfor i = 1 do\nend')

    assert response.status_code == 200
    body = response.json()
    assert body["message"]["script"]["error"]["kind"] == "syntax"
    assert body["message"]["script"]["error"]["line"] == 2
    assert body["message"]["script"]["proposal_id"] is None
    assert body["proposal"] is None
    assert _timeline_items(client, project_id) == []


def test_script_that_only_logs_keeps_its_log_and_stages_nothing(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)

    response = _run_script(client, project_id, 'log(("%d clips"):format(#library:clips()))')

    assert response.status_code == 200
    script = response.json()["message"]["script"]
    assert script["log"] == ["2 clips"]
    assert script["error"] is None
    assert script["operation_count"] == 0
    assert response.json()["proposal"] is None


def test_stale_script_proposal_is_rerun_and_the_old_one_superseded(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)
    source = 'timeline:add("clip-1")'
    stale_id = _run_script(client, project_id, source).json()["proposal"]["proposal_id"]
    _op(client, project_id, "include", clip_id="clip-2")

    stale_accept = client.post(f"/projects/{project_id}/proposals/{stale_id}/accept")
    rerun = _run_script(client, project_id, source, rerun_of_proposal_id=stale_id)
    old_accept = client.post(f"/projects/{project_id}/proposals/{stale_id}/accept")

    assert stale_accept.status_code == 409
    assert rerun.status_code == 200
    fresh = rerun.json()["proposal"]
    assert fresh["status"] == "pending"
    assert fresh["proposal_id"] != stale_id
    assert fresh["based_on_timeline_revision"] == 1
    statuses = {
        p["proposal_id"]: p["status"]
        for p in client.get(f"/projects/{project_id}/proposals").json()["proposals"]
    }
    assert statuses == {stale_id: "superseded", fresh["proposal_id"]: "pending"}
    assert old_accept.status_code == 409
    assert "superseded" in old_accept.json()["detail"]
    assert [i["source_clip_id"] for i in _timeline_items(client, project_id)] == ["clip-2"]

    accepted = client.post(f"/projects/{project_id}/proposals/{fresh['proposal_id']}/accept")

    assert accepted.status_code == 200
    assert [i["source_clip_id"] for i in accepted.json()["document"]["items"]] == ["clip-2", "clip-1"]


def test_a_clean_rerun_supersedes_even_when_it_records_nothing_and_a_faulted_one_does_not(
    monkeypatch, tmp_path
):
    client, project_id = _script_project(monkeypatch, tmp_path)
    kept_id = _run_script(client, project_id, 'timeline:add("clip-1")').json()["proposal"]["proposal_id"]
    retired_id = _run_script(client, project_id, 'timeline:add("clip-2")').json()["proposal"]["proposal_id"]

    faulted = _run_script(client, project_id, 'error("not yet")', rerun_of_proposal_id=kept_id)
    emptied = _run_script(client, project_id, 'log("nothing to change")', rerun_of_proposal_id=retired_id)

    assert faulted.json()["message"]["script"]["error"]["kind"] == "runtime"
    assert emptied.json()["proposal"] is None
    statuses = {
        p["proposal_id"]: p["status"]
        for p in client.get(f"/projects/{project_id}/proposals").json()["proposals"]
    }
    assert statuses == {kept_id: "pending", retired_id: "superseded"}


def test_script_run_is_idempotent_by_client_message_id(monkeypatch, tmp_path):
    client, project_id = _script_project(monkeypatch, tmp_path)
    message_id = "5f1d3c52-8a0e-4f43-9d3b-0c7a2e61b9a4"
    source = 'timeline:add("clip-1")'

    first = _run_script(client, project_id, source, client_message_id=message_id)
    retry = _run_script(client, project_id, source, client_message_id=message_id)
    reused = _run_script(client, project_id, 'timeline:add("clip-2")', client_message_id=message_id)

    assert first.status_code == retry.status_code == 200
    assert retry.json()["message"] == first.json()["message"]
    assert len(retry.json()["session"]["messages"]) == 1
    assert len(client.get(f"/projects/{project_id}/proposals").json()["proposals"]) == 1
    assert reused.status_code == 409


def test_script_runs_and_their_errors_survive_reopening_the_project_folder(monkeypatch, tmp_path):
    api.projects.clear()
    api._proposal_store = api.ProposalStore()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    clips = [
        {
            "clip_id": "clip-1", "file_id": "file-1", "file_name": "DJI_0042.MP4",
            "start_sec": 1.0, "end_sec": 4.0, "duration_sec": 3.0, "overall_score": 8,
        }
    ]

    def open_project():
        project_id = client.post(
            "/projects/from-folder", json={"folder_path": str(project_folder)}
        ).json()["project_id"]
        api.projects[project_id]["clips"] = clips
        return project_id

    first_project_id = open_project()
    applied = _run_script(client, first_project_id, 'timeline:add("clip-1")').json()["proposal"]
    _run_script(client, first_project_id, 'log("checking")\nerror("not this one")')
    _run_script(client, first_project_id, "timeline:add(")
    _run_script(client, first_project_id, 'timeline:add("clip-1")\ntimeline:add("missing")')
    _run_script(client, first_project_id, 'for i = 1, 1001 do timeline:add("clip-1") end')
    saved = client.get(f"/projects/{first_project_id}/review/session").json()["messages"]

    api.projects.clear()
    api._proposal_store = api.ProposalStore()
    second_project_id = open_project()
    restored = client.get(f"/projects/{second_project_id}/review/session").json()["messages"]
    accepted = client.post(f"/projects/{second_project_id}/proposals/{applied['proposal_id']}/accept")

    assert [message["script"] for message in restored] == [message["script"] for message in saved]
    assert [message["script"]["error"] and message["script"]["error"]["kind"] for message in restored] == [
        None, "runtime", "syntax", "operation", "limit",
    ]
    assert restored[1]["script"]["log"] == ["checking"]
    assert restored[1]["script"]["error"]["line"] == 2
    assert restored[3]["script"]["error"]["line"] == 2
    assert accepted.status_code == 200
    assert [i["source_clip_id"] for i in accepted.json()["document"]["items"]] == ["clip-1"]


@pytest.mark.asyncio
async def test_a_slow_script_does_not_block_other_requests(monkeypatch, tmp_path):
    _client, project_id = _script_project(monkeypatch, tmp_path)
    started = threading.Event()

    def slow_run_script(source, *, document, **_kwargs):
        started.set()
        time.sleep(1.0)
        return ScriptResult(operations=[], document=document, log=["done"], error=None)

    monkeypatch.setattr(review_agent, "run_script", slow_run_script)
    finished = []
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:

        async def run_slow_script():
            response = await http.post(f"/projects/{project_id}/review/script", json={"source": "x = 1"})
            finished.append("script")
            return response

        async def read_timeline():
            await asyncio.to_thread(started.wait, 5)
            response = await http.get(f"/projects/{project_id}/timeline/document")
            finished.append("timeline")
            return response

        script, timeline = await asyncio.gather(run_slow_script(), read_timeline())

    assert script.status_code == timeline.status_code == 200
    assert finished == ["timeline", "script"]


@pytest.mark.asyncio
async def test_staging_a_large_script_recording_does_not_block_the_event_loop(monkeypatch, tmp_path):
    _client, project_id = _script_project(monkeypatch, tmp_path)
    controller = api.get_timeline_controller(project_id)
    controller._document = TimelineDocument(
        items=[
            TimelineItem(item_id=f"item-{n}", source_clip_id="clip-1", start_sec=1.0, end_sec=4.0)
            for n in range(1000)
        ]
    )
    recording = [
        {"operation": "set_speed", "args": {"item_id": f"item-{n}", "speed": 2.0}} for n in range(1000)
    ]

    def instant_run_script(source, *, document, **_kwargs):
        return ScriptResult(operations=recording, document=document, log=[], error=None)

    monkeypatch.setattr(review_agent, "run_script", instant_run_script)
    longest_stall = 0.0
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        request = asyncio.ensure_future(
            http.post(f"/projects/{project_id}/review/script", json={"source": "x = 1"})
        )
        while not request.done():
            tick = time.monotonic()
            await asyncio.sleep(0.01)
            longest_stall = max(longest_stall, time.monotonic() - tick)
        response = await request

    assert response.status_code == 200
    assert response.json()["proposal"]["operations"] == recording
    assert longest_stall < 0.5


def test_diagnostics_reachable(tmp_path, monkeypatch):
    binary, _log = fake_engine(tmp_path, reply='{"reply":"OK"}')
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(binary), "openai-codex", "fake"))

    response = TestClient(api.app).get("/diagnostics")

    assert response.status_code == 200
    assert response.json()["provider"] == "chatgpt"
    assert response.json()["reachable"] is True
    assert "review_model" not in response.json()


def test_diagnostics_signed_out(tmp_path, monkeypatch):
    binary, _log = fake_engine(tmp_path, scenario="signed_out")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(binary), "openai-codex", "fake"))

    response = TestClient(api.app).get("/diagnostics")

    assert response.status_code == 200
    assert response.json()["reachable"] is False
    assert response.json()["failure"]["kind"] == "signed_out"


def test_diagnostics_timed_out(tmp_path, monkeypatch):
    binary, _log = fake_engine(tmp_path, scenario="hang")
    monkeypatch.setattr(api, "get_engine", lambda: PiEngine(str(binary), "openai-codex", "fake"))
    monkeypatch.setattr(api, "PING_TIMEOUT_SEC", 1.0)

    response = TestClient(api.app).get("/diagnostics")

    assert response.status_code == 200
    assert response.json()["reachable"] is False
    assert response.json()["failure"]["kind"] == "timed_out"


def test_enrich_clips_refreshes_capture_time_from_source_metadata():
    project = {
        "videos": [
            {"file_id": "IMG_1029.mov", "metadata": {"created_at": "2026-10-10T10:58:12.000000Z"}},
            {"file_id": "IMG_1022.mov", "metadata": {}},
        ],
        "clips": [
            {"file_id": "IMG_1029.mov", "source_created_at": "2026-10-10T15:57:53.000000Z"},
            {"file_id": "IMG_1022.mov", "source_created_at": "2026-10-10T16:02:53.000000Z"},
        ],
    }

    clips = api.enrich_clips_with_source_metadata(project)

    assert clips[0]["source_created_at"] == "2026-10-10T10:58:12.000000Z"
    assert clips[1]["source_created_at"] == "2026-10-10T16:02:53.000000Z"


@pytest.mark.parametrize("operation", ["set_speed", "undo", "redo", "batch"])
def test_timeline_save_failure_returns_error_and_preserves_state(monkeypatch, tmp_path, operation):
    from src import project_store

    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api.projects[project_id]["project_folder"] = str(tmp_path)
    initial = _op(client, project_id, "include", clip_id="clip-1").json()["document"]
    item_id = initial["items"][0]["item_id"]
    if operation == "redo":
        client.post(f"/projects/{project_id}/timeline/undo")
    before = client.get(f"/projects/{project_id}/timeline/document").json()
    saved = project_store.timeline_document_path(tmp_path).read_bytes()
    cached = api.projects[project_id]["timeline_document"]
    events = api._timeline_lifecycle.subscribe(project_id)

    def fail(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(project_store.os, "fsync", fail)
        if operation == "set_speed":
            response = _op(client, project_id, operation, item_id=item_id, speed=2)
        elif operation == "batch":
            response = client.post(f"/projects/{project_id}/draft", json={"format": "short"})
        else:
            response = client.post(f"/projects/{project_id}/timeline/{operation}")
    assert response.status_code == 500
    assert "save" in response.json()["detail"].lower()
    assert "disk full" in response.json()["detail"]
    assert client.get(f"/projects/{project_id}/timeline/document").json() == before
    assert api.projects[project_id]["timeline_document"] == cached
    assert project_store.timeline_document_path(tmp_path).read_bytes() == saved
    assert events.empty()
    api._timeline_lifecycle.unsubscribe(project_id, events)
    # Retrying undo/redo must still find the same history entry.
    if operation in ("undo", "redo"):
        retry = client.post(f"/projects/{project_id}/timeline/{operation}")
        assert retry.status_code == 200
        assert bool(retry.json()["document"]["items"]) == (operation == "redo")
    api.invalidate_timeline_controller(project_id)
    if operation not in ("undo", "redo"):
        assert client.get(f"/projects/{project_id}/timeline/document").json() == before


@pytest.mark.parametrize("number", ["Infinity", "1e400"])
def test_draft_rejects_non_finite_target_duration(monkeypatch, tmp_path, number):
    from copy import deepcopy
    from src.project_store import timeline_document_path

    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api.projects[project_id]["project_folder"] = str(tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    before = client.get(f"/projects/{project_id}/timeline/document").json()
    project_before = deepcopy(api.projects[project_id])
    saved = timeline_document_path(tmp_path).read_bytes()

    response = client.post(
        f"/projects/{project_id}/draft",
        content='{"format":"short","target_duration_sec":' + number + '}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert "target_duration_sec" in response.json()["detail"]
    assert client.get(f"/projects/{project_id}/timeline/document").json() == before
    assert api.projects[project_id] == project_before
    assert timeline_document_path(tmp_path).read_bytes() == saved


def test_proposal_accept_rejects_invalid_operation_values(monkeypatch, tmp_path):
    from src.project_store import timeline_document_path

    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api.projects[project_id]["project_folder"] = str(tmp_path)
    _op(client, project_id, "include", clip_id="clip-1")
    controller = api.get_timeline_controller(project_id)
    monkeypatch.setattr(api, "_proposal_store", api.ProposalStore())
    proposal = api._proposal_store.create(
        project_id,
        controller,
        message="Set the target duration.",
        operations=[{"operation": "set_target_duration", "args": {"target_duration_sec": 30}}],
    )
    # Stored proposals are revalidated when their operations are replayed.
    proposal.operations[0]["args"]["target_duration_sec"] = float("inf")
    before = client.get(f"/projects/{project_id}/timeline/document").json()
    saved = timeline_document_path(tmp_path).read_bytes()

    response = client.post(f"/projects/{project_id}/proposals/{proposal.proposal_id}/accept")

    assert response.status_code == 422
    assert "target_duration_sec" in response.json()["detail"]
    assert client.get(f"/projects/{project_id}/timeline/document").json() == before
    assert timeline_document_path(tmp_path).read_bytes() == saved
    assert proposal.status == "pending"


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_http_and_mcp_reject_non_finite_operation_values(monkeypatch, tmp_path, number, transport):
    from src.project_store import read_timeline_document

    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api.projects[project_id]["project_folder"] = str(tmp_path)
    document = _op(client, project_id, "include", clip_id="clip-1").json()["document"]
    item_id = document["items"][0]["item_id"]
    if transport == "http":
        response = client.post(
            f"/projects/{project_id}/timeline/op",
            content='{"operation":"set_speed","args":{"item_id":"' + item_id
                    + '","speed":' + number + '}}',
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert "speed" in response.json()["detail"]
    else:
        response = client.post("/mcp", content=(
            '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":'
            '{"name":"set_speed","arguments":{"project_id":"' + project_id
            + '","item_id":"' + item_id + '","speed":' + number + '}}}'
        ), headers={"Content-Type": "application/json"})
        assert response.json()["result"]["isError"] is True
        assert "speed" in response.json()["result"]["content"][0]["text"]
    assert client.get(f"/projects/{project_id}/timeline/document").json()["document"] == document
    assert read_timeline_document(tmp_path).model_dump() == document


@pytest.mark.parametrize("path", ["legacy_timeline", "rederive"])
def test_results_save_failure_keeps_previous_project_in_memory_and_on_disk(monkeypatch, tmp_path, path):
    from copy import deepcopy
    from src import project_store

    client, project_id = _seed_analyzed_project(monkeypatch, tmp_path)
    api.projects[project_id]["project_folder"] = str(tmp_path)
    api.projects[project_id]["frame_scores"] = {"per_file": {}}
    api.persist_project_results(project_id)
    before = deepcopy(api.projects[project_id])
    saved = project_store.analysis_results_path(tmp_path).read_bytes()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(project_store.os, "replace", fail)
    if path == "legacy_timeline":
        response = client.put(f"/projects/{project_id}/timeline", json={
            "clips": [{"clip_id": "clip-1", "start_sec": 1, "end_sec": 3}],
        })
    else:
        response = client.post(f"/projects/{project_id}/clips/rederive", json={})
    assert response.status_code == 500
    assert "Could not save results.json" in response.json()["detail"]
    assert api.projects[project_id] == before
    assert project_store.analysis_results_path(tmp_path).read_bytes() == saved


def analyzed_project_with_footage_left_over(monkeypatch, tmp_path):
    """Two Source Videos; only the first is analyzed, with footage left over."""
    api.projects.clear()
    project_folder = tmp_path / "footage"
    project_folder.mkdir()
    (project_folder / "DJI_0042.MP4").write_bytes(b"video")
    (project_folder / "DJI_0043.MP4").write_bytes(b"video")
    client = TestClient(api.app)
    project_id = client.post(
        "/projects/from-folder",
        json={"folder_path": str(project_folder)},
    ).json()["project_id"]
    frames = [scored_frame(second, scene_id=1) for second in range(61)]
    stub_expensive_analysis(monkeypatch, frames, [api.SceneBoundary(scene_id=1, start_sec=0.0, end_sec=61.0)])
    analyzed = client.post(
        f"/projects/{project_id}/analyze",
        json={
            "project_id": project_id,
            "harness_id": "manual",
            "preferences": {"max_clip_duration_sec": 10, "max_clips_per_scene": 1},
            "file_ids": ["DJI_0042.MP4"],
        },
    )
    assert analyzed.status_code == 200
    return client, project_id, project_folder / "clipassembler" / "analysis", analyzed.json()


def find_more(client, project_id, file_id="DJI_0042.MP4", mode="more"):
    return client.post(
        f"/projects/{project_id}/clips/find-more",
        json={"file_id": file_id, "mode": mode},
    )


def test_find_more_rejects_unknown_project_unknown_video_and_unanalyzed_video(monkeypatch, tmp_path):
    client, project_id, _analysis, _analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)

    unknown_project = find_more(client, "missing")
    unknown_video = find_more(client, project_id, file_id="DJI_9999.MP4")
    unanalyzed = find_more(client, project_id, file_id="DJI_0043.MP4")

    assert (unknown_project.status_code, unknown_project.json()["detail"]) == (404, "Project not found")
    assert (unknown_video.status_code, unknown_video.json()["detail"]) == (404, "Source Video not found")
    assert unanalyzed.status_code == 422
    assert unanalyzed.json()["detail"] == "Analyze this video first; its cached frame scores are not available"


@pytest.mark.parametrize("step", ["starting", "scoring_clips"])
def test_find_more_returns_409_while_analysis_or_ai_scoring_runs(monkeypatch, tmp_path, step):
    client, project_id, _analysis, analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)
    api.projects[project_id]["analysis_progress"] = {"phase": "analyzing", "step": step}

    response = find_more(client, project_id)

    assert response.status_code == 409
    assert response.json()["detail"] == "Analysis already in progress for this project"
    assert len(api.projects[project_id]["clips"]) == len(analyzed["clips"])


def test_find_more_appends_clips_from_cached_scores_only(monkeypatch, tmp_path):
    client, project_id, analysis, analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)
    library_ids = [clip["clip_id"] for clip in analyzed["clips"]]
    scores_before = (analysis / "frame_scores.json").read_bytes()

    def forbidden(**_kwargs):
        raise AssertionError("Find more must use cached analysis only")

    monkeypatch.setattr(api, "run_vidstabdetect", forbidden)
    monkeypatch.setattr(api, "extract_frames", forbidden)

    response = find_more(client, project_id)

    assert response.status_code == 200
    body = response.json()
    FindMoreClipsResponse.model_validate(body)
    assert (body["project_id"], body["file_id"], body["mode"]) == (project_id, "DJI_0042.MP4", "more")
    assert body["added_count"] == 3
    assert len(body["added_clip_ids"]) == 3
    ids = [clip["clip_id"] for clip in body["clips"]]
    assert sorted(ids) == sorted(library_ids + body["added_clip_ids"])
    scores = [clip["overall_score"] for clip in body["clips"]]
    assert scores == sorted(scores, reverse=True)
    assert all(isinstance(clip["look_group"], int) for clip in body["clips"])
    assert all("embedding" not in clip for clip in body["clips"])
    saved = json.loads((analysis / "results.json").read_text(encoding="utf-8"))
    assert [clip["clip_id"] for clip in saved["clips"]] == ids
    before_stats = analyzed["generation_stats"]
    stats = body["generation_stats"]
    for key in ("candidates_generated", "candidates_kept"):
        assert stats["totals"][key] == before_stats["totals"][key] + 3
        assert stats["per_file"]["DJI_0042.MP4"][key] == before_stats["per_file"]["DJI_0042.MP4"][key] + 3
    assert saved["generation_stats"] == stats
    assert (analysis / "frame_scores.json").read_bytes() == scores_before


def test_find_more_leaves_timeline_decisions_and_undo_history_alone(monkeypatch, tmp_path):
    client, project_id, analysis, analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)
    clip_id = analyzed["clips"][0]["clip_id"]
    excluded = _op(client, project_id, "exclude", clip_id=clip_id).json()["document"]
    assert _op(client, project_id, "include", clip_id=clip_id).status_code == 200
    before = client.get(f"/projects/{project_id}/timeline/document").json()
    timeline_before = (analysis / "timeline.json").read_bytes()

    assert find_more(client, project_id).json()["added_count"] == 3

    after = client.get(f"/projects/{project_id}/timeline/document").json()
    assert json.dumps(after["document"]) == json.dumps(before["document"])
    assert after["sequence_fingerprint"] == before["sequence_fingerprint"]
    # The candidate list is part of the Review context, so older Versions go stale.
    assert after["review_context_fingerprint"] != before["review_context_fingerprint"]
    assert (analysis / "timeline.json").read_bytes() == timeline_before
    undone = client.post(f"/projects/{project_id}/timeline/undo").json()["document"]
    assert (undone["items"], undone["decisions"]) == (excluded["items"], excluded["decisions"])


def test_find_more_keeps_appending_without_duplicates_until_nothing_is_left(monkeypatch, tmp_path):
    client, project_id, _analysis, _analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)

    responses = []
    for _ in range(12):
        responses.append(find_more(client, project_id))
        if responses[-1].json()["added_count"] == 0:
            break

    assert [response.status_code for response in responses] == [200] * len(responses)
    last = responses[-1].json()
    assert (last["added_count"], last["added_clip_ids"]) == (0, [])
    ids = [clip["clip_id"] for clip in last["clips"]]
    assert len(ids) == len(set(ids))


def test_find_longer_appends_clips_longer_than_the_library_maximum(monkeypatch, tmp_path):
    client, project_id, _analysis, _analyzed = analyzed_project_with_footage_left_over(monkeypatch, tmp_path)

    body = find_more(client, project_id, mode="longer").json()

    added = [clip for clip in body["clips"] if clip["clip_id"] in body["added_clip_ids"]]
    assert body["added_count"] == len(added) > 0
    assert all(clip["duration_sec"] > 10 for clip in added)

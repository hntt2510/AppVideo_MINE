import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(ROOT_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ["APP_VIDEO_DISABLE_BG_WORKERS"] = "1"
import app_ui
import reup_pipeline
import reup_studio
import video_lifecycle_store as vls


def _make_dummy_mp4(path: Path) -> str:
    ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=green:s=360x640:d=1.5",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1.5",
            "-c:v", "libx264", "-t", "1.5", "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return str(path)


def test_reup_buttons_never_jump_to_threads_pipeline_and_use_sage_gsap():
    html = app_ui.app.test_client().get("/").get_data(as_text=True)

    # 1. Botanical Sage palette & GSAP + ScrollTrigger scripts present
    assert "/static/js/gsap.min.js" in html
    assert "/static/js/ScrollTrigger.min.js" in html
    assert "/static/js/studio_motion.js" in html
    assert "showToast(msg, type = 'success')" in html
    assert "openCreatorVideoInReupEditor" not in html
    assert "Chờ biên tập" not in html
    assert "filteredReupJobs()" in html

    css_text = (ROOT_DIR / "static" / "css" / "dashboard_theme.css").read_text(encoding="utf-8")
    assert "#789575" in css_text
    assert "#e5e8ce" in css_text.lower()

    motion_js = (ROOT_DIR / "static" / "js" / "studio_motion.js").read_text(encoding="utf-8")
    assert "registerPlugin" in motion_js
    assert "gsap.context" in motion_js
    assert "ScrollTrigger.batch" in motion_js
    assert "prefers-reduced-motion" in motion_js

    # 2. Verify Vercel web bundle copies assets cleanly
    assert (ROOT_DIR / "web" / "gsap.min.js").is_file()
    assert (ROOT_DIR / "web" / "ScrollTrigger.min.js").is_file()
    assert (ROOT_DIR / "web" / "studio_motion.js").is_file()
    web_html = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    assert "/gsap.min.js" in web_html
    assert "/studio_motion.js" in web_html

    # 3. Ensure Creator Reup & Smart Reup Hub go to 'reup_editor', NEVER Threads 'pipeline'
    m_dispatch = re.search(
        r"async _dispatchCreatorReup\(videoKeys\)\s*\{([\s\S]*?)^\s{8}\},",
        html,
        flags=re.MULTILINE,
    )
    assert m_dispatch, "_dispatchCreatorReup method missing"
    assert "currentTab = 'pipeline'" not in m_dispatch.group(1)
    assert "currentTab = 'reup_editor'" in m_dispatch.group(1)

    m_start = re.search(
        r"async startReupPipeline\(singleUrl = null\)\s*\{([\s\S]*?)^\s{8}\}",
        html,
        flags=re.MULTILINE,
    )
    assert m_start, "startReupPipeline method missing"
    assert "currentTab = 'pipeline'" not in m_start.group(1)
    assert "_submitReupJobs(" in m_start.group(1)

    # 4. Syntax-check every inline <script> block rendered by Flask `/` via `node --check`
    inline_scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
    for idx_s, js_block in enumerate(inline_scripts):
        if js_block.strip():
            chk = subprocess.run(["node", "--check", "-"], input=js_block, text=True, capture_output=True)
            assert chk.returncode == 0, f"Inline script #{idx_s} syntax error: {chk.stderr}"

    # Streamlined flow: no intermediate 'Chờ biên tập' button on creator cards or Smart Reup Hub
    assert "Tạo Job &amp; Biên Tập Từng Câu" not in html
    assert "openCreatorVideoInReupEditor" not in html


def test_reup_studio_two_stage_e2e_prepare_edit_render_and_lifecycle(tmp_path, monkeypatch):
    work_root = tmp_path / "reup_work"
    final_dir = tmp_path / "final"
    final_dir.mkdir(parents=True, exist_ok=True)
    reg_path = tmp_path / "lifecycle.json"

    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(vls, "DEFAULT_REGISTRY_PATH", reg_path)
    monkeypatch.setattr(vls, "_load_db_registry_payload", lambda: None)
    monkeypatch.setattr(vls, "_save_db_registry_payload", lambda *a, **k: None)

    src_video = _make_dummy_mp4(tmp_path / "src_video.mp4")

    job = reup_studio.create_job(
        "https://www.douyin.com/video/7713999000111",
        auto_render=False,
        title="Video Reup E2E Demo",
        creator_video_key="douyin:7713999000111",
        work_root=work_root,
    )
    jid = job["job_id"]

    # Stage 1 (Prepare) mocked externals
    monkeypatch.setattr(reup_pipeline, "download_video_from_url", lambda *a, **k: src_video)
    monkeypatch.setattr(
        reup_pipeline,
        "probe_video_info",
        lambda *a, **k: {"width": 360, "height": 640, "duration": 1.5, "has_audio": True},
    )
    monkeypatch.setattr(
        "reup_studio.subtitle_detector.detect_subtitle_band",
        lambda *a, **k: {"detected": True, "mask_y_percent": 0.72, "mask_height_percent": 0.14, "source": "mock"},
    )
    monkeypatch.setattr(
        reup_pipeline,
        "extract_and_translate_segments",
        lambda *a, **k: {
            "video_title": "Video Reup E2E Da Boc Thoai",
            "video_caption": "Caption hay",
            "hashtags": "#reup #demo",
            "original_audio_wav": "",
            "segments": [
                {"start_ms": 0, "end_ms": 1400, "original_text": "你好", "vi_text": "Xin chào các bạn"},
            ],
        },
    )

    prep_job = reup_studio.run_prepare_stage(jid, work_root=work_root)
    assert prep_job["status"] == "ready_for_edit"
    assert len(prep_job["segments"]) == 1
    assert prep_job["preview_frame"] and os.path.exists(prep_job["preview_frame"])

    # Edit segment text
    edited = reup_studio.update_segments(
        jid,
        segments=[{"id": 1, "start_ms": 0, "end_ms": 1400, "original_text": "你好", "vi_text": "Câu thoại đã chỉnh sửa"}],
        work_root=work_root,
    )
    assert edited["segments"][0]["vi_text"] == "Câu thoại đã chỉnh sửa"

    # Stage 2 (Render) mocked TTS/Mix/FFmpeg
    monkeypatch.setattr(
        reup_pipeline,
        "synthesize_reup_tts",
        lambda segs, *a, **k: [{**s, "tts_path": "fake.mp3", "tts_dur_ms": 1200} for s in segs],
    )
    monkeypatch.setattr(reup_pipeline, "resolve_reup_memes", lambda *a, **k: [])
    monkeypatch.setattr(
        reup_pipeline,
        "mix_reup_audio",
        lambda segs, orig, out_wav, **k: Path(out_wav).write_bytes(b"RIFF0000WAVE"),
    )
    monkeypatch.setattr(reup_pipeline, "write_reup_ass_subtitles", lambda segs, out_ass, **k: Path(out_ass).write_text("[Script Info]", encoding="utf-8"))

    def _fake_render_mp4(source_video, mixed_audio_wav, ass_path, output_mp4, **k):
        _make_dummy_mp4(Path(output_mp4))
        return output_mp4

    monkeypatch.setattr(reup_pipeline, "render_reup_video", _fake_render_mp4)

    done_job = reup_studio.run_render_stage(jid, work_root=work_root)
    assert done_job["status"] == "done"
    assert done_job["progress"] == 100
    out_rel = done_job["output_filename"]
    assert out_rel.startswith("reup/default/") and out_rel.endswith(".mp4")
    assert (final_dir / out_rel).is_file()

    # Lifecycle registry updated automatically
    reg = vls.load_lifecycle_registry(reg_path, sync_db=False)
    matched = [r for r in reg["items"].values() if r.get("file_name") == out_rel]
    assert len(matched) == 1
    assert matched[0]["status"] == "rendered"
    assert matched[0]["video_type"] == "reup_douyin"
    assert matched[0]["source_post_id"] == "douyin:7713999000111"


def test_creator_run_selected_async_creates_reup_studio_job(tmp_path, monkeypatch):
    from test_18_creator_reup_phase1 import _build_douyin_v1_payload, _set_tracker_idle

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    _set_tracker_idle()
    work_root = tmp_path / "reup_work"
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))

    client = app_ui.app.test_client()
    imp = client.post(
        "/api/creator_reup/import_json",
        json={
            "json_text": json.dumps(_build_douyin_v1_payload()),
            "file_name": "dy.json",
            "reference_time": "2026-11-28T18:06:00+07:00",
        },
    )
    assert imp.status_code == 200
    vkey = "douyin:7713142637636668682"
    app_ui.get_creator_reup_runtime()["store"].update_video_rights([vkey], rights_status="approved_for_reup")

    with mock.patch.object(app_ui, "_get_creator_reup_executor", return_value=mock.MagicMock()):
        resp = client.post("/api/creator_reup/run_selected", json={"video_keys": [vkey]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert len(data.get("reup_studio_job_ids") or []) == 1
    studio_jid = data["reup_studio_job_ids"][0]
    loaded = reup_studio.get_job(studio_jid, work_root=work_root)
    assert loaded is not None
    assert loaded["creator_video_key"] == vkey
    _set_tracker_idle()

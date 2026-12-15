import io
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import bgm_drive_sync  # noqa: E402
import reup_pipeline  # noqa: E402


class _FakeUrlopenResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def test_recursive_drive_subfolders_sync_and_mirror(tmp_path, monkeypatch):
    root_html = """
    <div id="entry-0B1234567890sub_fun"><a href="https://drive.google.com/drive/folders/0B1234567890sub_fun"><div class="flip-entry-title">Hài hước</div></a></div>
    <div id="entry-0B1234567890sub_hor"><a href="https://drive.google.com/drive/folders/0B1234567890sub_hor"><div class="flip-entry-title">Kinh dị</div></a></div>
    <div id="entry-0B1234567890sub_ten"><a href="https://drive.google.com/drive/folders/0B1234567890sub_ten"><div class="flip-entry-title">Kịch tính</div></a></div>
    <div id="entry-0B1234567890file_r1"><div class="flip-entry-title">ambient_rain_calm.mp3</div></div>
    """
    sub_funny_html = """
    <div id="entry-0B1234567890file_f1"><div class="flip-entry-title">Funny Pixel Hop.mp3</div></div>
    """
    sub_horror_html = """
    <div id="entry-0B1234567890file_h1"><div class="flip-entry-title">Ghost Whisper Theme.mp3</div></div>
    """
    sub_tension_html = """
    <div id="entry-0B1234567890file_t1"><div class="flip-entry-title">Shark Chase Battle.mp3</div></div>
    """

    def fake_urlopen(req, timeout=25):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "id=root_folder_1234567" in url:
            return _FakeUrlopenResp(root_html.encode("utf-8"))
        if "id=0B1234567890sub_fun" in url:
            return _FakeUrlopenResp(sub_funny_html.encode("utf-8"))
        if "id=0B1234567890sub_hor" in url:
            return _FakeUrlopenResp(sub_horror_html.encode("utf-8"))
        if "id=0B1234567890sub_ten" in url:
            return _FakeUrlopenResp(sub_tension_html.encode("utf-8"))
        return _FakeUrlopenResp(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        bgm_drive_sync,
        "_download_bgm_file",
        lambda fid, dest, oauth_token="": (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(b"ID3" + b"\x00" * 3000),
            True,
        )[-1],
    )

    manifest_path = tmp_path / "bgm_drive_manifest.json"
    bgm_dir = tmp_path / "bgm"
    synced = bgm_drive_sync.sync_bgm_manifest(folder_id="root_folder_1234567", manifest_path=manifest_path)

    items = synced["items"]
    assert len(items) == 4
    by_fn = {it["filename"]: it for it in items}
    assert by_fn["Funny Pixel Hop.mp3"]["category"] == "funny"
    assert by_fn["Funny Pixel Hop.mp3"]["subfolder"] == "Hài hước"
    assert by_fn["Ghost Whisper Theme.mp3"]["category"] == "horror"
    assert by_fn["Shark Chase Battle.mp3"]["category"] == "tension"

    dl_res = bgm_drive_sync.download_all_bgm_files(manifest_path=manifest_path, bgm_dir=bgm_dir, prune_stale=True)
    assert dl_res["downloaded"] == 4
    assert (bgm_dir / "funny" / "Funny Pixel Hop.mp3").is_file()
    assert (bgm_dir / "horror" / "Ghost Whisper Theme.mp3").is_file()
    assert (bgm_dir / "tension" / "Shark Chase Battle.mp3").is_file()


def test_download_all_prunes_builtin_and_stale_local_bgm(tmp_path):
    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "bgm_drive_manifest.json"

    drive_file = bgm_dir / "funny_quirky_dog.mp3"
    drive_file.write_bytes(b"ID3" + b"\x00" * 3000)

    stale_files = [
        bgm_dir / "gentle_chopin_nocturne.mp3",
        bgm_dir / "funny_fluffing_a_duck.mp3",
        bgm_dir / "YTSave.to_old.m4a",
    ]
    for sp in stale_files:
        sp.write_bytes(b"ID3" + b"\x00" * 3000)

    manifest_path.write_text(
        json.dumps(
            {
                "live_synced": True,
                "items": [
                    {"id": "d1", "filename": "funny_quirky_dog.mp3", "name": "Funny Quirky Dog", "category": "funny", "drive_file_id": "d1"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    dl_res = bgm_drive_sync.download_all_bgm_files(manifest_path=manifest_path, bgm_dir=bgm_dir, prune_stale=True)
    assert dl_res["pruned"] == 3
    assert drive_file.is_file()
    for sp in stale_files:
        assert not sp.exists()


def test_is_likely_vocal_track_filters_songs():
    assert bgm_drive_sync.is_likely_vocal_track("BEAST - FICTION MV.mp3") is True
    assert bgm_drive_sync.is_likely_vocal_track("[Vietsub + Lyrics] Lullaby.mp3") is True
    assert bgm_drive_sync.is_likely_vocal_track("Nỗi Nhớ Tựa Thiên Hà.mp3") is True
    assert bgm_drive_sync.is_likely_vocal_track("Cartoon - On & On (feat. Daniel Levi).mp3") is True
    # Category-prefixed Drive files must still be checked for vocal markers
    assert bgm_drive_sync.is_likely_vocal_track("epic_beast_fiction.m4a") is True
    assert bgm_drive_sync.is_likely_vocal_track("horror_asphyxia.m4a") is True
    assert bgm_drive_sync.is_likely_vocal_track("upbeat_nevada_vicetone.m4a") is True
    assert bgm_drive_sync.is_likely_vocal_track("sad_lullaby_rauf_faik.m4a") is True

    assert bgm_drive_sync.is_likely_vocal_track("funny_quirky_dog.mp3") is False
    assert bgm_drive_sync.is_likely_vocal_track("tension_anxiety.mp3") is False
    assert bgm_drive_sync.is_likely_vocal_track("curious_arcadia.mp3") is False
    assert bgm_drive_sync.is_likely_vocal_track("Inuyasha OST instrumental.mp3") is False
    assert bgm_drive_sync.is_likely_vocal_track("Inuyasha OST (Acoustic Instrumental).mp3") is False


def test_select_bgm_for_script_matches_concept_and_avoids_vocals_and_repeats(tmp_path):
    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "bgm_drive_manifest.json"

    tracks = [
        {"id": "v1", "filename": "epic_beast_fiction.m4a", "name": "Beast Fiction", "category": "epic", "tags": ["epic"], "has_vocal": True},
        {"id": "f1", "filename": "funny_quirky_dog.mp3", "name": "Funny Quirky Dog", "category": "funny", "tags": ["funny"], "has_vocal": False},
        {"id": "f2", "filename": "funny_run_amok.mp3", "name": "Funny Run Amok", "category": "funny", "tags": ["funny", "upbeat"], "has_vocal": False},
        {"id": "h1", "filename": "horror_this_house.mp3", "name": "Horror This House", "category": "horror", "tags": ["horror"], "has_vocal": False},
        {"id": "c1", "filename": "curious_arcadia.mp3", "name": "Curious Arcadia", "category": "curious", "tags": ["curious"], "has_vocal": False},
        {"id": "l1", "filename": "lofi_airport_lounge.mp3", "name": "Lofi Airport Lounge", "category": "lofi", "tags": ["lofi"], "has_vocal": False},
    ]
    for t in tracks:
        (bgm_dir / t["filename"]).write_bytes(b"ID3" + b"\x00" * 3000)

    # Extra rogue local file NOT in Drive manifest -> must NEVER be selected
    (bgm_dir / "local_rogue_gentle.mp3").write_bytes(b"ID3" + b"\x00" * 3000)

    manifest_path.write_text(
        json.dumps({"live_synced": True, "items": tracks}, ensure_ascii=False),
        encoding="utf-8",
    )

    assert bgm_drive_sync.resolve_bgm_file("local_rogue_gentle.mp3", manifest_path=manifest_path, bgm_dir=bgm_dir) is None
    assert bgm_drive_sync.select_bgm_for_script("local_rogue_gentle.mp3", manifest_path=manifest_path, bgm_dir=bgm_dir) is None

    # 1. Shark game comedy -> must pick funny/upbeat/tension, never vocal or horror
    shark_pick = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Cá mập này lạ lắm anh em ơi",
        segments=[{"text": "Bơi né con cá mập hài xỉu luôn anh em ơi"}],
        translation_mode="gaming_comedy",
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert shark_pick is not None
    assert shark_pick["category"] in ("funny", "upbeat", "tension")
    assert shark_pick["filename"] not in ("epic_beast_fiction.m4a", "horror_this_house.mp3", "local_rogue_gentle.mp3")

    # Anti-repeat check within same funny pool
    shark_pick_2 = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Cá mập này lạ lắm anh em ơi",
        segments=[{"text": "Chạy lẹ không cá mập táp nữa giờ"}],
        translation_mode="gaming_comedy",
        recent_filenames=[shark_pick["filename"]],
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert shark_pick_2 is not None
    assert shark_pick_2["filename"] != shark_pick["filename"]

    # 2. story_context alone drives mood selection (even with generic title/segments)
    ctx_horror_pick = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Video ngắn",
        story_context="Game kinh dị khám phá căn nhà ma ám rùng rợn ban đêm",
        segments=[{"text": "Đi nhẹ thôi"}],
        translation_mode="genz_viet",
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert ctx_horror_pick is not None
    assert ctx_horror_pick["category"] == "horror"

    # 3. Cooking -> lofi
    cooking_pick = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Cơm chiên trứng mẹ nấu",
        segments=[{"text": "Công thức nấu ăn siêu ngon"}],
        translation_mode="cooking_home",
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert cooking_pick is not None
    assert cooking_pick["category"] == "lofi"

    # 4. Science -> curious
    sci_pick = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Hiện tượng vật lý khó tin",
        segments=[{"text": "Tại sao nước không chảy ra ngoài"}],
        translation_mode="science_explainer",
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert sci_pick is not None
    assert sci_pick["category"] == "curious"


def test_mix_reup_audio_accepts_bgm_file_override(tmp_path, monkeypatch):
    from pydub import AudioSegment

    override_bgm = tmp_path / "override_funny.mp3"
    override_bgm.write_bytes(b"ID3" + b"\x00" * 3000)
    out_audio = tmp_path / "out.wav"

    loaded_paths = []

    def fake_load_audio(path, *_args, **_kwargs):
        loaded_paths.append(str(path))
        return AudioSegment.silent(duration=2000)

    monkeypatch.setattr(reup_pipeline, "_load_audio_via_ffmpeg", fake_load_audio)

    res = reup_pipeline.mix_reup_audio(
        segments=[],
        original_audio_wav="",
        output_wav=str(out_audio),
        video_duration_ms=2000,
        bgm_volume=0.25,
        bgm_choice="auto_ai",
        bgm_file_override=str(override_bgm),
    )
    assert res == str(out_audio)
    assert str(override_bgm) in loaded_paths
    assert out_audio.is_file()


def test_flask_bgm_sync_and_preview_auto_ai(tmp_path, monkeypatch):
    import app_ui

    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "bgm_drive_manifest.json"
    inst_file = bgm_dir / "funny" / "funny_hop.mp3"
    inst_file.parent.mkdir(parents=True, exist_ok=True)
    inst_file.write_bytes(b"ID3" + b"\x00" * 3000)
    vocal_file = bgm_dir / "BEAST - FICTION MV.mp3"
    vocal_file.write_bytes(b"ID3" + b"\x00" * 3000)

    manifest_path.write_text(
        json.dumps(
            {
                "live_synced": True,
                "items": [
                    {"id": "v1", "filename": "BEAST - FICTION MV.mp3", "name": "BEAST - FICTION", "category": "custom", "tags": ["custom"], "has_vocal": True},
                    {"id": "f1", "filename": "funny_hop.mp3", "name": "Funny Hop", "category": "funny", "tags": ["funny"], "has_vocal": False, "local_rel_path": "funny/funny_hop.mp3"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(bgm_drive_sync, "BGM_MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(bgm_drive_sync, "BGM_DIR", bgm_dir)
    monkeypatch.setattr(bgm_drive_sync, "sync_bgm_manifest", lambda **kwargs: json.loads(manifest_path.read_text(encoding="utf-8")))
    monkeypatch.setattr(bgm_drive_sync, "download_all_bgm_files", lambda **kwargs: {"downloaded": 0, "skipped": 2, "failed": 0, "total": 2})

    client = app_ui.app.test_client()

    r_sync = client.post("/api/bgm/sync", json={"download_all": True})
    assert r_sync.status_code == 200
    data_sync = r_sync.get_json()
    assert data_sync["success"] is True
    assert data_sync["bgm_list"][0]["id"] == "auto_ai"
    assert data_sync["download_result"]["skipped"] == 2

    r_prev = client.get("/api/bgm/preview?id=auto_ai&meta=1")
    assert r_prev.status_code == 200
    data_prev = r_prev.get_json()
    assert data_prev["success"] is True
    assert data_prev["filename"] == "funny_hop.mp3"


def test_edm_phonk_strictly_isolated_to_gaming_and_no_accent_false_positives(tmp_path):
    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "bgm_drive_manifest.json"

    tracks = [
        {
            "id": "e1", "filename": "upbeat_unity_thefatrat.m4a", "name": "Unity — TheFatRat",
            "category": "upbeat", "mood": "EDM năng lượng, hào hứng", "when_to_use": "gameplay, highlight", "has_vocal": False,
        },
        {
            "id": "e2", "filename": "upbeat_paris_else.m4a", "name": "Paris — Else",
            "category": "upbeat", "mood": "điện tử Pháp, nhịp cuốn", "when_to_use": "gameplay vui", "has_vocal": False,
        },
        {
            "id": "e3", "filename": "upbeat_my_sunset_feint.m4a", "name": "My Sunset — Feint",
            "category": "upbeat", "mood": "DnB sôi động", "when_to_use": "gameplay nhanh",
            "vocal_check": "có lời — giữ nguyên", "has_vocal": False,
        },
        {
            "id": "p1", "filename": "phonk_phonk_ish.mp3", "name": "Phonk ish",
            "category": "phonk", "mood": "phonk drift", "when_to_use": "drift, highlight", "has_vocal": False,
        },
        {
            "id": "u1", "filename": "upbeat_carefree.mp3", "name": "Carefree",
            "category": "upbeat", "mood": "thoải mái, vô tư", "when_to_use": "vlog nhẹ, nấu ăn, dọn dẹp thư thái", "has_vocal": False,
        },
        {
            "id": "l1", "filename": "lofi_bossa_antigua.mp3", "name": "Bossa Antigua",
            "category": "lofi", "mood": "bossa chill, ấm", "when_to_use": "nấu ăn, đời thường", "has_vocal": False,
        },
        {
            "id": "g1", "filename": "gentle_windy_hill_vu_chung.m4a", "name": "Windy Hill",
            "category": "gentle", "mood": "nhẹ nhàng, thư thái", "when_to_use": "đời thường, nấu ăn, thư giãn", "has_vocal": False,
        },
        {
            "id": "c1", "filename": "curious_arcadia.mp3", "name": "Arcadia",
            "category": "curious", "mood": "khám phá, điện tử nhẹ", "when_to_use": "giải thích hiện tượng, công nghệ", "has_vocal": False,
        },
    ]
    for t in tracks:
        (bgm_dir / t["filename"]).write_bytes(b"ID3" + b"\x00" * 3000)

    manifest_path.write_text(json.dumps({"live_synced": True, "items": tracks}, ensure_ascii=False), encoding="utf-8")

    # 1. Accented Vietnamese check: "bữa cơm" & "cuối cùng" must NOT false-trigger funny; "ám ảnh" on comedy gaming must NOT override funny->horror
    cook_moods, _ = bgm_drive_sync.infer_bgm_mood_from_script(
        title="Món ba chỉ chiên giòn cho bữa cơm gia đình",
        segments=[{"vi_text": "Cuối cùng rắc thêm hành lá là xong bữa cơm ấm áp"}],
        translation_mode="cooking_home",
        profile_slug="ngon_nhu_me_nau",
        script_bgm_mood=["upbeat", "edm", "phonk"],
    )
    assert "funny" not in cook_moods
    assert "edm" not in cook_moods
    assert "phonk" not in cook_moods

    game_moods, _ = bgm_drive_sync.infer_bgm_mood_from_script(
        title="Pha bóp team ám ảnh luôn anh em",
        segments=[{"vi_text": "Cười xỉu với pha này"}],
        translation_mode="gaming_comedy",
        profile_slug="game_thu_tau_hai",
        script_bgm_mood=["funny", "upbeat"],
    )
    assert "horror" not in game_moods
    assert game_moods[0] == "funny"

    # 2. Stale has_vocal=false with vocal_check="có lời" is still flagged vocal
    assert bgm_drive_sync.is_likely_vocal_track("upbeat_my_sunset_feint.m4a", "My Sunset — Feint", tracks[2]) is True

    # 3. Cooking/Beach/Magic/Lifestyle/Shopping NEVER pick EDM or Phonk even when lofi+gentle are in recent_filenames and Gemini asks for upbeat/edm
    for t_mode, p_slug in (
        ("cooking_home", "ngon_nhu_me_nau"),
        ("genz_viet", "san_anh_bo_bien"),
        ("dung_tin_doi_mat", "dung_tin_doi_mat"),
        ("life_hacks", "hay_ho_moi_ngay"),
        ("sam_do_moi", "sam_do_moi"),
    ):
        picked = bgm_drive_sync.select_bgm_for_script(
            "auto_ai",
            title="Video nấu ăn bữa cơm gia đình",
            segments=[{"vi_text": "Cuối cùng bày ra đĩa rất đẹp"}],
            translation_mode=t_mode,
            profile_slug=p_slug,
            script_bgm_mood=["upbeat", "edm", "phonk"],
            recent_filenames=["lofi_bossa_antigua.mp3", "gentle_windy_hill_vu_chung.m4a", "curious_arcadia.mp3"],
            manifest_path=manifest_path,
            bgm_dir=bgm_dir,
        )
        assert picked is not None
        assert picked["filename"] not in {
            "upbeat_unity_thefatrat.m4a",
            "upbeat_paris_else.m4a",
            "upbeat_my_sunset_feint.m4a",
            "phonk_phonk_ish.mp3",
        }, f"Leaked gaming EDM/Phonk into {(t_mode, p_slug)}: {picked}"

    # 4. Pure random for non-gaming ALSO excludes EDM/Phonk
    rand_cook = bgm_drive_sync.select_bgm_for_script(
        "random",
        translation_mode="cooking_home",
        profile_slug="ngon_nhu_me_nau",
        recent_filenames=["lofi_bossa_antigua.mp3", "gentle_windy_hill_vu_chung.m4a"],
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert rand_cook is not None
    assert rand_cook["filename"] == "upbeat_carefree.mp3"

    # 5. Gaming channel CAN pick EDM and Phonk cleanly
    game_edm = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        title="Highlight cực cháy",
        segments=[{"vi_text": "Pha xử lý tốc độ cao"}],
        translation_mode="gaming_comedy",
        profile_slug="game_thu_tau_hai",
        script_bgm_mood=["edm"],
        manifest_path=manifest_path,
        bgm_dir=bgm_dir,
    )
    assert game_edm is not None
    assert game_edm["filename"] in {"upbeat_unity_thefatrat.m4a", "upbeat_paris_else.m4a"}
    assert game_edm["category"] == "edm"

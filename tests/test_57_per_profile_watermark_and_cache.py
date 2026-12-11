import io
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image


def _ensure_paths():
    root = Path(__file__).resolve().parents[1]
    for p in (str(root), str(root / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    return root


def _png_bytes(size=(256, 256), color=(20, 120, 220)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_resolve_channel_watermark_cache_first_and_isolated_by_profile(tmp_path):
    _ensure_paths()
    import vault_manager
    import watermark_helper

    logos_dir = tmp_path / "logos"
    logos_dir.mkdir(parents=True)
    cache_file = tmp_path / "autopub_accounts_cache.json"
    profiles_file = tmp_path / "vault_profiles.json"

    img_sam = _png_bytes((200, 200), (255, 0, 0))
    img_hay = _png_bytes((200, 200), (0, 255, 0))
    (logos_dir / "db_acc_sam.png").write_bytes(img_sam)
    (logos_dir / "db_acc_sam.url").write_text("https://cdn.example.com/sam.jpg", encoding="utf-8")
    (logos_dir / "db_acc_hay.png").write_bytes(img_hay)
    (logos_dir / "db_acc_hay.url").write_text("https://cdn.example.com/hay.jpg", encoding="utf-8")

    accounts_data = [
        {"id": "acc_sam", "platform": "FACEBOOK", "platformAccountId": "111", "accountName": "Sắm Đồ Mới", "avatarUrl": "https://cdn.example.com/sam.jpg"},
        {"id": "acc_hay", "platform": "FACEBOOK", "platformAccountId": "222", "accountName": "Hay Ho Mỗi Ngày", "avatarUrl": "https://cdn.example.com/hay.jpg"},
    ]
    cache_file.write_text(json.dumps(accounts_data), encoding="utf-8")

    def fake_get_profile(vault, slug):
        if slug == "sam_do_moi":
            return {"slug": "sam_do_moi", "name": "Sắm Đồ Mới", "account_ids": ["acc_sam"]}
        return {"slug": "hay_ho_moi_ngay", "name": "Hay Ho Mỗi Ngày", "account_ids": ["acc_hay"]}

    with patch.object(watermark_helper, "LOGOS_DIR", logos_dir), \
         patch.object(watermark_helper, "_accounts_cache_path", return_value=cache_file), \
         patch.object(vault_manager, "get_profile", side_effect=fake_get_profile), \
         patch("requests.get") as mock_get:
        res_sam = watermark_helper.resolve_channel_watermark_from_db(vault="reup", profile_slug="sam_do_moi", force_refresh=False)
        res_hay = watermark_helper.resolve_channel_watermark_from_db(vault="reup", profile_slug="hay_ho_moi_ngay", force_refresh=False)
        # Cache-first: zero HTTP requests during normal preview/render
        mock_get.assert_not_called()

    assert res_sam["account_id"] == "acc_sam"
    assert res_sam["channel_name"] == "Sắm Đồ Mới"
    assert Path(res_sam["logo_path"]).name == "db_acc_sam.png"
    assert res_hay["account_id"] == "acc_hay"
    assert res_hay["channel_name"] == "Hay Ho Mỗi Ngày"
    assert Path(res_hay["logo_path"]).name == "db_acc_hay.png"
    assert profiles_file.parent == tmp_path


def test_force_refresh_fetches_db_with_bearer_and_replaces_cached_logo(tmp_path):
    _ensure_paths()
    import vault_manager
    import watermark_helper

    logos_dir = tmp_path / "logos"
    logos_dir.mkdir(parents=True)
    cache_file = tmp_path / "autopub_accounts_cache.json"
    (logos_dir / "db_acc_sam.jpg").write_bytes(_png_bytes((200, 200), (10, 10, 10)))
    (logos_dir / "db_acc_sam.url").write_text("https://cdn.example.com/old_sam.jpg", encoding="utf-8")
    cache_file.write_text(json.dumps([
        {"id": "acc_sam", "platform": "FACEBOOK", "platformAccountId": "111", "accountName": "Sắm Đồ Mới Old", "avatarUrl": "https://cdn.example.com/old_sam.jpg"}
    ]), encoding="utf-8")

    fresh_accounts = [
        {"id": "acc_sam", "platform": "FACEBOOK", "platformAccountId": "111", "accountName": "Sắm Đồ Mới", "avatarUrl": "https://cdn.example.com/new_sam.jpg"}
    ]
    new_png = _png_bytes((320, 320), (80, 200, 120))

    def fake_requests_get(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "/social-accounts" in url:
            assert kwargs["headers"].get("Authorization") == "Bearer jwt_secret_123"
            resp.content = json.dumps(fresh_accounts).encode("utf-8")
            resp.json.return_value = fresh_accounts
        else:
            resp.headers = {"Content-Type": "image/png"}
            resp.content = new_png
        return resp

    with patch.object(watermark_helper, "LOGOS_DIR", logos_dir), \
         patch.object(watermark_helper, "_accounts_cache_path", return_value=cache_file), \
         patch.object(vault_manager, "sync_profiles_from_autopub_accounts") as mock_sync, \
         patch.object(vault_manager, "get_profile", return_value={"slug": "sam_do_moi", "name": "Sắm Đồ Mới", "account_ids": ["acc_sam"]}), \
         patch("requests.get", side_effect=fake_requests_get):
        res = watermark_helper.resolve_channel_watermark_from_db(
            vault="reup",
            profile_slug="sam_do_moi",
            force_refresh=True,
            auth_token="jwt_secret_123",
        )

    mock_sync.assert_called_once()
    assert res["channel_name"] == "Sắm Đồ Mới"
    assert res["cached"] is False
    # Old .jpg replaced by fresh .png
    assert not (logos_dir / "db_acc_sam.jpg").exists()
    assert (logos_dir / "db_acc_sam.png").is_file()
    assert res["logo_path"].endswith("db_acc_sam.png")


def test_reup_pipeline_and_app_ui_profile_watermark_wiring():
    root = _ensure_paths()
    pipe_text = (root / "src" / "reup_pipeline.py").read_text(encoding="utf-8")
    ui_text = (root / "app_ui.py").read_text(encoding="utf-8")

    assert "eff_profile_slug = str(profile_slug or cfg.get(\"default_profile_slug\") or \"default\").strip() or \"default\"" in pipe_text
    assert "profile_slug=eff_profile_slug" in pipe_text
    assert "profile_slug=str(cfg.get(\"default_profile_slug\") or \"default\")" not in pipe_text

    assert "this.loadDbWatermarkPreview('reup', false);" in ui_text
    assert "loadDbWatermarkPreview('reup', true)" in ui_text
    assert "loadDbWatermarkPreview('threads', true)" in ui_text
    assert "force_refresh=refresh" in ui_text

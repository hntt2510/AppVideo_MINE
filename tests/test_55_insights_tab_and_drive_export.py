import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_app_ui_includes_insights_tab_and_mixin():
    root = Path(__file__).resolve().parents[1]
    app_ui_text = (root / "app_ui.py").read_text(encoding="utf-8")

    assert '<script src="/static/js/insights_mixin.js"></script>' in app_ui_text
    assert "mixins: [window.AutopubMixin, window.InsightsMixin]" in app_ui_text
    assert "currentTab = 'insights'; loadInsightsOverview();" in app_ui_text
    assert "Insights &amp; Hiệu Suất" in app_ui_text
    assert "v-show=\"currentTab === 'insights'\"" in app_ui_text
    assert "insights: { group: 'Tổng Quan', title: 'Insights & Hiệu Suất' }" in app_ui_text


def test_insights_mixin_js_syntax_and_vercel_bundle_export():
    root = Path(__file__).resolve().parents[1]
    mixin_path = root / "static" / "js" / "insights_mixin.js"
    assert mixin_path.is_file()

    proc = subprocess.run(["node", "--check", str(mixin_path)], capture_output=True, text=True)
    assert proc.returncode == 0, f"node --check failed: {proc.stderr}"

    web_mixin = root / "web" / "insights_mixin.js"
    web_index = root / "web" / "index.html"
    assert web_mixin.is_file()
    assert web_index.is_file()

    html_text = web_index.read_text(encoding="utf-8")
    assert 'src="/insights_mixin.js"' in html_text
    assert 'src="/static/js/insights_mixin.js"' not in html_text
    assert "v-show=\"currentTab === 'insights'\"" in html_text


def test_upload_insights_snapshot_to_drive_strips_secrets_and_targets_08_analytics(tmp_path):
    import sys

    root = Path(__file__).resolve().parents[1]
    src_dir = str(root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    import gdrive_uploader

    mock_session = MagicMock()
    tok_resp = MagicMock()
    tok_resp.status_code = 200
    tok_resp.json.return_value = {"accessToken": "ya29.test-token", "folderId": "root_ai_ws"}
    mock_session.get.return_value = tok_resp

    with patch.object(gdrive_uploader, "ensure_drive_subfolder", return_value="folder_08_analytics") as mock_ensure, \
         patch.object(gdrive_uploader, "upsert_json_file_in_drive_folder", return_value={"id": "file_ins_1", "name": "insights_snapshot.json"}) as mock_upsert:
        res = gdrive_uploader.upload_insights_snapshot_to_drive(
            final_dir=tmp_path,
            api_base="https://autopub.example.com/api",
            auth_headers={"x-user-id": "user-1"},
            snapshot_payload={
                "summary": {"totalViews": 99000},
                "access_token": "MUST_BE_STRIPPED",
                "accounts": [{"id": "acc-1", "accountName": "Hay Ho Moi Ngay", "api_key": "SECRET"}],
            },
            session=mock_session,
        )

    assert res["analytics_folder_id"] == "folder_08_analytics"
    assert res["file_name"] == "insights_snapshot.json"
    mock_ensure.assert_called_once_with(
        "ya29.test-token",
        "root_ai_ws",
        gdrive_uploader.AI_WORKSPACE_STAGE_FOLDERS["analytics"],
        session=mock_session,
    )
    sent_payload = mock_upsert.call_args.kwargs["payload"]
    assert "access_token" not in sent_payload
    assert "api_key" not in sent_payload["accounts"][0]
    assert sent_payload["summary"]["totalViews"] == 99000


def test_flask_export_insights_drive_route_enriches_vault_profiles(tmp_path):
    import sys

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    src_dir = str(root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    import app_ui
    import gdrive_uploader
    import vault_manager

    fake_profiles = [{"name": "Hay Ho Mỗi Ngày", "slug": "hay_ho_moi_ngay", "account_ids": ["acc-fb-1"]}]
    captured = {}

    def fake_upload(**kwargs):
        captured.update(kwargs)
        return {"analytics_folder_id": "fld_08", "file_id": "f1", "file_name": "insights_snapshot.json", "updated_at": "2026-12-11T00:00:00Z"}

    client = app_ui.app.test_client()
    with patch.object(vault_manager, "load_profiles", return_value=fake_profiles), \
         patch.object(gdrive_uploader, "build_drive_auth_headers", return_value={"x-user-id": "u1"}), \
         patch.object(gdrive_uploader, "upload_insights_snapshot_to_drive", side_effect=fake_upload):
        resp = client.post(
            "/api/insights/export_drive",
            data=json.dumps({
                "snapshot": {
                    "summary": {"totalViews": 12345},
                    "accounts": [{"id": "acc-fb-1", "platform": "FACEBOOK", "accountName": "Hay Ho Page"}],
                }
            }),
            content_type="application/json",
        )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["file_name"] == "insights_snapshot.json"
    enriched_accounts = captured["snapshot_payload"]["accounts"]
    assert enriched_accounts[0]["vault_profiles"] == ["Hay Ho Mỗi Ngày"]

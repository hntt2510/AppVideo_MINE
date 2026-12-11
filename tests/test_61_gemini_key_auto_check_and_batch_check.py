"""
TEST MODULE 61: GEMINI API KEY AUTO-CHECK ON ADD, SINGLE CHECK & BATCH CHECK/DELETE
==================================================================================
Kiểm tra:
  - db_store.check_gemini_key_live (OK, 403 fatal, 429 quota, fallback 404 -> model dự phòng)
  - db_store.check_gemini_keys_batch & delete_error_gemini_keys trên SQLite cô lập
  - Flask endpoints:
      * POST /api/gemini_keys (tự động check từng key khi thêm 1 hoặc nhiều key; từ chối key lỗi)
      * POST /api/gemini_keys/<id>/check (check thủ công 1 key)
      * POST /api/gemini_keys/check (check nhiều key / toàn bộ pool)
      * POST /api/gemini_keys/delete_batch (xóa tất cả key lỗi hoặc key đã chọn)
"""

import os
import sys
import types
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import db_store
import app_ui


def _make_fake_genai(behavior_by_key):
    class _FakeModels:
        def __init__(self, api_key):
            self.api_key = api_key

        def generate_content(self, model, contents):
            fn = behavior_by_key[self.api_key]
            text = fn(model, contents)
            return types.SimpleNamespace(text=text)

    class _FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = _FakeModels(api_key)

    return types.SimpleNamespace(Client=_FakeClient)


def test_check_gemini_key_live_statuses():
    def ok_fn(model, contents):
        return "OK"

    def err_403(model, contents):
        raise RuntimeError("403 PERMISSION_DENIED: free tier not available")

    def err_429(model, contents):
        raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")

    def fallback_404(model, contents):
        if model == "gemini-3.5-flash-lite":
            raise RuntimeError("404 NOT_FOUND")
        return "OK"

    fake_genai = _make_fake_genai({
        "k_ok": ok_fn,
        "k_403": err_403,
        "k_429": err_429,
        "k_404": fallback_404,
    })

    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    with patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai}):
        r_ok = db_store.check_gemini_key_live("k_ok")
        assert r_ok["ok"] is True
        assert r_ok["status"] == "ok"
        assert r_ok["model"] == "gemini-3.5-flash-lite"

        r_403 = db_store.check_gemini_key_live("k_403")
        assert r_403["ok"] is False
        assert r_403["status"] == "invalid"
        assert r_403["fatal"] is True

        r_429 = db_store.check_gemini_key_live("k_429")
        assert r_429["ok"] is False
        assert r_429["status"] == "quota"
        assert r_429["fatal"] is False

        r_fb = db_store.check_gemini_key_live("k_404")
        assert r_fb["ok"] is True
        assert r_fb["model"] == "gemini-3.5-flash"


def test_batch_check_and_delete_error_keys_isolated(tmp_path):
    db_file = str(tmp_path / "keys.db")
    with patch.object(db_store, "_sb_client", return_value=(None, "default")):
        k1 = db_store.add_gemini_key("AIzaGoodKey0000000001111", label="Good", db_path=db_file)
        k2 = db_store.add_gemini_key("AIzaBadKey00000000002222", label="Bad", db_path=db_file)

        def fake_live(api_key, timeout_ms=12000):
            if "Good" in api_key:
                return {"ok": True, "status": "ok", "fatal": False, "model": "gemini-3.5-flash-lite", "error": ""}
            return {"ok": False, "status": "invalid", "fatal": True, "model": "gemini-3.5-flash-lite", "error": "403 PERMISSION_DENIED"}

        with patch.object(db_store, "check_gemini_key_live", side_effect=fake_live):
            summary = db_store.check_gemini_keys_batch(db_path=db_file)
            assert summary["checked_count"] == 2
            assert summary["ok_count"] == 1
            assert summary["error_count"] == 1

            listed = {x["id"]: x for x in db_store.list_gemini_keys(db_path=db_file)}
            assert listed[k1["id"]]["error_count"] == 0
            assert listed[k2["id"]]["error_count"] >= 1
            assert "403 PERMISSION_DENIED" in listed[k2["id"]]["last_error"]

            deleted = db_store.delete_error_gemini_keys(db_path=db_file)
            assert deleted == 1
            remaining = db_store.list_gemini_keys(db_path=db_file)
            assert len(remaining) == 1
            assert remaining[0]["id"] == k1["id"]


def test_flask_gemini_keys_auto_check_single_batch_and_delete(tmp_path):
    db_file = str(tmp_path / "flask_keys.db")
    client = app_ui.app.test_client()

    def fake_live(api_key, timeout_ms=12000):
        if "VALID" in api_key:
            return {"ok": True, "status": "ok", "fatal": False, "model": "gemini-3.5-flash-lite", "error": ""}
        if "QUOTA" in api_key:
            return {"ok": False, "status": "quota", "fatal": False, "model": "gemini-3.5-flash-lite", "error": "429 RESOURCE_EXHAUSTED"}
        return {"ok": False, "status": "invalid", "fatal": True, "model": "gemini-3.5-flash-lite", "error": "403 PERMISSION_DENIED"}

    with (
        patch.object(app_ui, "load_mod", return_value=db_store),
        patch.object(db_store, "_sb_client", return_value=(None, "default")),
        patch.object(db_store, "DB_PATH", db_file),
        patch.object(db_store, "check_gemini_key_live", side_effect=fake_live),
    ):
        # 1. Thêm 1 key lỗi -> tự động check chặn lại, trả 400
        res_bad = client.post("/api/gemini_keys", json={"api_key": "AIzaBADKEY_000001"})
        assert res_bad.status_code == 400
        d_bad = res_bad.get_json()
        assert d_bad["success"] is False
        assert d_bad["added_count"] == 0
        assert d_bad["rejected_count"] == 1
        assert len(d_bad["keys"]) == 0

        # 2. Thêm nhiều key cùng lúc (2 valid + 1 quota) -> lưu 2 valid, từ chối 1 quota
        res_mix = client.post("/api/gemini_keys", json={
            "api_key": "AIzaVALID_KEY_0001\nAIzaQUOTA_KEY_0002, AIzaVALID_KEY_0003"
        })
        assert res_mix.status_code == 200
        d_mix = res_mix.get_json()
        assert d_mix["success"] is True
        assert d_mix["added_count"] == 2
        assert d_mix["rejected_count"] == 1
        assert len(d_mix["keys"]) == 2

        # 3. Thêm 1 key bypass verify để giả lập key cũ bỗng bị lỗi về sau
        res_legacy = client.post("/api/gemini_keys", json={"api_key": "AIzaBROKEN_LEGACY_0004", "verify": False})
        assert res_legacy.status_code == 200
        legacy_id = res_legacy.get_json()["key"]["id"]

        # 4. Check thủ công 1 key -> ghi nhận lỗi
        res_one = client.post(f"/api/gemini_keys/{legacy_id}/check", json={})
        assert res_one.status_code == 200
        d_one = res_one.get_json()
        assert d_one["result"]["ok"] is False
        assert d_one["error_count"] == 1

        # 5. Check hàng loạt toàn bộ key
        res_all = client.post("/api/gemini_keys/check", json={})
        assert res_all.status_code == 200
        d_all = res_all.get_json()
        assert d_all["checked_count"] == 3
        assert d_all["ok_count"] == 2
        assert d_all["error_count"] == 1

        # 6. Xóa hàng loạt key đang lỗi
        res_del_err = client.post("/api/gemini_keys/delete_batch", json={"failed_only": True})
        assert res_del_err.status_code == 200
        d_del = res_del_err.get_json()
        assert d_del["deleted_count"] == 1
        assert len(d_del["keys"]) == 2
        assert all(x["id"] != legacy_id for x in d_del["keys"])

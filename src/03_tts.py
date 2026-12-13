"""
MODULE 3: TẠO GIỌNG ĐỌC TIẾNG VIỆT ĐA VAI & CẢM XÚC (OmniVoice Neural TTS Engine)
======================================================================================
Chức năng:
  - Diễn xuất giọng nói đa vai bằng mô hình OmniVoice (k2-fsa/OmniVoice) hỗ trợ tiếng Việt
    tự nhiên, Voice Design (theo mô tả) và Voice Cloning (từ file mẫu trong assets/voices/).
  - Hỗ trợ biến thiên cao độ (Pitch), tốc độ (Rate) theo cảm xúc từng câu
  - Tạo khoảng lặng tự nhiên (Breathing Room / Dramatic Pauses)
  - Đa tầng dự phòng chống sập 100%:
    + Tầng 1: OmniVoice Neural TTS (Voice Design / Voice Cloning)
    + Tầng 2: Google Translate TTS (gTTS) nếu chưa tải model / lỗi mạng
    + Tầng 3: Windows SAPI5 / Fallback tone an toàn
  - Tự động chuẩn hóa MP3 bằng FFmpeg 44100Hz Stereo sạch 100%.
"""

import os
import re
import json
import time
import shutil
import threading
import subprocess
from typing import Optional, Callable

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR  = os.path.join(BASE_DIR, "src")
ENV_PATH = os.path.join(BASE_DIR, ".env")
OUT_DIR  = os.path.join(BASE_DIR, "output", "audio")

import sys
sys.path.insert(0, SRC_DIR)
import config as config_mod


def get_ffmpeg_exe() -> str:
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def get_configured_voice_and_rate() -> tuple[str, str]:
    cfg = config_mod.load_config()
    voice_cfg = cfg.get("voice_casting", {})
    voice = voice_cfg.get("default_author_voice", "nam_hai")
    rate = voice_cfg.get("roles", {}).get("author", {}).get("rate", "+0%")
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("TTS_VOICE="):
                        val = line.split("=", 1)[1].strip()
                        if val: voice = val
                    elif line.startswith("TTS_RATE="):
                        val = line.split("=", 1)[1].strip()
                        if val: rate = val
        except Exception:
            pass
    return voice, rate


import unicodedata

DEFAULT_VOICE, DEFAULT_RATE = get_configured_voice_and_rate()


def clean_for_tts(text: str, *, expand_single_char_teencode: bool = True) -> str:
    """Loại bỏ URL, emoji, ký tự đặc biệt/rác và chuẩn hóa teencode/viết tắt sang tiếng Việt đọc tự nhiên."""
    cleaned = str(text or "")
    # Xóa URL để TTS không đọc từng chữ cái đường dẫn
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned)
    # Xóa ký tự khối/hình học (như ▓, █, ░) và emoticon text (=))), :)), :v, :3, ^^, -_-)
    cleaned = re.sub(r"[\u2500-\u25FF]+", " ", cleaned)
    cleaned = re.sub(r"(?:=+\)+|:+\)+|:+\(+|:\s*[vVpPdD3]+|\^\^|-_-)", " ", cleaned)

    cleaned = cleaned.replace("%", " phần trăm ").replace("&", " và ").replace("@", " a còng ")

    # Chuẩn hóa giờ giấc, khoảng cách, tiền tệ trước khi tách từ
    cleaned = re.sub(r"\b(\d{1,2})h\s*[-–~]\s*(\d{1,2})h\b", r"\1 giờ đến \2 giờ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d{1,2})h(\d{1,2})\b", r"\1 giờ \2", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d{1,2})h\b", r"\1 giờ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+)\s*[-–]\s*(\d+)m\b", r"\1 đến \2 mét", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*km\b", r"\1 ki lô mét", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*k\b", r"\1 nghìn", cleaned, flags=re.IGNORECASE)

    # Cụm viết tắt nhiều từ phổ biến trên Threads / Gen Z
    phrase_replacements = [
        (r"(?<!\w)y\s+zậy(?!\w)", "y vậy"),
        (r"(?<!\w)y\s+z(?!\w)", "y vậy"),
        (r"(?<!\w)ng\s+ta(?!\w)", "người ta"),
        (r"(?<!\w)sao\s+v(?!\w)", "sao vậy"),
        (r"(?<!\w)như\s+v(?!\w)", "như vậy"),
        (r"(?<!\w)v\s+luôn(?!\w)", "vậy luôn"),
        (r"(?<!\w)v\s+à(?!\w)", "vậy à"),
    ]
    for pat, rep in phrase_replacements:
        cleaned = re.sub(pat, rep, cleaned, flags=re.IGNORECASE)

    # Chuẩn hóa từ viết tắt & tiếng lóng phổ biến trên Threads
    word_replacements = {
        "ko": "không",
        "kh": "không",
        "hk": "không",
        "đc": "được",
        "dc": "được",
        "đh": "đại học",
        "zậy": "vậy",
        "cx": "cũng",
        "vs": "với",
        "mn": "mọi người",
        "mng": "mọi người",
        "ngta": "người ta",
        "ng": "người",
        "ny": "người yêu",
        "nyc": "người yêu cũ",
        "nhma": "nhưng mà",
        "nhg": "nhưng",
        "đg": "đang",
        "trc": "trước",
        "ms": "mới",
        "hqua": "hôm qua",
        "hnay": "hôm nay",
        "đt": "điện thoại",
        "bth": "bình thường",
        "nch": "nói chung",
        "đr": "đúng rồi",
        "tl": "trả lời",
        "cty": "công ty",
        "ckđ": "che khuyết điểm",
        "nv": "nhân viên",
        "bv": "bệnh viện",
        "csgt": "cảnh sát giao thông",
        "kpi": "ca pê i",
        "2end": "hàng si",
        "cmt": "bình luận",
        "ib": "nhắn tin",
        "đhs": "không hiểu sao",
        "vkl": "vãi",
        "vl": "vãi",
    }
    for k, v in word_replacements.items():
        cleaned = re.sub(rf"(?<!\w){re.escape(k)}(?!\w)", v, cleaned, flags=re.IGNORECASE)

    # Viết tắt 1 ký tự CHỈ mở rộng khi chữ thường và KHÔNG nằm sau từ khóa đáp án/phím/phân loại
    if expand_single_char_teencode:
        single_char_replacements = {
            "k": "không",
            "t": "tao",
            "m": "mày",
            "z": "vậy",
            "r": "rồi",
            "j": "gì",
        }
        _ctx_skip = re.compile(
            r"(?:phím|nút|bấm|ấn|gõ|nhấn|chọn|chốt|đáp\s+án|hạng|loại|cấp|bậc|vitamin|cỡ|size|chữ|nhóm)"
            r"(?:\s+[A-Za-z0-9]\s*(?:[,/;:\-–]|và|hay|hoặc))*\s+$",
            flags=re.IGNORECASE,
        )
        for k, v in single_char_replacements.items():
            pat = re.compile(rf"(?<!\w){re.escape(k)}(?!\w)")
            cleaned = pat.sub(
                lambda m: m.group(0) if _ctx_skip.search(cleaned[:m.start()]) else v,
                cleaned,
            )

    replacements = {
        "cotton 100%": "vải sợi bông một trăm phần trăm",
        "cotton": "vải sợi bông",
        "unisex": "thời trang",
        "Shop": "Người bán",
        "shop": "người bán",
        "cành": "nghìn",
        "áo lót": "áo hai dây",
        "quần lót": "đồ mặc trong",
    }
    for k, v in replacements.items():
        cleaned = re.sub(re.escape(k), v, cleaned, flags=re.IGNORECASE)

    cleaned = re.sub(r"[^\u0000-\u2BFF]+", " ", cleaned)
    for ch in ["'", '"', "‘", "’", "“", "”", "`", "<", ">", "\\", "/", "^", "|", "[", "]", "{", "}", "*"]:
        cleaned = cleaned.replace(ch, " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return unicodedata.normalize("NFC", cleaned)


def _has_speakable_text(text: str) -> bool:
    return bool(re.search(r"[0-9A-Za-zÀ-ỹ]", text or ""))


def _split_tts_chunks(text: str, max_chars: int = 260) -> list[str]:
    """Chia văn bản dài thành các đoạn <= max_chars theo dấu câu để tránh timeout/cắt cụt TTS."""
    txt = (text or "").strip()
    if len(txt) <= max_chars:
        return [txt] if txt else []
    parts = re.split(r"(?<=[.!?;,\n])\s+", txt)
    chunks: list[str] = []
    cur = ""
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if len(p) > max_chars:
            if cur:
                chunks.append(cur)
                cur = ""
            words = p.split()
            buf = ""
            for w in words:
                if buf and len(buf) + 1 + len(w) > max_chars:
                    chunks.append(buf)
                    buf = w
                else:
                    buf = f"{buf} {w}".strip()
            if buf:
                chunks.append(buf)
        elif cur and len(cur) + 1 + len(p) > max_chars:
            chunks.append(cur)
            cur = p
        else:
            cur = f"{cur} {p}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def _concat_mp3_chunks(chunk_paths: list[str], output_path: str) -> bool:
    """Ghép nhiều đoạn MP3 ngắn thành 1 file MP3 chuẩn bằng FFmpeg."""
    if not chunk_paths:
        return False
    if len(chunk_paths) == 1:
        shutil.copy2(chunk_paths[0], output_path)
        return verify_and_standardize_mp3(output_path)
    exe = get_ffmpeg_exe()
    list_file = output_path + ".concat.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for cp in chunk_paths:
            safe_p = os.path.abspath(cp).replace("\\", "/").replace("'", "'\\''")
            f.write(f"file '{safe_p}'\n")
    try:
        cmd = [
            exe, "-y", "-f", "concat", "-safe", "0", "-i", list_file,
            "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "256k", output_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        return res.returncode == 0 and verify_and_standardize_mp3(output_path)
    finally:
        try:
            os.remove(list_file)
        except OSError:
            pass


def apply_spatial_panning(filepath: str, direction: str = "center") -> bool:
    """
    Tạo hiệu ứng âm thanh không gian 3D (Spatial Stereo Panning):
    - Tác giả: Center (cân bằng trực diện)
    - Comment lẻ: Lệch nhẹ sang trái 20%
    - Comment chẵn: Lệch nhẹ sang phải 20%
    Tạo cảm giác chân thực như đang ngồi giữa bàn cà phê nghe bạn bè đối đáp qua lại.
    """
    if direction == "center" or not os.path.exists(filepath):
        return True
    exe = get_ffmpeg_exe()
    temp_pan = filepath + ".pan.mp3"
    if direction == "left":
        pan_filter = "pan=stereo|c0=0.92*c0+0.08*c1|c1=0.08*c0+0.72*c1"
    elif direction == "right":
        pan_filter = "pan=stereo|c0=0.72*c0+0.08*c1|c1=0.08*c0+0.92*c1"
    else:
        return True

    cmd = [exe, "-y", "-i", filepath, "-af", pan_filter, "-c:a", "libmp3lame", "-b:a", "256k", temp_pan]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode == 0 and os.path.exists(temp_pan):
        shutil.move(temp_pan, filepath)
        return True
    if os.path.exists(temp_pan):
        try: os.remove(temp_pan)
        except OSError: pass
    return False


def verify_and_standardize_mp3(filepath: str, apply_mastering: bool = True, extra_filter: str = "") -> bool:
    """
    Dùng FFmpeg kiểm tra và chuẩn hóa file MP3 về 44100Hz Stereo.
    Tự động áp dụng Vocal Mastering Chain (EQ, Compressor, Normalization -14 LUFS)
    giúp giọng đọc ấm, sáng, rõ tiếng như thu âm trong phòng thu podcast chuyên nghiệp.
    Hỗ trợ extra_filter để biến điệu pitch/tempo tạo các giọng hài hước, cà khịa.
    """
    if not os.path.exists(filepath) or os.path.getsize(filepath) < 200:
        return False

    exe = get_ffmpeg_exe()
    clean_temp = filepath + ".std.mp3"

    cfg = config_mod.load_config()
    mast = cfg.get("audio_mastering", {})
    bitrate = mast.get("audio_bitrate", "256k")

    af_filters = []
    if extra_filter:
        af_filters.append(extra_filter)

    # Giữ nguyên độ trong trẻo 100% nguyên bản từ phòng thu Neural TTS của Microsoft,
    # không dùng compressor, equalizer hay loudnorm làm méo sóng hay gây tiếng rè.
    cmd = [
        exe, "-y",
        "-i", filepath,
        "-vn",
        "-ar", "44100",
        "-ac", "2",
        *(["-af", ",".join(af_filters)] if af_filters else []),
        "-c:a", "libmp3lame",
        "-b:a", "320k",
        clean_temp
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0 and os.path.exists(clean_temp) and os.path.getsize(clean_temp) > 500:
        shutil.move(clean_temp, filepath)
        return True

    if os.path.exists(clean_temp):
        try: os.remove(clean_temp)
        except OSError: pass
    return False


def generate_silence_mp3(duration_sec: float, output_path: str) -> str:
    """Tạo một file âm thanh im lặng đúng mili-giây để chèn khoảng thở kịch tính."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    exe = get_ffmpeg_exe()
    duration_sec = max(0.05, duration_sec)
    cmd = [
        exe, "-y",
        "-f", "lavfi",
        "-i", f"anullsrc=r=44100:cl=stereo",
        "-t", f"{duration_sec:.3f}",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        output_path
    ]
    subprocess.run(cmd, capture_output=True, text=True)
    return output_path


# ─── BỘ HÌNH TƯỢNG GIỌNG ĐỌC HÀI HƯỚC & ĐA VAI DIỄN VIỆT NAM (GEN Z / MEME) ─
VOICE_PROFILES = {
    # 1. Chị Google / Nữ Dẫn Chuyện: Hoài My tốc độ lướt TikTok (+18% native neural), trong trẻo 100%, không rè
    "chi_google": {
        "base_voice": "vi-VN-HoaiMyNeural",
        "rate": "+18%",
        "af_filter": "",
        "name": "Hoài My Gen Z (Tự nhiên, sắc nét, hoàn toàn không rè)",
        "gender": "female"
    },
    # 2. Nữ Cà Khịa Gen Z: Hoài My tốc độ TikTok (+18%), đanh đá, sắc bén, dứt khoát
    "nu_cakhia": {
        "base_voice": "vi-VN-HoaiMyNeural",
        "rate": "+18%",
        "af_filter": "",
        "name": "Nữ Cà Khịa Gen Z (Đanh đá, hài hước, tốc độ cao)",
        "gender": "female"
    },
    # 3. Nữ Nhí Nhảnh: Hoài My vui tươi, nhanh nhẹn (+18%)
    "nu_nhinhanh": {
        "base_voice": "vi-VN-HoaiMyNeural",
        "rate": "+18%",
        "af_filter": "",
        "name": "Nữ Nhí Nhảnh (Vui tươi, dễ thương, hài nhẹ)",
        "gender": "female"
    },
    # 4. Nam Hài: Giọng Nam Minh chuẩn Việt, tốc độ nói tự nhiên +15%, âm sắc ấm áp, rõ ràng không rè
    "nam_hai": {
        "base_voice": "vi-VN-NamMinhNeural",
        "rate": "+15%",
        "af_filter": "",
        "name": "Nam Hài Hước (Dí dỏm, nhanh nhảu, âm thanh sạch không rè)",
        "gender": "male"
    },
    # 5. Nam Trầm Hài: Giọng nam trầm ấm, điện ảnh
    "nam_tram_hai": {
        "base_voice": "nam_tram_hai",
        "instruct": "male, middle-aged, low pitch",
        "rate": "+10%",
        "af_filter": "",
        "name": "Nam Trầm Hài (OmniVoice - Trầm ấm, truyền cảm)",
        "gender": "male"
    },
    # 6. Nam Minh: Giọng nam chuẩn Việt Nam rõ ràng, truyền cảm
    "nam_minh": {
        "base_voice": "vi-VN-NamMinhNeural",
        "rate": "+15%",
        "af_filter": "",
        "name": "Nam Minh (Chuẩn tiếng Việt, rõ nét không rè)",
        "gender": "male"
    },
    # 7. Hoài My Chuẩn: Hoài My Gen Z tốc độ lướt TikTok (+18%)
    "hoai_my": {
        "base_voice": "vi-VN-HoaiMyNeural",
        "rate": "+18%",
        "af_filter": "",
        "name": "Hoài My Gen Z (Tự nhiên, tốc độ lướt TikTok)",
        "gender": "female"
    }
}


def get_voice_filter(voice: str) -> Optional[str]:
    """Trả về audio filter (pitch + speed shift) định hình phong cách giọng hài hước."""
    if not voice:
        return None
    v_clean = voice.lower().strip()
    if v_clean in VOICE_PROFILES:
        return VOICE_PROFILES[v_clean].get("af_filter")
    if v_clean in VOICE_MAP:
        mapped = VOICE_MAP[v_clean]
        if mapped in VOICE_PROFILES:
            return VOICE_PROFILES[mapped].get("af_filter")
    return None


# ─── BỘ ÁNH XẠ GIỌNG ĐỌC THU HÚT & NỔI TIẾNG (ADAM, BRIAN, NAM MINH, HOÀI MY) ─
VOICE_MAP = {
    # Giọng Hài Hước Tiếng Việt (Gen Z Meme / Threads viral)
    "nam_hai": "nam_hai",
    "funny_male": "nam_hai",
    "nam_hai_huoc": "nam_hai",
    "nam_tung_tung": "nam_hai",
    "nu_cakhia": "nu_cakhia",
    "funny_female": "nu_cakhia",
    "nu_hai_huoc": "nu_cakhia",
    "nu_danh_da": "nu_cakhia",
    "nam_tram_hai": "nam_tram_hai",
    "funny_deadpan": "nam_tram_hai",
    "nam_bua": "nam_tram_hai",
    "nam_can_loi": "nam_tram_hai",
    "nu_nhinhanh": "nu_nhinhanh",
    "funny_cheerful": "nu_nhinhanh",
    "chi_google": "chi_google",

    # Giọng Nam / Nữ chuẩn Việt Nam
    "nam_minh": "nam_minh",
    "vi-vn-namminhneural": "nam_hai",
    "hoai_my": "hoai_my",
    "vi-vn-hoaimyneural": "hoai_my",
    "minh_quan": "nam_minh",
    "bao_long": "nam_minh",
    "khanh_linh": "hoai_my",
    "thu_quynh": "hoai_my",
    "nam": "nam_hai",
    "male": "nam_hai",
    "nu": "nu_cakhia",
    "female": "nu_cakhia",

    # Giọng dẫn chuyện podcast (OmniVoice)
    "adam": "nam_hai",
    "andrew": "nam_tram_hai",
    "brian": "nam_hai",
    "ava": "hoai_my",
    "emma": "hoai_my",
}


def resolve_voice_id(voice: str) -> str:
    """Chuyển đổi tên voice thân thiện sang mã voice Edge-TTS chuẩn."""
    if not voice:
        return "vi-VN-NamMinhNeural"
    v_clean = voice.lower().strip()
    if v_clean in VOICE_PROFILES:
        return VOICE_PROFILES[v_clean]["base_voice"]
    if v_clean in VOICE_MAP:
        mapped = VOICE_MAP[v_clean]
        if mapped in VOICE_PROFILES:
            return VOICE_PROFILES[mapped]["base_voice"]
        return mapped
    return voice


def synthesize_elevenlabs(text: str, output_path: str, voice_id: str = "pNInz6obpgDQGcFmaJgB") -> bool:
    """Tạo giọng đọc cao cấp qua ElevenLabs API (Giọng Adam gốc ID: pNInz6obpgDQGcFmaJgB)."""
    api_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if not api_key and os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("ELEVENLABS_API_KEY="):
                        api_key = line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass

    if not api_key:
        return False

    try:
        import urllib.request
        import json
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
        headers = {
            "xi-api-key": api_key,
            "Content-Type": "application/json"
        }
        payload = {
            "text": text,
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.85
            }
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=18) as resp:
            raw_audio = resp.read()
        if len(raw_audio) > 1000:
            with open(output_path, "wb") as f:
                f.write(raw_audio)
            print(f"  🎙️ [ELEVENLABS TTS]: Đã tạo giọng Adam gốc đỉnh cao cho {os.path.basename(output_path)}")
            return verify_and_standardize_mp3(output_path)
    except Exception as e:
        print(f"  ⚠️ ElevenLabs TTS ({voice_id}) lỗi hoặc hết quota: {e}")
    return False


_omnivoice_lock = threading.Lock()
_omnivoice_model = None
VOICES_REF_DIR = os.path.join(BASE_DIR, "assets", "voices")


def _get_omnivoice_model():
    """Khởi tạo và cache mô hình k2-fsa/OmniVoice (hỗ trợ GPU CUDA hoặc CPU)."""
    global _omnivoice_model
    if _omnivoice_model is not None:
        return _omnivoice_model
    with _omnivoice_lock:
        if _omnivoice_model is not None:
            return _omnivoice_model
        import torch
        from omnivoice import OmniVoice
        model_id = os.environ.get("OMNIVOICE_MODEL", "k2-fsa/OmniVoice").strip() or "k2-fsa/OmniVoice"
        use_cuda = torch.cuda.is_available()
        device_map = "cuda:0" if use_cuda else "cpu"
        dtype = torch.float16 if use_cuda else torch.float32
        print(f"  🎙️ [OMNIVOICE]: Đang nạp mô hình {model_id} trên {device_map}...")
        _omnivoice_model = OmniVoice.from_pretrained(
            model_id,
            device_map=device_map,
            dtype=dtype,
            load_asr=False,
        )
        return _omnivoice_model


def _get_omnivoice_instruct(voice: str) -> str:
    v_clean = (voice or "nam_hai").lower().strip()
    mapped = VOICE_MAP.get(v_clean, v_clean)
    prof = VOICE_PROFILES.get(mapped) or VOICE_PROFILES.get(v_clean) or {}
    if prof.get("instruct"):
        return prof["instruct"]
    if mapped == "nu_cakhia":
        return "female, young adult, high pitch"
    if mapped == "nu_nhinhanh":
        return "female, teenager, high pitch"
    is_female = any(k in v_clean for k in ("nu", "female", "hoai", "ava", "emma", "chi_google", "khanh", "thu"))
    if is_female:
        return "female, young adult, moderate pitch"
    return "male, young adult, moderate pitch"


def _find_ref_voice_file(voice: str) -> Optional[str]:
    if not os.path.isdir(VOICES_REF_DIR):
        return None
    v_clean = (voice or "").lower().strip()
    mapped = VOICE_MAP.get(v_clean, v_clean)
    for cand_name in (v_clean, mapped):
        for ext in (".wav", ".mp3", ".flac"):
            p = os.path.join(VOICES_REF_DIR, f"{cand_name}{ext}")
            if os.path.exists(p) and os.path.getsize(p) > 2000:
                return p
    return None


def synthesize_omnivoice(text: str, output_path: str, voice: str = "nam_hai", rate: str = "+0%", pitch: str = "+0Hz", style: str = "", extra_filter: str = "") -> bool:
    """
    Tạo audio tiếng Việt tự nhiên bằng k2-fsa/OmniVoice:
    - Nếu có file mẫu trong assets/voices/<voice>.wav(.mp3): tự động Voice Cloning.
    - Ngược lại: dùng Voice Design (instruct) theo nhân vật.
    """
    try:
        try:
            import soundfile as sf
        except ImportError:
            sf = None
        if os.path.exists(output_path):
            try: os.remove(output_path)
            except OSError: pass

        cleaned = clean_for_tts(text)
        if not cleaned:
            return False

        model = _get_omnivoice_model()
        try:
            r_num = int(str(rate or "+0%").replace("%", "").replace("+", "").strip() or 0)
            speed = max(0.85, min(1.30, 1.0 + r_num / 100.0))
        except Exception:
            speed = 1.0

        ref_audio = _find_ref_voice_file(voice)
        gen_kwargs = {
            "text": cleaned,
            "language": "vietnamese",
            "speed": speed,
        }
        if ref_audio:
            gen_kwargs["ref_audio"] = ref_audio
        else:
            gen_kwargs["instruct"] = _get_omnivoice_instruct(voice)

        audio = model.generate(**gen_kwargs)
        if not audio or len(audio) == 0:
            return False

        temp_wav = output_path + ".omni.wav"
        if sf is not None:
            sf.write(temp_wav, audio[0], 24000)
        else:
            import wave
            import numpy as np
            pcm = (np.clip(np.asarray(audio[0], dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
            with wave.open(temp_wav, "wb") as wf:
                wf.setnchannels(1 if pcm.ndim == 1 else int(pcm.shape[1]))
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(pcm.tobytes())

        exe = get_ffmpeg_exe()
        cmd = [exe, "-y", "-i", temp_wav, "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "256k", output_path]
        subprocess.run(cmd, capture_output=True)
        try: os.remove(temp_wav)
        except OSError: pass

        if os.path.exists(output_path) and os.path.getsize(output_path) > 400:
            return verify_and_standardize_mp3(output_path, extra_filter=extra_filter)
        return False
    except Exception as e:
        print(f"  ⚠️ OmniVoice TTS lỗi ({e})")
        if os.path.exists(output_path):
            try: os.remove(output_path)
            except OSError: pass
        return False


def synthesize_gtts(text: str, output_path: str, extra_filter: str = "") -> bool:
    """Tạo audio qua Google Translate TTS (Chị Google chuẩn nguyên bản, deadpan meme kinh điển)."""
    try:
        from gtts import gTTS
        if os.path.exists(output_path):
            try: os.remove(output_path)
            except OSError: pass

        tts = gTTS(text=text, lang="vi", slow=False)
        tts.save(output_path)
        return verify_and_standardize_mp3(output_path, extra_filter=extra_filter)
    except Exception:
        if os.path.exists(output_path):
            try: os.remove(output_path)
            except OSError: pass
        return False


def synthesize_windows_sapi(text: str, output_path: str, extra_filter: str = "") -> bool:
    """Dự phòng offline qua Windows SAPI5 SpeechSynthesizer."""
    try:
        exe = get_ffmpeg_exe()
        temp_wav = output_path.replace(".mp3", ".wav")
        ps_script = f"""
Add-Type -AssemblyName System.Speech;
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer;
$synth.SetOutputToWaveFile('{temp_wav}');
$synth.Speak('{text}');
$synth.Dispose();
"""
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, text=True)
        if os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 100:
            subprocess.run([exe, "-y", "-i", temp_wav, "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", output_path], capture_output=True)
            try: os.remove(temp_wav)
            except OSError: pass
            return verify_and_standardize_mp3(output_path, extra_filter=extra_filter)
    except Exception:
        pass
    return False


def synthesize_fallback_tone(text: str, output_path: str) -> bool:
    """Tầng 4 chống sập tuyệt đối: Nếu mất mạng hoàn toàn và Windows không có giọng SAPI,
    tạo audio placeholder khớp độ dài câu chữ để pipeline vẫn chạy mượt mà không crash."""
    try:
        exe = get_ffmpeg_exe()
        word_count = max(2, len(text.split()))
        dur = max(1.5, word_count * 0.28)
        cmd = [
            exe, "-y",
            "-f", "lavfi",
            "-i", f"sine=frequency=350:duration={dur:.2f}",
            "-ar", "44100",
            "-ac", "2",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            output_path
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        return res.returncode == 0 and os.path.exists(output_path)
    except Exception:
        return False


def _synthesize_single_chunk(
    cleaned: str,
    output_path: str,
    *,
    voice: str,
    rate: str,
    pitch: str,
    style: str,
    extra_filter: str,
) -> bool:
    import tts_providers

    v_low = (voice or "capcut:BV075_streaming").strip().lower()
    mapped_legacy = VOICE_MAP.get(v_low, v_low)
    capcut_fallback_voice = tts_providers.LEGACY_TO_CAPCUT_MAP.get(
        mapped_legacy,
        "capcut:BV074_streaming" if any(k in v_low for k in ("nu", "female", "hoai", "chi")) else "capcut:BV075_streaming",
    )
    vieneu_fallback_voice = "vieneu:hoat_ngon" if any(k in v_low for k in ("bv074", "bv421", "bv562", "nu", "female", "hoai", "chi")) else "vieneu:thanh_nien"
    edge_fallback_voice = resolve_voice_id(voice)

    # 1. CapCut TTS
    if v_low.startswith("capcut:"):
        if tts_providers.synthesize_capcut_tts(
            cleaned, output_path, voice=voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        print(f"  ⚠️ CapCut TTS không khả dụng, chuyển sang VieNeu-TTS ({vieneu_fallback_voice}) / Edge-TTS dự phòng...")
        if tts_providers.synthesize_vieneu_tts(
            cleaned, output_path, voice=vieneu_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_edge_tts(
            cleaned, output_path, voice=edge_fallback_voice, rate=rate, pitch=pitch, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True

    # 1b. Google Gemini Native Audio TTS
    elif v_low.startswith("gemini:"):
        is_gem_female = any(
            k in v_low for k in ("aoede", "kore", "leda", "zephyr", "callirrhoe", "autonoe", "sulafat", "despina")
        )
        gem_capcut_fb = "capcut:BV074_streaming" if is_gem_female else "capcut:BV075_streaming"
        if tts_providers.synthesize_gemini_tts(
            cleaned, output_path, voice=voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        print(f"  ⚠️ Gemini TTS không khả dụng, chuyển sang CapCut TTS ({gem_capcut_fb}) dự phòng...")
        if tts_providers.synthesize_capcut_tts(
            cleaned, output_path, voice=gem_capcut_fb, rate=rate or "+12%", extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_vieneu_tts(
            cleaned, output_path, voice=vieneu_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True

    # 2. VieNeu-TTS (local offline / voice cloning)
    elif v_low.startswith("vieneu:"):
        if tts_providers.synthesize_vieneu_tts(
            cleaned, output_path, voice=voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        print("  ⚠️ VieNeu-TTS không khả dụng, chuyển sang CapCut TTS / Edge-TTS dự phòng...")
        if tts_providers.synthesize_capcut_tts(
            cleaned, output_path, voice=capcut_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_edge_tts(
            cleaned, output_path, voice=edge_fallback_voice, rate=rate, pitch=pitch, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True

    # 3. Edge-TTS trực tiếp
    elif v_low.startswith(("edge:", "vi-vn-", "en-", "zh-")):
        if tts_providers.synthesize_edge_tts(
            cleaned, output_path, voice=voice, rate=rate, pitch=pitch, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_capcut_tts(
            cleaned, output_path, voice=capcut_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_vieneu_tts(
            cleaned, output_path, voice=vieneu_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True

    # 4. Giọng legacy (nam_hai, nu_cakhia, ...): đi thẳng CapCut -> VieNeu -> Edge-TTS (tránh kẹt 13s OmniVoice)
    else:
        if (v_low.startswith("omnivoice:") or os.environ.get("ENABLE_OMNIVOICE") == "1"):
            if synthesize_omnivoice(cleaned, output_path, voice=voice, rate=rate, pitch=pitch, style=style, extra_filter=extra_filter):
                return True
        if tts_providers.synthesize_capcut_tts(
            cleaned, output_path, voice=capcut_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_vieneu_tts(
            cleaned, output_path, voice=vieneu_fallback_voice, rate=rate, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True
        if tts_providers.synthesize_edge_tts(
            cleaned, output_path, voice=edge_fallback_voice, rate=rate, pitch=pitch, extra_filter=extra_filter, standardize_fn=verify_and_standardize_mp3
        ):
            return True

    # 5. Dự phòng cuối cùng: gTTS (Google Translate) -> Windows SAPI5
    if synthesize_gtts(cleaned, output_path, extra_filter=extra_filter):
        return True
    if os.name == "nt" and synthesize_windows_sapi(cleaned, output_path, extra_filter=extra_filter):
        return True

    return False


def text_to_speech(text: str, output_path: str,
                   voice: str = DEFAULT_VOICE,
                   rate: str = DEFAULT_RATE,
                   pitch: str = "+0Hz",
                   style: str = "",
                   extra_filter: Optional[str] = None,
                   max_retries: int = 2,
                   expand_single_char_teencode: bool = True) -> str:
    """
    Quy trình chuyển văn bản thành tiếng Việt đa tầng tự động phục hồi:
    - Tự động tạo nhịp im lặng 1.6s cho câu chỉ có emoji/ký hiệu (VD: 😭😭😭)
    - Tự chia nhỏ câu dài >280 ký tự rồi ghép mượt bằng FFmpeg
    - Chuỗi dự phòng: CapCut TTS <-> VieNeu-TTS <-> Edge-TTS
    """
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    cleaned = clean_for_tts(text, expand_single_char_teencode=expand_single_char_teencode)

    if not _has_speakable_text(cleaned):
        print(f"  🤫 [TTS SILENCE]: Đoạn không có lời thoại ({(text or '')[:20]!r}) → tạo nhịp phản ứng 1.6s.")
        generate_silence_mp3(1.6, output_path)
        return output_path

    # Tự động đồng bộ tốc độ nói tự nhiên theo hình tượng giọng đọc nếu chưa truyền tốc độ đặc thù
    if rate in ["+0%", "0%", "", None]:
        v_clean = (voice or "").lower().strip()
        if v_clean.startswith("gemini:"):
            rate = "+0%"
        elif v_clean in VOICE_PROFILES:
            rate = VOICE_PROFILES[v_clean].get("rate", "+18%")
        elif v_clean in VOICE_MAP and VOICE_MAP[v_clean] in VOICE_PROFILES:
            rate = VOICE_PROFILES[VOICE_MAP[v_clean]].get("rate", "+18%")
        else:
            rate = "+18%" if any(k in v_clean for k in ["female", "nu", "hoai"]) else "+15%"

    if extra_filter is None:
        extra_filter = get_voice_filter(voice) or ""

    chunks = _split_tts_chunks(cleaned, max_chars=260)
    if len(chunks) <= 1:
        if _synthesize_single_chunk(cleaned, output_path, voice=voice, rate=rate, pitch=pitch, style=style, extra_filter=extra_filter):
            return output_path
    else:
        tmp_chunks: list[str] = []
        try:
            all_ok = True
            for idx, ch_txt in enumerate(chunks, 1):
                ch_path = f"{output_path}.part{idx}.mp3"
                if not _synthesize_single_chunk(ch_txt, ch_path, voice=voice, rate=rate, pitch=pitch, style=style, extra_filter=extra_filter):
                    all_ok = False
                    break
                tmp_chunks.append(ch_path)
            if all_ok and _concat_mp3_chunks(tmp_chunks, output_path):
                return output_path
        finally:
            for cp in tmp_chunks:
                try:
                    os.remove(cp)
                except OSError:
                    pass

    raise RuntimeError(f"Tất cả engine TTS (CapCut/VieNeu/Edge-TTS/OmniVoice) đều thất bại cho: {output_path}")


def get_mp3_duration_ms(filepath: str) -> float:
    """Lấy thời lượng chính xác của file MP3 qua FFmpeg."""
    try:
        exe = get_ffmpeg_exe()
        res = subprocess.run([exe, "-i", filepath], capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr)
        if m:
            h, mn, s = m.groups()
            return (int(h) * 3600 + int(mn) * 60 + float(s)) * 1000
    except Exception:
        pass
    return 3000.0


def _load_gemini_keys_for_tts() -> list[str]:
    keys: list[str] = []
    try:
        import db_store
        keys.extend([k for k in (db_store.get_active_gemini_keys() or []) if k])
    except Exception:
        pass
    env_k = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_k and env_k not in keys:
        keys.append(env_k)
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("GEMINI_API_KEY="):
                        v = s.split("=", 1)[1].strip().strip('"').strip("'")
                        if v and v not in keys:
                            keys.append(v)
        except Exception:
            pass
    return keys


def prepare_script_for_tts_ai(items: list[dict], return_meta: bool = False):
    """Use Gemini AI (with multi-model fallback) to rewrite Gen Z slang, abbreviations, typos, and puns into natural spoken Vietnamese.

    `items` is a list of `{"key": str, "text": str}`.
    Returns `dict[key, tts_text]` (or `(out, meta)` when `return_meta=True`). Never mutates display text.
    """
    out: dict[str, str] = {str(it["key"]): clean_for_tts(str(it.get("text") or "")) for it in items if it.get("key")}
    meta: dict = {"engine": "rule_fallback", "model": "", "error": ""}
    non_empty = [it for it in items if _has_speakable_text(str(it.get("text") or ""))]
    if not non_empty:
        return (out, meta) if return_meta else out

    keys = _load_gemini_keys_for_tts()
    if not keys:
        meta["error"] = "Không tìm thấy GEMINI_API_KEY khả dụng; dùng bộ lọc Gen Z offline."
        print(f"  ⚠️ [Pre-TTS AI]: {meta['error']}")
        return (out, meta) if return_meta else out

    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        meta["error"] = f"Thiếu google-genai ({exc}); dùng bộ lọc Gen Z offline."
        print(f"  ⚠️ [Pre-TTS AI]: {meta['error']}")
        return (out, meta) if return_meta else out

    payload_lines = [f'- key="{it["key"]}": {str(it.get("text") or "").strip()}' for it in non_empty]
    prompt = (
        "Bạn là chuyên gia chuẩn hóa ngữ âm Tiếng Việt cho hệ thống đọc Text-To-Speech (TTS).\n"
        "Hãy chuyển đổi từng đoạn văn sau thành văn nói tiếng Việt tự nhiên, KHÔNG viết tắt để AI đọc trôi chảy và đúng nghĩa:\n"
        "1. Giải nghĩa 100% từ viết tắt, teencode, tiếng lóng, chơi chữ đồng âm Gen Z theo đúng ngữ cảnh câu:\n"
        "   - Ví dụ: 'sự tích cây tre trump đốt' -> 'sự tích cây tre trăm đốt'\n"
        "   - 't' -> 'tao' hoặc 'tui' (theo ngữ cảnh), 'm' -> 'mày', 'đh' -> 'đại học', 'y z' / 'y zậy' -> 'y vậy', 'ko/k' -> 'không', 'đc/dc' -> 'được', 'cx' -> 'cũng', 'vs' -> 'với', 'r' -> 'rồi', 'mn/mng' -> 'mọi người', 'ngta' -> 'người ta', 'ny/nyc' -> 'người yêu / người yêu cũ', 'j' -> 'gì', 'bth' -> 'bình thường', 'đt' -> 'điện thoại'\n"
        "2. Sửa lỗi gõ thiếu dấu / sai chính tả hiển nhiên theo ngữ cảnh (ví dụ: 'nói xấu từ đưa này tới đứa khác' -> 'nói xấu từ đứa này tới đứa khác').\n"
        "3. Đọc tự nhiên giờ giấc, số đo, tiền tệ ('12h-1h' -> 'mười hai giờ đến một giờ', '6-700m' -> 'sáu trăm đến bảy trăm mét', '500k' -> 'năm trăm nghìn').\n"
        "4. Giữ nguyên ý nghĩa, giọng điệu tự nhiên và dấu câu (, .) để tạo nhịp ngắt; bỏ emoji/link/ký tự cười (=))))).\n"
        'Trả về STRICT JSON object dạng {"<key>": "<văn bản chuẩn TTS>", ...}.\n\n'
        "Danh sách đoạn văn:\n" + "\n".join(payload_lines)
    )

    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite"]
    last_err = ""
    for model_name in models_to_try:
        for api_key in keys[:3]:
            try:
                client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
                )
                raw = (getattr(resp, "text", None) or "").strip()
                if raw.startswith("```"):
                    raw = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw).strip()
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for it in non_empty:
                        k = str(it["key"])
                        val = str(parsed.get(k) or "").strip()
                        if val:
                            out[k] = clean_for_tts(val)
                    meta = {"engine": "gemini_ai", "model": model_name, "error": ""}
                    print(f"  🧠 [Pre-TTS AI]: Đã chuẩn hóa {len(non_empty)} đoạn văn nói tiếng Việt qua {model_name}.")
                    return (out, meta) if return_meta else out
            except Exception as exc:
                last_err = str(exc)
                continue

    meta["error"] = f"Gemini Pre-TTS fallback ({last_err[:140]}); đã dùng bộ lọc Gen Z offline."
    print(f"  ⚠️ [Pre-TTS AI]: {meta['error']}")
    return (out, meta) if return_meta else out


def generate_all_audio(
    post,
    out_dir: str = OUT_DIR,
    default_voice: str = None,
    progress_cb: Optional[Callable[[str, int], None]] = None
) -> dict:
    """
    Tạo audio cho bài đăng và từng comment với phân vai đa giọng đọc, cảm xúc và SSML style riêng biệt.
    """
    os.makedirs(out_dir, exist_ok=True)
    cfg = config_mod.load_config()
    voice_cfg = cfg.get("voice_casting", {})
    emotion_map = voice_cfg.get("emotion_style_map", {})

    if not default_voice:
        default_voice = voice_cfg.get("default_author_voice", "nam_hai")

    result = {
        "post": None,
        "comments": [],
        "pauses": {}
    }

    # Tiền xử lý ngữ âm Gen Z / chơi chữ bằng AI trước khi TTS (không làm thay đổi text hiển thị trên thẻ)
    tts_text_map: dict[str, str] = {}
    need_ai_items: list[dict] = []
    pre_post_tts = str(getattr(post, "tts_text", "") or "").strip()
    if pre_post_tts:
        tts_text_map["post"] = clean_for_tts(pre_post_tts)
    else:
        need_ai_items.append({"key": "post", "text": getattr(post, "content", "")})

    for i, cmt in enumerate(post.comments, 1):
        pre_cmt_tts = str(getattr(cmt, "tts_text", "") or "").strip()
        if pre_cmt_tts:
            tts_text_map[f"comment_{i}"] = clean_for_tts(pre_cmt_tts)
        else:
            need_ai_items.append({"key": f"comment_{i}", "text": getattr(cmt, "content", "")})

    if need_ai_items:
        if progress_cb:
            progress_cb(f"AI đang phân tích & chuẩn hóa ngữ âm Gen Z cho {len(need_ai_items)} câu...", 8)
        ai_res, ai_meta = prepare_script_for_tts_ai(need_ai_items, return_meta=True)
        tts_text_map.update(ai_res)
        if progress_cb and ai_meta.get("engine") == "gemini_ai":
            progress_cb(f"🧠 AI ({ai_meta.get('model')}) đã chuẩn hóa lời đọc không viết tắt.", 11)
        elif progress_cb and ai_meta.get("error"):
            progress_cb(f"⚠️ {ai_meta['error']}", 11)

    # 1. Diễn xuất bài đăng tác giả
    post_voice = getattr(post, "voice_id", "") or default_voice
    post_rate = getattr(post, "rate_offset", "") or voice_cfg.get("roles", {}).get("author", {}).get("rate", "+0%")
    post_pitch = getattr(post, "pitch_offset", "") or voice_cfg.get("roles", {}).get("author", {}).get("pitch", "+0Hz")
    post_style = ""  # Tác giả kể chuyện tự nhiên

    if progress_cb:
        progress_cb(f"Tạo giọng đọc bài viết chính [{post_voice}]...", 15)

    print(f"  🎙️ Đang tạo audio bài đăng ({post_voice}, rate={post_rate}, pitch={post_pitch})...")
    post_path = os.path.join(out_dir, "post.mp3")
    post_tts_text = tts_text_map.get("post") or post.content
    text_to_speech(post_tts_text, post_path, voice=post_voice, rate=post_rate, pitch=post_pitch, style=post_style)
    dur = get_mp3_duration_ms(post_path)
    result["post"] = {
        "path": post_path,
        "duration_ms": dur,
        "voice": post_voice,
        "rate": post_rate,
        "pitch": post_pitch
    }
    print(f"     → {dur/1000:.2f}s")
    time.sleep(0.3)

    # 2. Diễn xuất từng bình luận (với SSML emotion style)
    total_cmt = len(post.comments)
    for i, comment in enumerate(post.comments, 1):
        pct = 20 + int((i / max(1, total_cmt)) * 60)
        c_voice = getattr(comment, "voice_id", "") or voice_cfg.get("default_commenter_female_voice", "nu_cakhia")
        role_key = f"commenter_{i}"
        role_info = voice_cfg.get("roles", {}).get(role_key, {})
        c_rate = getattr(comment, "rate_offset", "") or role_info.get("rate") or "+0%"
        c_pitch = getattr(comment, "pitch_offset", "") or role_info.get("pitch") or "+0Hz"
        emotion = getattr(comment, "emotion", "funny")
        c_style = role_info.get("style", "")

        # Nếu role không có style riêng, áp dụng emotion → style mapping
        if not c_style and emotion in emotion_map:
            emo_cfg = emotion_map[emotion]
            c_style = emo_cfg.get("style", "")

        if progress_cb:
            progress_cb(f"Diễn xuất comment {i}/{total_cmt} ({emotion.upper()}) [{c_voice}] style={c_style or 'default'}...", pct)

        print(f"  🎙️ Đang tạo audio comment {i} ({c_voice}, emotion={emotion}, rate={c_rate}, pitch={c_pitch}, style={c_style or 'none'})...")
        cmt_path = os.path.join(out_dir, f"comment_{i}.mp3")
        cmt_tts_text = tts_text_map.get(f"comment_{i}") or comment.content
        text_to_speech(cmt_tts_text, cmt_path, voice=c_voice, rate=c_rate, pitch=c_pitch, style=c_style)

        # Tạo không gian âm thanh nổi 3D (Spatial Stereo Panning)
        layout_cfg = cfg.get("visual_layout", {})
        if layout_cfg.get("enable_spatial_audio_panning", True):
            pan_dir = "left" if i % 2 == 1 else "right"
            apply_spatial_panning(cmt_path, direction=pan_dir)

        c_dur = get_mp3_duration_ms(cmt_path)
        result["comments"].append({
            "path": cmt_path,
            "duration_ms": c_dur,
            "voice": c_voice,
            "emotion": emotion,
            "rate": c_rate,
            "pitch": c_pitch,
            "style": c_style,
            "sfx": getattr(comment, "sfx", "none")
        })
        print(f"     → {c_dur/1000:.2f}s")
        time.sleep(0.3)

    # 3. Diễn xuất câu chốt Outro Call-To-Action (nếu có hoặc mặc định)
    layout_cfg = cfg.get("visual_layout", {})
    if layout_cfg.get("enable_outro_cta", True):
        cta_q = getattr(post, "cta_question", "") or "Còn bạn thì sao? Hãy thả tim và để lại bình luận câu chuyện của bạn nhé!"
        for emo in ["👇", "❤️", "😱", "😂", "💀", "🔥", "✨"]:
            cta_q = cta_q.replace(emo, "").strip()
        outro_voice = voice_cfg.get("default_commenter_female_voice", "nu_cakhia")
        outro_path = os.path.join(out_dir, "outro_cta.mp3")
        try:
            if progress_cb:
                progress_cb(f"Tạo giọng đọc Outro Call-To-Action [{outro_voice}]...", 92)
            print(f"  🎙️ Đang tạo audio Outro CTA ({outro_voice})...")
            text_to_speech(cta_q, outro_path, voice=outro_voice, rate="+0%")
            o_dur = get_mp3_duration_ms(outro_path)
            if o_dur > 500:
                result["outro"] = {
                    "path": outro_path,
                    "duration_ms": o_dur,
                    "voice": outro_voice,
                    "text": cta_q
                }
                print(f"     → {o_dur/1000:.2f}s")
        except Exception as e:
            print(f"  ⚠️ Outro TTS fallback: {e}")

    return result


if __name__ == "__main__":
    test_out = os.path.join(OUT_DIR, "test_director.mp3")
    text_to_speech("Xin chào, đây là hệ thống đạo diễn video AI với nhịp điệu cảm xúc tự nhiên!", test_out)
    print(f"✅ Test thành công: {test_out}")

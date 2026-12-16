"""Technical TTS Hygiene & Profile-Aware Localization for Reup Studio.

Removes technical TTS glitches (URLs, `[SFX]`, residual CJK characters, `10w`/`%` shorthands)
for ALL translation modes, and delegates tone-specific prompt instructions & safety fallback
replacements to `reup_translation_profiles` (`data/translation_profiles.json`) — zero hardcode!
"""

from __future__ import annotations

import re
import unicodedata
from typing import Optional


def localize_text_for_reup_tts(text: str, translation_mode: str = "genz_viet") -> str:
    """Clean and normalize Reup dialogue for smooth Vietnamese TTS synthesis.

    - Strips URLs, bracketed stage directions (`[SFX]`, `(cười)`), and leftover CJK glyphs.
    - Converts number shorthands (`10w` -> `100 nghìn`, `%` -> `phần trăm`).
    - Applies ONLY the active `translation_mode`'s JSON-configured safety fallback rules
      (never forcing Gen Z slang onto `review_phim`, `dramatic`, `natural`, etc.).
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""

    # 1. Remove URLs & bracketed stage directions
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned)
    cleaned = re.sub(
        r"\[[^\]]{1,40}\]|\((?:cười|thở dài|tiếng [^\)]*|sfx[^\)]*)\)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 2. Profile-aware safety net loaded from `data/translation_profiles.json`
    try:
        import reup_translation_profiles
        prof = reup_translation_profiles.get_profile(translation_mode)
        if prof.get("enable_safety_fallback", True):
            for rule in prof.get("safety_replacements") or []:
                pat = str(rule.get("pattern") or "").strip()
                repl = str(rule.get("replacement") or "").strip()
                if pat:
                    try:
                        cleaned = re.sub(pat, repl, cleaned, flags=re.IGNORECASE)
                    except re.error:
                        continue
    except Exception:
        pass

    # 3. Strip any leftover CJK / Japanese / Korean glyphs so TTS never skips or stutters
    cleaned = re.sub(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+", " ", cleaned)

    # 4. Normalize common numeric/unit shorthands
    def _wan_to_vn(m: re.Match) -> str:
        try:
            num = float(m.group(1).replace(",", "."))
            total = int(round(num * 10000))
            if total >= 1_000_000 and total % 1_000_000 == 0:
                return f"{total // 1_000_000} triệu"
            if total >= 1000 and total % 1000 == 0:
                return f"{total // 1000} nghìn"
            return f"{total:,}".replace(",", " ")
        except Exception:
            return m.group(0)

    cleaned = re.sub(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*[wW万](?!\w)", _wan_to_vn, cleaned)
    cleaned = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*%", r"\1 phần trăm", cleaned)

    # 5. Smooth punctuation & whitespace for spoken breathing
    cleaned = cleaned.replace("...", ", ").replace("…", ", ")
    cleaned = re.sub(r"[\"'`“”‘’*#@~|]+", " ", cleaned)
    cleaned = re.sub(r"\s*([,;:.!?])\s*", r"\1 ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return unicodedata.normalize("NFC", cleaned)


def build_genz_reup_prompt_guidelines(
    translation_mode: str = "genz_viet",
    *,
    chunk_position: str = "full",
    rotate_hook: bool = False,
    recent_history_block: str = "",
) -> str:
    """Return data-driven Transcreation guidelines for the requested `translation_mode` and chunk position."""
    import reup_translation_profiles
    return reup_translation_profiles.build_prompt_block(
        translation_mode,
        chunk_position=chunk_position,
        rotate_hook=rotate_hook,
        recent_history_block=recent_history_block,
    )


def build_reup_metadata_prompt_guidelines(translation_mode: str = "genz_viet") -> str:
    """Return tone-matched Title, Caption & Hashtag instructions for the active profile."""
    import reup_translation_profiles
    return reup_translation_profiles.build_metadata_prompt_rules(translation_mode)


_TTS_LETTER_PHONETICS_CAPCUT: dict[str, str] = {
    "A": "ah",
    "B": "bê",
    "C": "xê",
    "D": "dê",
    "E": "ê",
    "F": "ép",
    "G": "gờ",
    "H": "hát",
    "I": "i ngắn",
    "J": "gi",
    "K": "ca",
    "L": "lờ",
    "M": "mờ",
    "N": "nờ",
    "O": "o",
    "P": "pê",
    "Q": "quy",
    "R": "rờ",
    "S": "ét",
    "T": "tê",
    "U": "u",
    "V": "vê",
    "W": "vê đúp",
    "X": "ích xì",
    "Y": "y dài",
    "Z": "dét",
}

_TTS_LETTER_PHONETICS_GENERIC: dict[str, str] = {
    **_TTS_LETTER_PHONETICS_CAPCUT,
    "A": "a",
    "E": "e",
}

_LETTER_CONTEXT_LEFT_RE = re.compile(
    r"(?:đáp\s+án|phương\s+án|câu\s+hỏi|câu\s+này|câu|ý|"
    r"chọn|chốt\s+đơn|chốt|chắc\s+chắn|khoanh|gạch|"
    r"phím|nút|bấm|ấn|gõ|nhấn|chữ\s+cái|chữ|ký\s+tự|"
    r"hạng|rank|cấp|bậc|loại|mức|nhóm\s+máu|nhóm|bảng|mục|phần|cỡ|size|vitamin|đội|khu|lô|tòa|cổng|tiếp\s+là)"
    r"(?:\s+(?:đáp\s+án|phương\s+án|chữ|chắc\s+chắn|luôn|nha|nhé|thêm|lại|này|là))*\s*$",
    flags=re.IGNORECASE,
)

_LETTER_LIST_SEP_RIGHT_RE = re.compile(
    r"^(?:\s*[,/;:\-–]\s*|\s+(?:và|hay|hoặc|rồi\s+lại|rồi|nè|nữa|tiếp\s+là|tiếp)\b(?:\s*[,/;:\-–]\s*|\s+)+|\s+)[A-Z](?![A-Za-zÀ-ỹ0-9_])"
)
_LETTER_LIST_SEP_LEFT_RE = re.compile(
    r"(?<![A-Za-zÀ-ỹ0-9_])[A-Z](?:\s*[,/;:\-–]\s*|\s+(?:và|hay|hoặc|rồi\s+lại|rồi|nè|nữa|tiếp\s+là|tiếp)\b(?:\s*[,/;:\-–]\s*|\s+)+|\s+)$"
)
_NON_VI_STANDALONE_KEY_RE = re.compile(
    r"^\s+(?:nhé|nha|nè|luôn|cũng|nữa|rồi|thôi)\b",
    flags=re.IGNORECASE,
)
_LETTER_CONTEXT_RIGHT_RE = re.compile(
    r"^\s+(?:là\s+đáp\s+án|làm\s+đáp\s+án)",
    flags=re.IGNORECASE,
)


def prepare_text_for_tts_engine(
    text: str,
    *,
    voice: str = "",
    translation_mode: str = "genz_viet",
) -> str:
    """Convert isolated uppercase option/key letters (e.g. A/B/C/D/W/E) ONLY in quiz/key context
    into unambiguous Vietnamese letter phonetics for TTS synthesis without mutating subtitle text.
    """
    cleaned = localize_text_for_reup_tts(text, translation_mode=translation_mode)
    if not cleaned:
        return ""

    v_low = str(voice or "").strip().lower()
    use_capcut = (not v_low) or v_low.startswith("capcut:")
    phonetics = _TTS_LETTER_PHONETICS_CAPCUT if use_capcut else _TTS_LETTER_PHONETICS_GENERIC

    single_matches = list(re.finditer(r"(?<![A-Za-zÀ-ỹ0-9_])([A-Z])(?![A-Za-zÀ-ỹ0-9_])", cleaned))
    if not single_matches:
        return cleaned

    out_parts: list[str] = []
    last_idx = 0
    for m in single_matches:
        ch = m.group(1)
        st, en = m.start(), m.end()
        left_slice = cleaned[max(0, st - 40):st]
        right_slice = cleaned[en:min(len(cleaned), en + 32)]

        is_ctx = bool(_LETTER_CONTEXT_LEFT_RE.search(left_slice))
        is_seq = bool(_LETTER_LIST_SEP_RIGHT_RE.match(right_slice) or _LETTER_LIST_SEP_LEFT_RE.search(left_slice))
        is_right_ctx = bool(_LETTER_CONTEXT_RIGHT_RE.match(right_slice))
        is_rare_key = (ch not in ("A", "E", "I", "O", "U", "Y")) and bool(_NON_VI_STANDALONE_KEY_RE.match(right_slice))

        out_parts.append(cleaned[last_idx:st])
        if (is_ctx or is_seq or is_right_ctx or is_rare_key) and ch in phonetics:
            out_parts.append(phonetics[ch])
        else:
            out_parts.append(ch)
        last_idx = en

    out_parts.append(cleaned[last_idx:])
    spoken = "".join(out_parts)
    spoken = re.sub(r"\s+", " ", spoken).strip()
    return unicodedata.normalize("NFC", spoken)

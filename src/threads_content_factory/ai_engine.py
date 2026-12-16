from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .store import DEFAULT_PERSONAS, ThreadsContentStore, VALID_FORMATS

ROOT_DIR = Path(__file__).resolve().parents[2]
ENV_PATH = ROOT_DIR / ".env"

MAX_THREADS_CHARS = 500
TARGET_AI_CHARS = 475

AI_CLICHE_PATTERNS: List[Tuple[str, str]] = [
    (r"hôm nay mình xin chia sẻ", "Cụm mở bài AI ('Hôm nay mình xin chia sẻ')"),
    (r"bạn có bao giờ tự hỏi", "Câu hỏi mở bài AI ('Bạn có bao giờ tự hỏi')"),
    (r"trong cuộc sống hiện đại", "Văn phong sáo rỗng ('Trong cuộc sống hiện đại')"),
    (r"hãy cùng (mình )?khám phá", "Cụm AI ('Hãy cùng khám phá')"),
    (r"tóm lại là", "Kết bài giáo điều ('Tóm lại là')"),
    (r"bài học rút ra", "Kết bài đạo lý ('Bài học rút ra')"),
    (r"đừng quên (like|thích|follow|theo dõi|cmt|comment)", "CTA sáo rỗng ('Đừng quên like/follow')"),
    (r"1/\s|2/\s|\[\s*1\s*/\s*2\s*\]|đọc (tiếp )?(dưới|ở) (cmt|comment|reply)", "Dạng thread tự reply bị cấm"),
]

HUMAN_GENZ_SYSTEM_RULES = """Bạn là một người trẻ Gen Z Việt Nam dùng Threads hằng ngày (khoảng 22-27 tuổi), viết bài tự nhiên như đang buột miệng kể chuyện cho bạn thân hoặc đăng một suy nghĩ thật lên feed.

NGUYÊN TẮC BẮT BUỘC:
1. BÀI ĐỘC LẬP (STANDALONE POST):
   - Viết thành 1 bài Threads duy nhất, HOÀN CHỈNH trong tối đa 470 ký tự (tuyệt đối KHÔNG vượt quá 500 ký tự).
   - TUYỆT ĐỐI KHÔNG làm chuỗi self-reply, KHÔNG đánh số [1/2], 1/, 2/, KHÔNG bảo "đọc tiếp dưới comment".
2. ĐỘ ĐỘC NHẤT (UNIQUE 100%):
   - Dữ liệu Threads crawl được CHỈ dùng để hiểu "ngoài kia đang bàn trend gì, hook nào ăn tương tác, tâm lý người đọc là gì".
   - TUYỆT ĐỐI KHÔNG xào lại nguyên câu, không copy nhân vật/câu chữ từ bài tham khảo. Hãy đổi góc nhìn, đổi bối cảnh đời thật hoặc tự đặt tình huống mới tự nhiên ("lựa canh gắp mắm").
3. GIỌNG VĂN CON NGƯỜI (HUMAN GEN Z THREADS):
   - Viết như nói: có thể mở đầu bằng một quan sát ngắn, một tình huống dở khóc dở cười, hoặc bỏ lửng suy nghĩ.
   - Nhịp câu đa dạng (câu ngắn 4-8 chữ xen câu vừa, xuống dòng thoáng mắt khi cần).
   - Dùng tối đa 0-2 emoji nhẹ nếu hợp cảnh (hoặc không cần emoji nào), tối đa 0-2 hashtag hoặc không hashtag (trên Threads bài không hashtag thường tự nhiên và nhiều tương tác hơn).
   - CẤM các câu mở/kết sặc mùi AI: "Hôm nay mình xin chia sẻ", "Bạn có bao giờ tự hỏi", "Trong cuộc sống hiện đại", "Hãy cùng khám phá", "Tóm lại là", "Bài học rút ra", "Đừng quên like và follow".
   - Không dạy đời, không kết luận triết lý giả tạo.
4. TRẢ VỀ JSON HỢP LỆ THEO ĐÚNG SCHEMA ĐƯỢC YÊU CẦU, KHÔNG BỌC MARKDOWN THỪA NẾU KHÔNG CẦN."""


LlmCallable = Callable[[str, str, float], str]


def _load_gemini_keys() -> List[str]:
    keys: List[str] = []
    try:
        import db_store  # type: ignore

        for k in db_store.get_active_gemini_keys() or []:
            ks = str(k or "").strip()
            if ks and ks not in keys:
                keys.append(ks)
    except Exception:
        pass

    env_val = str(os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_val and env_val not in keys:
        keys.append(env_val)

    if ENV_PATH.exists():
        try:
            for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                    cand = v.strip().strip('"').strip("'")
                    if cand and cand not in keys:
                        keys.append(cand)
        except Exception:
            pass
    return keys


def call_gemini_text(system_prompt: str, user_prompt: str, temperature: float = 0.85) -> str:
    """Invoke Gemini with key rotation + model fallback matching the repo's v1beta pattern."""
    keys = _load_gemini_keys()
    if not keys:
        raise RuntimeError(
            "Chưa cấu hình Gemini API Key. Hãy thêm key ở mục API Keys, Proxy & Workers trước."
        )

    from google import genai
    from google.genai import types

    models = ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"]
    last_err: Optional[Exception] = None
    for api_key in keys:
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        for model_name in models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=temperature,
                    ),
                )
                txt = str(getattr(response, "text", "") or "").strip()
                if txt:
                    return txt
            except Exception as exc:
                last_err = exc
                continue
    raise RuntimeError(f"Gemini không trả về kết quả hợp lệ: {last_err}")


def _extract_json_payload(raw_text: str) -> Any:
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("Phản hồi AI rỗng")
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    obj_start = text.find("{")
    arr_start = text.find("[")
    starts = [i for i in (obj_start, arr_start) if i >= 0]
    if not starts:
        raise ValueError(f"Không tìm thấy JSON trong phản hồi AI: {text[:160]}")
    start = min(starts)
    candidate = text[start:]
    for end_char in ("}", "]"):
        pos = candidate.rfind(end_char)
        if pos > 0:
            try:
                return json.loads(candidate[: pos + 1])
            except Exception:
                continue
    raise ValueError(f"Không parse được JSON từ phản hồi AI: {text[:160]}")


def _tokenize_words(text: str) -> List[str]:
    lowered = str(text or "").lower()
    lowered = re.sub(r"https?://\S+", " ", lowered)
    return re.findall(r"[0-9a-zàáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]+", lowered)


def detect_ai_cliches(text: str) -> List[str]:
    low = str(text or "").lower()
    flags: List[str] = []
    for pattern, label in AI_CLICHE_PATTERNS:
        if re.search(pattern, low, re.IGNORECASE):
            flags.append(label)
    if len(str(text or "")) > MAX_THREADS_CHARS:
        flags.append(f"Vượt quá giới hạn {MAX_THREADS_CHARS} ký tự của Threads")
    return flags


def compute_text_uniqueness(candidate_text: str, reference_texts: Sequence[str]) -> float:
    """Return a 0..100 uniqueness score against crawled Threads reference texts."""
    cand_tokens = _tokenize_words(candidate_text)
    if not cand_tokens:
        return 0.0
    refs = [t for t in reference_texts if str(t or "").strip()]
    if not refs:
        return 100.0

    cand_3grams = set(zip(cand_tokens, cand_tokens[1:], cand_tokens[2:])) if len(cand_tokens) >= 3 else set()
    cand_2grams = set(zip(cand_tokens, cand_tokens[1:])) if len(cand_tokens) >= 2 else set(cand_tokens)
    cand_5grams = (
        set(zip(cand_tokens, cand_tokens[1:], cand_tokens[2:], cand_tokens[3:], cand_tokens[4:]))
        if len(cand_tokens) >= 5
        else set()
    )

    max_similarity = 0.0
    for ref in refs:
        ref_tokens = _tokenize_words(ref)
        if not ref_tokens:
            continue
        if cand_5grams and len(ref_tokens) >= 5:
            ref_5grams = set(zip(ref_tokens, ref_tokens[1:], ref_tokens[2:], ref_tokens[3:], ref_tokens[4:]))
            shared5 = len(cand_5grams & ref_5grams)
            if shared5 > 0:
                sim5 = min(1.0, 0.35 + (shared5 / max(1, len(cand_5grams))) * 0.65)
                max_similarity = max(max_similarity, sim5)

        if cand_3grams and len(ref_tokens) >= 3:
            ref_3grams = set(zip(ref_tokens, ref_tokens[1:], ref_tokens[2:]))
            union3 = len(cand_3grams | ref_3grams)
            if union3:
                sim3 = len(cand_3grams & ref_3grams) / union3
                # Weight 3-gram overlap more strongly so subtle copies still get flagged
                max_similarity = max(max_similarity, min(1.0, sim3 * 1.4))
        else:
            ref_2grams = set(zip(ref_tokens, ref_tokens[1:])) if len(ref_tokens) >= 2 else set(ref_tokens)
            union2 = len(cand_2grams | ref_2grams)
            if union2:
                max_similarity = max(max_similarity, len(cand_2grams & ref_2grams) / union2)

    score = max(0.0, min(100.0, (1.0 - max_similarity) * 100.0))
    return round(score, 1)


def _clamp_threads_post(text: str, max_chars: int = MAX_THREADS_CHARS) -> str:
    cleaned = str(text or "").strip()
    # Strip accidental self-reply numbering prefixes at the start
    cleaned = re.sub(r"^\s*(?:\[\s*1\s*/\s*\d+\s*\]|1\s*[/.])\s*", "", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1]
    last_space = cut.rfind(" ")
    if last_space > int(max_chars * 0.65):
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-") + "…"


def _format_market_item_for_factory(item: Dict[str, Any]) -> Dict[str, Any]:
    extra = item.get("extra_meta") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except Exception:
            extra = {}
    analysis = extra.get("analysis") if isinstance(extra.get("analysis"), dict) else {}
    media_info = extra.get("media") if isinstance(extra.get("media"), dict) else {}
    raw_text = str(item.get("text_content") or item.get("title") or "").strip()
    comments_top = extra.get("comments_top") if isinstance(extra.get("comments_top"), list) else []
    try:
        from market_intelligence.normalizer import is_promotional_comment as _is_promo_cmt
    except Exception:
        _is_promo_cmt = lambda _t: False
    compact_comments: List[str] = []
    for c in comments_top:
        if isinstance(c, dict):
            ctext = str(c.get("text") or c.get("content") or "").strip()
        else:
            ctext = str(c or "").strip()
        if ctext and not _is_promo_cmt(ctext):
            compact_comments.append(ctext[:160])
            if len(compact_comments) >= 4:
                break

    return {
        "id": str(item.get("id") or ""),
        "post_id": str(item.get("post_id") or ""),
        "author_handle": str(item.get("author_handle") or "").strip(),
        "author_name": str(item.get("author_name") or "").strip(),
        "text_content": raw_text,
        "summary_vi": str(item.get("summary_vi") or "").strip(),
        "url": str(item.get("url") or item.get("canonical_url") or "").strip(),
        "trend_tier": str(item.get("effective_trend_tier") or item.get("trend_tier") or "").strip(),
        "trend_group": str(item.get("trend_group") or "").strip(),
        "content_group": str(item.get("content_group") or "").strip(),
        "likes_count": int(item.get("likes_count") or 0),
        "comments_count": int(item.get("comments_count") or 0),
        "reposts_count": int(item.get("reposts_count") or 0),
        "views_count": int(item.get("views_count") or 0),
        "viral_mechanism": str(analysis.get("viral_mechanism") or "").strip(),
        "content_format": str(analysis.get("content_format") or "").strip(),
        "affiliate_angle": str(analysis.get("affiliate_angle") or "").strip(),
        "comments_top": compact_comments,
        "has_photo_media": bool(extra.get("has_photo_media") or media_info.get("photos")),
    }


def load_threads_market_candidates(
    market_store: Any = None,
    item_ids: Optional[Sequence[str]] = None,
    trend_tier: str = "all",
    sort_by: str = "engagement",
    search: str = "",
    limit: int = 40,
    offset: int = 0,
) -> Dict[str, Any]:
    """Read crawled Threads items cleanly from MarketIntelligenceStore."""
    if market_store is None:
        try:
            from market_intelligence.storage import MarketIntelligenceStore  # type: ignore
        except ImportError:
            from src.market_intelligence.storage import MarketIntelligenceStore  # type: ignore

        market_store = MarketIntelligenceStore()

    if item_ids:
        picked: List[Dict[str, Any]] = []
        for iid in item_ids:
            detail = market_store.get_item_detail(str(iid))
            if detail and str(detail.get("platform") or "").lower() == "threads":
                picked.append(_format_market_item_for_factory(detail))
        return {"total": len(picked), "items": picked}

    res = market_store.query_items(
        platform="threads",
        trend_tier=trend_tier if trend_tier and trend_tier != "all" else None,
        sort_by=sort_by or "engagement",
        search=search or None,
        limit=limit,
        offset=offset,
    )
    items = [_format_market_item_for_factory(it) for it in (res.get("items") or [])]
    return {"total": int(res.get("total") or len(items)), "items": items}


def analyze_crawled_trends(
    source_items: Sequence[Dict[str, Any]],
    niche: str = "",
    count: int = 5,
    llm_fn: Optional[LlmCallable] = None,
) -> List[Dict[str, Any]]:
    """Synthesize hot trends and reusable content angles from crawled Threads posts."""
    items = [dict(it) for it in source_items if (it.get("text_content") or it.get("summary_vi"))]
    if not items:
        raise ValueError("Chưa có bài Threads crawl nào có nội dung để phân tích.")

    n_briefs = max(1, min(int(count or 5), 10))
    call_fn = llm_fn or call_gemini_text

    compact_sources: List[Dict[str, Any]] = []
    snapshot_map: Dict[str, Dict[str, Any]] = {}
    for idx, it in enumerate(items[:24], start=1):
        sid = str(it.get("id") or f"src_{idx}")
        entry = {
            "id": sid,
            "author": it.get("author_handle") or it.get("author_name") or "unknown",
            "tier": it.get("trend_tier") or "",
            "likes": int(it.get("likes_count") or 0),
            "comments": int(it.get("comments_count") or 0),
            "views": int(it.get("views_count") or 0),
            "text": str(it.get("text_content") or "")[:450],
            "viral_mechanism": str(it.get("viral_mechanism") or "")[:200],
            "top_comments": it.get("comments_top") or [],
        }
        compact_sources.append(entry)
        snapshot_map[sid] = {
            "id": sid,
            "author_handle": entry["author"],
            "trend_tier": entry["tier"],
            "likes_count": entry["likes"],
            "comments_count": entry["comments"],
            "text_preview": entry["text"][:140],
        }

    niche_hint = f"\nNgách ưu tiên của người dùng: {niche.strip()}" if niche and niche.strip() else ""
    user_prompt = f"""Dưới đây là {len(compact_sources)} bài Threads đang hot/viral vừa crawl được.{niche_hint}

HÃY PHÂN TÍCH ĐỂ TÌM RA {n_briefs} CHỦ ĐỀ & GÓC TRIỂN KHAI (TREND BRIEF) ĐÁNG VIẾT NHẤT:
- Mục tiêu: Đọc vị xem người dùng Threads đang quan tâm cái gì, vì sao bài gốc nhiều tương tác (nỗi đau chung, tranh luận nhẹ, đồng cảm, mẹo thực tế...), rồi đề xuất góc viết MỚI HOÀN TOÀN để người dùng sản xuất bài độc lập khác biệt.
- Tuyệt đối không xúi viết copy hay nối thread self-reply.

Dữ liệu tham khảo:
{json.dumps(compact_sources, ensure_ascii=False, indent=2)}

Trả về JSON object có key "trends" là một mảng đúng {n_briefs} phần tử, mỗi phần tử gồm:
{{
  "topic": "Tên chủ đề ngắn gọn (5-12 từ)",
  "hot_signal": "Dấu hiệu cho thấy chủ đề này đang kéo tương tác tốt trên Threads",
  "why_viral": "Tâm lý khiến người đọc thích/comment vào mạch chủ đề này",
  "content_angle": "Góc khai thác MỚI & ĐỘC ĐÁO (lựa canh gắp mắm, không trùng bài gốc)",
  "suggested_formats": ["confession", "hot_take", "tip_list", "story", "question", "observation"],
  "audience_hook": "1 câu gợi ý mở đầu thu hút (chỉ là hướng dẫn khung, chưa phải bài hoàn chỉnh)",
  "keywords": ["từ khóa 1", "từ khóa 2"],
  "niche": "Nhóm chủ đề ngắn gọn",
  "source_item_ids": ["id bài nguồn liên quan"]
}}"""

    raw = call_fn(HUMAN_GENZ_SYSTEM_RULES, user_prompt, 0.7)
    parsed = _extract_json_payload(raw)
    raw_list = parsed.get("trends") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError("AI không trả về danh sách trend hợp lệ.")

    all_ids = [c["id"] for c in compact_sources]
    out: List[Dict[str, Any]] = []
    for raw_t in raw_list[:n_briefs]:
        if not isinstance(raw_t, dict):
            continue
        src_ids = [str(x) for x in (raw_t.get("source_item_ids") or []) if str(x) in snapshot_map]
        if not src_ids and all_ids:
            src_ids = all_ids[:3]
        formats = [str(f).strip() for f in (raw_t.get("suggested_formats") or []) if str(f).strip() in VALID_FORMATS]
        if not formats:
            formats = ["confession", "observation"]
        out.append(
            {
                "topic": str(raw_t.get("topic") or "Trend mới từ Threads").strip(),
                "hot_signal": str(raw_t.get("hot_signal") or "").strip(),
                "why_viral": str(raw_t.get("why_viral") or "").strip(),
                "content_angle": str(raw_t.get("content_angle") or "").strip(),
                "suggested_formats": formats[:3],
                "audience_hook": str(raw_t.get("audience_hook") or "").strip(),
                "keywords": [str(k).strip() for k in (raw_t.get("keywords") or []) if str(k).strip()][:6],
                "niche": str(raw_t.get("niche") or niche or "Đời sống").strip(),
                "source_item_ids": src_ids,
                "source_snapshot": [snapshot_map[sid] for sid in src_ids if sid in snapshot_map],
            }
        )
    if not out:
        raise ValueError("Không trích xuất được trend brief nào từ phản hồi AI.")
    return out


def _build_persona_and_examples_block(
    store: ThreadsContentStore,
    persona_id: str,
) -> Tuple[Dict[str, Any], str]:
    persona = store.get_persona(persona_id) or DEFAULT_PERSONAS[0]
    examples = store.get_approved_style_examples(persona_id=persona["id"], limit=6)

    examples_block = ""
    if examples:
        lines = []
        for idx, ex in enumerate(examples, start=1):
            lines.append(f"Ví dụ {idx} ({ex.get('content_format', 'confession')}):\n\"\"\"{ex.get('content', '')}\"\"\"")
        examples_block = (
            "\nMẪU BÀI ĐÃ ĐƯỢC CON NGƯỜI DUYỆT TRƯỚC ĐÂY (HÃY HỌC ĐÚNG NHỊP ĐIỆU, XƯNG HÔ, ĐỘ TỰ NHIÊN NÀY):\n"
            + "\n".join(lines)
        )
    else:
        examples_block = "\n(Chưa có bài mẫu do người duyệt trước đó — hãy tuân thủ triệt để giọng Gen Z tự nhiên.)"
    return persona, examples_block


def generate_threads_posts(
    store: ThreadsContentStore,
    *,
    trend_brief: Optional[Dict[str, Any]] = None,
    source_items: Optional[Sequence[Dict[str, Any]]] = None,
    persona_id: str = "genz_relatable",
    content_format: str = "",
    count: int = 3,
    topic_hint: str = "",
    extra_instruction: str = "",
    llm_fn: Optional[LlmCallable] = None,
) -> List[Dict[str, Any]]:
    """Generate standalone unique Vietnamese Threads drafts and persist them in store."""
    n_posts = max(1, min(int(count or 3), 8))
    call_fn = llm_fn or call_gemini_text
    persona, examples_block = _build_persona_and_examples_block(store, persona_id)
    chosen_format = content_format.strip() if content_format and content_format.strip() in VALID_FORMATS else persona.get("default_format", "confession")

    ref_items = list(source_items or [])
    ref_texts = [str(it.get("text_content") or "") for it in ref_items if str(it.get("text_content") or "").strip()]
    source_ids: List[str] = []
    for sid in (trend_brief.get("source_item_ids") if trend_brief else []) or []:
        if str(sid).strip() and str(sid) not in source_ids:
            source_ids.append(str(sid))
    for it in ref_items:
        sid = str(it.get("id") or "").strip()
        if sid and sid not in source_ids:
            source_ids.append(sid)

    trend_context_parts: List[str] = []
    if trend_brief:
        trend_context_parts.append(
            "TREND BRIEF ĐANG BÁM:\n"
            + json.dumps(
                {
                    "topic": trend_brief.get("topic", ""),
                    "hot_signal": trend_brief.get("hot_signal", ""),
                    "why_viral": trend_brief.get("why_viral", ""),
                    "content_angle": trend_brief.get("content_angle", ""),
                    "audience_hook": trend_brief.get("audience_hook", ""),
                    "keywords": trend_brief.get("keywords", []),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    if ref_items:
        compact_refs = [
            {
                "author": it.get("author_handle") or "",
                "likes": it.get("likes_count") or 0,
                "comments": it.get("comments_count") or 0,
                "text_reference": str(it.get("text_content") or "")[:320],
            }
            for it in ref_items[:8]
        ]
        trend_context_parts.append(
            "BÀI THREADS CRAWL THAM KHẢO (CHỈ ĐỂ CẢM NHỊP & TREND, CẤM COPY CHỮ/Ý Y CHANG):\n"
            + json.dumps(compact_refs, ensure_ascii=False, indent=2)
        )
    if topic_hint and topic_hint.strip():
        trend_context_parts.append(f"CHỦ ĐỀ / Ý TƯỞNG CỤ THỂ CỦA NGƯỜI DÙNG: {topic_hint.strip()}")
    if extra_instruction and extra_instruction.strip():
        trend_context_parts.append(f"YÊU CẦU BỔ SUNG: {extra_instruction.strip()}")

    if not trend_context_parts:
        trend_context_parts.append("Hãy chọn một lát cắt đời sống/công việc sát thực tế Gen Z Việt Nam đang dễ đồng cảm trên Threads.")

    user_prompt = f"""PERSONA NHÂN VẬT:
- Tên giọng: {persona['name']}
- Ngách: {persona.get('niche', '')}
- Đối tượng đọc: {persona.get('target_audience', '')}
- Tone giọng: {persona.get('tone_desc', '')}
- Quy tắc viết: {persona.get('style_rules', '')}
- Định dạng ưu tiên: {chosen_format} (các định dạng hợp lệ: {", ".join(VALID_FORMATS)})
{examples_block}

NGỮ CẢNH & DỮ LIỆU ĐẦU VÀO:
{chr(10).join(trend_context_parts)}

NHIỆM VỤ:
Hãy sáng tạo {n_posts} bài Threads ĐỘC LẬP khác nhau hoàn toàn về góc mở đầu và cách kể.
RÀNG BUỘC QUAN TRỌNG:
- Mỗi bài là 1 bài đăng đơn hoàn chỉnh, dài 120 đến {TARGET_AI_CHARS} ký tự (tuyệt đối <= {MAX_THREADS_CHARS} ký tự).
- KHÔNG self-reply, KHÔNG "1/ 2/", KHÔNG câu chữ AI sáo rỗng.
- Mỗi bài mang góc nhìn riêng, tự nhiên như người thật gõ trên điện thoại.

Trả về JSON object với key "posts" chứa đúng {n_posts} object:
{{
  "posts": [
    {{
      "topic": "Chủ đề ngắn gọn của bài",
      "angle": "Góc tiếp cận khác biệt của bài này",
      "content_format": "{chosen_format}",
      "content": "Nội dung bài Threads hoàn chỉnh <= {TARGET_AI_CHARS} ký tự",
      "hashtags": [],
      "ai_notes": "Lý do ngắn gọn vì sao bài này tự nhiên và hợp đọc giả Threads"
    }}
  ]
}}"""

    raw = call_fn(HUMAN_GENZ_SYSTEM_RULES, user_prompt, 0.92)
    parsed = _extract_json_payload(raw)
    raw_posts = parsed.get("posts") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_posts, list) or not raw_posts:
        raise ValueError("AI không trả về danh sách bài viết hợp lệ.")

    created: List[Dict[str, Any]] = []
    trend_id = str(trend_brief.get("id") or "") if trend_brief else None
    fallback_topic = (trend_brief or {}).get("topic") or topic_hint or "Threads Post"

    for p in raw_posts[:n_posts]:
        if not isinstance(p, dict):
            continue
        content = _clamp_threads_post(str(p.get("content") or ""), MAX_THREADS_CHARS)
        if not content:
            continue
        fmt = str(p.get("content_format") or chosen_format).strip()
        if fmt not in VALID_FORMATS:
            fmt = chosen_format
        tags = [str(t).strip().lstrip("#") for t in (p.get("hashtags") or []) if str(t).strip()][:3]
        uniqueness = compute_text_uniqueness(content, ref_texts)
        cliches = detect_ai_cliches(content)
        draft = store.create_draft(
            {
                "trend_id": trend_id,
                "source_item_ids": source_ids,
                "persona_id": persona["id"],
                "content_format": fmt,
                "topic": str(p.get("topic") or fallback_topic).strip(),
                "angle": str(p.get("angle") or "").strip(),
                "content": content,
                "hashtags": tags,
                "char_count": len(content),
                "uniqueness_score": uniqueness,
                "ai_notes": str(p.get("ai_notes") or "").strip(),
                "ai_cliche_flags": cliches,
                "status": "draft",
            }
        )
        created.append(draft)

    if not created:
        raise ValueError("Không tạo được bài nháp nào có nội dung.")
    return created


REWRITE_MODE_INSTRUCTIONS: Dict[str, str] = {
    "more_genz": "Viết lại tự nhiên, đời thường, bớt sến và gần giọng Gen Z nhắn tin hơn nữa.",
    "shorter": "Rút gọn thật súc tích dưới 260 ký tự mà vẫn giữ đúng cú đấm cảm xúc và hook.",
    "spicier_hook": "Thay 2 câu mở đầu bằng hook tò mò hoặc nhận định thẳng thắn hơn khiến người lướt feed phải dừng lại.",
    "question_ending": "Giữ phần thân tự nhiên và đổi câu kết thành một câu hỏi mở thật khéo để kéo bình luận.",
    "fresh_angle": "Giữ chủ đề cốt lõi nhưng viết bằng một tình huống/lát cắt hoàn toàn mới.",
}


def rewrite_threads_post(
    store: ThreadsContentStore,
    draft: Dict[str, Any],
    *,
    mode: str = "more_genz",
    instruction: str = "",
    reference_texts: Optional[Sequence[str]] = None,
    llm_fn: Optional[LlmCallable] = None,
) -> Dict[str, Any]:
    """Rewrite an existing draft in-place while preserving standalone <=500 char constraints."""
    call_fn = llm_fn or call_gemini_text
    persona, examples_block = _build_persona_and_examples_block(store, draft.get("persona_id") or "genz_relatable")
    mode_key = str(mode or "more_genz").strip()
    mode_desc = REWRITE_MODE_INSTRUCTIONS.get(mode_key, REWRITE_MODE_INSTRUCTIONS["more_genz"])
    extra = f"\nYêu cầu thêm từ người duyệt: {instruction.strip()}" if instruction and instruction.strip() else ""

    user_prompt = f"""PERSONA: {persona['name']} — {persona.get('tone_desc', '')}
{examples_block}

BÀI NHÁP HIỆN TẠI:
\"\"\"{draft.get('content', '')}\"\"\"

YÊU CẦU CHỈNH SỬA ({mode_key}):
{mode_desc}{extra}

Hãy viết lại thành 1 bài Threads ĐỘC LẬP duy nhất, tối đa {TARGET_AI_CHARS} ký tự (tuyệt đối <= {MAX_THREADS_CHARS} ký tự), KHÔNG self-reply, KHÔNG văn mẫu AI.
Trả về JSON:
{{
  "content": "Nội dung bài đã viết lại",
  "angle": "Góc tiếp cận sau khi chỉnh",
  "ai_notes": "Ghi chú ngắn thay đổi chính"
}}"""

    raw = call_fn(HUMAN_GENZ_SYSTEM_RULES, user_prompt, 0.85)
    parsed = _extract_json_payload(raw)
    if not isinstance(parsed, dict) or not str(parsed.get("content") or "").strip():
        raise ValueError("AI không trả về nội dung viết lại hợp lệ.")

    new_content = _clamp_threads_post(str(parsed["content"]), MAX_THREADS_CHARS)
    uniqueness = compute_text_uniqueness(new_content, list(reference_texts or []))
    cliches = detect_ai_cliches(new_content)
    updated = store.update_draft(
        draft["id"],
        content=new_content,
        angle=str(parsed.get("angle") or draft.get("angle") or "").strip(),
        ai_notes=str(parsed.get("ai_notes") or draft.get("ai_notes") or "").strip(),
        uniqueness_score=uniqueness,
        ai_cliche_flags=cliches,
        status="draft",
    )
    return updated or draft

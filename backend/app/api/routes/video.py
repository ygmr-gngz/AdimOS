"""Video Prodüksiyon Motoru — Quiz / Ders / Shorts / Motivasyon / EducationalReel120."""
import logging
import time
import uuid
from typing import Optional, List, Literal
from fastapi import APIRouter, BackgroundTasks, HTTPException
import math
import traceback as _traceback
from pydantic import BaseModel, field_validator
from openai import RateLimitError as OpenAIRateLimitError, APITimeoutError
from app.db.supabase import get_supabase_client
from app.core.config import settings
from app.core.content_constants import TR_SPS, budget_params, scene_count_for_budget, NATURAL_SCENE_SECONDS
from app.modules.content.pronunciation_dict import apply_pronunciation_dict
from app.modules.content.quality_gates import (
    check_storyboard_quality,
    check_audio_volume,
    check_audio_urls,
    check_marketing_compliance,
    run_postcheck,
    normalize_loudness,
)
from app.modules.content.content_dedup import check_content_duplicate, save_content_fingerprint

logger = logging.getLogger(__name__)
router = APIRouter()
public_router = APIRouter()  # auth gerektirmeyen internal callback'ler

VIDEO_BUCKET = "video-tts"
_TTS_BACKOFF = (2, 8, 20)       # saniye — 3 deneme
_MAX_CONCURRENT = 2             # eşzamanlı pipeline sınırı
_WATCHDOG_MINUTES = 45

import threading
_pipeline_semaphore = threading.Semaphore(_MAX_CONCURRENT)

# ── Remotion devre kesici ─────────────────────────────────────
_remotion_lock = threading.Lock()
_remotion_consecutive_failures = 0
_CIRCUIT_OPEN_THRESHOLD = 5


# ── Pydantic modeller ─────────────────────────────────────────

class QuizOption(BaseModel):
    label: str
    text: str

class QuizQuestion(BaseModel):
    text: str
    options: List[QuizOption]
    correct_label: str
    explanation: Optional[str] = None


def _questions_are_blank(questions: Optional[List[QuizQuestion]]) -> bool:
    return not questions or all(
        not question.text.strip()
        and all(not option.text.strip() for option in question.options)
        for question in questions
    )


def _validate_manual_questions(questions: Optional[List[QuizQuestion]]) -> None:
    if not questions or _questions_are_blank(questions):
        return
    for index, question in enumerate(questions, 1):
        labels = [option.label.strip().upper() for option in question.options]
        if not question.text.strip() or labels != ["A", "B", "C", "D", "E"]:
            raise ValueError(f"Soru {index}: metin ve A-E şıkları eksiksiz olmalı")
        if any(not option.text.strip() for option in question.options):
            raise ValueError(f"Soru {index}: boş şık bırakılamaz")
        if question.correct_label.strip().upper() not in labels:
            raise ValueError(f"Soru {index}: doğru cevap A-E arasında olmalı")


def _effective_duration_tolerance(content_type: str, requested: int, supplied: int) -> int:
    """Uzun LLM/TTS içeriklerinde mutlak 8 saniyelik toleransı ölçeklendirir."""
    ratios = {"konu_anlatimi": 0.25, "soru_cozum": 0.25}
    ratio = ratios.get(content_type)
    return max(supplied, round(requested * ratio)) if ratio else supplied


# Remotion TRANSITION_FRAMES=15 ve FPS=30: composition her sahneye 0,5 sn
# ekler. Süre kapısı ham TTS toplamını değil gerçek render beklentisini ölçer.
_REMOTION_TRANSITION_SECONDS = 0.5


def _expected_render_duration(tts_seconds: float, scene_count: int, content_type: str = "") -> float:
    # Motivasyon sahneleri ses kaydırmamak için artık boş geçiş uzatması kullanmaz.
    transition = 0 if content_type == "motivasyon" else max(0, scene_count) * _REMOTION_TRANSITION_SECONDS
    return tts_seconds + transition


def _resolve_motivation_topic(raw_topic: str | None) -> tuple[str, str]:
    """Boş/yalnız boşluk motivasyon konusunu bankadan güvenli biçimde doldurur.

    Döner: (job'a kaydedilecek yalın başlık, LLM'e verilecek zengin bağlam).
    """
    clean = (raw_topic or "").strip()
    if clean:
        return clean, clean
    from app.core.content_bank_motivation import select_topic, format_topic_for_prompt
    entry = select_topic()
    return entry["title"], format_topic_for_prompt(entry)

class CreateVideoPayload(BaseModel):
    type: str                              # quiz | lesson | shorts | motivation | infographic | reel
    title: str
    lesson_name: Optional[str] = None
    topic: Optional[str] = None
    description: Optional[str] = None     # yönetmen notu / ek bağlam
    format: str = "16:9"
    target_duration_minutes: Optional[int] = 12
    questions: Optional[List[QuizQuestion]] = None
    pre_storyboard: Optional[dict] = None         # infografik önceden üretilmiş storyboard
    infographic_template: Optional[str] = None    # card_grid | comparison | process
    reel_mode: Literal["standard", "animated_illustration", "single_question"] = "standard"
    motivation_mode: Literal["editorial", "smiling", "viral_title"] = "editorial"
    # Süre kalite kapısı (Section 1)
    requested_duration_seconds: Optional[int] = None
    duration_tolerance_seconds: int = 15
    # İçerik tekrar engeli (Section 2)
    content_series: Optional[str] = None   # cikmis_soru | iki_dakikada_sgs | sik_hata | ...
    storyboard_version: Optional[int] = None  # yeniden oluşturma sayacı
    # Hedef kitle hattı (Bölüm 0.1) — 'ogrenci' | 'danisan'.
    # M8: ZORUNLU alan, varsayılan YOK. Danışan hattı (check_marketing_compliance)
    # TÜRMOB uyum kapısını bu alandan tetikler — sessiz "ogrenci" varsayımı bu
    # kapıyı görünmeden atlatabiliyordu. Eksik/geçersiz değer → 422 (Pydantic).
    content_track: Literal["ogrenci", "danisan"]
    grounding_mode: Literal["optional", "required"] = "optional"

    @field_validator("requested_duration_seconds", "duration_tolerance_seconds", mode="before")
    @classmethod
    def _coerce_duration_int(cls, v):
        if v is None:
            return v
        if isinstance(v, bool):
            raise ValueError("süre bool olamaz")
        if isinstance(v, int):
            return v
        if isinstance(v, float):
            if v != math.floor(v):
                raise ValueError(f"süre tam sayı olmalı, gelen: {v!r}")
            return int(v)
        if isinstance(v, str):
            v = v.strip().replace(",", ".")
            if not v:
                return None
            try:
                f = float(v)
            except ValueError:
                raise ValueError(f"süre sayısal olmalı, gelen: {v!r}")
            if f != math.floor(f):
                raise ValueError(f"süre tam sayı olmalı, gelen: {v!r}")
            return int(f)
        raise ValueError(f"süre için geçersiz tip: {type(v).__name__}")

class RejectBody(BaseModel):
    reason: Optional[str] = None


class ApproveBody(BaseModel):
    youtube_shorts: bool = True
    instagram_reels: bool = True
    instagram_carousel: bool = True
    instagram_single_image: bool = False
    facebook_video: bool = False
    facebook_post: bool = False

class RenderCallback(BaseModel):
    job_id: str
    status: str                            # done | failed
    video_url: Optional[str] = None
    error: Optional[str] = None
    cost_lambda_usd: Optional[float] = None   # bridge'den gelen render maliyeti
    render_id: Optional[str] = None
    elapsed_seconds: Optional[int] = None


# ── Veritabanı yardımcıları ───────────────────────────────────

def _get_job(job_id: str) -> dict:
    sb = get_supabase_client()
    r = sb.table("video_jobs").select("*").eq("id", job_id).execute()
    if not r.data:
        raise HTTPException(404, "Video görevi bulunamadı")
    return r.data[0]

def _set_status(job_id: str, status: str, extra: dict | None = None):
    sb = get_supabase_client()
    payload = {"status": status, "updated_at": "now()"}
    if extra:
        payload.update(extra)
    sb.table("video_jobs").update(payload).eq("id", job_id).execute()

def _get_brand() -> dict:
    try:
        sb = get_supabase_client()
        r = sb.table("brand_settings").select("*").eq("id", "default").execute()
        s = r.data[0] if r.data else {}
        return {
            "primary_color":    s.get("primary_color", "#0B2A4A"),
            "secondary_color":  s.get("secondary_color", "#C9A96E"),
            "background_color": s.get("background_color", "#FAF7F0"),
            "font_heading":     s.get("font_heading", "Playfair Display"),
            "font_body":        s.get("font_body", "Lato"),
            "logo_url":         s.get("logo_url"),
            "handle":           s.get("handle", "@adimmusavir"),
        }
    except Exception:
        return {
            "primary_color": "#0B2A4A", "secondary_color": "#C9A96E",
            "background_color": "#FAF7F0", "font_heading": "Playfair Display",
            "font_body": "Lato", "handle": "@adimmusavir",
        }


# ── Remotion warm-up ─────────────────────────────────────────

def _remotion_warm_up(url: str, job_id: str) -> bool:
    """
    Railway App Sleeping için warm-up: giderek artan timeout ile dener.
    Toplam max ~90 sn. True → yanıt verdi.
    """
    import httpx as _httpx
    attempts = [(15, 0), (30, 5), (45, 10)]  # (timeout_sn, önceki_bekleme_sn)
    for timeout, pre_sleep in attempts:
        if pre_sleep:
            logger.info(f"[video] {job_id[:8]} warm-up {pre_sleep}s bekliyor...")
            time.sleep(pre_sleep)
        try:
            r = _httpx.get(f"{url}/health", timeout=float(timeout))
            if r.status_code == 200:
                logger.info(f"[video] {job_id[:8]} Remotion yanıt verdi (timeout={timeout}s)")
                return True
            logger.warning(f"[video] {job_id[:8]} Remotion health HTTP {r.status_code}")
        except Exception as exc:
            logger.warning(f"[video] {job_id[:8]} warm-up timeout={timeout}s: {exc}")
    return False


# ── TTS — retry + pronunciation + cost tracking ───────────────

_TTS_HARD_TIMEOUT_SEC = 75  # sahne başına üst sınır (60-90sn aralığı) — bkz. fonksiyon docstring'i


def _tts_bytes(text: str) -> tuple[bytes, int]:
    """
    OpenAI TTS — env'den gelen ses kimliği, exponential backoff.
    Pronunciation + TR normalizasyonu uygulanır.

    2026-08-08 postmortem: OpenAI client'a verilen timeout=60.0 gerçek bir
    hangı engellemedi — bir iş 45 dk 'tts_generating' durumunda takılıp
    watchdog'a kaldı. httpx/SDK'nın kendi timeout'una güvenmek yerine
    ThreadPoolExecutor.result(timeout=...) ile BAĞIMSIZ, Python tarafında
    zorlanan bir üst sınır konuldu — SDK'nın timeout'u neden ateşlemediğini
    bilmesek de, biz kendi beklememizi kesin olarak durdurabiliyoruz.
    Not: alttaki thread gerçekten öldürülemez (Python'da mümkün değil),
    shutdown(wait=False) ile arka planda bırakılır — biz beklemeyiz.

    Returns: (ses_baytları, karakter_sayısı)
    Raises: PipelineErrorException — kota / auth hatası
            RuntimeError — geçici hata (timeout dahil) sonrası tüm denemeler başarısız
    """
    import concurrent.futures
    from openai import OpenAI
    from app.modules.content.openai_classifier import classify_openai_error
    from app.errors.registry import PipelineErrorException
    from app.modules.content.tr_speech_normalize import tr_speech_normalize

    text = apply_pronunciation_dict(tr_speech_normalize(text))

    # OpenAI TTS 4096 karakter sınırı — aşılırsa cümle sınırında kes
    _TTS_MAX = 4000
    if len(text) > _TTS_MAX:
        cut = text[:_TTS_MAX].rfind('. ')
        text = text[:cut + 1] if cut > _TTS_MAX // 2 else text[:_TTS_MAX]
        logger.warning(f"[tts] metin {len(text)} kara kısaltıldı (limit {_TTS_MAX})")

    char_count = len(text)
    client = OpenAI(api_key=settings.OPENAI_API_KEY, timeout=_TTS_HARD_TIMEOUT_SEC)

    voice = settings.TTS_VOICE_ID
    model = settings.TTS_MODEL
    speed = settings.TTS_SPEED

    last_err = None
    for attempt, wait in enumerate(_TTS_BACKOFF, 1):
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(
                client.audio.speech.create,
                model=model, voice=voice, input=text, speed=speed,
            )
            try:
                resp = future.result(timeout=_TTS_HARD_TIMEOUT_SEC)
            except concurrent.futures.TimeoutError:
                last_err = f"hard-timeout>{_TTS_HARD_TIMEOUT_SEC}s"
                logger.warning(
                    f"[tts] sert zaman aşımı (>{_TTS_HARD_TIMEOUT_SEC}s) "
                    f"attempt={attempt} retry_in={wait}s"
                )
                executor.shutdown(wait=False)   # arka plandaki thread'i bekleme
                time.sleep(wait)
                continue
            executor.shutdown(wait=False)
            logger.info(f"[tts] attempt={attempt} ok chars={char_count} voice={voice}")
            return resp.content, char_count
        except OpenAIRateLimitError as e:
            executor.shutdown(wait=False)
            last_err = e
            kind = classify_openai_error(e)
            if kind == "insufficient_quota":
                raise PipelineErrorException(
                    "openai_insufficient_quota",
                    admin_detail={"raw_error": str(e)[:200], "stage": "tts"},
                    stage="tts",
                ) from e
            logger.warning(f"[tts] rate_limit attempt={attempt} retry_in={wait}s")
            time.sleep(wait)
        except APITimeoutError as e:
            executor.shutdown(wait=False)
            last_err = e
            logger.warning(f"[tts] timeout attempt={attempt} retry_in={wait}s")
            time.sleep(wait)
        except Exception as e:
            executor.shutdown(wait=False)
            raise RuntimeError(f"[tts] OpenAI hatası: {e}") from e

    raise RuntimeError(f"[tts] {len(_TTS_BACKOFF)} denemeden sonra başarısız: {last_err}")

# ── Hece bütçesi yardımcıları ─────────────────────────────────────────────────
TR_VOWELS: frozenset[str] = frozenset("aeıioöuüAEIİOÖUÜ")


def _syllable_count(text: str) -> int:
    return sum(1 for ch in text if ch in TR_VOWELS)


def _syllable_budget_params(
    budget_seconds: float, content_type: str, scene_count: int | None = None
) -> tuple[int, int, int]:
    """
    (toplam_hece_bütçesi, sahne_başına_hece, sahne_sayısı) hesaplar.
    scene_count verilmezse content_constants.scene_count_for_budget kullanılır —
    content_type'a göre TÜR BAZLI NATURAL_SCENE_SECONDS ile (bkz. o modülün
    docstring'i; reels_short=5.5, motivasyon=4.0, ayrı ayrı ölçüldü).
    content_type ZORUNLU: scene_count verilse bile sessiz varsayılan risk
    almamak için istenir (API'nin ne için çağrıldığı her zaman açık kalsın).
    Hece/karakter matematiği app.core.content_constants.budget_params'a
    devredildi — hece bütçesi kapısı ve karakter sınırı artık TEK
    fonksiyondan besleniyor (bkz. o fonksiyonun docstring'i — daha önce
    bu ikisi bağımsız hesaplanıp sistematik olarak birbirinden sapmıştı).
    """
    n = scene_count if (scene_count and scene_count > 0) else scene_count_for_budget(budget_seconds, content_type)
    n = max(1, n)
    total, per_scene, _, _ = budget_params(budget_seconds, n, content_type)
    return total, per_scene, n


def _check_syllable_budget(
    storyboard: dict, budget_seconds: float, content_type: str, target_scene_count: int | None = None,
) -> tuple[bool, str | None]:
    """
    reels_short/motivasyon için sahne hece bütçesi doğrulaması.
    Bütçe = budget_seconds × TR_SPS hece/s; sahne başına hedef süreden türetilir.

    Tolerans ASİMETRİK (2026-08-07, üç ardışık regen turunda ~%-43/-50 sapma
    görüldükten sonra): fazla üretim doğrudan zarar verir (süre kapısına takılır,
    kart taşar) → +%20'de kes. Eksik üretim regen turlarıyla telafi edilebilir
    ama önceki eşik (yalnızca üst sınır) bunu hiç yakalamıyordu — alt sınır
    hesaplanıp scene_details'e yazılıyor ama pass/fail'e hiç etki etmiyordu.
    Şimdi -%15'te de kesiliyor (üsttekinden sıkı — sistematik sapma eksi yönde).

    target_scene_count: generate_educational_reel_storyboard'a VERİLEN hedef sahne
    sayısı. 2026-08-07 (2. bulgu): önceden burada len(scenes) (GERÇEK üretilen
    sayı, örn. model talimatı görmezden gelip 8 üretmişse 8) kullanılıyordu —
    bu da "sahne başına ~33 hece hedefle" gibi, üretim anında modele verilen
    hedeften (~24 hece, target_scene_count=11 ile) FARKLI bir sayı üretiyordu.
    Şimdi ikisi de aynı budget_params(budget_seconds, n) çağrısından geliyor.
    """
    scenes = storyboard.get("scenes", [])
    _n = target_scene_count if (target_scene_count and target_scene_count > 0) else len(scenes)
    total_budget, syl_per_scene, _ = _syllable_budget_params(budget_seconds, content_type, _n)
    tolerance = max(3, round(syl_per_scene * 0.15))
    lo, hi = syl_per_scene - tolerance, syl_per_scene + tolerance

    scene_details: list[str] = []
    total_syl = 0
    for s in scenes:
        syl = _syllable_count(s.get("voice_text") or "")
        total_syl += syl
        if syl < lo or syl > hi:
            scene_details.append(f"sahne {s.get('id', '?')}: {syl} hece")

    deviation = (total_syl / total_budget - 1) if total_budget else 0.0
    if deviation > 0.20 or deviation < -0.15:
        pct = deviation * 100
        if deviation > 0:
            yon_msg = f"Hece bütçesi aşıldı: {total_syl:.0f}/{total_budget:.0f} hece (%{pct:.0f} fazla). DAHA KISA yaz."
        else:
            yon_msg = f"Hece bütçesi yetersiz: {total_syl:.0f}/{total_budget:.0f} hece (%{-pct:.0f} eksik). DAHA UZUN yaz."
        detail = (
            f"{yon_msg} Sahne başına ~{syl_per_scene} hece (±{tolerance}) hedefle."
            + (f" Sorunlu: {'; '.join(scene_details[:4])}" if scene_details else "")
        )
        return False, detail
    return True, None


def _attach_visual_assets(scenes: list[dict], job_id: str, content_track: str) -> list[dict]:
    """
    Motivasyon sahnelerine tema + görsel atar (visual_library.select_asset — DB'den,
    lisanslı, deterministik). /create seviyesinde kütüphanenin hazır olduğu zaten
    doğrulanmış olsa da (motivation_library_ready), select_asset yine de belirli bir
    tema için aday tükenmişse asset_license_missing fırlatabilir — burada YUTULMAZ,
    job'u durdurur (sessiz görselsiz fallback yok; kullanıcı kararı).
    """
    from app.modules.content.visual_library import theme_for_scene, select_asset

    sb = get_supabase_client()
    recently_used: list[str] = []
    try:
        recent_jobs = (
            sb.table("video_jobs")
            .select("id")
            .eq("type", "motivasyon")   # kolon adı 'type' — 'content_type' bu şemada hiç yoktu
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        )
        recent_job_ids = [j["id"] for j in (recent_jobs.data or []) if j["id"] != job_id]
        if recent_job_ids:
            recent_scenes = (
                sb.table("video_scenes")
                .select("image_asset_id")
                .in_("job_id", recent_job_ids)
                .execute()
            )
            recently_used = [
                s["image_asset_id"] for s in (recent_scenes.data or []) if s.get("image_asset_id")
            ]
    except Exception as exc:
        from app.errors.registry import PipelineErrorException
        logger.error("[visual] job=%s recently_used sorgu hatası: %s", job_id, exc)
        raise PipelineErrorException(
            "visual_selection_failed",
            admin_detail={"reason": "recently_used_query_failed", "error": str(exc)},
            stage="visual",
        ) from exc

    used_in_video: list[str] = []
    face_count = 0
    for s in scenes:
        theme = theme_for_scene(s, content_track=content_track)
        if not theme:
            continue
        asset = select_asset(
            theme=theme, job_id=job_id, content_track=content_track,
            used_in_video=used_in_video, recently_used=recently_used,
            face_count=face_count,
        )
        s["image_url"] = asset["public_url"]
        s["image_asset_id"] = asset["asset_id"]
        s["visual_source"] = "photo"
        used_in_video.append(asset["asset_id"])
        if asset.get("has_face"):
            face_count += 1
        logger.info(
            "[visual] %s sahne=%s tema=%s asset_id=%s",
            job_id[:8], s.get("id"), theme, asset["asset_id"],
        )

    duplicate_assets = len(used_in_video) - len(set(used_in_video))
    if duplicate_assets:
        logger.warning(
            "[visual] %s AYNI GÖRSEL BİRDEN FAZLA KULLANILDI (%d tekrar) — "
            "select_asset dedup mantığında hata olabilir", job_id[:8], duplicate_assets,
        )

    # Gözlem amaçlı — henüz job'u durdurmuyor (kütüphane yeni dolduruldu, ilk
    # gerçek job'ların tamamlanıp izlenmesi bekleniyor; sert kapı daha sonra).
    from app.core.content_constants import VISUAL_SURFACE_MINIMUMS
    photo_count = sum(1 for s in scenes if s.get("visual_source") == "photo")
    mins = VISUAL_SURFACE_MINIMUMS.get("motivasyon", {})
    min_surfaces, min_photos = mins.get("min_visual_surfaces", 0), mins.get("min_photos", 0)
    surfaces_ok = len(scenes) >= min_surfaces
    photos_ok = photo_count >= min_photos
    logger.info(
        "[visual] %s min_visual_surfaces kapısı: sahne=%d/%d %s | foto=%d/%d %s",
        job_id[:8], len(scenes), min_surfaces, "GEÇTİ" if surfaces_ok else "BAŞARISIZ",
        photo_count, min_photos, "GEÇTİ" if photos_ok else "BAŞARISIZ",
    )
    return scenes


def _generate_storyboard_for_regen(
    content_type: str,
    payload,
    brand: dict,
    corrected_seconds: float,
    correction_hint: str,
    job_id: str = "",
) -> dict | None:
    """
    Tek bir üretim denemesi — hece bütçesi doğrulaması yapmaz.
    Desteklenmeyen içerik tipleri için None döner.
    _regen_storyboard_for_duration tarafından (gerekirse 2 kez) çağrılır.

    2026-08-07 (2. revizyon): sahne sayısı önceki turdan SABİTLENMİYOR —
    corrected_seconds'tan NATURAL_SCENE_SECONDS (5.5sn, content_constants.py)
    ile yeniden ölçekleniyor. İlk deneme (previous_scene_count sabitleme)
    yanlış çıktı: model doğal sahne uzunluğunu (~26 hece/~5.9sn) aşmıyor,
    bunun yerine bütçe büyüdükçe sahne SAYISI artmalı — sahne uzunluğu değil.
    """
    if content_type == "reels_short":
        if payload.reel_mode == "single_question":
            from app.modules.content.reel_enhancements import build_single_question_reel
            from app.modules.sgs.storyboard import generate_topic_quiz_questions
            if _questions_are_blank(payload.questions):
                generated = generate_topic_quiz_questions(
                    payload.topic or payload.title, payload.lesson_name or "SGS", count=1,
                )
                payload.questions = [QuizQuestion(**generated[0])]
            question = payload.questions[0].model_dump()
            return build_single_question_reel(
                title=payload.title, topic=payload.topic or payload.title,
                subject=payload.lesson_name or "SGS", question=question, brand=brand,
            )
        from app.modules.sgs.educational_reel_storyboard import generate_educational_reel_storyboard
        _, _, _regen_sc = _syllable_budget_params(corrected_seconds, content_type)
        sb_new = generate_educational_reel_storyboard(
            title=payload.title,
            topic=payload.topic or payload.title,
            subject=payload.lesson_name or "SGS",
            content_series=payload.content_series,
            description=payload.description or "",
            brand=brand,
            budget_seconds=corrected_seconds,
            syllable_feedback=correction_hint,
            scene_count=_regen_sc,
        )
        sb_new["format"] = payload.format or "9:16"
        for i, s in enumerate(sb_new.get("scenes", []), 1):
            s["id"] = i
        return sb_new

    elif content_type == "motivasyon":
        from app.modules.content.motivation_generator import generate_motivation_storyboard
        result = generate_motivation_storyboard(
            # İlk turda bankadan seçildiyse payload.topic zaten yazılmıştı (bkz.
            # _run_pipeline_inner motivasyon dalı) — regen AYNI konuyu kullanır,
            # yeniden rastgele seçmez.
            topic=payload.topic or payload.title,
            duration=max(15, int(corrected_seconds)),
            platform="reels",
            job_id=job_id,
            correction_hint=correction_hint,
            style="smiling" if payload.motivation_mode in ("smiling", "viral_title") else "enhanced",
        )
        scenes = []
        for i, scene in enumerate(result.get("scenes", []), 1):
            s = dict(scene)
            s["id"] = i
            if not s.get("component"):
                s["component"] = "MotivationScene"
            if not s.get("voice_text"):
                s["voice_text"] = s.get("spoken_text") or s.get("narration") or ""
            scenes.append(s)
        scenes = _attach_visual_assets(scenes, job_id, payload.content_track)
        return {
            "video_type": payload.type,
            "title": result.get("title", payload.title),
            "format": payload.format,
            "language": "tr",
            "brand": brand,
            "scenes": scenes,
        }

    elif content_type == "konu_anlatimi":
        from app.modules.sgs.lesson_storyboard import generate_lesson_storyboard
        corrected_min = max(1.0, corrected_seconds / 60.0)
        raw = generate_lesson_storyboard(
            title=payload.title,
            topic=payload.topic or payload.title,
            subject=payload.lesson_name or "SGS",
            target_minutes=corrected_min,
            description="\n\n".join(filter(None, [payload.description or "", correction_hint])),
        )
        scenes = raw.get("scenes", [])
        for i, s in enumerate(scenes, 1):
            s["id"] = i
        return {
            "video_type": "konu_anlatimi",
            "title": payload.title,
            "lesson_name": payload.lesson_name,
            "topic": payload.topic,
            "format": payload.format,
            "language": "tr",
            "brand": brand,
            "scenes": scenes,
        }

    return None  # soru_cozum / gorsel_post — yeniden üretim desteklenmiyor


def _regen_storyboard_for_duration(
    content_type: str,
    payload,
    brand: dict,
    corrected_seconds: float,
    correction_hint: str,
    turn: int = 0,
    job_id: str = "",
) -> tuple[dict | None, dict | None]:
    """
    Süre düzeltmesiyle storyboard yeniden üretir, ardından — yalnızca
    NATURAL_SCENE_SECONDS'ta tanımlı türler için (reels_short, motivasyon) —
    hece bütçesini doğrular (en fazla 2 deneme). konu_anlatimi/soru_cozum için
    hece doğrulaması hiç ÖLÇÜLMEDİ (uzun-form ders içeriği için hece/sahne
    kavramı hiç kurulmadı) — o türler için sessizce YANLIŞ bir pacing sabitiyle
    "geçti" saymak yerine bu adım açıkça ATLANIR (aşağıdaki content_type kontrolü).

    Döner: (storyboard, None)                       → başarı / doğrulama atlandı
           (None, None)                              → içerik tipi desteklenmiyor
           (None, {"reason": ..., ...})               → 2 denemede de hece bütçesi
                                                          aşıldı — çağıran job'u
                                                          TTS'e göndermeden durdurmalı
    """
    # _generate_storyboard_for_regen'in reels_short/motivasyon için üretim anında
    # kullandığı hedef sahne sayısıyla AYNI hesap — aksi halde bu doğrulama
    # len(scenes) (GERÇEK üretilen, modelin talimatı hiç görmezden gelmiş
    # olabileceği sayı) kullanır ve "sahne başına X hece" mesajı üretim anında
    # modele söylenenden farklı çıkar. NATURAL_SCENE_SECONDS'ta yoksa (konu_anlatimi
    # gibi ölçülmemiş türler) hedef hesaplanamaz — None kalır, aşağıda kontrol edilir.
    _target_sc: int | None = None
    _target_total_syl: int | None = None
    if content_type in NATURAL_SCENE_SECONDS:
        _target_total_syl, _, _target_sc = _syllable_budget_params(corrected_seconds, content_type)

    if content_type == "motivasyon":
        # 2026-08-09 — kullanıcı hipotezi: her turda hangi hint'in gittiği ve o
        # turun hedef_hece/sahne sayısının ne olduğu görünmüyordu. sgs-content
        # retry'si (motivation_generator.py içinde) ile bu hece-bütçesi retry'si
        # AYNI storyboard üzerinde art arda çalışıyor — biri diğerinin düzeltmesini
        # bozabiliyor mu, bunu görmek için ikisi de ayrı ayrı loglanıyor.
        logger.info(
            "[motivation-retry] tur=%d hint_var=%s hint_hash=%s hedef_hece=%s sahne=%s",
            turn, bool(correction_hint),
            __import__("hashlib").sha256((correction_hint or "").encode("utf-8")).hexdigest()[:12],
            _target_total_syl, _target_sc,
        )
    sb_new = _generate_storyboard_for_regen(content_type, payload, brand, corrected_seconds, correction_hint, job_id)
    if sb_new is None:
        return None, None

    if content_type not in NATURAL_SCENE_SECONDS:
        logger.info(
            "[syllable-budget] content_type=%s için ölçülmüş pacing yok — hece doğrulaması atlandı",
            content_type,
        )
        return sb_new, None

    feedback = correction_hint
    for attempt in (1, 2):
        scenes = sb_new.get("scenes", [])
        total_budget, _, _ = _syllable_budget_params(corrected_seconds, content_type, _target_sc)
        actual_syl = sum(_syllable_count(s.get("voice_text") or "") for s in scenes)
        pct = ((actual_syl / total_budget) - 1) * 100 if total_budget else 0.0
        ok, detail = _check_syllable_budget(sb_new, corrected_seconds, content_type, target_scene_count=_target_sc)
        logger.warning(
            "[syllable-budget] tur=%d bütçe_saniye=%.1f hedef_hece=%d üretilen_hece=%d "
            "sapma=%%%.0f deneme=%d/2",
            turn, corrected_seconds, total_budget, actual_syl, pct, attempt,
        )
        if ok:
            return sb_new, None
        if attempt == 1:
            feedback = detail or feedback
            if content_type == "motivasyon":
                logger.info(
                    "[motivation-retry] tur=%d hint_var=%s hint_hash=%s hedef_hece=%s sahne=%s (ic-deneme=2/2)",
                    turn, bool(feedback),
                    __import__("hashlib").sha256((feedback or "").encode("utf-8")).hexdigest()[:12],
                    _target_total_syl, _target_sc,
                )
            sb_new = _generate_storyboard_for_regen(content_type, payload, brand, corrected_seconds, feedback, job_id)
            if sb_new is None:
                return None, None

    # 2 deneme sonunda hâlâ aşılıyor — sessizce TTS'e gönderilmez (çağıran durdurur).
    return None, {
        "reason": "syllable_budget_exceeded_after_regen",
        "target_syllables": total_budget,
        "actual_syllables": actual_syl,
        "deviation_pct": round(pct, 1),
    }


def _ffprobe_duration(audio_bytes: bytes) -> tuple[float | None, str | None]:
    """ffprobe ile gerçek ses süresini ölçer.
    Dönüş: (saniye, None) — başarı | (None, hata_mesajı) — başarısızlık.
    "estimated" yolu yoktur; hata_mesajı duration_source="missing" yazarken kaydedilir.
    """
    import subprocess
    import tempfile
    import os
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_streams",
                tmp_path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            err = f"ffprobe returncode={result.returncode} stderr={result.stderr[:200]}"
            return None, err
        import json as _json_probe
        data = _json_probe.loads(result.stdout)
        for stream in data.get("streams", []):
            dur = stream.get("duration")
            if dur is not None:
                return float(dur), None
        return None, "ffprobe: akışlarda 'duration' alanı bulunamadı"
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        logger.warning("[video] ffprobe ölçümü başarısız: %s", exc)
        return None, err
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

def _upload_tts(audio_bytes: bytes, filename: str) -> str:
    """TTS ses dosyasını Supabase Storage'a yükle, public URL döndür."""
    sb = get_supabase_client()
    try:
        buckets = [b.name if hasattr(b, "name") else b.get("name", "") for b in sb.storage.list_buckets()]
        if VIDEO_BUCKET not in buckets:
            sb.storage.create_bucket(VIDEO_BUCKET, options={"public": True})
    except Exception as e:
        logger.warning(f"[video] TTS bucket kontrol: {e}")
    path = f"scenes/{filename}"
    sb.storage.from_(VIDEO_BUCKET).upload(path, audio_bytes, {"content-type": "audio/mpeg", "upsert": "true"})
    return sb.storage.from_(VIDEO_BUCKET).get_public_url(path)


CARD_STILL_BACKGROUNDS = {"canvas", "navy", "white"}  # bridge server/index.ts BACKGROUND_HEX ile birebir


def _generate_card_stills(job_id: str, storyboard: dict, background: str = "canvas") -> list[str] | None:
    """
    2026-08-08: reels render'ı bittiğinde kart sahnelerinden (AccountCardScene/
    JournalEntryScene/TableScene/CommonMistakeScene/RuleBoxScene) 1080x1920 PNG
    still çıkarır (Instagram carousel/tekil post için — video üretiminden
    ücretsiz yan çıktı) ve video_jobs.publish_package.card_stills'e yazar.

    background: 'canvas' (varsayılan) | 'navy' | 'white' — yalnızca sayfa
    zemini değişir, kartın kendi zemini (surface) sabit kalır (CardShell.tsx).

    İki çağıran:
      1. render-callback → background_tasks (fire-and-forget, best-effort,
         render zaten 'ready_for_review', bu adım job'u FAILED yapmaz).
      2. POST /jobs/{id}/card-stills (panelden manuel, senkron — dönüş değeri
         doğrudan kullanıcıya yansır, bu yüzden None/list ayrımı önemli).
    Döner: başarılı URL listesi, veya hiçbir şey üretilemediyse None.
    """
    from app.modules.sgs.educational_reel_storyboard import CARD_COMPONENTS

    remotion_url = settings.REMOTION_URL
    is_configured = bool(
        remotion_url and "localhost" not in remotion_url and "127.0.0.1" not in remotion_url
    )
    if not is_configured:
        return None

    scenes = storyboard.get("scenes", [])
    card_scene_ids = [s["id"] for s in scenes if s.get("component") in CARD_COMPONENTS]
    if not card_scene_ids:
        logger.info(f"[card-stills] {job_id[:8]} kart sahnesi yok, atlandı")
        return None

    import httpx
    try:
        resp = httpx.post(
            f"{remotion_url}/stills",
            json={
                "job_id": job_id, "storyboard": storyboard,
                "scene_ids": card_scene_ids, "background": background,
            },
            timeout=180,
        )
        if resp.status_code != 200:
            logger.error(f"[card-stills] {job_id[:8]} HTTP {resp.status_code}: {resp.text[:300]}")
            return None
        data = resp.json()
        stills = data.get("stills") or []
        failures = data.get("failures") or []
        if failures:
            logger.warning(f"[card-stills] {job_id[:8]} kısmi başarısızlık: {failures}")
        if not stills:
            logger.warning(f"[card-stills] {job_id[:8]} hiç still üretilmedi ({len(card_scene_ids)} istendi)")
            return None

        urls = [s["url"] for s in stills]
        sb = get_supabase_client()
        existing = sb.table("video_jobs").select("publish_package").eq("id", job_id).execute()
        prior_package = (existing.data or [{}])[0].get("publish_package") or {}
        sb.table("video_jobs").update({
            "publish_package": {**prior_package, "card_stills": urls, "card_stills_background": background},
        }).eq("id", job_id).execute()
        logger.info(
            f"[card-stills] {job_id[:8]} fon={background} {len(urls)}/{len(card_scene_ids)} still "
            "yüklendi ve publish_package.card_stills'e yazıldı"
        )
        return urls
    except Exception as e:
        logger.error(f"[card-stills] {job_id[:8]} hata: {e}")
        return None


def _generate_summary_post(job_id: str, storyboard: dict) -> str | None:
    """Reels storyboard'undan tek 1080x1350 özet görsel üretip pakete yazar."""
    remotion_url = settings.REMOTION_URL
    if not remotion_url or "localhost" in remotion_url or "127.0.0.1" in remotion_url:
        logger.error("[summary-post] %s Remotion URL yapılandırılmamış", job_id[:8])
        return None
    import httpx
    try:
        response = httpx.post(
            f"{remotion_url}/summary-post",
            json={"job_id": job_id, "storyboard": storyboard},
            timeout=180,
        )
        if response.status_code != 200:
            logger.error("[summary-post] %s HTTP %s: %s", job_id[:8], response.status_code, response.text[:300])
            return None
        url = response.json().get("summary_post")
        if not url:
            logger.error("[summary-post] %s yanıt URL içermiyor", job_id[:8])
            return None
        sb = get_supabase_client()
        existing = sb.table("video_jobs").select("publish_package").eq("id", job_id).execute()
        prior_package = (existing.data or [{}])[0].get("publish_package") or {}
        sb.table("video_jobs").update({
            "publish_package": {**prior_package, "summary_post": url},
        }).eq("id", job_id).execute()
        logger.info("[summary-post] %s publish_package.summary_post yazıldı", job_id[:8])
        return str(url)
    except Exception as exc:
        logger.error("[summary-post] %s hata: %s", job_id[:8], exc)
        return None


def _generate_reel_social_assets(job_id: str, storyboard: dict) -> None:
    """Race-free sıra: önce carousel, sonra tek görsel; hatayı pakette görünür kılar."""
    stills = _generate_card_stills(job_id, storyboard)
    summary = _generate_summary_post(job_id, storyboard)
    if stills and summary:
        return
    sb = get_supabase_client()
    existing = sb.table("video_jobs").select("publish_package").eq("id", job_id).execute()
    prior_package = (existing.data or [{}])[0].get("publish_package") or {}
    failures = []
    if not stills:
        failures.append("card_stills")
    if not summary:
        failures.append("summary_post")
    sb.table("video_jobs").update({
        "publish_package": {**prior_package, "social_assets_error": failures},
    }).eq("id", job_id).execute()
    logger.error("[social-assets] %s eksik=%s", job_id[:8], failures)


# ── Quiz storyboard üretimi ───────────────────────────────────

def _build_quiz_storyboard(
    title: str, lesson_name: str, topic: str,
    questions: List[QuizQuestion], format: str, brand: dict,
    description: str = "",
) -> dict:
    """
    Her soru için bir SplitQuizScene (16:9) veya SplitQuizVerticalScene (9:16) üretir.
    Sol panel = soru + şıklar, Sağ panel = çözüm adımları animasyonlu açılır.
    """
    total = len(questions)
    scenes = []
    sid = 1
    scene_component = "SplitQuizVerticalScene" if format == "9:16" else "SplitQuizScene"

    intro_voice = (
        f"Merhaba. Bu videoda {lesson_name} dersinden {topic} konusuna ait "
        f"{total} soruyu birlikte çözeceğiz."
    )
    if description:
        intro_voice += f" {description}"

    scenes.append({
        "id": sid, "component": "IntroScene", "duration_seconds": 8,
        "title": title,
        "subtitle": f"{lesson_name} — Soru Çözüm Serisi",
        "voice_text": intro_voice,
    })
    sid += 1

    for i, q in enumerate(questions):
        qno = i + 1
        correct_opt = next((o for o in q.options if o.label == q.correct_label), None)
        explanation = q.explanation or (f"{correct_opt.text}" if correct_opt else "")

        solution_steps = []
        solution_steps.append({
            "type": "text",
            "text": f"Doğru cevap: {q.correct_label} — {correct_opt.text if correct_opt else ''}",
        })
        if explanation:
            solution_steps.append({"type": "text", "text": explanation})

        voice_text = (
            f"{qno}. soru: {q.text}. "
            "Seçenekler: "
            + " ".join(f"{o.label} şıkkı: {o.text}" for o in q.options)
            + f". Doğru cevap {q.correct_label} şıkkıdır. {explanation}"
        )

        scenes.append({
            "id": sid,
            "component": scene_component,
            "duration_seconds": 35,
            "question_number": qno,
            "total_questions": total,
            "question_text": q.text,
            "options": [{"label": o.label, "text": o.text} for o in q.options],
            "correct_label": q.correct_label,
            "reveal_correct": True,
            "solution_steps": solution_steps,
            "explanation": explanation,
            "title": lesson_name,
            "voice_text": voice_text,
        })
        sid += 1

    scenes.append({
        "id": sid, "component": "OutroScene", "duration_seconds": 8,
        "title": "Soru Çözümü Tamamlandı",
        "subtitle": f"{lesson_name} dersinden {total} soru çözüldü. Başarılar!",
        "voice_text": (
            f"Bu videoda {lesson_name} dersinden {total} soruyu birlikte çözdük. "
            "Umarım faydalı olmuştur. Başarılar!"
        ),
    })

    return {
        "video_type": "quiz",
        "title": title,
        "lesson_name": lesson_name,
        "topic": topic,
        "format": format,
        "language": "tr",
        "brand": brand,
        "scenes": scenes,
    }


# ── Remotion render yardımcısı ───────────────────────────────

def _run_remotion_render(job_id: str, storyboard: dict, has_audio: bool = True) -> None:
    """Devre kesici → warm-up → /render POST → status güncelleme."""
    import httpx
    global _remotion_consecutive_failures

    remotion_url = settings.REMOTION_URL
    is_configured = bool(
        remotion_url
        and "localhost" not in remotion_url
        and "127.0.0.1" not in remotion_url
    )
    if not is_configured:
        logger.info(f"[video] {job_id[:8]} Remotion yapılandırılmamış → hazır")
        _set_status(job_id, "ready_for_review", {
            "error_message": (
                ("Render sunucusu bağlı değil — ses sahneleri hazır. " if has_audio
                 else "Render sunucusu bağlı değil — storyboard hazır. ")
                + "REMOTION_URL ortam değişkenini yapılandırın."
            )
        })
        return

    with _remotion_lock:
        circuit_open = _remotion_consecutive_failures >= _CIRCUIT_OPEN_THRESHOLD
        fail_count = _remotion_consecutive_failures

    if circuit_open:
        logger.warning(f"[video] {job_id[:8]} devre kesici açık ({fail_count} ardışık hata)")
        _set_status(job_id, "ready_for_review", {
            "error_message": (
                f"Render servisi yanıt vermiyor (devre kesici: {fail_count} ardışık hata). "
                + ("Ses sahneleri hazır — servis düzelince 'Yeniden Dene' ile render başlatın."
                   if has_audio else
                   "Storyboard hazır — servis düzelince 'Yeniden Dene' ile render başlatın.")
            )
        })
        return

    _set_status(job_id, "warmup_pinging")
    logger.info(f"[video] {job_id[:8]} Remotion warm-up başlıyor ({remotion_url})")
    service_up = _remotion_warm_up(remotion_url, job_id)

    if not service_up:
        with _remotion_lock:
            _remotion_consecutive_failures += 1
            fail_count = _remotion_consecutive_failures
        logger.error(f"[video] {job_id[:8]} Remotion 90s içinde yanıt vermedi (ardışık: {fail_count})")
        _set_status(job_id, "failed", {
            "error_message": (
                "Render servisi 90 saniye boyunca yanıt vermedi. "
                "Railway servisinin ayakta olduğundan emin olup 'Yeniden Dene' ile tekrar başlatın."
            )
        })
        return

    with _remotion_lock:
        _remotion_consecutive_failures = 0

    # Bridge atomik geçişi: status='warmup_pinging' → 'rendering' (bridge tarafında kontrol edilir).
    # Backend 'warmup_pinging' yazar; bridge POST aldıktan sonra 'warmup_pinging'→'rendering' günceller.
    # Eğer iki worker aynı job'u gönderirse, ikincisi bridge'de WHERE status='warmup_pinging'
    # koşulunu geçemez ve render atlanır.
    _set_status(job_id, "warmup_pinging")
    logger.info(f"[video] {job_id[:8]} Remotion render tetikleniyor (status=warmup_pinging)")
    try:
        resp = httpx.post(
            f"{remotion_url}/render",
            json={"job_id": job_id, "storyboard": storyboard},
            timeout=60,
        )
        if resp.status_code != 200:
            raise Exception(f"Render başarısız (HTTP {resp.status_code}): {resp.text[:200]}")
        logger.info(f"[video] {job_id[:8]} Remotion render başlatıldı: {resp.json()}")
    except Exception as e:
        with _remotion_lock:
            _remotion_consecutive_failures += 1
        logger.error(f"[video] {job_id[:8]} Remotion render hatası: {e}")
        _set_status(job_id, "failed", {
            "error_message": (
                f"Render başarısız: {str(e)[:300]} — "
                + ("Ses sahneleri hazır. Railway servisini kontrol edip 'Yeniden Dene' ile tekrar başlatın."
                   if has_audio else
                   "Railway servisini kontrol edip 'Yeniden Dene' ile tekrar başlatın.")
            )
        })


# ── Arkaplan pipeline ─────────────────────────────────────────

def _run_pipeline(
    job_id: str,
    payload: CreateVideoPayload,
    _seed_corrected_sec: float | None = None,
    _seed_hint: str | None = None,
    _seed_turn: int = 0,
):
    """
    Storyboard → TTS → Remotion render pipeline'ı.
    Eşzamanlı çalışma _pipeline_semaphore ile sınırlandırılır.

    _seed_* parametreleri yalnızca render-sonrası süre kapalı döngüsü
    (bkz. render_callback) tarafından kullanılır: postcheck ölçülen gerçek
    süreyle storyboard'u yeniden ürettirmek için mevcut süre döngüsünü
    (bkz. _run_pipeline_inner) belirli bir turdan başlatır.
    """
    acquired = _pipeline_semaphore.acquire(timeout=600)
    if not acquired:
        logger.error(f"[video] {job_id} semaphore alınamadı — başka pipeline dolup taştı")
        _set_status(job_id, "failed", {
            "error_message": "Sistem meşgul. Lütfen birkaç dakika sonra yeniden deneyin."
        })
        return

    try:
        _run_pipeline_inner(job_id, payload, _seed_corrected_sec, _seed_hint, _seed_turn)
    finally:
        _pipeline_semaphore.release()


def _run_pipeline_inner(
    job_id: str,
    payload: CreateVideoPayload,
    _seed_corrected_sec: float | None = None,
    _seed_hint: str | None = None,
    _seed_turn: int = 0,
):
    """Gerçek pipeline mantığı — semaphore altında çalışır."""
    from app.domain.content_type import normalize_content_type
    from app.errors.registry import PipelineErrorException
    sb = get_supabase_client()
    brand = _get_brand()
    total_tts_chars = 0

    # ── 0. Tip normalizasyonu (kanonik türe çevir) ────────────────
    try:
        content_type = normalize_content_type(payload.type)
    except PipelineErrorException as e:
        logger.error(f"[video] {job_id[:8]} unknown_content_type raw={payload.type!r}")
        _set_status(job_id, "failed", {
            "error_code": e.error_code,
            "error_message": e.user_message,
        })
        return
    logger.info(f"[video] {job_id[:8]} content_type={content_type!r} raw={payload.type!r}")
    logger.info(
        "[generation-provenance] generation=%s type=%s topic_hash=%s payload_source=current_request",
        job_id[:12], content_type,
        __import__("hashlib").sha256(
            (payload.topic or payload.title or "").casefold().strip().encode("utf-8")
        ).hexdigest()[:12],
    )

    try:
        # ── -1. İçerik tekrar kontrolü (Section 2) ─────────────────
        if payload.content_series and content_type not in ("gorsel_post", "infographic"):
            is_dup, similar_title, sim_score = check_content_duplicate(
                title=payload.title,
                topic=payload.topic or payload.title,
                content_series=payload.content_series,
            )
            if is_dup:
                logger.warning(
                    f"[video] {job_id[:8]} tekrar içerik: '{similar_title}' "
                    f"(benzerlik={sim_score:.3f}) — devam ediliyor (override)"
                )
                sb.table("video_jobs").update({
                    "error_message": (
                        f"Uyarı: Benzer içerik daha önce üretildi → '{similar_title}' "
                        f"(benzerlik: {sim_score:.0%}). Yine de üretildi."
                    )
                }).eq("id", job_id).execute()

        # ── 0. İnfografik / Görsel post (TTS yok, Remotion olmadan doğrudan hazır) ──
        if content_type == "gorsel_post":
            _set_status(job_id, "scripting")
            topic = payload.topic or payload.title or "Genel Muhasebe"
            template = payload.infographic_template or "card_grid"

            # Premium seçenekler koyu Remotion şablonu değil, doğrudan altı
            # adet 4:5 raster poster üretir. Böylece panel önizlemesi ile
            # Instagram'a giden dosya birebir aynıdır.
            from app.modules.content.illustrated_carousel import (
                CAROUSEL_MODES,
                generate_carousel_pngs,
            )
            if template in CAROUSEL_MODES:
                plan, still_urls = generate_carousel_pngs(
                    job_id, topic, template,
                    required_grounding=payload.grounding_mode == "required",
                )
                storyboard = {
                    "video_type": "gorsel_post",
                    "title": topic,
                    "format": "4:5",
                    "language": "tr",
                    "render_mode": "raster_carousel",
                    "generation_debug": plan.get("generation_debug", {}),
                    "scenes": [
                        {"id": index, "component": "RasterCarouselCard", **card}
                        for index, card in enumerate(plan["cards"], 1)
                    ],
                }
                existing = sb.table("video_jobs").select("publish_package").eq("id", job_id).execute()
                prior_package = (existing.data or [{}])[0].get("publish_package") or {}
                sb.table("video_jobs").update({
                    "storyboard": storyboard,
                    "publish_package": {
                        **prior_package,
                        "card_stills": still_urls,
                        "card_stills_background": "ivory_ink",
                        "carousel_mode": template,
                    },
                    "updated_at": "now()",
                }).eq("id", job_id).execute()
                if len(still_urls) != 6:
                    raise RuntimeError("Premium carousel PNG seti eksik; altı kart tamamlanmadı.")
                _set_status(job_id, "ready_for_review")
                logger.info("[video] %s premium carousel hazır — 6 PNG", job_id[:8])
                return

            storyboard = payload.pre_storyboard or {}
            if not storyboard:
                from app.modules.content.infographic_generator import generate_infographic_storyboard
                # card_grid artık onaylı AccountCardScene anatomisini üretir.
                # Görsel post, storyboard JSON ile "hazır" sayılmaz; aşağıda
                # gerçek PNG still'leri oluşmadan ready_for_review verilmez.
                storyboard = generate_infographic_storyboard(
                    topic, template=template, card_count=3,
                    required_grounding=payload.grounding_mode == "required",
                )
                logger.info(
                    "[video] %s infografik storyboard üretildi topic_hash=%s",
                    job_id[:8],
                    __import__("hashlib").sha256(topic.casefold().encode("utf-8")).hexdigest()[:12],
                )
            from app.modules.content.infographic_generator import validate_account_card_storyboard
            is_account_card_post = bool(storyboard.get("scenes")) and all(
                scene.get("component") == "AccountCardScene"
                for scene in storyboard.get("scenes", [])
            )
            if is_account_card_post:
                validate_account_card_storyboard(storyboard, expected_count=3)
            sb.table("video_jobs").update({"storyboard": storyboard, "updated_at": "now()"}).eq("id", job_id).execute()
            still_urls = _generate_card_stills(job_id, storyboard, background="canvas") or []
            if len(still_urls) != len(storyboard["scenes"]):
                raise RuntimeError(
                    "Görsel post PNG seti eksik; tüm carousel kartları üretilmeden yayınlanamaz."
                )
            _set_status(job_id, "ready_for_review")
            logger.info(
                f"[video] {job_id[:8]} görsel post hazır — "
                f"{len(still_urls)} hesap kartı PNG üretildi"
            )
            return

        # ── 1. Senaryo ──────────────────────────────────────────
        _set_status(job_id, "scripting")
        logger.info(f"[video] {job_id} senaryo oluşturuluyor content_type={content_type}")

        if payload.pre_storyboard:
            # Resume — regenerate_job kısmi ilerleme modu: storyboard zaten
            # var (bazı sahnelerin tts_url'i de dolu olabilir), baştan
            # üretilmez. TTS döngüsü tts_url dolu sahneleri zaten atlıyor
            # (bkz. o döngüdeki not) — burada yalnızca senaryo üretimi atlanır.
            storyboard = payload.pre_storyboard
            logger.info(
                f"[video] {job_id[:8]} pre_storyboard ile devam (resume) — senaryo üretimi atlandı"
            )
        elif content_type == "soru_cozum":
            auto_questions = _questions_are_blank(payload.questions)
            if auto_questions:
                from app.modules.sgs.storyboard import generate_topic_quiz_questions
                requested = payload.requested_duration_seconds or (payload.target_duration_minutes or 8) * 60
                # Intro/outro ~22s, her tam tahta çözümü ölçümlerde ~65s.
                auto_count = max(3, min(10, round((requested - 22) / 65)))
                generated = generate_topic_quiz_questions(
                    topic=payload.topic or payload.title,
                    subject=payload.lesson_name or "SGS",
                    count=auto_count,
                )
                payload.questions = [
                    QuizQuestion(
                        text=q["text"],
                        options=[QuizOption(**option) for option in q["options"]],
                        correct_label=q["correct_label"],
                        explanation=q.get("explanation"),
                    )
                    for q in generated
                ]
                logger.info("[video] %s konu tabanlı %d soru otomatik üretildi", job_id[:8], len(generated))

            # Soru çözüm süresi serbest metin değil soru sayısıyla belirlenir.
            # Manuel 4 soruya 12 dakika zorlamak veya 6 soruluk videoyu 12 dakika
            # diye doğrulamak pipeline'ı kaçınılmaz olarak düşürüyordu.
            nominal_quiz_seconds = 22 + len(payload.questions or []) * 65
            payload.requested_duration_seconds = nominal_quiz_seconds
            payload.target_duration_minutes = max(1, round(nominal_quiz_seconds / 60))
            sb.table("video_jobs").update({
                "payload_json": payload.model_dump(mode="json"),
                "target_duration_minutes": payload.target_duration_minutes,
            }).eq("id", job_id).execute()
            logger.info(
                "[video] %s soru çözüm nominal süre=%ds soru=%d otomatik=%s",
                job_id[:8], nominal_quiz_seconds, len(payload.questions or []), auto_questions,
            )
            if payload.format == "9:16":
                # Dikey kısa quiz — SplitQuizVerticalScene kalır
                storyboard = _build_quiz_storyboard(
                    title=payload.title,
                    lesson_name=payload.lesson_name or "",
                    topic=payload.topic or "",
                    questions=payload.questions,
                    format=payload.format,
                    brand=brand,
                    description=payload.description or "",
                )
            else:
                # Yatay 16:9 quiz — öğretmen tahtası (ChalkboardSolutionScene)
                from app.modules.sgs.storyboard import generate_sgs_question_storyboard
                questions_dict = [
                    {
                        "question_text": q.text,
                        "options": [{"label": o.label, "text": o.text} for o in q.options],
                        "correct_option": q.correct_label,
                        "explanation": q.explanation or "",
                    }
                    for q in payload.questions
                ]
                raw = generate_sgs_question_storyboard(
                    title=payload.title,
                    topic=payload.topic or payload.title,
                    subject=payload.lesson_name or "SGS",
                    questions=questions_dict,
                )
                scenes = raw.get("scenes", [])
                for i, s in enumerate(scenes, 1):
                    s["id"] = i
                storyboard = {
                    "video_type": "quiz",
                    "title": payload.title,
                    "lesson_name": payload.lesson_name,
                    "topic": payload.topic,
                    "format": payload.format,
                    "language": "tr",
                    "brand": brand,
                    "scenes": scenes,
                }
                chalk_count = sum(1 for s in scenes if s.get("component") == "ChalkboardSolutionScene")
                if chalk_count < len(payload.questions):
                    logger.warning(
                        f"[video] {job_id[:8]} kalite: {chalk_count}/{len(payload.questions)} "
                        "ChalkboardSolutionScene üretildi — storyboard eksik olabilir"
                    )
        elif content_type == "motivasyon":
            storyboard = None
            from app.modules.content.motivation_generator import generate_motivation_storyboard
            if storyboard is None:
                selected_title, topic_text = _resolve_motivation_topic(payload.topic)
            if storyboard is None and not (payload.topic or "").strip():
                # B.6.3 — kullanıcı konu girmedi: bankadan, son 60 günde
                # kullanılmayan bir konu seçilir. payload.topic'e YALIN başlık
                # yazılır (regen turlarında aynı konu tekrar kullanılsın VE
                # content_history dedup eşleşmesi banka title'ıyla birebir
                # tutsun diye) — zenginleştirilmiş bağlam yalnızca bu ilk
                # üretim çağrısına, ayrı bir değişkenle geçirilir.
                payload.topic = selected_title
                logger.info(
                    "[sgs-content] %s konu girilmedi, bankadan seçildi: %s",
                    job_id[:8], selected_title,
                )
            # requested_duration_seconds Pydantic validator ile int garantili
            from app.core.content_constants import TYPE_DURATIONS
            _mot_dur = TYPE_DURATIONS["motivasyon"]
            raw_dur = payload.requested_duration_seconds
            if raw_dur is None and payload.target_duration_minutes:
                raw_dur = payload.target_duration_minutes * 60
            duration_sec: int = (
                raw_dur if (raw_dur and _mot_dur["min"] <= raw_dur <= _mot_dur["max"])
                else _mot_dur["default"]
            )
            if storyboard is None:
                result = generate_motivation_storyboard(
                    topic=topic_text,
                    duration=duration_sec,
                    platform="reels",
                    job_id=job_id,
                    style="smiling" if payload.motivation_mode in ("smiling", "viral_title") else "enhanced",
                )
                scenes = []
                for i, scene in enumerate(result.get("scenes", []), 1):
                    s = dict(scene)
                    s["id"] = i
                    if not s.get("component"):
                        s["component"] = "MotivationScene"
                    if not s.get("voice_text"):
                        s["voice_text"] = s.get("spoken_text") or s.get("narration") or ""
                    scenes.append(s)
                scenes = _attach_visual_assets(scenes, job_id, payload.content_track)
                storyboard = {
                    "video_type": payload.type,
                    "title": result.get("title", payload.title),
                    "format": payload.format,
                    "language": "tr",
                    "brand": brand,
                    "scenes": scenes,
                }

        elif content_type == "reels_short":
            # EducationalReel120 — GPT storyboard + EducationalReelScene bileşeni
            if payload.reel_mode == "single_question":
                from app.modules.content.reel_enhancements import build_single_question_reel
                from app.modules.sgs.storyboard import generate_topic_quiz_questions
                if _questions_are_blank(payload.questions):
                    generated = generate_topic_quiz_questions(
                        payload.topic or payload.title, payload.lesson_name or "SGS", count=1,
                    )
                    payload.questions = [QuizQuestion(**generated[0])]
                _validate_manual_questions(payload.questions)
                storyboard = build_single_question_reel(
                    title=payload.title, topic=payload.topic or payload.title,
                    subject=payload.lesson_name or "SGS",
                    question=payload.questions[0].model_dump(), brand=brand,
                )
                _reel_budget_sec = float(payload.requested_duration_seconds or 60)
            else:
                from app.modules.sgs.educational_reel_storyboard import generate_educational_reel_storyboard
                _reel_budget_sec = float(payload.requested_duration_seconds or 120)
                _, _, _reel_sc = _syllable_budget_params(_reel_budget_sec, content_type)
                storyboard = generate_educational_reel_storyboard(
                    title=payload.title,
                    topic=payload.topic or payload.title,
                    subject=payload.lesson_name or "SGS",
                    content_series=payload.content_series,
                    description=payload.description or "",
                    brand=brand,
                    budget_seconds=_reel_budget_sec,
                    scene_count=_reel_sc,
                )
                storyboard["format"] = payload.format or "9:16"
                for i, s in enumerate(storyboard.get("scenes", []), 1):
                    s["id"] = i

                # ── Hece bütçesi kontrolü — TTS'den önce, 1 yeniden deneme ──────
                _syl_ok, _syl_detail = _check_syllable_budget(storyboard, _reel_budget_sec, content_type)
                if not _syl_ok:
                    logger.warning(
                        "[video] %s hece bütçesi aşıldı — 1 yeniden deneme: %s",
                        job_id[:8], _syl_detail,
                    )
                    storyboard = generate_educational_reel_storyboard(
                        title=payload.title,
                        topic=payload.topic or payload.title,
                        subject=payload.lesson_name or "SGS",
                        content_series=payload.content_series,
                        description=payload.description or "",
                        brand=brand,
                        budget_seconds=_reel_budget_sec,
                        syllable_feedback=_syl_detail,
                        scene_count=_reel_sc,
                    )
                    storyboard["format"] = payload.format or "9:16"
                    for i, s in enumerate(storyboard.get("scenes", []), 1):
                        s["id"] = i
                    _syl_ok2, _syl_detail2 = _check_syllable_budget(storyboard, _reel_budget_sec, content_type)
                    if not _syl_ok2:
                        logger.warning(
                            "[video] %s 2. deneme sonrası hece aşımı devam ediyor: %s — devam edildi",
                            job_id[:8], _syl_detail2,
                        )

        elif content_type == "konu_anlatimi":
            from app.modules.sgs.lesson_storyboard import generate_lesson_storyboard
            raw = generate_lesson_storyboard(
                title=payload.title,
                topic=payload.topic or payload.title,
                subject=payload.lesson_name or "SGS",
                target_minutes=payload.target_duration_minutes or 20,
                description=payload.description or "",
            )
            scenes = raw.get("scenes", [])
            if len(scenes) < 8:
                raise RuntimeError(
                    f"Konu anlatımı: yalnızca {len(scenes)} sahne üretildi "
                    "(minimum 8 gerekli, ideal 12-15). Storyboard yeniden üretiliyor."
                )
            total_sec = sum(s.get("duration_seconds") or 0 for s in scenes)
            if total_sec < 600:
                logger.warning(
                    f"[video] {job_id[:8]} uyarı: toplam sahne süresi {total_sec:.0f}s < 600s (10dk). "
                    "Storyboard kısa olabilir."
                )
            for i, s in enumerate(scenes, 1):
                s["id"] = i
            storyboard = {
                "video_type": "konu_anlatimi",
                "title": payload.title,
                "lesson_name": payload.lesson_name,
                "topic": payload.topic,
                "format": payload.format,
                "language": "tr",
                "brand": brand,
                "scenes": scenes,
            }

        else:
            # Normalize edilmiş tip tanınmıyor — sessiz fallback yerine açık hata
            logger.error(
                f"[video] {job_id[:8]} bilinmeyen tip normalize_sonrasi={content_type!r} raw={payload.type!r}"
            )
            _set_status(job_id, "failed", {
                "error_code": "unknown_content_type",
                "error_message": f"Desteklenmeyen içerik türü: {payload.type!r}",
            })
            return

        # ── FAZ 2: Routing doğrulaması (hard fail) ───────────────
        from app.pipelines.registry import validate_routing
        try:
            validate_routing(content_type, storyboard.get("scenes", []))
        except PipelineErrorException as rte:
            logger.error(
                f"[video] {job_id[:8]} routing_failed error={rte.error_code} "
                f"detail={rte.admin_detail}"
            )
            _set_status(job_id, "failed", {
                "error_code": rte.error_code,
                "error_message": rte.user_message,
            })
            return

        # ── FAZ 5: Unicode doğrulaması (hard fail) ───────────────
        from app.modules.content.unicode_validator import (
            validate_storyboard_unicode, nfc_normalize_storyboard,
        )
        storyboard = nfc_normalize_storyboard(storyboard)
        unicode_errors = validate_storyboard_unicode(storyboard)
        if unicode_errors:
            logger.error(f"[video] {job_id[:8]} unicode_validation_failed: {unicode_errors[:3]}")
            _set_status(job_id, "failed", {
                "error_code": "unicode_validation_failed",
                "error_message": "Metinde bozuk karakter tespit edildi: " + unicode_errors[0],
            })
            return

        # ── FAZ 3: Asset doğrulaması (hard fail) ─────────────────
        from app.modules.content.asset_validator import validate_brand_assets
        asset_errors = validate_brand_assets(brand.get("logo_url"), job_id)
        if asset_errors:
            fatal = [e for e in asset_errors if e["error_code"] == "font_asset_missing"]
            if fatal:
                err = fatal[0]
                _set_status(job_id, "failed", {
                    "error_code": err["error_code"],
                    "error_message": err["detail"],
                })
                return
            # Logo hatası: sadece logla, Supabase URL fallback kullanılacak
            for ae in asset_errors:
                logger.warning(f"[asset] {job_id[:8]} {ae['error_code']}: {ae['detail']}")

        # ── Storyboard kalite kontrolü ────────────────────────────
        quality_warnings = check_storyboard_quality(storyboard, content_type)
        if quality_warnings:
            logger.warning(
                f"[video] {job_id[:8]} storyboard kalite uyarıları: {quality_warnings}"
            )
            sb.table("video_jobs").update({
                "error_message": "Kalite uyarısı: " + " | ".join(quality_warnings)
            }).eq("id", job_id).execute()

        # ── Pazarlama uyumu (danışan hattı) — hard fail ───────────
        job_row = sb.table("video_jobs").select("content_track").eq("id", job_id).execute()
        job_track = (job_row.data or [{}])[0].get("content_track")
        marketing_errors = check_marketing_compliance(storyboard, job_track)
        if marketing_errors:
            logger.error(f"[video] {job_id[:8]} marketing_compliance_failed: {marketing_errors[:2]}")
            _set_status(job_id, "failed", {
                "error_code": "marketing_compliance_failed",
                "error_message": (
                    "Danışan hattı içeriğinde yasak pazarlama ifadesi tespit edildi. "
                    "TÜRMOB meslek kuralları: bilgilendirici ton zorunlu."
                ),
                "admin_detail": {"violations": marketing_errors},
            })
            return

        # ── İçerik parmak izi kaydet ──────────────────────────────
        save_content_fingerprint(
            job_id=job_id,
            title=payload.title,
            topic=payload.topic or payload.title,
            content_series=payload.content_series,
        )

        # ── 2. TTS + süre kapalı döngüsü (maks 2 yeniden üretim) ───────────
        # Her turda: storyboard → sahne kayıtları → TTS → süre doğrulaması.
        # Süre tolerans dışındaysa storyboard düzeltme ipucuyla yeniden üretilir.
        # _seed_* doluysa bu çağrı render-sonrası kapalı döngüden (render_callback)
        # tetiklenmiştir — gerçek ölçülen süreyle hesaplanmış düzeltme burada devralınır.
        _dur_correction_hint: str | None = _seed_hint
        _dur_corrected_sec: float = (
            _seed_corrected_sec if _seed_corrected_sec is not None
            else float(payload.requested_duration_seconds or 0)
        )
        # Tolerans tek kaynaktan gelir: payload.duration_tolerance_seconds
        # (video_jobs.duration_tolerance_seconds kolonu, çağıranın gönderdiği değer).
        # Yüzde tabanlı ayrı bir formül YOK — panel ve kod aynı sayıyı görmeli.
        # Hem bu döngüde hem Remotion'a gönderilen storyboard'da (aşağıda) kullanılır.
        _dur_tolerance_sec: float | None = None
        if payload.requested_duration_seconds:
            _dur_tolerance_sec = float(_effective_duration_tolerance(
                content_type,
                payload.requested_duration_seconds,
                payload.duration_tolerance_seconds,
            ))

        for _dur_turn in range(_seed_turn, 3):  # tur 0 = orijinal, tur 1-2 = yeniden üretim
            if _dur_turn > 0:
                logger.info(
                    "[video] %s duration döngüsü tur=%d yeniden üretim başlıyor: %s",
                    job_id[:8], _dur_turn, _dur_correction_hint,
                )
                _new_sb, _budget_exceeded = _regen_storyboard_for_duration(
                    content_type, payload, brand,
                    _dur_corrected_sec, _dur_correction_hint or "",
                    turn=_dur_turn, job_id=job_id,
                )
                if _budget_exceeded is not None:
                    _deviation_pct = float(_budget_exceeded["deviation_pct"])
                    _direction = "aşıldı" if _deviation_pct > 0 else "yetersiz kaldı"
                    _difference = "fazla" if _deviation_pct > 0 else "eksik"
                    logger.error(
                        "[syllable-budget] %s job durduruldu — 2 denemede de bütçe %s: %s",
                        job_id[:8], _direction, _budget_exceeded,
                    )
                    _set_status(job_id, "failed", {
                        "error_code": "duration_validation_failed",
                        "error_message": (
                            f"Storyboard yeniden üretiminde hece bütçesi 2 denemede de {_direction} "
                            f"(hedef {_budget_exceeded['target_syllables']} hece, "
                            f"üretilen {_budget_exceeded['actual_syllables']} hece, "
                            f"%{abs(_deviation_pct):.0f} {_difference}). "
                            "TTS'e gönderilmedi."
                        ),
                        "admin_detail": {"budget_exceeded": _budget_exceeded},
                        "quality_report": {"budget_exceeded": _budget_exceeded},
                    })
                    return
                if _new_sb is None:
                    _set_status(job_id, "failed", {
                        "error_code": "duration_validation_failed",
                        "error_message": (
                            f"Süre toleransı 2 turda geçilemedi ve bu içerik tipi "
                            f"({content_type}) için otomatik yeniden üretim desteklenmiyor."
                        ),
                    })
                    return
                storyboard = _new_sb
                sb.table("video_scenes").delete().eq("job_id", job_id).execute()
                total_tts_chars = 0

            sb.table("video_jobs").update({"storyboard": storyboard, "updated_at": "now()"}).eq("id", job_id).execute()

            scene_records = [
                {
                    "job_id": job_id,
                    "scene_index": s["id"] - 1,
                    "component": s["component"],
                    "duration_seconds": s.get("duration_seconds", 10),
                    "data": s,
                    "voice_text": s.get("voice_text"),
                    "status": "pending",
                }
                for s in storyboard["scenes"]
            ]
            # Resume (pre_storyboard) yolunda sahneler zaten kayıtlı olabilir —
            # kör insert ya benzersizlik kısıtına takılır ya da yinelenen satır
            # üretir (aşağıdaki scene_index sıralı işleme mantığını bozar).
            # Yalnızca henüz kaydedilmemiş sahneleri ekle. _dur_turn>0 yolunda
            # zaten yukarıda delete edildiği için burası no-op kalır.
            _existing_indices = {
                r["scene_index"] for r in
                (sb.table("video_scenes").select("scene_index").eq("job_id", job_id).execute().data or [])
            }
            _new_records = [r for r in scene_records if r["scene_index"] not in _existing_indices]
            if _new_records:
                sb.table("video_scenes").insert(_new_records).execute()
            if _existing_indices:
                logger.info(
                    "[video] %s resume: %d sahne zaten kayıtlı, %d yeni eklendi",
                    job_id[:8], len(_existing_indices), len(_new_records),
                )

            _set_status(job_id, "tts_generating")
            logger.info(
                "[video] %s TTS başlıyor tur=%d (%d sahne)",
                job_id, _dur_turn, len(storyboard["scenes"]),
            )

            scenes_in_db = (
                sb.table("video_scenes")
                .select("*").eq("job_id", job_id).order("scene_index")
                .execute().data or []
            )

            _tts_hard_fail = False
            for scene_row in scenes_in_db:
                voice_text = (scene_row.get("voice_text") or "").strip()
                if not voice_text:
                    continue
                if scene_row.get("tts_url"):
                    # Resume — bu sahne önceki (kesintiye uğramış) turda zaten
                    # üretilmişti. Yeniden üretme — hem parasal maliyet hem de
                    # OpenAI'a gereksiz çağrı.
                    logger.info(
                        "[tts] sahne=%s/%s zaten hazır (resume) — atlandı",
                        scene_row["scene_index"] + 1, len(scenes_in_db),
                    )
                    continue
                logger.info(
                    "[tts] sahne=%s/%s başlıyor",
                    scene_row["scene_index"] + 1, len(scenes_in_db),
                )
                _tts_scene_t0 = time.monotonic()
                try:
                    audio_bytes, char_count = _tts_bytes(voice_text)
                    total_tts_chars += char_count
                    logger.info(
                        "[tts] sahne=%s tamamlandı (%.1fs)",
                        scene_row["scene_index"] + 1, time.monotonic() - _tts_scene_t0,
                    )

                    # ses seviyesi kontrolü — sessiz TTS yeniden üretilir
                    vol_ok, mean_vol = check_audio_volume(audio_bytes)
                    if not vol_ok:
                        logger.warning(
                            "[video] %s sahne %s sessiz TTS (%.1fdB) — yeniden üretiliyor",
                            job_id, scene_row["scene_index"], mean_vol,
                        )
                        audio_bytes, char_count2 = _tts_bytes(voice_text)
                        total_tts_chars += char_count2
                        vol_ok2, mean_vol2 = check_audio_volume(audio_bytes)
                        if not vol_ok2:
                            logger.error(
                                "[video] %s sahne %s yeniden deneme de sessiz (%.1fdB) — durduruluyor",
                                job_id, scene_row["scene_index"], mean_vol2,
                            )
                            _set_status(job_id, "failed", {
                                "error_code": "tts_generation_failed",
                                "error_message": (
                                    f"Sahne {scene_row['scene_index'] + 1} için ses üretilemedi "
                                    f"(2 denemede de sessiz, {mean_vol2:.0f} dB). "
                                    "OpenAI TTS çıktısını kontrol edin."
                                ),
                                "cost_tts_chars": total_tts_chars,
                            })
                            _tts_hard_fail = True
                            break

                    # ── Ses normalizasyonu (M4) — hedef -16 LUFS ────────────
                    # Sessizlik kontrolünden SONRA (ham TTS'in gerçekten
                    # sessiz olup olmadığını maskelemeyelim), yüklemeden ÖNCE.
                    # Başarısızsa normalize_loudness ham ses döner (loglanır);
                    # kalıcı sapmayı postcheck'teki LUFS kapısı yakalar.
                    audio_bytes = normalize_loudness(audio_bytes)

                    filename = f"{job_id}_{scene_row['scene_index']}.mp3"
                    tts_url = _upload_tts(audio_bytes, filename)
                    audio_duration, ffprobe_err = _ffprobe_duration(audio_bytes)

                    if audio_duration is not None:
                        duration_source = "ffprobe"
                        duration = audio_duration
                        scene_update: dict = {
                            "tts_url": tts_url,
                            "audio_duration_seconds": audio_duration,
                            "duration_seconds": duration,
                            "duration_source": duration_source,
                            "status": "tts_done",
                        }
                        logger.info(
                            "[video] %s sahne %s ffprobe=%.2fs duration_source=ffprobe",
                            job_id, scene_row["scene_index"], audio_duration,
                        )

                        # ── Altyazı (M3) — yalnızca 9:16 (CaptionOverlay diğer
                        # formatlarda kapalı; gereksiz Whisper maliyeti önlenir) ──
                        captions: list[dict] = []
                        if storyboard.get("format") == "9:16":
                            from app.modules.content.caption_generator import (
                                generate_captions, transcribe_word_timestamps,
                            )
                            word_ts = transcribe_word_timestamps(
                                audio_bytes, scene_index=scene_row["scene_index"],
                            )
                            captions = generate_captions(
                                voice_text=voice_text,
                                total_seconds=audio_duration,
                                start_offset=0.0,   # sahne-göreli — Remotion kompozisyon offset'ini kendi ekliyor
                                word_timestamps=word_ts,
                            )
                            if not captions:
                                logger.error(
                                    "[caption] %s sahne %s altyazı üretilemedi (word_ts=%s)",
                                    job_id[:8], scene_row["scene_index"], bool(word_ts),
                                )
                            scene_update["captions"] = captions
                    else:
                        # "estimated" yolu yok — hard fail
                        scene_update = {
                            "tts_url": tts_url,
                            "duration_source": "missing",
                            "measurement_error": ffprobe_err or "ffprobe başarısız",
                            "status": "tts_failed",
                            "error_code": "failed_audio_validation",
                        }
                        sb.table("video_scenes").update(scene_update).eq("id", scene_row["id"]).execute()
                        logger.error(
                            "[video] %s sahne %s ffprobe başarısız — failed_audio_validation: %s",
                            job_id, scene_row["scene_index"], ffprobe_err,
                        )
                        from app.errors.registry import PipelineErrorException
                        raise PipelineErrorException(
                            error_code="failed_audio_validation",
                            user_message=(
                                f"Sahne {scene_row['scene_index'] + 1} ses süresi ölçülemedi "
                                f"(ffprobe başarısız). Render başlatılmadı."
                            ),
                            admin_detail={
                                "scene_index": scene_row["scene_index"],
                                "ffprobe_error": ffprobe_err,
                                "duration_source": "missing",
                            },
                        )

                    try:
                        sb.table("video_scenes").update(scene_update).eq("id", scene_row["id"]).execute()
                    except Exception as db_exc:
                        # M3 savunması: video_scenes.captions kolonunun canlı DB'de
                        # var olduğu migration'dan (014_p0_schema_fixes.sql) doğrulanamadı
                        # — o migration'ın canlıya hiç uygulanmadığı zaten biliniyor
                        # (bkz. render_cost_usd postmortem). Kolon yoksa TTS'in kendisi
                        # başarılıyken bu yüzden job'un tamamı düşmesin — captions'sız
                        # tekrar dene, açıkça logla (sessiz değil).
                        if "captions" in scene_update:
                            logger.error(
                                "[caption] %s sahne %s video_scenes güncellemesi captions "
                                "alanıyla başarısız (kolon eksik olabilir) — captions'sız "
                                "yeniden deneniyor: %s",
                                job_id[:8], scene_row["scene_index"], db_exc,
                            )
                            retry_update = {k: v for k, v in scene_update.items() if k != "captions"}
                            sb.table("video_scenes").update(retry_update).eq("id", scene_row["id"]).execute()
                        else:
                            raise

                    for s in storyboard["scenes"]:
                        if s["id"] - 1 == scene_row["scene_index"]:
                            s["tts_url"] = tts_url
                            s["duration_seconds"] = duration
                            s["duration_source"] = duration_source
                            if "captions" in scene_update:
                                s["captions"] = scene_update["captions"]
                            break

                    logger.info(
                        "[video] %s sahne %s TTS ok (%.1fs duration_source=%s)",
                        job_id, scene_row["scene_index"], duration, duration_source,
                    )

                except Exception as e:
                    from app.errors.registry import PipelineErrorException
                    if isinstance(e, PipelineErrorException) and e.error_code == "openai_insufficient_quota":
                        logger.error("[video] %s kota hatası — pipeline durduruluyor", job_id)
                        _set_status(job_id, "failed", {
                            "error_code": "openai_insufficient_quota",
                            "error_message": e.user_message,
                            "cost_tts_chars": total_tts_chars,
                        })
                        _tts_hard_fail = True
                        break
                    if isinstance(e, PipelineErrorException) and e.error_code == "failed_audio_validation":
                        _set_status(job_id, "failed", {
                            "error_code": "failed_audio_validation",
                            "error_message": e.user_message,
                            "admin_detail": e.admin_detail,
                            "cost_tts_chars": total_tts_chars,
                        })
                        _tts_hard_fail = True
                        break
                    import json as _json
                    detail = {
                        "exc_type": type(e).__name__,
                        "status_code": getattr(e, "status_code", None),
                        "message": str(e),
                        "scene_index": scene_row["scene_index"],
                        "traceback": _traceback.format_exc(),
                    }
                    _log_entry = {"event": "tts_scene_failed", "job_id": job_id, **detail}
                    logger.error(
                        "TTS_HATA %s",
                        _json.dumps(_log_entry, ensure_ascii=False, default=str),
                        exc_info=False,
                    )
                    try:
                        sb.table("video_scenes").update({
                            "status": "tts_failed",
                            "error_code": "tts_generation_failed",
                            "error_detail": detail,
                        }).eq("id", scene_row["id"]).execute()
                    except Exception as _db_err:
                        logger.error(
                            "[video] %s sahne %s video_scenes error_detail yazılamadı: %s",
                            job_id, scene_row["scene_index"], _db_err,
                        )
                    _set_status(job_id, "failed", {
                        "error_code": "tts_generation_failed",
                        "error_message": (
                            f"Sahne {scene_row['scene_index'] + 1} için seslendirme üretilemedi: "
                            f"{str(e)[:200]}"
                        ),
                        "cost_tts_chars": total_tts_chars,
                    })
                    _tts_hard_fail = True
                    break

            if _tts_hard_fail:
                return  # TTS hard fail — durum zaten ayarlandı, yeniden deneme yok

            # Cost tracking
            tts_cost_usd = round((total_tts_chars / 1_000_000) * 15.00, 6)
            sb.table("video_jobs").update({
                "storyboard": storyboard,
                "cost_tts_chars": total_tts_chars,
                "cost_tts_usd": tts_cost_usd,
            }).eq("id", job_id).execute()

            # ── Süre doğrulaması (döngü kontrolü) ────────────────────────────
            if payload.requested_duration_seconds:
                tts_total_sec = sum(
                    s.get("duration_seconds") or 0 for s in storyboard.get("scenes", [])
                )
                render_total_sec = _expected_render_duration(
                    tts_total_sec, len(storyboard.get("scenes", [])), content_type,
                )
                req = payload.requested_duration_seconds
                post_tolerance = _dur_tolerance_sec
                lo = req - post_tolerance
                hi = req + post_tolerance
                if render_total_sec > 0 and not (lo <= render_total_sec <= hi):
                    deviation = render_total_sec - req
                    pct = abs(deviation / req) * 100
                    ratio = req / render_total_sec if render_total_sec > 0 else 1.0
                    # Sönümlü düzeltme: tam orantılı (ratio) yerine %40'ı uygulanır —
                    # aksi halde sistem hedefin üstünden altına salınıyordu (105s→38.6s
                    # ölçüldü, katsayı %60 iken). Taban "mevcut" = bu turu üretmek için
                    # kullanılan bütçe (_dur_corrected_sec), sabit req değil — iteratif
                    # olarak yakınsar. 2026-08-07: %60 hâlâ fazla agresifti (34.9s
                    # ölçülünce bütçe 85.9'a fırlıyordu, %146 artış) — %40'a düşürüldü.
                    _damped_corrected = _dur_corrected_sec * (1 + (ratio - 1) * 0.4)
                    _damped_corrected = max(
                        min(_damped_corrected, float(req) * 1.5), float(req) * 0.5
                    )
                    actual_syllables = sum(
                        _syllable_count(s.get("voice_text") or "")
                        for s in storyboard.get("scenes", [])
                    )
                    gercek_sps = actual_syllables / tts_total_sec if tts_total_sec > 0 else 0.0
                    logger.warning(
                        "[duration-loop] job=%s tur=%d ölçülen=%.1fs hedef=%ds ratio=%.3f "
                        "sönümlü_hedef=%.1fs gerçek_sps=%.2f",
                        job_id[:8], _dur_turn, render_total_sec, req, ratio,
                        _damped_corrected, gercek_sps,
                    )
                    if _dur_turn < 2:
                        direction = "kısalt" if deviation > 0 else "uzat"
                        # Sahne başına hece hedefi budget_params'tan (_damped_corrected
                        # için) türetiliyor — önceden "20-25"/"28-35" olarak ayrıca
                        # hardcode edilmişti, üretim anındaki gerçek hedeften (~24-33
                        # hece, bütçeye göre) farklı bir sayı söylüyordu. Yalnızca
                        # NATURAL_SCENE_SECONDS'ta ölçülmüş türler için (konu_anlatimi
                        # gibi ölçülmemiş bir türde tahmini sayı UYDURULMAZ).
                        if content_type in NATURAL_SCENE_SECONDS:
                            _, _hint_syl_per_scene, _ = _syllable_budget_params(_damped_corrected, content_type)
                            _hint_suffix = f" Sahne başına ~{_hint_syl_per_scene} hece kullan."
                        else:
                            _hint_suffix = ""
                        _dur_correction_hint = (
                            f"ÖNEMLİ DÜZELTME: Önceki storyboard beklenen render süresi {render_total_sec:.1f}s, "
                            f"hedef {req:.0f}s. voice_text içeriklerini %{pct:.0f} oranında {direction}."
                            f"{_hint_suffix}"
                        )
                        _dur_corrected_sec = _damped_corrected
                        continue  # storyboard yeniden üret
                    else:
                        _set_status(job_id, "failed", {
                            "error_code": "duration_validation_failed",
                            "error_message": (
                                f"{req:.0f} saniye istendi ancak 2 turdan sonra "
                                f"hâlâ {render_total_sec:.1f}s render süresi üretiyor "
                                f"(izin verilen aralık {lo:.0f}–{hi:.0f}s)."
                            ),
                        })
                        return

            break  # tolerans içinde veya süre kısıtı yok — döngüden çık

        # Remotion tarafındaki hard-fail kapısı (_toleranceCheck, server/index.ts)
        # bu iki alanı storyboard üzerinden okur — Python'daki tek kaynaktan besleniyor.
        # Alanlar yoksa (requested_duration_seconds boş) Remotion kapısı no-op kalır,
        # tıpkı bu döngünün de atlanması gibi (bilinçli, süre kısıtı olmayan içerikler için).
        if payload.requested_duration_seconds:
            storyboard["requested_duration_seconds"] = payload.requested_duration_seconds
            storyboard["duration_tolerance_seconds"] = _dur_tolerance_sec

        # Görseller yalnızca süre/TTS kapıları geçildikten sonra üretilir. Böylece
        # duration retry pahalı Image API çağrılarını tekrarlamaz.
        if content_type == "reels_short" and payload.reel_mode == "animated_illustration":
            from app.modules.content.reel_enhancements import add_animated_illustrations
            storyboard = add_animated_illustrations(
                storyboard, job_id=job_id, topic=payload.topic or payload.title,
            )
            sb.table("video_jobs").update({
                "storyboard": storyboard, "updated_at": "now()",
            }).eq("id", job_id).execute()

        # ── 3. Pre-render ses kapısı (v2 §6.2) ────────────────
        audio_errors = check_audio_urls(storyboard)
        if audio_errors:
            logger.error(
                f"[video] {job_id[:8]} pre_render_audio_gate failed: {audio_errors[:3]} "
                f"render_started=false"
            )
            _set_status(job_id, "failed", {
                "error_code": "silent_audio",
                "error_message": "Render başlatılmadı — ses dosyası eksik veya erişilemiyor: "
                    + audio_errors[0],
            })
            return

        # ── 3b. duration_source kapısı — yalnızca ffprobe ölçümlü sahneler ──
        unmeasured = [
            i for i, s in enumerate(storyboard.get("scenes", []))
            if s.get("duration_source") != "ffprobe"
        ]
        if unmeasured:
            logger.error(
                f"[video] {job_id[:8]} duration_source_gate: "
                f"{len(unmeasured)} sahne ffprobe ile ölçülmemiş, render bloklandı: {unmeasured}"
            )
            _set_status(job_id, "failed", {
                "error_code": "failed_audio_validation",
                "error_message": (
                    f"{len(unmeasured)} sahnenin ses süresi ffprobe ile ölçülemedi. "
                    "Render başlatılmadı."
                ),
                "admin_detail": {"unmeasured_scene_indexes": unmeasured},
            })
            return

        # ── 3c. Altyazı kapısı (M3) — 9:16 formatlarda caption zorunlu ────
        # CaptionOverlay 9:16'da render'a girer; caption'sız 9:16 render
        # sessizce devam etmiyor — hard fail.
        if storyboard.get("format") == "9:16":
            missing_captions = [
                s.get("id", i)
                for i, s in enumerate(storyboard.get("scenes", []))
                if (s.get("voice_text") or "").strip() and not s.get("captions")
            ]
            if missing_captions:
                logger.error(
                    f"[caption] {job_id[:8]} caption_gate: "
                    f"{len(missing_captions)} sahnede altyazı yok, render bloklandı: {missing_captions}"
                )
                _set_status(job_id, "failed", {
                    "error_code": "caption_validation_failed",
                    "error_message": (
                        f"{len(missing_captions)} sahne için altyazı üretilemedi "
                        "(9:16 formatta zorunlu). Render başlatılmadı."
                    ),
                    "admin_detail": {"missing_caption_scene_ids": missing_captions},
                })
                return

        # ── 4. Remotion render ─────────────────────────────────
        _run_remotion_render(job_id, storyboard)

    except Exception as e:
        logger.exception(f"[video] {job_id} pipeline hatası")
        _set_status(job_id, "failed", {"error_message": str(e)[:500]})


# ── Watchdog ──────────────────────────────────────────────────

def _watchdog_sweep(sb=None) -> None:
    """
    Aktif işleri kontrol et; WATCHDOG_MINUTES+ süre ilerleme yoksa failed yap.
    Lazy (GET /jobs'ta) ve scheduled (lifespan) olarak çağrılabilir.
    """
    from datetime import datetime, timezone, timedelta
    if sb is None:
        sb = get_supabase_client()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_WATCHDOG_MINUTES)).isoformat()
    stuck = sb.table("video_jobs").select("id, status, updated_at").in_(
        "status", ["rendering", "tts_generating", "scripting", "warmup_pinging", "pending"]
    ).lt("updated_at", cutoff).execute()
    for j in (stuck.data or []):
        status = j["status"]
        logger.warning(f"[video] watchdog: {j['id'][:8]} {status} → failed")
        if status == "rendering":
            detail = "Remotion Lambda render callback'i gelmedi — Lambda loglarını (CloudWatch) ve Railway Remotion Bridge loglarını kontrol edin."
        elif status == "tts_generating":
            detail = "OpenAI TTS yanıt vermedi — API zaman aşımı veya ağ kopması."
        elif status == "warmup_pinging":
            detail = "Render servisi warm-up'ta yanıt vermedi — Railway App Sleeping kapalı değil veya servis down."
        elif status == "scripting":
            detail = "Senaryo üretimi zaman aşımı — OpenAI API yanıt vermedi veya semaphore doldu."
        else:
            detail = f"'{status}' aşamasında zaman aşımı — sessiz hata olmuş olabilir."
        sb.table("video_jobs").update({
            "status": "failed",
            "error_message": (
                f"Watchdog: {_WATCHDOG_MINUTES} dk boyunca '{status}' durumunda kaldı. "
                f"{detail}"
            ),
        }).eq("id", j["id"]).execute()


# ── Startup recovery ─────────────────────────────────────────

def recover_pending_jobs():
    """
    Uygulama başlatıldığında çağrılır.
    Railway restart'ında 'pending' kalmış işleri yeniden kuyruğa alır.
    """
    try:
        sb = get_supabase_client()
        # Önce takılı olanları temizle
        _watchdog_sweep(sb)
        # Hâlâ pending kalan işler (yeni oluşturulan) — payload_json ile yeniden başlat
        pending = sb.table("video_jobs").select("*").eq("status", "pending").execute().data or []
        if not pending:
            return
        logger.info(f"[video] startup recovery: {len(pending)} pending iş bulundu")
        import threading
        for job in pending:
            raw = job.get("payload_json") or {}
            if not raw:
                logger.warning(f"[video] {job['id'][:8]} payload_json yok — atlanıyor")
                continue
            questions_raw = None
            if raw.get("questions"):
                questions_raw = [
                    QuizQuestion(
                        text=q["text"],
                        options=[QuizOption(**o) for o in q["options"]],
                        correct_label=q["correct_label"],
                        explanation=q.get("explanation"),
                    )
                    for q in raw["questions"]
                ]
            rebuilt = CreateVideoPayload(
                type=raw.get("type", job["type"]),
                title=raw.get("title", job["title"]),
                lesson_name=raw.get("lesson_name", job.get("lesson_name")),
                topic=raw.get("topic", job.get("topic")),
                description=raw.get("description"),
                format=raw.get("format", job.get("format", "16:9")),
                target_duration_minutes=raw.get("target_duration_minutes", job.get("target_duration_minutes")),
                questions=questions_raw,
                # M8: content_track artık zorunlu (Literal) — bu recovery yolu
                # eski (bu alan zorunlu olmadan önce oluşturulmuş) job'ları da
                # yeniden kurabilmeli; payload_json'da yoksa 'ogrenci' varsayımı
                # burada BİLİNÇLİ bir geriye-dönük-uyumluluk fallback'i, yeni
                # job oluşturmadaki sessiz varsayılanla karıştırılmamalı.
                content_track=raw.get("content_track") or "ogrenci",
            )
            t = threading.Thread(target=_run_pipeline, args=(job["id"], rebuilt), daemon=True)
            t.start()
            logger.info(f"[video] {job['id'][:8]} recovery thread başlatıldı")
    except Exception as e:
        logger.error(f"[video] startup recovery hatası: {e}")


# ── Endpoint'ler ──────────────────────────────────────────────

def _idempotency_key(payload: "CreateVideoPayload") -> str:
    """
    content_type + topic + title + duration → hash.
    Aynı anahtarlı iş warmup_pinging/rendering durumundaysa job_already_running döner.
    """
    import hashlib, json
    data = json.dumps({
        "type": payload.type,
        "title": (payload.title or "").lower().strip(),
        "topic": (payload.topic or "").lower().strip(),
        "duration": payload.requested_duration_seconds,
    }, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


@router.post("/create")
def create_video_job(payload: CreateVideoPayload, background_tasks: BackgroundTasks):
    sb = get_supabase_client()
    job_id = str(uuid.uuid4())

    # ── Idempotency check: aynı iş zaten çalışıyor mu? ───────────
    idem_key = _idempotency_key(payload)
    existing = sb.table("video_jobs").select("id,status").eq(
        "idempotency_key", idem_key
    ).in_("status", ["pending", "scripting", "tts_generating", "rendering", "warmup_pinging"]).execute()
    if existing.data:
        running = existing.data[0]
        logger.warning(f"[video] job_already_running idem_key={idem_key[:12]} existing={running['id'][:8]}")
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "job_already_running",
                "message": "Bu iş zaten kuyrukta.",
                "existing_job_id": running["id"],
            }
        )

    # Soru çözüm: tamamen boş liste topic tabanlı otomatik üretim demektir;
    # kısmen doldurulmuş manuel soru ise sessizce LLM'e taşınmaz.
    from app.domain.content_type import normalize_content_type as _nct
    try:
        _ct = _nct(payload.type)
    except Exception:
        _ct = payload.type
    if _ct == "soru_cozum" or (_ct == "reels_short" and payload.reel_mode == "single_question"):
        try:
            _validate_manual_questions(payload.questions)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"error_code": "invalid_questions", "message": str(exc)},
            ) from exc

    # Motivasyon: görsel kütüphanesi dolmadan (her tema >= MIN_VARIANTS_READY
    # lisanslı varyant) iş kuyruğa alınmaz — aksi halde her job select_asset'te
    # asset_license_missing ile yarı yolda başarısız olur. Kullanıcı kararı:
    # sessiz görselsiz fallback yok, kütüphane hazır olana kadar tür kapalı.
    if _ct == "motivasyon":
        from app.modules.content.visual_library import motivation_library_ready
        _ready, _status = motivation_library_ready()
        if not _ready:
            logger.info(f"[video] motivasyon feature_not_ready — kütüphane durumu: {_status}")
            raise HTTPException(
                status_code=422,
                detail={
                    "error_code": "feature_not_ready",
                    "message": "Motivasyon videoları görsel kütüphanesi hazırlandıktan sonra açılacak.",
                    "library_status": _status,
                },
            )

    try:
        payload_json = payload.model_dump(mode="json")
    except Exception as e:
        logger.error(f"[video] payload serialize hatası: {e}", exc_info=True)
        raise HTTPException(status_code=422, detail=f"Payload hatası: {e}")

    try:
        # M8: content_track artık Pydantic seviyesinde zorunlu (Literal) —
        # buraya ulaştıysa geçerli "ogrenci"/"danisan" değeri garanti.
        r = sb.table("video_jobs").insert({
            "id": job_id,
            "type": payload.type,
            "title": payload.title,
            "lesson_name": payload.lesson_name,
            "topic": payload.topic,
            "format": payload.format,
            "target_duration_minutes": payload.target_duration_minutes,
            "status": "pending",
            "payload_json": payload_json,
            "idempotency_key": idem_key,
            "content_track": payload.content_track,
        }).execute()
    except Exception as e:
        logger.error(f"[video] DB insert hatası: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Veritabanı hatası: {str(e)[:200]}")

    if not r.data:
        logger.error(f"[video] DB insert boş döndü job_id={job_id}")
        raise HTTPException(status_code=500, detail="Video görevi oluşturulamadı — DB boş yanıt")

    job = r.data[0]
    background_tasks.add_task(_run_pipeline, job_id, payload)
    logger.info(f"[video] görev oluşturuldu: {job_id} tip={payload.type} idem={idem_key[:12]}")
    return job


_LIST_FIELDS = (
    "id,type,status,title,format,video_url,error_message,"
    "created_at,updated_at,cost_tts_chars,cost_tts_usd"
)

@router.get("/jobs")
def list_jobs(type: Optional[str] = None):
    sb = get_supabase_client()
    q = sb.table("video_jobs").select(_LIST_FIELDS).order("created_at", desc=True).limit(50)
    if type:
        q = q.eq("type", type)
    return q.execute().data or []


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    sb = get_supabase_client()
    job = _get_job(job_id)
    scenes = (
        sb.table("video_scenes").select("*")
        .eq("job_id", job_id).order("scene_index")
        .execute().data or []
    )
    job["scenes"] = scenes
    return job


class CardStillsRequestBody(BaseModel):
    background: str = "canvas"   # 'canvas' | 'navy' | 'white'


@router.post("/jobs/{job_id}/card-stills")
def regenerate_card_stills(job_id: str, body: CardStillsRequestBody = CardStillsRequestBody()):
    """
    Panelden manuel tetiklenir — mevcut kart still'lerini FARKLI bir sayfa
    zeminiyle yeniden üretir (Instagram'da farklı fon tercih edilebiliyor).
    Senkron: sonucu doğrudan döner (render-callback'teki otomatik/fire-and-forget
    çağrının aksine — kullanıcı burada anında geri bildirim bekliyor).
    """
    if body.background not in CARD_STILL_BACKGROUNDS:
        raise HTTPException(
            422, f"Geçersiz background: '{body.background}'. Geçerli: {sorted(CARD_STILL_BACKGROUNDS)}"
        )
    job = _get_job(job_id)
    storyboard = job.get("storyboard") or {}
    if not storyboard.get("scenes"):
        raise HTTPException(422, "Bu iş için storyboard/sahne bulunamadı.")

    urls = _generate_card_stills(job_id, storyboard, background=body.background)
    if urls is None:
        raise HTTPException(
            502, "Kart still üretimi başarısız oldu (render servisi veya Lambda hatası — logları kontrol edin)."
        )
    return {"ok": True, "background": body.background, "card_stills": urls}


@router.post("/jobs/{job_id}/summary-post")
def regenerate_summary_post(job_id: str):
    job = _get_job(job_id)
    storyboard = job.get("storyboard") or {}
    if len(storyboard.get("scenes") or []) < 4:
        raise HTTPException(422, "Tek görsel için en az 4 sahne gerekli.")
    url = _generate_summary_post(job_id, storyboard)
    if not url:
        raise HTTPException(502, "Tek görsel üretilemedi; render servisi loglarını kontrol edin.")
    return {"ok": True, "summary_post": url}


def _bridge_to_content_automation(job: dict) -> str:
    """Video job onaylanınca generated_contents'a idempotent kuyruk kaydı ekle."""
    job_id = job.get("id", "")
    sentinel = f"video_job:{job_id}"
    sb = get_supabase_client()
    existing = sb.table("generated_contents").select("id").eq("topic", sentinel).limit(1).execute()
    if existing.data:
        return str(existing.data[0]["id"])
    content_type = job.get("type") or "video"
    title = job.get("title") or content_type.replace("_", " ").capitalize()
    row: dict = {
        "topic": sentinel,
        "type": content_type,
        "title": title,
        "status": "approved",
        "generated_by": "ai",
    }
    if job.get("video_url"):
        row["video_url"] = job["video_url"]
    card_stills = (job.get("publish_package") or {}).get("card_stills") or []
    if card_stills:
        # generated_contents şemasında galeri alanı yok; otomasyon kartında
        # önizleme/yayın için ilk PNG ana image_url olur. Tüm dizi video_jobs'ta korunur.
        row["image_url"] = card_stills[0]
    try:
        inserted = sb.table("generated_contents").insert(row).execute()
    except Exception:
        # generated_by kolonu her kurulumda yok — onay bu yüzden düşmesin.
        row.pop("generated_by", None)
        inserted = sb.table("generated_contents").insert(row).execute()
    if not inserted.data or not inserted.data[0].get("id"):
        raise RuntimeError("generated_contents insert yanıtında id bulunamadı")
    content_id = str(inserted.data[0]["id"])
    logger.info(
        "[video] approve bridge: job=%s -> generated_contents=%s",
        job_id[:8], content_id[:8],
    )
    return content_id


@router.post("/jobs/{job_id}/approve")
def approve_job(job_id: str, body: ApproveBody = ApproveBody()):
    job = _get_job(job_id)
    # İçerik Otomasyonu kartı yalnızca bir görünürlük kaydıdır; yazılamaması
    # onayı ve yayın kuyruğunu engellememeli.
    content_id = None
    try:
        content_id = _bridge_to_content_automation(job)
    except Exception:
        logger.exception("[video] approve bridge başarısız job=%s — yayın kuyruğuna devam", job_id[:8])
    _set_status(job_id, "approved")
    try:
        from app.modules.publishing.service import enqueue_job
        queue_rows = enqueue_job(job, body.model_dump())
    except Exception as exc:
        logger.exception("[video] publishing_queue yazımı başarısız job=%s", job_id[:8])
        raise HTTPException(
            status_code=502,
            detail=f"Video onaylandı ancak yayın kuyruğuna alınamadı ({exc})",
        ) from exc
    _set_status(job_id, "queued_for_publishing")
    # Slotu hemen ata — aksi halde kayıt zamanlayıcının bir sonraki turuna
    # (15 dk) kadar "Slot bekliyor" görünür ve yayın başlamamış sanılır.
    try:
        from app.modules.publishing.service import schedule_pending
        schedule_pending()
    except Exception:
        logger.exception("[video] onay sonrası slot ataması başarısız job=%s", job_id[:8])
    return {
        "message": "Video onaylandı ve yayın kuyruğuna alındı",
        "status": "queued_for_publishing",
        "content_id": content_id,
        "queue_count": len(queue_rows),
        "queued_platforms": [r.get("platform") for r in queue_rows],
    }


@router.post("/jobs/{job_id}/reject")
def reject_job(job_id: str, body: RejectBody = RejectBody()):
    _get_job(job_id)
    _set_status(job_id, "rejected", {
        "error_message": body.reason or "Kullanıcı tarafından reddedildi"
    })
    return {"message": "Video reddedildi"}


def _rebuild_payload_from_job(job: dict) -> "CreateVideoPayload":
    """
    payload_json'dan (öncelikli) veya job satırından CreateVideoPayload yeniden kurar.
    Tek kaynak: hem manuel /regenerate hem render-sonrası süre kapalı döngüsü
    (render_callback) bu fonksiyonu kullanır — requested_duration_seconds ve
    duration_tolerance_seconds dahil TÜM alanlar korunur.
    """
    raw = job.get("payload_json") or {}
    if raw:
        questions_raw = None
        if raw.get("questions"):
            questions_raw = [
                QuizQuestion(
                    text=q["text"],
                    options=[QuizOption(**o) for o in q["options"]],
                    correct_label=q["correct_label"],
                    explanation=q.get("explanation"),
                )
                for q in raw["questions"]
            ]
        return CreateVideoPayload(
            type=raw.get("type", job.get("type")),
            title=raw.get("title", job.get("title")),
            lesson_name=raw.get("lesson_name", job.get("lesson_name")),
            topic=raw.get("topic", job.get("topic")),
            description=raw.get("description"),
            format=raw.get("format", job.get("format", "16:9")),
            target_duration_minutes=raw.get("target_duration_minutes", job.get("target_duration_minutes")),
            questions=questions_raw,
            requested_duration_seconds=raw.get("requested_duration_seconds"),
            duration_tolerance_seconds=raw.get("duration_tolerance_seconds") or 15,
            content_series=raw.get("content_series"),
            # M8: eski job'larda (zorunlu olmadan önce) content_track boş
            # olabilir — geriye dönük uyumluluk fallback'i (bkz. recovery yolu notu).
            content_track=raw.get("content_track") or "ogrenci",
            infographic_template=raw.get("infographic_template"),
            reel_mode=raw.get("reel_mode") or "standard",
            motivation_mode=raw.get("motivation_mode") or "editorial",
            pre_storyboard=raw.get("pre_storyboard"),
        )
    # Fallback: storyboard'dan soruları çıkar (payload_json yoksa — eski işler)
    storyboard = job.get("storyboard") or {}
    questions_raw = []
    for scene in storyboard.get("scenes", []):
        if scene.get("component") == "QuestionScene":
            questions_raw.append(QuizQuestion(
                text=scene.get("question_text", ""),
                options=[QuizOption(**o) for o in scene.get("options", [])],
                correct_label=scene.get("correct_label", "A"),
            ))
    return CreateVideoPayload(
        type=job["type"], title=job["title"],
        lesson_name=job.get("lesson_name"), topic=job.get("topic"),
        format=job.get("format", "16:9"),
        target_duration_minutes=job.get("target_duration_minutes"),
        questions=questions_raw or None,
        requested_duration_seconds=job.get("requested_duration_seconds"),
        duration_tolerance_seconds=job.get("duration_tolerance_seconds") or 15,
        content_track=job.get("content_track") or "ogrenci",
    )


@router.post("/jobs/{job_id}/regenerate")
def regenerate_job(job_id: str, background_tasks: BackgroundTasks):
    job = _get_job(job_id)
    sb = get_supabase_client()

    # Kısmi ilerleme kontrolü (2026-08-08) — TTS'in bir kısmı zaten
    # tamamlanmışsa (örn. watchdog dış servis kesintisinde işi durdurduysa)
    # baştan başlamak hem gereksiz OpenAI maliyeti hem zaman kaybı. Storyboard
    # + en az 1 sahnenin tts_url'i varsa RESUME modunda devam edilir —
    # video_scenes SİLİNMEZ, storyboard KORUNUR; senaryo yeniden üretilmez,
    # yalnızca eksik sahnelerin TTS'i tamamlanır (bkz. _run_pipeline_inner
    # pre_storyboard dalı ve TTS döngüsündeki tts_url atlama mantığı).
    storyboard = job.get("storyboard") or {}
    existing_scenes = (
        sb.table("video_scenes").select("scene_index, tts_url").eq("job_id", job_id).execute().data or []
    )
    done_count = sum(1 for s in existing_scenes if s.get("tts_url"))

    rebuilt = _rebuild_payload_from_job(job)

    if storyboard.get("scenes") and done_count > 0:
        logger.info(
            "[video] %s kısmi ilerlemeyle devam ediliyor: %d/%d sahne zaten hazır",
            job_id[:8], done_count, len(existing_scenes),
        )
        rebuilt.pre_storyboard = storyboard
        _set_status(job_id, "pending", {"error_message": None})
        background_tasks.add_task(_run_pipeline, job_id, rebuilt)
        return {
            "message": f"Kaldığı yerden devam ediyor ({done_count}/{len(existing_scenes)} sahne hazır)",
            "job_id": job_id,
        }

    sb.table("video_scenes").delete().eq("job_id", job_id).execute()
    _set_status(job_id, "pending", {"storyboard": None, "video_url": None, "error_message": None})
    background_tasks.add_task(_run_pipeline, job_id, rebuilt)
    return {"message": "Yeniden üretim başlatıldı", "job_id": job_id}


@router.post("/scenes/{scene_id}/regenerate")
def regenerate_scene(scene_id: str, background_tasks: BackgroundTasks):
    sb = get_supabase_client()
    r = sb.table("video_scenes").select("*").eq("id", scene_id).execute()
    if not r.data:
        raise HTTPException(404, "Sahne bulunamadı")
    scene = r.data[0]

    def _regen(scene_id: str, voice_text: str, job_id: str, scene_index: int):
        try:
            if not voice_text.strip():
                return
            audio_bytes, _ = _tts_bytes(voice_text)
            filename = f"{job_id}_{scene_index}_r{uuid.uuid4().hex[:6]}.mp3"
            tts_url = _upload_tts(audio_bytes, filename)
            audio_duration, ffprobe_err = _ffprobe_duration(audio_bytes)
            if audio_duration is not None:
                get_supabase_client().table("video_scenes").update({
                    "tts_url": tts_url,
                    "audio_duration_seconds": audio_duration,
                    "duration_seconds": audio_duration,
                    "duration_source": "ffprobe",
                    "status": "tts_done",
                }).eq("id", scene_id).execute()
                logger.info(f"[video] sahne {scene_id} yeniden üretildi (ffprobe={audio_duration:.2f}s)")
            else:
                get_supabase_client().table("video_scenes").update({
                    "tts_url": tts_url,
                    "duration_source": "missing",
                    "measurement_error": ffprobe_err or "ffprobe başarısız",
                    "status": "tts_failed",
                    "error_code": "failed_audio_validation",
                }).eq("id", scene_id).execute()
                logger.error(
                    f"[video] sahne {scene_id} yeniden üretim: ffprobe başarısız — {ffprobe_err}"
                )
        except Exception as e:
            logger.error(f"[video] sahne {scene_id} yeniden üretim hatası: {e}")
            get_supabase_client().table("video_scenes").update(
                {"status": "failed"}
            ).eq("id", scene_id).execute()

    background_tasks.add_task(
        _regen, scene_id,
        scene.get("voice_text") or "", scene["job_id"], scene["scene_index"]
    )
    return {"message": "Sahne yeniden üretiliyor", "scene_id": scene_id}


# ── İnfografik üretim (GÖREV 4) ──────────────────────────────

class GenerateInfographicPayload(BaseModel):
    topic: str
    template: str = "card_grid"   # card_grid | comparison | process
    card_count: int = 6
    step_count: int = 5
    format: str = "9:16"

@router.post("/generate-infographic")
def generate_infographic(payload: GenerateInfographicPayload):
    from app.modules.content.infographic_generator import generate_infographic_storyboard
    try:
        storyboard = generate_infographic_storyboard(
            topic=payload.topic,
            template=payload.template,
            card_count=payload.card_count,
            step_count=payload.step_count,
            format=payload.format,
        )
        return {"ok": True, "storyboard": storyboard}
    except Exception as e:
        logger.error(f"[video] infografik üretim hatası: {e}")
        raise HTTPException(500, f"İnfografik üretilemedi: {str(e)[:300]}")


# ── Motivasyon video üretim (GÖREV 5) ────────────────────────

class GenerateMotivationPayload(BaseModel):
    topic: str
    duration_seconds: int = 120
    platform: str = "reels"
    format: str = "9:16"

@router.post("/generate-motivation")
def generate_motivation(payload: GenerateMotivationPayload):
    from app.modules.content.motivation_generator import generate_motivation_storyboard
    try:
        result = generate_motivation_storyboard(
            topic=payload.topic,
            duration=payload.duration_seconds,
            platform=payload.platform,
        )
        brand = _get_brand()
        scenes = []
        for i, scene in enumerate(result.get("scenes", []), 1):
            s = dict(scene)
            s["id"] = i
            if not s.get("component"):
                s["component"] = "MotivationScene"
            if not s.get("voice_text"):
                s["voice_text"] = s.get("spoken_text") or s.get("narration") or ""
            scenes.append(s)
        storyboard = {
            "video_type": "motivation",
            "title": result.get("title", payload.topic),
            "format": payload.format,
            "language": "tr",
            "brand": brand,
            "scenes": scenes,
        }
        return {
            "ok": True,
            "storyboard": storyboard,
            "metadata": {
                "title": result.get("title"),
                "description": result.get("description"),
                "hashtags": result.get("hashtags", []),
            },
        }
    except Exception as e:
        logger.error(f"[video] motivasyon üretim hatası: {e}")
        raise HTTPException(500, f"Motivasyon içeriği üretilemedi: {str(e)[:300]}")


# ── Render callback ───────────────────────────────────────────

_MAX_POSTRENDER_DURATION_TURNS = 2  # render-sonrası süre kapalı döngüsü — en fazla 2 yeniden üretim


@public_router.post("/render-callback")
def render_callback(body: RenderCallback, background_tasks: BackgroundTasks):
    """
    Remotion render servisi tamamlandığında çağırır.

    P0-5: 'done' kazanılan statüdür — postcheck geçmeden verilmez.
    P0-7: maliyet DB'ye yazılır, 0 yazan log artık oluşmaz.
    """
    sb_cb = get_supabase_client()

    # ── Render başarısız ─────────────────────────────────────────
    if body.status != "done":
        _set_status(body.job_id, "failed", {
            "error_message": body.error or "Render başarısız",
            "render_id": body.render_id,
        })
        logger.error(f"[video] {body.job_id[:8]} render_failed: {body.error}")
        return {"ok": True}

    # ── Maliyet kaydı (P0-7 / M6) ─────────────────────────────────
    cost_usd = body.cost_lambda_usd
    if cost_usd is not None and cost_usd > 0:
        try:
            sb_cb.table("video_jobs").update({
                "cost_lambda_usd": cost_usd,
            }).eq("id", body.job_id).execute()
            logger.info(
                f"[video] {body.job_id[:8]} cost_lambda_usd=${cost_usd:.4f} "
                f"elapsed={body.elapsed_seconds}s render_id={body.render_id}"
            )
        except Exception as cost_exc:
            logger.warning(f"[video] {body.job_id[:8]} maliyet yazılamadı: {cost_exc}")
    elif cost_usd is None:
        # Bridge costs.accruedSoFar'ı hiç okuyamadı (M6: cost_tracking_broken) —
        # sadece loglamak yetmez, kalite raporunda görünür olmalı.
        logger.warning(
            f"[video] {body.job_id[:8]} cost_lambda_usd=null — cost_tracking_broken "
            "(bridge maliyet bilgisi okuyamadı)"
        )
        try:
            existing = sb_cb.table("video_jobs").select("admin_detail").eq("id", body.job_id).execute()
            prior_admin_detail = (existing.data or [{}])[0].get("admin_detail") or {}
            sb_cb.table("video_jobs").update({
                "admin_detail": {**prior_admin_detail, "cost_tracking_broken": True},
            }).eq("id", body.job_id).execute()
        except Exception as admin_exc:
            logger.warning(f"[video] {body.job_id[:8]} cost_tracking_broken admin_detail yazılamadı: {admin_exc}")
    # cost_usd == 0 → $0 yazmak yerine null bırak (ölçülemeyen değeri maskeleme)

    # ── Postcheck (P0-5) — 'done' kazanılır, varsayılan değil ────
    try:
        job_row = sb_cb.table("video_jobs").select(
            "payload_json, admin_detail, type, title, lesson_name, topic, "
            "format, target_duration_minutes, storyboard"
        ).eq("id", body.job_id).execute().data
        job_full = job_row[0] if job_row else {}
        pj = job_full.get("payload_json") or {}
        req_sec = pj.get("requested_duration_seconds")
        supplied_tol = int(pj.get("duration_tolerance_seconds") or 15)
        if req_sec:
            from app.domain.content_type import normalize_content_type as _callback_content_type
            callback_type = _callback_content_type(job_full.get("type", ""))
            tol_sec = float(_effective_duration_tolerance(
                callback_type, int(req_sec), supplied_tol,
            ))
        else:
            tol_sec = float(supplied_tol)
    except Exception:
        job_full = {}
        pj = {}
        req_sec = None
        tol_sec = 15.0

    report = run_postcheck(
        video_url=body.video_url or "",
        requested_seconds=req_sec,
        tolerance_seconds=tol_sec,
    )
    logger.info(
        f"[video] {body.job_id[:8]} postcheck "
        f"passed={report['all_passed']} "
        f"url_ok={report['url_accessible']} "
        f"size={report['file_size_bytes']} "
        f"vol={report.get('audio_volume_db')} "
        f"failure={report.get('first_failure_code')}"
    )

    try:
        sb_cb.table("video_jobs").update({
            "postcheck_report": report,
        }).eq("id", body.job_id).execute()
    except Exception as pc_exc:
        logger.warning(f"[video] {body.job_id[:8]} postcheck raporu yazılamadı: {pc_exc}")

    if not report["all_passed"]:
        # ── Render-sonrası süre kapalı döngüsü ────────────────────────────
        # Postcheck'in ffprobe ile ölçtüğü GERÇEK süre, pre-render TTS toplamından
        # sapmış olabilir (bkz. P1 doğrulama: job d9907932, tts-toplamı toleransı
        # geçmişti ama render 109.2s çıktı). Bu durumda storyboard'u ölçülen
        # gerçek sapmayla yeniden ürettirip en fazla _MAX_POSTRENDER_DURATION_TURNS
        # kez yeniden render dene — hemen failed yazıp durma.
        dur_check = report.get("duration_check") or {}
        if (
            report["first_failure_code"] == "duration_validation_failed"
            and dur_check.get("actual_seconds")
            and req_sec
        ):
            admin_detail = job_full.get("admin_detail") or {}
            turn = int(admin_detail.get("duration_postrender_turn", 0))
            if turn < _MAX_POSTRENDER_DURATION_TURNS:
                actual = float(dur_check["actual_seconds"])
                deviation = actual - req_sec
                pct = abs(deviation / req_sec) * 100
                ratio = req_sec / actual if actual else 1.0
                # Sönümlü düzeltme (bkz. pre-render döngüsündeki aynı formül) —
                # "mevcut" bu render'ı üretmek için kullanılan bütçe; ilk post-render
                # turunda henüz kayıtlı değilse ilk render req ile üretildiği için
                # req_sec varsayılır.
                mevcut = float(admin_detail.get("last_budget_seconds") or req_sec)
                # %60→%40: bkz. pre-render döngüsündeki aynı revizyon (2026-08-07,
                # 34.9s ölçülünce 85.9'a fırlama — %146 artış — sönümleme yetersizdi).
                corrected_sec = mevcut * (1 + (ratio - 1) * 0.4)
                corrected_sec = max(min(corrected_sec, req_sec * 1.5), req_sec * 0.5)

                rendered_scenes = (job_full.get("storyboard") or {}).get("scenes", [])
                actual_syllables = sum(
                    _syllable_count(s.get("voice_text") or "") for s in rendered_scenes
                )
                gercek_sps = actual_syllables / actual if actual else 0.0

                direction = "kısalt" if deviation > 0 else "uzat"
                # bkz. pre-render döngüsündeki aynı düzeltme — hardcode "20-25"/"28-35"
                # yerine budget_params'tan (corrected_sec için) türetilen gerçek hedef.
                # Yalnızca NATURAL_SCENE_SECONDS'ta ölçülmüş türler için — ölçülmemiş
                # bir türde (konu_anlatimi gibi) tahmini sayı UYDURULMAZ.
                from app.pipelines.registry import canonical_type as _canonical_type
                _cb_content_type = _canonical_type(job_full.get("type", ""))
                if _cb_content_type in NATURAL_SCENE_SECONDS:
                    _, _hint_syl_per_scene, _ = _syllable_budget_params(corrected_sec, _cb_content_type)
                    _hint_suffix = f" Sahne başına ~{_hint_syl_per_scene} hece kullan."
                else:
                    _hint_suffix = ""
                hint = (
                    f"ÖNEMLİ DÜZELTME: Render edilmiş videonun ffprobe ile ölçülen gerçek "
                    f"süresi {actual:.1f}s, hedef {req_sec:.0f}s. voice_text içeriklerini "
                    f"%{pct:.0f} oranında {direction}.{_hint_suffix}"
                )
                next_turn = turn + 1
                logger.warning(
                    "[duration-loop] job=%s tur=%d/%d render_sonrasi=true ölçülen=%.1fs "
                    "hedef=%.0fs ratio=%.3f sönümlü_hedef=%.1fs gerçek_sps=%.2f",
                    body.job_id[:8], next_turn, _MAX_POSTRENDER_DURATION_TURNS,
                    actual, req_sec, ratio, corrected_sec, gercek_sps,
                )
                sb_cb.table("video_jobs").update({
                    "admin_detail": {
                        **admin_detail,
                        "duration_postrender_turn": next_turn,
                        "last_budget_seconds": corrected_sec,
                    },
                }).eq("id", body.job_id).execute()
                sb_cb.table("video_scenes").delete().eq("job_id", body.job_id).execute()
                _set_status(body.job_id, "pending", {
                    "video_url": None, "postcheck_report": report, "error_message": None,
                })
                rebuilt = _rebuild_payload_from_job({**job_full, "id": body.job_id})
                # _seed_turn=2: storyboard'u bu düzeltmeyle bir kez yeniden üret,
                # TTS ölçümü de toleransı geçerse render'a devam et; geçmezse
                # (turn 2'de yeniden deneme hakkı olmadığından) hemen hard-fail —
                # ikinci bir gereksiz Lambda render'ı denenmez.
                background_tasks.add_task(
                    _run_pipeline, body.job_id, rebuilt, corrected_sec, hint, 2,
                )
                logger.info(
                    "[duration-loop] job=%s tur=%d yeniden üretim + render tetiklendi",
                    body.job_id[:8], next_turn,
                )
                return {"ok": True}
            else:
                logger.error(
                    "[duration-loop] job=%s tur hakkı tükendi (%d/%d) — "
                    "duration_validation_failed ile durduruluyor",
                    body.job_id[:8], turn, _MAX_POSTRENDER_DURATION_TURNS,
                )

        _set_status(body.job_id, "failed", {
            "error_code": report["first_failure_code"],
            "error_message": report["first_failure_message"],
            "video_url": body.video_url,   # video var, incelenebilir
            "render_id": body.render_id,
        })
        logger.error(
            f"[video] {body.job_id[:8]} postcheck_failed "
            f"code={report['first_failure_code']} msg={report['first_failure_message']}"
        )
        return {"ok": True}

    # Tüm kontroller geçti → 'done' hak edildi
    actual_dur = (report.get("duration_check") or {}).get("actual_seconds")
    _set_status(body.job_id, "ready_for_review", {
        "video_url": body.video_url,
        "actual_duration_seconds": actual_dur,
        "render_id": body.render_id,
        "error_code": None,
        "error_message": None,
    })
    logger.info(
        f"[video] {body.job_id[:8]} postcheck_passed → ready_for_review "
        f"url={body.video_url} dur={actual_dur}"
    )

    # Kart still'leri — yalnızca reels_short (Instagram carousel/post yan çıktısı).
    # Yanıtı bekletmez; başarısızlık job durumunu etkilemez (bkz. fonksiyon docstring'i).
    from app.pipelines.registry import canonical_type
    storyboard_for_stills = job_full.get("storyboard") or {}
    if canonical_type(job_full.get("type", "")) == "educational_reel" and storyboard_for_stills.get("scenes"):
        background_tasks.add_task(_generate_reel_social_assets, body.job_id, storyboard_for_stills)

    return {"ok": True}


# ── Render health / devre kesici ──────────────────────────────

@router.get("/render-health")
def render_health():
    """Remotion devre kesici durumunu döndür."""
    with _remotion_lock:
        failures = _remotion_consecutive_failures
    remotion_url = settings.REMOTION_URL
    return {
        "circuit_open": failures >= _CIRCUIT_OPEN_THRESHOLD,
        "consecutive_failures": failures,
        "threshold": _CIRCUIT_OPEN_THRESHOLD,
        "remotion_url_configured": bool(remotion_url),
        "railway_config_tips": [
            "App Sleeping'i kapat: Railway → Service → Settings → Sleep Policy → Never Sleep",
            "Restart policy 'on-failure' yap: Settings → Deploy → Restart Policy → On Failure",
            "Health check: /health endpoint tanımla",
            "RAM: Remotion render yoğundur, en az 512MB-1GB öner",
        ],
    }


@router.post("/render-health/reset")
def render_health_reset():
    """Devre kesiciyi manuel sıfırla (servis düzeldikten sonra)."""
    global _remotion_consecutive_failures
    with _remotion_lock:
        old = _remotion_consecutive_failures
        _remotion_consecutive_failures = 0
    logger.info(f"[video] devre kesici sıfırlandı (eski değer: {old})")
    return {"ok": True, "reset_from": old}


# ── Section 13: Storyboard önizleme (TTS ve render yok) ──────

class PreviewPayload(BaseModel):
    type: str
    title: str
    lesson_name: Optional[str] = None
    topic: Optional[str] = None
    description: Optional[str] = None
    format: str = "9:16"
    target_duration_minutes: Optional[int] = 12
    questions: Optional[List[QuizQuestion]] = None
    content_series: Optional[str] = None

@router.post("/preview")
def preview_storyboard(payload: PreviewPayload):
    """
    TTS ve Remotion render olmadan sadece storyboard JSON üretir.
    Kullanıcı sahneleri gözden geçirip onayladıktan sonra /create ile tam pipeline başlatılabilir.
    """
    brand = _get_brand()
    try:
        if payload.type in ("reel", "educational_reel"):
            from app.modules.sgs.educational_reel_storyboard import generate_educational_reel_storyboard
            _prev_budget = float(payload.requested_duration_seconds or 120)
            _, _, _prev_sc = _syllable_budget_params(_prev_budget, "reels_short")
            storyboard = generate_educational_reel_storyboard(
                title=payload.title,
                topic=payload.topic or payload.title,
                subject=payload.lesson_name or "SGS",
                content_series=payload.content_series,
                description=payload.description or "",
                brand=brand,
                budget_seconds=_prev_budget,
                scene_count=_prev_sc,
            )
        elif payload.type in ("konu_anlatimi", "lesson_long", "sgs_topic_video"):
            from app.modules.sgs.lesson_storyboard import generate_lesson_storyboard
            storyboard_raw = generate_lesson_storyboard(
                title=payload.title,
                topic=payload.topic or payload.title,
                subject=payload.lesson_name or "SGS",
                target_minutes=payload.target_duration_minutes or 20,
                description=payload.description or "",
            )
            scenes = storyboard_raw.get("scenes", [])
            for i, s in enumerate(scenes, 1):
                s["id"] = i
            storyboard = {
                "video_type": "konu_anlatimi", "title": payload.title,
                "lesson_name": payload.lesson_name, "topic": payload.topic,
                "format": payload.format, "language": "tr", "brand": brand, "scenes": scenes,
            }
        elif payload.type == "quiz" and payload.questions:
            from app.modules.sgs.storyboard import generate_sgs_question_storyboard
            questions_dict = [
                {
                    "question_text": q.text,
                    "options": [{"label": o.label, "text": o.text} for o in q.options],
                    "correct_option": q.correct_label,
                    "explanation": q.explanation or "",
                }
                for q in payload.questions
            ]
            raw = generate_sgs_question_storyboard(
                title=payload.title, topic=payload.topic or payload.title,
                subject=payload.lesson_name or "SGS", questions=questions_dict,
            )
            scenes = raw.get("scenes", [])
            for i, s in enumerate(scenes, 1):
                s["id"] = i
            storyboard = {
                "video_type": "quiz", "title": payload.title,
                "lesson_name": payload.lesson_name, "topic": payload.topic,
                "format": payload.format, "language": "tr", "brand": brand, "scenes": scenes,
            }
        else:
            raise HTTPException(400, f"'{payload.type}' tipi önizleme için desteklenmiyor.")

        # Kalite uyarıları
        warnings = check_storyboard_quality(storyboard, payload.type)

        return {
            "ok": True,
            "storyboard": storyboard,
            "scene_count": len(storyboard.get("scenes", [])),
            "quality_warnings": warnings,
            "hint": "Storyboard'u onayladıktan sonra POST /video/create ile tam pipeline başlatın.",
        }

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[video] preview hatası: {exc}", exc_info=True)
        raise HTTPException(500, f"Önizleme üretilemedi: {str(exc)[:300]}")


# ── GÖREV 4: Cleanup altyapısı ────────────────────────────────

@router.get("/cleanup/inventory")
def cleanup_inventory():
    """Video işlerini tara, sınıflandır ve say."""
    from datetime import datetime, timezone, timedelta
    sb = get_supabase_client()
    now = datetime.now(timezone.utc)
    stuck_cutoff = (now - timedelta(hours=4)).isoformat()

    all_jobs = (
        sb.table("video_jobs")
        .select("id, status, video_url, created_at, file_size_bytes, type")
        .order("created_at", desc=True)
        .execute().data or []
    )

    active_statuses = {"scripting", "tts_generating", "warmup_pinging", "rendering", "pending"}

    counts = {
        "completed_healthy": 0,
        "completed_broken": 0,
        "failed": 0,
        "stuck": 0,
        "archived": 0,
        "total": len(all_jobs),
    }
    for job in all_jobs:
        status = job["status"]
        if status == "archived":
            counts["archived"] += 1
        elif status in ("approved", "published") and job.get("video_url"):
            counts["completed_healthy"] += 1
        elif status in ("approved", "published") and not job.get("video_url"):
            counts["completed_broken"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status in active_statuses and job["created_at"] < stuck_cutoff:
            counts["stuck"] += 1

    return {"inventory": counts, "jobs_sample": all_jobs[:20]}


@router.post("/cleanup/dry-run")
def cleanup_dry_run():
    """
    Dry-run: silinecek/arşivlenecek işleri listele, gerçek işlem yapma.
    Onaydan önce kullanıcıya sun.
    """
    from datetime import datetime, timezone, timedelta
    sb = get_supabase_client()
    now = datetime.now(timezone.utc)
    stuck_cutoff = (now - timedelta(hours=4)).isoformat()
    old_failed_cutoff = (now - timedelta(days=7)).isoformat()

    to_archive = []  # iş kayıtları arşivlenecek (silinmiyor)
    to_delete_tts = 0  # silme tahmini (TTS dosyaları)

    # 7 günden eski failed işler → arşiv
    old_failed = (
        sb.table("video_jobs").select("id, title, status, created_at")
        .eq("status", "failed").lt("created_at", old_failed_cutoff)
        .execute().data or []
    )
    for job in old_failed:
        to_archive.append({
            "id": job["id"], "title": job.get("title", "?"),
            "reason": f"7+ gün önce başarısız", "status": job["status"],
        })
        to_delete_tts += 1

    # 4+ saat stuck işler → arşiv
    active_statuses = ["scripting", "tts_generating", "warmup_pinging", "rendering", "pending"]
    stuck_jobs = (
        sb.table("video_jobs").select("id, title, status, created_at")
        .in_("status", active_statuses).lt("updated_at", stuck_cutoff)
        .execute().data or []
    )
    for job in stuck_jobs:
        to_archive.append({
            "id": job["id"], "title": job.get("title", "?"),
            "reason": f"4+ saat takılı ({job['status']})", "status": job["status"],
        })
        to_delete_tts += 1

    return {
        "dry_run": True,
        "to_archive_count": len(to_archive),
        "estimated_tts_files_to_delete": to_delete_tts,
        "items": to_archive,
        "note": "Onaylamak için POST /video/cleanup/apply çağırın.",
    }


@router.post("/cleanup/apply")
def cleanup_apply():
    """
    Temizliği uygula: stuck/eski-failed işleri 'archived' yap,
    orta TTS dosyalarını temizle.
    """
    from datetime import datetime, timezone, timedelta
    sb = get_supabase_client()
    now = datetime.now(timezone.utc)
    stuck_cutoff = (now - timedelta(hours=4)).isoformat()
    old_failed_cutoff = (now - timedelta(days=7)).isoformat()
    archived_at = now.isoformat()
    archived_count = 0

    # Eski failed → archived
    old_failed_ids = [
        r["id"] for r in (
            sb.table("video_jobs").select("id")
            .eq("status", "failed").lt("created_at", old_failed_cutoff)
            .execute().data or []
        )
    ]
    if old_failed_ids:
        sb.table("video_jobs").update({
            "status": "archived", "archived_at": archived_at,
        }).in_("id", old_failed_ids).execute()
        archived_count += len(old_failed_ids)

    # Stuck → archived
    active_statuses = ["scripting", "tts_generating", "warmup_pinging", "rendering", "pending"]
    stuck_ids = [
        r["id"] for r in (
            sb.table("video_jobs").select("id")
            .in_("status", active_statuses).lt("updated_at", stuck_cutoff)
            .execute().data or []
        )
    ]
    if stuck_ids:
        sb.table("video_jobs").update({
            "status": "archived", "archived_at": archived_at,
            "error_message": "Otomatik temizlik: 4+ saat takılı kaldı",
        }).in_("id", stuck_ids).execute()
        archived_count += len(stuck_ids)

    logger.info(f"[video] cleanup/apply: {archived_count} iş arşivlendi")
    return {
        "archived": archived_count,
        "archived_at": archived_at,
        "message": f"{archived_count} iş arşivlendi. Onaylı/yayınlanmış içeriklere dokunulmadı.",
    }

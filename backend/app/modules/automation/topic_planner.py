"""Otomatik konu önerisi — sistem konu seçer, kullanıcı onaylar, sonra video üretilir.

Seçim LLM kullanmaz (OpenAI kesintisinde de çalışır) ve tarihe göre
deterministiktir: aynı gün iki işçi aynı önerileri üretir, tablo üzerindeki
benzersizlik kısıtı tekrarları eler.

Kaynaklar:
  - SGS soru bankası: en çok soru çıkan (ders, konu) çiftleri
  - Motivasyon konu bankası (content_bank_motivation.TOPIC_BANK)
Son 30 günde üretilmiş, önerilmiş ya da reddedilmiş konular tekrar önerilmez.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.db.supabase import get_supabase_client

logger = logging.getLogger(__name__)
TRT = ZoneInfo("Europe/Istanbul")
DAILY_COUNT = 3
MAX_PENDING = 9
LOOKBACK_DAYS = 30
_SKIP_TOPICS = {"", "belirsiz", "diğer", "diger", "genel"}

# Günlük karışım: sırayla doldurulur, kaynağı boş olan tür atlanır.
_DAILY_MIX = ("reels_short", "soru_cozum", "motivasyon")


def _norm(text: str | None) -> str:
    return (text or "").strip().casefold()


def _recent_topics(sb, today: date) -> set[str]:
    cutoff = datetime.combine(today - timedelta(days=LOOKBACK_DAYS), datetime.min.time(), tzinfo=timezone.utc).isoformat()
    used: set[str] = set()
    for table in ("video_jobs", "topic_suggestions"):
        try:
            rows = sb.table(table).select("topic,title").gte("created_at", cutoff).limit(2000).execute().data or []
        except Exception as exc:
            logger.warning("[konu-oneri] %s okunamadı: %s", table, exc)
            continue
        for row in rows:
            used.add(_norm(row.get("topic")))
            used.add(_norm(row.get("title")))
    used.discard("")
    return used


def _sgs_candidates(sb) -> list[tuple[str, str, int]]:
    """(ders, konu, soru sayısı) — en sık çıkan konular önce."""
    rows = sb.table("sgs_questions").select("lesson_name,topic").limit(50000).execute().data or []
    counts = Counter(
        ((r.get("lesson_name") or "").strip(), (r.get("topic") or "").strip())
        for r in rows
        if _norm(r.get("topic")) not in _SKIP_TOPICS and (r.get("lesson_name") or "").strip()
    )
    return [(lesson, topic, n) for (lesson, topic), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def build_suggestions(
    today: date,
    sgs: list[tuple[str, str, int]],
    motivation_bank: list[dict],
    used: set[str],
    count: int = DAILY_COUNT,
) -> list[dict]:
    """Saf seçim fonksiyonu — DB'siz test edilebilir."""
    used = set(used)
    sgs_free = [c for c in sgs if _norm(c[1]) not in used]
    mot_free = [m for m in motivation_bank if _norm(m["title"]) not in used] or list(motivation_bank)
    out: list[dict] = []
    guard = 0
    while len(out) < count and guard < count * len(_DAILY_MIX):
        kind = _DAILY_MIX[guard % len(_DAILY_MIX)]
        guard += 1
        if kind == "motivasyon":
            if not mot_free:
                continue
            entry = mot_free.pop(today.toordinal() % len(mot_free))
            out.append({
                "type": "motivasyon", "format": "9:16", "lesson_name": None,
                "topic": entry["title"], "title": f"{entry['title']} — Motivasyon",
                "reason": f"Motivasyon bankası · son {LOOKBACK_DAYS} günde kullanılmadı",
            })
            continue
        if not sgs_free:
            continue
        lesson, topic, n = sgs_free.pop(0)
        if kind == "reels_short":
            out.append({
                "type": "reels_short", "format": "9:16", "lesson_name": lesson,
                "topic": topic, "title": f"{topic} — Kısa İçerik",
                "reason": f"{lesson} · SGS'de {n} soru çıkmış",
            })
        else:
            out.append({
                "type": "soru_cozum", "format": "16:9", "lesson_name": lesson,
                "topic": topic, "title": f"{lesson} — {topic}",
                "reason": f"{lesson} · SGS'de {n} soru çıkmış",
            })
    return out


def generate_suggestions(count: int = DAILY_COUNT, today: date | None = None) -> list[dict]:
    """Bugünün önerilerini üretir ve kaydeder. Onay bekleyen çoksa yenisini eklemez."""
    today = today or datetime.now(TRT).date()
    sb = get_supabase_client()
    pending = sb.table("topic_suggestions").select("id", count="exact").eq("status", "pending").execute()
    if (pending.count or 0) >= MAX_PENDING:
        logger.info("[konu-oneri] %d öneri onay bekliyor — yenisi üretilmedi", pending.count)
        return []
    try:
        sgs = _sgs_candidates(sb)
    except Exception as exc:
        logger.warning("[konu-oneri] SGS konuları okunamadı: %s", exc)
        sgs = []
    from app.core.content_bank_motivation import TOPIC_BANK
    rows = build_suggestions(today, sgs, TOPIC_BANK, _recent_topics(sb, today), count)
    if not rows:
        return []
    payload = [{**row, "suggested_on": today.isoformat(), "content_track": "ogrenci", "status": "pending"} for row in rows]
    saved = sb.table("topic_suggestions").upsert(
        payload, on_conflict="suggested_on,type,topic", ignore_duplicates=True
    ).execute().data or []
    logger.info("[konu-oneri] %d yeni öneri kaydedildi", len(saved))
    return saved


def list_suggestions(status: str | None = "pending") -> list[dict]:
    query = get_supabase_client().table("topic_suggestions").select("*").order("created_at", desc=True).limit(100)
    if status:
        query = query.eq("status", status)
    return query.execute().data or []


def get_suggestion(suggestion_id: str) -> dict | None:
    rows = get_supabase_client().table("topic_suggestions").select("*").eq("id", suggestion_id).execute().data or []
    return rows[0] if rows else None


def decide(suggestion_id: str, status: str, job_id: str | None = None) -> dict | None:
    update: dict = {"status": status, "decided_at": datetime.now(timezone.utc).isoformat()}
    if job_id:
        update["job_id"] = job_id
    rows = get_supabase_client().table("topic_suggestions").update(update).eq("id", suggestion_id).eq("status", "pending").execute().data or []
    return rows[0] if rows else None

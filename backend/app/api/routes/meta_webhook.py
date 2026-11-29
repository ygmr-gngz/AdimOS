"""Meta / Instagram webhook endpoint'leri.

GET  /meta/webhook  — Meta doğrulama challenge
POST /meta/webhook  — Instagram DM eventleri
POST /meta/test-dm-flow — Gerçek Instagram'a göndermeden test
GET  /meta/conversations — Panel için konuşma listesi
GET  /meta/messages/{instagram_user_id} — Konuşma mesajları
POST /meta/send — Manuel mesaj gönder
"""
import logging
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from app.core.config import settings
from app.modules.instagram.dm_service import (
    process_incoming_dm, send_instagram_message, match_flow,
)
from app.db.supabase import get_supabase_client
from app.config.instagram_dm_flows import WELCOME_MESSAGE, FALLBACK_MESSAGE

logger = logging.getLogger(__name__)
router = APIRouter()           # Public — Meta'nın çağırdığı endpoint'ler
protected_router = APIRouter() # Protected — panel endpoint'leri


# ── GET /meta/webhook — Meta doğrulama ───────────────────────

@router.get("/webhook")
async def meta_verify(request: Request):
    """Meta Developers → Webhook → Callback URL doğrulaması."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    logger.info(
        f"[meta] webhook doğrulama isteği — "
        f"mode={mode} "
        f"verify_token={token} "
        f"env_token={settings.META_VERIFY_TOKEN!r}"
    )

    if mode == "subscribe" and token == settings.META_VERIFY_TOKEN:
        logger.info("[meta] webhook doğrulandı ✓")
        return PlainTextResponse(challenge)

    logger.warning(
        f"[meta] webhook doğrulama BAŞARISIZ — "
        f"token eşleşmiyor: gelen={token!r} beklenen={settings.META_VERIFY_TOKEN!r}"
    )
    raise HTTPException(status_code=403, detail="Verify token hatalı")


# ── POST /meta/webhook — Instagram eventleri ─────────────────

@router.post("/webhook")
async def meta_webhook(request: Request):
    """Instagram DM, comment vb. eventleri işle."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON parse hatası")

    if body.get("object") not in ("instagram", "page"):
        return {"status": "ignored", "reason": "object not instagram/page"}

    logger.info(f"[meta] webhook alındı: {body.get('object')} — {len(body.get('entry', []))} entry")

    for entry in body.get("entry", []):
        # ── Format 1: Eski Messenger / Instagram (messaging[]) ──
        for messaging in entry.get("messaging", []):
            _handle_messaging_event(messaging)

        # ── Format 2: Yeni Instagram Platform API (changes[]) ──
        for change in entry.get("changes", []):
            if change.get("field") == "messages":
                _handle_messaging_event(change.get("value", {}))

    return {"status": "ok"}


_ATTACHMENT_LABELS = {
    "image": "Fotoğraf", "video": "Video", "audio": "Ses mesajı", "file": "Dosya",
    "share": "Paylaşım", "story_mention": "Hikâye bahsi", "reel": "Reels", "ig_reel": "Reels",
}


def _attachment_summary(message: dict) -> str:
    """Metinsiz mesajlar (fotoğraf, ses, hikâye yanıtı…) panelde görünsün."""
    parts = []
    for item in message.get("attachments") or []:
        label = _ATTACHMENT_LABELS.get(item.get("type", ""), "Ek")
        url = (item.get("payload") or {}).get("url")
        parts.append(f"[{label}] {url}" if url else f"[{label}]")
    return "\n".join(parts)


def _handle_messaging_event(messaging: dict) -> None:
    sender_id = messaging.get("sender", {}).get("id")
    recipient_id = messaging.get("recipient", {}).get("id")
    timestamp = messaging.get("timestamp", 0)
    message = messaging.get("message", {})
    message_id = message.get("mid", "")
    message_text = message.get("text", "")

    if message.get("is_echo"):
        logger.debug("[meta] echo (kendi gönderdiğimiz mesaj) atlandı")
        return

    attachment_only = False
    if not message_text:
        message_text = _attachment_summary(message)
        attachment_only = bool(message_text)

    if not sender_id or not message_text or not message_id:
        logger.info(f"[meta] mesaj atlandı — sender={sender_id} text={bool(message_text)} mid={bool(message_id)}")
        return

    logger.info(f"[meta] DM alındı — sender={sender_id} text={message_text[:60]!r}")
    try:
        process_incoming_dm(
            sender_id=sender_id,
            recipient_id=recipient_id,
            message_text=message_text,
            message_id=message_id,
            timestamp=timestamp,
            raw_payload=messaging,
            auto_reply=not attachment_only,
        )
    except Exception as e:
        logger.error(f"[meta] DM işlenemedi: {e}", exc_info=True)


# ── GET /meta/status — Panel için teşhis ─────────────────────

@protected_router.get("/status")
def dm_status():
    """Instagram mesajları neden görünmüyor? — ayar ve tablo durumunu özetler."""
    sb = get_supabase_client()
    tables: dict[str, str] = {}
    for table in ("chat_sessions", "chat_messages", "instagram_messages", "instagram_conversations"):
        try:
            sb.table(table).select("id").limit(1).execute()
            tables[table] = "ok"
        except Exception as exc:
            tables[table] = f"hata: {str(exc)[:160]}"

    last_inbound = None
    instagram_sessions = 0
    try:
        rows = sb.table("instagram_messages").select("created_at").eq("direction", "inbound").order("created_at", desc=True).limit(1).execute().data or []
        last_inbound = rows[0]["created_at"] if rows else None
    except Exception:
        pass
    try:
        instagram_sessions = sb.table("chat_sessions").select("id", count="exact").eq("source", "instagram").execute().count or 0
    except Exception:
        pass

    token = settings.INSTAGRAM_ACCESS_TOKEN or settings.META_ACCESS_TOKEN
    return {
        "verify_token_set": bool(settings.META_VERIFY_TOKEN),
        "access_token_set": bool(token),
        "account_id_set": bool(settings.INSTAGRAM_BUSINESS_ACCOUNT_ID or settings.INSTAGRAM_BUSINESS_ID),
        "dm_auto_reply_enabled": bool(settings.INSTAGRAM_DM_ENABLED),
        "tables": tables,
        "last_inbound_at": last_inbound,
        "instagram_session_count": instagram_sessions,
    }


# ── POST /meta/test-dm-flow — Test (Protected) ───────────────

class TestDmRequest(BaseModel):
    sender_id: str = "test_user_001"
    message_text: str


@protected_router.post("/test-dm-flow")
def test_dm_flow(req: TestDmRequest):
    """Gerçek Instagram'a göndermeden hangi cevabın üretileceğini test et."""
    flow = match_flow(req.message_text)
    if flow:
        reply = flow["response"]
        crm_status = flow.get("crm_status")
        crm_interest = flow.get("crm_interest")
    else:
        # İlk mesaj gibi davran
        from app.db.supabase import get_supabase_client
        try:
            sb = get_supabase_client()
            conv = sb.table("instagram_conversations").select("current_step").eq("instagram_user_id", req.sender_id).execute()
            step = conv.data[0]["current_step"] if conv.data else "init"
        except Exception:
            step = "init"

        if step == "init":
            reply = WELCOME_MESSAGE
            crm_status = None
            crm_interest = None
        else:
            reply = FALLBACK_MESSAGE
            crm_status = None
            crm_interest = None

    return {
        "sender_id": req.sender_id,
        "message_text": req.message_text,
        "matched_flow": flow["keywords"][0] if flow else None,
        "reply": reply,
        "crm_status": crm_status,
        "crm_interest": crm_interest,
        "would_create_crm_lead": bool(crm_status),
    }


# ── GET /meta/conversations — Panel konuşma listesi ──────────

@protected_router.get("/conversations")
def list_conversations():
    try:
        supabase = get_supabase_client()
        resp = (
            supabase.table("instagram_conversations")
            .select("*")
            .order("last_message_at", desc=True)
            .execute()
        )
        return resp.data if resp.data else []
    except Exception as e:
        logger.warning(f"[meta] konuşmalar alınamadı: {e}")
        return []


# ── GET /meta/messages/{id} — Konuşma mesajları ──────────────

@protected_router.get("/messages/{instagram_user_id}")
def get_conversation_messages(instagram_user_id: str):
    try:
        supabase = get_supabase_client()
        resp = (
            supabase.table("instagram_messages")
            .select("*")
            .or_(f"sender_id.eq.{instagram_user_id},recipient_id.eq.{instagram_user_id}")
            .order("created_at")
            .execute()
        )
        return resp.data if resp.data else []
    except Exception as e:
        logger.warning(f"[meta] mesajlar alınamadı: {e}")
        return []


# ── POST /meta/send — Manuel mesaj gönder ────────────────────

class SendMessageRequest(BaseModel):
    instagram_user_id: str
    text: str


@protected_router.post("/send")
def send_manual_message(req: SendMessageRequest):
    if not settings.INSTAGRAM_DM_ENABLED:
        raise HTTPException(status_code=503, detail="Instagram DM otomasyonu devre dışı (INSTAGRAM_DM_ENABLED=false)")
    ok = send_instagram_message(req.instagram_user_id, req.text)
    if not ok:
        raise HTTPException(status_code=502, detail="Mesaj gönderilemedi")
    return {"status": "sent"}

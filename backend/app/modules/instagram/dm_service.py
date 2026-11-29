"""Instagram DM gönderme, alma ve akış yönetimi."""
import logging
import requests
from datetime import datetime, timezone
from app.core.config import settings
from app.db.supabase import get_supabase_client
from app.db.repositories.leads_repo import create_lead
from app.config.instagram_dm_flows import WELCOME_MESSAGE, FALLBACK_MESSAGE, FLOWS
from app.integrations.instagram.graph import graph_base

logger = logging.getLogger(__name__)

# ── Mesaj Gönder ──────────────────────────────────────────────

def send_instagram_message(recipient_id: str, text: str) -> bool:
    """Graph API üzerinden Instagram DM gönder."""
    if not settings.INSTAGRAM_DM_ENABLED:
        logger.info("[instagram] DM otomasyonu devre dışı; gönderim atlandı")
        return False

    account_id = settings.INSTAGRAM_BUSINESS_ACCOUNT_ID
    token = settings.META_ACCESS_TOKEN

    if not _within_24h_window(recipient_id):
        logger.warning("[instagram] 24 saat penceresi kapalı recipient=%s — manuel yanıt gerekli", recipient_id)
        return False

    try:
        resp = requests.post(
            f"{graph_base(token)}/{account_id}/messages",
            json={
                "recipient": {"id": recipient_id},
                "message": {"text": text},
            },
            params={"access_token": token},
            timeout=10,
        )
        data = resp.json()
        if "error" in data:
            logger.error(f"[instagram] mesaj gönderilemedi sender={recipient_id}: {data['error'].get('message')}")
            return False
        logger.info(f"[instagram] mesaj gönderildi → {recipient_id}")
        return True
    except Exception as e:
        logger.error(f"[instagram] send hatası: {e}")
        return False


# ── Veritabanı İşlemleri ──────────────────────────────────────

def _unified_session(instagram_user_id: str) -> dict:
    sb = get_supabase_client()
    found = sb.table("chat_sessions").select("*").eq("source", "instagram").eq("external_id", instagram_user_id).limit(1).execute().data or []
    if found:
        return found[0]
    created = sb.table("chat_sessions").insert({"source": "instagram", "external_id": instagram_user_id}).execute().data or []
    return created[0]


def _save_unified_message(instagram_user_id: str, role: str, content: str) -> None:
    try:
        sb = get_supabase_client()
        session = _unified_session(instagram_user_id)
        sb.table("chat_messages").insert({"session_id": session["id"], "role": role, "content": content}).execute()
        sb.table("chat_sessions").update({"last_message_at": datetime.now(timezone.utc).isoformat()}).eq("id", session["id"]).execute()
    except Exception as exc:
        logger.error("[instagram] unified chat kaydı başarısız: %s", exc)


def _within_24h_window(instagram_user_id: str) -> bool:
    try:
        sb = get_supabase_client()
        session = _unified_session(instagram_user_id)
        messages = sb.table("chat_messages").select("created_at").eq("session_id", session["id"]).eq("role", "user").order("created_at", desc=True).limit(1).execute().data or []
        if not messages:
            return False
        from app.integrations.instagram.messenger import within_reply_window
        return within_reply_window(datetime.fromisoformat(messages[0]["created_at"].replace("Z", "+00:00")))
    except Exception as exc:
        logger.error("[instagram] 24 saat pencere kontrolü başarısız: %s", exc)
        return False

def is_duplicate_message(message_id: str) -> bool:
    """Aynı message_id daha önce işlendi mi?"""
    try:
        supabase = get_supabase_client()
        resp = supabase.table("instagram_messages").select("id").eq("message_id", message_id).execute()
        return len(resp.data) > 0
    except Exception:
        return False


def save_message(message_id: str, sender_id: str, recipient_id: str,
                 message_text: str, direction: str, raw_payload: dict) -> None:
    try:
        supabase = get_supabase_client()
        supabase.table("instagram_messages").insert({
            "message_id": message_id,
            "sender_id": sender_id,
            "recipient_id": recipient_id,
            "message_text": message_text,
            "direction": direction,
            "raw_payload": raw_payload,
        }).execute()
    except Exception as e:
        logger.warning(f"[instagram] mesaj kaydedilemedi: {e}")


def get_or_create_conversation(instagram_user_id: str) -> dict:
    """Konuşma kaydını getir veya oluştur."""
    try:
        supabase = get_supabase_client()
        resp = supabase.table("instagram_conversations").select("*").eq("instagram_user_id", instagram_user_id).execute()
        if resp.data:
            return resp.data[0]
        # Yeni konuşma
        new_resp = supabase.table("instagram_conversations").insert({
            "instagram_user_id": instagram_user_id,
            "current_step": "init",
            "source": "instagram_dm",
        }).execute()
        return new_resp.data[0] if new_resp.data else {"current_step": "init"}
    except Exception as e:
        logger.warning(f"[instagram] konuşma alınamadı: {e}")
        return {"current_step": "init"}


def update_conversation(instagram_user_id: str, updates: dict) -> None:
    try:
        supabase = get_supabase_client()
        supabase.table("instagram_conversations").update(updates).eq("instagram_user_id", instagram_user_id).execute()
    except Exception as e:
        logger.warning(f"[instagram] konuşma güncellenemedi: {e}")


# ── CRM Lead Oluştur ──────────────────────────────────────────

def create_instagram_lead(sender_id: str, crm_status: str, crm_interest: str, message_text: str) -> str | None:
    try:
        lead = create_lead(
            name=f"Instagram DM",
            email="",
            phone=None,
            status=crm_status,
            source="instagram_dm",
            notes=f"İlgi: {crm_interest}\nInstagram ID: {sender_id}\nMesaj: {message_text}",
        )
        lead_id = lead["id"] if lead else None
        if lead_id:
            logger.info(f"[instagram] CRM lead oluşturuldu id={lead_id} interest={crm_interest}")
        return lead_id
    except Exception as e:
        logger.warning(f"[instagram] CRM lead oluşturulamadı: {e}")
        return None


# ── Akış Eşleştirme ──────────────────────────────────────────

def match_flow(text: str) -> dict | None:
    """Mesaj metnini flow kurallarıyla eşleştir."""
    normalized = text.strip().lower()
    for flow in FLOWS:
        for keyword in flow["keywords"]:
            if normalized == keyword or keyword in normalized:
                return flow
    return None


# ── Ana Gelen Mesaj İşleyici ──────────────────────────────────

def process_incoming_dm(
    sender_id: str,
    recipient_id: str,
    message_text: str,
    message_id: str,
    timestamp: int,
    raw_payload: dict,
    auto_reply: bool = True,
) -> None:
    """Gelen Instagram DM'i işle, cevap ver, DB'ye kaydet."""
    own_id = settings.INSTAGRAM_BUSINESS_ACCOUNT_ID

    # Bot kendi mesajına cevap vermesin
    if sender_id == own_id:
        logger.debug("[instagram] bot kendi mesajı, atlandı")
        return

    # Idempotency: aynı message_id tekrar gelirse işleme
    if is_duplicate_message(message_id):
        logger.info(f"[instagram] duplicate message_id={message_id}, atlandı")
        return

    logger.info(f"[instagram] DM alındı sender={sender_id} text='{message_text[:50]}'")

    # Mesajı kaydet (inbound)
    save_message(message_id, sender_id, recipient_id, message_text, "inbound", raw_payload)
    _save_unified_message(sender_id, "user", message_text)

    # Konuşma durumunu al
    conv = get_or_create_conversation(sender_id)
    current_step = conv.get("current_step", "init")
    # Her gelen mesaj konuşmayı listenin başına taşır (önceden yalnız bazı dallarda güncelleniyordu).
    update_conversation(sender_id, {"last_message_at": datetime.now(timezone.utc).isoformat()})

    # Metinsiz mesaj (fotoğraf, ses…) yalnızca kaydedilir; bot menü cevabı göndermez.
    if not auto_reply:
        return

    # Cevap belirle
    reply_text = None
    crm_status = None
    crm_interest = None

    if current_step == "init":
        # İlk mesaj → karşılama menüsü gönder
        reply_text = WELCOME_MESSAGE
        update_conversation(sender_id, {
            "current_step": "menu",
            "last_message_at": datetime.now(timezone.utc).isoformat(),
        })
    else:
        # Menüde veya devamında → flow eşleştir
        flow = match_flow(message_text)
        if flow:
            reply_text = flow["response"]
            crm_status = flow.get("crm_status")
            crm_interest = flow.get("crm_interest")
            update_conversation(sender_id, {
                "current_step": f"flow_{crm_interest or 'link'}",
                "interest": crm_interest,
                "last_message_at": datetime.now(timezone.utc).isoformat(),
            })
        else:
            reply_text = FALLBACK_MESSAGE

    # Cevap gönder
    if reply_text:
        ok = send_instagram_message(sender_id, reply_text)
        if ok:
            # Gönderilen mesajı da kaydet (outbound)
            save_message(
                message_id=f"out_{message_id}",
                sender_id=own_id,
                recipient_id=sender_id,
                message_text=reply_text,
                direction="outbound",
                raw_payload={},
            )
            _save_unified_message(sender_id, "assistant", reply_text)

    # CRM lead oluştur
    if crm_status and crm_interest:
        lead_id = create_instagram_lead(sender_id, crm_status, crm_interest, message_text)
        if lead_id:
            update_conversation(sender_id, {"crm_lead_id": lead_id})
            logger.info(f"[instagram] CRM lead created lead_id={lead_id}")

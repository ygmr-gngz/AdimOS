import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException

from app.db.supabase import get_supabase_client

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/queue")
def list_queue(status: str | None = None):
    query = get_supabase_client().table("publishing_queue").select("*").order("created_at", desc=True).limit(100)
    if status:
        query = query.eq("status", status)
    return query.execute().data or []


@router.post("/queue/{row_id}/publish-now")
def publish_now(row_id: str, background_tasks: BackgroundTasks):
    """Slot beklemeden hemen yayınla / hatalı kaydı yeniden dene.

    Reels işlenmesi dakikalar sürebildiği için yayın arka planda yürür;
    sonuç (yayınlandı / hata metni) kuyruk listesinde görünür.
    """
    from app.modules.publishing.service import publish_now as _publish_now
    rows = get_supabase_client().table("publishing_queue").select("id,status").eq("id", row_id).execute().data or []
    if not rows:
        raise HTTPException(404, "Kuyruk kaydı bulunamadı")
    if rows[0]["status"] not in ("pending", "scheduled", "failed"):
        raise HTTPException(409, f"Bu kayıt şu an yayınlanamaz (durum: {rows[0]['status']})")
    background_tasks.add_task(_safe_publish_now, _publish_now, row_id)
    return {"id": row_id, "status": "publishing"}


def _safe_publish_now(fn, row_id: str) -> None:
    try:
        fn(row_id)
    except Exception:
        logger.exception("[publishing] hemen yayınla başarısız id=%s", row_id)


@router.post("/queue/{row_id}/cancel")
def cancel(row_id: str):
    from app.modules.publishing.service import cancel as _cancel
    try:
        return _cancel(row_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

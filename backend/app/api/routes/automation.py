from fastapi import APIRouter, BackgroundTasks, HTTPException
from app.modules.automation.service import get_scheduled_jobs, get_workflows, trigger_workflow

router = APIRouter()


@router.get("/jobs")
def list_jobs():
    return get_scheduled_jobs()


@router.get("/workflows")
def list_workflows():
    return get_workflows()


@router.post("/workflows/{workflow_id}/run")
def run_workflow(workflow_id: str):
    return trigger_workflow(workflow_id)


# ── Otomatik konu önerileri (sistem seçer, kullanıcı onaylar) ─────────

# Video sihirbazının varsayılanlarıyla aynı (frontend video/page.tsx).
_DEFAULTS = {
    "reels_short": {"minutes": 1, "seconds": 60},
    "soru_cozum": {"minutes": 8, "seconds": 8 * 60},
    "motivasyon": {"minutes": None, "seconds": 45},
}


@router.get("/suggestions")
def list_topic_suggestions(status: str | None = "pending"):
    from app.modules.automation.topic_planner import list_suggestions
    return list_suggestions(status)


@router.post("/suggestions/generate")
def generate_topic_suggestions():
    from app.modules.automation.topic_planner import generate_suggestions
    return {"created": generate_suggestions()}


@router.post("/suggestions/{suggestion_id}/approve")
def approve_topic_suggestion(suggestion_id: str, background_tasks: BackgroundTasks):
    """Onay → video üretimi başlar. Video hazır olunca yayın için ayrıca onay istenir."""
    from app.modules.automation.topic_planner import get_suggestion, decide
    from app.api.routes.video import CreateVideoPayload, create_video_job

    item = get_suggestion(suggestion_id)
    if not item:
        raise HTTPException(404, "Öneri bulunamadı")
    if item["status"] != "pending":
        raise HTTPException(409, f"Bu öneri zaten işlenmiş (durum: {item['status']})")

    kind = item["type"]
    if kind not in _DEFAULTS:
        raise HTTPException(422, f"Desteklenmeyen öneri türü: {kind}")
    payload = CreateVideoPayload(
        type=kind,
        title=item["title"],
        lesson_name=item.get("lesson_name") if kind == "soru_cozum" else None,
        topic=item["topic"],
        format=item.get("format") or "9:16",
        target_duration_minutes=_DEFAULTS[kind]["minutes"],
        requested_duration_seconds=_DEFAULTS[kind]["seconds"],
        reel_mode="animated_illustration" if kind == "reels_short" else "standard",
        duration_tolerance_seconds=8,
        content_track=item.get("content_track") or "ogrenci",
    )
    job = create_video_job(payload, background_tasks)  # 409/422 olduğu gibi kullanıcıya döner
    decide(suggestion_id, "approved", job_id=job["id"])
    return {"suggestion_id": suggestion_id, "status": "approved", "job_id": job["id"]}


@router.post("/suggestions/{suggestion_id}/reject")
def reject_topic_suggestion(suggestion_id: str):
    from app.modules.automation.topic_planner import decide
    item = decide(suggestion_id, "rejected")
    if not item:
        raise HTTPException(409, "Öneri bulunamadı ya da zaten işlenmiş")
    return item

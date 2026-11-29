"""Facebook Sayfası yayını — yayın kuyruğu satırını Sayfa'ya gönderir.

Sayfa erişim tokenı (EAA…, pages_manage_posts izinli) gerekir. Instagram Login
tokenları (IGAA…) Facebook Sayfasına yazamaz; bu durumda açık hata verilir.
"""
import json

import requests

from app.core.config import settings


def _credentials() -> tuple[str, str]:
    token = settings.FACEBOOK_PAGE_ACCESS_TOKEN or settings.META_ACCESS_TOKEN
    page_id = settings.FACEBOOK_PAGE_ID
    if not token or not page_id:
        raise RuntimeError("facebook_credentials_missing")
    if token.startswith("IG"):
        raise RuntimeError("facebook_page_token_required")
    return token, page_id


def _post(host: str, path: str, data: dict) -> dict:
    url = f"https://{host}/{settings.META_GRAPH_API_VERSION}/{path}"
    response = requests.post(url, data=data, timeout=120)
    payload = response.json()
    if not response.ok or payload.get("error"):
        raise RuntimeError(f"facebook_api_error: {payload.get('error', payload)}")
    return payload


def publish_queue_item(row: dict) -> str:
    token, page_id = _credentials()
    assets = row["asset_urls"]
    package = row.get("publish_package") or {}
    caption = str(package.get("caption") or package.get("description") or "")

    if row["content_type"] == "video":
        result = _post("graph-video.facebook.com", f"{page_id}/videos", {
            "file_url": assets[0], "description": caption, "access_token": token,
        })
        return str(result["id"])

    if len(assets) == 1:
        result = _post("graph.facebook.com", f"{page_id}/photos", {
            "url": assets[0], "caption": caption, "access_token": token,
        })
        return str(result.get("post_id") or result["id"])

    photo_ids = [
        _post("graph.facebook.com", f"{page_id}/photos", {
            "url": url, "published": "false", "access_token": token,
        })["id"]
        for url in assets
    ]
    data = {"message": caption, "access_token": token}
    for index, photo_id in enumerate(photo_ids):
        data[f"attached_media[{index}]"] = json.dumps({"media_fbid": str(photo_id)})
    return str(_post("graph.facebook.com", f"{page_id}/feed", data)["id"])

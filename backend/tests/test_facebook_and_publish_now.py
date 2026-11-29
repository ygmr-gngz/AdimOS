from datetime import datetime, timezone

import pytest

from app.integrations.facebook import publisher as fb
from app.modules.publishing import service


class _Resp:
    ok = True
    def __init__(self, payload): self._p = payload
    def json(self): return self._p


@pytest.fixture
def fb_calls(monkeypatch):
    calls = []
    def fake_post(url, data, timeout):
        calls.append((url, data))
        return _Resp({"id": f"id{len(calls)}"})
    monkeypatch.setattr(fb.requests, "post", fake_post)
    monkeypatch.setattr(fb.settings, "FACEBOOK_PAGE_ID", "PAGE")
    monkeypatch.setattr(fb.settings, "FACEBOOK_PAGE_ACCESS_TOKEN", "EAAtoken")
    return calls


def test_facebook_video_uses_video_host(fb_calls) -> None:
    out = fb.publish_queue_item({"content_type": "video", "asset_urls": ["https://x/v.mp4"], "publish_package": {"caption": "c"}})
    assert out == "id1"
    url, data = fb_calls[0]
    assert url.startswith("https://graph-video.facebook.com/") and url.endswith("/PAGE/videos")
    assert data["file_url"] == "https://x/v.mp4" and data["description"] == "c"


def test_facebook_carousel_uploads_unpublished_then_feed(fb_calls) -> None:
    fb.publish_queue_item({"content_type": "carousel", "asset_urls": ["a", "b"], "publish_package": {}})
    assert [c[0].rsplit("/", 1)[1] for c in fb_calls] == ["photos", "photos", "feed"]
    assert fb_calls[0][1]["published"] == "false"
    assert fb_calls[2][1]["attached_media[1]"] == '{"media_fbid": "id2"}'


def test_instagram_login_token_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(fb.settings, "FACEBOOK_PAGE_ID", "PAGE")
    monkeypatch.setattr(fb.settings, "FACEBOOK_PAGE_ACCESS_TOKEN", "")
    monkeypatch.setattr(fb.settings, "META_ACCESS_TOKEN", "IGAAtoken")
    with pytest.raises(RuntimeError, match="facebook_page_token_required"):
        fb.publish_queue_item({"content_type": "video", "asset_urls": ["u"], "publish_package": {}})


def test_targets_include_facebook_when_selected() -> None:
    job = {"video_url": "v", "publish_package": {"card_stills": ["a", "b"]}}
    rows = service._targets(job, {"facebook_video": True, "facebook_post": True})
    assert [(r["platform"], r["content_type"]) for r in rows] == [("facebook_video", "video"), ("facebook_post", "carousel")]


class _Query:
    def __init__(self, table): self.t = table; self.filters = {}; self.patch = None
    def update(self, patch): self.patch = patch; return self
    def eq(self, k, v): self.filters[k] = v; return self
    def execute(self):
        row = self.t.row
        if any(row.get(k) != v for k, v in self.filters.items()):
            return type("R", (), {"data": []})()
        row.update(self.patch)
        return type("R", (), {"data": [dict(row)]})()


class _SB:
    def __init__(self, row): self.row = row
    def table(self, _name): return _Query(self)


def test_process_row_records_error_and_keeps_retrying(monkeypatch) -> None:
    row = {"id": "1", "status": "scheduled", "attempt_count": 0, "platform": "instagram_reels"}
    monkeypatch.setattr(service, "_publish", lambda r: (_ for _ in ()).throw(RuntimeError("instagram_credentials_missing")))
    out = service._process_row(_SB(row), dict(row), datetime(2026, 11, 29, tzinfo=timezone.utc), "scheduled")
    assert out["status"] == "scheduled" and out["attempt_count"] == 1
    assert "instagram_credentials_missing" in out["last_error"]


def test_process_row_skips_when_already_claimed(monkeypatch) -> None:
    row = {"id": "1", "status": "publishing"}
    monkeypatch.setattr(service, "_publish", lambda r: "x")
    assert service._process_row(_SB(row), {"id": "1"}, datetime.now(timezone.utc), "scheduled") is None

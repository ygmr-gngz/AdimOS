from app.api.routes import meta_webhook as mw


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(mw, "process_incoming_dm", lambda **kw: calls.append(kw))
    return calls


def test_text_message_gets_auto_reply(monkeypatch) -> None:
    calls = _capture(monkeypatch)
    mw._handle_messaging_event({"sender": {"id": "u1"}, "recipient": {"id": "me"}, "message": {"mid": "m1", "text": "merhaba"}})
    assert calls[0]["message_text"] == "merhaba" and calls[0]["auto_reply"] is True


def test_attachment_only_message_is_recorded_without_reply(monkeypatch) -> None:
    calls = _capture(monkeypatch)
    mw._handle_messaging_event({"sender": {"id": "u1"}, "recipient": {"id": "me"}, "message": {
        "mid": "m2", "attachments": [{"type": "audio", "payload": {"url": "https://x/a.mp4"}}, {"type": "image"}],
    }})
    assert calls[0]["message_text"] == "[Ses mesajı] https://x/a.mp4\n[Fotoğraf]"
    assert calls[0]["auto_reply"] is False


def test_echo_and_empty_events_are_ignored(monkeypatch) -> None:
    calls = _capture(monkeypatch)
    mw._handle_messaging_event({"sender": {"id": "me"}, "message": {"mid": "m3", "text": "bizim cevap", "is_echo": True}})
    mw._handle_messaging_event({"sender": {"id": "u1"}, "read": {"mid": "m1"}})
    assert calls == []

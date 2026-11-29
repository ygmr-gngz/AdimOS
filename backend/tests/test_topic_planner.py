from datetime import date

from app.modules.automation.topic_planner import build_suggestions

SGS = [("Finansal Muhasebe", "Kasa Hesabı", 12), ("Vergi Hukuku", "KDV", 9), ("Denetim", "Risk", 4)]
BANK = [{"title": "Program bozuldu"}, {"title": "Deneme kötü geçti"}]


def test_daily_mix_picks_most_frequent_sgs_topics_first() -> None:
    rows = build_suggestions(date(2026, 11, 29), SGS, BANK, set())
    assert [r["type"] for r in rows] == ["reels_short", "soru_cozum", "motivasyon"]
    assert rows[0]["topic"] == "Kasa Hesabı" and rows[0]["format"] == "9:16"
    assert rows[1]["topic"] == "KDV" and rows[1]["lesson_name"] == "Vergi Hukuku"
    assert rows[2]["topic"] in {b["title"] for b in BANK}


def test_recently_used_topics_are_skipped() -> None:
    rows = build_suggestions(date(2026, 11, 29), SGS, BANK, {"kasa hesabı", "program bozuldu"})
    assert [r["topic"] for r in rows] == ["KDV", "Risk", "Deneme kötü geçti"]


def test_same_day_is_deterministic() -> None:
    day = date(2026, 11, 29)
    assert build_suggestions(day, SGS, BANK, set()) == build_suggestions(day, SGS, BANK, set())


def test_without_sgs_data_falls_back_to_motivation_only() -> None:
    rows = build_suggestions(date(2026, 11, 29), [], BANK, set())
    assert rows and all(r["type"] == "motivasyon" for r in rows)
    assert len({r["topic"] for r in rows}) == len(rows)

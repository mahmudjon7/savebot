from app.services import audio_links


def test_token_roundtrip_and_short_callback():
    t = audio_links.remember("https://www.youtube.com/watch?v=abc")
    assert audio_links.recall(t) == "https://www.youtube.com/watch?v=abc"
    assert len(("aud:" + t).encode()) <= 64
    assert audio_links.recall("nope") is None


def test_store_is_bounded(monkeypatch):
    monkeypatch.setattr(audio_links, "MAX_ITEMS", 3)
    audio_links._links.clear()
    toks = [audio_links.remember(f"u{i}") for i in range(5)]
    assert len(audio_links._links) == 3
    assert audio_links.recall(toks[0]) is None and audio_links.recall(toks[-1]) == "u4"

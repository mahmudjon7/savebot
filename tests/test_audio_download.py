"""download_audio: blocked content and too-long tracks are refused BEFORE any download."""
import pytest

from app.services import downloader
from app.services.content_filter import ContentFilter


class FakeYDL:
    info = {}
    downloaded = False

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True):
        if self.opts["match_filter"](FakeYDL.info) is None:
            FakeYDL.downloaded = True
        return FakeYDL.info


@pytest.fixture(autouse=True)
def fake_ydl(monkeypatch):
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    FakeYDL.downloaded = False


def test_miyagi_audio_blocked_before_download(tmp_path):
    FakeYDL.info = {"title": "song", "artist": "MiyaGi", "duration": 200}
    with pytest.raises(downloader.ContentBlockedError):
        downloader._sync_download_audio("u", str(tmp_path), 50, 1200, 60, content_check=ContentFilter().check_info)
    assert not FakeYDL.downloaded


def test_age_restricted_audio_blocked(tmp_path):
    FakeYDL.info = {"title": "x", "age_limit": 18, "duration": 100}
    with pytest.raises(downloader.ContentBlockedError):
        downloader._sync_download_audio("u", str(tmp_path), 50, 1200, 60, content_check=ContentFilter().check_info)
    assert not FakeYDL.downloaded


def test_too_long_audio_refused_before_download(tmp_path):
    FakeYDL.info = {"title": "podcast", "duration": 5000}
    with pytest.raises(downloader.VideoTooLongError):
        downloader._sync_download_audio("u", str(tmp_path), 50, 1200, 60, content_check=ContentFilter().check_info)
    assert not FakeYDL.downloaded


def test_ok_audio_returns_mp3(tmp_path):
    FakeYDL.info = {"title": "Shahzoda - Hayot", "artist": "Shahzoda", "track": "Hayot", "duration": 210}
    (tmp_path / "abc.mp3").write_bytes(b"ID3" + b"0" * 100)
    r = downloader._sync_download_audio("u", str(tmp_path), 50, 1200, 60, content_check=ContentFilter().check_info)
    assert r.file_path.endswith("abc.mp3") and r.title == "Hayot" and r.performer == "Shahzoda"
    assert FakeYDL.downloaded


class FakeSearchYDL:
    entries = []
    queries = []

    def __init__(self, opts):
        assert opts.get("skip_download") and opts.get("extract_flat")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, q, download=True):
        assert download is False
        FakeSearchYDL.queries.append(q)
        return {"entries": FakeSearchYDL.entries}


def test_search_hides_blocked_long_and_live(monkeypatch):
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeSearchYDL)
    FakeSearchYDL.entries = [
        {"id": "a1", "title": "Shahzoda - Hayot", "channel": "Shahzoda", "duration": 230},
        {"id": "b2", "title": "MiyaGi - Kosandra", "duration": 200},
        {"id": "c3", "title": "Amazing Grace (hymn)", "duration": 240},
        {"id": "d4", "title": "3 soatlik mix", "duration": 3 * 3600},
        {"id": "e5", "title": "Jonli efir", "live_status": "is_live"},
        {"id": "f6", "title": "Yulduz Usmonova - Dunyo", "duration": 280},
        None,
    ]
    hits = downloader._sync_search_audio("hayot", 5, 1200, ContentFilter().check_info)
    assert [h.url[-2:] for h in hits] == ["a1", "f6"]
    assert hits[0].url == "https://www.youtube.com/watch?v=a1" and hits[0].duration == 230
    assert FakeSearchYDL.queries[-1] == "ytsearch15:hayot"


def test_search_respects_limit(monkeypatch):
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeSearchYDL)
    FakeSearchYDL.entries = [{"id": f"x{i}", "title": f"Qo'shiq {i}", "duration": 100} for i in range(20)]
    assert len(downloader._sync_search_audio("q", 5, 1200, ContentFilter().check_info)) == 5


def test_no_music_icon_or_word_in_texts():
    from app import texts
    assert "🎵" not in texts.AUDIO_BTN and "usiq" not in texts.AUDIO_BTN.lower()
    assert texts.AUDIO_BTN == "Audioni yuklab olish"
    assert "🎵" not in texts.STATUS_AUDIO

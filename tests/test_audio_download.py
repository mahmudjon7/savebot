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

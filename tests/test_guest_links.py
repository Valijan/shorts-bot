"""Ссылки гостя: только известные видеосайты, лимит пачки."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import guest  # noqa: E402


def test_video_sites_allowed():
    for u in ("https://youtu.be/abc123", "https://www.youtube.com/watch?v=abc", "https://m.youtube.com/shorts/x",
              "https://vt.tiktok.com/ZS123/", "http://vk.com/video1_2", "https://www.instagram.com/reel/abc/"):
        assert guest.url_allowed(u), u


def test_other_addresses_refused():
    for u in ("http://192.168.1.1/", "http://router.local/", "http://localhost:8080/x", "http://127.0.0.1/",
              "https://youtube.com:8443/watch?v=a", "https://user@youtube.com/watch?v=a",
              "https://youtube.com.evil.io/watch?v=a", "https://notyoutube.com/x", "file:///etc/passwd",
              "ftp://youtube.com/x", "https://[::1]/", "https://example.com/video.mp4",
              "https://192.168.1.1\\.youtube.com/x", "https://xn--e1aybc.youtube.com%2f@evil/x"):
        assert not guest.url_allowed(u), u


def test_bad_urls_names_the_wrong_one():
    assert guest.bad_urls(["https://youtu.be/a", "http://10.0.0.5/x"]) == ["http://10.0.0.5/x"]


def test_take_for_guest_caps_batch():
    urls = [f"https://youtu.be/{i}" for i in range(10)]
    take, skip = guest.take_for_guest(urls, 0)
    assert len(take) == guest.MAX_JOBS and len(skip) == 10 - guest.MAX_JOBS
    take, skip = guest.take_for_guest(urls, guest.MAX_JOBS)
    assert take == [] and len(skip) == 10

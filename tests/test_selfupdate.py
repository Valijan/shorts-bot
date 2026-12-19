from app import selfupdate


def test_green_sha_skips_failed(monkeypatch):
    runs = {"a1": [{"status": "completed", "conclusion": "failure"}],
            "b2": [{"status": "completed", "conclusion": "success"}]}

    def get(url):
        if "/check-runs" in url:
            return {"check_runs": runs[url.split("/commits/")[1].split("/")[0]]}
        return [{"sha": "a1"}, {"sha": "b2"}]
    monkeypatch.setattr(selfupdate, "_get", get)
    assert selfupdate.green_sha() == "b2"


def test_green_sha_none_when_pending(monkeypatch):
    monkeypatch.setattr(selfupdate, "_get", lambda url: {"check_runs": [{"status": "in_progress", "conclusion": None}]}
                        if "/check-runs" in url else [{"sha": "a1"}])
    assert selfupdate.green_sha() == ""


def test_all_skipped_is_not_green():
    assert not selfupdate.is_green([{"status": "completed", "conclusion": "skipped"}])
    assert not selfupdate.is_green([])
    assert selfupdate.is_green([{"status": "completed", "conclusion": "success"},
                                {"status": "completed", "conclusion": "skipped"}])
    assert not selfupdate.is_green([{"status": "completed", "conclusion": "success"},
                                    {"status": "completed", "conclusion": "failure"}])

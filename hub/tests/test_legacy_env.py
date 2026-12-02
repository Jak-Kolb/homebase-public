import os

import homebase


def test_old_study_hub_names_still_work(monkeypatch):
    monkeypatch.setenv("STUDY_HUB_PORT", "9123")
    monkeypatch.delenv("HOMEBASE_PORT", raising=False)
    homebase._accept_legacy_env()
    assert os.environ["HOMEBASE_PORT"] == "9123"


def test_new_name_wins_over_old(monkeypatch):
    monkeypatch.setenv("STUDY_HUB_PORT", "9123")
    monkeypatch.setenv("HOMEBASE_PORT", "8000")
    homebase._accept_legacy_env()
    assert os.environ["HOMEBASE_PORT"] == "8000"

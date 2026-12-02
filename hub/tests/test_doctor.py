from dataclasses import replace

from homebase import doctor, envfile
from homebase.auth import Auth
from homebase.db import Database


def test_envfile_parses_and_never_overrides(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\nHOMEBASE_PORT=9001\nexport HOMEBASE_LLM_MODEL="llama3.2"\nHOMEBASE_BIND=0.0.0.0\n')
    monkeypatch.setenv("HOMEBASE_ENV_FILE", str(env))
    monkeypatch.setenv("HOMEBASE_BIND", "127.0.0.1")
    monkeypatch.delenv("HOMEBASE_PORT", raising=False)
    monkeypatch.delenv("HOMEBASE_LLM_MODEL", raising=False)
    assert envfile.load() == env
    import os

    assert os.environ["HOMEBASE_PORT"] == "9001" and os.environ["HOMEBASE_LLM_MODEL"] == "llama3.2"
    assert os.environ["HOMEBASE_BIND"] == "127.0.0.1"  # the environment wins


def test_doctor_flags_missing_owner_and_model(config):
    cfg = replace(config, llm_url="", llm_model="")
    checks = {c.name: c for c in doctor.run(cfg, offline=True)}
    assert checks["owner account"].status == doctor.FAIL and "create-owner" in checks["owner account"].fix
    assert checks["model"].status == doctor.WARN and "HOMEBASE_LLM_URL" in checks["model"].fix
    assert checks["network"].status == doctor.OK
    db = Database(cfg.db_path)
    Auth(db, cfg).create_owner("owner", "a long enough password")
    db.close()
    assert {c.name: c for c in doctor.run(cfg, offline=True)}["owner account"].status == doctor.OK


def test_doctor_warns_on_windows_drive_and_open_binding(config):
    from pathlib import Path

    cfg = replace(config, data_dir=Path("/mnt/c/Users/someone/homebase"), bind_host="0.0.0.0")
    assert doctor.check_data_dir(cfg).status == doctor.WARN
    assert doctor.check_binding(cfg).status == doctor.WARN

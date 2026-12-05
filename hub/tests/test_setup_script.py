"""./setup without questions: flags drive it, and a fake uv records what it would run."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

FAKE_UV = """#!/usr/bin/env bash
# Records each call; `run ... homebase create-owner ... --password-stdin` also records the password.
printf '%s\\n' "$*" >> "$UV_LOG"
if [[ " $* " == *" create-owner "* && " $* " == *" --password-stdin "* ]]; then
  IFS= read -r pw; printf 'password:%s\\n' "$pw" >> "$UV_LOG"
fi
if [[ " $* " == *" service on "* && -n ${FAIL_SERVICE:-} ]]; then exit 1; fi
exit 0
"""


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    root = tmp_path / "homebase"
    (root / "hub").mkdir(parents=True)
    shutil.copy(REPO / "setup", root / "setup")
    return root


def run(clone: Path, tmp_path: Path, *args: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    uv = bin_dir / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(uv.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    full_env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "UV_LOG": str(tmp_path / "uv.log"),
                **env}
    return subprocess.run(["bash", str(clone / "setup"), *args], input=stdin, capture_output=True, text=True,
                          env=full_env, timeout=60, check=False)


def calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "uv.log"
    return log.read_text().splitlines() if log.exists() else []


def test_yes_with_flags_sets_up_without_asking(clone, tmp_path):
    password = tmp_path / "pw"
    password.write_text("a-long-fixture-password\n")
    res = run(clone, tmp_path, "--yes", "--data-dir", str(tmp_path / "data"), "--owner", "alice",
              "--password-file", str(password), "--model", "ollama:llama3.2", "--service", "off", "--no-start")
    assert res.returncode == 0, res.stderr
    env = (clone / ".env").read_text()
    assert f"HOMEBASE_DATA_DIR={tmp_path / 'data'}" in env
    assert "HOMEBASE_LLM_URL=http://127.0.0.1:11434/v1/chat/completions" in env
    assert "HOMEBASE_LLM_MODEL=llama3.2" in env and "HOMEBASE_BIND=127.0.0.1" in env
    assert stat.S_IMODE((clone / ".env").stat().st_mode) == 0o600
    log = calls(tmp_path)
    assert log[0] == "sync --quiet"
    assert "run --quiet homebase create-owner alice --password-stdin" in log
    assert "password:a-long-fixture-password" in log
    assert "run --quiet homebase doctor" in log
    assert "run --quiet homebase autoupdate notify" in log  # the default: check daily, never install
    assert not any(" service " in f" {c} " for c in log)
    assert "Start homebase with" in res.stdout


def test_service_on_is_the_default_with_yes_and_never_asks_about_linger(clone, tmp_path):
    password = tmp_path / "pw"
    password.write_text("a-long-fixture-password\n")
    res = run(clone, tmp_path, "-y", "--password-file", str(password), "--autoupdate", "on")
    assert res.returncode == 0, res.stderr
    log = calls(tmp_path)
    assert "run --quiet homebase service on --linger no" in log
    assert "run --quiet homebase autoupdate on" in log
    assert "homebase is running: open http://127.0.0.1:8080/" in res.stdout
    assert "Skipping model setup" in res.stdout
    assert f"HOMEBASE_DATA_DIR={tmp_path / 'home' / '.local/share/homebase'}" in (clone / ".env").read_text()


def test_when_the_service_cant_start_it_says_so(clone, tmp_path):
    password = tmp_path / "pw"
    password.write_text("a-long-fixture-password\n")
    res = run(clone, tmp_path, "--yes", "--password-file", str(password), "--linger", "yes", "--no-start",
              FAIL_SERVICE="1")
    assert res.returncode == 0, res.stderr
    assert "run --quiet homebase service on --linger yes" in calls(tmp_path)
    assert "homebase runs in a terminal instead" in res.stdout and "Start homebase with" in res.stdout


def test_an_openai_compatible_url_and_key_file(clone, tmp_path):
    password, key = tmp_path / "pw", tmp_path / "key"
    password.write_text("a-long-fixture-password\n")
    key.write_text("sk-fixture-not-a-real-key\n")
    res = run(clone, tmp_path, "--yes", "--password-file", str(password), "--model", "url",
              "--llm-url", "https://api.example.com/v1/chat/completions", "--llm-model", "m-1",
              "--llm-key-file", str(key), "--service", "off", "--no-start")
    assert res.returncode == 0, res.stderr
    saved = tmp_path / "home" / ".config" / "homebase" / "llm_api_key"
    assert saved.read_text() == "sk-fixture-not-a-real-key\n" and stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert "sk-fixture" not in res.stdout + res.stderr
    env = (clone / ".env").read_text()
    assert "HOMEBASE_LLM_URL=https://api.example.com/v1/chat/completions" in env and "HOMEBASE_LLM_MODEL=m-1" in env


def test_an_existing_env_is_kept(clone, tmp_path):
    (clone / ".env").write_text("HOMEBASE_PORT=9123\n")
    res = run(clone, tmp_path, "--yes", "--service", "off", "--no-start")
    assert res.returncode == 0, res.stderr
    assert (clone / ".env").read_text() == "HOMEBASE_PORT=9123\n"
    assert not any("create-owner" in c for c in calls(tmp_path))


def test_mistakes_stop_before_anything_happens(clone, tmp_path):
    for args, message in ((["--bogus"], "unknown option"), (["--service", "maybe"], "--service is on or off"),
                          (["--autoupdate", "daily"], "--autoupdate is off, notify or on"),
                          (["--owner"], "--owner needs a value"),
                          (["--password-file", str(tmp_path / "missing")], "can't read")):
        res = run(clone, tmp_path, *args)
        assert res.returncode == 2 and message in res.stderr
    assert calls(tmp_path) == [] and not (clone / ".env").exists()
    # --yes with no terminal and no password file can't ask for the password.
    res = run(clone, tmp_path, "--yes", "--service", "off")
    assert res.returncode == 2 and "--password-file" in res.stderr


def test_help_lists_every_option():
    res = subprocess.run(["bash", str(REPO / "setup"), "--help"], capture_output=True, text=True, check=False,
                         env={**os.environ})
    for option in ("--yes", "--data-dir", "--owner", "--password-file", "--model", "--skip-model", "--llm-url",
                   "--llm-model", "--llm-key-file", "--service", "--linger", "--autoupdate", "--no-start"):
        assert option in res.stdout

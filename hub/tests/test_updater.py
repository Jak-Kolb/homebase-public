"""homebase update / autoupdate against real git repos in tmp_path; the service, uv and /health are faked."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from homebase import updater
from homebase.updater import Machine, UpdateError

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def sh(*args, cwd):
    import os

    return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **ENV}, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, text: str, tag: str | None = None) -> str:
    (repo / name).write_text(text)
    sh("add", name, cwd=repo)
    sh("commit", "-q", "-m", f"change {name}", cwd=repo)
    if tag:
        sh("tag", tag, cwd=repo)
    sh("push", "-q", "--tags", "origin", "HEAD:main", cwd=repo)
    return sh("rev-parse", "HEAD", cwd=repo)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    dev = tmp_path / "dev"
    sh("clone", "-q", str(origin), str(dev), cwd=tmp_path)
    sh("checkout", "-q", "-b", "main", cwd=dev)
    (dev / "hub").mkdir()
    first = commit(dev, "hub/app.txt", "v0.1.0\n", tag="v0.1.0")
    user = tmp_path / "user"
    sh("clone", "-q", str(origin), str(user), cwd=tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    db = data / "hub.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE notes (body TEXT)")
        conn.execute("INSERT INTO notes VALUES ('keep me')")
    return dev, user, data, db, first


def machine(user: Path, *, healthy=True, running=True, fail_sync=False, migrate=None) -> Machine:
    state = {"running": running}
    calls: list[str] = []

    def sync():
        calls.append("sync")
        if fail_sync == "always" or (fail_sync and calls.count("sync") == 1):
            raise UpdateError("uv sync failed: boom")

    def stop():
        calls.append("stop")
        state["running"] = False

    def start():
        calls.append("start")
        state["running"] = True

    def health():
        calls.append("health")
        return healthy if isinstance(healthy, bool) else healthy(calls)

    m = Machine(root=user, sync=sync, migrate=migrate or (lambda: calls.append("migrate")),
                unit_active=lambda: state["running"], stop=stop, start=start, healthy=health, say=lambda s: None)
    m.log = calls
    return m


def head(repo: Path) -> str:
    return sh("rev-parse", "HEAD", cwd=repo)


def test_tags_channel_picks_the_highest_release_not_main(repos):
    dev, user, data, _, _ = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    v010 = sh("rev-parse", "v0.1.0", cwd=dev)
    commit(dev, "hub/app.txt", "v0.10.0\n", tag="v0.10.0")
    v0100 = head(dev)
    commit(dev, "hub/app.txt", "unreleased work\n")
    status = updater.check(user, data, "tags")
    assert status["available"] and status["latest_label"] == "v0.10.0" and status["latest"] == v0100
    assert status["current"] == v010
    assert updater.check(user, data, "main")["latest"] == head(dev)
    assert "is available" in updater.notice(data)


def test_update_backs_up_moves_syncs_migrates_restarts(repos):
    dev, user, data, db, first = repos
    target = commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    m = machine(user)
    assert updater.update(m, data, db, "tags") == 0
    assert head(user) == target and (user / "hub" / "app.txt").read_text() == "v0.2.0\n"
    assert m.log == ["stop", "sync", "migrate", "start", "health"]
    backups = list((data / "backups").glob("hub-*.db"))
    assert len(backups) == 1 and oct(backups[0].stat().st_mode & 0o777) == "0o600"
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT body FROM notes").fetchall() == [("keep me",)]
    status = updater.read_status(data)
    assert not status["available"] and status["previous"]["commit"] == first and updater.notice(data) == ""
    assert updater.update(machine(user), data, db, "tags") == 0  # already current: nothing happens


def test_failed_health_check_rolls_back_code_and_database(repos):
    dev, user, data, db, first = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")

    def migrate():
        with sqlite3.connect(db) as conn:
            conn.execute("ALTER TABLE notes ADD COLUMN broken TEXT")
            conn.execute("DELETE FROM notes")

    # The new version never answers; the restored old one does.
    m = machine(user, migrate=migrate, healthy=lambda calls: calls.count("health") > 1)
    assert updater.update(m, data, db, "tags") == 1
    assert head(user) == first and (user / "hub" / "app.txt").read_text() == "v0.1.0\n"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM notes").fetchall() == [("keep me",)]  # the column is gone too
    assert m.log == ["stop", "sync", "start", "health", "stop", "sync", "start", "health"]
    assert "rolled back" in updater.notice(data)


def test_failed_sync_rolls_back_without_starting_a_stopped_service(repos):
    dev, user, data, db, first = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    m = machine(user, running=False, fail_sync=True)
    assert updater.update(m, data, db, "tags") == 1
    assert head(user) == first and "start" not in m.log


def test_a_rollback_that_cannot_finish_says_so(repos):
    dev, user, data, db, first = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    said = []
    m = machine(user, fail_sync="always")
    m.say = said.append
    assert updater.update(m, data, db, "tags") == 2
    assert head(user) == first  # the code still went back
    assert any("ROLLBACK INCOMPLETE" in line and "dependencies" in line for line in said)


def test_refuses_local_edits_and_local_commits(repos):
    dev, user, data, db, _ = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    (user / "hub" / "app.txt").write_text("my edit\n")
    with pytest.raises(UpdateError, match="local changes"):
        updater.update(machine(user), data, db, "tags")
    sh("commit", "-q", "-am", "my own commit", cwd=user)
    assert updater.update(machine(user), data, db, "tags") == 0
    assert "own commits" in updater.read_status(data)["note"]
    (user / ".env").write_text("SECRET=1\n")  # untracked files never block or get touched
    assert updater.check(user, data, "tags")["available"] is False


def test_untracked_config_and_data_survive_an_update(repos):
    dev, user, data, db, _ = repos
    (user / ".env").write_text("HOMEBASE_PORT=9000\n")
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    assert updater.update(machine(user), data, db, "tags") == 0
    assert (user / ".env").read_text() == "HOMEBASE_PORT=9000\n"


def test_rollback_command_restores_previous_version_and_database(repos):
    dev, user, data, db, first = repos
    commit(dev, "hub/app.txt", "v0.2.0\n", tag="v0.2.0")
    assert updater.update(machine(user), data, db, "tags") == 0
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM notes")
    assert updater.rollback(machine(user), data, db) == 0
    assert head(user) == first
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT body FROM notes").fetchall() == [("keep me",)]
    with pytest.raises(UpdateError, match="nothing to roll back"):
        updater.rollback(machine(user), data, db)


def test_no_releases_and_not_a_clone_and_docker(repos, tmp_path, monkeypatch):
    dev, user, data, db, _ = repos
    sh("push", "-q", "origin", "--delete", "v0.1.0", cwd=dev)
    sh("tag", "-d", "v0.1.0", cwd=user)
    assert "no releases" in updater.check(user, data, "tags")["note"]
    archive = tmp_path / "release" / "hub"
    archive.mkdir(parents=True)
    with pytest.raises(UpdateError, match="not a git clone"):
        updater.find_clone(archive)
    monkeypatch.setenv("HOMEBASE_CONTAINER", "1")
    with pytest.raises(UpdateError, match="Docker"):
        updater.find_clone(user / "hub")


def test_one_update_at_a_time(repos):
    _, user, data, db, _ = repos
    with updater.update_lock(data):
        with pytest.raises(UpdateError, match="already running"):
            updater.update(machine(user), data, db, "tags")


def test_autoupdate_is_off_until_turned_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMEBASE_UV", "/usr/bin/uv-test")
    calls = []
    folder = tmp_path / "units"
    root = tmp_path / "clone"
    run = lambda *args: calls.append(args) or 0
    assert updater.autoupdate_mode(folder) == "off"
    updater.autoupdate(root, "notify", systemctl=run, folder=folder, say=lambda s: None)
    service = (folder / "homebase-update.service").read_text()
    assert "update --check" in service and f"WorkingDirectory={root}/hub" in service
    assert "HOMEBASE_UV=/usr/bin/uv-test" in service and updater.autoupdate_mode(folder) == "notify"
    assert "OnCalendar=daily" in (folder / "homebase-update.timer").read_text()
    updater.autoupdate(root, "on", systemctl=run, folder=folder, say=lambda s: None)
    assert updater.autoupdate_mode(folder) == "on"
    assert ("enable", "--now", "homebase-update.timer") in calls
    updater.autoupdate(root, "off", systemctl=run, folder=folder, say=lambda s: None)
    assert updater.autoupdate_mode(folder) == "off" and not list(folder.iterdir())
    assert ("disable", "--now", "homebase-update.timer") in calls


def test_autoupdate_writes_nothing_without_a_systemd_user_manager(tmp_path):
    folder = tmp_path / "units"
    with pytest.raises(UpdateError, match="needs systemd user services"):
        updater.autoupdate(tmp_path / "clone", "notify", systemctl=lambda *args: 1, folder=folder, say=print)
    assert not folder.exists()
    # The manager answers but enabling fails: the units written for it are removed again.
    refuse_enable = lambda *args: 1 if args[0] == "enable" else 0
    with pytest.raises(UpdateError, match="could not enable"):
        updater.autoupdate(tmp_path / "clone", "notify", systemctl=refuse_enable, folder=folder, say=print)
    assert list(folder.iterdir()) == []


def test_doctor_and_home_page_show_the_notice(tmp_path, config):
    from dataclasses import replace

    from homebase import doctor

    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    cfg = replace(config, data_dir=tmp_path, repo_root=clone / "hub")
    assert doctor.check_update(cfg).status == doctor.OK
    archive = replace(cfg, repo_root=tmp_path / "release" / "hub")
    assert "not a git clone" in doctor.check_update(archive).message
    updater.write_status(tmp_path, available=True, latest_label="v9.9.9")
    row = doctor.check_update(cfg)
    assert row.status == doctor.WARN and "v9.9.9" in row.message and row.fix == "homebase update"
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from homebase.server import CFG, update_notice

    app = web.Application()
    app[CFG] = cfg
    req = make_mocked_request("GET", "/", app=app)
    owner, member = type("U", (), {"is_admin": True})(), type("U", (), {"is_admin": False})()
    assert "v9.9.9 is available" in update_notice(req, owner) and update_notice(req, member) == ""
    updater.write_status(tmp_path, available=False, last_error="v9.9.9: <health> failed")
    assert "&lt;health&gt;" in update_notice(req, owner)  # escaped


def test_migrate_step_runs_the_board_migrations_too(tmp_path, monkeypatch):
    from homebase.db import Database

    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HOMEBASE_ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.delenv("HOMEBASE_MENTIONS_CONFIG", raising=False)
    Database(tmp_path / "hub.db").close()  # core schema only, as before an update
    with sqlite3.connect(tmp_path / "hub.db") as conn:
        conn.execute("DROP TABLE IF EXISTS board_group_pings")
        conn.execute("DROP TABLE IF EXISTS board_post_versions")
    assert updater.migrate_main() == 0
    with sqlite3.connect(tmp_path / "hub.db") as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"board_group_pings", "board_post_versions"} <= names

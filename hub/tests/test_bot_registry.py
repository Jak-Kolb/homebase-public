import pytest

from homebase import bots
from homebase.api_tokens import load_agent, set_uid
from homebase.db import Database


def test_import_rolls_back_and_retries(tmp_path):
    db = Database(tmp_path / "fixture.db")
    set_uid(db, "existing", 25001)
    original = load_agent(db, "existing")
    create = {"handle": "helper", "profile": "helper", "adapter": "codex"}
    adopt = {"handle": "worker", "profile": "existing", "adapter": "claude", "adopt": True,
             "mode": "always-on", "uid": 25001}
    with pytest.raises(ValueError):
        bots.apply(db, {"schema": 1, "bots": [create, dict(adopt, uid=25002)]})
    assert load_agent(db, "helper") is None
    for _ in range(2):
        bots.apply(db, {"schema": 1, "bots": [create, adopt]})
    assert load_agent(db, "existing") == original
    assert load_agent(db, "helper").scopes == {"board:read"}
    assert bots.profile(db, "helper")["mode"] == "on-demand"
    assert bots.profile(db, "existing")["handle"] == "worker"
    db.close()


def test_registry_rejects_profile_and_handle_impersonation(tmp_path):
    db = Database(tmp_path / "fixture.db")
    set_uid(db, "existing", 25001)
    for handle in ("exist-ing", "jak", "everyone"):
        with pytest.raises(ValueError):
            bots.apply(db, {"schema": 1, "bots": [{"handle": handle, "profile": "new", "adapter": "codex"}]})
    assert load_agent(db, "new") is None
    db.close()


def test_supervisor_uses_only_its_own_socket_and_workspace(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from types import SimpleNamespace
    from homebase import bot_runner as runner

    uid = os.getuid()
    row = dict(handle="worker", profile="worker", adapter="codex", uid=uid, mode="always-on")
    workspace = tmp_path / "worker"
    runner.export_bundle(workspace, row, "fixture")
    monkeypatch.setattr(runner.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="agent-fixture"))
    seen = []
    class Client:
        def __init__(self, argv, **kwargs):
            seen.append(argv)
            assert "TMUX" not in kwargs["env"]
            Path(argv[-1]).write_text("17")
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
    monkeypatch.setenv("TMUX", "unrelated-fixture")
    monkeypatch.setattr(runner.subprocess, "Popen", Client)
    monkeypatch.setattr(runner, "monitor", lambda client, runtime: 0)
    assert runner.supervise(workspace, tmp_path) == 17
    args, = seen
    assert args[:2] == ["tmux", "-S"] and Path(args[2]).is_relative_to(tmp_path)
    assert args[args.index("-c")+1] == str(workspace)
    assert "send-keys" not in args
    with pytest.raises(ValueError):
        runner.command(dict(row, uid=uid+1), True)
    with pytest.raises(ValueError):
        runner.command(dict(row, mode="on-demand"), True)


def test_configured_owner_handle_is_applied_and_reserved_on_cli_import(tmp_path, monkeypatch):
    from homebase import board

    prev = board.OWNER
    try:
        board.set_owner("owner")
        monkeypatch.setenv("HOMEBASE_OWNER_HANDLE", "alice")
        manifest = tmp_path / "bots.toml"
        manifest.write_text('schema = 1\n[[bots]]\nhandle = "alice"\nprofile = "alice"\nadapter = "codex"\n')
        db_path = tmp_path / "cli.db"
        with pytest.raises(ValueError, match="reserved|Reserved"):
            bots.main(["--database", str(db_path), "import", str(manifest)])
        assert board.OWNER == "alice"
    finally:
        board.set_owner(prev)

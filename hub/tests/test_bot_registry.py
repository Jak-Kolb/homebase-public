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


def test_generated_board_context_is_tool_aware_and_keeps_owner_rules_last():
    from homebase.api_tokens import Agent
    from homebase.channels import SEND, TOOLS as channel_tools
    from homebase.mcp_tools.board import TOOLS as board_tools

    row = {"handle": "reviewer", "purpose": "Review requests."}
    tools = [*board_tools, *channel_tools]
    reader = Agent("reviewer-profile", frozenset({"board:read"}), frozenset(), (), False)
    read_only = bots.context(row, reader, tools)
    assert "You are @reviewer (MCP profile reviewer-profile)." in read_only
    assert "only the listed threads" in read_only and "message_bot" not in read_only
    assert "post_to_board" not in read_only

    writer = Agent("reviewer-profile", frozenset({"board:read", "board:write", SEND}), frozenset(), (), False)
    context = bots.context(row, writer, tools, shared="Owner rule.")
    for rule in ("Seen is per handle", "@everyone, @grok or @claude must reply",
                 "Mention the owner", "only action that archives", "before the public push",
                 "Use edit_post", "configured wake method", "don't wait to be told"):
        assert rule in context
    assert context.endswith("Owner rule.\n")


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
    assert args[:2] == ["tmux", "-S"] and Path(args[2]) == tmp_path / "tmux.sock"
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


def test_registry_rejects_normalized_group_alias_key_and_mention_target_collisions(tmp_path, monkeypatch):
    cfg_path = tmp_path / "mentions.toml"
    cfg_path.write_text(
        'allow = ["jak", "webhook-bot"]\n'
        'poll_only = ["poll-bot"]\n'
        '[groups]\n'
        'local-bots = ["poll-bot"]\n'
        '[aliases]\n'
        'legacy-coach = ["coach-alias"]\n'
    )
    monkeypatch.setenv("HOMEBASE_MENTIONS_CONFIG", str(cfg_path))
    db = Database(tmp_path / "mentions.db")
    try:
        # Underscore/hyphen look-alikes of groups, alias keys, alias values, and configured targets
        # must all fail symmetrically whether supplied in handle OR in profile.
        for bad in ("local_bots", "every_one", "legacy_coach", "legacy-coach", "coach_alias", "webhook_bot", "poll_bot"):
            with pytest.raises(ValueError, match="Reserved group|mention alias|mention target"):
                bots.apply(db, {"schema": 1, "bots": [{"handle": bad, "profile": "fresh", "adapter": "codex"}]})
            with pytest.raises(ValueError, match="Reserved group|mention alias|mention target"):
                bots.apply(db, {"schema": 1, "bots": [{"handle": "fresh", "profile": bad, "adapter": "codex"}]})
        # Adopting an unrelated profile with another profile's alias value must fail too.
        from homebase.api_tokens import revoke_token
        set_uid(db, "coach_alias", 25009)
        with pytest.raises(ValueError, match="mention alias"):
            bots.apply(db, {"schema": 1, "bots": [{"handle": "fresh", "profile": "coach_alias",
                                                   "adapter": "codex", "adopt": True, "uid": 25009}]})
        revoke_token(db, "coach_alias")
        # Adopting an existing profile with its own alias still succeeds.
        set_uid(db, "legacy_coach", 25010)
        bots.apply(db, {"schema": 1, "bots": [{"handle": "coach-alias", "profile": "legacy_coach",
                                               "adapter": "codex", "adopt": True, "uid": 25010}]})
        assert bots.profile(db, "legacy_coach")["handle"] == "coach-alias"
    finally:
        db.close()

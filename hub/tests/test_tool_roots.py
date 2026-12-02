from homebase.tools import load_tools


def test_static_root_expands_environment_variables(tmp_path, monkeypatch):
    site = tmp_path / "checkout" / "www"
    site.mkdir(parents=True)
    (site / "index.html").write_text("<p>hi</p>")
    tool = tmp_path / "tools" / "cards"
    tool.mkdir(parents=True)
    (tool / "tool.toml").write_text('name = "Cards"\nkind = "static"\nroot = "$CARDS_ROOT/www"\n')
    monkeypatch.setenv("CARDS_ROOT", str(tmp_path / "checkout"))
    (loaded,) = load_tools(tmp_path / "tools")
    assert loaded.root == site.resolve()

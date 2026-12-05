"""scripts/check-push: the same check as the maintainer's pre-push hook, run before a hand-off."""
from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

from homebase import secret_scan

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-push"
# Test keys are built from parts, so this file never contains anything shaped like a key.
FAKE_KEY = "sk-" + "ant-" + "fixture" + "0" * 24


def _module():
    loader = importlib.machinery.SourceFileLoader("check_push", str(SCRIPT))
    spec = importlib.util.spec_from_loader("check_push", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env,
                          capture_output=True, text=True, check=True).stdout


def check(repo: Path, span: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PATH": "/usr/bin:/bin"}  # no gitleaks: only the hook's own patterns
    return subprocess.run(["python3", str(SCRIPT), span], cwd=repo, env=env, capture_output=True, text=True,
                          check=False)


def repo_with_base(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def test_the_patterns_match_the_hubs_secret_scanner():
    assert [(k, p) for k, p in _module().SECRETS] == [(k, p.pattern) for k, p in secret_scan.PATTERNS]


def test_a_key_shaped_fixture_is_reported_with_place_but_without_value(tmp_path):
    repo = repo_with_base(tmp_path)
    (repo / "a.py").write_text(f"x = 1\nkey = '{FAKE_KEY}'\n")
    git(repo, "commit", "-q", "-am", "add a fixture")
    res = check(repo, "HEAD~1..HEAD")
    assert res.returncode == 1
    assert f"a.py:2: looks like a Anthropic API key: sk-ant… ({len(FAKE_KEY)} chars)" in res.stderr
    assert "OpenAI API key" in res.stderr  # the hook's OpenAI shape matches it too
    assert FAKE_KEY not in res.stderr + res.stdout


def test_attribution_lines_and_keys_in_messages_are_refused(tmp_path):
    repo = repo_with_base(tmp_path)
    (repo / "b.py").write_text("y = 2\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-q", "-m", "change\n\nCo-Authored-By: Someone <x@example.invalid>")
    res = check(repo, "HEAD~1..HEAD")
    assert res.returncode == 1 and "AI attribution line" in res.stderr


def test_a_clean_range_passes_and_built_from_parts_keys_are_fine(tmp_path):
    repo = repo_with_base(tmp_path)
    (repo / "c.py").write_text('key = "sk-ant-" + "fixture-0000000000000000000000"\n')
    git(repo, "add", "c.py")
    git(repo, "commit", "-q", "-m", "a fixture built from parts")
    res = check(repo, "HEAD~1..HEAD")
    assert res.returncode == 0, res.stderr
    assert "1 commit(s)" in res.stdout and "gitleaks not installed" in res.stdout


def test_a_removed_key_still_counts(tmp_path):
    repo = repo_with_base(tmp_path)
    (repo / "a.py").write_text(f"key = '{FAKE_KEY}'\n")
    git(repo, "commit", "-q", "-am", "add")
    (repo / "a.py").write_text("key = None\n")
    git(repo, "commit", "-q", "-am", "remove")
    res = check(repo, "HEAD~1..HEAD")
    assert res.returncode == 1 and "(removed line)" in res.stderr

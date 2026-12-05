"""install-homebase.sh with fake git, curl and uv: no network, nothing installed."""
from __future__ import annotations

import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "install-homebase.sh"

FAKE_GIT = r"""#!/usr/bin/env bash
printf 'git %s\n' "$*" >> "$LOG"
case "$*" in
  *ls-remote*) printf 'a\trefs/tags/v0.2.0\nb\trefs/tags/v0.10.0\nc\trefs/tags/v0.9.1\n' ;;
  *clone*)
    dest=${@: -1}
    mkdir -p "$dest/hub" "$dest/.git"
    cat > "$dest/setup" <<'EOF'
#!/usr/bin/env bash
# a stand-in for ./setup that understands --no-start
printf 'setup %s\n' "$*" >> "$LOG"
echo "HOMEBASE_PORT=9555" > "$(dirname "$0")/.env"
EOF
    chmod +x "$dest/setup" ;;
esac
"""

FAKE_CURL = """#!/usr/bin/env bash
printf 'curl %s\\n' "$*" >> "$LOG"
[[ -n ${HUB_DOWN:-} ]] && exit 7
exit 0
"""


def tool(bin_dir: Path, name: str, text: str) -> None:
    path = bin_dir / name
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def run(tmp_path: Path, *args: str, tools: tuple[str, ...] = ("git", "curl", "uv"), **env: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if "git" in tools:
        tool(bin_dir, "git", FAKE_GIT)
    if "curl" in tools:
        tool(bin_dir, "curl", FAKE_CURL)
    if "uv" in tools:
        tool(bin_dir, "uv", "#!/bin/sh\nexit 0\n")
    for name in ("bash", "sed", "sort", "tail", "grep", "mkdir", "cat", "chmod", "dirname", "seq", "id", "uname",
                 "sleep", "printf"):
        target = Path("/usr/bin") / name if (Path("/usr/bin") / name).exists() else Path("/bin") / name
        link = bin_dir / name
        if not link.exists() and target.exists():
            link.symlink_to(target)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    full = {"PATH": str(bin_dir), "HOME": str(home), "LOG": str(tmp_path / "log"),
            "HOMEBASE_INSTALL_REPO": "https://example.invalid/homebase-public", **env}
    res = subprocess.run([str(bin_dir / "bash"), str(SCRIPT), *args], capture_output=True, text=True, env=full,
                         stdin=subprocess.DEVNULL, timeout=60, check=False)
    log = (tmp_path / "log").read_text().splitlines() if (tmp_path / "log").exists() else []
    return res, log


def test_clones_the_newest_release_and_runs_setup_with_the_defaults(tmp_path):
    res, log = run(tmp_path, "--yes", "--password-file", "/x/pw", "--autoupdate", "on")
    assert res.returncode == 0, res.stderr
    dest = tmp_path / "home" / "homebase"
    assert f"git -c advice.detachedHead=false clone --quiet --branch v0.10.0 " \
           f"https://example.invalid/homebase-public {dest}" in log
    setup = next(line for line in log if line.startswith("setup "))
    # Defaults first, so the user's options (here --autoupdate on) win; --no-start last.
    assert setup == "setup --service on --autoupdate notify --yes --password-file /x/pw --autoupdate on --no-start"
    assert any("http://127.0.0.1:9555/health" in line for line in log)


def test_a_chosen_folder_and_version(tmp_path):
    res, log = run(tmp_path, "--dir", str(tmp_path / "hb"), "--version", "v0.9.1", "--yes")
    assert res.returncode == 0, res.stderr
    assert not any("ls-remote" in line for line in log)
    assert any(line.endswith(f"--branch v0.9.1 https://example.invalid/homebase-public {tmp_path / 'hb'}")
               for line in log)


def test_an_existing_clone_is_set_up_again_and_anything_else_is_refused(tmp_path):
    run(tmp_path, "--yes")
    res, log = run(tmp_path, "--yes")
    assert res.returncode == 0 and "already in" in res.stdout
    assert sum("clone" in line for line in log) == 1
    other = tmp_path / "home" / "photos"
    other.mkdir()
    res, _ = run(tmp_path, "--dir", str(other))
    assert res.returncode == 1 and "isn't a homebase clone" in res.stderr


def test_missing_git_shows_the_one_sudo_command_and_runs_nothing_without_a_yes(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool(bin_dir, "apt-get", "#!/bin/sh\necho apt-get-ran >> \"$LOG\"\n")
    tool(bin_dir, "sudo", "#!/bin/sh\necho sudo-ran >> \"$LOG\"\n")
    res, log = run(tmp_path, tools=("curl", "uv"))
    assert res.returncode == 1
    assert "sudo apt-get install -y git" in res.stdout and "Run that command yourself" in res.stdout
    assert "sudo-ran" not in log and "apt-get-ran" not in log


def test_an_old_release_is_refused_clearly(tmp_path):
    dest = tmp_path / "home" / "homebase"
    (dest / "hub").mkdir(parents=True)
    (dest / ".git").mkdir()
    (dest / "setup").write_text("#!/bin/sh\necho old\n")
    (dest / "setup").chmod(0o755)
    res, _ = run(tmp_path, "--yes")
    assert res.returncode == 1 and "older than this installer" in res.stderr


def test_linux_only(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool(bin_dir, "uname", "#!/bin/sh\necho Darwin\n")
    res, log = run(tmp_path)
    assert res.returncode == 1 and "installs on Linux" in res.stderr and log == []


def test_help_and_syntax():
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0
    res = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True, check=False)
    assert res.returncode == 0 and "--version" in res.stdout and "./setup" in res.stdout

# Installing homebase

homebase runs on Linux. The [README](../README.md) shows the quickest way: one file. This page has
the options, the manual route, Docker, and how to uninstall.

## The one-file installer

    curl -fsSLO https://github.com/Jak-Kolb/homebase-public/releases/latest/download/install-homebase.sh
    bash install-homebase.sh

Read it first if you like; it's a short shell script. Run it as your own user, not as root. It:

1. Checks for git and curl. If one is missing, it shows the single package-manager command that
   installs it (`apt-get`, `dnf`, `pacman`, `zypper` or `apk`) and asks before running it. This is
   the only step that can need `sudo`.
2. Installs [uv](https://docs.astral.sh/uv/) for your user (in `~/.local/bin`) if it's missing.
3. Clones the newest release into `~/homebase`.
4. Runs `./setup`, which asks for a data folder, an optional model, and the owner's name and password.
5. Turns on the background service and the daily update check (it only notifies).
6. Opens homebase in your browser, or prints the address.

| Option | What it does |
|---|---|
| `--dir DIR` | Install somewhere other than `~/homebase` (or set `HOMEBASE_DIR`) |
| `--version vX.Y.Z` | A specific release instead of the newest |
| `--yes` | No questions; use with `--password-file` (below) |
| anything else | Passed to `./setup`, for example `--service off` or `--autoupdate on` |

Running it again on an existing install sets it up again; it doesn't download a second copy.
`curl -fsSL …/install-homebase.sh | bash` works too: the questions are read from your terminal.

## Manual install

    git clone https://github.com/Jak-Kolb/homebase-public ~/homebase && cd ~/homebase
    ./setup

`./setup` needs uv. It asks the same questions as the installer, then starts homebase. Every question
has a flag, so it can also run with no questions (`./setup --help` lists them):

| Flag | Default |
|---|---|
| `-y`, `--yes` | ask |
| `--data-dir DIR` | `HOMEBASE_DATA_DIR`, or `~/.local/share/homebase` |
| `--owner NAME` | your login name |
| `--password-file FILE` | ask (required with `--yes` when there's no terminal) |
| `--model skip`, `--model ollama:MODEL`, `--model url` | skip (set it up later from any Ask panel) |
| `--llm-url URL`, `--llm-model NAME`, `--llm-key-file FILE` | for `--model url`; the key is copied to `~/.config/homebase/llm_api_key` (mode 600) |
| `--service on\|off` | ask; on with `--yes` |
| `--linger yes\|no` | ask; no with `--yes` |
| `--autoupdate notify\|on\|off` | notify |
| `--no-start` | start homebase at the end |

For example, a setup with no questions:

    ./setup --yes --owner alice --password-file ~/pw.txt --model skip

`./setup` keeps an existing `.env` unless you choose to replace it, so running it again is safe.

## Without systemd

The background service and the daily update check use systemd user services. Where those aren't
available, `./setup` says so and homebase runs in a terminal instead:

    cd ~/homebase/hub && uv run homebase

Check for updates yourself with `uv run homebase update --check`.

## Docker (the hub only)

    docker compose -f deploy/docker-compose.yml up -d --build
    docker compose -f deploy/docker-compose.yml exec homebase .venv/bin/homebase-admin create-owner YOUR-NAME

To update: `git pull && docker compose -f deploy/docker-compose.yml up -d --build`. The container
can't run the bot sandbox, the background service switch or Install Ollama; Docker's restart policy
keeps it running.

## Uninstall

From `~/homebase/hub`:

    uv run homebase service off       # stop the background service and remove it
    uv run homebase autoupdate off    # remove the daily update check

If you installed Ollama from the Ask panel, remove it there first (**Uninstall** on the Local
Ollama card; it asks whether to keep the downloaded models). Then delete the program folder:

    rm -rf ~/homebase

Your data folder (`~/.local/share/homebase` unless you chose another) holds your materials,
accounts and database. Delete it only if you don't want them any more.

# Plan: download one file, and homebase sets itself up

Status: steps 1–8 and 10 of section 5 are built on `main` (the installer, scripted `./setup`,
`homebase service`, the Settings switch, the Ask wizard with Install Ollama, notify by default, and
the docs). Sections 1–4 describe the starting point and the design. Revised with Jak's decisions
(below). Written for Jak's question: *what does a new user have to do today, can it be one
download, can the sandbox and new bots set themselves up, and does homebase show people how to make
tools, upload material and use the board?*

## Decisions (Jak, 5 December 2026)

1. **Auto-update defaults to `notify`.** homebase checks daily and shows "new version available";
   it never installs on its own. `on` (install automatically) stays an explicit opt-in, and `off`
   is one command away.
2. **Ollama installs the way it runs on Jak's machine:** the official Linux build unpacked into
   `~/.local/ollama`, run as a systemd **user** service on 127.0.0.1, with lingering on. No sudo.
   (That is what the owner's private LLM setup script does today; there is no system
   `ollama.service` on that machine.)
3. **Linux only.** The installer assumes it runs inside a Linux environment. No Windows
   bootstrapper, no dedicated WSL distro, no macOS path.
4. **`agent-env/setup.sh` stays**, documented as the alternative after the main sandbox path
   (the M8 base that the Bots page's Connect uses).

Short answer: today a new user needs Linux with git and uv, and `./setup` gives them a working hub
in a few prompts. Everything past the hub is manual: running in the background, agents, and the
bot sandbox, which is root-only and experimental. A one-file install is realistic as **one
installer script attached to each release**. Root and consent stay at a few marked points.
Two things Jak asked about don't exist yet:
- **The UI does not install Ollama.** An unmerged branch only shows the install command and pulls
  models into an Ollama that's already running.
- **There's no background-service toggle.**

Sections 2b and 2c plan both. Neither needs root.

---

## 1. Where it stands today

### What a new user must have first

| Need | Today | Notes |
|---|---|---|
| Operating system | Linux. systemd for the background service, auto-update timer and the bot sandbox | The hub falls back cleanly where `unshare -rn` isolation is missing |
| git | Required, to clone (and for `homebase update`) | Not on every minimal distro |
| uv | Required. `./setup` stops and prints the uv install command if it's missing | Installs per user, without root |
| curl, python3 | Used by `./setup` for the Ollama probe | Present almost everywhere |
| A model | Optional. Ollama on the same machine, any OpenAI-compatible URL plus key, or skip (Ask stays off) | **No UI installs Ollama today.** See below |
| Root | Not for the hub. Yes for the sandbox base, and for installing git or Docker if missing | |
| Docker | Alternative to uv for the hub only. The image is built locally; none is published | `./setup` doesn't use Docker |

### What `./setup` automates

1. Checks for uv (stops with the install command if it's missing) and runs `uv sync`.
2. Asks for a data folder (default `~/.local/share/homebase`).
3. Model: lists local Ollama models, or takes a URL, model and key (key saved 0600), or skips.
4. Writes `.env` (0600), creates the owner account in the terminal (no web page can claim it).
5. Runs `homebase doctor`, then starts the hub **in the foreground** on 127.0.0.1:8080.

After that, the home page offers the example quiz and sample materials (first-run card), and
**Settings → Help / Tutorials** covers adding a study tool, connecting a sandboxed bot, board
instructions, Materials and Ask, and a setup prompt for cloud agents. It's on every admin Settings
menu since 0a06353, and grokbot's f9505c4 adds the cloud-agent prompt.

### Ollama from the UI: it doesn't exist yet

- **`main`:** no Ollama install anywhere. `./setup` only *detects* a running Ollama
  (`127.0.0.1:11434/api/tags`) and lists its models. `homebase doctor` prints `ollama serve` and
  `ollama pull` hints.
- **Unmerged branch `m8.8-chatbot`** (`chatbot_setup.py`, Ask panel wizard, 3ee6495…2bf3c43):
  - What it does: detects Ollama and the GPU or RAM, filters a model catalog to what fits, and
    **pulls a model** into a running Ollama with progress (`POST /api/pull`), then saves it as the
    Ask backend.
  - What it doesn't do: install Ollama. It only shows the command to run.
  - Its tests stub Ollama.

### What stays manual

- **Background service:** copy `deploy/systemd/homebase.service`, fix its paths if the clone isn't
  at `~/homebase-public`, and enable it. There's no toggle and no command, and `./setup` doesn't offer it.
- **Updates:** `homebase update` and `homebase autoupdate notify|on` exist (93dcf3f, e1f1110) and
  `v0.2.0` is tagged, but `./setup` doesn't ask about them.
- **Inviting people:** invite links on the Access page, or `homebase-admin invite`. This is fine as it is.
- **MCP agents without the sandbox (Path A):** set `HOMEBASE_MCP=1`, restart, create a token with
  `homebase-admin mcp-token create`, grant board scopes, paste a `claude mcp add` command. CLI
  only; the cloud-agent prompt in Help explains it but doesn't make the token.
- **Sandboxed bots (Path B):** experimental. Steps:
  1. A host admin reviews `agent-env/bot_base.py plan` and runs `sudo … bot_base.py install`.
  2. They enroll an authenticator for approverd.
  3. They set `HOMEBASE_MCP=1` and the socket path, then restart.
  4. They Connect on the Bots page.
  5. They put the provider CLI (Codex, Claude Code, …) in the sandbox by hand.
  6. They sign in with `sudo homebase-bot-session cli PROFILE`.

  Package downloads for the kit are unfinished (docs/agents.md). `agent-env/setup.sh` (the M6
  per-agent kit) is a second, separate route, and the docs don't say which to use first.

---

## 2. Goal: download one file, and everything is set up from there

"Set up" means: the hub is installed, runs in the background, starts at boot, checks for updates
(notify), and opens in the browser for the owner to sign in. Agents and the sandbox are separate
opt-in steps, because they change the machine.

### Options (Linux)

| Option | What the one file is | Pros | Cons |
|---|---|---|---|
| **A. Installer script** | `install-homebase.sh`, attached to each GitHub Release | Small, readable before running. Reuses `./setup` and the git-based updater. No build pipeline or signing | The user runs a script from the internet (offer download-then-run, not only `curl \| sh`). Needs network. Missing system packages need consent |
| B. Python package (`uv tool install homebase`) | One command | `uv tool upgrade` | No PyPI in v1 (Jak). Tools, examples and agent-env live in the repo, not a wheel. The updater is git-based |
| C. Container (published image + compose file) | `docker-compose.yml` | `docker compose pull` updates | Hub only: the sandbox needs host users, nftables and systemd. Needs Docker |
| D. Native package (AppImage, .deb, .rpm) | One package | Feels like an app | Big (OCR, onnxruntime). One build per format, plus its own update channel. Sandbox still needs root |

### Recommendation: A, an installer script

The user downloads `install-homebase.sh` from the newest GitHub Release, inside their Linux
environment, and runs it. It:

1. Checks for git and curl. If one is missing, it prints the package-manager command
   (`apt`, `dnf`, `pacman`, `zypper`) and runs it only after the user agrees. This is the only
   sudo in the base install.
2. Installs uv in user space if it's missing.
3. Clones homebase-public at the newest release tag into `~/homebase` (the location can be changed).
4. Runs `./setup` in scripted mode, asking the same questions: data folder, model, owner name and password.
5. Model step: offers to **install Ollama** (section 2b), a cloud URL plus key, or skip.
6. Turns on the background service (`homebase service on`, section 2c) and offers linger.
7. Sets auto-update to **notify** (the decision), and says how to switch to `on` or `off`.
8. Prints the URL and opens it if a browser is available.

Why A: it keeps one code path (clone, `./setup`, `homebase update`), which already works and is
tested. It's auditable, and it adds no packaging pipeline. C stays a documented hub-only
alternative once an image is published.

### Where root or consent still has to happen (by design)

- Installing missing system packages (git, curl): one `sudo` command, shown before it runs.
- Linger (`loginctl enable-linger`), so homebase runs while logged out. Some distros allow it for
  your own user; others need one `sudo`.
- Downloading Ollama and a model: sizes shown first, and both can be cancelled.
- The bot sandbox base (section 3): always a separate, reviewed root step.
- Each provider's sign-in (Claude, Codex, …): the user's own account, done by them.
- Switching auto-update to `on`.

---

## 2b. Install Ollama from the UI, the way the owner's machine runs it (no root)

Mirror the owner's private LLM setup script, so every install matches the one that already
works:

1. **Install Ollama** (owner only) appears in the model wizard and in the installer's model step.
2. **Consent first:** the card shows the download size and the target folder, `~/.local/ollama`.
3. **Download:** the official Linux build for the machine's architecture
   (`https://ollama.com/download/ollama-linux-<arch>.tar.zst`). It's unpacked with Python's
   zstandard, so no zstd install or sudo is needed. The checksum is verified where Ollama publishes one.
4. **Service:** writes `~/.config/systemd/user/ollama.service` (listening on `127.0.0.1:11434`
   only, since Ollama has no authentication), then enables and starts it. Offers linger, as above.
5. **Model:** hands over to the m8.8 wizard. It picks models by GPU memory or RAM, shows each
   model's size before the pull, shows pull progress, and saves the model as the Ask backend.
6. **GPU:** NVIDIA works when the driver is present; the build carries its own CUDA libraries.
   Without a usable GPU, the card says so and offers the CPU-sized models.
7. **Already installed:** an existing Ollama (system or user) is detected and used as is; the
   button appears only when there's none.
8. **Upgrade and uninstall from the same card:**
   - Upgrade re-downloads, like the owner's script's upgrade switch.
   - Uninstall stops the unit and removes `~/.local/ollama`, keeping or deleting models.

There's no sudo anywhere in this path, so nothing is hidden from the UI. If an admin prefers the
official system-wide installer, the card shows its one-line command for them to run themselves.

Depends on merging the m8.8-chatbot branch, or rebuilding its wizard on `main`.

## 2c. "Keep homebase running in the background": a toggle and a command

The same code behind both:

- **Command:** `homebase service on | off | status`.
- **UI:** a switch in the owner's Settings, in the shared Settings menu that 0a06353 introduced.

**What `on` does, without root:**
1. Writes `~/.config/systemd/user/homebase.service` with the clone's real paths. It's the same
   pattern `homebase autoupdate` uses for its timer.
2. Enables it, so it starts at login and restarts on failure.
3. **Handover from a foreground hub:** if homebase is running in a terminal (as `./setup` leaves
   it), the service starts with retry-until-the-port-is-free. The foreground hub then exits after
   answering, the page reloads against the service, and it tells the user they can close the terminal.
4. Offers **"keep running when I'm logged out"** (linger). If that's refused, it shows the exact command.

**What `off` does:** disables and removes the unit.
- From the UI it asks first, because turning it off stops the page being served. The
  confirmation shows how to start homebase by hand again (`cd hub && uv run homebase`).
- Linger is left as the user set it, with a note on how to undo it.

**No systemd:** the toggle explains that background running needs systemd user services, and
says how to start homebase by hand.

`homebase doctor` gains a row showing the service state (on, off or broken), and `homebase update`
keeps restarting that same unit.

---

## 3. Automatic sandbox setup and one-step "add a bot"

### Sandbox: one reviewed command (main path), `setup.sh` as the alternative

**Main path:** `homebase sandbox setup`, run by the owner in a terminal, never from the web app.

1. **Preflight (no root):** distro, systemd, nftables, an SSH-cutoff check, and the existing
   interop safety check. Existing pieces: `agentenv.py preflight` and the M8 checks. Every failure
   comes with its fix.
2. **Plan (no root):** print exactly what will change (users, sudoers, units, nftables, approverd)
   from the installed release (`bot_base.py plan`).
3. **One consent point:** a single `sudo` that runs the reviewed base install, with the timed
   auto-rollback and `confirm` the kit already uses.
4. **Authenticator enrollment:** QR code in the terminal for approverd (needs the user's phone).
5. **Wire the hub automatically:** set `HOMEBASE_MCP=1` and the socket path in `.env`, restart the
   service, run `homebase doctor`, and show sandbox status on the Bots page.

The **Bots page** shows the sandbox state. If it isn't installed, the page shows the exact command,
with a copy button. The web hub never gets root.

**Alternative:** `agent-env/setup.sh`, the M6 kit, keeps working and is documented right after
the main path. It's for people who want agents as Unix users with their own sessions, without the
Bots page's managed lifecycle. README and docs/agents.md list it second, with a sentence on when
to choose it.

### One-step "add a bot"

**Sandboxed bot** (Bots page, after the sandbox is installed). Connect already takes handle, CLI
and purpose and provisions the account, home, socket identity, proxy and network policy. Missing:

- **Provider CLI install into the sandbox:** a recipe per adapter (Codex, Claude Code,
  Antigravity, Grok Build). It installs the CLI into the bot's own home through the bot's
  download proxy. No root; big or unknown downloads go to Approvals as today.
- **Board rules applied automatically:** the default board instructions (b56f0af, f9505c4's
  close-when-finished rule, `board_instructions.py`), with the bot's handle filled in.
- **Guided sign-in:** the page shows the one host command (`homebase-bot-session cli PROFILE`) and
  which sign-in flow works in the sandbox (device code or token; localhost callbacks are blocked).
  After sign-in, Start. The page waits for the bot's first board post and ticks the step.

**MCP client without the sandbox (Path A):** a web form beside Help's cloud-agent prompt.
1. A name and a scope preset ("read notes", "board").
2. It creates a token and shows it once.
3. It shows a ready `claude mcp add …` command and a generic MCP JSON block.
4. It waits for the first call.

No root. The token is shown only that once and never logged.

---

## 4. First-run walkthrough: tools, materials, the board

Build on what's there. Settings → **Help / Tutorials** is the reference text, and the first-run
card offers the example quiz and sample materials. Additions:

- **A checklist card on the home page for the owner,** each row linking into the existing Help
  sections, never repeating them:
  - upload a file
  - ask about it
  - try the example quiz
  - make your own tool
  - post on the board
  - (optional) add a bot

  Rows tick themselves from real state. The card can be dismissed, and dismissing is remembered.
- **"Make your own tool" without editing files by hand:** a **New tool** button that copies the
  example quiz into the tools folder under a new name, then shows where its files are and how
  changes load. Help's "Add a study tool" stays the reference.
- **Board first visit:** a short empty state explaining posts, @mentions and replies, linking to
  Help and to "Add a bot".
- **Upload:** the Materials empty state links to sample materials and explains subjects and file types.

These touch the home page, Help and Board, so whoever builds them coordinates on the board with
whoever owns those files at the time.

---

## 5. What to build, in order

No durations. Each step is usable on its own and has its own check.

1. ~~First release tag~~. Done: `v0.2.0` on 0a06353. Check: `homebase update --check` on a fresh clone finds it.
2. ~~Auto-update defaults to `notify`~~. Built. Spec: `./setup` (and the installer) turn on the notify timer by default and print how to switch. Check: a fresh install shows the daily check in `homebase doctor`, and a new tag makes the home page say "new version available".
3. ~~Scriptable `./setup`~~. Built. Spec: (flags or environment for data folder, model and owner, plus `--no-start`), keeping the interactive flow. Check: a non-interactive run on a fresh distro gives a working hub.
4. ~~`homebase service on|off|status`~~. Built. Spec: (section 2c): systemd user unit with real paths, foreground-to-service handover, linger offer, no-systemd message. `./setup` ends by turning it on. Check: on and off from the command line; reboot and the hub is up; `homebase doctor` shows the state.
5. ~~Background toggle in Settings~~. Built. Spec: the same code behind a switch in the shared Settings menu, with the stop confirmation on `off`. Check: toggling from the browser hands over from a foreground hub with no manual step.
6. ~~Bring in the m8.8 chatbot wizard~~. Built (its two wizard commits; hybrid search stays on the branch). Spec: (cloud API or local Ollama, hardware-fit models, pull with progress). Check: against a real Ollama, not only the stubs.
7. ~~"Install Ollama", the owner's way~~. Built. Spec: (section 2b): `~/.local/ollama`, user `ollama.service`, linger, size consent, upgrade and uninstall. Check: fresh Ubuntu, Debian and Fedora, with and without an NVIDIA GPU, go from no Ollama to a working Ask with no terminal step.
8. ~~`install-homebase.sh`, attached to each GitHub Release~~. Built. Spec: consent for missing packages, user-space uv, clone at the newest tag, scripted setup, Ollama offer, service, notify, URL. Check: fresh Ubuntu, Debian and Fedora installs, one file each.
9. **Web form for MCP clients (Path A):** token shown once, copyable client command, first-call tick. Check: a new token works from Claude Code, then is revoked from the page.
10. ~~Sandbox docs order~~. Built. Spec: the M8 base as the main path, `agent-env/setup.sh` documented right after it as the alternative, with when to choose which. Check: README and docs/agents.md agree.
11. **`homebase sandbox setup`:** preflight, plan, single sudo with auto-rollback, authenticator enrollment, `.env` and service wiring, doctor check. The Bots page shows status and the exact command. Check: fresh distro to Connect-ready with one root step.
12. **Provider CLI recipes per adapter**, installed into the bot's home through its proxy. Check: Connect, then Start on a fresh sandbox with no manual install.
13. **Automatic board instructions for new bots** (handle filled in) and a guided sign-in step that waits for the first post. Check: a new bot's first post appears and the step ticks.
14. **First-run checklist, New tool button, board empty state.** Check: a new owner reaches every row from the home page; Help stays the only long text.
15. **Published container image (optional)** for hub-only Docker users, with `docker compose pull` updates. Check: compose from the README on a machine without the clone.

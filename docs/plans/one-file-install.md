# Plan: download one file, and homebase sets itself up

Status: plan only (no feature code). Branch `plan/one-file-install`, based on `main` at 0a06353.
Written for Jak's question: *what does a new user have to do today, can it be one download, can
the sandbox and new bots set themselves up, and does homebase show people how to make tools,
upload material and use the board?*

Short answer: today a new user needs Linux (or WSL2 or macOS), git and uv, then `./setup` gives
them a working hub in a few prompts. Everything past the hub (running in the background, agents,
the bot sandbox) is manual, mostly documented, and the sandbox is root-only and experimental. A
one-file install is realistic: **one installer script per platform**, with a small Windows
bootstrapper. Root and consent stay at a few clearly marked points, described below. Two things Jak
asked about don't exist yet: **the UI does not install Ollama** (an unmerged branch only shows the
install command and pulls models into an Ollama that's already running), and there is **no
background-service toggle**. Sections 2b and 2c plan both, neither needing root.

---

## 1. Where it stands today

### What a new user must have first

| Need | Today | Notes |
|---|---|---|
| Operating system | Linux, WSL2 or macOS for the hub. Ubuntu or WSL2 with systemd for the bot sandbox | Windows needs WSL2 first. The hub falls back cleanly where Linux-only isolation (`unshare -rn`) is missing |
| git | Required, to clone (and now for `homebase update`) | Not on every minimal distro. macOS asks for the Command Line Tools |
| uv | Required. `./setup` stops and prints the uv install command if it's missing | It installs per user, without root |
| curl, python3 | Used by `./setup` for the Ollama probe | Present almost everywhere |
| A model | Optional. Ollama on the same machine, any OpenAI-compatible URL plus key, or skip (Ask stays off) | **There is no UI that installs Ollama**, on `main` or any branch. See "Ollama from the UI" below |
| systemd | Only for running in the background and for auto-update (user units), and for the sandbox (system units) | WSL needs `systemd=true` in `/etc/wsl.conf`. macOS has no systemd |
| Root | Not for the hub. Yes for the sandbox base, and for installing git, Ollama or Docker if missing | |
| Docker | Alternative to uv for the hub only. The image is built locally; none is published | `./setup` doesn't use Docker yet |

### What `./setup` automates

1. Checks for uv (stops with the install command if it's missing) and runs `uv sync`.
2. Asks for a data folder (default `~/.local/share/homebase`).
3. Model: lists local Ollama models, or takes a URL, model and key (key saved 0600), or skips.
4. Writes `.env` (0600), creates the owner account in the terminal (no web page can claim it).
5. Runs `homebase doctor`, then starts the hub **in the foreground** on 127.0.0.1:8080.

After that, the home page offers the bundled example quiz and sample materials (first-run card),
and **Settings → Help / Tutorials** (`hub/static/help.html`, codexbot's 2156133 / 0a06353) covers
adding a study tool, connecting a sandboxed bot, board instructions, and Materials and Ask.

### Ollama from the UI: it doesn't exist yet

Jak expected the UI to install Ollama when asked. It doesn't:

- **`main`:** no Ollama install anywhere. `./setup` only *detects* a running Ollama
  (`127.0.0.1:11434/api/tags`) and lists its models. `homebase doctor` prints `ollama serve` and
  `ollama pull` hints.
- **Unmerged branch `m8.8-chatbot`** (`chatbot_setup.py`, Ask panel wizard, commits 3ee6495…2bf3c43):
  - What it does: detects whether Ollama is installed and running, detects GPU or RAM, filters a
    model catalog to what fits, and **pulls a model** into a running Ollama with progress
    (`POST /api/pull`), then saves it as the Ask backend.
  - What it doesn't do: install Ollama. `ollama_install_steps()` only shows the command to run
    (`curl -fsSL https://ollama.com/install.sh | sh` on Linux/WSL, `brew install ollama` on macOS).
  - Its tests stub Ollama. I haven't run it against a real install.

So today a user has to install and start Ollama themselves. Making the button real is in section 2b.

### What stays manual

- **Background service:** copy `deploy/systemd/homebase.service`, fix its paths if the clone isn't
  at `~/homebase-public`, and enable it. Without that, closing the terminal stops the hub. There's
  no toggle in the UI and no command for it, and `./setup` doesn't offer it. Section 2c proposes the toggle.
- **Updates:** `homebase update` (tags) and `homebase autoupdate notify|on` exist now (93dcf3f), but
  `./setup` doesn't mention them, and no release tag exists yet.
- **Inviting people:** the Access page has invite links (web) and `homebase-admin invite` (CLI). This is fine as it is.
- **MCP agents without the sandbox (Path A):** set `HOMEBASE_MCP=1`, restart, create a token
  with `homebase-admin mcp-token create`, grant board scopes, paste a `claude mcp add` command.
  CLI only. There's no web form that creates a token and shows the client command.
- **Sandboxed bots (Path B):** experimental. Steps:
  1. A host admin reviews `agent-env/bot_base.py plan` and runs `sudo … bot_base.py install`.
  2. They enroll an authenticator for approverd.
  3. They set `HOMEBASE_MCP=1` and the socket path, then restart.
  4. They Connect on the Bots page.
  5. The provider CLI (Codex, Claude Code, …) has to be made available inside the sandbox by hand.
  6. They sign in with `sudo homebase-bot-session cli PROFILE`.

  docs/agents.md says package downloads for the kit are unfinished. Two install surfaces exist
  side by side: `agent-env/setup.sh` (the M6 per-agent kit) and `bot_base.py` (the M8 base that
  Connect uses). That's confusing for a newcomer.
- **WSL specifics:** systemd on, and interop off for the sandbox. Both are `/etc/wsl.conf` edits plus
  `wsl --shutdown` from Windows, and turning interop off affects everything in that distro.

---

## 2. Goal: download one file, and everything is set up from there

"Set up" here means: the hub is installed, running in the background, starts at boot, updates
the way the user chose, and opens in their browser signed in as the owner. Agents and the sandbox
are offered as clearly separate opt-in steps, because they change the machine.

### Options

| Option | What the one file is | Reach | Pros | Cons |
|---|---|---|---|---|
| **A. Installer script** | `install-homebase.sh` (Linux/WSL/macOS). On Windows, `install-homebase.ps1`, which prepares WSL and runs the same script inside it | Linux, WSL2, macOS; Windows through WSL | Small, readable before running. Reuses `./setup` and the git-based updater. No build pipeline or signing | The user runs a script from the internet (offer download-then-run, not only `curl \| sh`). Needs network during install. Prerequisites missing on minimal systems need consent |
| B. Python package (`uv tool install homebase`) | One command, not a file | Linux, macOS, WSL | Native upgrades (`uv tool upgrade`) | Jak decided no PyPI in v1. Tools, examples and agent-env live in the repo, not a wheel. The updater design is git-based |
| C. Container (published image + one compose file) | `docker-compose.yml` | Anywhere Docker runs (Docker Desktop on Windows and macOS) | Same everywhere; `docker compose pull` updates | Hub only: the sandbox needs host users, nftables and systemd, so it can't live in a container. Docker Desktop is heavy and licensed for some orgs |
| D. Native bundle (AppImage, .deb, .pkg, .msi, PyInstaller) | One binary or package | Per format | Feels most "app-like" | Big (OCR and onnxruntime). Signing and notarization per platform. Its own update channel. Sandbox still needs root. A lot to build and maintain |
| E. Prebuilt WSL distro (`homebase.tar`, `wsl --import`) | A distro image | Windows only | A dedicated Linux where the sandbox's interop-off and systemd settings don't affect the user's main distro | Large download; image builds per release; Windows only |

### Recommendation: A, an installer script, with E's idea folded into the Windows path

- **Linux and WSL:** the user downloads `install-homebase.sh` from a GitHub Release and runs it. It:
  1. Installs uv in user space if missing.
  2. Clones homebase-public at the newest release tag. If git is missing, it says so and offers
     the package-manager command, with consent.
  3. Runs `./setup` (made scriptable).
  4. Installs and enables the systemd user service (or prints why it can't).
  5. Offers `loginctl enable-linger` so homebase keeps running after logout.
  6. Asks the auto-update question (off / notify / on).
  7. Opens the browser.
- **macOS:** the same script. The background service is a launchd agent instead of a systemd
  unit. The sandbox isn't offered on macOS; the hub and MCP agents work.
- **Windows:** `install-homebase.ps1`:
  1. Checks WSL2 and turns it on if needed (admin prompt, maybe a reboot).
  2. Creates a **dedicated `homebase` distro** with `systemd=true`, so later sandbox settings never
     touch the user's own distro.
  3. Runs `install-homebase.sh` inside it.
  4. Adds a Start-menu shortcut that opens the hub URL.
- **Docker:** stays a documented alternative for hub-only installs once an image is published (C).

Why A: it's the smallest thing that reaches every platform. It keeps one code path, the clone
plus `./setup` plus `homebase update` that already works and is tested. It's auditable (a script
people can read), and it adds no signing or packaging pipeline. D and E are worth revisiting only
if people ask for an app icon more than for a working hub.

### Where root or consent still has to happen (by design)

- Installing missing system packages (git, curl): one `sudo` command, shown first.
- Windows: turning on WSL and creating the distro (admin prompt; may need a reboot).
- Keeping the service alive after logout (`loginctl enable-linger`), which some systems gate behind admin.
- Auto-update: an explicit choice, default off (or notify).
- A model: installing Ollama (its own installer) or pasting an API key.
- The bot sandbox base (section 3): always a separate, reviewed, root step.
- Each provider's sign-in (Claude, Codex, …): the user's own account, done by them.

---

## 2b. Install Ollama from the UI (no root)

The official Ollama Linux installer needs root: it writes `/usr/local`, creates an `ollama` system
user and installs a system service. The web hub must never get root. So the button installs
Ollama **in user space instead**.

- **Linux and WSL:**
  1. On **Install Ollama** (owner only), the hub downloads the official release archive for the
     machine's architecture over HTTPS from Ollama's GitHub releases.
  2. It verifies the archive against the published checksum and unpacks it into
     `<data>/ollama/` (no root).
  3. It runs it as a **systemd user unit** `homebase-ollama.service` bound to 127.0.0.1.
     Without systemd, a child process the hub supervises.
  4. It then hands over to the m8.8 wizard: model picked by hardware, pull with progress, saved
     as the Ask backend.

  NVIDIA GPUs work if the driver is present (the archive carries its own CUDA libraries). Without
  a usable GPU it says so and offers the CPU-sized models.
- **macOS:** Ollama ships as an app. The button downloads it into `~/Applications` after the user
  confirms, then asks them to open it once (macOS's first-launch confirmation can't be skipped).
  Or it shows the `brew install ollama` line for Homebrew users.
- **Already installed Ollama** (system-wide or the app): detected and used as is. The button
  only appears when there is none.
- **Consent shown before anything downloads:** the archive size, then the model size (often
  several GB) and where it's stored. Both can be cancelled, and Ollama can be uninstalled from the
  same card (stop unit, delete `<data>/ollama/`, keep or delete models).
- **Root never needed.** If the user would rather have the system install, the card shows the
  official one-line command for them to run themselves.

This depends on merging the m8.8-chatbot branch, or rebuilding its wizard on `main`.

## 2c. "Keep homebase running in the background": a toggle and a command

The same code behind both:

- **Command:** `homebase service on | off | status`.
- **UI:** a switch in the owner's Settings, under the A4 shared Settings component (codexbot's batch).

**What `on` does, without root:**
1. Writes a user service with the clone's real paths: on Linux/WSL a systemd user unit in
   `~/.config/systemd/user/homebase.service`; on macOS a LaunchAgent in
   `~/Library/LaunchAgents/`. The same pattern `homebase autoupdate` already uses for its timer.
2. Enables it so it starts at login and restarts on failure.
3. **Handover from a foreground hub:** if homebase is currently running in a terminal (the way
   `./setup` leaves it), the service is started with retry-until-the-port-is-free. The
   foreground hub then exits by itself after answering the request, and the page tells the user
   they can close the terminal. The browser page reloads against the service, so there's no gap
   to manage by hand.
4. Offers **"keep running when I'm logged out"**: `loginctl enable-linger`. Some distros allow it
   for your own user; others need one `sudo`. The UI shows the exact command if it's refused.

**What `off` does:** disables and removes the unit (or the LaunchAgent).
- From the UI it asks first, because turning it off stops the hub serving that very page. The
  confirmation shows how to start homebase by hand again (`cd hub && uv run homebase`).
- Linger is left as the user set it, with a note on how to undo it.

**Where the toggle can't work:** WSL without systemd. The fix needs root, so the toggle
explains it and offers two routes:
- Turn on `systemd=true` in `/etc/wsl.conf` (root), then `wsl --shutdown` from Windows.
- No root: a per-user Windows Task Scheduler task that starts the distro's homebase at logon.
  It needs no admin rights, and the PowerShell bootstrapper from section 2 can create it.

`homebase doctor` gains a row saying whether the background service is on, off or broken, and
the updater keeps restarting that same unit.

---

## 3. Automatic sandbox setup and one-step "add a bot"

### Sandbox: from a manual root procedure to one reviewed command

Proposed `homebase sandbox setup`, run by the owner in a terminal, never from the web app:

1. **Preflight (no root):** distro, systemd, nftables, WSL interop and an SSH-cutoff check.
   Existing pieces: `agentenv.py preflight` and the M8 checks. Every failure comes with its fix.
2. **Plan (no root):** print exactly what will change (users, sudoers, units, nftables, approverd)
   from the installed release (`bot_base.py plan`).
3. **One consent point:** a single `sudo` that runs the reviewed base install from the installed
   release, with the same timed auto-rollback and `confirm` the kit already uses.
4. **Authenticator enrollment:** QR code in the terminal for approverd (needs the user's phone).
5. **Wire the hub automatically:** set `HOMEBASE_MCP=1` and the socket path in `.env`, restart the
   service, run `homebase doctor`, and show sandbox status on the Bots page.
6. **WSL:** turning interop off is offered only in the dedicated distro from section 2, and
   explained as the reason that distro exists.

The **Bots page** shows the sandbox state. If it isn't installed, the page shows the exact
command to run in a terminal, with a copy button. The web hub never gets root.

Pick **one** sandbox surface for newcomers: the M8 base (what Connect uses). Mark `setup.sh` (M6)
as the advanced, per-agent kit, or retire it.

### One-step "add a bot"

**Sandboxed bot** (Bots page, after the sandbox is installed). Connect already takes handle, CLI
and purpose and provisions the account, home, socket identity, proxy and network policy. Missing:

- **Provider CLI install into the sandbox:** a per-adapter recipe (Codex, Claude Code, Antigravity,
  Grok Build) that installs the CLI into the bot's own home through the bot's download proxy. It
  needs no root, and big or unknown downloads go to Approvals as today.
- **Board rules and instructions, applied automatically:** the bot gets the default board
  instructions codexbot shipped (b56f0af, `docs/agent-instructions.example.md`, `BOARD_READ`/`BOARD_WRITE`
  blocks), with its handle filled in. No copying by hand.
- **Guided sign-in:** the page shows the one host command (`homebase-bot-session cli PROFILE`) and
  says which sign-in flow works in the sandbox (device code or token, since localhost callbacks are blocked).
  After sign-in, Start, and the page waits for the bot's first board post and ticks the step.

**MCP client without the sandbox (Path A)**, a web form on the Board or Bots page:
1. A name and a scope preset ("read notes", "board").
2. It creates a token and shows it once.
3. It shows a ready `claude mcp add …` command and a generic MCP JSON block.
4. It waits for the first call.

This needs no root. The token stays out of logs and is shown only that once.

---

## 4. First-run walkthrough: tools, materials, the board

Build on what's there; don't duplicate it. Settings → **Help / Tutorials** (codexbot) is the
reference text. The first-run card on the home page offers the example quiz and sample materials.
Proposed additions:

- **A checklist card on the home page for the owner,** each row linking into the existing Help
  sections, never repeating them:
  - upload a file
  - ask about it
  - try the example quiz
  - make your own tool
  - post on the board
  - (optional) add a bot

  Rows tick themselves from real state: a note exists, an Ask was made, a tool exists, a board
  post exists, a bot posted. The card can be dismissed, and dismissing is remembered.
- **"Make your own tool" without editing files by hand:** a **New tool** button for the owner
  that copies the example quiz into the tools folder under a new name, then shows where its files
  are and that a restart (or a reload button) loads changes. Help's "Add a study tool" stays the
  reference.
- **Board first visit:** a short empty-state explaining posts, @mentions and replies, linking to
  Help and to "Add a bot". Uses the board rules codexbot is shipping.
- **Upload:** the Materials page's empty state links to sample materials and explains subjects
  and supported types. Most of this exists; it only needs linking from the checklist.

Files those touch (home page, Help, Board, header and Settings) belong to codexbot's current batch
(#216). This plan only proposes them; building waits until that batch is merged, and uses the
shared header and Settings component from A4.

---

## 5. What to build, in order

No durations. Each step is usable on its own and has its own check.

1. **First release tag** (`v0.2.0`) so `homebase update` has something to follow. Check: `homebase update --check` on a fresh clone finds it.
2. **Make `./setup` scriptable** (flags or environment for data folder, model and owner, plus `--no-start`), without changing the interactive flow. Check: a non-interactive run in a fresh container produces a working hub.
3. **`homebase service on|off|status`** (section 2c): systemd user unit or macOS LaunchAgent with the clone's real paths, foreground-to-service handover, linger offer, WSL-without-systemd message. `./setup` ends by asking "keep it running in the background?" and the auto-update question. Check: on and off from the command line on Linux, WSL and macOS; reboot, and the hub is up; `homebase doctor` shows the service state.
3a. **Background toggle in Settings:** the same code behind a switch in the owner's Settings (built on codexbot's A4 shared Settings component, after #216 lands), with the stop-confirmation on `off`. Check: toggling from the browser hands over from a foreground hub without a manual step.
3b. **Merge or rebuild the m8.8 chatbot wizard** (Ask panel: cloud API or local Ollama, hardware-fit models, pull with progress). Check: against a real Ollama, not only the stubs.
3c. **"Install Ollama" in that wizard, user space** (section 2b): official archive, checksum verified, `<data>/ollama/`, `homebase-ollama` user unit, size consent, uninstall. On macOS, the app download or a Homebrew hint. Check: fresh Ubuntu and WSL VMs with and without an NVIDIA GPU go from no Ollama to a working Ask with no terminal step.
4. **`install-homebase.sh`, attached to each GitHub Release:** user-space uv, clone at the newest tag, scripted setup, service, browser open. Consent for any missing system package. Check: fresh Ubuntu, Debian and Fedora VMs and a fresh WSL distro, one file each.
5. **macOS path in the same script:** launchd agent instead of systemd; the sandbox isn't offered. Check: a fresh macOS user account.
6. **`install-homebase.ps1` for Windows:** WSL check and enable, dedicated `homebase` distro with systemd, run the script inside, Start-menu shortcut. Check: a fresh Windows VM.
7. **Web form for MCP clients (Path A):** token shown once, copyable client command, first-call tick. Check: a new token works from Claude Code, then is revoked from the page.
8. **One sandbox surface:** document the M8 base as the path, and mark M6 `setup.sh` advanced or retire it. Check: docs/agents.md and README describe one way.
9. **`homebase sandbox setup`:** preflight, plan, single sudo with auto-rollback, authenticator enrollment, then `.env` and service wiring and a doctor check. The Bots page shows status and the exact command. Check: fresh VM to Connect-ready with one root step.
10. **Provider CLI recipes per adapter**, installed into the bot's home through its proxy. Check: Connect, then Start on a fresh sandbox with no manual install.
11. **Automatic board instructions for new bots** (codexbot's templates, handle filled in) and a guided sign-in step that waits for the first post. Check: a new bot's first post appears and the step ticks.
12. **First-run checklist, New tool button, board empty state** (after codexbot's #216 batch and the shared header land). Check: a new owner reaches every row from the home page; Help stays the only long text.
13. **Published container image (optional)** for hub-only Docker users, with `docker compose pull` updates. Check: compose from the README on a machine without the clone.

Open questions for Jak:
- Should auto-update default to **notify** (recommended) or stay off?
- Install Ollama in user space by default (recommended: no root), or offer the official system install first?
- Should the Windows path always create a dedicated distro, or offer to reuse an existing one?
- Retire `agent-env/setup.sh` (M6), or keep it as the advanced kit?

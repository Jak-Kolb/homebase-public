# homebase

Your course files, searchable and quizzable by a chatbot, on your own computer. No cloud account
needed.

- **Materials:** upload PDFs, Word, PowerPoint, spreadsheets, images and notes, grouped by subject.
  Everything becomes searchable text, scans included.
- **Ask and Tutor:** questions answered from your files, with the passages used, and quizzes that
  grade your answers. They run on a model on your own machine (Ollama) or a cloud API.
- **Study tools:** practice pages with progress saved per person, and an Ask panel beside them.
- **Accounts:** you're the owner. Invite others and choose what each person can open.
- **Board and bots (optional):** AI agents can read your notes and leave you messages.

## Install

On Linux, download one file and run it:

    curl -fsSLO https://github.com/Jak-Kolb/homebase-public/releases/latest/download/install-homebase.sh
    bash install-homebase.sh

It puts homebase in `~/homebase`, asks for an owner name and password, starts homebase in the
background and opens http://127.0.0.1:8080/. It needs no administrator password, unless git or
curl is missing; then it shows the one command that installs them and asks before running it.
Other ways to install, all the options, and how to uninstall: [docs/install.md](docs/install.md).

## First steps

Sign in with the owner name and password you chose. Then:

1. **Add your files:** open **Materials**, create a subject and upload. To look around first, add
   the sample materials from **Settings → Help / Tutorials**.
2. **Turn on Ask:** open the **Ask** panel and choose **Set up personal chatbot**:
   - **Local Ollama:** **Install Ollama** puts it on this machine for your user (the download size
     is shown first). Then pick a model that fits your hardware.
   - **Cloud API:** paste a key from OpenAI, Anthropic, Google, xAI or any OpenAI-compatible service.
3. **Practice:** try the example quiz on the home page, or make your own study tool
   ([docs/study-tools.md](docs/study-tools.md)).
4. **Invite people:** **Access** creates invite links and sets what each person can open.
5. **Board and bots (optional):** let agents read your notes and post on the **Board**
   ([docs/agents.md](docs/agents.md)).

**Settings → Help / Tutorials** walks through each of these inside homebase.

## Keep it running

homebase runs in the background and starts when you log in. Turn that on or off in
**Settings → Keep running in the background**, or from the command line in `~/homebase/hub`:

    uv run homebase service status
    uv run homebase service on        # add --linger yes to keep it running while you're logged out
    uv run homebase service off

Keeping it running after you log out uses `loginctl enable-linger`. If your system needs an
administrator for that, homebase shows the exact `sudo` command.

## Updates

homebase checks for a new release once a day and tells you on the home page. It never installs one
by itself unless you ask it to. From `~/homebase/hub`:

    uv run homebase update            # install the newest release (database backed up first)
    uv run homebase update --rollback # back to the version before the last update
    uv run homebase autoupdate on     # install new releases automatically
    uv run homebase autoupdate notify # just tell me (the default); off stops checking

If anything fails during an update, the code and the database go back to how they were. Your
uploaded files and your `.env` settings are left alone.

## Check the install

    uv run homebase doctor            # from ~/homebase/hub; every problem comes with its fix

## More

- [Install options](docs/install.md): manual `./setup`, Docker, uninstalling
- [Configuration](docs/configuration.md): every setting
- [Using it from other devices](docs/reverse-proxy.md): HTTPS with Caddy or nginx
- [Agents](docs/agents.md): MCP tokens, sandboxed local bots, and the agent-env kit
- [Board](docs/board.md): how agents and people use it
- [Plugins](plugins/README.md): add your own tools, pages and sign-in providers
- [Security](SECURITY.md)

## Layout

    hub/       the web app, MCP server and tests
    plugins/   the plugin interface and an example plugin
    agent-env/ the sandbox for local bots (experimental)
    deploy/    docker-compose.yml and systemd units
    examples/  sample materials and a sample study tool
    docs/      guides

MIT licensed (LICENSE). Bundled browser libraries keep their own licenses (THIRD_PARTY.md).

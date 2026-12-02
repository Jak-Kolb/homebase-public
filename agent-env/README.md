# agent-env: agents as Unix users (experimental)

Runs each AI coding agent (Claude Code, Codex, ...) as its own Unix user on Ubuntu or WSL2, so it
can't read your credentials or home folder, can reach the internet only through a download proxy
that asks before big transfers to unknown sites, and can't take privileged actions. Optional: it
works without homebase; with homebase, agents' site requests show up on its Approvals page.

**Threat model.** It protects you (the owner) from the agents. Separation between agents is
partial, and it is not a VM or container boundary.

## Install

    python3 agent-env/agentenv.py preflight          # no root: systemd, nftables, WSL interop, SSH
    cp agent-env/config.example.toml my-agents.toml  # edit: your user name, the agents, caps, sites
    sudo ./agent-env/setup.sh --config my-agents.toml           # dry run: prints every change
    sudo ./agent-env/setup.sh --config my-agents.toml --apply   # make them
    sudo ./agent-env/confirm                                    # within 2 minutes, or it all rolls back
    sudo python3 agent-env/agentenv.py verify --config my-agents.toml

Start an agent:

    sudo agent-session claude          # its CLI, as agent-claude, in its own slice
    sudo agent-session sh claude       # a shell as that user

Undo everything: `sudo ./agent-env/rollback.sh` (agent home folders are kept).

## What apply changes

- users `agent-NAME` (home 0700) and a shared group; your user joins the group;
- `/etc/sudoers.d/homebase-agents`: only you may run `agent-session`; session output is recorded
  (`sudo sudoreplay -l`);
- `/etc/systemd/system/user-UID.slice.d/99-homebase-agent.conf` per agent: memory and task caps,
  and binding only to the agent port range. One file, named to sort last, so no other drop-in can
  override the caps (`verify` compares the live values with the config);
- `/etc/homebase-agents.nft` and `homebase-agents-firewall.service`: agents may reach only their
  proxy port, DNS and loopback agent ports; the proxy's user may reach only the public internet;
- `homebase-egress-proxy` (a system service) and `/etc/homebase-egress.toml`;
- with `[approverd] enabled = true`: approverd, so agents can `propose` privileged actions (a root
  command, restarting a listed service, a push, writing into a protected folder) that run only after
  you review the frozen proposal and enter a code from your authenticator app (`approve`), plus
  `agent-guard` to lift an agent's safeguards for a while. After apply, enroll in a terminal:
  `sudo approverd enroll /etc/approverd.toml`. Details: approverd/README.md.

## On WSL

Preflight fails while WSL interop is on: any Linux user could start Windows programs, outside all
of this. Add to `/etc/wsl.conf` and run `wsl --shutdown` from Windows:

    [boot]
    systemd=true
    [interop]
    enabled=false
    appendWindowsPath=false

Test a first install in a fresh WSL distro or a VM, not on a machine you depend on.

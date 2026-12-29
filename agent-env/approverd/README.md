# approverd: agents propose, the owner approves with a code

Agents can't use sudo, push, deploy, or change protected files. With approverd they can **propose**
those things. Nothing runs until the owner reviews the frozen proposal and enters a code from their
authenticator app. Each approved proposal runs once, exactly as shown.

## How it is safe
- **Approval secret:** only in `/var/lib/approverd/codes.json` (root, 0600), not in homebase or the owner's home.
  Agents can't approve, and neither can agent-written code that the owner runs as themselves.
- **Caller identity:** comes from the kernel (`SO_PEERCRED` on `/run/approverd/approverd.sock`). Agents
  are known by uid (`[agents]` in the config). The owner is the uid in jak_uid, or root via `sudo approve`.
- **Freezing:** copies everything a proposal depends on into approverd's storage (file contents read as the
  agent's own user, commits fetched into a mirror) and records a fingerprint. The owner approves that
  fingerprint, so a file or branch changing after review changes nothing.
- **Codes:** single-use, 30 s; backup codes work once each.
- **Kill switches:** `all`, `agent:NAME`, `kind:KIND`. Off needs no code and cancels pending proposals; on
  needs a code. Three denials in a day switch that agent off by itself. Limits: 5 pending and 20 a
  day per agent; proposals expire after 24 h.
- **Push checks:** pushes are refused at proposal time if any commit has an AI attribution line or the
  changes contain a credential (same shapes as homebase's `secret_scan.py`).

## Kinds
| `propose ...` | What the owner sees | What runs |
|---|---|---|
| `root [--cwd D] [--timeout S] -- CMD...` | exact command, flagged as root | the command as root, clean environment |
| `as AGENT -- CMD...` | command, target agent, proposer | the command as that agent's Unix user (`APPROVERD_PROPOSED_BY` set) |
| `service start\|stop\|restart UNIT [--user]` | unit and action | `systemctl` (listed units only; `--user` = the owner's user units) |
| `deploy-hub COMMIT` | commit and recent history | `homebase-deploy --commit COMMIT --yes` as the owner |
| `profile AGENT grant llm:ask` (or ungrant, honor, bind) | the `homebase-admin mcp-token` commands | those commands as the owner |
| `data DEST --from FILE` | old and new hashes, a diff for text | the write, if DEST is unchanged since review; the old copy kept |
| `git-file REPO config\|info/exclude\|hooks/NAME --from FILE` | diff | unlock, write, relock (`chattr +i`) |
| `push REPO REF --branch B [--force]` | remote, commits, diffstat, PUBLIC flag | push of exactly that commit from the mirror, as the owner (force uses a lease) |

`propose status [N]` shows an agent's own proposals. After proposing, an agent posts to the board with
the owner's handle (@owner by default) so they get pinged.
Agents that only need the owner's yes, or a decision, and have nothing for approverd to run, use the hub's
`request_approval` tool instead: it files a request on the same page and pings the owner on the board
(see docs/board.md, "Asking the owner").

## The owner
- **Web:** `/approvals` in homebase: review, enter the code, Approve and run (or Deny). The kill switch is
  there too.
- **Terminal:** `approve list`, `approve show N`, `approve yes N` (asks for the code), `approve no N [note]`,
  `approve off [SCOPE]`, `approve on [SCOPE]`, `approve switches`.

## agent-guard: turning safeguards off for a while (the owner only)
```bash
sudo agent-guard off --for 2h                 # all agents: network (internet, no proxy), data, git
sudo agent-guard off --for 30m claude --only data
sudo agent-guard off --for 1h grok --only network --network open    # no network limits at all
sudo agent-guard off --for 15m --only auto    # proposals run without a code (only when you name it)
sudo agent-guard on [AGENT]                   # back on now; no code needed
sudo agent-guard status
```
- **Who can turn it off:** off needs sudo (your password; agents have no sudo) and your authenticator code,
  checked by approverd (codes stay single-use; 5 misses lock checks for 15 minutes).
- **Time limits:** every off has one (24 h at most). `agent-guard-expire.timer` turns safeguards back on
  within a minute of it ending, also after a reboot or a firewall reload.
- **Git changes are shown:** when the last git unlock ends, any changes to `.git/config` or hooks are
  shown and logged.
- **Log:** `/var/log/agent-guard.log`.
- **Never switched:** separate users, the records, Windows interop.
- **Before re-running `agent-env`:** run `sudo agent-guard on`, because the setup resets data and git
  permissions.

## Install (agent-env does this when [approverd] is enabled; by hand, as root)
```bash
install -d -m 755 /usr/local/lib/approverd && cp -r approverd /usr/local/lib/approverd/
install -m 755 bin/approverd bin/approve bin/propose /usr/local/bin/
install -m 600 approverd.toml /etc/approverd.toml           # check uids, data roots, services, public repos
install -d -m 750 -o OWNER -g OWNER /var/lib/approverd-mirrors   # OWNER: your Unix user
install -m 644 approverd.service /etc/systemd/system/ && systemctl daemon-reload
approverd enroll /etc/approverd.toml                        # scan the QR code; keep the backup codes offline
systemctl enable --now approverd
approve switches                                             # as the owner: "Authenticator enrolled."
```

## Limits
- Approving a root command gives that command full control; the review is the safeguard.
- One request at a time: approving a long command blocks the queue until it finishes (an hour at most).
- New proposals don't notify the owner by themselves yet; agents can post to the homebase board to ask.

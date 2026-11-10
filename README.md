# Study Hub

A small always-on website on homebox's tailnet. People on the tailnet sign in
with a username and a 4-digit PIN, then open Jak's practice tools. Each
account has its own progress, chatbot, and history for every tool.

The architecture, adapter interface, and chat contract are in [SPEC.md](SPEC.md).
Read that before adding a tool or implementing the ml_practice mount.

## URLs

- http://100.64.0.10:8080/
- http://homebox.example.ts.net:8080/

The process binds only the tailnet address. It is served over HTTP; Tailscale
encrypts the trip.

## Run

```bash
cd ~/code/study_hub
uv sync --group dev
uv run pytest
uv run study-hub                 # foreground
systemctl --user status study-hub
```

User data lives in `~/.local/share/study_hub/` (SQLite + per-user directories),
not in this repo. Do not add a GitHub remote or commit that directory.

Admin:

```bash
uv run study-hub-admin list
uv run study-hub-admin reset-pin USERNAME
uv run study-hub-admin delete USERNAME
uv run study-hub-admin make-admin USERNAME
```

The first account created on a fresh database is the admin.

## Tools

| id | kind | status |
|---|---|---|
| `ml_practice` | app | live; per-user studio via the hub adapter |
| `study_app` | static | live; files served from `~/code/study_app` |
| `sci101-exam-3` | static | live; files outside git in `tool_content/` |

To add another static study tool, see [ADDING_TOOLS.md](ADDING_TOOLS.md).
Private exam files go in `~/.local/share/study_hub/tool_content/`, not in git.

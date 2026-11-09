# Study Hub

A small always-on website on homebox's tailnet. People on the tailnet sign in
with a username and a 4-digit PIN, then open Jak's practice tools. Each
account has its own progress (and, once chat is wired, its own chatbot and
history) for every tool.

The architecture, adapter interface, and chat contract are in [SPEC.md](SPEC.md).
Read that before adding a tool or implementing the ml_practice mount / chat.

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
| `ml_practice` | app | registered; adapter comes in a later change |
| `study_app` | static | live; files served from `~/code/study_app` |

To add another static study tool, drop a `tools/<id>/tool.toml` (see SPEC.md
"Adding a tool") and restart the service.

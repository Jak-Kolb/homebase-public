# Adding a study tool

This hub can serve any static HTML/JS trainer (and app tools like ML Practice).
Exam content is private: it lives on homebox outside git, never in `study_hub` or
in the `study_tool` repo's commit history.

## Never copy

- `materials/` — course PDFs, slides, and other copyrighted instructor files
- Anything the `study_tool` repo itself does not commit (its policy is that
  exams are never committed)
- Secrets, API keys, or other users' progress databases

Do not modify the Mac `study_tool` repo just to add a tool here.

## Copy a study_tool exam from the Mac

On the Mac, from a terminal (replace the exam folder name):

```bash
SRC="$HOME/Desktop/Coding/GitHub/study_tool/exams/sci101-exam-3"
ID="sci101-exam-3"
DEST="~/.local/share/study_hub/tool_content/$ID"

ssh homebox "mkdir -p $DEST/www && chmod 700 ~/.local/share/study_hub $DEST"
scp "$SRC/${ID}.html" "homebox:$DEST/www/"
scp "$SRC/README.md" "$SRC/workspace/content.js" "homebox:$DEST/"
ssh homebox "cd $DEST && ln -sfn ${ID}.html www/index.html && chmod 600 www/${ID}.html content.js README.md"
```

Copy only:

- the built page (`<id>.html` — self-contained, figures already embedded)
- `workspace/content.js` (question bank, used for chatbot retrieval)
- `README.md` (exam scope notes for the tutor)

Then write `$DEST/tool.toml` on homebox (this file stays outside git):

```toml
id = "sci101-exam-3"
name = "SCI 101 · Exam 3"
description = "One or two sentences for the home-page card."
kind = "static"
root = "www"
sort = 3
allow_inline_scripts = true

[chat]
enabled = true
system_prompt = """You are a tutor for this exam. Use the retrieved exam
material and the README scope as ground truth. If something is not in the
course material, say so."""
history_limit = 40
context_files = ["README.md"]
retrieval_files = ["content.js"]
retrieval_budget_tokens = 9000
reasoning_effort = "low"
widget = true
```

`root = "www"` serves only the built page. Keep `content.js` and `README.md`
beside `tool.toml` (not inside `www/`) so the question bank is not a static URL. The hub's localStorage shim namespaces each user's keys (the SCI 101
Exam 3 trainer uses `sci101_exam_3_v1`) and syncs them to the server.

Restart:

```bash
ssh homebox 'systemctl --user restart study-hub'
```

The card appears at http://studyhub.example.com/ after login (http://100.64.0.10:8080/ still works). Chat context is
per user and per tool. The Ask widget sends the visible question/card text
with each message. `content.js` is parsed into cards, quiz items, studies,
and similar chunks; BM25 picks the top matches under `retrieval_budget_tokens`
so a 300 KB bank never consumes the whole 32k window.

## Any other static HTML tool

Same idea: put the files in `~/.local/share/study_hub/tool_content/<id>/` with
a `tool.toml`, or under `<repo>/tools/<id>/` if nothing in them is private.
Small notes can use `context_files`. Large banks should use `retrieval_files`
(`.js` study_tool banks, `.json` chunk lists, or plain text). Set
`widget = false` to hide the docking Ask panel.

`STUDY_HUB_TOOLS_EXTRA_DIR` defaults to `~/.local/share/study_hub/tool_content`.
It can be a comma-separated list of directories. Each immediate subdirectory
that contains `tool.toml` becomes a tool. Extra dirs are loaded after
`<repo>/tools` and override the same id.

## App tools (like ml_practice)

Those use `kind = "app"` and an `adapter.py` in the git repo. They are not
added by this copy recipe; see SPEC.md.

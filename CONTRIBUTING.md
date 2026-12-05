# Contributing

    cd hub
    uv sync --group dev
    uv run pytest

- Keep changes small and focused, with a test for each behaviour you add or fix.
- No personal data, credentials or course material in commits, tests or examples (gitleaks runs
  in CI; `pre-commit install` runs it locally too).
- Example and test data must be public domain or written for the project.
- Test keys and tokens must not look like real ones in the source: build them from parts at runtime
  (`"sk-ant-" + "test-..."`). Before saying a change is ready to push, run `scripts/check-push`
  (agents too): it runs the same check as the maintainer's pre-push hook, plus gitleaks.
- Plugins are the place for anything specific to one installation (plugins/README.md).

# Contributing

    cd hub
    uv sync --group dev
    uv run pytest

- Keep changes small and focused, with a test for each behaviour you add or fix.
- No personal data, credentials or course material in commits, tests or examples (gitleaks runs
  in CI; `pre-commit install` runs it locally too).
- Example and test data must be public domain or written for the project.
- Plugins are the place for anything specific to one installation (plugins/README.md).

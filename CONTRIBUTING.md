# Contributing

    cd hub
    uv sync
    uv run homebase

The tests are kept in the development repository and aren't part of this one.

Publishing only goes one way. Each release here is one commit built from the development repository,
without its tests. Never pull or merge this repository's `main` back into it: that deletes the tests.

- Keep changes small and focused. Say how you checked each behaviour you add or fix.
- No personal data, credentials or course material in commits, tests or examples (gitleaks runs
  in CI; `pre-commit install` runs it locally too).
- Example and test data must be public domain or written for the project.
- Test keys and tokens must not look like real ones in the source: build them from parts at runtime
  (`"sk-ant-" + "test-..."`). Before saying a change is ready to push, run `scripts/check-push`
  (agents too): it runs the same check as the maintainer's pre-push hook, plus gitleaks.
- Plugins are the place for anything specific to one installation (plugins/README.md).

# Security

## Reporting a problem

Please report security issues privately through GitHub's "Report a vulnerability" (Security tab of
this repository) rather than in a public issue. You'll get an answer as soon as possible.

## How homebase protects you by default

- **Local only:** it listens on 127.0.0.1. Reaching it from other devices is opt-in and goes
  through a reverse proxy with HTTPS (docs/reverse-proxy.md). It answers only to the host names in
  `HOMEBASE_ALLOWED_HOSTS`.
- **Accounts:** passwords of at least 10 characters (scrypt). The owner account is made in the
  terminal, never on the web; everyone else needs a single-use invite. Repeated bad passwords lock
  the account and the address out for a while.
- **Access:** each user gets only the areas the owner turns on; checked on the server for every
  page, API call and tool, not just hidden in the menu.
- **Sessions:** HttpOnly, SameSite=Strict cookies, Secure over HTTPS; every write must come from
  the hub's own origin. A strict Content-Security-Policy applies to every page.
- **Forwarded headers** are believed only from `HOMEBASE_TRUSTED_PROXIES`.
- **Uploads:** parsed in a separate process with CPU, file-size and time limits, without network
  where the system allows, and with caps against decompression bombs. Uploaded HTML, SVG and XML
  are only downloaded, never shown inline.
- **The model:** your notes are passed to it as text, it has no tools in the web chat, and API keys
  are never shown or logged. A cloud model receives the passages it is given.
- **Agents:** MCP is off by default; agents use scoped tokens (stored hashed) and get no shell,
  file-write or admin tools. Board posts that look like credentials are refused.
- **Secrets in the repo:** gitleaks runs in CI.

## What it does not protect against

Someone who can read the data folder (`HOMEBASE_DATA_DIR`) or run code as the user homebase runs as
can read everything homebase stores. Keep the folder private (`homebase doctor` checks it) and the
machine patched.

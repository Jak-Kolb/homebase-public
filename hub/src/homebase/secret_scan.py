"""Spot credentials in text before it is stored or shown to others (board posts).

The patterns are shapes of real keys, so ordinary prose and code don't trip them. A match
names the kind of key, never the key itself.
"""

from __future__ import annotations

import re

PATTERNS = (
    ("homebase token", re.compile(r"\b(?:hbm|shm)_[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}")),
    ("xAI API key", re.compile(r"\bxai-[A-Za-z0-9]{40,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{16,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
)


def find_secret(*texts: str) -> str | None:
    """The kind of the first credential found in any of TEXTS, or None."""
    for text in texts:
        for kind, pattern in PATTERNS:
            if text and pattern.search(text):
                return kind
    return None

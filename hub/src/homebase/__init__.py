"""homebase: your course files, searchable and quizzable by a chatbot, on your own machine."""

import os

__version__ = "0.1.0"


def _accept_legacy_env() -> None:
    """Settings used to be STUDY_HUB_*; for one release those names still work. Each is copied to
    its HOMEBASE_* name unless that is already set."""
    for key, value in list(os.environ.items()):
        if key.startswith("STUDY_HUB_"):
            os.environ.setdefault("HOMEBASE_" + key[len("STUDY_HUB_"):], value)


_accept_legacy_env()

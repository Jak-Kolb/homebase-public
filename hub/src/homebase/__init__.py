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


def _no_sendfile() -> None:
    """Serve files by read-and-write, never loop.sendfile.

    aiohttp hands a file to loop.sendfile(request.transport). Behind a wrapping transport (the jakpc
    plugin's PROXY-protocol TLS listener) that raises "TypeError: transport should be
    _FlowControlMixin instance", which aiohttp does not catch: the response is cut short and the
    browser sees ERR_CONTENT_LENGTH_MISMATCH on every static file. Over TLS asyncio falls back to
    read-and-write anyway, so turning sendfile off costs nothing there. Set AIOHTTP_NOSENDFILE=""
    to opt back in. aiohttp reads this once at import, so also fix it if aiohttp is already loaded.
    """
    import sys

    os.environ.setdefault("AIOHTTP_NOSENDFILE", "1")
    loaded = sys.modules.get("aiohttp.web_fileresponse")
    if loaded is not None and os.environ["AIOHTTP_NOSENDFILE"]:
        loaded.NOSENDFILE = True


_no_sendfile()

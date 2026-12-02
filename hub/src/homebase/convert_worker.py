"""Child process for homebase.convert.convert_isolated: convert one file, print the result as JSON.

    python -m homebase.convert_worker PATH REL KIND TITLE
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path


def main() -> int:
    path, rel, kind, title = sys.argv[1:5]
    try:
        from PIL import Image

        from homebase import convert

        Image.MAX_IMAGE_PIXELS = convert.MAX_IMAGE_PIXELS  # larger images raise DecompressionBombError
        result = convert._convert_uncached(Path(path), rel, kind, title)
    except convert.ConvertError as exc:
        result = convert.IndexResult(status="failed", error=str(exc), title=title)
    except Exception as exc:  # noqa: BLE001 - report, never crash silently
        result = convert.IndexResult(status="failed", error=f"Could not convert this file ({type(exc).__name__}).",
                                     title=title)
    sys.stdout.write(json.dumps(asdict(result)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

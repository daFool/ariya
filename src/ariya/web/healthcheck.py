"""Container healthcheck script for the Ariya web application."""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    port = os.environ.get("WEB_PORT", "5000").strip() or "5000"
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=4.0) as response:
            if response.status == 200:
                return 0
            sys.stderr.write(f"Web healthcheck returned HTTP {response.status}\n")
            return 1
    except urllib.error.HTTPError as exc:
        sys.stderr.write(f"Web healthcheck returned HTTP {exc.code}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Web healthcheck failed: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

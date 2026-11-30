"""Package entrypoint (python -m ariya)."""

from __future__ import annotations

import asyncio
import sys

from ariya.app import run_application
from ariya.config import Settings


def main() -> int:
    settings = Settings.from_env()
    try:
        asyncio.run(run_application(settings))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

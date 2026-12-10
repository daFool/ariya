"""Development CLI entry point (`python -m ariya.web`)."""

from __future__ import annotations

from ariya.web.app import create_app
from ariya.web.config import WebSettings


def main() -> None:
    settings = WebSettings.from_env()
    app = create_app(settings=settings)
    app.run(host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()

"""WSGI entry point for Gunicorn (`gunicorn ariya.web.wsgi:app`)."""

from __future__ import annotations

from ariya.web.app import create_app

app = create_app()

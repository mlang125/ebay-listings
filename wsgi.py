"""The web app for a production server (gunicorn wsgi:app); see deploy/README.md. One worker process:
draft jobs and search results live in memory, so the threads must share it."""

from web import create_app

app = create_app()

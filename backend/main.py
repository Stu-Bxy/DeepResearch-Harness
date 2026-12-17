"""Backward-compatible ASGI entry point; prefer ``api.main:app``."""

from api.main import app

__all__ = ["app"]

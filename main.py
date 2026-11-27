"""ASGI entrypoint shim for PaaS runners (e.g. uvicorn main:app)."""

from glm2api.server import app

__all__ = ["app"]
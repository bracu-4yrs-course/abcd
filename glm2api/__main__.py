"""Run the proxy: ``python -m glm2api``."""

import uvicorn

from .config import settings

if __name__ == "__main__":
    uvicorn.run("glm2api.server:app", host=settings.host, port=settings.port,
                log_level="debug" if settings.debug else "info")

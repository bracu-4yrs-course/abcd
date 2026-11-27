"""Runtime configuration, sourced from environment variables (.env supported)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_list(name: str) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _resolve_data_dir() -> str:
    """Prefer HF's persistent mount at /data (added June 2026); fall back to ./data."""
    explicit = os.getenv("DATA_DIR")
    candidates = [explicit] if explicit else ["/data", os.path.join(os.getcwd(), "data")]
    for c in candidates:
        if not c:
            continue
        try:
            os.makedirs(c, exist_ok=True)
            testfile = os.path.join(c, ".write_test")
            with open(testfile, "w") as fh:
                fh.write("ok")
            os.remove(testfile)
            return c
        except OSError:
            continue
    # last resort
    d = os.path.join(os.getcwd(), "data")
    os.makedirs(d, exist_ok=True)
    return d


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader (no external dependency)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)


@dataclass
class Settings:
    # Our proxy's own API keys (clients send `Authorization: Bearer <key>`).
    # Empty => proxy is open (no auth).
    api_keys: list[str] = field(default_factory=lambda: _env_list("GLM2API_KEYS"))

    # Registered chat.z.ai JWT(s) for high-tier models (glm-5.2 etc.). Optional.
    # If empty, the proxy mints anonymous guest tokens (only glm-4.7 is reachable).
    upstream_tokens: list[str] = field(
        default_factory=lambda: _env_list("ZAI_UPSTREAM_TOKENS")
    )

    # Captcha strategy: "factory" (FeiLin value factory — browserless mints,
    # one Playwright harvest per ~100 min, falls back to the browser worker),
    # "browser" (headless Playwright worker), "manual" (read params from a
    # file/queue), or "none" (omit — only works if enable_captcha off).
    captcha_provider: str = os.getenv("CAPTCHA_PROVIDER", "factory")
    # Size of the warm browser-context pool used to mint captcha tokens.
    captcha_pool_size: int = int(os.getenv("CAPTCHA_POOL_SIZE", "2"))
    # File the "manual" provider reads newline-delimited params from.
    captcha_manual_file: str = os.getenv("CAPTCHA_MANUAL_FILE", "captcha_params.txt")

    upstream_base: str = os.getenv("ZAI_BASE", "https://chat.z.ai")
    fe_version: str = os.getenv("ZAI_FE_VERSION", "prod-fe-1.1.79")
    region: str = os.getenv("ZAI_REGION", "overseas")
    user_agent: str = os.getenv(
        "ZAI_UA",
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/143.0.0.0 Mobile Safari/537.36",
    )

    # Persistent data directory (SQLite DB + state). /data on HF Spaces.
    data_dir: str = field(default_factory=_resolve_data_dir)
    # Login slide-captcha strategy: "auto" (CV solver), "manual" (human via noVNC),
    # or "hybrid" (auto first, fall back to manual).
    login_captcha_mode: str = os.getenv("LOGIN_CAPTCHA_MODE", "hybrid")
    # Seconds to wait for a human/auto login to complete before giving up.
    login_timeout: int = int(os.getenv("LOGIN_TIMEOUT", "300"))
    # noVNC iframe URL the dashboard embeds (set by the Docker/HF layer).
    novnc_url: str = os.getenv(
        "NOVNC_URL",
        "/novnc/vnc.html?autoconnect=true&resize=remote&path=novnc/websockify",
    )

    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8788"))
    # Seconds to wait on the upstream stream before giving up.
    request_timeout: float = float(os.getenv("REQUEST_TIMEOUT", "180"))
    # How many times to retry a single completion if the captcha is rejected
    # (FRONTEND_CAPTCHA_REQUIRED) — each retry mints a fresh captcha token.
    captcha_retries: int = int(os.getenv("CAPTCHA_RETRIES", "2"))
    debug: bool = os.getenv("DEBUG", "").lower() in ("1", "true", "yes")


_load_dotenv()
settings = Settings()

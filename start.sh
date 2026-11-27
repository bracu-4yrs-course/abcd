#!/usr/bin/env bash
# Single-process entrypoint (dpsk-style): uvicorn on 0.0.0.0:7860, launched
# under Xvfb so the captcha minter can run HEADED Chromium (Aliyun's traceless
# scoring rejects headless/synthetic mints; headed-under-Xvfb passes — see
# captcha_worker.py). Browsers launch on demand, then close.
set -e

DATA_DIR="${DATA_DIR:-/data}"
mkdir -p "$DATA_DIR" 2>/dev/null || true

echo "glm2api boot: port=${PORT:-7860} data_dir=$DATA_DIR (uvicorn + Xvfb; headed captcha minter)"

# Start Xvfb directly (xvfb-run hangs silently in this container — no xauth
# dance, no wrapper process; if Xvfb dies the app still boots, only the
# captcha minter degrades).
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
export DISPLAY=:99
sleep 1
echo "Xvfb status: $(pgrep -x Xvfb >/dev/null && echo running || echo FAILED — captcha minter will fall back)"

exec python -u -m glm2api

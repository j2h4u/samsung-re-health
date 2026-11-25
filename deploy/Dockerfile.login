FROM ghcr.io/j2h4u/playwright-chromium-runtime:pw-1.65.2

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/tmp/samsung-browser \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends dbus-x11 desktop-file-utils libglib2.0-bin novnc websockify x11vnc xdg-utils \
    && apt-get clean \
    && find /var/lib/apt/lists -type f -delete
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY deploy/login.py ./login.py
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.4,source=/uv,target=/usr/local/bin/uv \
    UV_LINK_MODE=copy uv sync --locked --no-dev --no-editable --no-cache \
    && install -d -m 0700 -o 1000 -g 1000 "$HOME"

USER 1000:1000
CMD ["dbus-run-session", "--", "xvfb-run", "-a", "-s", "-screen 0 1280x800x24", "python", "/app/login.py"]

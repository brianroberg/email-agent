# An exact patch release, 3.12.12 or later. Before 3.12.12 the standard
# library's html.parser takes time quadratic in crafted markup (gh-135462):
# 23 to 30 s for one 50,000-character HTML-only message on the relay route,
# measured. With the floating `3.12-slim` tag the image's Python was whatever
# had last been pulled. To bump: change the patch number to a newer
# `3.12.x-slim` tag that exists; tests/test_thread_relay.py refuses one
# below 3.12.12 or a tag without a patch number.
FROM python:3.12.16-slim

WORKDIR /app

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy dependency files first for better caching
COPY pyproject.toml uv.lock ./

# Install dependencies
RUN uv sync --frozen --no-dev

# Copy application code
COPY *.py ./

EXPOSE 8081

CMD ["uv", "run", "uvicorn", "email_server:app", "--host", "0.0.0.0", "--port", "8081"]

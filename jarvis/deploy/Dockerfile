FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JARVIS_DATA_DIR=/data

WORKDIR /app
RUN groupadd --system jarvis \
    && useradd --system --gid jarvis --home-dir /data jarvis \
    && mkdir -p /data \
    && chown jarvis:jarvis /data

COPY pyproject.toml README.md ./
COPY jarvis ./jarvis
# Local MCP scripts intentionally live only in Dockerfile.mcp sandboxes.  The
# control-plane image can attach approved remote HTTPS servers, but cannot launch
# an unsandboxed stdio server from this image.
RUN pip install --no-cache-dir .

USER jarvis
VOLUME ["/data"]
EXPOSE 8765
CMD ["uvicorn", "jarvis.core.api:app", "--host", "0.0.0.0", "--port", "8765"]

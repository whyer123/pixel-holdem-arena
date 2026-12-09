# Pixel Hold'em Arena server. Runs as the user given at `docker run --user` (see deploy/arena.sh),
# with all state (accounts, hand histories) in the /data volume.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MATCH_LOG_DIR=/data \
    MATCH_ACCOUNTS_DB=/data/accounts.db \
    MATCH_TOKENS=/data/secrets/match_tokens.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server ./server
COPY web ./web

EXPOSE 8100
# 0.0.0.0 is only inside the container network: deploy/arena.sh never publishes this port on the host.
CMD ["python", "-m", "uvicorn", "server.match:app", "--host", "0.0.0.0", "--port", "8100", "--ws-max-size", "65536"]

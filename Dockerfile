FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ENERGY_DB=/data/energy.db \
    AUTO_SEED=1 \
    ENABLE_DEMO_ADMIN=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY scripts /app/scripts

# SQLite data directory on a mounted volume.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# Seed the demo catalog (idempotent; no-op when the volume already has data),
# then serve the API.
CMD ["sh", "-c", "python -m app.seed && uvicorn app.main:app --host 0.0.0.0 --port 8000"]

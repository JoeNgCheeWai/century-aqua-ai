FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# engine/ (the portable cognitive core) and domains/ (the domain plugins: prompts, tool definitions, JIT scope, RAG namespace) are imported and read by app/ at startup.
# Without these two COPY lines the container fails on its first import of engine.plugin.
COPY engine ./engine
COPY domains ./domains
# scripts/ is needed for two things in THIS image: the admin router (app/api/admin/ingestion.py) imports
# scripts/sustainable_fetcher.py by path to trigger a run from the web service, and the Sustainable Fetcher
# Render Cron Job (render.yaml, service caip-sustainable-fetcher) builds from this SAME Dockerfile and runs
# `python scripts/sustainable_fetcher.py --once` as its command. Without this COPY both would fail to start.
COPY scripts ./scripts

RUN useradd --create-home appuser
# The Trajectory Exporter (ENABLE_TRAJECTORY_EXPORT, default off) writes to /app/training_data by default. WORKDIR /app is owned by root, so without this the non-root user cannot create it and every
# export fails (logged as PermissionError). The container's disk is EPHEMERAL on Render: anything written here is lost on a restart or deploy. For data worth keeping, set TRAJECTORY_EXPORT_PATH to a
# persistent disk, or replace the sink (see engine/governance/trajectory_exporter.py).
RUN mkdir -p /app/training_data && chown appuser:appuser /app/training_data
USER appuser

EXPOSE 8000

# Render/Railway inject $PORT; fall back to 8000 locally.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

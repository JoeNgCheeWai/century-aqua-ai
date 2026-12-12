FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# scripts/ is needed for two things in THIS image: the admin router (app/api/admin/ingestion.py) imports
# scripts/sustainable_fetcher.py by path to trigger a run from the web service, and the Sustainable Fetcher
# Render Cron Job (render.yaml, service caip-sustainable-fetcher) builds from this SAME Dockerfile and runs
# `python scripts/sustainable_fetcher.py --once` as its command. Without this COPY both would fail to start.
COPY scripts ./scripts

RUN useradd --create-home appuser
USER appuser

EXPOSE 8000

# Render/Railway inject $PORT; fall back to 8000 locally.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/scripts \
    PORT=8080

RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends p7zip-full ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir telethon cryptg pillow

COPY scripts/ /app/scripts/

EXPOSE 8080

CMD ["python", "scripts/worker_webhook_server.py"]

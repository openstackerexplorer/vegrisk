FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    VEGRISK_DATA_DIR=/data VEGRISK_DB=/data/vegrisk.db

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY vegrisk ./vegrisk
COPY web ./web
COPY config ./config
COPY tests ./tests

VOLUME ["/data"]
EXPOSE 8000
# Build the demo on first start, then serve the API and web app.
CMD ["sh", "-c", "[ -f /data/vegrisk.db ] || python -m vegrisk.cli demo; python -m vegrisk.cli serve --port 8000"]

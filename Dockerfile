FROM python:3.13-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

RUN useradd --create-home --uid 1000 bot \
    && mkdir -p /tmp/telegram-descargas \
    && chown -R bot:bot /app /tmp/telegram-descargas

USER bot
ENV PYTHONUNBUFFERED=1 \
    DOWNLOAD_TMP=/tmp/telegram-descargas \
    PORT=10000

EXPOSE 10000
CMD ["python", "bot.py"]

FROM python:3.13-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*

# Deno: yt-dlp lo usa como motor de JavaScript para YouTube.
ARG DENO_VERSION=v2.9.9
RUN set -eux; \
    case "$(uname -m)" in \
        x86_64) deno_arch=x86_64 ;; \
        aarch64|arm64) deno_arch=aarch64 ;; \
        *) echo "arquitectura no soportada: $(uname -m)" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/deno.zip \
        "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-${deno_arch}-unknown-linux-gnu.zip"; \
    unzip -q /tmp/deno.zip -d /usr/local/bin; \
    rm /tmp/deno.zip; \
    chmod 755 /usr/local/bin/deno; \
    deno --version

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
    PORT=10000 \
    DENO_DIR=/tmp/deno-cache

EXPOSE 10000
CMD ["python", "bot.py"]

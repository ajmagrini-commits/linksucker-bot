#!/usr/bin/env python3
"""Bot personal de Telegram: descarga video/audio de Instagram, TikTok y Facebook."""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import json
import logging
import os
import signal
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import Conflict, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

BASE = Path(__file__).resolve().parent
OWNER_PATH = BASE / "owner.json"
TMP_DIR = Path(os.environ.get("DOWNLOAD_TMP", str(BASE / "tmp")))
COOKIES_PATH = Path(os.environ.get("COOKIES_PATH", str(BASE / "cookies.txt")))
HEARTBEAT_PATH = BASE / "heartbeat"
HEARTBEAT_SECS = 60
MAX_BYTES = 49 * 1024 * 1024
PENDING_TTL = 2 * 60 * 60
SEEN_TTL = 30 * 60
SEEN_MAX = 4096
WEBHOOK_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

# id de update ya procesado -> ts (antiduplicados en memoria)
_SEEN_UPDATES: dict[int, float] = {}
# True cuando el bot corre en modo webhook (no matar el proceso por Conflict de getUpdates)
WEBHOOK_MODE = False

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
SUPPORTED_HOSTS = (
    "instagram.com",
    "instagr.am",
    "tiktok.com",
    "tiktokv.com",
    "vt.tiktok.com",
    "vm.tiktok.com",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "fb.gg",
    "twitter.com",
    "x.com",
    "t.co",
    "pinterest.com",
    "pin.it",
    "youtube.com",
    "youtu.be",
)
SUPPORTED_TEXT = "Instagram, TikTok, Facebook, X, Pinterest o YouTube"
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".gif"}
PHOTO_MAX_BYTES = 10 * 1024 * 1024

FORMAT_TRIES = (
    (
        "bv*[ext=mp4][filesize<49M]+ba[ext=m4a]/"
        "b[ext=mp4][filesize<49M]/"
        "bv*[filesize<49M]+ba/"
        "b[filesize<49M]/"
        "bv*[ext=mp4]+ba[ext=m4a]/"
        "b[ext=mp4]/"
        "bv*+ba/b"
    ),
    (
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
        "bv*[height<=720]+ba/"
        "b[height<=720]"
    ),
    (
        "bv*[height<=480][ext=mp4]+ba[ext=m4a]/"
        "bv*[height<=480]+ba/"
        "b[height<=480]"
    ),
    "wv*+ba/w",
)

# YouTube: preferir H.264 + AAC en MP4 (compatible con Telegram) por debajo de ~48 MB.
YOUTUBE_FORMAT_TRIES = (
    (
        "bv*[vcodec^=avc1][filesize<48M]+ba[acodec^=mp4a]/"
        "b[vcodec^=avc1][filesize<48M]/"
        "bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/"
        "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"
    ),
    (
        "bv*[vcodec^=avc1][height<=720]+ba[acodec^=mp4a]/"
        "b[height<=720]/"
        "bv*[height<=720]+ba/b"
    ),
    (
        "bv*[height<=480]+ba[acodec^=mp4a]/"
        "bv*[height<=480]+ba/"
        "b[height<=480]/b"
    ),
    "wv*[height<=360]+wa/wv*+wa/w",
)

# id corto -> {url, title, chat_id, ts}
PENDING: dict[str, dict] = {}

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("descargas")


def _owner_from_env() -> int | None:
    raw = os.environ.get("OWNER_ID", "").strip()
    if not raw:
        return None
    return int(raw)


def load_owner() -> int | None:
    try:
        env_owner = _owner_from_env()
    except ValueError:
        log.error("OWNER_ID no es un número entero")
        return None
    if env_owner is not None:
        return env_owner
    if not OWNER_PATH.exists():
        return None
    try:
        data = json.loads(OWNER_PATH.read_text(encoding="utf-8"))
        chat_id = data.get("chat_id")
        return int(chat_id) if chat_id is not None else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def save_owner(chat_id: int, username: str | None) -> None:
    # En Render el disco es efímero: si hay OWNER_ID, ese valor manda y no se escribe archivo.
    if os.environ.get("OWNER_ID", "").strip():
        return
    payload = {
        "chat_id": chat_id,
        "username": username,
        "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    OWNER_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def is_owner(update: Update) -> bool:
    owner = load_owner()
    if owner is None:
        return False
    chat = update.effective_chat
    user = update.effective_user
    if chat is not None and chat.id == owner:
        return True
    if user is not None and user.id == owner:
        return True
    return False


def host_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def is_supported(url: str) -> bool:
    host = host_of(url)
    if not host:
        return False
    if any(host == d or host.endswith("." + d) for d in SUPPORTED_HOSTS):
        return True
    if host.startswith("pinterest."):
        return True
    return False


def extract_url(text: str | None) -> str | None:
    if not text:
        return None
    for raw in URL_RE.findall(text):
        url = raw.rstrip(").,;!?»\"'")
        if is_supported(url):
            return url
    return None


def sanitize_error(err: BaseException | str, limit: int = 300) -> str:
    """Mensaje de error sin URLs, cookies ni tokens, recortado para el registro."""
    msg = " ".join(str(err).split())
    msg = _SECRET_KV_RE.sub(lambda m: m.group(1) + "=<oculto>", msg)
    msg = _URL_ANY_RE.sub("<url>", msg)
    msg = _LONG_TOKEN_RE.sub("<oculto>", msg)
    if len(msg) > limit:
        msg = msg[:limit] + "…"
    return msg


def describe_error(err: BaseException) -> str:
    return f"{type(err).__name__}: {sanitize_error(err)}"


_URL_ANY_RE = re.compile(r"(?:https?://|www\.)[^\s'\"<>]+", re.I)
_SECRET_KV_RE = re.compile(
    r"\b(cookie|cookies|set-cookie|sessionid|csrftoken|ds_user_id|authorization|"
    r"token|sid|sapisid|hsid|ssid|apisid|login_info|visitor_info1_live|po_token)"
    r"\s*[=:]\s*[^\s;]+",
    re.I,
)
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{40,}\b")


def human_error(err: BaseException | str) -> str:
    e = str(err).lower()
    if "not a bot" in e or "confirm you’re not" in e or "confirm you're not" in e:
        return (
            "YouTube pidió verificar que no soy un bot. "
            "Intente más tarde o con otro enlace."
        )
    private_hints = (
        "private",
        "login required",
        "login_required",
        "sign in",
        "only available",
        "not available",
        "http error 403",
        "http error 401",
        "401 unauthorized",
        "unauthorized",
        "authrequired",
        "logged in",
        "cookies",
        "cookie",
        "friends only",
        "join this",
        "restricted",
        "this content isn't available",
        "this content isn",
        "rate-limit",
        "rate_limit",
    )
    if any(x in e for x in private_hints):
        return (
            "No pude descargarlo. Puede que sea privado "
            "o que esa red pida iniciar sesión."
        )
    if any(
        x in e
        for x in (
            "unsupported url",
            "no video",
            "no media",
            "cannot parse",
            "not a valid url",
            "unsupported",
        )
    ):
        return "No encontré un video en ese enlace, o no está soportado."
    if "timed out" in e or "timeout" in e:
        return "La descarga tardó demasiado. Intente de nuevo en un momento."
    return "No pude descargar ese enlace. Intente con otro o más tarde."


def is_youtube(url: str) -> bool:
    host = host_of(url)
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def is_instagram(url: str) -> bool:
    host = host_of(url)
    return any(host == d or host.endswith("." + d) for d in ("instagram.com", "instagr.am"))


# Cookies: COOKIES_PATH (archivo, p. ej. secreto montado) sigue funcionando.
# Además, en Render gratis se pueden pegar cookies en base64 en variables de entorno:
# COOKIES_B64 (todas las redes), INSTAGRAM_COOKIES_B64 y YOUTUBE_COOKIES_B64.
_COOKIE_ENV_FILES: dict[str, Path] = {}
_COOKIES_PREPARED = False


def _decode_cookies_b64(raw: str) -> bytes | None:
    compact = "".join(raw.split())
    if not compact:
        return None
    try:
        data = base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True)
    except (binascii.Error, ValueError):
        try:
            data = base64.urlsafe_b64decode(compact + "=" * (-len(compact) % 4))
        except (binascii.Error, ValueError):
            return None
    if b"\t" not in data and b"Netscape" not in data:
        return None
    return data


def prepare_cookie_env() -> None:
    """Decodifica las cookies en base64 a archivos temporales con permisos 0600."""
    global _COOKIES_PREPARED
    _COOKIES_PREPARED = True
    for name in ("COOKIES_B64", "INSTAGRAM_COOKIES_B64", "YOUTUBE_COOKIES_B64"):
        raw = os.environ.get(name, "")
        if not raw.strip():
            _COOKIE_ENV_FILES.pop(name, None)
            continue
        data = _decode_cookies_b64(raw)
        if data is None:
            log.warning("%s no es base64 de un cookies.txt válido; se ignora", name)
            _COOKIE_ENV_FILES.pop(name, None)
            continue
        try:
            fd, path = tempfile.mkstemp(prefix="cookies-", suffix=".txt")
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(data)
            os.chmod(path, 0o600)
        except OSError as exc:
            log.warning("No pude guardar las cookies de %s: %s", name, type(exc).__name__)
            continue
        _COOKIE_ENV_FILES[name] = Path(path)
        log.info("Cookies cargadas desde %s", name)


def cookies_for(url: str | None) -> Path | None:
    if not _COOKIES_PREPARED:
        prepare_cookie_env()
    order: list[str] = []
    if url and is_instagram(url):
        order.append("INSTAGRAM_COOKIES_B64")
    elif url and is_youtube(url):
        order.append("YOUTUBE_COOKIES_B64")
    order.append("COOKIES_B64")
    for name in order:
        path = _COOKIE_ENV_FILES.get(name)
        if path is not None and path.is_file() and path.stat().st_size > 0:
            return path
    if COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0:
        return COOKIES_PATH
    return None


def ytdlp_opts(outtmpl: str, url: str | None = None) -> dict:
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "restrictfilenames": True,
        "cachedir": False,
        "no_color": True,
        "overwrites": True,
    }
    cookie = cookies_for(url)
    if cookie is not None:
        opts["cookiefile"] = str(cookie)
    if url and is_youtube(url):
        # Sin cookies, YouTube a veces rechaza los clientes por defecto desde IP de
        # centro de datos; web_embedded y mweb sí entregaron formatos en las pruebas.
        opts["extractor_args"] = {
            "youtube": {"player_client": ["default", "web_embedded", "mweb"]}
        }
    return opts


def _newest_file(folder: Path) -> Path | None:
    files = [p for p in folder.iterdir() if p.is_file()]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def download_video(url: str, dest_dir: Path) -> tuple[Path, str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    last_err: BaseException | None = None
    too_big = False
    title = "video"

    for fmt in (YOUTUBE_FORMAT_TRIES if is_youtube(url) else FORMAT_TRIES):
        for leftover in dest_dir.iterdir():
            leftover.unlink(missing_ok=True)
        opts = ytdlp_opts(str(dest_dir / "%(id)s.%(ext)s"), url)
        opts["format"] = fmt
        opts["merge_output_format"] = "mp4"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    title = (info.get("title") or title)[:200]
                    prepared = Path(ydl.prepare_filename(info))
                else:
                    prepared = Path()
            path = prepared if prepared.is_file() else _newest_file(dest_dir)
            if path is None:
                raise RuntimeError("no se generó el archivo")
            # Tras un merge, el archivo final suele ser .mp4
            if not path.is_file():
                mp4 = path.with_suffix(".mp4")
                path = mp4 if mp4.is_file() else (_newest_file(dest_dir) or path)
            size = path.stat().st_size
            if size > MAX_BYTES:
                too_big = True
                path.unlink(missing_ok=True)
                continue
            if size == 0:
                path.unlink(missing_ok=True)
                raise RuntimeError("el archivo quedó vacío")
            return path, title
        except Exception as exc:  # noqa: BLE001 — se traduce al usuario
            last_err = exc
            continue

    if too_big and last_err is None:
        raise RuntimeError(
            "El video pesa más de 50 MB, el límite de Telegram para bots, "
            "y no pude bajarlo en una calidad menor."
        )
    if too_big:
        raise RuntimeError(
            "El video pesa más de 50 MB, el límite de Telegram para bots, "
            "y no pude bajarlo en una calidad menor."
        )
    raise last_err or RuntimeError("No pude descargar ese enlace.")


def download_audio(url: str, dest_dir: Path) -> tuple[Path, str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    opts = ytdlp_opts(str(dest_dir / "%(id)s.%(ext)s"), url)
    opts["format"] = "bestaudio/best"
    opts["postprocessors"] = [
        {
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }
    ]
    title = "audio"
    path: Path | None = None
    ytdlp_err: BaseException | None = None
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if isinstance(info, dict):
                title = (info.get("title") or title)[:200]
        mp3s = list(dest_dir.glob("*.mp3"))
        path = max(mp3s, key=lambda p: p.stat().st_mtime) if mp3s else _newest_file(dest_dir)
    except Exception as exc:  # noqa: BLE001
        ytdlp_err = exc

    if (path is None or not path.is_file()) and is_instagram(url) and instagram_shortcode(url):
        items, ig_title = download_instagram_public(url, dest_dir / "ig")
        ig_videos = [p for p, kind in items if kind == "video"]
        if ig_videos:
            out_mp3 = dest_dir / "instagram-audio.mp3"
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(ig_videos[0]),
                    "-vn",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    str(out_mp3),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0 and out_mp3.is_file():
                path = out_mp3
                title = (ig_title or title)[:200]

    if path is None or not path.is_file():
        if ytdlp_err is not None:
            raise ytdlp_err
        raise RuntimeError("no se pudo extraer el audio")
    if path.stat().st_size > MAX_BYTES:
        path.unlink(missing_ok=True)
        raise RuntimeError(
            "El audio pesa más de 50 MB, el límite de Telegram para bots."
        )
    return path, title


def cleanup_pending() -> None:
    now = time.time()
    expired = [k for k, v in PENDING.items() if now - v.get("ts", 0) > PENDING_TTL]
    for k in expired:
        PENDING.pop(k, None)


def store_pending(url: str, title: str, chat_id: int) -> str:
    cleanup_pending()
    job_id = uuid.uuid4().hex[:16]
    PENDING[job_id] = {
        "url": url,
        "title": title,
        "chat_id": chat_id,
        "ts": time.time(),
    }
    return job_id



def write_heartbeat() -> None:
    payload = str(int(time.time()))
    tmp = HEARTBEAT_PATH.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(HEARTBEAT_PATH)


async def heartbeat_loop(app: Application) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECS)
        try:
            await app.bot.get_me()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("Heartbeat getMe falló: %s: %s", type(exc).__name__, str(exc)[:200])
            continue
        write_heartbeat()


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    name = type(err).__name__ if err else "Error"
    msg = str(err)[:300] if err else ""
    log.warning("Error de Telegram: %s: %s", name, msg)
    if isinstance(err, Conflict) and not WEBHOOK_MODE:
        log.warning("Conflicto de getUpdates; termino el proceso para reiniciar")
        os.kill(os.getpid(), signal.SIGTERM)


async def post_init(app: Application) -> None:
    try:
        await app.bot.get_me()
        write_heartbeat()
    except Exception as exc:  # noqa: BLE001
        log.warning("getMe inicial falló: %s: %s", type(exc).__name__, str(exc)[:200])
    app.bot_data["_heartbeat_task"] = asyncio.create_task(
        heartbeat_loop(app), name="heartbeat"
    )


async def _log_webhook_info(app: Application, label: str) -> None:
    try:
        info = await app.bot.get_webhook_info()
        host = urlparse(info.url).netloc if info.url else ""
        log.info(
            "Webhook %s: url_set=%s host=%s pending=%s last_error=%s last_error_date=%s",
            label,
            bool(info.url),
            host or "-",
            info.pending_update_count,
            (info.last_error_message or "-")[:200],
            info.last_error_date.isoformat() if info.last_error_date else "-",
        )
    except Exception as exc:
        log.warning("getWebhookInfo (%s) falló: %s", label, describe_error(exc))


async def webhook_post_init(app: Application) -> None:
    await _log_webhook_info(app, "antes")

    async def _after() -> None:
        await asyncio.sleep(5)
        await _log_webhook_info(app, "despues")

    asyncio.create_task(_after(), name="webhook-diag")


async def post_shutdown(app: Application) -> None:
    task = app.bot_data.get("_heartbeat_task")
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


START_TEXT = (
    "Hola. Envíeme un enlace de Instagram, TikTok, Facebook, X, Pinterest o YouTube "
    "y le mando el video o las fotos. Si es un video, después puede pedir "
    "el audio en MP3 con el botón que aparece."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.message is None:
        return
    owner = load_owner()
    log.info(
        "cmd_start recibido: chat_id=%s owner_set=%s owner_match=%s",
        update.effective_chat.id,
        owner is not None,
        owner == update.effective_chat.id if owner is not None else False,
    )
    if owner is None:
        username = update.effective_user.username if update.effective_user else None
        save_owner(update.effective_chat.id, username)
        log.info("Dueño registrado: chat_id=%s", update.effective_chat.id)
        await update.message.reply_text(
            "Listo. Este bot queda vinculado a su cuenta.\n\n" + START_TEXT
        )
        return
    if not is_owner(update):
        return
    await update.message.reply_text(START_TEXT)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or not is_owner(update):
        return
    text = update.message.text or update.message.caption or ""
    url = extract_url(text)
    if not url:
        if text.startswith("/"):
            return
        await update.message.reply_text(
            "No vi un enlace de Instagram, TikTok, Facebook, X, Pinterest o YouTube. "
            "Péguemelo en un mensaje."
        )
        return
    await send_for_url(update, context, url)



def _media_kind(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def _collect_media_files(folder: Path) -> list[Path]:
    files: list[Path] = []
    if not folder.exists():
        return files
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith(".") or path.suffix.lower() in {".json", ".txt", ".part"}:
            continue
        if _media_kind(path) is None:
            continue
        if path.stat().st_size <= 0:
            continue
        files.append(path)
    files.sort(key=lambda p: (p.name, str(p)))
    return files


def download_with_gallery_dl(url: str, dest_dir: Path) -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "gallery_dl",
        "-D",
        str(dest_dir),
        "-f",
        "{num:>03}_{filename}.{extension}",
        "--restrict-filenames",
        "unix",
        "--http-timeout",
        "30",
        "-R",
        "3",
        "-q",
        "--no-input",
        "--no-colors",
    ]
    cookie = cookies_for(url)
    if cookie is not None:
        cmd.extend(["-C", str(cookie)])
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=180,
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "La descarga tardó demasiado. Intente de nuevo en un momento."
        ) from exc
    files = _collect_media_files(dest_dir)
    if files:
        return files
    err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    raise RuntimeError(err or "no se descargaron archivos")


IG_PAGE_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
IG_SHORTCODE_RE = re.compile(
    r"^/(?:[A-Za-z0-9_.]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,64})(?:/|$)"
)
IG_PAGE_MAX_BYTES = 8 * 1024 * 1024
IG_IMAGE_MAX_BYTES = 20 * 1024 * 1024
IG_HTTP_TIMEOUT = 25
_IG_JSON_RE = re.compile(
    r'<script type="application/json"[^>]*>(.*?)</script>', re.S
)


def instagram_shortcode(url: str) -> str | None:
    """Shortcode de una publicación/reel de Instagram; None si la URL no es válida."""
    try:
        parts = urlparse(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not is_instagram(url):
        return None
    m = IG_SHORTCODE_RE.match(parts.path or "")
    return m.group(1) if m else None


def _host_allowed(host: str | None, suffixes: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, suffixes: tuple[str, ...]) -> None:
        super().__init__()
        self.suffixes = suffixes

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        parts = urlparse(newurl)
        if parts.scheme != "https" or not _host_allowed(parts.hostname, self.suffixes):
            raise urllib.error.URLError("redirección a un destino no permitido")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _safe_fetch(url: str, suffixes: tuple[str, ...], max_bytes: int) -> bytes:
    parts = urlparse(url)
    if parts.scheme != "https" or not _host_allowed(parts.hostname, suffixes):
        raise RuntimeError("URL no permitida")
    opener = urllib.request.build_opener(_SafeRedirect(suffixes))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": IG_PAGE_UA,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with opener.open(req, timeout=IG_HTTP_TIMEOUT) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise RuntimeError("la respuesta es demasiado grande")
    return data


def _walk_dicts(obj):  # noqa: ANN001, ANN202
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_dicts(v)


def _find_ig_media(page: str, shortcode: str) -> dict | None:
    for m in _IG_JSON_RE.finditer(page):
        try:
            blob = json.loads(m.group(1))
        except ValueError:
            continue
        for d in _walk_dicts(blob):
            if d.get("code") == shortcode and (
                "carousel_media" in d or "image_versions2" in d or "video_versions" in d
            ):
                return d
    return None


def _stp_rank(url: str) -> tuple[int, int, int]:
    """Menor es mejor: sin recorte y sin reducción de tamaño primero."""
    m = re.search(r"[?&]stp=([^&]*)", url)
    stp = m.group(1) if m else ""
    cropped = 1 if re.search(r"(^|_)c\d", stp) else 0
    sm = re.search(r"[ps](\d+)x(\d+)", stp)
    if not sm:
        return cropped, 0, 0
    # Con reducción: después de las versiones sin reducir; entre ellas, la mayor.
    return cropped, 1, -(int(sm.group(1)) * int(sm.group(2)))


def _best_ig_image(node: dict) -> str | None:
    cands = (node.get("image_versions2") or {}).get("candidates") or []
    urls = [c.get("url") for c in cands if isinstance(c, dict) and c.get("url")]
    if urls:
        return sorted(urls, key=_stp_rank)[0]
    return node.get("display_uri") or None


def _best_ig_video(node: dict) -> str | None:
    versions = [v for v in (node.get("video_versions") or []) if isinstance(v, dict) and v.get("url")]
    if not versions:
        return None
    versions.sort(key=lambda v: v.get("type") or 999)
    return versions[0]["url"]


def _ig_ext(data: bytes, kind: str) -> str:
    if kind == "video":
        return ".mp4"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def download_instagram_public(url: str, dest_dir: Path) -> tuple[list[tuple[Path, str]], str]:
    """Fotos públicas de Instagram (y videos de carrusel) sin cookies.

    Lee la página pública de la publicación y toma las imágenes en alta
    resolución (o los videos) de los datos incrustados.
    """
    shortcode = instagram_shortcode(url)
    if not shortcode:
        raise RuntimeError("enlace de Instagram no reconocido")
    page = _safe_fetch(
        f"https://www.instagram.com/p/{shortcode}/",
        ("instagram.com",),
        IG_PAGE_MAX_BYTES,
    ).decode("utf-8", "replace")
    media = _find_ig_media(page, shortcode)
    if media is None:
        raise RuntimeError("no encontré la publicación pública de Instagram")
    children = media.get("carousel_media") or [media]
    dest_dir.mkdir(parents=True, exist_ok=True)
    items: list[tuple[Path, str]] = []
    cdn = ("cdninstagram.com", "fbcdn.net")
    for i, child in enumerate(children, start=1):
        if not isinstance(child, dict):
            continue
        video_url = _best_ig_video(child) if child.get("media_type") == 2 else None
        kind = "video" if video_url else "photo"
        media_url = video_url or _best_ig_image(child)
        if not media_url:
            continue
        limit = MAX_BYTES if kind == "video" else IG_IMAGE_MAX_BYTES
        try:
            data = _safe_fetch(html.unescape(media_url), cdn, limit)
        except Exception as exc:  # noqa: BLE001
            log.info("Instagram público: falló un elemento: %s", describe_error(exc))
            continue
        if not data:
            continue
        if kind == "video" and len(data) > MAX_BYTES:
            continue
        path = dest_dir / f"{i:03d}_{shortcode}{_ig_ext(data, kind)}"
        path.write_bytes(data)
        items.append((path, kind))
    if not items:
        raise RuntimeError("no se descargaron archivos de la publicación de Instagram")
    return items, ""


def plan_download(url: str, dest_dir: Path) -> tuple[list[tuple[Path, str]], str]:
    """Devuelve ([(path, kind), ...], title). Prefiere gallery-dl; yt-dlp para video."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    gdl_files: list[Path] = []
    gdl_err: BaseException | None = None
    youtube = is_youtube(url)
    if not youtube:
        try:
            gdl_files = download_with_gallery_dl(url, dest_dir / "gdl")
        except Exception as exc:  # noqa: BLE001
            gdl_err = exc
            log.info("gallery-dl falló: %s", describe_error(exc))

    photos = [p for p in gdl_files if _media_kind(p) == "photo"]
    videos = [p for p in gdl_files if _media_kind(p) == "video"]
    title = ""
    if photos:
        items = [(p, _media_kind(p) or "photo") for p in gdl_files if _media_kind(p)]
        return items, title
    if len(videos) > 1:
        return [(p, "video") for p in videos], title

    # Aunque gallery-dl falle con 401/login/cookies, se prueba yt-dlp antes de rendirse.
    yerr: BaseException | None = None
    try:
        path, title = download_video(url, dest_dir / "v")
        return [(path, "video")], title
    except Exception as exc:  # noqa: BLE001
        yerr = exc
        log.info("yt-dlp falló: %s", describe_error(exc))
    if len(videos) == 1:
        return [(videos[0], "video")], title

    ig_err: BaseException | None = None
    if is_instagram(url) and instagram_shortcode(url):
        try:
            return download_instagram_public(url, dest_dir / "ig")
        except Exception as exc:  # noqa: BLE001
            ig_err = exc
            log.info("Instagram público falló: %s", describe_error(exc))

    # Todos fallaron: se juntan los mensajes para que el aviso al usuario refleje
    # la causa real (p. ej. privado / pide iniciar sesión).
    detail = " | ".join(str(e) for e in (yerr, gdl_err, ig_err) if e is not None)
    raise RuntimeError(detail or "No pude descargar ese enlace.")


async def send_for_url(
    update: Update, context: ContextTypes.DEFAULT_TYPE, url: str
) -> None:
    message = update.message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    status = await message.reply_text("Descargando, un momento…")
    work = TMP_DIR / f"m-{uuid.uuid4().hex}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
        items, title = await asyncio.to_thread(plan_download, url, work)
        photos = [it for it in items if it[1] == "photo"]
        videos = [it for it in items if it[1] == "video"]
        if not photos and len(videos) == 1:
            await _send_single_video(message, chat, context, url, videos[0][0], title)
        else:
            await _send_media_items(message, chat, context, items, title)
            if videos:
                await _offer_audio_button(message, chat, url, title)
    except Exception as exc:  # noqa: BLE001
        log.info("Fallo al descargar %s: %s", host_of(url), describe_error(exc))
        msg = str(exc)
        if "50 MB" in msg:
            await message.reply_text(msg)
        else:
            await message.reply_text(human_error(exc))
    finally:
        if work.exists():
            for leftover in work.rglob("*"):
                if leftover.is_file():
                    leftover.unlink(missing_ok=True)
            for folder in sorted(work.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if folder.is_dir():
                    folder.rmdir()
            work.rmdir()
        try:
            await status.delete()
        except TelegramError:
            pass


async def _send_single_video(
    message, chat, context: ContextTypes.DEFAULT_TYPE, url: str, path: Path, title: str
) -> None:
    caption = title[:1024] if title else None
    try:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.UPLOAD_VIDEO)
        try:
            await message.reply_video(
                video=str(path),
                caption=caption,
                supports_streaming=True,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
        except TelegramError:
            await message.reply_document(
                document=str(path),
                caption=caption,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
    except Exception:
        raise
    await _offer_audio_button(message, chat, url, title)


async def _offer_audio_button(message, chat, url: str, title: str) -> None:
    job_id = store_pending(url, title, chat.id)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Audio MP3", callback_data=f"audio:{job_id}")]]
    )
    await message.reply_text("¿También quiere el audio?", reply_markup=keyboard)


async def _send_media_items(
    message, chat, context: ContextTypes.DEFAULT_TYPE, items: list[tuple[Path, str]], title: str
) -> None:
    caption_left = title[:1024] if title else None
    # Fotos que exceden el límite de Telegram salen como documento, aparte.
    groupable: list[tuple[Path, str]] = []
    overflow: list[Path] = []
    for path, kind in items:
        size = path.stat().st_size
        if kind == "photo" and size > PHOTO_MAX_BYTES:
            overflow.append(path)
        elif kind == "video" and size > MAX_BYTES:
            overflow.append(path)
        else:
            groupable.append((path, kind))

    await context.bot.send_chat_action(
        chat_id=chat.id,
        action=ChatAction.UPLOAD_PHOTO if any(k == "photo" for _, k in groupable) else ChatAction.UPLOAD_VIDEO,
    )

    if len(groupable) == 1:
        path, kind = groupable[0]
        cap = caption_left
        caption_left = None
        if kind == "photo":
            await message.reply_photo(
                photo=str(path),
                caption=cap,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
        else:
            await message.reply_video(
                video=str(path),
                caption=cap,
                supports_streaming=True,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
    else:
        for i in range(0, len(groupable), 10):
            chunk = groupable[i : i + 10]
            media = []
            for j, (path, kind) in enumerate(chunk):
                cap = caption_left if (i == 0 and j == 0) else None
                if cap:
                    caption_left = None
                if kind == "photo":
                    media.append(InputMediaPhoto(media=str(path), caption=cap))
                else:
                    media.append(
                        InputMediaVideo(
                            media=str(path),
                            caption=cap,
                            supports_streaming=True,
                        )
                    )
            if len(media) == 1:
                item = media[0]
                if isinstance(item, InputMediaPhoto):
                    await message.reply_photo(
                        photo=item.media,
                        caption=item.caption,
                        write_timeout=180,
                        read_timeout=180,
                        connect_timeout=60,
                    )
                else:
                    await message.reply_video(
                        video=item.media,
                        caption=item.caption,
                        supports_streaming=True,
                        write_timeout=180,
                        read_timeout=180,
                        connect_timeout=60,
                    )
            else:
                await context.bot.send_media_group(
                    chat_id=chat.id,
                    media=media,
                    write_timeout=180,
                    read_timeout=180,
                    connect_timeout=60,
                )

    for path in overflow:
        await message.reply_document(
            document=str(path),
            write_timeout=180,
            read_timeout=180,
            connect_timeout=60,
        )


async def send_video_for_url(
    update: Update, context: ContextTypes.DEFAULT_TYPE, url: str
) -> None:
    message = update.message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    status = await message.reply_text("Descargando el video, un momento…")
    work = TMP_DIR / f"v-{uuid.uuid4().hex}"
    work.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.UPLOAD_VIDEO)
        path, title = await asyncio.to_thread(download_video, url, work)
        caption = title[:1024] if title else None
        try:
            await message.reply_video(
                video=str(path),
                caption=caption,
                supports_streaming=True,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
        except TelegramError:
            await message.reply_document(
                document=str(path),
                caption=caption,
                write_timeout=180,
                read_timeout=180,
                connect_timeout=60,
            )
        job_id = store_pending(url, title, chat.id)
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Audio MP3", callback_data=f"audio:{job_id}")]]
        )
        await message.reply_text("¿También quiere el audio?", reply_markup=keyboard)
    except Exception as exc:  # noqa: BLE001
        log.info("Fallo al descargar video: %s", type(exc).__name__)
        msg = str(exc)
        if "50 MB" in msg:
            await message.reply_text(msg)
        else:
            await message.reply_text(human_error(exc))
    finally:
        if path is not None:
            Path(path).unlink(missing_ok=True)
        if work.exists():
            for leftover in work.iterdir():
                leftover.unlink(missing_ok=True)
            work.rmdir()
        try:
            await status.delete()
        except TelegramError:
            pass


async def on_audio_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not is_owner(update):
        await query.answer()
        return
    data = query.data or ""
    if not data.startswith("audio:"):
        await query.answer()
        return
    job_id = data.split(":", 1)[1]
    job = PENDING.get(job_id)
    if not job:
        await query.answer("Ese pedido ya no está disponible. Envíe el enlace de nuevo.")
        return
    chat = update.effective_chat
    if chat is None or job.get("chat_id") != chat.id:
        await query.answer()
        return
    await query.answer("Preparando el audio…")
    try:
        await query.edit_message_text("Preparando el audio, un momento…")
    except TelegramError:
        pass

    work = TMP_DIR / f"a-{uuid.uuid4().hex}"
    work.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.UPLOAD_DOCUMENT)
        path, title = await asyncio.to_thread(download_audio, job["url"], work)
        await context.bot.send_audio(
            chat_id=chat.id,
            audio=str(path),
            title=(title or "audio")[:64],
            write_timeout=180,
            read_timeout=180,
            connect_timeout=60,
        )
        PENDING.pop(job_id, None)
        try:
            await query.edit_message_text("Listo, aquí está el audio.")
        except TelegramError:
            pass
    except Exception as exc:  # noqa: BLE001
        log.info("Fallo al extraer audio: %s", describe_error(exc))
        msg = str(exc)
        text = msg if "50 MB" in msg else human_error(exc)
        try:
            await query.edit_message_text(text)
        except TelegramError:
            await context.bot.send_message(chat_id=chat.id, text=text)
    finally:
        if path is not None:
            Path(path).unlink(missing_ok=True)
        if work.exists():
            for leftover in work.iterdir():
                leftover.unlink(missing_ok=True)
            work.rmdir()


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def token_from_env() -> str:
    return (
        os.environ.get("TELEGRAM_TOKEN", "").strip()
        or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    )


def _env_port(default: int = 10000) -> int:
    raw = os.environ.get("PORT", "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError as exc:
        raise SystemExit("PORT debe ser un número") from exc
    if port <= 0 or port > 65535:
        raise SystemExit("PORT fuera de rango")
    return port


def _public_base_url() -> str:
    return (
        os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
        or os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    )


def _webhook_secret() -> str:
    return os.environ.get("WEBHOOK_SECRET", "").strip()


def _secret_token_header(secret: str) -> str | None:
    if WEBHOOK_SECRET_RE.fullmatch(secret):
        return secret
    return None


def _webhook_url_path(secret: str) -> str:
    return f"hook/{secret}"


def _remember_update(update_id: int) -> bool:
    """Marca el update_id. Devuelve True si ya se había visto."""
    now = time.time()
    stale = [k for k, ts in _SEEN_UPDATES.items() if now - ts > SEEN_TTL]
    for key in stale:
        _SEEN_UPDATES.pop(key, None)
    if update_id in _SEEN_UPDATES:
        return True
    if len(_SEEN_UPDATES) >= SEEN_MAX:
        oldest = min(_SEEN_UPDATES, key=_SEEN_UPDATES.get)  # type: ignore[arg-type]
        _SEEN_UPDATES.pop(oldest, None)
    _SEEN_UPDATES[update_id] = now
    return False


async def dedupe_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _remember_update(update.update_id):
        log.info("Update duplicado ignorado: %s", update.update_id)
        raise ApplicationHandlerStop


def _install_health_route() -> None:
    """Añade GET / y /health al servidor Tornado de PTB."""
    try:
        import tornado.web
        import telegram.ext._updater as updater_mod
        from telegram.ext._utils import webhookhandler
    except ImportError:
        log.warning("Falta el extra webhooks de python-telegram-bot; no hay ruta /")
        return

    if getattr(webhookhandler.WebhookAppClass, "_health_patched", False):
        return

    class HealthHandler(tornado.web.RequestHandler):
        def get(self) -> None:
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.write("ok")

        def head(self) -> None:
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.set_status(200)

    original_init = webhookhandler.WebhookAppClass.__init__

    def patched_init(self, webhook_path, bot, update_queue, secret_token=None):
        original_init(self, webhook_path, bot, update_queue, secret_token)
        self.add_handlers(
            r".*$",
            [
                (r"/", HealthHandler),
                (r"/health", HealthHandler),
            ],
        )

    webhookhandler.WebhookAppClass.__init__ = patched_init  # type: ignore[method-assign]
    webhookhandler.WebhookAppClass._health_patched = True  # type: ignore[attr-defined]
    updater_mod.WebhookAppClass = webhookhandler.WebhookAppClass


def _build_application(token: str, *, with_heartbeat: bool) -> Application:
    builder = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .connect_timeout(10)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(5)
        .media_write_timeout(180)
        .get_updates_connect_timeout(10)
        .get_updates_read_timeout(30)
        .get_updates_write_timeout(30)
        .get_updates_pool_timeout(5)
    )
    if with_heartbeat:
        builder = builder.post_init(post_init).post_shutdown(post_shutdown)
    else:
        builder = builder.post_init(webhook_post_init)
    app = builder.build()
    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, dedupe_update), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CallbackQueryHandler(on_audio_button, pattern=r"^audio:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


def run_dry(port: int, secret: str, listen: str, seconds: float | None) -> None:
    """Levanta el HTTP de webhook y / sin llamar a la API de Telegram."""
    import asyncio

    from telegram import Bot
    from telegram.ext._utils.webhookhandler import WebhookAppClass, WebhookServer

    _install_health_route()
    url_path = f"/{_webhook_url_path(secret)}" if secret else "/hook/dry"

    async def _run() -> None:
        bot = Bot("0:dry-run")
        queue: asyncio.Queue = asyncio.Queue()
        app = WebhookAppClass(url_path, bot, queue, secret_token=_secret_token_header(secret))
        server = WebhookServer(listen, port, app, None)
        ready = asyncio.Event()
        await server.serve_forever(ready=ready)
        await ready.wait()
        log.info("Dry-run escuchando en %s:%s (sin Telegram)", listen, port)
        if seconds is not None and seconds > 0:
            await asyncio.sleep(seconds)
        else:
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except (NotImplementedError, RuntimeError):
                    pass
            await stop.wait()
        await server.shutdown()

    asyncio.run(_run())


def main() -> None:
    global WEBHOOK_MODE
    dry = _truthy("DRY_RUN")
    token = token_from_env()
    if dry and not token:
        token = "0:dry-run"
    if not token:
        raise SystemExit("Falta TELEGRAM_TOKEN o TELEGRAM_BOT_TOKEN en el entorno.")

    raw_owner = os.environ.get("OWNER_ID", "").strip()
    if raw_owner:
        try:
            int(raw_owner)
        except ValueError as exc:
            raise SystemExit("OWNER_ID debe ser un número entero") from exc

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    prepare_cookie_env()
    port = _env_port()
    listen = os.environ.get("LISTEN", "0.0.0.0").strip() or "0.0.0.0"
    public_url = _public_base_url()
    secret = _webhook_secret()

    if dry:
        WEBHOOK_MODE = True
        seconds_raw = os.environ.get("DRY_RUN_SECS", "").strip()
        seconds = float(seconds_raw) if seconds_raw else None
        run_dry(port, secret or "dry-secret", listen, seconds)
        return

    if public_url:
        if not secret:
            raise SystemExit("Falta WEBHOOK_SECRET en el entorno.")
        WEBHOOK_MODE = True
        _install_health_route()
        url_path = _webhook_url_path(secret)
        hook_url = f"{public_url}/{url_path}"
        app = _build_application(token, with_heartbeat=False)
        log.info("Bot en marcha (webhook, puerto %s)", port)
        app.run_webhook(
            listen=listen,
            port=port,
            url_path=url_path,
            webhook_url=hook_url,
            secret_token=_secret_token_header(secret),
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
        return

    WEBHOOK_MODE = False
    app = _build_application(token, with_heartbeat=True)
    log.info("Bot en marcha (long polling)")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()

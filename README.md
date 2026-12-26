# Bot de descargas (uso personal)

Bot de Telegram que recibe un enlace de Instagram, TikTok, Facebook, X (Twitter),
Pinterest o YouTube, envía el video o las fotos, y en los videos ofrece el audio en MP3.

## Uso
1. En Telegram, abra el bot y envíe `/start` (la primera persona que lo haga queda como dueño; el resto es ignorado).
2. Envíe un enlace. El bot responde con el video o con las fotos (los carruseles llegan en grupos de hasta 10).
3. Si era un video, aparece un botón **Audio MP3**.

## Arranque
Requiere `TELEGRAM_BOT_TOKEN` en el entorno (nunca se guarda en este directorio).
Si el token está en `~/.config/telegram-descargas/env` (solo el dueño de la caja, modo 600), `start.sh` lo usa cuando no está en el entorno.

```bash
/workspace/telegram-descargas/start.sh
```

El script relanza el bot si se cae o si deja de responder (un heartbeat se actualiza tras un getMe correcto; si tiene más de 5 minutos, se reinicia el proceso). Solo corre una instancia, para no chocar en getUpdates. El registro queda en `bot.log` (sin el token). Si falta el `venv`, `start.sh` lo reconstruye con `requirements.txt`.

Tras un reinicio de esta computadora, el bot arranca con el escritorio: hay un arranque en `~/.local/bin/xfce4-panel` (el PATH del escritorio lo encuentra antes que el panel real). No hay cron ni systemd de usuario en esta caja. Si se reemplaza la computadora y se pierden `/home/box` o `/workspace`, hay que volver a lanzar `start.sh` y dejar el token en el entorno o en el archivo de 600.

Dueño: `owner.json` (se crea al primer `/start`).
Cookies opcionales: si algunos videos o fotos de Instagram, Facebook o X no abren, se puede colocar un `cookies.txt` en esta carpeta (formato Netscape). No lo suba a ningún repositorio.

## Límites
- Telegram solo deja enviar a los bots archivos de hasta 50 MB (fotos de un grupo: 10 MB).
- Esta computadora puede reiniciarse o reemplazarse; el arranque automático depende de que persistan `/home/box` y `/workspace`, y de que el escritorio vuelva a abrir el panel.

## Render
Plan gratis, sin tarjeta. El servicio se duerme a los 15 minutos sin uso; el primer enlace tras eso tarda cerca de un minuto en responder.

1. Suba este directorio a un repositorio (sin `env`, token ni `cookies.txt`).
2. En Render, cree un Blueprint con `render.yaml` (web, plan free, Docker).
3. Indique las variables (Render las pide al crear, no van en el archivo):
   - `TELEGRAM_TOKEN`: token del bot.
   - `WEBHOOK_URL`: URL pública, por ejemplo `https://linksucker-bot.onrender.com` (si falta, se usa `RENDER_EXTERNAL_URL`).
   - `WEBHOOK_SECRET`: secreto alfanumérico (letras, números, `_` o `-`, hasta 256). Queda en la ruta `/hook/<secreto>` y en la cabecera que Telegram envía.
   - `OWNER_ID`: su id numérico de Telegram (el disco es efímero; sin esto, el dueño se perdería al dormirse).
4. No ejecute `setWebhook` a mano. Al arrancar, el bot registra el webhook solo.

Límites en Render: 512 MB de RAM (un video grande puede quedarse sin memoria), disco temporal, y el tope de 50 MB de Telegram para bots. Si un mes se acaba el tráfico gratis, el servicio se suspende hasta el mes siguiente. Cookies opcionales: monte un `cookies.txt` o defina `COOKIES_PATH` si alguna red lo exige.

En el plan gratis de Render no hace falta montar archivos: puede pegar el contenido de un `cookies.txt` (formato Netscape) codificado en base64 en una variable de entorno. Se guarda en un archivo temporal con permisos 600 al arrancar.
- `COOKIES_B64`: cookies para todas las redes.
- `INSTAGRAM_COOKIES_B64`: solo Instagram (tiene prioridad sobre `COOKIES_B64`).
- `YOUTUBE_COOKIES_B64`: solo YouTube (tiene prioridad sobre `COOKIES_B64`).

Si no hay variable en base64, se usa `COOKIES_PATH` o `cookies.txt` como antes. Para codificar: `base64 -w0 cookies.txt`.

Instagram: si `gallery-dl` responde 401, se prueba `yt-dlp`; las fotos y carruseles públicos se obtienen después de la página pública, sin cookies. YouTube: se prefiere MP4 (H.264 + AAC) por debajo de unos 48 MB. Algunos videos de YouTube pueden pedir verificación anti-bot desde servidores; en ese caso ayudan las cookies de YouTube.

Fotos y carruseles con audio: el bot ofrece «Audio MP3» cuando detecta una pista de audio en Instagram o en presentaciones de fotos de TikTok (también conserva el audio de fotos de Pinterest que descargue gallery-dl). Las fotos sin audio detectado no muestran ese botón. Instagram puede ocultar la música en el acceso anónimo; en ese caso pueden ayudar las cookies de Instagram.

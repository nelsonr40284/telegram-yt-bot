#!/usr/bin/env python3
"""Bot de Telegram que descarga videos de YouTube con yt-dlp (cookies.txt).

Pensado para GitHub Actions: cada ejecución hace UNA pasada de sondeo
(long-poll de 30 s), procesa los mensajes pendientes y termina. El
workflow corre cada minuto y usa un grupo de concurrencia para
serializar las pasadas.

Variables de entorno:
  TELEGRAM_BOT_TOKEN  (obligatorio) token de @BotFather
  TG_BOT_API_URL      por defecto https://api.telegram.org; el workflow la
                      cambia a http://127.0.0.1:8081 cuando levanta el
                      servidor local oficial (subidas de hasta 2 GB)
  UPLOAD_LIMIT_BYTES  límite de subida asumido (49,5 MB en la nube)
  ALLOWED_USER_IDS    ids separados por comas; "ALL" abre el bot a todos
  COOKIES_PATH        por defecto ./cookies.txt
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("ytbot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
BASE_URL = os.environ.get("TG_BOT_API_URL", "https://api.telegram.org").rstrip("/")
COOKIES_PATH = Path(os.environ.get("COOKIES_PATH", "cookies.txt"))
UPLOAD_LIMIT = int(os.environ.get("UPLOAD_LIMIT_BYTES", "49500000"))
ALLOW_RAW = os.environ.get("ALLOWED_USER_IDS", "").strip()
ALLOW_ALL = ALLOW_RAW.upper() == "ALL"
ALLOWED_IDS = set() if ALLOW_ALL else {int(x) for x in re.findall(r"\d+", ALLOW_RAW)}

YT_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|music)\.)?(?:"
    r"youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|(?:shorts|live|embed|v)/)"
    r"|youtu\.be/"
    r"|youtube-nocookie\.com/embed/"
    r")([\w-]{11})",
    re.IGNORECASE,
)

HELP = (
    "🤖 Bot de YouTube\n\n"
    "Envíame un enlace de YouTube (o usa /yt <enlace>) y te devuelvo el "
    "video completo, sin recortar calidad.\n\n"
    "Comandos:\n"
    "/start y /help — esta ayuda\n"
    "/status — estado del bot (API, cookies, límite de subida)\n\n"
    "No se admiten playlists ni directos en vivo."
)


# ---------------------------------------------------------------- utilidades

class ApiError(RuntimeError):
    """Respuesta ok=false de la API de Telegram."""

    def __init__(self, method: str, payload: dict):
        self.method = method
        self.payload = payload or {}
        self.description = str(self.payload.get("description", "error desconocido"))
        self.error_code = self.payload.get("error_code")
        super().__init__(f"{method}: {self.description}")


class BotError(RuntimeError):
    """Error pensado para mostrarse al usuario."""


def fmt_mb(n: int) -> str:
    return f"{n / 1_000_000:.1f}"


def fmt_duration(seconds) -> str:
    s = int(seconds)
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def is_local_api() -> bool:
    return BASE_URL.startswith(("http://127.0.0.1", "http://localhost"))


def cookies_args() -> list:
    if COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0:
        return ["--cookies", str(COOKIES_PATH)]
    log.warning("No hay cookies.txt; algunos videos pedirán iniciar sesión")
    return []


def js_args() -> list:
    """yt-dlp pide un runtime de JS para descifrar formatos; node existe
    en los runners de GitHub Actions."""
    return ["--js-runtimes", "node"] if shutil.which("node") else []


def too_big_text(size: int) -> str:
    if is_local_api():
        hint = (
            "El servidor local oficial admite hasta 2 GB y este video lo "
            "supera; no hay forma de enviarlo por Telegram."
        )
    else:
        hint = (
            "La API en la nube de Telegram limita a los bots a 50 MB por "
            "archivo. Agrega los secretos TG_API_ID y TG_API_HASH "
            "(desde my.telegram.org) y el bot usará el servidor local "
            "oficial, que sube el límite a 2 GB."
        )
    return (
        f"❌ El video pesa {fmt_mb(size)} MB y el límite actual es "
        f"{fmt_mb(UPLOAD_LIMIT)} MB.\n{hint}"
    )


# ------------------------------------------------------------ API de Telegram

def api(method: str, data: dict | None = None, files=None, timeout=(20, 120)):
    url = f"{BASE_URL}/bot{TOKEN}/{method}"
    resp = requests.post(url, data=data or {}, files=files, timeout=timeout)
    try:
        payload = resp.json()
    except ValueError:
        raise ApiError(method, {"description": f"respuesta no JSON (HTTP {resp.status_code})"})
    if not payload.get("ok"):
        raise ApiError(method, payload)
    return payload.get("result")


def api_call(method: str, **kwargs):
    """api() con una reintento ante errores 429 (flood control)."""
    for _ in range(3):
        try:
            return api(method, **kwargs)
        except ApiError as e:
            if e.error_code == 429:
                retry = int((e.payload.get("parameters") or {}).get("retry_after") or 5)
                log.warning("429 en %s; espero %ss", method, retry)
                time.sleep(min(retry, 60))
                continue
            raise
    raise ApiError(method, {"description": "demasiados 429 seguidos"})


def wait_for_api(seconds: int = 120) -> dict:
    """Espera a que la API responda (el servidor local tarda unos segundos)."""
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        try:
            return api("getMe", timeout=(5, 10))
        except ApiError as e:  # la API contestó pero rechazó: no tiene sentido reintentar
            raise BotError(f"La API rechazó getMe: {e.description}") from e
        except requests.RequestException as e:
            last = e
            log.info("API todavía no responde (%s); reintento en 3 s", e.__class__.__name__)
            time.sleep(3)
    raise BotError(f"No pude conectar con {BASE_URL}: {last}")


def send_message(chat_id, text: str) -> dict:
    return api_call(
        "sendMessage",
        data={"chat_id": chat_id, "text": text[:4096]},
        timeout=(20, 60),
    )


def edit_message(chat_id, message_id: int, text: str) -> None:
    try:
        api_call(
            "editMessageText",
            data={"chat_id": chat_id, "message_id": message_id, "text": text[:4096]},
            timeout=(20, 60),
        )
    except ApiError as e:
        log.warning("editMessageText ignorado: %s", e.description)


def delete_message(chat_id, message_id: int) -> None:
    try:
        api("deleteMessage", data={"chat_id": chat_id, "message_id": message_id},
            timeout=(20, 30))
    except ApiError as e:
        log.warning("deleteMessage ignorado: %s", e.description)


# ------------------------------------------------------------------ descarga

def yt_error(raw: str) -> str:
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("ERROR"):
            return ln.replace("ERROR:", "", 1).strip() or ln
    return lines[-1][:300] if lines else "error desconocido de yt-dlp"


def fetch_info(url: str) -> dict:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-J", "--no-playlist", "--no-warnings",
        "--socket-timeout", "30", "--retries", "3",
        *js_args(), *cookies_args(), url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise BotError(f"yt-dlp: {yt_error(proc.stderr or proc.stdout)}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise BotError("yt-dlp devolvió metadatos ilegibles") from e


def estimate_bytes(info: dict):
    """Tamaño aproximado del mejor formato (video+audio). None si no se puede estimar."""
    top = info.get("filesize") or info.get("filesize_approx")
    if top:
        return int(top)
    duration = info.get("duration")
    if not duration:
        return None
    v_tbr = a_tbr = 0.0
    for f in info.get("formats") or []:
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        tbr = float(f.get("tbr") or 0)
        if vcodec != "none" and acodec == "none":
            v_tbr = max(v_tbr, tbr)
        elif vcodec == "none" and acodec != "none":
            a_tbr = max(a_tbr, tbr)
    if v_tbr <= 0:
        return None
    return int((v_tbr + (a_tbr or 128)) * 1000 * duration / 8)


def has_video_stream(path: Path):
    """True/False si ffprobe puede confirmarlo; None si no hay ffprobe."""
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return "video" in out.stdout
    except Exception:
        return None


def download_video(url: str) -> Path:
    if not shutil.which("ffmpeg"):
        raise BotError(
            "ffmpeg no está disponible y es necesario para unir las pistas "
            "de video y audio. (En GitHub Actions viene instalado.)"
        )
    dest = Path(tempfile.mkdtemp(prefix="ytbot_"))
    try:
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "-f", "bv*+ba/b",
            "--merge-output-format", "mp4",
            "--no-playlist", "--no-progress",
            "--retries", "10", "--fragment-retries", "10",
            "--concurrent-fragments", "4",
            "--socket-timeout", "30",
            "-o", str(dest / "video.%(ext)s"),
            *js_args(), *cookies_args(), url,
        ]
        log.info("descargando %s", url)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise BotError(f"yt-dlp: {yt_error(proc.stderr or proc.stdout)}")
        files = [p for p in dest.glob("video.*") if p.is_file()]
        if not files:
            raise BotError("la descarga terminó sin producir ningún archivo")
        if len(files) > 1:
            # yt-dlp no unió las pistas: no adivinar cuál enviar
            names = ", ".join(sorted(p.name for p in files))
            raise BotError(f"yt-dlp no pudo unir las pistas (quedaron: {names})")
        path = files[0]
        if has_video_stream(path) is False:
            raise BotError(
                "el archivo descargado no tiene pista de video; YouTube está "
                "pidiendo iniciar sesión — actualiza tu cookies.txt."
            )
        return path
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise


# --------------------------------------------------------------------- envío

def send_video(chat_id, path: Path, caption: str) -> None:
    with path.open("rb") as fh:
        try:
            api_call(
                "sendVideo",
                data={
                    "chat_id": chat_id,
                    "caption": caption[:1024],
                    "supports_streaming": "true",
                },
                files={"video": (path.name, fh, "video/mp4")},
                timeout=(30, 900),
            )
            return
        except ApiError as e:
            if "too big" in e.description.lower():
                raise BotError(too_big_text(path.stat().st_size)) from e
            log.warning("sendVideo rechazado (%s); pruebo como documento", e.description)
    with path.open("rb") as fh:
        api_call(
            "sendDocument",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"document": (path.name, fh, "application/octet-stream")},
            timeout=(30, 900),
        )


# --------------------------------------------------------------- mensajes

def status_text() -> str:
    mode = (
        "servidor local oficial (hasta 2 GB)" if is_local_api()
        else "API en la nube (límite 50 MB)"
    )
    if COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0:
        cookies = f"sí ({COOKIES_PATH.stat().st_size} bytes)"
    else:
        cookies = "NO — sin cookies"
    if ALLOW_ALL:
        users = "todos"
    else:
        users = ", ".join(map(str, sorted(ALLOWED_IDS))) or "nadie"
    return (
        f"📡 API: {mode}\n"
        f"🍪 cookies.txt: {cookies}\n"
        f"👥 usuarios permitidos: {users}\n"
        f"📦 límite de subida: {fmt_mb(UPLOAD_LIMIT)} MB"
    )


def deny(chat_id, user_id) -> None:
    send_message(
        chat_id,
        "⛔ No estás autorizado para usar este bot.\n"
        f"Tu ID de usuario: {user_id}\n"
        "Si eres el dueño: agrégalo al secreto ALLOWED_USER_IDS de GitHub "
        "(separado por comas) y vuelve a escribirle al bot.",
    )


def process_video(chat_id, url: str) -> None:
    status_id = None
    dest = None
    try:
        status_id = send_message(chat_id, f"⏳ Preparando…\n{url}")["message_id"]
        info = fetch_info(url)
        if info.get("is_live") or info.get("live_status") == "is_live":
            raise BotError("❌ Los directos en vivo no están soportados.")
        title = (info.get("title") or "video").strip()
        est = estimate_bytes(info)
        if est and est > UPLOAD_LIMIT:
            raise BotError(too_big_text(est))
        edit_message(chat_id, status_id, f"⬇️ Descargando «{title[:80]}»…")
        dest = download_video(url)
        size = dest.stat().st_size
        if size > UPLOAD_LIMIT:
            raise BotError(too_big_text(size))
        caption = f"🎬 {title}"
        if info.get("duration"):
            caption += f"\n⏱ {fmt_duration(info['duration'])}"
        caption += f"\n{url}"
        send_video(chat_id, dest, caption)
        delete_message(chat_id, status_id)
        status_id = None
        log.info("video enviado: %s (%s bytes)", title, size)
    except BotError as e:
        if status_id:
            edit_message(chat_id, status_id, str(e)[:500])
        else:
            send_message(chat_id, str(e)[:500])
    except ApiError as e:
        text = f"❌ Error de Telegram: {e.description}"[:500]
        if status_id:
            edit_message(chat_id, status_id, text)
        else:
            send_message(chat_id, text)
    except Exception:
        log.exception("fallo interno procesando %s", url)
        text = "❌ Error interno; revisa los logs de la ejecución en Actions."
        if status_id:
            edit_message(chat_id, status_id, text)
        else:
            try:
                send_message(chat_id, text)
            except Exception:
                pass
    finally:
        if dest:
            shutil.rmtree(dest.parent, ignore_errors=True)


def handle_message(msg: dict) -> None:
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user = msg.get("from") or {}
    uid = user.get("id")

    if not (ALLOW_ALL or (uid is not None and uid in ALLOWED_IDS)):
        deny(chat_id, uid)
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    cmd = ""
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()

    if cmd in ("/start", "/help"):
        send_message(chat_id, HELP)
        return
    if cmd == "/status":
        send_message(chat_id, status_text())
        return

    ids = YT_RE.findall(text)
    if cmd == "/yt" and not ids:
        send_message(chat_id, "Usa: /yt https://www.youtube.com/watch?v=…")
        return
    if not ids:
        if text and not cmd:
            send_message(
                chat_id,
                "Envíame un enlace de YouTube. Ej: https://youtu.be/…\n"
                "Escribe /help para ver los comandos.",
            )
        return

    for vid in ids[:3]:
        process_video(chat_id, f"https://www.youtube.com/watch?v={vid}")


# --------------------------------------------------------------------- main

def confirm(update_id: int) -> None:
    api(
        "getUpdates",
        data={
            "offset": update_id + 1,
            "timeout": 0,
            "allowed_updates": json.dumps(["message"]),
        },
        timeout=(10, 30),
    )


def run_once() -> int:
    wait_for_api()
    log.info("conectado a %s", BASE_URL)
    updates = api(
        "getUpdates",
        data={"timeout": 30, "allowed_updates": json.dumps(["message"])},
        timeout=(10, 45),
    ) or []
    log.info("%d update(s) pendiente(s)", len(updates))
    for upd in updates[:20]:
        try:
            handle_message(upd.get("message"))
        except Exception:
            log.exception("fallo no controlado en update %s", upd.get("update_id"))
        try:
            confirm(upd["update_id"])
        except Exception as e:
            # sin confirmación no hay avance: mejor parar y reintentar en la
            # próxima pasada (los updates siguen pendientes en Telegram)
            log.warning("no pude confirmar el update %s: %s", upd.get("update_id"), e)
            break
    return 0


def self_test() -> int:
    cases = {
        "https://www.youtube.com/watch?v=jNQXAC9IVRw": "jNQXAC9IVRw",
        "Mira esto: https://youtu.be/dQw4w9WgXcQ?si=abc123": "dQw4w9WgXcQ",
        "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share": "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?list=PLx&v=dQw4w9WgXcQ&t=10": "dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=x": "dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ?feature=share": "dQw4w9WgXcQ",
        "youtu.be/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
    }
    for text, want in cases.items():
        got = YT_RE.findall(text)
        assert got and got[0] == want, (text, got)
    assert not YT_RE.findall("https://www.youtube.com/playlist?list=PLabcdef12345")
    assert not YT_RE.findall("hola, ¿cómo estás?")
    assert YT_RE.findall(
        "uno https://youtu.be/dQw4w9WgXcQ dos https://youtu.be/jNQXAC9IVRw"
    ) == ["dQw4w9WgXcQ", "jNQXAC9IVRw"]
    assert fmt_duration(65) == "1:05"
    assert fmt_duration(3725) == "1:02:05"
    info = {
        "duration": 600,
        "formats": [
            {"vcodec": "vp9", "acodec": "none", "tbr": 4000},
            {"vcodec": "none", "acodec": "mp4a.40.2", "tbr": 128},
        ],
    }
    est = estimate_bytes(info)
    assert est == int((4000 + 128) * 1000 * 600 / 8), est
    assert estimate_bytes({"duration": None, "formats": []}) is None
    print("OK — self-test superado")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    if not TOKEN:
        log.error("Falta la variable TELEGRAM_BOT_TOKEN")
        return 1
    try:
        return run_once()
    except BotError as e:
        log.error("%s", e)
        return 1
    except ApiError as e:
        log.error("API: %s", e.description)
        return 1


if __name__ == "__main__":
    sys.exit(main())

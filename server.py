"""
Now Playing для OBS (Windows 10/11).
Читає поточний трек з системного медіа-сеансу Windows (Spotify, Apple Music,
YouTube Music у браузері, foobar2000, VLC тощо) і віддає його віджету.

Встановлення:  python -m pip install winrt-runtime winrt-Windows.Media.Control winrt-Windows.Storage.Streams winrt-Windows.Foundation winrt-Windows.Foundation.Collections pystray pillow
Запуск:        двічі клікнути server.pyw або python server.py — програма сама сховається в трей
               (python server.py --console — лишити консоль для діагностики)
"""
import asyncio
import base64
import json
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as Manager,
)
from winrt.windows.storage.streams import DataReader

PORT = 8765
HERE = Path(__file__).parent

state = {"active": False}

# Налаштування з меню трея (зберігаються між запусками)
SETTINGS_FILE = HERE / "settings.json"
settings = {"qr": True, "panel": False, "glow": False}   # panel — темна підкладка, glow — світіння внизу
try:
    _saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    settings.update({k: bool(_saved[k]) for k in settings if k in _saved})
except Exception:
    pass


def save_settings():
    try:
        SETTINGS_FILE.write_text(json.dumps(settings), encoding="utf-8")
    except Exception:
        pass

cover = {"key": None, "data": ""}

# --- необов'язково: пряме посилання на трек у Spotify (для QR) ---
# Створи поруч зі скриптом файл spotify.json:
#   {"client_id": "...", "client_secret": "..."}
# (безкоштовно: developer.spotify.com/dashboard -> Create app). Без нього QR веде на пошук.
try:
    _c = json.loads((HERE / "spotify.json").read_text(encoding="utf-8"))
    CREDS = (_c["client_id"], _c["client_secret"])
except Exception:
    CREDS = None
_token = {"value": "", "exp": 0.0}
links = {}


def _get_json(req):
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode())


def spotify_link(title, artist):
    if not CREDS or not title:
        return ""
    try:
        if time.time() > _token["exp"]:
            auth = base64.b64encode(f"{CREDS[0]}:{CREDS[1]}".encode()).decode()
            d = _get_json(urllib.request.Request(
                "https://accounts.spotify.com/api/token",
                data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
                headers={"Authorization": "Basic " + auth},
            ))
            _token.update(value=d["access_token"], exp=time.time() + d["expires_in"] - 60)
        for query in (f"track:{title} artist:{artist}", f"{artist} {title}"):
            q = urllib.parse.urlencode({"q": query, "type": "track", "limit": 1})
            items = _get_json(urllib.request.Request(
                "https://api.spotify.com/v1/search?" + q,
                headers={"Authorization": "Bearer " + _token["value"]},
            ))["tracks"]["items"]
            if items:
                return items[0]["external_urls"]["spotify"]
    except Exception:
        pass
    return ""


async def read_cover(props):
    try:
        ref = props.thumbnail
        if ref is None:
            return ""
        stream = await ref.open_read_async()
        size = stream.size
        if not size:
            return ""
        reader = DataReader(stream)
        await reader.load_async(size)
        buf = bytearray(size)
        reader.read_bytes(buf)
        mime = stream.content_type or "image/jpeg"
        return f"data:{mime};base64," + base64.b64encode(bytes(buf)).decode()
    except Exception:
        return ""


async def poll():
    manager = await Manager.request_async()
    while True:
        try:
            session = manager.get_current_session()
            if session is None:
                state.clear()
                state["active"] = False
            else:
                props = await session.try_get_media_properties_async()
                tl = session.get_timeline_properties()
                playing = int(session.get_playback_info().playback_status) == 4

                key = (props.title, props.artist, props.album_title)
                if key != cover["key"] or not cover["data"]:
                    cover["key"] = key
                    cover["data"] = await read_cover(props)
                if key not in links:
                    links.clear()
                    links[key] = await asyncio.get_running_loop().run_in_executor(
                        None, spotify_link, props.title, props.artist
                    )

                duration = (tl.end_time - tl.start_time).total_seconds()
                position = tl.position.total_seconds()
                if playing:
                    try:
                        position += (
                            datetime.now(timezone.utc) - tl.last_updated_time
                        ).total_seconds()
                    except Exception:
                        pass
                if duration > 0:
                    position = max(0.0, min(position, duration))

                state.clear()
                state.update(
                    active=True,
                    title=props.title or "",
                    artist=props.artist or "",
                    album=props.album_title or "",
                    cover=cover["data"],
                    link=links.get(key, ""),
                    duration=duration,
                    position=position,
                    playing=playing,
                )
        except Exception as e:
            print("poll error:", e)
        await asyncio.sleep(1)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):                       # прелет-запит, коли віджет хоститься поза localhost
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/now":
            self._send(json.dumps({**state, **settings}).encode(), "application/json")
        elif path in ("/", "/widget.html"):
            self._send((HERE / "widget.html").read_bytes(), "text/html; charset=utf-8")
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


def run_poll():
    try:
        asyncio.run(poll())
    except Exception:
        (HERE / "error.log").write_text(traceback.format_exc(), encoding="utf-8")


def msg(text):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "Now Playing для OBS", 0x10)
    except Exception:
        print(text)


def detach_to_tray():
    """Запуск із консолі (python server.py): перезапускаємось через pythonw, щоб лишився лише трей."""
    if sys.stdout is None or "--console" in sys.argv:
        return False
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        return False
    import subprocess
    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([str(pyw), str(Path(__file__).resolve())], creationflags=0x00000008 | 0x00000200, close_fds=True)
    print("Запущено в треї (іконка біля годинника). Щоб лишити консоль: python server.py --console")
    return True


def main():
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        msg("Не встановлені пакети для іконки в треї.\n\n"
            "Відкрий cmd і виконай:\npython -m pip install pystray pillow\n\n"
            "Потім запусти server.pyw знову.")
        return

    if detach_to_tray():
        return

    url = f"http://localhost:{PORT}/"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        msg(f"Порт {PORT} зайнятий. Імовірно, віджет уже запущено — перевір іконку в треї.")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=run_poll, daemon=True).start()

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=(30, 30, 36, 255))
    d.polygon([(25, 18), (25, 46), (47, 32)], fill=(232, 232, 232, 255))

    def toggle_qr(icon, item):
        settings["qr"] = not settings["qr"]
        save_settings()

    def toggle_panel(icon, item):
        settings["panel"] = not settings["panel"]
        save_settings()

    def toggle_glow(icon, item):
        settings["glow"] = not settings["glow"]
        save_settings()

    menu = pystray.Menu(
        pystray.MenuItem("Показувати QR", toggle_qr, checked=lambda item: settings["qr"]),
        pystray.MenuItem("Темна підкладка", toggle_panel, checked=lambda item: settings["panel"]),
        pystray.MenuItem("Світіння внизу", toggle_glow, checked=lambda item: settings["glow"]),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Відкрити віджет у браузері", lambda icon, item: webbrowser.open(url)),
        pystray.MenuItem("Вийти", lambda icon, item: icon.stop()),
    )
    pystray.Icon("now-playing", img, "Now Playing для OBS", menu).run()


if __name__ == "__main__":
    main()

"""
Now Playing для OBS (Windows 10/11).
Бере поточний трек зі Spotify API (треба один раз підключити акаунт) або з системного
медіа-сеансу Windows (будь-який плеєр) і віддає його віджету. Джерело перемикається в меню трея.

Встановлення:  python -m pip install winrt-runtime winrt-Windows.Media.Control winrt-Windows.Storage.Streams winrt-Windows.Foundation winrt-Windows.Foundation.Collections pystray pillow
Запуск:        двічі клікнути server.pyw або python server.py — програма сама сховається в трей
               (python server.py --console — лишити консоль для діагностики)
"""
import asyncio
import base64
import hashlib
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.error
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

# Відеозаставки: файли в папці videos поруч зі скриптом.
# Назва файла: "Виконавець - Назва.mp4" (або .webm), або "Назва.mp4"; "default.mp4" — для решти треків.
VIDEOS = HERE / "videos"
VIDEO_MIME = {".mp4": "video/mp4", ".webm": "video/webm"}


_last_err = [None]


def log_error(text):
    """Помилки пишемо в error.log: під pythonw консолі немає, тож print нічого не показав би."""
    if text == _last_err[0]:
        return
    _last_err[0] = text
    try:
        (HERE / "error.log").write_text(time.strftime("%H:%M:%S ") + text, encoding="utf-8")
    except Exception:
        pass


def debug_info():
    try:
        files = sorted(f.name for f in VIDEOS.iterdir() if f.is_file())
    except Exception:
        files = []
    artist, title = state.get("artist", ""), state.get("title", "")
    return {
        "settings": settings,
        "videos_dir": str(VIDEOS),
        "files_in_videos_dir": files,
        "current_track": {"artist": artist, "title": title},
        "file_names_that_would_match": clip_candidates(artist, title),
        "extensions": list(VIDEO_MIME),
        "matched_clip": state.get("clip", ""),
        "source": settings["source"],
        "spotify_linked": spotify_linked(),
        "state": {k: v for k, v in state.items() if k != "cover"},
    }


def _norm(s):
    return re.sub(r'[<>:"/\\|?*]', "", s).strip().casefold()


def clip_candidates(artist, title):
    """Назви файлів (без розширення), які підходять треку; для кількох виконавців пробуємо й першого."""
    first = re.split(r",|&|;|\s+(?:feat\.?|ft\.?|x)\s+", artist, maxsplit=1, flags=re.I)[0].strip()
    names = [f"{artist} - {title}"]
    if first and first != artist:
        names.append(f"{first} - {title}")
    return names + [title, "default"]


def find_clip(artist, title):
    try:
        files = {}
        for f in VIDEOS.iterdir():
            if f.suffix.lower() in VIDEO_MIME:
                files.setdefault(_norm(f.stem), f.name)
        for key in clip_candidates(artist, title):
            n = _norm(key)
            if n and n in files:
                return "/videos/" + urllib.parse.quote(files[n])
    except Exception:
        pass
    return ""

# Налаштування з меню трея (зберігаються між запусками)
SETTINGS_FILE = HERE / "settings.json"
settings = {"qr": False, "panel": False, "glow": True, "video": False, "source": "spotify"}   # source: "spotify" (API) або "windows" (будь-який плеєр)
try:
    _saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    for _k in settings:
        if _k not in _saved:
            continue
        if _k == "source":
            if _saved[_k] in ("spotify", "windows"):
                settings[_k] = _saved[_k]
        else:
            settings[_k] = bool(_saved[_k])
except Exception:
    pass


def save_settings():
    try:
        SETTINGS_FILE.write_text(json.dumps(settings), encoding="utf-8")
    except Exception:
        pass


# Налаштування з панелі керування (http://127.0.0.1:8765/panel): версія віджета, розташування, усі параметри
CFG_FILE = HERE / "widget_settings.json"
CFG_KEYS = {"ver": "n", "dark": "n", "contrast": "n", "flow": "n", "flowspeed": "n", "pos": "s", "scale": "n", "cover": "n", "qr": "n", "_qr": "n", "qrsize": "n", "qrzoom": "n",
            "color": "s", "glow": "n", "_glow": "n", "shade": "n", "panel": "n", "_panel": "n", "radius": "n", "speed": "n"}
CFG_DEFAULT_ON = {"qr": 6, "glow": 1, "panel": 0.6}         # значення, коли перемикач у треї вмикає параметр


def clean_cfg(data):
    out = {}
    for k, t in CFG_KEYS.items():
        v = data.get(k) if isinstance(data, dict) else None
        if v is None or v == "":
            continue
        if t == "n":
            try:
                f = float(v)
                if f == f and abs(f) != float("inf"):
                    out[k] = f
            except (TypeError, ValueError):
                pass
        else:
            out[k] = str(v)[:20]
    return out


try:
    cfg = clean_cfg(json.loads(CFG_FILE.read_text(encoding="utf-8")))
except Exception:
    cfg = {}


def save_cfg():
    try:
        CFG_FILE.write_text(json.dumps(cfg), encoding="utf-8")
    except Exception:
        pass


# Окремі силки (?set=ID): у кожної власний набір налаштувань. Перемикачі трея діють лише на основні
SETS_FILE = HERE / "widget_sets.json"
SET_ID = re.compile(r"[a-z0-9]{1,16}")
try:
    sets = {i: {"name": str(s.get("name") or "")[:40], "cfg": clean_cfg(s.get("cfg"))}
            for i, s in json.loads(SETS_FILE.read_text(encoding="utf-8")).items() if SET_ID.fullmatch(i)}
except Exception:
    sets = {}


def save_sets():
    try:
        SETS_FILE.write_text(json.dumps(sets, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def effective(k):
    """Чи ввімкнено qr / panel / glow: значення з панелі переважає перемикач трея."""
    return cfg[k] > 0 if k in cfg else settings[k]


def tray_toggle(k):
    on = not effective(k)
    settings[k] = on
    save_settings()
    if k in cfg:                                              # панель уже задала значення — міняємо і його
        cfg[k] = (cfg.get("_" + k) or CFG_DEFAULT_ON[k]) if on else 0
        save_cfg()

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


# --- Spotify API: підключення акаунта (OAuth PKCE, Client Secret не потрібен) ---
# Redirect URI, який треба додати в dashboard застосунку Spotify: http://127.0.0.1:8765/callback
DEFAULT_CLIENT_ID = "c3091b5c6f4e40669919b7b886362634"       # не секрет; можна замінити в spotify.json
SP_ACCOUNTS = os.environ.get("NP_SPOTIFY_ACCOUNTS", "https://accounts.spotify.com")
SP_API = os.environ.get("NP_SPOTIFY_API", "https://api.spotify.com")
SP_SCOPES = "user-read-currently-playing user-read-playback-state"
TOKEN_FILE = HERE / "spotify_token.json"                      # тут лежить refresh-токен: не публікуй цей файл
REDIRECT_URI = f"http://127.0.0.1:{PORT}/callback"
_sp = {"access": "", "exp": 0.0, "pending": None, "cover_url": "", "cover_data": "", "last": None, "until": 0.0}


def _client_id():
    try:
        return json.loads((HERE / "spotify.json").read_text(encoding="utf-8")).get("client_id") or DEFAULT_CLIENT_ID
    except Exception:
        return DEFAULT_CLIENT_ID


def spotify_linked():
    return TOKEN_FILE.exists()


def _save_token(refresh):
    TOKEN_FILE.write_text(json.dumps({"refresh_token": refresh}), encoding="utf-8")


def _form_post(url, data):
    return _get_json(urllib.request.Request(url, data=urllib.parse.urlencode(data).encode()))


def spotify_login_url():
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    _sp["pending"] = {"state": state, "verifier": verifier}
    return f"{SP_ACCOUNTS}/authorize?" + urllib.parse.urlencode({
        "client_id": _client_id(), "response_type": "code", "redirect_uri": REDIRECT_URI, "scope": SP_SCOPES,
        "state": state, "code_challenge_method": "S256", "code_challenge": challenge,
    })


def spotify_finish(code, state):
    p = _sp["pending"]
    if not p or not code or state != p["state"]:
        return False, "Недійсний або прострочений запит. Почни знову з меню трея."
    try:
        d = _form_post(f"{SP_ACCOUNTS}/api/token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
            "client_id": _client_id(), "code_verifier": p["verifier"],
        })
    except urllib.error.HTTPError as e:
        return False, f"Spotify відповів {e.code}: {e.read().decode(errors='replace')[:300]}"
    except Exception as e:
        return False, f"Помилка зв'язку зі Spotify: {e}"
    _sp.update(pending=None, access=d["access_token"], exp=time.time() + max(30, d["expires_in"] - 60), last=None, until=0.0)
    _save_token(d["refresh_token"])
    return True, ""


def spotify_token():
    if _sp["access"] and time.time() < _sp["exp"]:
        return _sp["access"]
    try:
        saved = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        d = _form_post(f"{SP_ACCOUNTS}/api/token", {
            "grant_type": "refresh_token", "refresh_token": saved["refresh_token"], "client_id": _client_id(),
        })
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        log_error(f"Spotify token {e.code}: {body[:300]}")
        if "invalid_grant" in body:                              # доступ відкликано — потрібне нове підключення
            try:
                TOKEN_FILE.unlink()
            except OSError:
                pass
        return ""
    except Exception:
        return ""
    _sp.update(access=d["access_token"], exp=time.time() + max(30, d["expires_in"] - 60))
    if d.get("refresh_token") and d["refresh_token"] != saved["refresh_token"]:
        _save_token(d["refresh_token"])
    return _sp["access"]


def _cover_data_url(url):
    if url != _sp["cover_url"]:
        try:
            with urllib.request.urlopen(url, timeout=8) as r:
                _sp.update(cover_url=url, cover_data=f"data:{r.headers.get_content_type()};base64," + base64.b64encode(r.read()).decode())
        except Exception:
            _sp.update(cover_url="", cover_data="")
    return _sp["cover_data"]


def _from_cache():
    b = dict(_sp["last"])
    if b["playing"]:
        b["position"] = min(b["duration"] or 1e9, b["position"] + time.time() - b.pop("_at"))
    b.pop("_at", None)
    return b


def spotify_now():
    """Поточний стан для віджета з API Spotify (блокуючий; викликається в окремому потоці)."""
    if time.time() < _sp["until"] and _sp["last"]:
        return _from_cache()
    token = spotify_token()
    if not token:
        return {"active": False, "setup": "spotify"}
    try:
        req = urllib.request.Request(f"{SP_API}/v1/me/player/currently-playing?additional_types=episode",
                                     headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=8) as r:
            if r.status == 204:
                return {"active": False}
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _sp["access"] = ""
        elif e.code == 429:
            _sp["until"] = time.time() + min(60, int(e.headers.get("Retry-After") or 5))
            if _sp["last"]:
                return _from_cache()
        else:
            log_error(f"Spotify API {e.code}: {e.read().decode(errors='replace')[:300]}")
        return {"active": False, "error": f"spotify {e.code}"}
    except Exception:
        return {"active": False, "error": "network"}

    it = d.get("item")
    if not it:                                                   # реклама тощо
        return {"active": False}
    ep = it.get("type") == "episode"
    show = it.get("show") or {}
    images = ((it.get("images") or show.get("images")) if ep else (it.get("album") or {}).get("images")) or []
    img = next((i for i in images if 200 <= (i.get("width") or 0) <= 400), images[1] if len(images) > 1 else (images[0] if images else None))
    result = {
        "active": True,
        "title": it.get("name", ""),
        "artist": show.get("name", "") if ep else ", ".join(a.get("name", "") for a in it.get("artists", [])),
        "album": show.get("name", "") if ep else (it.get("album") or {}).get("name", ""),
        "cover": _cover_data_url(img["url"]) if img else "",
        "link": (it.get("external_urls") or {}).get("spotify", ""),
        "duration": (it.get("duration_ms") or 0) / 1000,
        "position": (d.get("progress_ms") or 0) / 1000,
        "playing": bool(d.get("is_playing")),
        "_at": time.time(),
    }
    _sp["last"] = dict(result)
    result.pop("_at")
    return result


async def poll_spotify_once():
    r = await asyncio.get_running_loop().run_in_executor(None, spotify_now)
    if r.get("active"):
        r["clip"] = find_clip(r["artist"], r["title"]) if settings["video"] else ""
    state.clear()
    state.update(r)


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
        if settings["source"] == "spotify":                       # дані з API Spotify замість Windows
            try:
                await poll_spotify_once()
            except Exception:
                log_error(traceback.format_exc())
            await asyncio.sleep(2)
            continue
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
                    clip=find_clip(props.artist or "", props.title or "") if settings["video"] else "",
                    duration=duration,
                    position=position,
                    playing=playing,
                )
        except Exception:
            log_error(traceback.format_exc())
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

    def _page(self, body, status=200):
        data = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                '<body style="font:16px system-ui;max-width:36rem;margin:3rem auto;padding:0 1rem">' + body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def spotify_route(self, path):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if path == "/spotify/login":
            self.send_response(302)
            self.send_header("Location", spotify_login_url())
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/callback":
            if q.get("error"):
                return self._page(f"<h2>Не вдалося підключити</h2><p>Spotify повернув помилку: {html.escape(q['error'][0])}.</p>", 400)
            ok, why = spotify_finish((q.get("code") or [""])[0], (q.get("state") or [""])[0])
            if ok:
                self._page("<h2>Готово ✅</h2><p>Spotify підключено. Цю вкладку можна закрити — віджет уже показує треки.</p>")
            else:
                self._page(f"<h2>Не вдалося підключити</h2><p>{html.escape(why)}</p>", 400)
        elif path == "/spotify/connect":
            self._page(
                "<h2>Підключення Spotify</h2><ol>"
                "<li>На developer.spotify.com/dashboard відкрий свій застосунок → <b>Settings → Redirect URIs</b> і додай "
                f"<code>{html.escape(REDIRECT_URI)}</code> (точно так) та збережи.</li>"
                f"<li>Client ID, який використовується: <code>{html.escape(_client_id())}</code></li></ol>"
                '<p><a href="/spotify/login"><b>Продовжити в Spotify →</b></a></p>')
        else:
            self.send_error(404)

    def send_video(self, path):
        f = VIDEOS / Path(urllib.parse.unquote(path[len("/videos/"):])).name       # лише файли з папки videos
        mime = VIDEO_MIME.get(f.suffix.lower())
        if not mime or not f.is_file():
            return self.send_error(404)
        size = f.stat().st_size
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):                                         # браузеру потрібен Range для циклічного відео
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def set_id(self):
        """ID окремої силки з ?set=…; None — основні налаштування."""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        return q["set"][0] if "set" in q else None

    def do_DELETE(self):
        if self.path.split("?")[0] != "/settings":
            return self.send_error(404)
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self.send_error(403)
        sid = self.set_id()
        if sid is None or not SET_ID.fullmatch(sid):
            return self.send_error(400)
        if sets.pop(sid, None) is not None:
            save_sets()
        self._send(json.dumps({"ok": True}).encode(), "application/json")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path != "/settings":
            return self.send_error(404)
        if self.client_address[0] not in ("127.0.0.1", "::1"):          # змінювати налаштування — лише з цього ПК
            return self.send_error(403)
        # лише JSON: з чужого сайту такий запит без дозволу CORS не пройде (POST у дозволах не вказаний)
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send_error(415)
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send_error(400)
        sid = self.set_id()
        if sid is not None:
            if not SET_ID.fullmatch(sid) or not isinstance(data, dict):
                return self.send_error(400)
            sets[sid] = {"name": str(data.get("name") or "").strip()[:40], "cfg": clean_cfg(data)}
            save_sets()
            return self._send(json.dumps({"ok": True, "cfg": sets[sid]["cfg"]}).encode(), "application/json")
        cfg.clear()
        cfg.update(clean_cfg(data))
        save_cfg()
        self._send(json.dumps({"ok": True, "cfg": cfg}).encode(), "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/videos/"):
            return self.send_video(path)
        if path == "/now":
            self._send(json.dumps({**state, **settings, "cfg": sets.get(self.set_id(), {}).get("cfg", cfg)}).encode(), "application/json")
        elif path == "/panel":
            self._send((HERE / "panel.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/settings":
            srv = {k: settings[k] for k in ("qr", "panel", "glow")}
            sid = self.set_id()
            if sid is not None and sid not in sets:
                return self.send_error(404)
            listed = [{"id": i, "name": sets[i]["name"]} for i in sorted(sets)]
            self._send(json.dumps({"cfg": cfg if sid is None else sets[sid]["cfg"], "srv": srv, "sets": listed, "needsKey": False}).encode(), "application/json")
        elif path.startswith("/spotify/") or path == "/callback":
            self.spotify_route(path)
        elif path == "/debug":
            self._send(json.dumps(debug_info(), ensure_ascii=False, indent=2).encode(), "application/json; charset=utf-8")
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
        VIDEOS.mkdir(exist_ok=True)
    except OSError:
        pass
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        msg(f"Порт {PORT} зайнятий. Імовірно, віджет уже запущено — перевір іконку в треї.")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=run_poll, daemon=True).start()
    if settings["source"] == "spotify" and not spotify_linked():          # перший запуск: пропонуємо підключити акаунт
        webbrowser.open(f"http://127.0.0.1:{PORT}/spotify/connect")

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=(30, 30, 36, 255))
    d.polygon([(25, 18), (25, 46), (47, 32)], fill=(232, 232, 232, 255))

    def toggle_qr(icon, item):
        tray_toggle("qr")

    def toggle_panel(icon, item):
        tray_toggle("panel")

    def toggle_glow(icon, item):
        tray_toggle("glow")

    def toggle_video(icon, item):
        settings["video"] = not settings["video"]
        save_settings()

    def open_videos(icon, item):
        try:
            VIDEOS.mkdir(exist_ok=True)
            os.startfile(str(VIDEOS))
        except Exception:
            log_error(traceback.format_exc())

    def set_source(name):
        def _set(icon, item):
            settings["source"] = name
            save_settings()
            if name == "spotify" and not spotify_linked():
                webbrowser.open(f"http://127.0.0.1:{PORT}/spotify/connect")
        return _set

    def spotify_action(icon, item):
        if spotify_linked():                                     # відключити
            try:
                TOKEN_FILE.unlink()
            except OSError:
                pass
            _sp.update(access="", exp=0.0, last=None, until=0.0)
        else:
            webbrowser.open(f"http://127.0.0.1:{PORT}/spotify/connect")

    menu = pystray.Menu(
        pystray.MenuItem("Джерело: Spotify API", set_source("spotify"), checked=lambda item: settings["source"] == "spotify", radio=True),
        pystray.MenuItem("Джерело: Windows (будь-який плеєр)", set_source("windows"), checked=lambda item: settings["source"] == "windows", radio=True),
        pystray.MenuItem(lambda item: "Spotify підключено ✓ — відключити" if spotify_linked() else "Підключити Spotify…", spotify_action),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Показувати QR", toggle_qr, checked=lambda item: effective("qr")),
        pystray.MenuItem("Відео замість обкладинки", toggle_video, checked=lambda item: settings["video"]),
        pystray.MenuItem("Відкрити папку з відео", open_videos),
        pystray.MenuItem("Темна підкладка", toggle_panel, checked=lambda item: effective("panel")),
        pystray.MenuItem("Світіння внизу", toggle_glow, checked=lambda item: effective("glow")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Панель керування…", lambda icon, item: webbrowser.open(f"http://127.0.0.1:{PORT}/panel")),
        pystray.MenuItem("Відкрити віджет у браузері", lambda icon, item: webbrowser.open(url)),
        pystray.MenuItem("Вийти", lambda icon, item: icon.stop()),
    )
    pystray.Icon("now-playing", img, "Now Playing для OBS", menu).run()


def run():
    try:
        main()
    except Exception:
        log_error(traceback.format_exc())
        msg("Помилка запуску. Подробиці в файлі error.log поруч зі скриптом.")


if __name__ == "__main__":
    run()

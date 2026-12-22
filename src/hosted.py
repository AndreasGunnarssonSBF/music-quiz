"""Musikquiz i webbläge, med ett bibliotek per inloggad quizmaster."""
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from urllib.parse import parse_qs, urlparse, urlsplit

from library import Library, write_json
from server import ActiveQuiz, AdminHandler, App, PUBLIC_STATIC, PublicHandler, ROOM_NOT_FOUND, Server

NOT_LOGGED_IN = "Du är inte inloggad. Ladda om sidan."
WORKSPACES_FULL = "Det finns inte plats för fler bibliotek just nu. Hör av dig till Andreas."
EMAIL_HEADERS = ("X-Forwarded-Email", "X-Auth-Request-Email")
CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
ROOM_MAX_AGE = 12 * 3600
HOSTED_MAX_REQUEST = 95 * 1024 * 1024
REQUEST_TOO_LARGE = "Filen är större än 95 MB. Korta ner eller komprimera den."
SERVER_STORAGE_FULL = "Servern har inte plats för fler filer just nu. Hör av dig till Andreas."
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")


class HubFull(Exception):
    """Taket för antal bibliotek är nått."""


def _disk_usage(root):
    total = 0
    for folder, _, files in os.walk(root):
        for name in files:
            try:
                info = os.stat(os.path.join(folder, name), follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _read_room(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Hub:
    def __init__(self, root: str, quiz_url: str, play_url: str,
                 domains: tuple[str, ...] = ("helsingborg.se",),
                 quota_bytes: int = 2 * 1024**3, max_workspaces: int = 40,
                 total_bytes: int = 100 * 1024**3):
        self.root = root
        self.quiz_url = quiz_url
        self.play_url = play_url
        self.domains = tuple(domain.strip().lower() for domain in domains)
        self.quota_bytes = quota_bytes
        self.max_workspaces = max_workspaces
        self.total_bytes = total_bytes
        self.ws_root = os.path.join(root, "ws")
        os.makedirs(self.ws_root, exist_ok=True)
        self._lock = threading.Lock()
        self.storage_lock = threading.Lock()
        self._apps = {}
        self._codes = {}
        self._usage = {}
        self._total_usage = None
        self._limits = {}

    def app_for_email(self, email: str) -> App | None:
        email = email.strip().lower()
        if not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+", email) or email.split("@")[1] not in self.domains:
            return None
        wid = hashlib.sha256(email.encode()).hexdigest()[:20]
        folder = os.path.join(self.ws_root, wid)
        path = os.path.join(folder, "ws.json")
        with self._lock:
            if not os.path.isdir(folder):
                old_app = self._apps.pop(wid, None)
                if old_app is not None:
                    self._release_code(old_app)
                self._usage.pop(wid, None)
                self._total_usage = None
                with os.scandir(self.ws_root) as entries:
                    if sum(entry.is_dir() for entry in entries) >= self.max_workspaces:
                        raise HubFull
            now = time.time()
            app = self._apps.get(wid)
            if app is None:
                lib = Library(root=folder)
                lib.purge_trash(7)
                self._usage.pop(wid, None)
                self._total_usage = None
                app = App(lib=lib, hub=self)
                try:
                    with open(path, encoding="utf-8") as f:
                        app._workspace = json.load(f)
                except FileNotFoundError:
                    app._workspace = {"email": email, "created": now, "last_used": now}
                    write_json(path, app._workspace)
                self._apps[wid] = app
            if app._workspace["email"] != email:
                return None
            if now - app._workspace["last_used"] >= 3600:
                meta = {**app._workspace, "last_used": now}
                write_json(path, meta)
                app._workspace = meta
            return app

    def assign_code(self, app, prefer: str | None = None) -> str:
        with self._lock:
            code = (prefer or "").upper()
            if (len(code) != 4 or any(c not in CODE_ALPHABET for c in code) or
                    (code in self._codes and self._codes[code] is not app)):
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
                while code in self._codes:
                    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
            self._release_code(app)
            self._codes[code] = app
            app.code = code
            return code

    def _release_code(self, app) -> None:
        if app.code is not None:
            self._codes.pop(app.code, None)
            app.code = None

    def release_code(self, app) -> None:
        with self._lock:
            self._release_code(app)

    def app_for_code(self, code: str) -> App | None:
        with self._lock:
            return self._codes.get(code.upper())

    def start_room(self, app) -> None:
        path = os.path.join(app.lib.state_dir, "room.json")
        previous = _read_room(path)
        qid = app.game.quiz.id
        prefer = previous.get("code") if previous.get("quiz") == qid else None
        code = self.assign_code(app, prefer if isinstance(prefer, str) else None)
        try:
            write_json(path, {"code": code, "quiz": qid, "started": time.time()})
        except OSError:
            self.release_code(app)
            app.game.deactivate()
            raise

    def stop_room(self, app) -> None:
        try:
            os.remove(os.path.join(app.lib.state_dir, "room.json"))
        except FileNotFoundError:
            pass
        self.release_code(app)

    def restore_active(self) -> int:
        count = 0
        now = time.time()
        for wid in os.listdir(self.ws_root):
            folder = os.path.join(self.ws_root, wid)
            path = os.path.join(folder, ".state", "room.json")
            room = _read_room(path)
            qid, code, started = room.get("quiz"), room.get("code"), room.get("started")
            if (not isinstance(qid, str) or not isinstance(code, str) or
                    not isinstance(started, (int, float)) or not 0 <= now - started < ROOM_MAX_AGE):
                continue
            try:
                with open(os.path.join(folder, "ws.json"), encoding="utf-8") as f:
                    email = json.load(f)["email"]
                if not isinstance(email, str) or hashlib.sha256(email.encode()).hexdigest()[:20] != wid:
                    continue
                app = self.app_for_email(email)
                if app is None:
                    continue
                with app.game.cond:
                    if app.game.quiz is not None:
                        continue
                    quiz = ActiveQuiz(qid, app.lib.load(qid), app.lib.media_dir(qid))
                    app.game.activate(quiz, resume=True)
                    assigned = self.assign_code(app, code)
                    if assigned != code:
                        try:
                            write_json(path, {**room, "code": assigned})
                        except OSError:
                            self.release_code(app)
                            app.game.deactivate()
                            raise
                    count += 1
            except (KeyError, OSError, TypeError, ValueError):
                continue
        return count

    def workspace_id(self, app) -> str:
        return os.path.basename(app.lib.root)

    def workspace_email(self, app) -> str:
        return app._workspace["email"]

    def usage(self, app) -> int:
        wid = self.workspace_id(app)
        with self._lock:
            now = time.monotonic()
            cached = self._usage.get(wid)
            if not cached or now - cached[0] >= 30:
                cached = self._usage[wid] = (now, _disk_usage(app.lib.root))
            return cached[1]

    def total_usage(self) -> int:
        with self._lock:
            now = time.monotonic()
            cached = self._total_usage
            if not cached or now - cached[0] >= 60:
                with os.scandir(self.ws_root) as entries:
                    total = sum(_disk_usage(entry.path) for entry in entries if entry.is_dir())
                cached = self._total_usage = (now, total)
            return cached[1]

    def invalidate_usage(self, app) -> None:
        with self._lock:
            self._usage.pop(self.workspace_id(app), None)
            self._total_usage = None

    def storage_error(self, app, n):
        usage = self.usage(app)
        if usage + n > self.quota_bytes:
            used = f"{usage / 1024**3:.2f}".replace(".", ",")
            quota = f"{self.quota_bytes / 1024**3:.2f}".replace(".", ",")
            return 413, f"Biblioteket är fullt ({used} av {quota} GB). Ta bort ett quiz eller några filer."
        if self.total_usage() + n > self.total_bytes:
            return 507, SERVER_STORAGE_FULL
        return None

    def import_space(self, app):
        library_left = self.quota_bytes - self.usage(app)
        server_left = self.total_bytes - self.total_usage()
        if server_left < library_left:
            return server_left, (507, SERVER_STORAGE_FULL)
        return library_left, None

    def allow(self, ip: str, bucket: str, limit: int, per_seconds: int) -> bool:
        key = (ip, bucket)
        with self._lock:
            now = time.monotonic()
            expired = [key for key, (_, until) in self._limits.items() if until <= now]
            for old in expired:
                del self._limits[old]
            count, until = self._limits.get(key, (0, now + per_seconds))
            if count >= limit:
                return False
            self._limits[key] = (count + 1, until)
            return True


class _HostedResponses:
    def send_header(self, keyword, value):
        if keyword.lower() != "x-content-type-options":
            super().send_header(keyword, value)

    def end_headers(self):
        self.send_header("Referrer-Policy", "no-referrer")
        super().send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Content-Security-Policy", CSP)
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            return self.err(404, "Hittades inte.")
        return self.err(code, "Ogiltig förfrågan.")

    def file(self, full, root, cache="no-store", download_name=None):
        return super().file(full, root, cache=cache, download_name=download_name)


class QuizmasterHandler(_HostedResponses, AdminHandler):
    """Quizmasterporten litar på identiteten från SSO-grinden."""

    def handle_one_request(self):
        self._app = None
        super().handle_one_request()

    @property
    def app(self):
        return self._app

    def host_ok(self) -> bool:
        return True

    def identity(self) -> str:
        return self.headers.get(EMAIL_HEADERS[0]) or self.headers.get(EMAIL_HEADERS[1]) or ""

    def _resolve(self):
        p = urlparse(self.path).path
        is_read = self.command in ("GET", "HEAD")
        if is_read and p == "/api/health":
            self.send(200, b'{"ok": true, "app": "musikquiz", "hosted": true}')
            return False
        email = self.identity()
        if not any(name in self.headers for name in EMAIL_HEADERS):
            email = self.server.dev_email
        try:
            self._app = self.server.hub.app_for_email(email)
        except HubFull:
            if p.startswith("/api/"):
                self.err(409, WORKSPACES_FULL)
            else:
                page = ('<!doctype html><html lang="sv"><meta charset="utf-8">'
                        f'<title>Musikquiz</title><p>{WORKSPACES_FULL}</p></html>')
                self.close_connection = True
                self.send(409, page.encode(), "text/html; charset=utf-8", headers={"Connection": "close"})
            return False
        if self.app is None:
            self.err(401, NOT_LOGGED_IN)
            return False
        api = p.startswith(("/api/admin/", "/api/host/"))
        page = is_read and (p in ("/", "/edit", "/host", "/hjalp") or
                            p.startswith(("/static/", "/media/", "/qmedia/")))
        if not (api or page) or p in ("/api/admin/lan", "/api/admin/tunnel/restart",
                                      "/api/admin/open-folder", "/api/admin/quit"):
            self.err(404, "Hittades inte.")
            return False
        return True

    def request_size_ok(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.err(400, "Ogiltig filstorlek.")
            return False
        if n < 0:
            self.err(400, "Ogiltig filstorlek.")
            return False
        if n > HOSTED_MAX_REQUEST:
            self.err(413, REQUEST_TOO_LARGE)
            return False
        return True

    def handle_expect_100(self):
        return self.request_size_ok() and super().handle_expect_100()

    def do_GET(self):
        if self._resolve():
            super().do_GET()

    # AdminHandler.do_HEAD anropar do_GET med samma anrop.
    def do_POST(self):
        if self._resolve() and self.request_size_ok():
            super().do_POST()

    def do_PUT(self):
        if self._resolve() and self.request_size_ok():
            if urlparse(self.path).path in ("/api/admin/media", "/api/admin/import"):
                self.connection.settimeout(30)
                try:
                    with self.app.hub.storage_lock:
                        super().do_PUT()
                finally:
                    self.connection.settimeout(None)
            else:
                super().do_PUT()

    def file(self, full, root, cache="no-cache", download_name=None):
        cache = "private" if urlparse(self.path).path.startswith(("/media/", "/qmedia/")) else "no-store"
        return super().file(full, root, cache=cache, download_name=download_name)

    def address_string(self):
        return self.app.hub.workspace_id(self.app)[:8]

    def log_message(self, fmt, *args):
        if self.app is not None:
            super().log_message(fmt, *args)


class PlayHandler(_HostedResponses, PublicHandler):
    """Spelporten hittar quiz via rumskoden och läser ingen identitet."""

    @property
    def app(self):
        return self._app

    def client_ip(self) -> str:
        return self.headers.get("CF-Connecting-IP") or self.client_address[0]

    def player_room_ok(self) -> bool:
        return self.app.code == self._code

    def _room(self, url, routes, *, media=False):
        match = re.fullmatch(r"/r/([A-Za-z]{4})(/.*)?", url.path)
        route = (match[2] or "") if match else ""
        if match is None or (route not in routes and not (media and route.startswith("/api/m/"))):
            self.err(404, "Hittades inte.")
            return None
        code = match[1].upper()
        hub = self.server.hub
        app = hub.app_for_code(code)
        if app is None:
            if hub.allow(self.client_ip(), "okänd kod", 60, 60):
                self.err(404, ROOM_NOT_FOUND)
            else:
                self.err(429, "För många försök. Vänta en minut och försök igen.")
            return None
        self._app, self._code = app, code
        self.path = self.path[7:] or "/"
        return route or "/"

    def do_GET(self):
        url = urlsplit(self.path)
        p = url.path
        if p == "/api/health":
            return self.send(200, b'{"ok": true}')
        if p == "/robots.txt":
            return self.send(200, b"User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        if p == "/":
            return self.static("start.html")
        if p.startswith("/static/") and p[8:] in PUBLIC_STATIC:
            return self.static(p[8:])
        route = self._room(url, ("", "/api/state"), media=True)
        if route == "/":
            return self.static("play.html")
        if route is not None:
            return self.player_get(route, parse_qs(url.query))

    def do_HEAD(self):
        self.err(404, "Hittades inte.")

    def do_POST(self):
        route = self._room(urlsplit(self.path), ("/api/join", "/api/answer"))
        if route is not None:
            return self.player_post(route)

    def log_message(self, fmt, *args):
        pass


def _dev_email(quiz_url):
    email = os.environ.get("MUSIKQUIZ_DEV_EMAIL", "")
    if email and not quiz_url.startswith("http://"):
        raise SystemExit("MUSIKQUIZ_DEV_EMAIL får bara användas när MUSIKQUIZ_QUIZ_URL börjar med http://.")
    return email


def serve(hub: Hub, play_port: int, qm_port: int, host: str = "127.0.0.1") -> tuple[Server, Server]:
    dev_email = _dev_email(hub.quiz_url)
    play = Server((host, play_port), PlayHandler, None)
    try:
        qm = Server((host, qm_port), QuizmasterHandler, None)
    except OSError:
        play.server_close()
        raise
    play.hub = qm.hub = hub
    qm.dev_email = dev_email
    for srv in (play, qm):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return play, qm


def main() -> None:
    quiz_url = os.environ.get("MUSIKQUIZ_QUIZ_URL", "").strip().rstrip("/")
    play_url = os.environ.get("MUSIKQUIZ_PLAY_URL", "").strip().rstrip("/")
    _dev_email(quiz_url)
    if not quiz_url or not play_url:
        raise SystemExit("Sätt både MUSIKQUIZ_QUIZ_URL och MUSIKQUIZ_PLAY_URL.")
    try:
        play_port = int(os.environ.get("PORT_PLAY", "8080"))
        qm_port = int(os.environ.get("PORT_QM", "8081"))
        quota_bytes = int(os.environ.get("MUSIKQUIZ_QUOTA_GB", "2")) * 1024**3
        max_workspaces = int(os.environ.get("MUSIKQUIZ_MAX_WS", "40"))
        total_bytes = int(os.environ.get("MUSIKQUIZ_TOTAL_GB", "100")) * 1024**3
    except ValueError:
        raise SystemExit("Portar, utrymmesgränser och antal bibliotek måste anges som heltal.") from None
    domains = tuple(os.environ.get("MUSIKQUIZ_DOMAINS", "helsingborg.se").split(","))
    hub = Hub(os.environ.get("MUSIKQUIZ_DATA", "/data"), quiz_url, play_url, domains=domains,
              quota_bytes=quota_bytes, max_workspaces=max_workspaces, total_bytes=total_bytes)
    hub.restore_active()
    servers = serve(hub, play_port, qm_port, host=os.environ.get("MUSIKQUIZ_BIND", "0.0.0.0"))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    main()

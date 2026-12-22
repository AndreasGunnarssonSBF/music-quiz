"""Musikquiz i webbläge, med ett bibliotek per inloggad quizmaster."""
import hashlib
import json
import os
import re
import stat
import threading
import time
from urllib.parse import urlparse

from library import Library, write_json
from server import AdminHandler, App, BaseHandler, Server

NOT_LOGGED_IN = "Du är inte inloggad. Ladda om sidan."
WORKSPACES_FULL = "Det finns inte plats för fler bibliotek just nu. Hör av dig till Andreas."
EMAIL_HEADERS = ("X-Forwarded-Email", "X-Auth-Request-Email")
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
        self._apps = {}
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
                self._apps.pop(wid, None)
                self._usage.pop(wid, None)
                self._total_usage = None
                with os.scandir(self.ws_root) as entries:
                    if sum(entry.is_dir() for entry in entries) >= self.max_workspaces:
                        raise HubFull
            now = time.time()
            app = self._apps.get(wid)
            if app is None:
                app = App(lib=Library(root=folder), hub=self)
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


class QuizmasterHandler(AdminHandler):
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

    def do_GET(self):
        if self._resolve():
            super().do_GET()

    # AdminHandler.do_HEAD anropar do_GET med samma anrop.
    def do_POST(self):
        if self._resolve():
            super().do_POST()

    def do_PUT(self):
        if self._resolve():
            super().do_PUT()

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

    def file(self, full, root, cache="no-cache", download_name=None):
        cache = "private" if urlparse(self.path).path.startswith(("/media/", "/qmedia/")) else "no-store"
        return super().file(full, root, cache=cache, download_name=download_name)

    def address_string(self):
        return self.app.hub.workspace_id(self.app)[:8]

    def log_message(self, fmt, *args):
        if self.app is not None:
            super().log_message(fmt, *args)


class _PendingPlayHandler(BaseHandler):
    """Spelportens vägar kommer i nästa uppgift."""

    def do_GET(self):
        self.err(404, "Hittades inte.")

    do_HEAD = do_POST = do_PUT = do_GET

    def log_message(self, fmt, *args):
        pass


def _dev_email(quiz_url):
    email = os.environ.get("MUSIKQUIZ_DEV_EMAIL", "")
    if email and not quiz_url.startswith("http://"):
        raise SystemExit("MUSIKQUIZ_DEV_EMAIL får bara användas när MUSIKQUIZ_QUIZ_URL börjar med http://.")
    return email


def serve(hub: Hub, play_port: int, qm_port: int) -> tuple[Server, Server]:
    dev_email = _dev_email(hub.quiz_url)
    play = Server(("127.0.0.1", play_port), _PendingPlayHandler, None)
    try:
        qm = Server(("127.0.0.1", qm_port), QuizmasterHandler, None)
    except OSError:
        play.server_close()
        raise
    qm.hub, qm.dev_email = hub, dev_email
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
    servers = serve(hub, play_port, qm_port)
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

"""Musikquiz i webbläge, med ett bibliotek per inloggad quizmaster."""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse, urlsplit

from aihelp import NAME_ROUNDS, DEFAULT_MODEL, DEFAULT_URL, AiClient, AiError, library_pool, wrong_options
from library import ImportTooLarge, Library, valid_id, write_json
from server import ActiveQuiz, AdminHandler, App, PUBLIC_STATIC, PublicHandler, ROOM_NOT_FOUND, Server, _json

NOT_LOGGED_IN = "Du är inte inloggad. Ladda om sidan."
WORKSPACES_FULL = "Det finns inte plats för fler bibliotek just nu. Hör av dig till Andreas."
EMAIL_HEADER = "X-Forwarded-Email"
CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
ROOM_MAX_AGE = 12 * 3600
SHARE_MAX_AGE = 30 * 86400
SHARE_NOT_FOUND = "Delningslänken är ogiltig eller har gått ut."
HOSTED_MAX_REQUEST = 95 * 1024 * 1024
UPLOAD_READ_TIMEOUT = 30
UPLOAD_BODY_TIMEOUT = 15 * 60
REQUEST_TOO_LARGE = "Filen är större än 95 MB. Korta ner eller komprimera den."
SERVER_STORAGE_FULL = "Servern har inte plats för fler filer just nu. Hör av dig till Andreas."
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")


class HubFull(Exception):
    """Taket för antal bibliotek är nått."""


def _disk_usage(root, receiving=None):
    receiving = receiving or {}
    total = 0
    for folder, dirs, files in os.walk(root):
        if receiving:
            dirs[:] = [name for name in dirs if os.path.join(folder, name) not in receiving]
        for name in files:
            path = os.path.join(folder, name)
            if path in receiving:
                total += receiving[path]
                continue
            try:
                info = os.stat(path, follow_symlinks=False)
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
                 total_bytes: int = 100 * 1024**3, ai: AiClient | None = None):
        self.root = root
        self.quiz_url = quiz_url
        self.play_url = play_url
        self.domains = tuple(domain.strip().lower() for domain in domains)
        self.quota_bytes = quota_bytes
        self.max_workspaces = max_workspaces
        self.total_bytes = total_bytes
        self.ai = ai
        self.ws_root = os.path.join(root, "ws")
        os.makedirs(self.ws_root, exist_ok=True)
        self._lock = threading.Lock()
        self.storage_lock = threading.Lock()
        self._apps = {}
        self._codes = {}
        self._usage = {}
        self._total_usage = None
        self._receiving = {}
        self._reserved = Counter()
        self._limits = {}
        self._next_limit_cleanup = 0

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
                    app._workspace = {"email": email}
                if not isinstance(app._workspace, dict) or app._workspace.get("email") != email:
                    return None
                self._apps[wid] = app
            if app._workspace["email"] != email:
                return None
            meta = app._workspace.copy()
            last_used = meta.get("last_used")
            if type(meta.get("created")) not in (int, float):
                meta["created"] = last_used if type(last_used) in (int, float) else now
            if type(last_used) not in (int, float) or now - last_used >= 3600:
                meta["last_used"] = now
            if meta != app._workspace:
                write_json(path, meta)
                app._workspace = meta
                self._usage.pop(wid, None)
                self._total_usage = None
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
            app = None
            try:
                folder = os.path.join(self.ws_root, wid)
                path = os.path.join(folder, ".state", "room.json")
                room = _read_room(path)
                qid, code, started = room.get("quiz"), room.get("code"), room.get("started")
                if (not isinstance(qid, str) or not isinstance(code, str) or
                        not isinstance(started, (int, float)) or not 0 <= now - started < ROOM_MAX_AGE):
                    continue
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
                        write_json(path, {**room, "code": assigned})
                    count += 1
            except Exception:
                if app is not None:
                    with app.game.cond:
                        app.game.deactivate()
                        self.release_code(app)
        return count

    def workspace_id(self, app) -> str:
        return os.path.basename(app.lib.root)

    def workspace_email(self, app) -> str:
        return app._workspace["email"]

    def _share_path(self, token: str) -> str:
        name = hashlib.sha256(token.encode()).hexdigest()[:20] + ".json"
        return os.path.join(self.root, "shares", name)

    def create_share(self, app, qid: str) -> str:
        quiz = app.lib.load(qid)
        token = secrets.token_urlsafe(16)
        path = self._share_path(token)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, {"ws": self.workspace_id(app), "qid": qid,
                          "title": quiz.get("title") or qid, "created": time.time()})
        return token

    def resolve_share(self, token: str) -> tuple[App, str, str] | None:
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{22}", token):
            return None
        share = _read_room(self._share_path(token))
        wid, qid = share.get("ws"), share.get("qid")
        title, created = share.get("title"), share.get("created")
        if (not isinstance(wid, str) or not re.fullmatch(r"[0-9a-f]{20}", wid) or
                not isinstance(qid, str) or not valid_id(qid) or not isinstance(title, str) or
                type(created) not in (int, float) or not 0 <= time.time() - created < SHARE_MAX_AGE):
            return None
        folder = os.path.join(self.ws_root, wid)
        if not os.path.isfile(os.path.join(folder, "Quiz", qid, "quiz.json")):
            return None
        email = _read_room(os.path.join(folder, "ws.json")).get("email")
        if not isinstance(email, str) or hashlib.sha256(email.encode()).hexdigest()[:20] != wid:
            return None
        app = self.app_for_email(email)
        return (app, qid, title) if app is not None else None

    def usage(self, app) -> int:
        wid = self.workspace_id(app)
        with self._lock:
            now = time.monotonic()
            cached = self._usage.get(wid)
            if not cached or now - cached[0] >= 30:
                cached = self._usage[wid] = (now, _disk_usage(app.lib.root, self._receiving))
            return cached[1]

    def total_usage(self) -> int:
        with self._lock:
            now = time.monotonic()
            cached = self._total_usage
            if not cached or now - cached[0] >= 60:
                with os.scandir(self.ws_root) as entries:
                    total = sum(_disk_usage(entry.path, self._receiving) for entry in entries if entry.is_dir())
                cached = self._total_usage = (now, total)
            return cached[1]

    def invalidate_usage(self, app) -> None:
        with self._lock:
            self._usage.pop(self.workspace_id(app), None)
            self._total_usage = None

    def storage_error(self, app, n):
        usage = self.usage(app)
        if usage + self._reserved[self.workspace_id(app)] + n > self.quota_bytes:
            used = f"{usage / 1024**3:.1f}".removesuffix(".0").replace(".", ",")
            quota = f"{self.quota_bytes / 1024**3:.1f}".removesuffix(".0").replace(".", ",")
            return 413, f"Biblioteket är fullt ({used} av {quota} GB). Ta bort ett quiz eller några filer."
        if self.total_usage() + sum(self._reserved.values()) + n > self.total_bytes:
            return 507, SERVER_STORAGE_FULL
        return None

    def copy_error(self, app, qid):
        return self.storage_error(app, _disk_usage(app.lib.path(qid)))

    # Anropas under storage_lock. Under mottagningen räknas bara de byte
    # som redan fanns i filen; de nya byten ingår i reservationen.
    def reserve_storage(self, app, path, n, existing=0):
        with self._lock:
            self._receiving[path] = existing
        self._reserved[self.workspace_id(app)] += n

    def release_storage(self, app, path, n):
        wid = self.workspace_id(app)
        self._reserved[wid] -= n
        if not self._reserved[wid]:
            del self._reserved[wid]
        with self._lock:
            del self._receiving[path]
            self._usage.pop(wid, None)
            self._total_usage = None

    def check_import_space(self, app, n):
        library_left = self.quota_bytes - self.usage(app) - self._reserved[self.workspace_id(app)]
        server_left = self.total_bytes - self.total_usage() - sum(self._reserved.values())
        if n > min(library_left, server_left):
            if server_left < library_left:
                raise ImportTooLarge(SERVER_STORAGE_FULL, status=507)
            raise ImportTooLarge()

    @contextmanager
    def reserve_import(self, app, staging, n):
        with self.storage_lock:
            self.check_import_space(app, n)
            self.reserve_storage(app, staging, n)
        published = False

        def publish(title):
            nonlocal published
            extra = max(0, _disk_usage(staging) - n)
            with self.storage_lock:
                self.check_import_space(app, extra)
                qid = app.lib.new_id(title)
                os.rename(staging, os.path.join(app.lib.quiz_dir, qid))
                self.release_storage(app, staging, n)
                published = True
            return qid

        try:
            yield publish
        finally:
            if not published:
                with self.storage_lock:
                    self.release_storage(app, staging, n)

    def allow(self, ip: str, bucket: str, limit: int, per_seconds: int, *, global_limit=None) -> bool:
        if ":" in ip:
            try:
                ip = ipaddress.ip_network((ip, 64), strict=False).network_address
            except ValueError:
                pass
        with self._lock:
            now = time.monotonic()
            if now >= self._next_limit_cleanup:
                self._limits = {key: entry for key, entry in self._limits.items() if entry[1] > now}
                self._next_limit_cleanup = now + 1
            for key, cap in (((None, bucket), global_limit), ((ip, bucket), limit)):
                if cap is None:
                    continue
                count, until = self._limits.get(key, (0, 0))
                if until <= now:
                    count, until = 0, now + per_seconds
                if count >= cap:
                    return False
                self._limits[key] = (count + 1, until)
            return True


class _HostedResponses:
    # Ett POST som nekas innan kroppen lästs (CSRF, utloggad, okänd väg) läser först en liten kropp. Annars kan
    # Windows återställa anslutningen (RST) innan klienten hunnit läsa felsvaret. PUT (filer) rörs inte.
    def handle_one_request(self):
        self._body_read = False
        super().handle_one_request()

    def body(self, *args, **kwargs):
        self._body_read = True
        return super().body(*args, **kwargs)

    def err(self, code, msg):
        if self.command == "POST" and not getattr(self, "_body_read", True):
            self._body_read = True
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if 0 < n <= 1024 * 1024:
                try:
                    self.rfile.read(n)
                except OSError:
                    pass
        return super().err(code, msg)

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

    def file(self, full, root, cache="no-store", download_name=None, *, window=None):
        return super().file(full, root, cache=cache, download_name=download_name, window=window)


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
        return self.headers.get(EMAIL_HEADER, self.server.dev_email)

    def _deny(self, code, msg):
        """Neka innan kroppen lästs. En liten kropp läses först, annars kan Windows återställa anslutningen
        (RST) innan klienten hunnit läsa svaret. Större kroppar lämnas olästa och anslutningen stängs."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if 0 < n <= 1024 * 1024 and not getattr(self, "_body_read", False):
            self._body_read = True
            try:
                self.rfile.read(n)
            except OSError:
                pass
        return self.err(code, msg)

    def _resolve(self):
        p = urlparse(self.path).path
        is_read = self.command in ("GET", "HEAD")
        if is_read and p == "/api/health":
            self.send(200, b'{"ok": true, "app": "musikquiz", "hosted": true}')
            return False
        try:
            self._app = self.server.hub.app_for_email(self.identity())
        except HubFull:
            if p.startswith("/api/"):
                self._deny(409, WORKSPACES_FULL)
            else:
                page = ('<!doctype html><html lang="sv"><meta charset="utf-8">'
                        f'<title>Musikquiz</title><p>{WORKSPACES_FULL}</p></html>')
                self.close_connection = True
                self.send(409, page.encode(), "text/html; charset=utf-8", headers={"Connection": "close"})
            return False
        if self.app is None:
            self._deny(401, NOT_LOGGED_IN)
            return False
        api = p.startswith(("/api/admin/", "/api/host/"))
        page = is_read and (p in ("/", "/edit", "/host", "/hjalp") or
                            p.startswith(("/static/", "/media/", "/qmedia/", "/dela/")))
        if not (api or page) or p in ("/api/admin/lan", "/api/admin/tunnel/restart",
                                      "/api/admin/open-folder", "/api/admin/quit"):
            self._deny(404, "Hittades inte.")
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
        if not self._resolve():
            return
        url = urlparse(self.path)
        if url.path.startswith("/dela/"):
            if self.app.hub.resolve_share(url.path[6:]) is None:
                return self.err(404, SHARE_NOT_FOUND)
            return self.static("share.html")
        if url.path == "/api/admin/share":
            token = parse_qs(url.query).get("token", [""])[0]
            share = self.app.hub.resolve_share(token)
            if share is None:
                return self.err(404, SHARE_NOT_FOUND)
            source, qid, title = share
            try:
                quiz = source.lib.load(qid)
                questions = sum(len(r.get("questions") or []) for r in quiz.get("rounds") or [])
            except (KeyError, OSError, ValueError):
                return self.err(404, SHARE_NOT_FOUND)
            return self.send(200, _json({"title": quiz.get("title") or title, "questions": questions}))
        super().do_GET()

    # AdminHandler.do_HEAD anropar do_GET med samma anrop.
    def do_POST(self):
        if self._resolve() and self.request_size_ok():
            super().do_POST()

    def admin_post(self, p, d):
        app = self.app
        hub = app.hub
        if p == "/api/admin/share":
            with hub.storage_lock:
                try:
                    token = hub.create_share(app, str(d.get("id")))
                except (KeyError, FileNotFoundError):
                    return self.err(404, "Quizet finns inte.")
                except (OSError, ValueError):
                    return self.err(500, "Kunde inte skapa delningslänken.")
            return self.send(200, _json({"link": f"{hub.quiz_url}/dela/{token}"}))
        if p == "/api/admin/share/accept":
            return self.accept_share(d.get("token"))
        if p == "/api/admin/ai/wrong":
            if hub.ai is None:
                return self.err(404, "Hittades inte.")
            if not hub.allow(hub.workspace_id(app), "ai", 30, 3600):
                return self.err(429, "Du har använt AI-hjälpen många gånger den senaste timmen. Försök igen senare.")
            try:
                rnd = d.get("round")
                names = isinstance(rnd, dict) and rnd.get("type") in NAME_ROUNDS
                result = wrong_options(hub.ai, rnd, library_pool(app.lib) if names else None)
            except AiError as e:
                return self.err(503, str(e))
            return self.send(200, _json(result))
        return super().admin_post(p, d)

    def accept_share(self, token):
        app = self.app
        hub = app.hub

        def check_space(size):
            error = hub.storage_error(app, size)
            if error:
                status, message = error
                raise ImportTooLarge(message, status=status)

        with hub.storage_lock:
            share = hub.resolve_share(token)
            if share is None:
                return self.err(404, SHARE_NOT_FOUND)
            source, qid, _ = share
            try:
                new = app.lib.copy_from(source.lib, qid, check_space=check_space)
            except ImportTooLarge as e:
                return self.err(e.status, str(e))
            except (KeyError, FileNotFoundError):
                return self.err(404, SHARE_NOT_FOUND)
            except (OSError, ValueError, TypeError, AttributeError):
                return self.err(500, "Kunde inte kopiera quizet.")
            finally:
                hub.invalidate_usage(app)
        return self.send(200, _json({"id": new}))

    def do_PUT(self):
        if self._resolve() and self.request_size_ok():
            super().do_PUT()

    def read_upload(self, n, f):
        deadline = time.monotonic() + UPLOAD_BODY_TIMEOUT
        previous_timeout = self.connection.gettimeout()
        try:
            while n > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("uppladdningen tog för lång tid")
                self.connection.settimeout(min(UPLOAD_READ_TIMEOUT, left))
                # read1 gör högst en läsning från anslutningen före nästa tidskontroll.
                chunk = self.rfile.read1(min(1024 * 1024, n))
                if not chunk:
                    raise OSError("avbrutet")
                f.write(chunk)
                n -= len(chunk)
            if time.monotonic() > deadline:
                raise TimeoutError("uppladdningen tog för lång tid")
        finally:
            self.connection.settimeout(previous_timeout)

    def receive_upload(self, n, dest, *, append=False, publish=None):
        app = self.app
        hub = app.hub
        part = dest if append else dest + ".part"
        with hub.storage_lock:
            error = hub.storage_error(app, n)
            if error:
                return error, None
            existing = os.path.getsize(part) if append and os.path.exists(part) else 0
            hub.reserve_storage(app, part, n, existing)
        received, result = False, None
        try:
            received = self.receive(n, part, append=append, staged=True)
        finally:
            with hub.storage_lock:
                try:
                    if received and not append:
                        if publish is None:
                            os.replace(part, dest)
                        else:
                            result = publish(part)
                except OSError:
                    received = False
                finally:
                    if not append:
                        try:
                            os.remove(part)
                        except OSError:
                            pass
                    hub.release_storage(app, part, n)
        return (None, result) if received else ((400, "Uppladdningen avbröts."), None)

    def media_upload(self, qid, filename, n):
        app = self.app
        lib = app.lib
        if app.import_lock.acquire(blocking=False):
            try:
                self.expire_imports()
            finally:
                app.import_lock.release()
        with app.hub.storage_lock:
            lib.media_name(qid, filename)  # Kontrollera filtypen före mottagningen.
            original = os.stat(lib.path(qid))

        def publish(part):
            if not os.path.samestat(original, os.stat(lib.path(qid))):
                raise KeyError(qid)
            name = lib.media_name(qid, filename)
            os.replace(part, os.path.join(lib.media_dir(qid), name))
            return name

        dest = os.path.join(lib.tmp_dir, f"media-{secrets.token_hex(16)}")
        error, name = self.receive_upload(n, dest, publish=publish)
        if error:
            return self.err(*error)
        return self.send(200, _json({"name": name}))

    def import_received(self, path):
        app = self.app
        return app.lib.import_zip(path, reserve=lambda staging, n: app.hub.reserve_import(app, staging, n))

    def file(self, full, root, cache="no-cache", download_name=None, *, window=None):
        cache = "private" if urlparse(self.path).path.startswith(("/media/", "/qmedia/")) else "no-store"
        return super().file(full, root, cache=cache, download_name=download_name, window=window)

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
            if hub.allow(self.client_ip(), "okänd kod", 60, 60, global_limit=600):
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


def _admin_workspaces(root):
    ws_root = os.path.join(root, "ws")
    if not os.path.isdir(ws_root):
        return []
    workspaces = []
    with os.scandir(ws_root) as entries:
        for entry in entries:
            if not re.fullmatch(r"[0-9a-f]{20}", entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            meta = _read_room(os.path.join(entry.path, "ws.json"))
            if isinstance(meta.get("email"), str):
                workspaces.append((entry.name, entry.path, meta))
    return sorted(workspaces)


def _admin_date(value):
    if type(value) not in (int, float):
        return "–"
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))
    except (OSError, OverflowError, ValueError):
        return "–"


def _admin_list(workspaces):
    limit = int(os.environ.get("MUSIKQUIZ_TOTAL_GB", "100")) * 1024**3
    rows = []
    total = 0
    for wid, folder, meta in workspaces:
        quiz_dir = os.path.join(folder, "Quiz")
        count = sum(valid_id(name) and os.path.isfile(os.path.join(quiz_dir, name, "quiz.json"))
                    for name in os.listdir(quiz_dir)) if os.path.isdir(quiz_dir) else 0
        size = _disk_usage(folder)
        total += size
        rows.append((wid[:8], meta["email"], _admin_date(meta.get("created")),
                     _admin_date(meta.get("last_used")), f"{count} quiz", f"{size} byte"))
    for row in rows:
        print(*row, sep="\t")
    print(f"Totalt\t{total} / {limit} byte")


def _admin_restore(folder, name):
    trash = os.path.join(folder, "Papperskorg")
    trashed = {}
    if os.path.isdir(trash):
        with os.scandir(trash) as entries:
            for entry in entries:
                qid = re.sub(r"-[0-9]{8}-[0-9]{6}$", "", entry.name)
                if (valid_id(qid) and entry.is_dir(follow_symlinks=False) and
                        os.path.isfile(os.path.join(entry.path, "quiz.json"))):
                    trashed[entry.name] = (qid, entry.path)
    if name is None:
        for item in sorted(trashed):
            print(item)
        return 0
    if name not in trashed:
        return 1
    qid, src = trashed[name]
    quiz_dir = os.path.join(folder, "Quiz")
    dest, n = os.path.join(quiz_dir, qid), 2
    while os.path.lexists(dest):
        suffix = f"-{n}"
        dest = os.path.join(quiz_dir, qid[:80 - len(suffix)] + suffix)
        n += 1
    os.rename(src, dest)
    return 0


def _admin_delete(root, wid, folder):
    shutil.rmtree(folder)
    shares = os.path.join(root, "shares")
    if os.path.isdir(shares):
        with os.scandir(shares) as entries:
            for entry in entries:
                if (re.fullmatch(r"[0-9a-f]{20}\.json", entry.name) and
                        entry.is_file(follow_symlinks=False) and _read_room(entry.path).get("ws") == wid):
                    os.remove(entry.path)


def admin(argv: list[str], root: str) -> int:
    try:
        match argv:
            case ["list"]:
                _admin_list(_admin_workspaces(root))
                return 0
            case ["restore", selector] | ["restore", selector, "--quiz", _] | ["delete", selector, "--yes"]:
                selector = selector.strip().lower()
            case _:
                return 2
        matches = [(wid, folder) for wid, folder, meta in _admin_workspaces(root)
                   if selector in (wid, wid[:8], meta["email"].lower())]
        if len(matches) != 1:
            return 1
        wid, folder = matches[0]
        if argv[0] == "restore":
            return _admin_restore(folder, argv[3] if len(argv) == 4 else None)
        _admin_delete(root, wid, folder)
        return 0
    except (OSError, ValueError):
        return 1


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "admin":
        raise SystemExit(admin(sys.argv[2:], os.environ.get("MUSIKQUIZ_DATA", "/data")))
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
    key = os.environ.get("MUSIKQUIZ_AI_KEY", "").strip()
    ai = None
    if key:
        url = os.environ.get("MUSIKQUIZ_AI_URL", "").strip() or DEFAULT_URL
        model = os.environ.get("MUSIKQUIZ_AI_MODEL", "").strip() or DEFAULT_MODEL
        ai = AiClient(url, key, model)
    hub = Hub(os.environ.get("MUSIKQUIZ_DATA", "/data"), quiz_url, play_url, domains=domains,
              quota_bytes=quota_bytes, max_workspaces=max_workspaces, total_bytes=total_bytes, ai=ai)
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

"""Snabbtest av webbläget: python tests/test_hosted.py"""
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import zipfile
from collections import deque
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ["MUSIKQUIZ_NO_TUNNEL"] = "1"

import hosted  # noqa: E402
import library  # noqa: E402
from aihelp import check_wrong, library_pool, wrong_options  # noqa: E402
from hosted import Hub, HubFull, main, serve  # noqa: E402
from library import Library, write_json  # noqa: E402
from server import APP_VERSION, App  # noqa: E402

A, B, C = "anna.a@helsingborg.se", "bertil.b@helsingborg.se", "carin.c@helsingborg.se"
QUIZ_URL, PLAY_URL = "https://quiz.example.test", "https://spela.example.test"
fails = 0


def check(name, ok):
    global fails
    print(("OK   " if ok else "FEL  ") + name)
    fails += 0 if ok else 1


def hub_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL, max_workspaces=2)
    a = hub.app_for_email(A)
    check("första besöket skapar biblioteket", a.lib.list_ids() == ["exempelquiz"])
    check("samma adress ger samma App", hub.app_for_email(A) is a)
    check("versaler och blanksteg spelar ingen roll", hub.app_for_email(" Anna.A@Helsingborg.se ") is a)
    check("fel domän ger None", hub.app_for_email("anna@example.com") is None)
    check("trasig adress ger None", all(hub.app_for_email(email) is None for email in
                                       ("", "anna", "a@b@helsingborg.se", "../x@helsingborg.se")))
    ws = os.path.join(root, "ws")
    check("adressen finns inte i något mappnamn", all("anna" not in name for name in os.listdir(ws)))
    wid = hashlib.sha256(A.encode()).hexdigest()[:20]
    with open(os.path.join(ws, wid, "ws.json"), encoding="utf-8") as f:
        meta = json.load(f)
    check("biblioteket har rätt id och metadata", hub.workspace_id(a) == wid and
          hub.workspace_email(a) == meta["email"] == A and meta["created"] <= meta["last_used"])
    only_a = a.lib.create("Bara i A")
    b = hub.app_for_email(B)
    check("två adresser har olika bibliotek", only_a in a.lib.list_ids() and only_a not in b.lib.list_ids())
    try:
        hub.app_for_email(C)
    except HubFull:
        full = True
    else:
        full = False
    check("taket för antal bibliotek håller", full and hub.app_for_email(A) is a and hub.app_for_email(B) is b)

    a.lib.delete(only_a)
    before_a, before_total = hub.usage(a), hub.total_usage()
    trashed = os.path.join(a.lib.trash_dir, os.listdir(a.lib.trash_dir)[0], "media", "test.mp3")
    with open(trashed, "wb") as f:
        f.write(b"x" * 123)
    check("utrymmessiffrorna cachas", hub.usage(a) == before_a and hub.total_usage() == before_total)
    hub.invalidate_usage(a)
    check("papperskorgen räknas in lokalt och totalt", hub.usage(a) == before_a + 123 and
          hub.total_usage() == before_total + 123)
    check("totalen räknar även bibliotek som inte öppnats i processen",
          Hub(root, QUIZ_URL, PLAY_URL).total_usage() == hub.total_usage())

    a.lib.create("Tas bort")
    shutil.rmtree(os.path.join(ws, wid))
    fresh = hub.app_for_email(A)
    check("borttagen mapp släpper appen", fresh is not a and fresh.lib.list_ids() == ["exempelquiz"])
    check("spärren räknar per ip och hink",
          [hub.allow("1.1.1.1", "x", 2, 60) for _ in range(3)] == [True, True, False] and
          hub.allow("2.2.2.2", "x", 2, 60) and hub.allow("1.1.1.1", "y", 2, 60))


@contextmanager
def ports(hub):
    play, qm = serve(hub, 0, 0)
    try:
        yield play.server_address[1], qm.server_address[1]
    finally:
        for server in (play, qm):
            server.shutdown()
            server.server_close()


def call(port, method, path, body=None, headers=None, conn=None):
    c = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        c.request(method, path, body=data, headers=headers or {})
        response = c.getresponse()
        raw = response.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return response.status, data, response.headers
    finally:
        if conn is None:
            c.close()


def quiz_zip(title, media=b"ID3data"):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("quiz.json", json.dumps({"title": title, "rounds": []}))
        z.writestr("media/test.mp3", media)
    return raw.getvalue()


def short_put(port, path, n, headers, abort=True):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as c:
        c.request("PUT", path, b"ID3", {**headers, "Content-Length": str(n)})
        if abort:
            c.sock.shutdown(socket.SHUT_WR)
        response = c.getresponse()
        return response.status, json.loads(response.read()), response.headers


def upload_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a = hub.app_for_email(A)
    change = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    media = "/api/admin/media?id=exempelquiz&name=test.mp3"
    mdir = a.lib.media_dir("exempelquiz")
    imp = "/api/admin/import"
    quota_error = "Biblioteket är fullt ("
    with ports(hub) as (_, qm):
        try:
            s, d, h = short_put(qm, media, 96 * 1024**2, change, abort=False)
            ok = s == 413 and h.get("Connection") == "close" and d == {
                "error": "Filen är större än 95 MB. Korta ner eller komprimera den."}
        except (OSError, http.client.HTTPException):
            ok = False
        check("för stor fil nekas innan kroppen läses", ok)
        s, _, _ = short_put(qm, media, 100, change)
        check("ingen halv fil blir kvar", s == 400 and not os.path.exists(os.path.join(mdir, "test.mp3")) and
              not any(name.endswith(".part") for name in os.listdir(mdir)))

        before, total = hub.usage(a), hub.total_usage()
        hub.quota_bytes = before + 1000
        s, d, _ = call(qm, "PUT", media, b"x" * 2000, change)
        check("full kvot nekar uppladdning", s == 413 and d["error"].startswith(quota_error))
        hub.quota_bytes = 2 * 1024**3
        hub.total_bytes = total + 1000
        s, d, _ = call(qm, "PUT", media, b"x" * 2000, change)
        check("fullt på servern nekar uppladdning", s == 507 and d == {
            "error": "Servern har inte plats för fler filer just nu. Hör av dig till Andreas."})
        hub.total_bytes = 100 * 1024**3
        before, total = hub.usage(a), hub.total_usage()
        s, _, _ = call(qm, "PUT", media, b"x" * 2000, change)
        check("uppladdning uppdaterar utrymmessiffrorna", s == 200 and
              hub.usage(a) == before + 2000 and hub.total_usage() == total + 2000)

        raw = quiz_zip("Import i delar")
        size = len(raw) // 3
        pieces = [raw[:size], raw[size:2 * size], raw[2 * size:]]
        upload = imp + "?name=test.zip&upload=1234567890abcdef&parts=3&part="
        s, _, _ = call(qm, "PUT", upload + "1", pieces[1], change)
        check("del i fel ordning ger 409", s == 409)
        before = hub.usage(a)
        s, d, _ = call(qm, "PUT", upload + "0", pieces[0], change)
        check("första delen lagras utan att importeras", s == 200 and "id" not in d and
              hub.usage(a) == before + len(pieces[0]))
        s, _, _ = call(qm, "PUT", upload + "0", pieces[0], change)
        check("en redan mottagen del skrivs aldrig igen", s == 409)
        s, _, _ = short_put(qm, upload + "1", 100, change)
        check("en avbruten del lämnar föregående delar intakta", s == 400 and
              hub.usage(a) == before + len(pieces[0]))
        s, _, _ = call(qm, "PUT", upload + "1", pieces[1], change)
        final_status, d, _ = call(qm, "PUT", upload + "2", pieces[2], change)
        qid = d.get("id")
        check("import i tre delar ger ett quiz", s == final_status == 200 and qid in a.lib.list_ids() and
              a.lib.media_files(qid) == ["test.mp3"] and os.listdir(a.lib.tmp_dir) == [])
        ids = set(a.lib.list_ids())
        s, d, _ = call(qm, "PUT", upload + "2", pieces[2], change)
        check("omförsök efter sista delen ger samma id utan en extra kopia", s == 409 and qid and
              d.get("id") == qid and set(a.lib.list_ids()) == ids)

        limited = imp + "?name=test.zip&upload=abcdef1234567890&parts=3&part="
        before = hub.usage(a)
        hub.quota_bytes = before + len(pieces[0]) + len(pieces[1]) - 1
        s, _, _ = call(qm, "PUT", limited + "0", pieces[0], change)
        s2, d, _ = call(qm, "PUT", limited + "1", pieces[1], change)
        check("tidigare delar räknas vid kvotkontrollen", s == 200 and s2 == 413 and
              d["error"].startswith(quota_error) and hub.usage(a) == before)

        before = hub.usage(a)
        hub.quota_bytes = before + 1000
        compressed = quiz_zip("För stor efter uppackning", b"x" * 4096)
        ids = set(a.lib.list_ids())
        files = os.listdir(mdir)
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("Inget får packas upp")):
            try:
                s, d, _ = call(qm, "PUT", imp, compressed, change)
            except http.client.RemoteDisconnected:
                s, d = None, None
        check("zip större än kvoten nekas innan uppackning", s == 413 and d == {
            "error": "Quizfilen är för stor för biblioteket."} and ids == set(a.lib.list_ids()) and
              os.listdir(mdir) == files and os.listdir(a.lib.tmp_dir) == [] and hub.usage(a) == before)
        hub.quota_bytes = 2 * 1024**3
        hub.total_bytes = hub.total_usage() + 1000
        s, d, _ = call(qm, "PUT", imp, compressed, change)
        check("uppackning räknas också mot serverns utrymme", s == 507 and
              d.get("error") == hosted.SERVER_STORAGE_FULL and os.listdir(a.lib.tmp_dir) == [])
        hub.total_bytes = 100 * 1024**3

        s, d, _ = call(qm, "POST", "/api/admin/quiz/duplicate", {"id": "exempelquiz"}, change)
        check("kopiering uppdaterar utrymmessiffrorna", s == 200 and hub.usage(a) > before)
        copied = d["id"]
        s, d, _ = call(qm, "PUT", imp, quiz_zip("Hel zip"), change)
        check("import utan upload fungerar", s == 200 and d.get("id") in a.lib.list_ids())
        old = time.time() - 8 * 86400
        os.utime(a.lib.path(copied), (old, old))
        before = hub.usage(a)
        s, _, _ = call(qm, "POST", "/api/admin/quiz/delete", {"id": copied}, change)
        check("papperskorgen räknas i utrymmet", s == 200 and hub.usage(a) == before)
        if os.path.isdir(a.lib.trash_dir):
            trashed = os.path.join(a.lib.trash_dir, os.listdir(a.lib.trash_dir)[0])
            check("sju dagar räknas från när quizet tas bort", os.path.getmtime(trashed) > old)
            os.utime(trashed, (old, old))
        purge = getattr(a.lib, "purge_trash", lambda days: 0)
        removed = purge(7)
        hub.invalidate_usage(a)
        check("gammal papperskorg töms", removed == 1 and hub.usage(a) < before)

        old_quiz = a.lib.create("Gammalt borttaget quiz")
        a.lib.delete(old_quiz)
        trashed = os.path.join(a.lib.trash_dir, os.listdir(a.lib.trash_dir)[0])
        os.utime(trashed, (old, old))
        restarted = Hub(root, QUIZ_URL, PLAY_URL)
        restarted.total_usage()
        reopened = restarted.app_for_email(A)
        check("Hub tömmer gammal papperskorg när en App skapas", not os.path.exists(trashed) and
              restarted.total_usage() == restarted.usage(reopened))


def slow_upload_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a = hub.app_for_email(A)
    hub.app_for_email(B)
    change_a = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    change_b = {**change_a, "X-Forwarded-Email": B}
    media = "/api/admin/media?id=exempelquiz&name=liten.mp3"
    size = 4096
    with ports(hub) as (_, qm):
        for path in (media, "/api/admin/import"):
            before = hub.usage(a)
            hub.quota_bytes = before + size + 512
            with closing(http.client.HTTPConnection("127.0.0.1", qm, timeout=3)) as upload:
                upload.request("PUT", path, b"ID3", {**change_a, "Content-Length": str(size)})
                until = time.monotonic() + 2
                while time.monotonic() < until:
                    if any(name.endswith(".part") for _, _, files in os.walk(a.lib.root) for name in files):
                        break
                    time.sleep(0.01)
                else:
                    check(f"{path} börjar ta emot kroppen", False)
                with closing(http.client.HTTPConnection("127.0.0.1", qm, timeout=2)) as other:
                    try:
                        s = call(qm, "POST", "/api/admin/quiz/new", {"title": "B:s quiz"}, change_b, conn=other)[0]
                    except TimeoutError:
                        s = None
                check(f"{path} blockerar inte skapande i B i två sekunder", s == 200)
                if s == 200:
                    with closing(http.client.HTTPConnection("127.0.0.1", qm, timeout=2)) as other:
                        try:
                            s = call(qm, "PUT", media, b"x" * 1024, change_a, conn=other)[0]
                        except TimeoutError:
                            s = None
                    check("pågående uppladdning räknas mot bibliotekets kvot", s == 413)
                    hub.total_bytes = hub.total_usage() + size + 512
                    check("pågående uppladdning räknas mot serverns tak",
                          call(qm, "PUT", media, b"x" * 1024, change_b)[0] == 507)
                    hub.total_bytes = 100 * 1024**3
                upload.sock.shutdown(socket.SHUT_WR)
                response = upload.getresponse()
                response.read()
                check("avbrott städar filen och frigör reservationen",
                      response.status == 400 and hub.usage(a) == before and not any(
                          name.endswith(".part") for _, _, files in os.walk(a.lib.root) for name in files))
            hub.quota_bytes = before + 1024
            check("utrymmet kan användas direkt efter avbrottet",
                  call(qm, "PUT", media, b"x" * 1024, change_a)[0] == 200)

        with patch("hosted.UPLOAD_BODY_TIMEOUT", 0.2, create=True):
            hub.quota_bytes = 2 * 1024**3
            with closing(http.client.HTTPConnection("127.0.0.1", qm, timeout=1)) as upload:
                upload.request("PUT", media, b"ID3", {**change_a, "Content-Length": str(size)})
                try:
                    response = upload.getresponse()
                    response.read()
                    s = response.status
                except TimeoutError:
                    s = None
            check("kroppens tidsgräns gäller även när lästimeouten är längre", s == 400)

        with patch("hosted.os.replace", side_effect=OSError("Provfel vid publicering")):
            s, _, _ = call(qm, "PUT", media, b"ID3", change_a)
        check("misslyckad publicering städar .part-filen och frigör reservationen",
              s == 400 and not os.listdir(a.lib.tmp_dir) and not hub._reserved)


def quiz_quota_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a = hub.app_for_email(A)
    qid = a.lib.create("Original")
    media = os.path.join(a.lib.media_dir(qid), "stor.mp3")
    with open(media, "wb") as f:
        f.write(b"x" * 4096)
    copy_size = os.path.getsize(media) + os.path.getsize(os.path.join(a.lib.path(qid), "quiz.json"))
    changes = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    paths = {"duplicate": {"id": qid}, "new": {"title": "Ett nytt quiz"},
             "save": {"id": qid, "quiz": {"title": "Ändrat"}}}
    with ports(hub) as (_, qm):
        for action, body in paths.items():
            n = copy_size if action == "duplicate" else len(json.dumps(body).encode())
            ids, original = set(a.lib.list_ids()), a.lib.load(qid)
            hub.quota_bytes, hub.total_bytes = hub.usage(a) + n - 1, 100 * 1024**3
            s, data, _ = call(qm, "POST", f"/api/admin/quiz/{action}", body, changes)
            check(f"quiz/{action} nekas med 413 när biblioteket är fullt",
                  s == 413 and data["error"].startswith("Biblioteket är fullt"))
            hub.quota_bytes, hub.total_bytes = 2 * 1024**3, hub.total_usage() + n - 1
            s, data, _ = call(qm, "POST", f"/api/admin/quiz/{action}", body, changes)
            check(f"quiz/{action} nekas med 507 när servern är full",
                  s == 507 and data["error"] == hosted.SERVER_STORAGE_FULL)
            check(f"nekad quiz/{action} ändrar inget", set(a.lib.list_ids()) == ids and a.lib.load(qid) == original)


def bank_tests(root):
    folder = Path(root) / "bank"
    folder.mkdir(parents=True)
    question = {"q": "Hur många tangenter har ett piano?", "options": ["88", "76", "92", "64"],
                "fact": "Ett vanligt piano har 52 vita tangenter."}
    quiz = {"title": "Från flygel till piano", "description": "En runda om pianot.", "level": "Lätt",
            "rounds": [{"title": "Pianot", "type": "trivia", "instruction": "Svara på frågan",
                        "questions": [question]}]}
    write_json(str(folder / "a.json"), {**quiz, "title": "Svenska toner"})
    write_json(str(folder / "b.json"), quiz)
    write_json(str(folder / "fel id.json"), quiz)
    write_json(str(folder / "fel-form.json"), {**quiz, "rounds": [{**quiz["rounds"][0], "questions": [42]}]})
    (folder / "trasig.json").write_text("{", encoding="utf-8")
    (folder / "katalog.json").mkdir()

    with patch.object(sys, "_MEIPASS", root, create=True):
        check("quizbanken ligger bredvid static i den paketerade appen",
              library.bank_dir() == os.path.join(root, "quizbank"))
    check("en saknad quizbank ger en tom lista", library.bank_list(folder / "saknas") == [])
    check("quizbanken sorterar på titel och hoppar över trasiga filer",
          library.bank_list(folder) == [
              {"id": qid, "title": title, "description": quiz["description"], "level": quiz["level"],
               "rounds": 1, "questions": 1} for qid, title in (("b", quiz["title"]), ("a", "Svenska toner"))])
    check("bank_quiz rensar bort bankens metadata",
          library.bank_quiz(folder, "b") == library.clean_quiz(quiz))
    check("bank_quiz ger None för saknade och ogiltiga quiz",
          all(library.bank_quiz(folder, qid) is None for qid in ("saknas", "fel id", "fel-form", "trasig", "../b")))

    list_path, add_path = "/api/admin/bank", "/api/admin/bank/add"
    body = {"id": "b"}

    def additions(port, lib, headers, label):
        ids = set(lib.list_ids())
        status, data, response = call(port, "GET", list_path, headers=headers)
        check(f"{label} listar quizbanken utan frågor eller cache", status == 200 and
              [q["id"] for q in data["quizzes"]] == ["b", "a"] and response.get("Cache-Control") == "no-store")
        status, _, _ = call(port, "POST", add_path, body, headers)
        check(f"{label} kräver CSRF-huvudet för bank/add", status == 403 and set(lib.list_ids()) == ids)
        changes = {**headers, "X-Musikquiz": "1"}
        status, data, _ = call(port, "POST", add_path, {"id": "saknas"}, changes)
        check(f"{label} ger 404 för okänt bankquiz", status == 404 and data == {"error": "Quizet finns inte."})
        status, data, _ = call(port, "POST", add_path, body, changes)
        qid = data.get("id")
        saved = lib.load(qid) if qid in lib.list_ids() else {}
        check(f"{label} lägger till bankquizet med titel, frågor och standardregler",
              status == 200 and qid not in ids and saved.get("title") == quiz["title"] and
              saved.get("rounds") == quiz["rounds"] and saved.get("rules") == library.new_quiz(quiz["title"])["rules"])
        return qid

    with patch.object(library, "bank_dir", return_value=folder):
        app = App(lib=Library(os.path.join(root, "local")))
        admin = app.start((0,))
        try:
            additions(admin, app.lib, {}, "Skrivbordsappen")
        finally:
            app.shutdown()

        hub = Hub(os.path.join(root, "web"), QUIZ_URL, PLAY_URL)
        app = hub.app_for_email(A)
        auth = {"X-Forwarded-Email": A}
        changes = {**auth, "X-Musikquiz": "1"}
        with ports(hub) as (play, qm):
            check("quizbanken kräver inloggning i webbläget", call(qm, "GET", list_path)[0] == 401)
            check("spelporten saknar quizbankens vägar",
                  call(play, "GET", list_path, headers=auth)[0] == 404 and
                  call(play, "POST", add_path, body, changes)[0] == 404)
            before = hub.usage(app)
            qid = additions(qm, app.lib, auth, "Webbläget")
            size = os.path.getsize(os.path.join(app.lib.path(qid), "quiz.json")) if qid else 0
            check("bank/add uppdaterar bibliotekets lagringsanvändning", size > 0 and hub.usage(app) == before + size)
            status, _, _ = call(qm, "POST", "/api/admin/start", {"id": qid}, changes)
            check("ett bankquiz går att starta och rummet saknar quizbankens vägar",
                  status == 200 and app.code and
                  call(play, "GET", f"/r/{app.code}{list_path}", headers=auth)[0] == 404 and
                  call(play, "POST", f"/r/{app.code}{add_path}", body, changes)[0] == 404)
            ids = set(app.lib.list_ids())
            hub.quota_bytes = hub.usage(app) + size - 1
            status, data, _ = call(qm, "POST", add_path, body, changes)
            check("bank/add räknar quizets storlek mot bibliotekets kvot",
                  status == 413 and data["error"].startswith("Biblioteket är fullt"))
            hub.quota_bytes += 1
            hub.total_bytes = hub.total_usage() + size - 1
            status, data, _ = call(qm, "POST", add_path, body, changes)
            check("bank/add räknar quizets storlek mot serverns kvot",
                  status == 507 and data["error"] == hosted.SERVER_STORAGE_FULL)
            check("nekade tillägg lämnar biblioteket oförändrat", set(app.lib.list_ids()) == ids)
            hub.total_bytes += 1
            status, data, _ = call(qm, "POST", add_path, body, changes)
            check("bank/add skapar en ny kopia när quizet precis ryms",
                  status == 200 and data.get("id") not in ids and data.get("id") in app.lib.list_ids())


def bank_file_errors(path, media_dir):
    errors = [] if path.suffix == ".json" and library.valid_id(path.stem) else ["ogiltigt filnamn"]
    try:
        quiz = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as e:
        return errors + [f"kan inte läsa JSON: {e}"]

    def fields(obj, required, where):
        if not isinstance(obj, dict):
            errors.append(f"{where} ska vara ett objekt")
            return False
        missing, extra = required - obj.keys(), obj.keys() - required
        if missing:
            errors.append(f"{where} saknar fält: {', '.join(sorted(missing))}")
        if extra:
            errors.append(f"{where} har okända fält: {', '.join(sorted(extra))}")
        return True

    def filled(value):
        return isinstance(value, str) and bool(value.strip())

    if not fields(quiz, {"title", "description", "level", "rounds"}, "quiz"):
        return errors
    for key in ("title", "description"):
        if not filled(quiz.get(key)):
            errors.append(f"{key} ska vara text och får inte vara tomt")
    if quiz.get("level") not in ("Lätt", "Medel", "Svår"):
        errors.append("level ska vara Lätt, Medel eller Svår")
    rounds = quiz.get("rounds")
    if not isinstance(rounds, list) or len(rounds) != 4:
        errors.append("quizet ska ha fyra rundor")
    for ri, rnd in enumerate(rounds if isinstance(rounds, list) else [], 1):
        where = f"runda {ri}"
        if not fields(rnd, {"title", "type", "instruction", "questions"}, where):
            continue
        if not filled(rnd.get("title")) or not filled(rnd.get("instruction")):
            errors.append(f"{where} ska ha namn och instruktion som text")
        if rnd.get("type") != "trivia":
            errors.append(f"{where} ska ha typen trivia")
        questions = rnd.get("questions")
        if not isinstance(questions, list) or len(questions) != 6:
            errors.append(f"{where} ska ha sex frågor")
        for qi, q in enumerate(questions if isinstance(questions, list) else [], 1):
            label = f"{where}, fråga {qi}"
            if not fields(q, {"q", "options", "fact"}, label):
                continue
            if not filled(q.get("q")) or len(q["q"]) > 200:
                errors.append(f"{label} ska ha frågetext på 1–200 tecken")
            if not isinstance(q.get("fact"), str) or len(q["fact"]) > 250:
                errors.append(f"{label} ska ha fakta som text med högst 250 tecken")
            options = q.get("options")
            if (not isinstance(options, list) or len(options) != 4
                    or not all(filled(o) and len(o) <= 60 for o in options)
                    or len({o.strip().lower() for o in options}) != 4):
                errors.append(f"{label} ska ha fyra olika, ifyllda alternativ på högst 60 tecken")
    if not errors:
        errors.extend(library.check(library.clean_quiz(quiz), media_dir))
    return errors


def bank_file_tests(media_dir):
    folder = Path(ROOT) / "src" / "quizbank"
    files = sorted(path for path in folder.iterdir() if path.is_file()) if folder.is_dir() else []
    os.mkdir(media_dir)
    if not files:
        check("quizbanken har inga JSON-filer att kontrollera", True)
    for path in files:
        errors = bank_file_errors(path, media_dir)
        check(f"quizbank/{path.name}" + (f": {'; '.join(errors)}" if errors else ""), not errors)


def restore_review_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    fixtures = ((A, [], "BCDF"), (B, {"step": None}, "GHJK"), (C, {"step": 3, "teams": []}, "LMNP"),
                ("d@helsingborg.se", {"step": 3, "phones": True}, "QRST"))
    for email, state, code in fixtures:
        app = hub.app_for_email(email)
        write_json(os.path.join(app.lib.state_dir, "room.json"),
                   {"quiz": "exempelquiz", "code": code, "started": time.time()})
        write_json(app.lib.state_file("exempelquiz"), state)
    broken = Hub(root, QUIZ_URL, PLAY_URL)
    try:
        restored = broken.restore_active()
    except Exception:
        restored = None
    check("trasiga spellägen hindrar inte att andra bibliotek återställs", restored == len(fixtures))
    for _, state, code in fixtures:
        app = broken.app_for_code(code)
        valid = code == "QRST"
        check(f"{code}: sparat läge {'återupptas' if valid else 'börjar från start'}", app is not None and
              app.game.step == (state["step"] if valid else 0) and app.game.phones is valid and app.game.teams == {})

    restarted = Hub(root, QUIZ_URL, PLAY_URL)
    assign_code = restarted.assign_code

    def fail_after_assign(app, code):
        assigned = assign_code(app, code)
        if code == "BCDF":
            raise RuntimeError("Provfel under återställning")
        return assigned

    with patch.object(restarted, "assign_code", side_effect=fail_after_assign):
        try:
            restored = restarted.restore_active()
        except Exception:
            restored = None
    check("oväntat återställningsfel stänger bara det berörda rummet",
          restored == 3 and restarted.app_for_code("BCDF") is None and
          restarted.app_for_email(A).game.quiz is None and restarted.app_for_code("QRST") is not None)

    for email, missing in ((A, "last_used"), (B, "created")):
        app = hub.app_for_email(email)
        meta = {k: v for k, v in app._workspace.items() if k != missing}
        write_json(os.path.join(app.lib.root, "ws.json"), meta)
    with ports(Hub(root, QUIZ_URL, PLAY_URL)) as (_, qm):
        for email, missing in ((A, "last_used"), (B, "created")):
            try:
                s, _, _ = call(qm, "GET", "/api/admin/info", headers={"X-Forwarded-Email": email})
            except http.client.RemoteDisconnected:
                s = None
            check(f"ws.json utan {missing} ger ett svar", s == 200)


def code_limit_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    with patch("hosted.time.monotonic", return_value=0) as now:
        check("IPv6-adresser inom samma /64 delar hink",
              hub.allow("2001:db8:0:1::1", "okänd kod", 1, 60) and
              not hub.allow("2001:0db8:0:1::2", "okänd kod", 1, 60) and
              hub.allow("2001:db8:0:2::1", "okänd kod", 1, 60))
        now.return_value = 60
        check("hinken öppnas igen efter en minut", hub.allow("2001:db8:0:1::2", "okänd kod", 1, 60))

    hub = Hub(root, QUIZ_URL, PLAY_URL)
    with ports(hub) as (play, qm):
        change = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
        call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, change)
        app = hub.app_for_email(A)
        with closing(http.client.HTTPConnection("127.0.0.1", play, timeout=2)) as conn:
            def unknown(ip):
                return call(play, "GET", "/r/AAAA", conn=conn, headers={"CF-Connecting-IP": ip})[0]

            check("de första 600 okända koderna ryms i den globala hinken",
                  all(unknown(f"2001:db8:1:{i:x}::1") == 404 for i in range(600)))
            check("globalt tak ger 429 även för en ny adress", unknown("2001:db8:2::1") == 429)
            check("globalt tak påverkar inte kända koder", call(play, "GET", f"/r/{app.code}")[0] == 200)


def qm_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a_headers = {"X-Forwarded-Email": A}
    b_headers = {"X-Forwarded-Email": B}
    change = {**a_headers, "X-Musikquiz": "1"}
    info_path = "/api/admin/info"
    with ports(hub) as (play, qm):
        s, d, _ = call(qm, "GET", "/api/health")
        check("hälsokoll utan identitet", s == 200 and d == {"ok": True, "app": "musikquiz", "hosted": True}
              and not os.listdir(os.path.join(root, "ws")))
        s, d, h = call(qm, "GET", info_path)
        check("utan identitet nekas", s == 401 and d == {"error": "Du är inte inloggad. Ladda om sidan."}
              and h.get("Cache-Control") == "no-store")
        check("fel domän nekas", call(qm, "GET", info_path, headers={"X-Forwarded-Email": "anna@example.com"})[0] == 401)
        with closing(http.client.HTTPConnection("127.0.0.1", qm, timeout=10)) as c:
            s, d, _ = call(qm, "GET", info_path, headers=a_headers, conn=c)
            check("info ger hosted och adress", s == 200 and d["hosted"] is True and d["email"] == A and
                  d["folder"] == "" and d["usage"] == hub.usage(hub.app_for_email(A)) and d["quota"] == hub.quota_bytes)
            check("identitet följer inte med till nästa anrop", call(qm, "GET", info_path, conn=c)[0] == 401)
        s, _, _ = call(qm, "GET", info_path, headers={"X-Auth-Request-Email": B})
        check("X-Auth-Request-Email ensamt ger 401", s == 401)
        check("X-Forwarded-Email har företräde",
              call(qm, "GET", info_path, headers={**a_headers, "X-Auth-Request-Email": B})[1]["email"] == A)
        check("ändrande anrop utan X-Musikquiz ger 403",
              call(qm, "POST", "/api/admin/quiz/new", {"title": "Bara i A"}, a_headers)[0] == 403 and
              call(qm, "PUT", "/api/admin/media", b"test", a_headers)[0] == 403)
        check("lokala vägar finns inte", all(call(qm, "POST", "/api/admin/" + route, headers=a_headers)[0] == 404
              for route in ("quit", "lan", "tunnel/restart", "open-folder")))
        check("andra vägar ger 404", all(call(qm, "GET", path, headers=a_headers)[0] == 404
              for path in ("/play", "/api/state", "/api/join", "/saknas")))
        check("spelporten har inget quizmaster-API", call(play, "GET", info_path, headers=a_headers)[0] == 404)

        s, d, _ = call(qm, "POST", "/api/admin/quiz/new", {"title": "Bara i A"}, change)
        check("A skapar sitt quiz", s == 200 and d.get("id"))
        qid = d["id"]
        check("B kan inte läsa A:s quiz",
              call(qm, "GET", f"/api/admin/quiz?id={qid}", headers=a_headers)[0] == 200 and
              call(qm, "GET", f"/api/admin/quiz?id={qid}", headers=b_headers)[0] == 404)
        png = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c"
                            "6360000002000001e221bc330000000049454e44ae426082")
        s, d, _ = call(qm, "PUT", f"/api/admin/media?id={qid}&name=prick.png", png,
                       {**change, "Content-Type": "image/png"})
        media = f"/qmedia/{qid}/prick.png"
        check("uppladdning hamnar hos rätt ägare", s == 200 and d["name"] == "prick.png" and
              os.path.isfile(os.path.join(hub.app_for_email(A).lib.media_dir(qid), d["name"])) and
              call(qm, "GET", media, headers=b_headers)[0] == 404)
        s, raw, h = call(qm, "GET", media, headers=a_headers)
        check("media är privat", s == 200 and raw == png and "private" in h.get("Cache-Control", ""))
        s, raw, h = call(qm, "HEAD", media, headers={**a_headers, "Range": "bytes=0-9"})
        check("HEAD har samma identitetskontroll och privata cache", s == 206 and raw == b"" and
              h.get("Content-Length") == "10" and "private" in h.get("Cache-Control", "") and
              call(qm, "HEAD", media)[0] == 401)
        started = call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, change)[0] == 200
        active_media = "/media/blinka-lilla-stjarna.wav"
        s, raw, h = call(qm, "GET", active_media, headers={**a_headers, "Range": "bytes=0-9"})
        check("det aktiva quizets media är också privat", started and s == 206 and len(raw) == 10 and
              "private" in h.get("Cache-Control", "") and call(qm, "GET", active_media, headers=b_headers)[0] == 404)

        s, raw, h = call(qm, "GET", "/", headers=a_headers)
        check("säkerhetshuvuden finns", s == 200 and b"<html" in raw.lower() and
              h.get("Referrer-Policy") == "no-referrer" and h.get("X-Content-Type-Options") == "nosniff" and
              h.get("X-Robots-Tag") == "noindex" and h.get("Content-Security-Policy", "").startswith("default-src 'self';"))

        logs = io.StringIO()
        with redirect_stderr(logs):
            call(qm, "GET", info_path, headers=a_headers)
            call(qm, "GET", "/dela/delningskod?prov=1", headers=a_headers)
        check("adressen loggas inte", "anna.a" not in logs.getvalue() and
              hub.workspace_id(hub.app_for_email(A))[:8] in logs.getvalue())
        check("delningslänken maskeras i loggen",
              "/dela/…" in logs.getvalue() and "delningskod" not in logs.getvalue())

        app = hub.app_for_email(A)
        meta_path = os.path.join(app.lib.root, "ws.json")

        def metadata():
            with open(meta_path, encoding="utf-8") as f:
                return json.load(f)

        before = metadata()
        with patch("hosted.time.time", return_value=before["last_used"] + 3599):
            call(qm, "GET", "/static/style.css", headers=a_headers)
        check("last_used skrivs högst en gång per timme", metadata() == before)
        with patch("hosted.time.time", return_value=before["last_used"] + 3600):
            call(qm, "HEAD", "/static/style.css", headers=a_headers)
        check("last_used uppdateras efter en timme", metadata() == {**before, "last_used": before["last_used"] + 3600})


def full_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL, max_workspaces=1)
    message = "Det finns inte plats för fler bibliotek just nu. Hör av dig till Andreas."
    with ports(hub) as (_, qm):
        call(qm, "GET", "/api/admin/info", headers={"X-Forwarded-Email": A})
        s, d, _ = call(qm, "GET", "/api/admin/info", headers={"X-Forwarded-Email": B})
        check("fullt ger 409", s == 409 and d == {"error": message})
        s, raw, h = call(qm, "GET", "/", headers={"X-Forwarded-Email": B})
        check("fullt ger en enkel sida", s == 409 and h.get("Content-Type", "").startswith("text/html") and
              message.encode() in raw)


def play_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a_headers = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    b_headers = {"X-Forwarded-Email": B, "X-Musikquiz": "1"}
    missing = {"error": "Quizet hittades inte. Kontrollera koden."}
    with ports(hub) as (play, qm):
        s, d, _ = call(play, "GET", "/api/health")
        check("spelportens hälsokoll", s == 200 and d == {"ok": True})
        s, raw, _ = call(play, "GET", "/robots.txt")
        check("spelportens robots.txt", s == 200 and raw.splitlines() == [b"User-agent: *", b"Disallow: /"])
        s, raw, h = call(play, "GET", "/")
        check("startsidan har kodfält", s == 200 and b"<input" in raw and b"/r/" in raw)
        check("spelporten har samma säkerhetshuvuden", s == 200 and all(
              h.get(name) == value for name, value in {
                  "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                  "X-Robots-Tag": "noindex", "Content-Security-Policy": hosted.CSP,
              }.items()))
        s, _, h = call(play, "GET", "/static/style.css")
        check("spelporten ger bara publik statisk kod", s == 200 and h.get("Cache-Control") == "no-store" and
              call(play, "GET", "/static/host.html")[0] == 404 and
              call(play, "GET", "/static/play.html")[0] == 404)

        conn = call(qm, "GET", "/api/admin/info", headers=a_headers)[1]["conn"]
        check("utan aktivt rum är anslutningslänken tom", conn.get("hosted") is True and
              conn.get("code") is None and conn["joinUrl"] == "")
        started = call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, a_headers)[0]
        conn = call(qm, "GET", "/api/admin/info", headers=a_headers)[1]["conn"]
        code = conn.get("code") or ""
        check("start ger kod", started == 200 and len(code) == 4 and
              all(c in getattr(hosted, "CODE_ALPHABET", "") for c in code))
        check("joinUrl pekar på spelsidan", conn == {
              "tunnel": {"status": "ready", "url": PLAY_URL, "error": ""}, "lan": False,
              "lanUrl": "", "joinUrl": PLAY_URL + "/r/" + code, "hosted": True, "code": code,
        })
        a = hub.app_for_email(A)
        room_a = os.path.join(a.lib.state_dir, "room.json")
        room = {}
        if os.path.isfile(room_a):
            with open(room_a, encoding="utf-8") as f:
                room = json.load(f)
        check("start sparar kod, quiz och starttid", set(room) == {"code", "quiz", "started"} and
              room["code"] == code and room["quiz"] == "exempelquiz" and isinstance(room["started"], (int, float)))
        room_url = "/r/" + (code or "BCDF")
        s, raw, h = call(play, "GET", room_url)
        check("mobilsidan visas på rumslänken", s == 200 and b"<html" in raw and h.get("Cache-Control") == "no-store")
        s, d, _ = call(play, "POST", room_url.lower() + "/api/join", {"name": "Lag Alfa"})
        token = d.get("token", "")
        check("lag går med via koden", s == 200 and bool(token))
        s, d, _ = call(play, "GET", room_url.lower() + "/api/state?token=" + token)
        check("koden tål gemener", s == 200 and (d.get("team") or {}).get("name") == "Lag Alfa")

        unknown = "/r/ZZZZ/api/state" if code != "ZZZZ" else "/r/WWWW/api/state"
        ip = {"CF-Connecting-IP": "192.0.2.1"}
        s, d, _ = call(play, "GET", unknown, headers=ip)
        check("okänd kod ger 404", s == 404 and d == missing)
        statuses = [call(play, "GET", unknown, headers=ip)[0] for _ in range(60)]
        check("den 61:a okända koden ger 429", statuses == [404] * 59 + [429])
        check("spärren gäller bara okända koder från samma IP",
              call(play, "GET", unknown, headers={"CF-Connecting-IP": "192.0.2.2"})[0] == 404 and
              call(play, "GET", room_url + "/api/state", headers=ip)[0] == 200)
        statuses = [call(play, "GET", unknown)[0] for _ in range(61)]
        check("utan Cloudflare-huvud räknas anslutningens IP", statuses == [404] * 60 + [429])

        call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, b_headers)
        b_code = call(qm, "GET", "/api/admin/info", headers=b_headers)[1]["conn"].get("code") or ""
        check("två quiz får olika kod", bool(code and b_code) and code != b_code)
        b_url = "/r/" + (b_code or "GHJK")
        s, _, _ = call(play, "POST", b_url + "/api/join", {"name": "Lag Beta"})
        a_view = call(qm, "GET", "/api/host/state", headers=a_headers)[1]
        b_view = call(qm, "GET", "/api/host/state", headers=b_headers)[1]
        other_status, other_view, _ = call(play, "GET", b_url + "/api/state?token=" + token)
        check("två quiz samtidigt blandas inte", s == 200 and
              [t["name"] for t in a_view["teams"]] == ["Lag Alfa"] and
              [t["name"] for t in b_view["teams"]] == ["Lag Beta"] and
              other_status == 200 and not other_view.get("team"))
        check("quizmasterporten har inga spelvägar för andras quiz",
              call(qm, "POST", b_url + "/api/join", {"name": "Lag Gamma"}, a_headers)[0] == 404)
        for method, path in (
            ("GET", "/api/admin/info"), ("GET", room_url + "/api/admin/info"),
            ("GET", room_url + "/api/host/state"), ("GET", "/media/blinka-lilla-stjarna.wav"),
            ("GET", room_url + "/media/blinka-lilla-stjarna.wav"), ("GET", room_url + "/edit"),
            ("GET", room_url + "/host"), ("POST", room_url + "/api/host/action"),
            ("POST", room_url + "/api/admin/stop"), ("PUT", room_url + "/api/admin/media"),
            ("GET", "/api/state"), ("GET", room_url + "/api/health"),
        ):
            check(f"spelporten nekar {method} {path}", call(play, method, path, headers=a_headers)[0] == 404)

        call(qm, "POST", "/api/host/action", {"action": "goto", "step": 5}, a_headers)
        question = call(qm, "GET", "/api/host/state", headers=a_headers)[1]["question"]
        answer = question["correctOption"]
        s, _, _ = call(play, "POST", room_url + "/api/answer", {"token": token, "r": 0, "q": 0, "text": answer})
        check("lag kan svara via koden", s == 200)
        call(qm, "POST", "/api/host/action", {"action": "goto", "step": 11}, a_headers)
        before = call(play, "GET", room_url + "/api/state?token=" + token)[1]
        s, _, _ = call(qm, "POST", "/api/admin/stop", headers=b_headers)
        check("stopp frigör koden och tar bort rumsfilen", s == 200 and
              call(play, "GET", b_url + "/api/state", headers={"CF-Connecting-IP": "192.0.2.3"})[0] == 404 and
              not os.path.exists(os.path.join(hub.app_for_email(B).lib.state_dir, "room.json")))

    restarted = Hub(root, QUIZ_URL, PLAY_URL)
    restore = getattr(restarted, "restore_active", lambda: None)
    check("omstart återställer bara det aktiva rummet", restore() == 1)
    with ports(restarted) as (play, qm):
        s, d, _ = call(play, "GET", f"{room_url}/api/state?token={token}&v={before.get('v', 0)}")
        check("omstart behåller kod och lag", s == 200 and (d.get("team") or {}).get("name") == "Lag Alfa")
        check("omstart behåller spelsteget och svaret", before.get("kind") == "answer" and
              d.get("kind") == before["kind"] and d["questions"] == before["questions"] and
              d["questions"][0]["answer"] == answer and d["questions"][0].get("correct") is True)
        call(qm, "POST", "/api/host/action", {"action": "goto", "step": 14}, a_headers)
        s, d, _ = call(play, "GET", room_url + "/api/state?token=" + token)
        check("återställt lag får sin poäng i ställningen", s == 200 and (d.get("me") or {}).get("total") == 1)
        if room:
            with open(room_a, "w", encoding="utf-8") as f:
                json.dump({**room, "started": room["started"] - 13 * 3600}, f)
        check("gammalt rum återställs inte", getattr(Hub(root, QUIZ_URL, PLAY_URL),
              "restore_active", lambda: None)() == 0)
        code_ip = {"CF-Connecting-IP": "192.0.2.4"}
        s, _, _ = call(qm, "POST", "/api/admin/quiz/delete", {"id": "exempelquiz"}, a_headers)
        check("radering av aktivt quiz frigör koden och tar bort rumsfilen", s == 200 and
              call(play, "GET", room_url + "/api/state", headers=code_ip)[0] == 404 and not os.path.exists(room_a))


def phone_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a_headers = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    b_headers = {"X-Forwarded-Email": B, "X-Musikquiz": "1"}
    with ports(hub) as (play, qm):
        def action(name, **args):
            return call(qm, "POST", "/api/host/action", {"action": name, **args}, a_headers)

        for headers in (a_headers, b_headers):
            call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, headers)
        room = "/r/" + hub.app_for_email(A).code
        other_room = "/r/" + hub.app_for_email(B).code
        token = call(play, "POST", room + "/api/join", {"name": "Lag Alfa"})[1]["token"]
        other_token = call(play, "POST", other_room + "/api/join", {"name": "Lag Beta"})[1]["token"]
        state_url = f"{room}/api/state?token={token}"
        clip = f"{room}/api/m/1-0-clip?token={token}"
        video = f"{room}/api/m/1-0-video?token={token}"

        action("goto", step=16)
        check("mobilvisning är av från början", call(play, "GET", clip)[0] == 404 and
              "phones" not in call(play, "GET", state_url)[1])
        status, host, _ = action("phones", on=True)
        player = call(play, "GET", state_url)[1]
        check("quizmastern slår på mobilvisning", status == 200 and host.get("phones") is True and
              call(qm, "GET", "/api/host/state", headers=a_headers)[1].get("phones") is True and
              player.get("phones") is True and player["questions"][0].get("media", {}).get("clip") == "audio")
        filename = "blinka-lilla-stjarna.wav"
        state_text = json.dumps(player)
        check("inget filnamn i spelläget", "blinka" not in state_text and filename not in state_text.lower())
        action("goto", step=15)
        check("låten lämnas inte ut innan frågan visas", call(play, "GET", clip)[0] == 404)
        action("goto", step=16)
        status, data, headers = call(play, "GET", clip, headers={"Range": "bytes=0-99"})
        check("låten lämnas ut när frågan visas", status == 206 and len(data) == 100 and
              "private" in headers.get("Cache-Control", ""))
        check("inget filnamn i svarshuvudena", status == 206 and
              filename not in headers.as_string().lower() and "Content-Disposition" not in headers)
        next_clip = f"{room}/api/m/1-1-clip?token={token}"
        check("nästa låt lämnas inte ut i förväg", call(play, "GET", next_clip)[0] == 404)
        check("utan token lämnas inget ut", call(play, "GET", clip.split("?")[0])[0] == 404)
        check("ett lag i ett annat quiz får inget",
              call(play, "GET", f"{room}/api/m/1-0-clip?token={other_token}")[0] == 404)
        check("facitvideon lämnas inte ut under frågan", call(play, "GET", video)[0] == 404)
        action("goto", step=17)
        check("både aktuell och tidigare låt går att spela",
              all(call(play, "GET", path, headers={"Range": "bytes=0-99"})[0] == 206
                  for path in (clip, next_clip)))
        action("goto", step=21)
        hidden = call(play, "GET", video)[0]
        before = call(play, "GET", state_url)[1]["questions"][0]
        action("reveal")
        after = call(play, "GET", state_url)[1]["questions"][0]
        check("facit lämnas ut först efter avslöjandet", hidden == 404 and call(play, "GET", video)[0] == 200 and
              "amedia" not in before and after.get("amedia") == {"video": "audio"})
        check("faktatexten kommer först efter avslöjandet", "fact" not in before and bool(after.get("fact")))
        check("okänd plats ger 404", all(call(play, "GET", f"{room}/api/m/{slot}?token={token}")[0] == 404
              for slot in ("1-0-hemlig", "9-9-clip", "1-0-a9")))
        logs = io.StringIO()
        with redirect_stderr(logs):
            call(play, "GET", clip)
        check("lagets token loggas inte på spelporten", token not in logs.getvalue())
        check("quizmasterporten har inte mobilens väg för andras quiz",
              call(qm, "GET", clip, headers=b_headers)[0] == 404 and
              call(qm, "GET", clip[7:], headers=b_headers)[0] == 404)

    restarted = Hub(root, QUIZ_URL, PLAY_URL)
    restored = restarted.restore_active()
    with ports(restarted) as (play, qm):
        check("läget överlever omstart", restored == 2 and
              call(qm, "GET", "/api/host/state", headers=a_headers)[1].get("phones") is True and
              call(play, "GET", state_url)[1].get("phones") is True and
              call(play, "GET", video, headers={"Range": "bytes=0-99"})[0] == 206)


def local_phone_tests(root):
    app = App(lib=Library(root=root))
    options = ["Rätt", "Fel"]
    qid = app.lib.create("Mobilvisning", quiz={"rounds": [
        {"type": "image", "title": "Bilder", "questions": [
            {"questionImage": "fraga.png", "image": "facit.png", "options": options},
            {"image": "facit.png", "options": options},
        ]},
        {"type": "trivia", "title": "Frågor", "questions": [
            {"q": "Vad?", "images": ["facit.png"] * 7, "options": options},
        ]},
        {"type": "video", "title": "Låtar", "questions": [
            {"video": "lat.mp4", "answerImage": "omslag.png", "song": "Låttitel",
             "trim": [5, 10], "options": options},
        ]},
    ]})
    for name in ("fraga.png", "facit.png", "lat.mp4", "omslag.png"):
        with open(os.path.join(app.lib.media_dir(qid), name), "wb") as f:
            f.write(name.encode())
    admin = app.start((0,))
    play = app.public_port
    change = {"X-Musikquiz": "1"}
    try:
        def host(action, **args):
            return call(admin, "POST", "/api/host/action", {"action": action, **args}, change)[1]

        call(admin, "POST", "/api/admin/start", {"id": qid}, change)
        token = call(play, "POST", "/api/join", {"name": "Testlag"})[1]["token"]
        host("phones", on=True)
        steps = app.game.quiz.steps

        def goto(kind, r, q):
            host("goto", step=steps.index({"kind": kind, "r": r, "q": q}))
            return call(play, "GET", f"/api/state?token={token}")[1]["questions"][q]

        def media(slot):
            status, data, _ = call(play, "GET", f"/api/m/{slot}?token={token}")
            return status, data

        item = goto("question", 0, 0)
        logs = io.StringIO()
        with redirect_stderr(logs):
            picture = media("0-0-q")
            hidden = media("0-0-a0")[0]
        check("lagets token loggas inte på lokala spelporten", token not in logs.getvalue())
        check("lokal mobilvisning ger frågebilden före facitbilden",
              item.get("media") == {"q": True} and picture == (200, b"fraga.png") and hidden == 404)
        goto("question", 0, 1)
        check("bildfråga utan separat frågebild använder samma bild", media("0-1-q") == (200, b"facit.png"))
        item = goto("answer", 0, 0)
        check("bildrundans facit ger en bild", item.get("amedia") == {"images": 1} and
              media("0-0-a0") == (200, b"facit.png") and media("0-0-a1")[0] == 404)
        item = goto("answer", 1, 0)
        check("frågerundans facit ger upp till sex bilder", item.get("amedia") == {"images": 6} and
              media("1-0-a5") == (200, b"facit.png") and media("1-0-a6")[0] == 404)
        item = goto("question", 2, 0)
        check("låten har klipptider medan omslag och låttitel väntar",
              item.get("media") == {"clip": "video", "trim": [5, 10]} and
              "song" not in item and media("2-0-cover")[0] == 404)
        goto("answer", 2, 0)
        host("reveal")
        item = call(play, "GET", f"/api/state?token={token}")[1]["questions"][0]
        check("låtrundans facit ger omslag, video och låttitel",
              item.get("amedia") == {"cover": True, "video": "video"} and item.get("song") == "Låttitel" and
              media("2-0-cover") == (200, b"omslag.png") and media("2-0-video") == (200, b"lat.mp4"))
        off = host("phones", on=False)
        check("mobilvisningen kan stängas av mitt i quizet", off.get("phones") is False and
              "phones" not in call(play, "GET", f"/api/state?token={token}")[1] and media("2-0-clip")[0] == 404)
        host("phones", on=True)
        check("börja om behåller valet av mobilvisning", host("reset").get("phones") is True)
        call(admin, "POST", "/api/admin/start", {"id": "exempelquiz"}, change)
        check("ett nytt quiz startar i storskärmsläget",
              call(admin, "GET", "/api/host/state")[1].get("phones") is False)
    finally:
        app.shutdown()
        for server in app.servers:
            server.server_close()


def dev_tests(root):
    env = {"MUSIKQUIZ_DEV_EMAIL": A, "MUSIKQUIZ_QUIZ_URL": QUIZ_URL,
           "MUSIKQUIZ_PLAY_URL": PLAY_URL, "MUSIKQUIZ_DATA": root, "PORT_QM": "0", "PORT_PLAY": "0"}
    with patch.dict(os.environ, env):
        try:
            with patch("hosted.Server", side_effect=AssertionError("Servern får inte öppna en port")):
                main()
        except SystemExit as exc:
            check("dev-adress med https vägrar starta", "MUSIKQUIZ_DEV_EMAIL" in str(exc) and "http://" in str(exc))
        else:
            check("dev-adress med https vägrar starta", False)
        with ports(Hub(root, "http://quiz.example.test", PLAY_URL)) as (_, qm):
            s, d, _ = call(qm, "GET", "/api/admin/info")
            check("dev-adress med http används när huvudet saknas", s == 200 and d["email"] == A)
            check("dev-adress ersätter inte en felaktig identitet",
                  call(qm, "GET", "/api/admin/info", headers={"X-Forwarded-Email": "x@example.com"})[0] == 401)


def bind_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    with patch("hosted.Server") as server, patch("hosted.threading.Thread"):
        serve(hub, 0, 0)
        check("serve binder båda portarna till loopback som förval",
              [call.args[0] for call in server.call_args_list] == [("127.0.0.1", 0)] * 2)
        server.reset_mock()
        try:
            serve(hub, 8080, 8081, host="0.0.0.0")
        except TypeError:
            pass
        check("serve använder vald adress för båda portarna",
              [call.args[0] for call in server.call_args_list] == [("0.0.0.0", 8080), ("0.0.0.0", 8081)])

    env = {"MUSIKQUIZ_QUIZ_URL": QUIZ_URL, "MUSIKQUIZ_PLAY_URL": PLAY_URL, "MUSIKQUIZ_DATA": root,
           "PORT_PLAY": "8080", "PORT_QM": "8081"}
    with patch.dict(os.environ, env), patch("hosted.Hub", return_value=hub), patch("hosted.threading.Event"):
        os.environ.pop("MUSIKQUIZ_BIND", None)
        for expected in ("0.0.0.0", "127.0.0.1"):
            with patch.object(hub, "restore_active") as restore, patch("hosted.serve") as start_servers:
                start_servers.side_effect = lambda *args, **kwargs: check(
                    "main återställer rum innan portarna öppnas", restore.called) or ()
                main()
                args, kwargs = start_servers.call_args
                check(f"main skickar bindningsadressen {expected}",
                      args[:3] == (hub, 8080, 8081) and (args[3:] == (expected,) or kwargs.get("host") == expected))
            os.environ["MUSIKQUIZ_BIND"] = "127.0.0.1"


def interface_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    auth = {"X-Forwarded-Email": A}
    with ports(hub) as (play, qm):
        for path in ("/", "/edit?id=exempelquiz", "/host"):
            s, page, _ = call(qm, "GET", path, headers=auth)
            check(f"{path} har ett besked och en länk för ny inloggning", s == 200 and
                  "Du har loggats ut.".encode() in page and
                  b'href="/" target="_blank"' in page and b"Logga in igen" in page)

        s, page, _ = call(qm, "GET", "/", headers=auth)
        check("webbiblioteket har lagringsmätare, utloggning och export", s == 200 and
              b"<meter" in page and b'/oauth2/sign_out?rd=%2F' in page and b"Exportera quizfil" in page)
        s, page, _ = call(qm, "GET", "/hjalp", headers=auth)
        check("hjälpen beskriver webbversionens filgräns och papperskorg", s == 200 and
              all(word.encode() in page for word in ("stadskonto", "95 MB", "sju dagar")))
        s, page, _ = call(play, "GET", "/")
        check("spelsidans start har ett kodfält och leder bara till spelrum", s == 200 and
              page.count(b"<input ") == page.count(b"<button ") == 1 and
              b'location.assign("/r/"' in page and b"<a " not in page)


def preload_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    lib = hub.app_for_email(A).lib
    auth = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    qid = lib.create("Quiz med olika media")
    quiz = {"title": "Quiz med olika media", "soundcheck": "test.wav", "background": "bakgrund.gif",
            "outro": "slut.wav", "rounds": [
                {"type": "image", "title": "Bilder", "questions": [
                    {"questionImage": "fraga.png", "image": "facit.png", "options": ["A", "B"]},
                    {"image": "bild.png", "options": ["C", "D"]}]},
                {"type": "video", "title": "Låtar", "questions": [
                    {"video": "lat.mp3", "answerImage": "facit.png", "options": ["A", "B"]},
                    {"video": "lat.mp3", "answerImage": "omslag.png", "options": ["C", "D"]}]},
                {"type": "trivia", "title": "Text", "questions": [
                    {"q": "Fråga?", "images": ["bild.png", "bild-i-facit.png"], "options": ["A", "B"]}]}]}
    lib.save(qid, quiz)
    order = ["test.wav", "fraga.png", "bild.png", "facit.png", "bakgrund.gif", "lat.mp3", "omslag.png",
             "bild-i-facit.png", "slut.wav"]
    for size, name in enumerate(order + ["oanvand.png"], 1):
        with open(os.path.join(lib.media_dir(qid), name), "wb") as f:
            f.write(b"x" * size)

    with ports(hub) as (_, qm):
        call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, auth)
        s, host, _ = call(qm, "GET", "/api/host/state", headers=auth)
        names = [q["video"] for r in lib.load("exempelquiz")["rounds"] for q in r["questions"] if "video" in q]
        listed = host.get("media", [])
        check("värdläget listar media i ordning", s == 200 and
              [m["name"] for m in listed] == names and sorted(names) == lib.media_files("exempelquiz") and
              all(m["size"] > 0 for m in listed))

        call(qm, "POST", "/api/admin/start", {"id": qid}, auth)
        s, host, _ = call(qm, "GET", "/api/host/state", headers=auth)
        listed = host.get("media", [])
        check("ingen fil står två gånger", s == 200 and len(listed) == len(order) and
              len({m["name"] for m in listed}) == len(order))
        check("frågor kommer före facit och oanvända filer utelämnas", s == 200 and
              listed == [{"name": name, "size": size} for size, name in enumerate(order, 1)])
        with patch("library.media_list", side_effect=AssertionError("Listan ska återanvändas"), create=True):
            s, repeated, _ = call(qm, "GET", "/api/host/state", headers=auth)
        check("medialistan återanvänds i samma quiz", s == 200 and bool(listed) and repeated.get("media") == listed)


def mp3_clip_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    lib = hub.app_for_email(A).lib
    auth = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    qid = lib.create("Låt med taggar")
    name = "prov.mp3"
    title = b"Hemlig titel"

    def syncsafe(n):
        return bytes((n >> shift) & 127 for shift in (21, 14, 7, 0))

    text = b"\x03" + title
    id3_body = b"TIT2" + syncsafe(len(text)) + b"\x00\x00" + text + bytes(150)
    id3 = b"ID3\x04\x00\x10" + syncsafe(len(id3_body))
    id3_footer = b"3DI" + id3[3:]
    audio = bytes.fromhex("fffb9064") + bytes(range(128))
    id3v1 = b"TAG" + title.ljust(125, b"\x00")

    def ape_record(flags):
        return b"APETAGEX" + b"".join(n.to_bytes(4, "little") for n in (2000, len(item) + 32, 1, flags)) + bytes(8)

    item = len(title).to_bytes(4, "little") + bytes(4) + b"Title\x00" + title
    ape = ape_record(0xA0000000) + item + ape_record(0x80000000)
    mp3 = id3 + id3_body + id3_footer + audio + ape + id3v1
    lib.save(qid, {"title": "Låt med taggar", "rounds": [{"type": "video", "title": "Låtar", "questions": [
        {"options": ["Rätt artist", "Fel artist"], "video": name}]}]})

    with ports(hub) as (play, qm):
        s, uploaded, _ = call(qm, "PUT", f"/api/admin/media?id={qid}&name={name}", mp3, auth)
        check("MP3 med taggar laddas upp", s == 200 and uploaded.get("name") == name)
        call(qm, "POST", "/api/admin/start", {"id": qid}, auth)
        room = "/r/" + hub.app_for_email(A).code
        token = call(play, "POST", room + "/api/join", {"name": "Lyssnarna"})[1]["token"]
        clip = f"{room}/api/m/0-0-clip?token={token}"
        video = f"{room}/api/m/0-0-video?token={token}"

        def action(name, **args):
            call(qm, "POST", "/api/host/action", {"action": name, **args}, auth)

        action("phones", on=True)
        action("goto", step=5)
        s, data, h = call(play, "GET", clip)
        check("MP3-klippet innehåller endast ljuddelen utan Range", s == 200 and data == audio and
              title not in data and h.get("Content-Length") == str(len(audio)))
        s, data, h = call(play, "GET", clip, headers={"Range": "bytes=0-9"})
        check("Range 0–9 gäller ljudfönstret", s == 206 and data == audio[:10] and title not in data and
              h.get("Content-Length") == "10" and h.get("Content-Range") == f"bytes 0-9/{len(audio)}")
        s, data, h = call(play, "GET", clip, headers={"Range": "bytes=-64"})
        check("Range från slutet kan inte läsa APEv2 eller ID3v1", s == 206 and data == audio[-64:] and
              h.get("Content-Range") == f"bytes {len(audio) - 64}-{len(audio) - 1}/{len(audio)}")
        s, _, h = call(play, "GET", clip, headers={"Range": f"bytes={len(audio)}-"})
        check("Range utanför ljudfönstret ger 416", s == 416 and h.get("Content-Range") == f"bytes */{len(audio)}")
        check("värdens MP3 behåller taggarna", call(qm, "GET", f"/media/{name}", headers=auth)[:2] == (200, mp3))
        action("goto", step=7)
        check("MP3 med taggar är låst före avslöjandet", call(play, "GET", video)[0] == 404)
        action("reveal")
        check("facit får hela MP3-filen efter avslöjandet", call(play, "GET", video)[:2] == (200, mp3))


def share_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a, b = hub.app_for_email(A), hub.app_for_email(B)
    auth_a = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    auth_b = {"X-Forwarded-Email": B, "X-Musikquiz": "1"}
    create, accept = "/api/admin/share", "/api/admin/share/accept"
    title = "Quiz att dela"
    unsafe_title = "<img src=x onerror=alert(1)>"
    qid = a.lib.create(title)
    unsafe_id = a.lib.create(unsafe_title)
    a.lib.save(qid, {"title": title, "rounds": [{"type": "image", "questions": [
        {"image": "prick.png", "options": ["A", "B"]}]}]})
    path = os.path.join(a.lib.path(qid), "quiz.json")
    write_json(path, {**a.lib.load(qid), "okänt": "rensas bort"})
    write_json(a.lib.state_file(qid), {"step": 5})
    png = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944"
                        "4154789c6360000002000001e221bc330000000049454e44ae426082")
    with patch.object(hub, "_share_path", side_effect=AssertionError("Ogiltig token ska inte läsas")):
        check("tokenens format kontrolleras före uppslag", hub.resolve_share("../ogiltig") is None)

    with ports(hub) as (play, qm), redirect_stderr(io.StringIO()) as log:
        call(qm, "PUT", f"/api/admin/media?id={qid}&name=prick.png", png, auth_a)
        call(qm, "PUT", f"/api/admin/media?id={qid}&name=oanvand.png", png * 100, auth_a)
        s, d, h = call(qm, "POST", create, {"id": qid}, auth_a)
        prefix = QUIZ_URL + "/dela/"
        link = d.get("link", "")
        token = link.removeprefix(prefix) or "saknas"
        page = "/dela/" + token
        check("delningslänk skapas", s == 200 and link.startswith(prefix))
        check("delningslänken har säkerhetshuvuden och cachas inte", h.get("Cache-Control") == "no-store" and
              h.get("Referrer-Policy") == "no-referrer" and h.get("X-Content-Type-Options") == "nosniff" and
              bool(h.get("Content-Security-Policy")))
        check("delningssidan kräver identitet", call(qm, "GET", page)[0] == 401)
        check("båda delningsanropen kräver identitet", call(qm, "POST", create, {"id": qid})[0] == 401 and
              call(qm, "POST", accept, {"token": token})[0] == 401)
        check("båda delningsanropen kräver CSRF-huvudet",
              call(qm, "POST", create, {"id": qid}, {"X-Forwarded-Email": A})[0] == 403 and
              call(qm, "POST", accept, {"token": token}, {"X-Forwarded-Email": B})[0] == 403)
        s, d, _ = call(qm, "GET", page, headers=auth_b)
        check("mottagaren får delningssidan", s == 200 and isinstance(d, bytes) and
              "Lägg till i mitt bibliotek".encode() in d)
        s, d, _ = call(qm, "GET", create + "?token=" + token, headers=auth_b)
        check("förhandsvisningen visar titel och antal frågor", s == 200 and
              d == {"title": title, "questions": 1})
        check("delningslänken finns inte på spelporten", call(play, "GET", page, headers=auth_a)[0] == 404)
        check("ogiltig token ger 404", call(qm, "POST", accept, {"token": "../ogiltig"}, auth_b)[0] == 404)

        before, total = hub.usage(b), hub.total_usage()
        hub.quota_bytes = before
        s, d, _ = call(qm, "POST", accept, {"token": token}, auth_b)
        check("full kvot hos mottagaren ger 413", s == 413 and d["error"].startswith("Biblioteket är fullt ("))
        hub.quota_bytes = 2 * 1024**3
        hub.total_bytes = total
        s, d, _ = call(qm, "POST", accept, {"token": token}, auth_b)
        check("fullt på servern ger 507", s == 507 and d["error"] == hosted.SERVER_STORAGE_FULL)
        check("nekad kopiering lämnar ingen kopia", b.lib.list_ids() == ["exempelquiz"])
        hub.total_bytes = 100 * 1024**3

        hub.quota_bytes = before + 4096
        s, d, _ = call(qm, "POST", accept, {"token": token}, auth_b)
        copied = d.get("id")
        quizzes = call(qm, "GET", "/api/admin/info", headers=auth_b)[1]["quizzes"]
        check("mottagaren får en kopia", s == 200 and any(q["id"] == copied and q["title"] == title for q in quizzes))
        check("media följer med", bool(copied) and b.lib.media_files(copied) == ["prick.png"])
        if copied:
            with open(os.path.join(b.lib.media_dir(copied), "prick.png"), "rb") as f:
                check("kopian har samma bildinnehåll", f.read() == png)
        check("okända fält och spelläget följer inte med", bool(copied) and
              "okänt" not in b.lib.load(copied) and not os.path.exists(b.lib.state_file(copied)))
        check("kopiering uppdaterar utrymmessiffrorna", hub.usage(b) > before and hub.total_usage() > total)
        a.lib.save(qid, {**a.lib.load(qid), "title": "Ändrad titel"})
        check("kopian är fristående", bool(copied) and b.lib.load(copied)["title"] == title)
        s, d, _ = call(qm, "GET", create + "?token=" + token, headers=auth_b)
        check("förhandsvisningen visar originalets aktuella titel", s == 200 and d.get("title") == "Ändrad titel")

        share_path = os.path.join(root, "shares", hashlib.sha256(token.encode()).hexdigest()[:20] + ".json")
        if os.path.isfile(share_path):
            with open(share_path, encoding="utf-8") as f:
                share = json.load(f)
            check("delningen sparas under tokenens hash", share.keys() == {"ws", "qid", "title", "created"} and
                  share["ws"] == hub.workspace_id(a) and share["qid"] == qid and share["title"] == title)
            restarted = Hub(root, QUIZ_URL, PLAY_URL)
            resolved = restarted.resolve_share(token)
            check("delningen finns kvar efter omstart", resolved is not None and resolved[1:] == (qid, title))
            write_json(share_path, {**share, "created": time.time() - 31 * 86400})
        check("utgången delning ger 404", link.startswith(prefix) and
              call(qm, "POST", accept, {"token": token}, auth_b)[0] == 404 and
              call(qm, "GET", page, headers=auth_b)[0] == 404)
        check("delningstoken loggas inte", link.startswith(prefix) and token not in log.getvalue())

        hub.quota_bytes = 2 * 1024**3
        s, d, _ = call(qm, "POST", create, {"id": unsafe_id}, auth_a)
        unsafe_token = d.get("link", "saknas").removeprefix(prefix)
        s, d, _ = call(qm, "POST", accept, {"token": unsafe_token}, auth_b)
        quizzes = call(qm, "GET", "/api/admin/info", headers=auth_b)[1]["quizzes"]
        check("skadlig titel följer med som text", s == 200 and
              any(q["id"] == d.get("id") and q["title"] == unsafe_title for q in quizzes))


def admin_tests(root):
    hub = Hub(root, QUIZ_URL, PLAY_URL)
    a, b = hub.app_for_email(A), hub.app_for_email(B)
    wid_a, wid_b = hub.workspace_id(a), hub.workspace_id(b)
    qid = a.lib.create("Quiz i papperskorgen")
    trashed = a.lib.delete(qid)
    trash_name = os.path.basename(trashed)
    token_a = hub.create_share(a, "exempelquiz")
    token_b = hub.create_share(b, "exempelquiz")
    auth_a = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}

    def run(*argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = getattr(hosted, "admin", lambda argv, root: None)(list(argv), root)
        return code, out.getvalue()

    with patch.dict(os.environ, {"MUSIKQUIZ_TOTAL_GB": "7"}):
        os.environ.pop("MUSIKQUIZ_QUIZ_URL", None)
        result, output = run("list")
        lines = output.splitlines()
        check("list visar båda biblioteken med adress och storlek", result == 0 and len(lines) == 3 and
              any(wid_a[:8] in line and A in line and str(hub.usage(a)) in line for line in lines[:2]) and
              any(wid_b[:8] in line and B in line and str(hub.usage(b)) in line for line in lines[:2]) and
              str(hub.total_usage()) in lines[-1] and str(7 * 1024**3) in lines[-1])
        out = io.StringIO()
        try:
            with patch.object(sys, "argv", ["hosted.py", "admin", "list"]), \
                    patch.dict(os.environ, {"MUSIKQUIZ_DATA": root}), redirect_stdout(out):
                main()
        except SystemExit as e:
            status = e.code
        else:
            status = 0
        check("main kör admin utan quizadress", status == 0 and bool(output) and out.getvalue() == output)

    check("restore listar papperskorgen", run("restore", wid_a[:8]) == (0, trash_name + "\n"))
    result, output = run("restore", A.upper(), "--quiz", trash_name)
    check("restore flyttar tillbaka quizet", result == 0 and output == "" and
          qid in a.lib.list_ids() and not os.path.exists(trashed))
    result, output = run("delete", A)
    check("delete kräver --yes", result not in (0, None) and output == "" and
          qid in a.lib.list_ids() and hub.resolve_share(token_a) is not None)

    with ports(hub) as (play, qm):
        call(qm, "POST", "/api/admin/start", {"id": "exempelquiz"}, auth_a)
        code = a.code
        result, output = run("delete", wid_a[:8], "--yes")
        s, d, _ = call(qm, "GET", "/api/admin/info", headers=auth_a)
        fresh = hub.app_for_email(A)
        check("delete verkar på en server som är igång", result == 0 and output == "" and s == 200 and
              fresh is not a and d.get("active") is None and [q["id"] for q in d.get("quizzes", [])] == ["exempelquiz"])
        check("det borttagna bibliotekets rum stängs", bool(code) and call(play, "GET", "/r/" + code)[0] == 404)
        check("delete tar bort bibliotekets delningar", hub.resolve_share(token_a) is None and
              hub.resolve_share(token_b) is not None and b.lib.list_ids() == ["exempelquiz"])

    other_wid = wid_b[:8] + ("0" if wid_b[8] != "0" else "1") * 12
    other = os.path.join(hub.ws_root, other_wid)
    os.mkdir(other)
    write_json(os.path.join(other, "ws.json"), {"email": C})
    result, output = run("delete", wid_b[:8], "--yes")
    check("ett tvetydigt id får inte ta bort något", result not in (0, None) and output == "" and
          os.path.isdir(other) and b.lib.list_ids() == ["exempelquiz"])

    title = "Quiz med samma mappnamn"
    qid = b.lib.create(title)
    trash_name = os.path.basename(b.lib.delete(qid))
    current = b.lib.create(title)
    b.lib.save(current, {"title": "Befintligt quiz"})
    check("restore behåller det befintliga quizet vid namnkrock",
          run("restore", wid_b, "--quiz", trash_name) == (0, "") and b.lib.load(current)["title"] == "Befintligt quiz"
          and b.lib.load(qid + "-2")["title"] == title)


@contextmanager
def fake_ai():
    script, requests = deque(), []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers, payload))
            status, body = script.popleft() if script else (500, b"")
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/ai/chat/completions", script, requests
        finally:
            server.shutdown()
            thread.join()


def ai_tests(root):
    endpoint = "/api/admin/ai/wrong"
    key = "testnyckel-som-inte-far-visas"
    question_text = "Vilken artist vann i Rom?"
    carola = ["Lena Philipsson", "Kikki Danielsson", "Charlotte Perrelli"]
    loreen = ["Måns Zelmerlöw", "Darin", "Eric Saade"]
    round_data = {"title": "Eurovision", "type": "trivia", "questions": [
        {"q": question_text, "correct": "Carola", "others": ["Sanna Nielsen"]},
        {"q": "Fråga utan svar", "correct": ""},
        {"q": "Vilken artist vann i Malmö?", "correct": "Loreen"},
    ]}
    body = {"round": round_data}
    auth = {"X-Forwarded-Email": A, "X-Musikquiz": "1"}
    replies = []
    log = io.StringIO()

    def configured_hub(**env):
        settings = {"MUSIKQUIZ_DATA": root, "MUSIKQUIZ_QUIZ_URL": QUIZ_URL, "MUSIKQUIZ_PLAY_URL": PLAY_URL,
                    "NO_PROXY": "127.0.0.1"}
        with patch.dict(os.environ, {**settings, **env}, clear=True), \
                patch.object(sys, "argv", ["hosted.py"]), patch.object(hosted, "serve", return_value=()) as start, \
                patch.object(threading, "Event"):
            main()
        return start.call_args.args[0]

    def answer(*items, finish="stop"):
        questions = [{"n": n, "wrong": wrong} for n, wrong in items]
        return {"choices": [{"finish_reason": finish, "message": {"content": json.dumps({"questions": questions})}}]}

    def suggest(port, payload=body, headers=auth):
        result = call(port, "POST", endpoint, payload, headers)
        replies.append(result[1])
        return result[:2]

    with redirect_stderr(log), ports(configured_hub()) as (_, qm):
        info = call(qm, "GET", "/api/admin/info", headers=auth)[1]
        replies.append(info)
        check("utan nyckel är AI av och vägen ger 404", info.get("ai") is False and suggest(qm)[0] == 404)

    with fake_ai() as (url, script, requests), redirect_stderr(log), \
            ports(configured_hub(MUSIKQUIZ_AI_KEY=key, MUSIKQUIZ_AI_URL=url, MUSIKQUIZ_AI_MODEL="testmodell")) as (play, qm):
        info = call(qm, "GET", "/api/admin/info", headers=auth)[1]
        replies.append(info)
        editor_info = call(qm, "GET", "/api/admin/quiz?id=exempelquiz", headers=auth)[1]
        replies.append(editor_info)
        check("med nyckel är AI på i biblioteket och redigeraren",
              info.get("ai") is True and editor_info.get("ai") is True)
        check("AI kräver SSO och CSRF", suggest(qm, headers={})[0] == 401 and
              suggest(qm, headers={"X-Forwarded-Email": A})[0] == 403)
        check("AI finns inte på spelporten", suggest(play)[0] == 404)
        check("AI kräver rätt svar", suggest(qm, {"round": {"questions": [{"correct": " "}]}}) ==
              (503, {"error": "Skriv rätt svar först."}) and not requests)

        script.append((200, answer((1, carola), (3, loreen))))
        check("AI ger tre alternativ och behåller frågornas index", suggest(qm) == (200, {
            "items": [{"index": 0, "wrong": carola}, {"index": 2, "wrong": loreen}], "failed": []}))
        path, headers, payload = requests[-1] if requests else ("", {}, {})
        response_format = payload.get("response_format", {})
        questions = response_format.get("json_schema", {}).get("schema", {}).get("properties", {}).get("questions", {})
        wrong = questions.get("items", {}).get("properties", {}).get("wrong", {})
        check("AI skickar API-huvuden, modell och strikt schema", path == "/v1/ai/chat/completions" and
              headers.get("Authorization") == "Bearer " + key and headers.get("User-Agent") == f"musikquiz/{APP_VERSION}"
              and payload.get("model") == "testmodell" and response_format.get("type") == "json_schema"
              and response_format.get("json_schema", {}).get("strict") is True
              and questions.get("minItems") == questions.get("maxItems") == 2
              and wrong.get("minItems") == wrong.get("maxItems") == 3)

        script.clear()
        script.extend([(200, answer((1, ["Carola Häggkvist", *carola[1:]]), (3, loreen))),
                       (200, answer((1, carola)))])
        before = len(requests)
        check("AI ersätter ett underkänt svar", suggest(qm) == (200, {
            "items": [{"index": 0, "wrong": carola}, {"index": 2, "wrong": loreen}], "failed": []}))
        retry = requests[-1][2]["messages"][-1]["content"] if len(requests) == before + 2 else ""
        check("omförsöket skickar bara den underkända frågan med orsak",
              question_text in retry and "Carola" in retry and "Loreen" not in retry and "Orsak" in retry)

        script.clear()
        script.extend([(200, answer((1, carola), (3, ["Loreen (2012 version)", *loreen[1:]]))),
                       (200, answer((3, ["Loreen Jansson", *loreen[1:]])))])
        check("två underkända svar lägger frågan i failed", suggest(qm) == (200, {
            "items": [{"index": 0, "wrong": carola}], "failed": [2]}))

        marker = "Album " + "x" * 194
        many = {"round": {"type": "trivia", "title": marker + "KAPAS", "instruction": "Vem gjorde albumet?", "questions": [
            {"q": marker + "KAPAS", "correct": "Carola"} for _ in range(41)]}}
        script.clear()
        script.append((200, answer(*[(i, carola) for i in range(1, 41)])))
        status, data = suggest(qm, many)
        prompt = requests[-1][2]["messages"][-1]["content"] if status == 200 else ""
        check("AI tar högst 40 frågor och kapar text vid 200 tecken",
              status == 200 and len(data.get("items", [])) == 40 and data.get("failed") == [40] and
              f"Fråga: {marker} | Rätt svar: Carola" in prompt and "KAPAS" not in prompt)
        check("AI-prompten tar med rundans instruktion", 'Lagen får frågan: "Vem gjorde albumet?"' in prompt)
        free_schema = requests[-1][2]["response_format"]["json_schema"]["schema"] if status == 200 else {}
        check("textfrågor har fria alternativ och låg temperatur",
              "VERKLIGA SVAR" not in prompt and requests[-1][2].get("temperature") == 0.2 and
              "enum" not in free_schema["properties"]["questions"]["items"]["properties"]["wrong"]["items"])

        # Låtrundor: alternativen får bara komma ur verkliga svar i biblioteket (exempelquizets barnvisor).
        songs = {"round": {"type": "video", "title": "Visor", "instruction": "Vilken visa är det?",
                           "questions": [{"song": "", "correct": "Blinka lilla stjärna"}]}}
        real = ["Broder Jakob", "Imse vimse spindel", "Happy Birthday"]
        script.clear()
        script.extend([(200, answer((1, ["Trolltunga", *real[:2]]))),
                       (200, answer((1, ["broder jakob", "IMSE VIMSE SPINDEL", "Happy Birthday"])))])
        before = len(requests)
        check("låtrunda underkänner påhittade titlar och skriver listans stavning",
              suggest(qm, songs) == (200, {"items": [{"index": 0, "wrong": real}], "failed": []}))
        first = requests[before][2] if len(requests) == before + 2 else {}
        pool_prompt = first.get("messages", [{}])[-1].get("content", "")
        enum = (first.get("response_format", {}).get("json_schema", {}).get("schema", {}).get("properties", {})
                .get("questions", {}).get("items", {}).get("properties", {}).get("wrong", {}).get("items", {}).get("enum", []))
        check("låtrundan får listan VERKLIGA SVAR ur biblioteket och ett enum i schemat",
              "VERKLIGA SVAR" in pool_prompt and "Broder Jakob" in pool_prompt and set(real) <= set(enum))
        script.clear()
        script.extend([(200, answer((1, ["Trolltunga", *real[:2]]))), (200, answer((1, ["Allrune", *real[:2]])))])
        check("låtrunda med påhitt två gånger ger failed", suggest(qm, songs) == (200, {"items": [], "failed": [0]}))

        busy = "AI-hjälpen är upptagen. Försök igen om en stund."
        unavailable = "AI-hjälpen svarar inte just nu. Försök igen senare."
        invalid = "AI-hjälpen gav ett svar som inte gick att använda."
        config = "AI-hjälpen är inte rätt inställd. Hör av dig till Andreas."
        for name, response, message in [
                ("429", (429, {"error": key}), busy),
                ("500", (500, {"detail": key}), unavailable),
                ("401", (401, {"error": key}), config),
                ("403", (403, {"error": key}), config),
                ("trasig JSON", (200, b"inte JSON"), invalid),
                ("saknat innehåll", (200, {"choices": [{"message": {}}]}), invalid),
                ("trasig JSON i content", (200, {"choices": [{"message": {"content": "inte JSON"}}]}), invalid),
                ("finish_reason length", (200, answer((1, carola), (3, loreen), finish="length")), invalid),
                ("nyckel i innehållet", (200, answer((1, [key, *carola[1:]]), (3, loreen))), invalid)]:
            script.clear()
            script.append(response)
            check(f"AI-tjänstens {name} ger rätt 503", suggest(qm) == (503, {"error": message}))

        auth_b = {**auth, "X-Forwarded-Email": B}
        single = {"round": {"questions": [round_data["questions"][0]]}}
        script.clear()
        script.extend([(200, answer((1, carola)))] * 31)
        before = len(requests)
        statuses = [suggest(qm, single, auth_b)[0] for _ in range(31)]
        check("AI-spärren tillåter högst 30 anrop per bibliotek och timme",
              statuses == [200] * 30 + [429] and len(requests) == before + 30 and replies[-1] == {
                  "error": "Du har använt AI-hjälpen många gånger den senaste timmen. Försök igen senare."})
        check("AI-spärren gäller inte andra bibliotek", suggest(qm, single)[0] == 200)

    check("AI-nyckeln syns varken i svar eller logg", key not in str(replies) and key not in log.getvalue())
    check("AI-frågorna och förslagen loggas inte", question_text not in log.getvalue() and
          all(option not in log.getvalue() for option in carola + loreen))

    for correct, bad in [("Carola", "Carola Häggkvist"), ("Loreen", "Loreen (2012 version)"),
                         ("Roxette", "Roxette (featuring …)"), ("Roxette", "ROXETTE!"),
                         ("Pearl Jam", "Pearl"), ("Pearl Jam", "Pearl Harbor"), ("Nirvana", "  ")]:
        check(f"check_wrong underkänner {bad!r} för {correct}", check_wrong(correct, [bad, "ABBA", "Queen"]) is not None)
    check("check_wrong underkänner fel antal, för lång text, dubbletter och befintliga alternativ",
          check_wrong("Nirvana", ["ABBA", "Queen"]) is not None and
          check_wrong("Nirvana", ["x" * 81, "ABBA", "Queen"]) is not None and
          check_wrong("Nirvana", ["ABBA", " abba! ", "Queen"]) is not None and
          check_wrong("Nirvana", ["ABBA", "Queen", "Europe"], ("europe.",)) is not None)
    check("check_wrong godkänner skilda årtal och artister",
          check_wrong("1972", ["1974", "1980", "1969"]) is None and
          check_wrong("Pearl Jam", ["Nirvana", "Soundgarden", "Radiohead"]) is None)
    check("check_wrong kräver tal när rätt svar är ett tal",
          check_wrong("1974", ["1972", "ABBA", "1980"]) is not None)

    class FakeLib:
        def list_ids(self):
            return ["a", "trasig"]

        def load(self, qid):
            if qid == "trasig":
                raise ValueError("trasig json")
            return {"rounds": [
                {"type": "trivia", "questions": [{"options": ["Halmstad", "Malmö", "Lund", "Visby"]}]},
                {"type": "video", "questions": [{"options": ["Waterloo", "Euphoria", "Heroes", "Tornerna"]},
                                                {"ai": True, "options": ["Främling", "Påhittad", "Trolltunga", ""]}]}]}

    pool = library_pool(FakeLib())
    check("svarsbanken tar låtrundornas svar, quizmasterns egna alternativ och rätt svar på AI-frågor",
          pool == ["Waterloo", "Euphoria", "Heroes", "Tornerna", "Främling"])

    class NoCalls:
        def chat(self, *args, **kwargs):
            raise AssertionError("modellen ska inte anropas")

    few = wrong_options(NoCalls(), {"type": "video", "questions": [{"correct": "Waterloo"}]}, ["Euphoria", "Heroes"])
    check("för få verkliga svar ger failed utan att modellen anropas", few == {"items": [], "failed": [0]})


tmp = tempfile.mkdtemp(prefix="musikquiz-hosted-")
try:
    hub_tests(os.path.join(tmp, "hub"))
    with patch.dict(os.environ):
        os.environ.pop("MUSIKQUIZ_DEV_EMAIL", None)
        qm_tests(os.path.join(tmp, "qm"))
        full_tests(os.path.join(tmp, "full"))
        dev_tests(os.path.join(tmp, "dev"))
        play_tests(os.path.join(tmp, "play"))
        phone_tests(os.path.join(tmp, "phones"))
        local_phone_tests(os.path.join(tmp, "local-phones"))
        bind_tests(os.path.join(tmp, "bind"))
        upload_tests(os.path.join(tmp, "upload"))
        slow_upload_tests(os.path.join(tmp, "slow-upload"))
        quiz_quota_tests(os.path.join(tmp, "quiz-quota"))
        bank_tests(os.path.join(tmp, "quiz-bank"))
        bank_file_tests(os.path.join(tmp, "empty-media"))
        restore_review_tests(os.path.join(tmp, "restore-review"))
        code_limit_tests(os.path.join(tmp, "code-limit"))
        interface_tests(os.path.join(tmp, "interface"))
        preload_tests(os.path.join(tmp, "preload"))
        mp3_clip_tests(os.path.join(tmp, "mp3"))
        share_tests(os.path.join(tmp, "shares"))
        admin_tests(os.path.join(tmp, "admin"))
        ai_tests(os.path.join(tmp, "ai"))
finally:
    shutil.rmtree(tmp)

print("\nAllt OK" if not fails else f"\n{fails} fel")
sys.exit(1 if fails else 0)

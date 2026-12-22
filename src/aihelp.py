"""Felaktiga svarsalternativ från stadens språkmodell."""
import json
import threading
import unicodedata
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from server import APP_VERSION

DEFAULT_URL = "https://formaapi.sbfgid.se/v1/ai/chat/completions"
DEFAULT_MODEL = "hbg-coder"
BUSY = "AI-hjälpen är upptagen. Försök igen om en stund."
MISCONFIGURED = "AI-hjälpen är inte rätt inställd. Hör av dig till Andreas."
UNAVAILABLE = "AI-hjälpen svarar inte just nu. Försök igen senare."
INVALID = "AI-hjälpen gav ett svar som inte gick att använda."
MAX_QUESTIONS = 40
MAX_TEXT = 200
MAX_RESPONSE = 1024 * 1024
MAX_POOL = 300        # verkliga svar som modellen får välja bland i låt- och omslagsrundor
TEMPERATURE = 0.2     # lägre temperatur gav färre påhitt i provet mot hbg-coder
# Rundtyper där svaren är titlar och namn. Där hittade modellen på svenska visor och artister ("Trolltunga",
# "Allrune Allrune") hur prompten än var formulerad, så där får den bara välja bland verkliga svar ur biblioteket.
NAME_ROUNDS = {"video", "image"}
ROUND_TYPES = {"trivia": ("textfrågor", "q", "Fråga", "svar"),
               "video": ("låtar", "song", "Låt", "artist"),
               "image": ("skivomslag", "a", "Album", "artist")}


class AiError(Exception):
    """Ett felmeddelande som kan visas för quizmastern."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Skicka aldrig vidare Authorization till en annan adress.
        return None


class AiClient:
    def __init__(self, url, key, model, timeout=60, max_concurrent=2):
        self._url = url
        self._key = key
        self._model = model
        self._timeout = timeout
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._opener = build_opener(_NoRedirect())

    def chat(self, messages, schema, max_tokens) -> dict:
        payload = {"model": self._model, "messages": messages, "max_tokens": max_tokens, "temperature": TEMPERATURE,
                   "response_format": {"type": "json_schema",
                                       "json_schema": {"name": "felalternativ", "strict": True, "schema": schema}}}
        if not self._slots.acquire(timeout=20):
            raise AiError(BUSY)
        try:
            request = Request(self._url, data=json.dumps(payload).encode(), method="POST",
                              headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                                       "User-Agent": f"musikquiz/{APP_VERSION}"})
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read(MAX_RESPONSE + 1)
        except HTTPError as e:
            e.close()
            message = {429: BUSY, 401: MISCONFIGURED, 403: MISCONFIGURED}.get(e.code, UNAVAILABLE)
            raise AiError(message) from None
        except (OSError, HTTPException):
            raise AiError(UNAVAILABLE) from None
        except ValueError:
            raise AiError(MISCONFIGURED) from None
        finally:
            self._slots.release()

        if len(body) > MAX_RESPONSE:
            raise AiError(INVALID)
        try:
            choice = json.loads(body)["choices"][0]
            if choice.get("finish_reason") == "length":
                raise AiError(INVALID)
            content = choice["message"]["content"]
            result = json.loads(content)
            if not isinstance(result, dict):
                raise AiError(INVALID)
            # Fel och uppgifter från tjänsten skickas aldrig vidare om de innehåller nyckeln.
            encoded = json.dumps(result, ensure_ascii=False).encode()
            if self._key and json.dumps(self._key, ensure_ascii=False)[1:-1].encode() in encoded:
                raise AiError(INVALID)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            raise AiError(INVALID) from None
        return result


def _norm(text):
    text = unicodedata.normalize("NFC", text).casefold()
    return " ".join("".join(c for c in text if not unicodedata.category(c).startswith("P")).split())


def _too_close(correct, option):
    """Sant om alternativet är rätt svar i annan form ("Carola" mot "Carola Häggkvist", "Loreen (2012)")."""
    right, option = _norm(correct), _norm(option)
    if not right or not option:
        return False
    first = right.split()[0]
    return right in option or option in right or (len(first) >= 4 and option.split()[0] == first)


def check_wrong(correct, wrong, others=()) -> str | None:
    if not isinstance(wrong, (list, tuple)) or len(wrong) != 3:
        return "Det behövs exakt tre felaktiga alternativ."
    if any(not isinstance(option, str) or not option.strip() or len(option) > 80 for option in wrong):
        return "Varje alternativ måste innehålla mellan 1 och 80 tecken."
    options = [_norm(option) for option in wrong]
    if not all(options):
        return "Varje alternativ måste innehålla svarstext."
    if len(set(options)) != 3:
        return "Alternativen måste vara olika."
    if any(_too_close(correct, option) for option in options):
        return "Ett alternativ är för likt rätt svar."
    if set(options).intersection(_norm(option) for option in others):
        return "Ett alternativ finns redan bland quizmasterns alternativ."
    if correct.strip().isdigit() and not all(option.strip().isdigit() for option in wrong):
        return "Rätt svar är ett tal, så alternativen ska också vara tal."
    return None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def library_pool(lib, limit=2000):
    """Verkliga svar ur quizmasterns bibliotek: alla rätta svar och de fel alternativ som en människa skrivit."""
    out = []
    try:
        ids = sorted(lib.list_ids())
    except OSError:
        return out
    for qid in ids:
        try:
            quiz = lib.load(qid)
        except (OSError, ValueError):
            continue
        for rnd in quiz.get("rounds") or [] if isinstance(quiz, dict) else []:
            if not isinstance(rnd, dict) or rnd.get("type") not in NAME_ROUNDS:
                continue
            for q in rnd.get("questions") or []:
                if not isinstance(q, dict) or not isinstance(q.get("options"), list):
                    continue
                opts = q["options"] if not q.get("ai") else q["options"][:1]  # AI-förslag räknas inte som verkliga
                out.extend(o.strip() for o in opts if isinstance(o, str) and o.strip())
                if len(out) >= limit:
                    return out
    return out


def _unique(items):
    seen, out = set(), []
    for item in items:
        key = _norm(item)
        if key and key not in seen and len(item) <= 80:
            seen.add(key)
            out.append(item)
    return out


FREE_RULES = ("Krav:\n"
              "- Varje alternativ ska vara verkligt och känt för en svensk publik. Hitta aldrig på namn, titlar eller fakta. "
              "Är du osäker på att något finns: välj något mer känt.\n"
              "- Samma slag som rätt svar: artister mot artister från samma genre och era, låtar mot låtar av samma sort, "
              "årtal mot årtal i närheten, platser mot platser.\n"
              "- Inga skämtsvar och inget alternativ som också kan vara rätt. Upprepa inte rätt svar eller befintliga "
              "alternativ. Högst 80 tecken per alternativ.")
POOL_RULES = ("Krav:\n"
              "- Välj varje felaktigt alternativ ur listan VERKLIGA SVAR nedan och skriv det exakt som det står där. "
              "Hitta aldrig på något eget.\n"
              "- Välj i första hand alternativ av samma slag som rätt svar: barnvisor mot barnvisor, julsånger mot julsånger, "
              "artister från samma genre och era, album mot album.\n"
              "- Inte rätt svar, inte något som också kan vara rätt och inte befintliga alternativ.")


def _suggest(client, title, labels, questions, reasons, instruction="", pool=None):
    kind, _, label, _ = labels
    rows = []
    for index, (question, correct, others) in questions.items():
        # Rätt svar kan vara en artist, en låt, en visa, ett årtal … Säg därför bara "rätt svar" och låt modellen
        # se vad det är, i stället för att påstå att det är en artist (gav band som alternativ till barnvisor).
        row = f"{index + 1}. " + (f"{label}: {question[:MAX_TEXT]} | " if question else "") + f"Rätt svar: {correct[:MAX_TEXT]}"
        if others:
            row += " | Befintliga alternativ: " + json.dumps([option[:MAX_TEXT] for option in others], ensure_ascii=False)
        if index in reasons:
            row += " | Orsak till omförsök: " + reasons[index]
        rows.append(row)
    rows_text = "\n".join(rows)
    asked = f'Lagen får frågan: "{instruction[:MAX_TEXT]}".\n' if instruction else ""
    listing = ("\nVERKLIGA SVAR: " + json.dumps(pool, ensure_ascii=False) + "\n") if pool else ""
    prompt = f"""Du hjälper till med ett musikquiz på svenska. Rundan heter "{title}" ({kind}).
{asked}Ge exakt 3 felaktiga svarsalternativ till varje fråga nedan.

{POOL_RULES if pool else FREE_RULES}
{listing}
{rows_text}

Svara ENDAST med JSON i samma ordning. Behåll frågornas nummer i fältet "n".
{{"questions": [{{"n": {next(iter(questions)) + 1}, "wrong": ["Fel 1", "Fel 2", "Fel 3"]}}]}}"""
    schema = {
        "type": "object", "required": ["questions"], "additionalProperties": False,
        "properties": {"questions": {
            "type": "array", "minItems": len(questions), "maxItems": len(questions),
            "items": {"type": "object", "required": ["n", "wrong"], "additionalProperties": False,
                      "properties": {"n": {"type": "integer"},
                                     "wrong": {"type": "array", "minItems": 3, "maxItems": 3,
                                               "items": {"type": "string"}}}},
        }},
    }
    if pool:
        # vLLM:s styrda avkodning låter då bara modellen skriva något ur listan. Servern kontrollerar ändå nedan.
        schema["properties"]["questions"]["items"]["properties"]["wrong"]["items"]["enum"] = list(pool)
    result = client.chat([
        {"role": "system", "content": "Du skriver bara felaktiga svarsalternativ. Rätt svar får aldrig förekomma bland dem."},
        {"role": "user", "content": prompt},
    ], schema, max_tokens=200 + 160 * len(questions))
    proposals = result.get("questions")
    by_number = {}
    if isinstance(proposals, list):
        for item in proposals:
            if isinstance(item, dict) and type(item.get("n")) is int:
                number = item["n"]
                by_number[number] = None if number in by_number else item.get("wrong")

    known = {_norm(item): item for item in pool or ()}
    accepted, rejected = {}, {}
    for index, (_, correct, others) in questions.items():
        wrong = by_number.get(index + 1)
        reason = check_wrong(correct, wrong, others)
        if reason is None and pool is not None and not all(_norm(option) in known for option in wrong):
            reason = "Ett alternativ fanns inte i listan VERKLIGA SVAR."
        if reason is None:
            accepted[index] = [known.get(_norm(option), option.strip()) for option in wrong]
        else:
            rejected[index] = reason
    return accepted, rejected


def _pool_for(questions, library):
    """Svaren i rundan först, sedan resten av biblioteket. Bara sådant som en människa har skrivit."""
    own = [text for _, correct, others in questions.values() for text in (correct, *others)]
    return _unique([*own, *(library or [])])[:MAX_POOL]


def wrong_options(client, round, pool=None) -> dict:
    """pool: verkliga svar ur biblioteket (library_pool). Används i låt- och omslagsrundor."""
    if not isinstance(round, dict):
        raise AiError("Skriv rätt svar först.")
    labels = ROUND_TYPES.get(_text(round.get("type")), ROUND_TYPES["trivia"])
    source = round.get("questions")
    questions, over_limit = {}, []
    if isinstance(source, list):
        for index, item in enumerate(source):
            if not isinstance(item, dict) or not (correct := _text(item.get("correct"))):
                continue
            if len(questions) == MAX_QUESTIONS:
                over_limit.append(index)
                continue
            others = item.get("others")
            others = [_text(option) for option in others[:3]] if isinstance(others, list) else []
            questions[index] = (_text(item.get(labels[1])), correct, [option for option in others if option])
    if not questions:
        raise AiError("Skriv rätt svar först.")
    title = _text(round.get("title"))[:MAX_TEXT]
    instruction = _text(round.get("instruction"))
    names = _text(round.get("type")) in NAME_ROUNDS
    words = _pool_for(questions, pool) if names else None
    too_few = []
    if names:
        # Frågor där listan inte räcker till tre alternativ skickas inte: modellen skulle då hitta på.
        for index, (_, correct, others) in list(questions.items()):
            taken = {_norm(o) for o in others}
            usable = [w for w in words if not _too_close(correct, w) and _norm(w) not in taken]
            if len(usable) < 3:
                too_few.append(index)
                del questions[index]
    accepted, rejected = {}, {}
    if questions:
        accepted, rejected = _suggest(client, title, labels, questions, {}, instruction, words)
    if rejected:
        retry = {index: questions[index] for index in rejected}
        fixed, rejected = _suggest(client, title, labels, retry, rejected, instruction, words)
        accepted.update(fixed)
    return {"items": [{"index": index, "wrong": accepted[index]} for index in sorted(accepted)],
            "failed": sorted([*rejected, *over_limit, *too_few])}

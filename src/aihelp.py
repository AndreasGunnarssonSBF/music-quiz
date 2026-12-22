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
        payload = {"model": self._model, "messages": messages, "max_tokens": max_tokens,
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
    right = _norm(correct)
    if right:
        first = right.split()[0]
        if any(right in option or option in right or (len(first) >= 4 and option.split()[0] == first)
               for option in options):
            return "Ett alternativ är för likt rätt svar."
    if set(options).intersection(_norm(option) for option in others):
        return "Ett alternativ finns redan bland quizmasterns alternativ."
    return None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _suggest(client, title, labels, questions, reasons, instruction=""):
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
    prompt = f"""Du hjälper till med ett musikquiz på svenska. Rundan heter "{title}" ({kind}).
{asked}Hitta på exakt 3 felaktiga svarsalternativ till varje fråga nedan.

Krav: alternativen ska vara trovärdiga och av exakt samma slag som rätt svar. Är rätt svar en artist: andra artister från samma genre och era. Är det en låt eller visa: andra låtar eller visor av samma sort (barnvisor mot barnvisor). Är det ett årtal: andra årtal. Är det en plats: andra platser. Inga skämtsvar, inga påhittade namn och inget alternativ som också kan vara rätt. Upprepa inte rätt svar eller befintliga alternativ. Skriv högst 80 tecken per alternativ.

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

    accepted, rejected = {}, {}
    for index, (_, correct, others) in questions.items():
        wrong = by_number.get(index + 1)
        reason = check_wrong(correct, wrong, others)
        if reason is None:
            accepted[index] = [option.strip() for option in wrong]
        else:
            rejected[index] = reason
    return accepted, rejected


def wrong_options(client, round) -> dict:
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
    accepted, rejected = _suggest(client, title, labels, questions, {}, instruction)
    if rejected:
        retry = {index: questions[index] for index in rejected}
        fixed, rejected = _suggest(client, title, labels, retry, rejected, instruction)
        accepted.update(fixed)
    return {"items": [{"index": index, "wrong": accepted[index]} for index in sorted(accepted)],
            "failed": sorted([*rejected, *over_limit])}

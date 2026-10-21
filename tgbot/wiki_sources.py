"""Fresh personal Wiki corpus, explicit document currency, and passage retrieval."""
import asyncio
from collections import Counter
from datetime import date, datetime
import hashlib
import json
import math
import os
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

import nextcloud_objects as nc

MAX_PAGES = 200
MAX_DOCUMENT_BYTES = 256*1024
MAX_CORPUS_BYTES = 16*1024*1024
STOP = set("как какой какая какие что где когда кто куда зачем почему нужно мне нам вам для при или это эту этот если уже еще чтобы можно надо бота".split())
ACTIVE = {"действует", "действующий", "действующая", "актуален", "актуальная", "утвержден", "утверждена", "active"}
INACTIVE = {"проект", "черновик", "на согласовании", "архив", "устарел", "устарела", "устарело", "отменена",
            "заменена", "заменен", "draft", "archived", "superseded"}


class WikiChanged(ValueError):
    pass


def source_id(collective, page):
    return f"{int(collective['id'])}/{int(page['id'])}"


def page_link(collective, page):
    # A stable real file ID is kept even when titles contain punctuation.
    return nc._public_url("/apps/collectives/"+quote(str(collective["name"]), safe="")+"/"+
                          quote(str(page.get("title") or page["fileName"]), safe="")+f"?fileId={int(page['id'])}")


async def catalogue(scope=None):
    collectives = await nc.list_collectives(include_readonly=True)
    if scope is not None:
        collectives = [entry for entry in collectives if int(entry["id"]) == int(scope)]
        if not collectives:
            raise ValueError("Выбранный раздел Wiki больше не доступен. Выберите раздел заново.")
    semaphore = asyncio.Semaphore(4)
    async def pages(collective):
        async with semaphore:
            value = await nc._json("GET", f"{nc.COLLECTIVES_PATH}/collectives/{int(collective['id'])}/pages",
                                   response_limit=4*1024*1024)
            if not isinstance(value, dict) or not isinstance(value.get("pages"), list):
                raise ValueError("Не удалось прочитать список статей Wiki.")
            return value["pages"]
    results = await asyncio.gather(*(pages(entry) for entry in collectives), return_exceptions=True)
    entries, warnings = [], []
    for collective, result in zip(collectives, results):
        if isinstance(result, BaseException):
            warnings.append("Не удалось прочитать один из разделов Wiki.")
            continue
        seen = set()
        for page in result:
            if not isinstance(page, dict) or page.get("trashTimestamp"):
                continue
            try:
                key = source_id(collective, page)
                if int(page["id"]) <= 0 or not page.get("fileName"):
                    raise ValueError()
            except (ValueError, KeyError, TypeError):
                warnings.append("Список Wiki содержит неполные данные.")
                continue
            if key not in seen:
                seen.add(key)
                entries.append({"id": key, "collective": collective, "page": page})
    return entries, warnings


async def user_folder():
    value = await nc._json("GET", nc.COLLECTIVES_PATH+"/settings/user/user_folder")
    return (value.get("user_folder") if isinstance(value, dict) else "") or "/.Collectives"


async def read(entry, folder):
    page, collective = entry["page"], entry["collective"]
    if not str(page["fileName"]).lower().endswith((".md", ".markdown")):
        raise ValueError("В Wiki найден неподдерживаемый формат статьи.")
    _, uid, _ = nc._configuration()
    relative = nc._safe_path(folder, collective["name"], page.get("filePath") or "", page["fileName"])
    path = f"/remote.php/dav/files/{quote(uid, safe='')}/{relative}"
    _, raw, headers = await nc._request("GET", path, include_headers=True, response_limit=MAX_DOCUMENT_BYTES,
                                      extra_headers={"Cache-Control": "no-cache"})
    text = raw.decode("utf-8")
    return {**entry, "text": text, "hash": hashlib.sha256(raw).hexdigest(),
            "etag": next((value for key, value in headers.items() if key.lower() == "etag"), ""),
            "url": page_link(collective, page), "title": str(page.get("title") or page["fileName"]),
            "bytes": len(raw)}


def metadata(text, entry, *, today=None):
    today = today or datetime.now(ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))).date()
    state, replacements, marked = "current", [], False
    path = str(entry["page"].get("filePath") or "")+"/"+str(entry["page"].get("title") or "")
    if any(re.match(r"^(?:архив|archive)(?:\b|[_ -])", part.casefold()) for part in path.split("/")):
        state, marked = "inactive", True
    blocked = state == "inactive"
    for line in text.splitlines()[:35]:
        line = line.strip().lstrip("> ").replace("**", "").strip()
        match = re.fullmatch(r"(Статус(?: документа)?|Действует с|Действует до|Заменяет)\s*:\s*(.+?)\.?\s*", line, re.I)
        if not match:
            continue
        name, value = match[1].casefold(), match[2].strip().casefold().replace("ё", "е")
        if name.startswith("статус"):
            if value in ACTIVE:
                if not blocked:
                    state = "active"
                marked = True
            elif value in INACTIVE or name == "статус документа":
                state, marked, blocked = "inactive", True, True
        elif name == "заменяет":
            replacements += re.findall(r"\b[1-9]\d*/[1-9]\d*\b", value)
        else:
            try:
                boundary = date.fromisoformat(value)
            except ValueError:
                return {"state": "inactive", "replaces": [], "marked": True}
            if (name == "действует с" and boundary > today) or (name == "действует до" and boundary < today):
                state, marked, blocked = "inactive", True, True
    return {"state": state, "replaces": replacements, "marked": marked}


async def corpus(scope=None):
    entries, warnings = await catalogue(scope)
    token = catalogue_token(entries)
    # No historical versions or previous user's index can supply the answer.
    entries.sort(key=lambda entry: (-int(entry["page"].get("timestamp") or 0), entry["id"]))
    if len(entries) > MAX_PAGES:
        warnings.append(f"Область поиска ограничена {MAX_PAGES} последними доступными статьями.")
    entries = entries[:MAX_PAGES]
    folder = await user_folder() if entries else ""
    semaphore = asyncio.Semaphore(4)
    async def load(entry):
        async with semaphore:
            return await read(entry, folder)
    results = await asyncio.gather(*(load(entry) for entry in entries), return_exceptions=True)
    documents, size, excluded = [], 0, 0
    for result in results:
        if isinstance(result, BaseException):
            warnings.append("Часть статей не удалось прочитать или проверить.")
            continue
        size += result["bytes"]
        if size > MAX_CORPUS_BYTES:
            warnings.append("Достигнут предел объёма поиска; часть статей не проверена.")
            break
        result.update(metadata(result["text"], result))
        if result["state"] == "inactive":
            excluded += 1
            continue
        documents.append(result)
    replaced = {key for document in documents if document["state"] == "active" for key in document["replaces"]}
    excluded += sum(document["id"] in replaced for document in documents)
    return {"documents": [document for document in documents if document["id"] not in replaced],
            "warnings": list(dict.fromkeys(warnings)), "excluded": excluded, "read_count": len(results),
            "catalogue_token": token}


def catalogue_token(entries):
    values = [{"id": entry["id"], "name": entry["collective"]["name"],
               **{key: entry["page"].get(key) for key in ("timestamp", "size", "fileName", "filePath", "title")}}
              for entry in entries]
    return hashlib.sha256(json.dumps(sorted(values, key=lambda value: value["id"]), sort_keys=True).encode()).hexdigest()


def terms(text):
    words = re.findall(r"[a-zа-яё0-9]+", text.casefold().replace("ё", "е"))
    aliases = {"зум": "zoom", "зуме": "zoom", "зума": "zoom", "телемост": "telemost", "толк": "talk"}
    result = []
    for word in words:
        if word in STOP or len(word) < 2:
            continue
        if word.startswith("некстклауд"):
            word = "nextcloud"
        elif word.startswith("телемост"):
            word = "telemost"
        elif word.startswith("зум"):
            word = "zoom"
        elif word.startswith(("подключ", "приглас", "присоед")):
            word = "join"
        elif word.startswith(("провер", "контрол")):
            word = "check"
        elif word.startswith(("запуск", "запуст")):
            word = "start"
        elif word.startswith(("задач", "карточ", "поручен")):
            word = "task"
        else:
            word = aliases.get(word, word)
        result.append(word[:6] if len(word) > 6 and re.fullmatch("[а-я]+", word) else word)
    return result


def passages(text, limit=1100):
    text = re.sub(r"<!--.*?-->", "\n\n", text, flags=re.S)
    text = re.sub(r"(?im)^[ \t>]*(?:\*\*)?(?:Статус документа|Действует с|Действует до|Заменяет)(?:\*\*)?\s*:.*$", "\n", text)
    result = []
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if re.fullmatch(r"#{1,6}\s+[^\n]+", paragraph):
            continue
        while paragraph:
            if len(paragraph) <= limit:
                result.append(paragraph)
                break
            cut = paragraph.rfind("\n", 0, limit)
            if cut < 1:
                cut = paragraph.rfind(" ", 0, limit)
            if cut < 1:
                cut = limit
            result.append(paragraph[:cut])
            paragraph = paragraph[cut:].lstrip()
    return result


def retrieve(query, documents, *, max_passages=6):
    query_terms = set(terms(query))
    if not query_terms:
        return []
    candidates = []
    for document in documents:
        for passage in passages(document["text"]):
            counts = Counter(terms(passage))
            title_terms = set(terms(document["title"]))
            candidates.append({"document": document, "text": passage, "counts": counts,
                               "title_terms": title_terms, "length": max(1, sum(counts.values()))})
    if not candidates:
        return []
    frequency = Counter(term for candidate in candidates for term in query_terms
                        if term in candidate["counts"] or term in candidate["title_terms"])
    average = sum(candidate["length"] for candidate in candidates)/len(candidates)
    for candidate in candidates:
        score = 0.0
        for term in query_terms:
            tf = candidate["counts"][term]+(3 if term in candidate["title_terms"] else 0)
            if tf:
                idf = math.log(1+(len(candidates)-frequency[term]+0.5)/(frequency[term]+0.5))
                score += idf*tf*2.2/(tf+1.2*(0.25+0.75*candidate["length"]/average))
        candidate["score"] = score
        candidate["overlap"] = len(query_terms & (set(candidate["counts"]) | candidate["title_terms"]))
    candidates.sort(key=lambda candidate: (-candidate["score"], -candidate["overlap"], candidate["document"]["id"]))
    result, counts = [], Counter()
    for candidate in candidates:
        if candidate["score"] <= 0 or counts[candidate["document"]["id"]] >= 2:
            continue
        topics = query_terms & {"zoom", "telemost", "talk", "nextcloud", "telegram"}
        source_terms = set(candidate["counts"]) | candidate["title_terms"]
        if topics and not topics & source_terms:
            continue
        if candidate["overlap"] < 1:
            continue
        result.append(candidate)
        counts[candidate["document"]["id"]] += 1
        if len(result) >= max_passages:
            break
    return result


async def revalidate(documents, scope=None, token=None):
    entries, warnings = await catalogue(scope)
    if token is not None and catalogue_token(entries) != token:
        raise WikiChanged("Список или редакции Wiki изменились во время поиска. Повторите вопрос.")
    latest = {entry["id"]: entry for entry in entries}
    folder = await user_folder()
    refreshed = {}
    for document in documents:
        if document["id"] not in latest:
            raise WikiChanged("Источник удалён или доступ изменился. Повторите вопрос.")
        current = await read(latest[document["id"]], folder)
        current.update(metadata(current["text"], current))
        if current["hash"] != document["hash"] or current["state"] == "inactive":
            raise WikiChanged("Статья изменилась во время подготовки ответа. Повторите вопрос.")
        refreshed[document["id"]] = current
    return refreshed

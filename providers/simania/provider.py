# SPDX-License-Identifier: GPL-3.0-or-later
"""Simania: the Israeli online book catalog at simania.co.il.

Searches Simania's public search endpoint and reads the Book JSON-LD embedded in
each book detail page for title, authors, publisher, publication year, ISBN,
description, genre tags, series and index, language and cover image.

Based on dandman2/sfarim_simania ('Sfarim Plugins', https://github.com/dandman2/sfarim_simania).
"""

import concurrent.futures
import json
import math
import re
import threading
import time
from html import unescape
from typing import Callable, List, Optional
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from lxml import html

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query

log = logger.create()

BASE_URL = "https://simania.co.il"
SEARCH_URL = BASE_URL + "/api/search"
DETAILS_URL = BASE_URL + "/bookdetails.php"
CDN_URL = "https://cdn.simania.co.il"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
}
# Minimum spacing between request starts to simania.co.il, including search -> details.
REQUEST_GAP = 0.3
_clock = time.monotonic
_sleep = time.sleep
# Simania reports either Hebrew language names or ISO codes in JSON-LD.
LANGUAGE_NAMES = {
    "עברית": "Hebrew",
    "אנגלית": "English",
    "ערבית": "Arabic",
    "רוסית": "Russian",
    "he": "Hebrew",
    "heb": "Hebrew",
    "en": "English",
    "eng": "English",
    "ar": "Arabic",
    "ara": "Arabic",
    "ru": "Russian",
    "rus": "Russian",
}


def book_id(url) -> Optional[str]:
    """Accept only a Simania book details URL and its numeric identifier."""
    if not isinstance(url, str):
        return None
    parts = urlsplit(urljoin(BASE_URL, url))
    if parts.scheme != "https" or parts.netloc.lower() not in ("simania.co.il", "www.simania.co.il"):
        return None
    if parts.path != "/bookdetails.php":
        return None
    values = parse_qs(parts.query).get("item_id", [])
    return values[0] if len(values) == 1 and re.fullmatch(r"[1-9][0-9]*", values[0]) else None


def image_url(value) -> Optional[str]:
    """Use the original catalog image, never avatars or resized proxy images."""
    if not isinstance(value, str):
        return None
    url = urljoin(CDN_URL, value)
    parts = urlsplit(url)
    if (parts.scheme == "https"
            and parts.netloc.lower() in ("simania.co.il", "www.simania.co.il", "cdn.simania.co.il")
            and re.fullmatch(r"/bookimages/covers[0-9]*/[0-9]+\.(?:jpg|jpeg|png|webp)", parts.path, re.I)):
        return url
    return None


def clean_text(value) -> str:
    """Normalize source text and legacy escaped line breaks, preserving Unicode."""
    if not isinstance(value, str):
        return ""
    value = unescape(value).replace("\\r\\n", "\n").replace("\\n", "\n").replace('\\"', '"')
    return " ".join(value.split())


def names(value) -> List[str]:
    """Read single and structured author names without splitting Hebrew conjunctions."""
    if isinstance(value, list):
        return list(dict.fromkeys(name for item in value for name in names(item)))
    if isinstance(value, dict):
        return names(value.get("name", ""))
    result = clean_text(value)
    return [result] if result else []


def clean_isbn(value) -> str:
    """Return a hyphen-free ISBN-10 or ISBN-13 only when its checksum is valid."""
    text = re.sub(r"[\s-]", "", str(value or "")).upper()
    if re.fullmatch(r"\d{13}", text):
        if not text.startswith(("978", "979")):
            return ""
        total = sum(int(digit) * (1 if position % 2 == 0 else 3)
                    for position, digit in enumerate(text))
        return text if total % 10 == 0 else ""
    if re.fullmatch(r"\d{9}[\dX]", text):
        total = sum((10 - position) * int(digit) for position, digit in enumerate(text[:9]))
        check = (11 - total % 11) % 11
        expected = "X" if check == 10 else str(check)
        return text if text[9] == expected else ""
    return ""


def isbn13(value: str) -> str:
    text = re.sub(r"[\s-]", "", str(value or "")).upper()
    if re.fullmatch(r"\d{13}", text):
        return text
    if re.fullmatch(r"\d{9}[\dX]", text):
        core = "978" + text[:9]
        total = sum(int(digit) * (1 if position % 2 == 0 else 3)
                    for position, digit in enumerate(core))
        return core + str((10 - total % 10) % 10)
    return text


def isbn_matches(book_isbn: str, query_isbn: str) -> bool:
    book = clean_isbn(book_isbn)
    query = clean_isbn(query_isbn)
    if not book or not query:
        return False
    return isbn13(book) == isbn13(query)


def language_names(value) -> List[str]:
    text = clean_text(value)
    if not text:
        return []
    name = LANGUAGE_NAMES.get(text) or LANGUAGE_NAMES.get(text.lower())
    return [name] if name else []


def parse_search(payload) -> Optional[List[dict]]:
    """Read books from the public search response; None means the format is invalid."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    section = payload.get("data")
    if not isinstance(section, dict) or not isinstance(section.get("books"), list):
        return None
    result, seen = [], set()
    for entry in section["books"]:
        if not isinstance(entry, dict):
            continue
        ident = str(entry.get("BOOK_ID") or entry.get("ID") or "")
        title = clean_text(entry.get("NAME"))
        if not re.fullmatch(r"[1-9][0-9]*", ident) or not title or ident in seen:
            continue
        seen.add(ident)
        result.append({"id": ident, "title": title, "authors": names(entry.get("AUTHOR"))})
    return result


def structured_books(root):
    """Read Book JSON-LD in a page, including graph containers."""
    def visit(value):
        if isinstance(value, list):
            for item in value:
                yield from visit(item)
        elif isinstance(value, dict):
            kinds = value.get("@type", [])
            kinds = [kinds] if isinstance(kinds, str) else kinds
            if isinstance(kinds, list) and "Book" in kinds:
                yield value
            yield from visit(value.get("@graph", []))

    for script in root.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            yield from visit(json.loads(script))
        except (ValueError, TypeError):
            continue


def parse_details(data: str, expected_id: str) -> Optional[dict]:
    """Extract the requested edition's fields from its Book JSON-LD."""
    root = html.fromstring(data, parser=html.HTMLParser(encoding="utf-8"))
    metadata = None
    for entry in structured_books(root):
        ident = book_id(entry.get("url") or entry.get("@id") or "")
        if ident == expected_id and str(entry.get("sku", expected_id)) == expected_id:
            metadata = entry
            break
    if metadata is None:
        return None
    title = clean_text(metadata.get("name"))
    if not title:
        return None
    date = str(metadata.get("datePublished") or "").strip()
    match = re.fullmatch(r"([12][0-9]{3})(?:-\d{2}(?:-\d{2})?)?", date)
    series = metadata.get("isPartOf")
    if not (isinstance(series, dict) and series.get("@type") == "BookSeries"):
        series = {}
    try:
        number = float(series.get("position"))
        if not math.isfinite(number) or number < 0:
            number = 0
    except (TypeError, ValueError):
        number = 0
    genre = clean_text(metadata.get("genre"))
    return {
        "id": expected_id,
        "title": title,
        "authors": names(metadata.get("author")),
        "publisher": ", ".join(names(metadata.get("publisher"))) or None,
        "year": int(match.group(1)) if match else None,
        "isbn": clean_isbn(metadata.get("isbn")),
        "language": clean_text(metadata.get("inLanguage")),
        "tags": list(dict.fromkeys(tag.strip() for tag in genre.split("»") if tag.strip())),
        "description": clean_text(metadata.get("description")),
        "series": clean_text(series.get("name")) or None,
        "series_index": number,
        "cover": image_url(metadata.get("image")),
    }


def _wait(delay: float, stop: Optional[threading.Event]) -> bool:
    """Wait before the next request; return True if a stop event interrupted the wait."""
    if stop is not None:
        return stop.wait(delay)
    _sleep(delay)
    return False


class _PaceGate:
    """Space the start of every request to simania.co.il by at least REQUEST_GAP seconds."""

    def __init__(self, gap: float):
        self.gap = gap
        self._lock = threading.Lock()
        self._last_start: Optional[float] = None

    def reset(self) -> None:
        with self._lock:
            self._last_start = None

    def wait(self, stop: Optional[threading.Event] = None) -> bool:
        with self._lock:
            if stop is not None and stop.is_set():
                return False
            now = _clock()
            delay = 0
            if self._last_start is not None:
                delay = self.gap - (now - self._last_start)
            if delay > 0:
                if _wait(delay, stop):
                    return False
                now = _clock()
            if stop is not None and stop.is_set():
                return False
            self._last_start = now
            return True


PACE_GATE = _PaceGate(REQUEST_GAP)


def _get(url: str, params: dict,
         stop: Optional[threading.Event] = None) -> Optional[requests.Response]:
    """One paced request attempt: no retries; blocking statuses set the stop event."""
    if not PACE_GATE.wait(stop):
        return None
    try:
        response = requests.get(url, params=params, headers=HEADERS, timeout=(5, 20))
    except requests.RequestException as exc:
        log.warning("Simania request failed: %s", exc)
        return None
    if response.status_code in (403, 429):
        log.warning("Simania refused the request with HTTP %s; stopping", response.status_code)
        if stop is not None:
            stop.set()
        return None
    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        log.warning("Simania request failed: %s", exc)
        return None
    return response


def _fetch_details(parse: Callable[[str], Optional[MetaRecord]], ids: List[str],
                   max_results: int, stop: threading.Event, timeout: int = 25) -> List[MetaRecord]:
    """Fetch detail pages with at most two workers and a shared request pace gate."""
    if stop.is_set():
        return []
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, len(ids))) as executor:
        futures = {
            executor.submit(parse, ident): index
            for index, ident in enumerate(ids[:max_results])
        }
        try:
            for future in concurrent.futures.as_completed(futures, timeout=timeout):
                try:
                    match = future.result()
                except Exception:
                    log.exception("Simania detail request failed")
                    match = None
                if match:
                    results.append((futures[future], match))
                if stop.is_set():
                    for pending in futures:
                        pending.cancel()
                    break
        except concurrent.futures.TimeoutError:
            log.warning("Simania detail requests timed out")
    return [match for _, match in sorted(results, key=lambda item: item[0])]


class Simania(Metadata):
    __name__ = "Simania"
    __id__ = "simania"
    DESCRIPTION = "Simania"
    META_URL = "https://simania.co.il"
    SEARCH_URL = SEARCH_URL
    DETAILS_URL = DETAILS_URL
    MAX_RESULTS = 5
    REQUEST_GAP = REQUEST_GAP
    title_alone = True

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query or not query.strip():
            return []
        try:
            stop = threading.Event()
            candidates = self._search_ids(query, stop)
            if not candidates or stop.is_set():
                if not stop.is_set():
                    log.info("No Simania results found for query: %s", query)
                return []
            expected_isbn = isbn_from_query(query)
            return _fetch_details(
                lambda ident: self._fetch_book(ident, generic_cover, expected_isbn, stop),
                candidates,
                Simania.MAX_RESULTS,
                stop,
            )
        except Exception:
            log.exception("Simania search failed for query: %s", query)
            return []

    def _search_ids(self, query: str, stop: threading.Event) -> List[str]:
        response = _get(Simania.SEARCH_URL, {"query": query, "page": 1}, stop)
        if response is None:
            return []
        try:
            payload = response.json()
        except ValueError:
            log.warning("Simania returned invalid JSON for query: %s", query)
            return []
        books = parse_search(payload)
        if books is None:
            log.warning("Simania search response format changed for query: %s", query)
            return []
        return [book["id"] for book in books[:Simania.MAX_RESULTS]]

    def _fetch_book(self, ident: str, generic_cover: str,
                    expected_isbn: Optional[str] = None,
                    stop: Optional[threading.Event] = None) -> Optional[MetaRecord]:
        if stop is not None and stop.is_set():
            return None
        if not re.fullmatch(r"[1-9][0-9]*", ident):
            log.warning("Simania: invalid book id %r", ident)
            return None
        response = _get(Simania.DETAILS_URL, {"item_id": ident}, stop)
        if response is None:
            return None
        try:
            book = parse_details(response.text, ident)
        except Exception:
            log.exception("Simania detail page for %s could not be parsed", ident)
            return None
        if book is None:
            log.warning("Simania detail page for %s did not identify the book", ident)
            return None
        if expected_isbn and not isbn_matches(book["isbn"], expected_isbn):
            return None
        return self._to_record(book, ident, generic_cover)

    def _to_record(self, book: dict, ident: str, generic_cover: str) -> MetaRecord:
        identifiers = {"simania": ident}
        if book["isbn"]:
            identifiers["isbn"] = book["isbn"]
        return MetaRecord(
            id=ident,
            title=book["title"],
            authors=book["authors"],
            url=f"{Simania.DETAILS_URL}?item_id={ident}",
            source=MetaSourceInfo(
                id=self.__id__,
                description=Simania.DESCRIPTION,
                link=Simania.META_URL,
            ),
            cover=book["cover"] or generic_cover,
            description=book["description"],
            series=book["series"],
            series_index=book["series_index"],
            identifiers=identifiers,
            publisher=book["publisher"],
            publishedDate=f"{book['year']}-01-01" if book["year"] else None,
            rating=0,
            languages=language_names(book["language"]),
            tags=book["tags"],
        )

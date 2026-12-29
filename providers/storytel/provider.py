# SPDX-License-Identifier: GPL-3.0-or-later
"""Storytel: the Storytel audiobook and e-book catalogue.

Searches the Storytel web search API for the selected country store and reads
the schema.org JSON-LD Book data from each e-book's page.

Based on the Calibre metadata source plugin for Storytel by 'Computer' (GPLv3, MobileRead thread 370343: https://www.mobileread.com/forums/showthread.php?t=370343).
"""

import concurrent.futures
import json
import math
import re
import threading
import time
from typing import List, Optional

import requests

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query, language_names

log = logger.create()

COUNTRIES = {
    "BG": "Bulgaria",
    "DK": "Denmark",
    "EE": "Estonia",
    "FI": "Finland",
    "FR": "France",
    "DE": "Germany",
    "IS": "Iceland",
    "ID": "Indonesia",
    "IL": "Israel",
    "IN": "India",
    "TV": "International",
    "IT": "Italy",
    "AR": "Latin America",
    "NL": "Netherlands",
    "NO": "Norway",
    "PL": "Poland",
    "KR": "South Korea",
    "ES": "Spain",
    "SE": "Sweden",
    "TH": "Thailand",
    "TR": "Turkey",
}

LD_JSON_RE = re.compile(
    r"""<script\b[^>]*\btype\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script\s*>""",
    re.S | re.I,
)
BOT_CHALLENGE_MARKERS = (
    "just a moment...",
    "cf-chl",
    "challenge-platform",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "verify you are human",
)
DETAIL_PACE_LOCK = threading.Lock()
_last_detail_request_at = 0.0


class Storytel(Metadata):
    __name__ = "Storytel"
    __id__ = "storytel"
    title_alone = True

    DESCRIPTION = "Storytel"
    META_URL = "https://www.storytel.com"
    SEARCH_URL = "https://api.storytel.net/search/client/web"
    MAX_RESULTS = 5
    # Keep detail traffic gentle: two workers and a pause between request starts.
    DETAIL_WORKERS = 2
    DETAIL_DELAY = 0.3

    COUNTRIES = COUNTRIES
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
        "Accept-Language": "en-US,en;q=0.9",
    }
    SEARCH_HEADERS = dict(HEADERS, Accept="application/json")
    PAGE_HEADERS = dict(HEADERS, Accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8")

    settings_help = "Pick the Storytel country store whose catalogue you want to search, and optionally limit results to its language codes."
    settings_fields = [
        {
            "key": "country",
            "label": "Storytel store",
            "type": "choice",
            "choices": [[code, name] for code, name in COUNTRIES.items()],
            "default": "SE",
        },
        {
            "key": "languages",
            "label": "Languages",
            "type": "text",
            "default": "",
            "help": "Comma-separated language codes (e.g. sv,en). Leave empty to search all languages.",
        },
    ]

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query or not query.strip():
            return []
        try:
            if isbn_from_query(query):
                log.info("Storytel does not support ISBN search: %s", query)
                return []
            country = self._country()
            params = {
                "query": query,
                "store": f"STHP-{country}",
                "searchFor": "omni",
                "includeFormats": "ebook",
            }
            languages = self._languages()
            if languages:
                params["includeLanguages"] = ",".join(languages)
            response = requests.get(
                Storytel.SEARCH_URL,
                params=params,
                headers=Storytel.SEARCH_HEADERS,
                timeout=(5, 20),
            )
            if response.status_code in (403, 429):
                log.warning("Storytel search blocked with HTTP %s for query: %s", response.status_code, query)
                return []
            if Storytel._is_bot_challenge(response):
                log.warning("Storytel search returned a bot challenge for query: %s", query)
                return []
            response.raise_for_status()
            data = response.json()
            items = data.get("items") if isinstance(data, dict) else None
            candidates = []
            for item in items if isinstance(items, list) else []:
                if Storytel._is_ebook_book(item):
                    candidates.append(item)
            if not candidates:
                log.info("No Storytel results found for query: %s", query)
                return []
            return self._fetch_details(candidates[: Storytel.MAX_RESULTS], country, generic_cover, locale)
        except Exception as exc:
            log.warning("Storytel search failed for %r: %s", query, exc)
            return []

    def _country(self) -> str:
        country = str(self.setting("country") or "SE").strip().upper()
        return country if country in COUNTRIES else "SE"

    def _languages(self) -> List[str]:
        raw = self.setting("languages")
        if not isinstance(raw, str):
            raw = "" if raw is None else str(raw)
        return [part.strip() for part in raw.split(",") if part.strip()]

    @staticmethod
    def _is_ebook_book(item) -> bool:
        if not isinstance(item, dict) or item.get("resultType") != "book":
            return False
        formats = item.get("formats")
        if not isinstance(formats, list):
            return False
        return any(
            isinstance(fmt, dict) and str(fmt.get("type") or "").lower() == "ebook"
            for fmt in formats
        )

    @staticmethod
    def _detail_url(item: dict, country: str) -> str:
        share_url = item.get("shareUrl")
        if isinstance(share_url, str):
            detail = share_url.split("?", 1)[0].split("#", 1)[0].strip()
            if detail:
                return detail
        item_id = item.get("id")
        return f"https://www.storytel.com/{country.lower()}/books/{item_id}"

    def _fetch_details(
        self, candidates: List[dict], country: str, generic_cover: str, locale: str
    ) -> List[MetaRecord]:
        by_url = {}
        urls = []
        for item in candidates[: Storytel.MAX_RESULTS]:
            url = Storytel._detail_url(item, country)
            if url not in by_url:
                by_url[url] = item
                urls.append(url)
        if not urls:
            return []
        blocked = threading.Event()
        results = [None] * len(urls)

        def collect(url):
            if blocked.is_set():
                return None
            Storytel._pace_detail_request()
            if blocked.is_set():
                return None
            return self._fetch_detail(url, by_url[url], generic_cover, locale, blocked)

        workers = min(Storytel.DETAIL_WORKERS, len(urls))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(collect, url): index for index, url in enumerate(urls)}
            for future in concurrent.futures.as_completed(futures):
                try:
                    results[futures[future]] = future.result()
                except Exception as exc:
                    log.warning("Storytel detail worker failed: %s", exc)
        return [record for record in results if record is not None]

    @staticmethod
    def _pace_detail_request():
        delay = float(Storytel.DETAIL_DELAY)
        if delay <= 0:
            return
        global _last_detail_request_at
        with DETAIL_PACE_LOCK:
            now = time.monotonic()
            wait = _last_detail_request_at + delay - now
            if wait > 0:
                time.sleep(wait)
            _last_detail_request_at = time.monotonic()

    def _fetch_detail(
        self,
        url: str,
        item: dict,
        generic_cover: str,
        locale: str,
        blocked: threading.Event,
    ) -> Optional[MetaRecord]:
        try:
            response = requests.get(url, headers=Storytel.PAGE_HEADERS, timeout=(5, 20))
        except Exception as exc:
            log.warning("Storytel detail request failed for %s: %s", url, exc)
            return None
        if response.status_code in (403, 429):
            log.warning("Storytel detail request blocked with HTTP %s for %s", response.status_code, url)
            blocked.set()
            return None
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
        except Exception as exc:
            log.warning("Storytel detail request failed for %s: %s", url, exc)
            return None
        if Storytel._is_bot_challenge(response):
            log.warning("Storytel detail page returned a bot challenge for %s", url)
            blocked.set()
            return None
        try:
            book = Storytel._book_from_html(response.text)
            if book is not None:
                return self._record_from_book(book, item, url, generic_cover, locale)
            return self._record_from_item(item, url, generic_cover, locale)
        except Exception as exc:
            log.warning("Storytel detail parse failed for %s: %s", url, exc)
            return None

    @staticmethod
    def _is_bot_challenge(response) -> bool:
        if (response.headers.get("cf-mitigated") or "").strip().lower() == "challenge":
            return True
        content_type = (response.headers.get("Content-Type") or "").lower()
        if "html" not in content_type:
            return False
        text = (response.text or "")[:8000].lower()
        return any(marker in text for marker in BOT_CHALLENGE_MARKERS)

    @staticmethod
    def _book_from_html(html: str) -> Optional[dict]:
        if not isinstance(html, str):
            return None
        for match in LD_JSON_RE.finditer(html):
            try:
                data = json.loads(match.group(1))
            except (TypeError, ValueError):
                continue
            book = Storytel._book_node(data)
            if book is not None:
                return book
        return None

    @staticmethod
    def _book_node(data) -> Optional[dict]:
        for node in Storytel._iter_ld_nodes(data):
            if not isinstance(node, dict):
                continue
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Book" not in types:
                continue
            node_id = node.get("@id")
            if not isinstance(node_id, str) or not node_id.endswith("#book"):
                continue
            name = node.get("name")
            if isinstance(name, str) and name.strip():
                return node
        return None

    @staticmethod
    def _iter_ld_nodes(data):
        if isinstance(data, list):
            for entry in data:
                yield from Storytel._iter_ld_nodes(entry)
        elif isinstance(data, dict):
            yield data
            graph = data.get("@graph")
            if isinstance(graph, list):
                for entry in graph:
                    yield from Storytel._iter_ld_nodes(entry)

    def _record_from_book(
        self, book: dict, item: dict, url: str, generic_cover: str, locale: str
    ) -> MetaRecord:
        item_id = item.get("id")
        record_id = str(item_id) if item_id is not None else ""
        title = book.get("name")
        title = title.strip() if isinstance(title, str) else ""
        ebook = Storytel._ebook_example(book)
        isbn = Storytel._example_isbn(ebook)
        record = MetaRecord(
            id=record_id,
            title=title,
            authors=Storytel._names(book.get("author")),
            url=url,
            source=self._source(),
            cover=Storytel._book_cover(book, item, generic_cover),
            description=Storytel._description(book),
            publisher=Storytel._publisher(book),
            publishedDate=Storytel._parse_date(ebook.get("datePublished") if ebook else None),
            rating=Storytel._book_rating(book),
            languages=Storytel._languages_from(book.get("inLanguage") or item.get("language"), locale),
            tags=Storytel._book_tags(book),
            identifiers=Storytel._identifiers(record_id, isbn),
        )
        series, series_index = Storytel._series_info(book, item)
        record.series = series
        record.series_index = series_index
        return record

    def _record_from_item(
        self, item: dict, url: str, generic_cover: str, locale: str
    ) -> MetaRecord:
        item_id = item.get("id")
        record_id = str(item_id) if item_id is not None else ""
        title = item.get("title")
        title = title.strip() if isinstance(title, str) else ""
        ebook = Storytel._ebook_format(item)
        series, series_index = Storytel._series_info({}, item)
        record = MetaRecord(
            id=record_id,
            title=title,
            authors=Storytel._names(item.get("authors")),
            url=url,
            source=self._source(),
            cover=Storytel._item_cover(item) or generic_cover,
            description="",
            publisher=None,
            publishedDate=Storytel._parse_date(ebook.get("releaseDate")),
            rating=Storytel._parse_rating(item.get("averageRating")),
            languages=Storytel._languages_from(item.get("language"), locale),
            tags=[],
            identifiers=Storytel._identifiers(record_id, Storytel._example_isbn(ebook)),
        )
        record.series = series
        record.series_index = series_index
        return record

    def _source(self) -> MetaSourceInfo:
        return MetaSourceInfo(id=self.__id__, description=self.__name__, link=self.META_URL)

    @staticmethod
    def _ebook_format(item: dict) -> dict:
        formats = item.get("formats")
        if not isinstance(formats, list):
            return {}
        for fmt in formats:
            if isinstance(fmt, dict) and str(fmt.get("type") or "").lower() == "ebook":
                return fmt
        return {}

    @staticmethod
    def _ebook_example(book: dict) -> dict:
        examples = book.get("workExample")
        if isinstance(examples, dict):
            examples = [examples]
        if not isinstance(examples, list):
            return {}
        for example in examples:
            if isinstance(example, dict) and "ebook" in str(example.get("bookFormat") or "").lower():
                return example
        return {}

    @staticmethod
    def _example_isbn(example: dict) -> str:
        isbn = example.get("isbn") if isinstance(example, dict) else None
        if isinstance(isbn, list):
            for value in isbn:
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return ""
        return isbn.strip() if isinstance(isbn, str) else ""

    @staticmethod
    def _names(value) -> List[str]:
        entries = value if isinstance(value, list) else [value]
        names = []
        for entry in entries:
            if isinstance(entry, dict):
                name = entry.get("name")
            elif isinstance(entry, str):
                name = entry
            else:
                name = None
            if isinstance(name, str):
                name = name.strip()
                if name and name not in names:
                    names.append(name)
        return names

    @staticmethod
    def _description(book: dict) -> str:
        description = book.get("description")
        if isinstance(description, dict):
            description = description.get("text")
        return description if isinstance(description, str) else ""

    @staticmethod
    def _publisher(book: dict) -> Optional[str]:
        publisher = book.get("publisher")
        if isinstance(publisher, dict):
            publisher = publisher.get("name")
        if isinstance(publisher, str) and publisher.strip():
            return publisher.strip()
        return None

    @staticmethod
    def _book_cover(book: dict, item: dict, generic_cover: str) -> str:
        image = book.get("image")
        if isinstance(image, list):
            image = image[0] if image else None
        if isinstance(image, dict):
            image = image.get("url")
        if isinstance(image, str) and image.strip():
            return image.strip()
        return Storytel._item_cover(item) or generic_cover

    @staticmethod
    def _item_cover(item: dict) -> str:
        formats = item.get("formats")
        if isinstance(formats, list) and formats:
            fmt = formats[0]
            if isinstance(fmt, dict):
                cover = fmt.get("cover")
                if isinstance(cover, dict):
                    url = cover.get("url")
                    if isinstance(url, str) and url.strip():
                        return url.strip()
                elif isinstance(cover, str) and cover.strip():
                    return cover.strip()
        return ""

    @staticmethod
    def _book_tags(book: dict) -> List[str]:
        values = []
        keywords = book.get("keywords")
        if isinstance(keywords, list):
            values.extend(keywords)
        elif isinstance(keywords, str):
            values.append(keywords)
        genre = book.get("genre")
        if isinstance(genre, list):
            values.extend(genre)
        elif isinstance(genre, str):
            values.append(genre)
        tags = []
        for value in values:
            if isinstance(value, str):
                value = value.strip()
                if value and value not in tags:
                    tags.append(value)
        return tags

    @staticmethod
    def _series_info(book: dict, item: dict):
        series = None
        part = book.get("isPartOf")
        if isinstance(part, dict):
            types = part.get("@type")
            types = types if isinstance(types, list) else [types]
            if "BookSeries" in types:
                name = part.get("name")
                if isinstance(name, str) and name.strip():
                    series = name.strip()
        series_info = item.get("seriesInfo")
        if series is None and isinstance(series_info, dict):
            name = series_info.get("name")
            if isinstance(name, str) and name.strip():
                series = name.strip()
        if series is None:
            return None, 0
        return series, Storytel._series_order(series_info)

    @staticmethod
    def _series_order(series_info):
        if not isinstance(series_info, dict):
            return 0
        value = series_info.get("orderInSeries")
        if isinstance(value, bool) or value is None:
            return 0
        if isinstance(value, (int, float)):
            order = float(value)
        elif isinstance(value, str) and value.strip():
            try:
                order = float(value.strip())
            except ValueError:
                return 0
        else:
            return 0
        return order if math.isfinite(order) else 0

    @staticmethod
    def _book_rating(book: dict):
        rating = book.get("aggregateRating")
        if not isinstance(rating, dict):
            return 0
        return Storytel._parse_rating(rating.get("ratingValue"))

    @staticmethod
    def _parse_rating(value):
        if value is None:
            return 0
        try:
            rating = float(value)
        except (TypeError, ValueError):
            return 0
        return rating if 0 <= rating <= 5 else 0

    @staticmethod
    def _parse_date(value) -> Optional[str]:
        if not isinstance(value, str):
            return None
        match = re.match(r"\s*(\d{4}-\d{2}-\d{2})", value)
        return match.group(1) if match else None

    @staticmethod
    def _languages_from(code, locale: str) -> List[str]:
        if isinstance(code, list):
            code = code[0] if code else ""
        if not isinstance(code, str) or not code.strip():
            return []
        return language_names([code.strip()], locale)

    @staticmethod
    def _is_valid_isbn(isbn: str) -> bool:
        digits = re.sub(r"[\s-]", "", str(isbn or "")).upper()
        if re.fullmatch(r"\d{13}", digits):
            if digits[:3] not in ("978", "979"):
                return False
            total = sum(int(digit) * (1 if index % 2 == 0 else 3) for index, digit in enumerate(digits[:12]))
            return (10 - total % 10) % 10 == int(digits[-1])
        if re.fullmatch(r"\d{9}[\dX]", digits):
            total = sum((10 - index) * (int(digit) if digit != "X" else 10) for index, digit in enumerate(digits))
            return total % 11 == 0
        return False

    @staticmethod
    def _identifiers(record_id: str, isbn: str) -> dict:
        identifiers = {}
        if isinstance(isbn, str) and isbn.strip() and Storytel._is_valid_isbn(isbn):
            identifiers["isbn"] = isbn.strip()
        if record_id:
            identifiers["storytel"] = record_id
        return identifiers

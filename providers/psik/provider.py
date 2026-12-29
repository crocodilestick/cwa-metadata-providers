# SPDX-License-Identifier: GPL-3.0-or-later
"""Psik (פסיק): the Hebrew digital library at https://ebooks.psik.io/.

Searches books and journal issues through Psik's public web GraphQL API at
https://api-ebooks.psik.io/graphql and fetches bibliographic details for the
top results. Written from scratch for CWA; no prior Calibre plugin exists.

Requests are kept small and polite: one search request, at most five detail
requests fetched one at a time with a short pause between them, and no retries.
"""
import re
import time
from datetime import date
from typing import List, Optional, Tuple
from urllib.parse import quote, urlparse

import requests

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query

log = logger.create()

SEARCH_QUERY = """query search_books(
    $queryParam: String!
    $all_metadata: Boolean
    $from_results: Int
    $maxResults: Int
    $by: String
    $subQueryParam: String
    $yearFrom: String
    $yearUntil: String
    $filterAuthor: String
    $filterPublisher: String
    $filterCategory: String
    $filterTag: String
    $filterCollection: String
    $filterJustAllowedCollections: Boolean
    $book_level: Int
    $IPuniversityID: ID
  ) {
    search_books(
      queryParam: $queryParam
      all_metadata: $all_metadata
      from_results: $from_results
      max_results: $maxResults
      by: $by
      subQueryParam: $subQueryParam
      yearFrom: $yearFrom
      yearUntil: $yearUntil
      filterAuthor: $filterAuthor
      filterPublisher: $filterPublisher
      filterCategory: $filterCategory
      filterTag: $filterTag
      filterCollection: $filterCollection
      filterJustAllowedCollections: $filterJustAllowedCollections
      book_level: $book_level
      IPuniversityID: $IPuniversityID
    )
  }"""

DETAIL_QUERY = """query Get_book_biblio_by_book_id($book_id: ID!) {
  get_book_biblio_by_book_id(book_id: $book_id) {
    book_id
    book_name
    book_authors
    book_description
    book_year
    book_isbn
    book_cover
    book_cover_public
    book_cover_small
    book_tags
    book_pages
    release_date
    categories {
      category_name
      category_hebrew_name
      category_id
    }
    journal {
      journal_id
      journal_english_name
      journal_hebrew_name
    }
    issue {
      issue_id
      issue_english_name
      issue_hebrew_name
      issue_volume
      issue_num
    }
    book_publisher {
      publisher_id
      publisher_name
    }
    book_publishers {
      publisher_id
      publisher_name
    }
  }
}"""

BOOK_ID_RE = re.compile(r"""\bbook_id['"\\]*\s*:\s*['"\\]*(\d+)""")


def valid_isbn(value) -> Optional[str]:
    """Return a normalised ISBN if it passes its ISBN-10 or ISBN-13 checksum."""
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[\s-]", "", value).upper()
    if len(cleaned) == 10 and re.fullmatch(r"\d{9}[\dX]", cleaned):
        total = sum(
            (10 - position) * (10 if char == "X" else int(char))
            for position, char in enumerate(cleaned)
        )
        if total % 11 == 0:
            return cleaned
        return None
    if len(cleaned) == 13 and cleaned.isdigit():
        total = sum(
            int(char) * (1 if position % 2 == 0 else 3)
            for position, char in enumerate(cleaned)
        )
        if total % 10 == 0:
            return cleaned
    return None


def extract_book_ids(raw, limit: int = 5) -> List[str]:
    """Pull book_id values out of the Python-ish search_books repr string."""
    if not isinstance(raw, str):
        return []
    book_ids = list()
    for match in BOOK_ID_RE.finditer(raw):
        book_id = match.group(1)
        if book_id not in book_ids:
            book_ids.append(book_id)
            if len(book_ids) >= limit:
                break
    return book_ids


def parse_published_date(book_year, release_date) -> Optional[str]:
    if book_year is not None:
        year = str(book_year).strip()
        if re.fullmatch(r"\d{4}", year) and int(year) > 0:
            return f"{year}-01-01"
    if isinstance(release_date, str):
        text = release_date.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            try:
                date.fromisoformat(text)
            except ValueError:
                return None
            return text
    return None


def parse_series(journal, issue) -> Tuple[Optional[str], float]:
    if not isinstance(journal, dict):
        return None, 0
    name = ""
    for key in ("journal_hebrew_name", "journal_english_name"):
        value = journal.get(key)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            break
    if not name:
        return None, 0
    index = 0.0
    if isinstance(issue, dict):
        raw_num = issue.get("issue_num")
        if raw_num is not None and not isinstance(raw_num, bool):
            text = str(raw_num).strip()
            if re.fullmatch(r"\d+(?:\.\d+)?", text):
                index = float(text)
    return name, index


def _clean_names(value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    names = list()
    for item in value:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in names:
            names.append(name)
    return names


def _publisher(book: dict) -> Optional[str]:
    names = list()
    for publisher in book.get("book_publishers") or []:
        if isinstance(publisher, dict):
            name = str(publisher.get("publisher_name") or "").strip()
            if name and name not in names:
                names.append(name)
    if not names:
        fallback = book.get("book_publisher")
        if isinstance(fallback, dict):
            name = str(fallback.get("publisher_name") or "").strip()
            if name:
                names.append(name)
    return ", ".join(names) if names else None


def _is_https_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def _cover(book: dict, generic_cover: str) -> str:
    for key in ("book_cover", "book_cover_public", "book_cover_small"):
        value = book.get(key)
        if isinstance(value, str):
            url = value.strip()
            if _is_https_url(url):
                return url
    return generic_cover


def _tags(book: dict) -> List[str]:
    tags = list()
    raw_tags = book.get("book_tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    for tag in raw_tags:
        if isinstance(tag, str):
            cleaned = tag.strip()
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    for category in book.get("categories") or []:
        if not isinstance(category, dict):
            continue
        value = category.get("category_hebrew_name") or category.get("category_name")
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    return tags


def _is_challenge(response) -> bool:
    text = (response.text or "").lstrip().lower()
    return (
        text.startswith("<!doctype html")
        or text.startswith("<html")
        or "captcha" in text
        or "cloudflare" in text
    )


class Psik(Metadata):
    __name__ = "Psik"
    __id__ = "psik"
    title_alone = True

    DESCRIPTION = "Psik"
    META_URL = "https://ebooks.psik.io"
    API_URL = "https://api-ebooks.psik.io/graphql"
    BOOK_URL = "https://ebooks.psik.io/book/{book_id}/{title}"

    MAX_RESULTS = 5
    REQUEST_GAP = 0.3
    TIMEOUT = (5, 20)
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
        "Content-Type": "application/json",
        "Origin": "https://ebooks.psik.io",
        "Referer": "https://ebooks.psik.io/",
    }

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        if not self.active:
            return []
        records = list()
        try:
            if not isinstance(query, str) or not query.strip():
                return []
            if isbn_from_query(query):
                # Psik's search API has no ISBN lookup; do not guess.
                return []
            book_ids = self._search_book_ids(query)
            for book_id in book_ids[: self.MAX_RESULTS]:
                time.sleep(self.REQUEST_GAP)
                match, blocked = self._fetch_record(book_id, generic_cover)
                if blocked:
                    break
                if match is not None:
                    records.append(match)
        except Exception as exc:
            log.warning("Psik search failed for %r: %s", query, exc)
        return records

    def _search_book_ids(self, query: str) -> List[str]:
        variables = {
            "IPuniversityID": -1,
            "queryParam": query,
            "all_metadata": True,
            "from_results": 0,
            "maxResults": self.MAX_RESULTS,
            "by": None,
            "subQueryParam": None,
            "yearFrom": None,
            "yearUntil": None,
            "filterAuthor": None,
            "filterPublisher": None,
            "filterCategory": None,
            "filterCollection": None,
            "filterJustAllowedCollections": False,
            "filterTag": None,
            "book_level": 2,
        }
        data, blocked = self._request("search_books", variables, SEARCH_QUERY)
        if blocked or not data:
            return []
        book_ids = extract_book_ids(data.get("search_books"), self.MAX_RESULTS)
        if not book_ids:
            log.info("No Psik results found for query: %s", query)
        return book_ids

    def _fetch_record(self, book_id: str, generic_cover: str):
        data, blocked = self._request(
            "Get_book_biblio_by_book_id", {"book_id": str(book_id)}, DETAIL_QUERY
        )
        if blocked:
            return None, True
        if not data:
            return None, False
        book = data.get("get_book_biblio_by_book_id")
        if not isinstance(book, dict):
            log.info("Psik detail missing for book_id %s", book_id)
            return None, False
        if str(book.get("book_id")) != str(book_id):
            log.info("Psik detail book_id mismatch: asked %s, got %s", book_id, book.get("book_id"))
            return None, False
        try:
            return self._to_record(book, generic_cover), False
        except Exception as exc:
            log.warning("Psik could not map book_id %s: %s", book_id, exc)
            return None, False

    def _request(self, operation: str, variables: dict, query: str):
        payload = {"operationName": operation, "variables": variables, "query": query}
        try:
            response = requests.post(
                self.API_URL, json=payload, headers=self.HEADERS, timeout=self.TIMEOUT
            )
        except Exception as exc:
            log.warning("Psik %s request failed: %s", operation, exc)
            return None, False
        if response.status_code in (403, 429):
            log.warning("Psik %s request blocked (HTTP %s)", operation, response.status_code)
            return None, True
        if response.status_code != 200:
            log.warning("Psik %s request returned HTTP %s", operation, response.status_code)
            return None, False
        try:
            body = response.json()
        except ValueError:
            blocked = _is_challenge(response)
            if blocked:
                log.warning("Psik %s returned a bot/WAF challenge", operation)
            else:
                log.warning("Psik %s returned a non-JSON response", operation)
            return None, blocked
        if not isinstance(body, dict):
            log.warning("Psik %s returned an unexpected response", operation)
            return None, False
        if body.get("errors"):
            log.info("Psik %s GraphQL errors: %s", operation, body.get("errors"))
            return None, False
        data = body.get("data")
        if not isinstance(data, dict):
            log.warning("Psik %s response had no data", operation)
            return None, False
        return data, False

    def _to_record(self, book: dict, generic_cover: str) -> MetaRecord:
        book_id = str(book.get("book_id") or "").strip()
        title = str(book.get("book_name") or "").strip()
        match = MetaRecord(
            id=book_id,
            title=title,
            authors=_clean_names(book.get("book_authors")),
            url=self.BOOK_URL.format(book_id=book_id, title=quote(title, safe="")),
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link=self.META_URL),
        )
        description = book.get("book_description")
        match.description = description.strip() if isinstance(description, str) else ""
        match.publisher = _publisher(book)
        match.publishedDate = parse_published_date(book.get("book_year"), book.get("release_date"))
        match.cover = _cover(book, generic_cover)
        match.tags = _tags(book)
        match.languages = ["Hebrew"]
        match.rating = 0
        identifiers = {"psik": book_id}
        isbn = valid_isbn(book.get("book_isbn"))
        if isbn:
            identifiers["isbn"] = isbn
        match.identifiers = identifiers
        match.series, match.series_index = parse_series(book.get("journal"), book.get("issue"))
        return match

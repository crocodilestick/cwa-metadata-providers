# SPDX-License-Identifier: GPL-3.0-or-later
"""Steimatzky: an Israeli online bookshop (https://www.steimatzky.co.il).

Searches the public catalog's book results and reads each book page for title,
authors, publisher, description, cover, publication year, ISBN, categories and
language. Based on dandman2/sfarim_steimatzky ('Sfarim Plugins',
https://github.com/dandman2/sfarim_steimatzky).
"""

import json
import re
import time
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import requests
from lxml import html

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query

log = logger.create()


class _Blocked(Exception):
    """The site refused the request or answered with a bot challenge."""


def valid_isbn(value) -> Optional[str]:
    """Return a normalized ISBN-10/13 only when the checksum is valid."""
    digits = re.sub(r"[\s-]", "", str(value or "")).upper()
    if re.fullmatch(r"97[89]\d{10}", digits):
        total = sum(int(ch) * (3 if position % 2 else 1) for position, ch in enumerate(digits))
        return digits if total % 10 == 0 else None
    if re.fullmatch(r"\d{9}[\dX]", digits):
        if set(digits) == {"0"}:
            return None
        total = sum(
            (10 - position) * (10 if ch == "X" else int(ch))
            for position, ch in enumerate(digits)
        )
        return digits if total % 11 == 0 else None
    return None


class Steimatzky(Metadata):
    __name__ = "Steimatzky"
    __id__ = "steimatzky"
    title_alone = True
    DESCRIPTION = "Steimatzky"
    BASE_URL = "https://www.steimatzky.co.il"
    META_URL = "https://www.steimatzky.co.il"
    SEARCH_URL = "https://www.steimatzky.co.il/catalogsearch/result/"
    MAX_RESULTS = 3
    # One detail request at a time, with a short pause between requests to the site.
    REQUEST_GAP = 0.3
    TIMEOUT = (5, 20)
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
    }
    LANGUAGES = {
        "עברית": ["Hebrew"],
        "אנגלית": ["English"],
        "ערבית": ["Arabic"],
        "רוסית": ["Russian"],
    }
    CHALLENGE_MARKERS = (
        "Just a moment...",
        "Attention Required!",
        "cf-chl-",
        "challenge-platform",
        "Access Denied",
    )

    def __init__(self):
        super().__init__()
        self._last_request_at = None

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        try:
            if (
                not getattr(self, "active", True)
                or not isinstance(query, str)
                or not query.strip()
            ):
                return []
            # The catalog's search does not reliably resolve ISBNs; the book pages
            # also rarely expose an ISBN to verify a match against.
            if isbn_from_query(query):
                log.info("Steimatzky does not support ISBN-only search: %s", query)
                return []
            candidates = self._search_candidates(query)
            if not candidates:
                log.info("No Steimatzky results found for query: %s", query)
                return []
            return self._fetch_records(candidates[: self.MAX_RESULTS], generic_cover)
        except _Blocked as exc:
            log.warning("Steimatzky refused or challenged the search request: %s", exc)
            return []
        except Exception:
            log.exception("Steimatzky metadata search failed for query: %s", query)
            return []

    def _search_candidates(self, query: str) -> List[dict]:
        response = self._get(self.SEARCH_URL, params={"q": query})
        return self._parse_search_html(response.content)

    def _fetch_records(self, candidates: List[dict], generic_cover: str) -> List[MetaRecord]:
        records = []
        for candidate in candidates:
            sku = candidate["id"]
            try:
                record = self._fetch_detail(sku, generic_cover)
            except _Blocked as exc:
                log.warning("Steimatzky refused or challenged detail request for %s: %s", sku, exc)
                break
            except Exception:
                log.exception("Could not parse Steimatzky candidate %s", sku)
                continue
            if record:
                records.append(record)
        return records

    def _fetch_detail(self, sku: str, generic_cover: str) -> Optional[MetaRecord]:
        if not re.fullmatch(r"[0-9]+", sku):
            return None
        response = self._get(f"{self.BASE_URL}/{sku}")
        book = self._parse_detail_html(response.content, sku)
        if book is None:
            log.info("Steimatzky page did not identify SKU %s as a book", sku)
            return None
        match = MetaRecord(
            id=sku,
            title=book["title"],
            authors=book["authors"],
            url=f"{self.BASE_URL}/{sku}",
            source=MetaSourceInfo(
                id=self.__id__,
                description=self.DESCRIPTION,
                link=self.META_URL,
            ),
        )
        match.cover = book["cover"] or generic_cover
        match.description = book["comments"]
        match.publisher = book["publisher"] or None
        match.publishedDate = f"{book['year']}-01-01" if book["year"] else None
        match.rating = 0
        match.languages = book["languages"]
        match.tags = book["tags"]
        match.identifiers = {"steimatzky": sku}
        if book["isbn"]:
            match.identifiers["isbn"] = book["isbn"]
        match.series = None
        return match

    def _get(self, url: str, params: Optional[dict] = None) -> requests.Response:
        if self._last_request_at is not None:
            delay = self.REQUEST_GAP - (time.monotonic() - self._last_request_at)
            if delay > 0:
                time.sleep(delay)
        try:
            response = requests.get(
                url, params=params, headers=self.HEADERS, timeout=self.TIMEOUT
            )
        finally:
            self._last_request_at = time.monotonic()
        if self._is_blocked(response):
            raise _Blocked(f"HTTP {response.status_code}")
        response.raise_for_status()
        return response

    @classmethod
    def _is_blocked(cls, response: requests.Response) -> bool:
        if response.status_code in (403, 429):
            return True
        if response.headers.get("cf-mitigated", "").lower() == "challenge":
            return True
        sample = response.content[:20000].decode("utf-8", "ignore")
        return any(marker in sample for marker in cls.CHALLENGE_MARKERS)

    @staticmethod
    def _text(node) -> str:
        return " ".join(" ".join(node.itertext()).split())

    @staticmethod
    def _by_class(root, name: str) -> list:
        return root.xpath(
            './/*[contains(concat(" ", normalize-space(@class), " "), $name)]',
            name=" " + name + " ",
        )

    @staticmethod
    def _names(value) -> List[str]:
        """Read structured author lists without guessing splits inside Hebrew names."""
        if isinstance(value, list):
            result = []
            for item in value:
                for name in Steimatzky._names(item):
                    if name not in result:
                        result.append(name)
            return result
        if isinstance(value, dict):
            return Steimatzky._names(value.get("name", ""))
        if isinstance(value, str) and value.strip():
            return [" ".join(value.split())]
        return []

    @staticmethod
    def _book_id(url: Optional[str]) -> Optional[str]:
        if not url:
            return None
        parts = urlsplit(urljoin(Steimatzky.BASE_URL, url))
        if parts.scheme != "https" or parts.netloc.lower() not in (
            "steimatzky.co.il",
            "www.steimatzky.co.il",
        ):
            return None
        path = parts.path.strip("/")
        return path if re.fullmatch(r"[0-9]+", path) else None

    @staticmethod
    def _image_url(value) -> Optional[str]:
        if not isinstance(value, str):
            return None
        url = urljoin(Steimatzky.BASE_URL, value)
        parts = urlsplit(url)
        if (
            parts.scheme == "https"
            and parts.netloc.lower() in ("steimatzky.co.il", "www.steimatzky.co.il")
            and parts.path.startswith("/pub/media/catalog/product/")
            and "/placeholder/" not in parts.path
        ):
            return url
        return None

    def _parse_search_html(self, data: bytes) -> List[dict]:
        root = html.fromstring(data, parser=html.HTMLParser(encoding="utf-8"))
        results = []
        seen = set()
        for card in self._by_class(root, "product-item"):
            flags = self._by_class(card, "product-is_book")
            if not flags or self._text(flags[0]) != "1":
                continue
            title_nodes = self._by_class(card, "product-category-name") or self._by_class(
                card, "product-name"
            )
            if not title_nodes:
                continue
            title_node = title_nodes[0]
            title = self._text(title_node)
            links = title_node.xpath(".//a/@href")
            ident = self._book_id(links[0]) if links else None
            if not ident or ident in seen or not title:
                continue
            seen.add(ident)
            author_nodes = self._by_class(card, "author")
            authors = self._names(self._text(author_nodes[0])) if author_nodes else []
            results.append({"id": ident, "title": title, "authors": authors})
        return results

    @staticmethod
    def _structured_books(root):
        """Read Book JSON-LD, tolerating unrelated or malformed structured data."""
        def visit(value):
            if isinstance(value, list):
                for item in value:
                    yield from visit(item)
            elif isinstance(value, dict):
                kinds = value.get("@type", [])
                kinds = [kinds] if isinstance(kinds, str) else kinds
                if "book" in [kind.lower() for kind in kinds if isinstance(kind, str)]:
                    yield value
                yield from visit(value.get("@graph", []))

        for script in root.xpath('//script[@type="application/ld+json"]/text()'):
            try:
                yield from visit(json.loads(script))
            except (ValueError, TypeError):
                continue

    @classmethod
    def _cover_url(cls, root, metadata: dict) -> str:
        """Prefer the main gallery image's explicit full URL, never a back cover."""
        for encoded in root.xpath("//*[@data-gallery-role]/@data-mage-init"):
            try:
                gallery = (
                    json.loads(encoded).get("Idus_Product/js/gallery", {}).get("data", [])
                )
                images = [
                    item
                    for item in gallery
                    if isinstance(item, dict) and item.get("type", "image") == "image"
                ]
                if images:
                    main = next((item for item in images if item.get("isMain")), images[0])
                    for key in ("full", "img"):
                        url = cls._image_url(main.get(key))
                        if url:
                            return url
            except (ValueError, TypeError, AttributeError):
                continue
        # Older pages may only expose their catalog image, so retain that fallback.
        image = cls._image_url(metadata.get("image"))
        if image:
            return image
        for value in root.xpath('//meta[@property="og:image"]/@content'):
            image = cls._image_url(value)
            if image:
                return image
        return ""

    @classmethod
    def _parse_detail_html(cls, data: bytes, expected_id: str) -> Optional[dict]:
        root = html.fromstring(data, parser=html.HTMLParser(encoding="utf-8"))
        metadata = next(
            (
                entry
                for entry in cls._structured_books(root)
                if str(entry.get("sku", "")) == expected_id
            ),
            None,
        )
        if metadata is None:
            return None
        fields = {}
        for row in cls._by_class(root, "product-detail"):
            spans = row.xpath("./span")
            if len(spans) == 2 and "description" not in (row.get("class") or "").split():
                label = cls._text(spans[0]).rstrip(":").strip()
                fields[label] = cls._text(spans[1])
        headings = cls._by_class(root, "product-page-name")
        title = cls._text(headings[0]) if headings else metadata.get("name", "")
        if not isinstance(title, str) or not title.strip():
            return None
        descriptions = cls._by_class(root, "product-short-desc") + cls._by_class(
            root, "product-rest-desc"
        )
        comments = " ".join(cls._text(node) for node in descriptions).strip()
        year_text = (
            fields.get("שנת הוצאה", "")
            or fields.get("שנת פרסום", "")
            or metadata.get("datePublished", "")
        )
        year_match = re.fullmatch(
            r"([12][0-9]{3})(?:-\d{2}(?:-\d{2})?)?", str(year_text).strip()
        )
        publishers = cls._names(fields.get("הוצאה לאור") or metadata.get("publisher"))
        authors = cls._names(fields.get("מחבר/ת") or metadata.get("author"))
        tags = list(
            dict.fromkeys(fields[key] for key in ("תחום", "תת תחום") if fields.get(key))
        )
        language = fields.get("שפה", "").strip()
        raw_isbn = metadata.get("isbn") or fields.get("ISBN") or ""
        return {
            "id": expected_id,
            "title": title.strip(),
            "authors": authors,
            "publisher": ", ".join(publishers),
            "comments": comments,
            "tags": tags,
            "language": language,
            "languages": list(cls.LANGUAGES.get(language, [])),
            "year": int(year_match.group(1)) if year_match else None,
            "isbn": valid_isbn(raw_isbn) or "",
            "cover": cls._cover_url(root, metadata),
        }

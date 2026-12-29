# SPDX-License-Identifier: GPL-3.0-or-later
"""Kotar: Israeli Hebrew-language digital library catalogue (kotar.cet.ac.il).

Supplies titles, authors, publishers, publication years, descriptions, keywords and
covers from Kotar's public search and catalog pages. For the first candidate the
larger open front-cover preview is read from the public reader when available.

Based on dandman2/sfarim_kotar ('Sfarim Plugins', https://github.com/dandman2/sfarim_kotar).
"""

import re
import time
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import requests
from lxml import html

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query

log = logger.create()

BASE_URL = "https://kotar.cet.ac.il"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
}
CHALLENGE_MARKERS = (
    "cf-chl",
    "__cf_chl",
    "just a moment...",
    "attention required! | cloudflare",
    "<title>access denied",
    "captcha",
)


def _document(data):
    return html.fromstring(data.decode("utf-8-sig", errors="replace") if isinstance(data, bytes) else data)


def _text(nodes):
    return " ".join(" ".join(n.text_content() if hasattr(n, "text_content") else str(n) for n in nodes).split())


def _by_class(node, name):
    return node.xpath('.//*[contains(concat(" ", normalize-space(@class), " "), $c)]', c=" " + name + " ")


def _book_id(url):
    parsed = urlsplit(urljoin(BASE_URL, url))
    if parsed.hostname != "kotar.cet.ac.il":
        return None
    values = parse_qs(parsed.query).get("nBookID", [])
    return values[0] if values and re.fullmatch(r"[0-9]+", values[0]) else None


def _cover_url(url):
    if not url:
        return None
    parsed = urlsplit(urljoin(BASE_URL, url))
    if not parsed.hostname or not (parsed.hostname == "cet.ac.il" or parsed.hostname.endswith(".cet.ac.il")):
        return None
    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        return None
    return urlunsplit(("https", parsed.hostname, parsed.path, parsed.query, ""))


def _authors_from_text(value):
    return [part.strip() for part in re.split(r"\s*[;\n]\s*", value or "") if part.strip()]


def _publication_year(value):
    years = set(re.findall(r"(?<!\d)(?:1[5-9]\d{2}|20\d{2})(?!\d)", value or ""))
    return int(next(iter(years))) if len(years) == 1 else None


def _flatten_html(value):
    if not value:
        return ""
    try:
        fragment = html.fragment_fromstring(value, create_parent=True)
    except Exception:
        return " ".join(str(value).split())
    for br in fragment.xpath(".//br"):
        br.tail = " " + (br.tail or "")
    return " ".join(fragment.text_content().split())


def _parse_search(data):
    root = _document(data)
    books = {}
    for card in _by_class(root, "bookinfopanel"):
        title_nodes = _by_class(card, "bookName")
        links = title_nodes[0].xpath(".//a/@href") if title_nodes else []
        ident = _book_id(links[0]) if links else None
        title = _text(title_nodes)
        if not ident or not title:
            continue
        authors = _text(card.xpath('.//*[contains(@id,"lblBookAuthor")]'))
        images = [src for n in _by_class(card, "bookThumbnail") for src in n.xpath(".//img/@src")]
        books[ident] = {
            "id": ident,
            "title": title,
            "authors": _authors_from_text(authors),
            "year": _publication_year(_text(_by_class(card, "publishyear"))),
            "cover": _cover_url(images[0]) if images else None,
        }
    raw = data.decode("utf-8-sig", errors="replace") if isinstance(data, bytes) else data
    total = re.search(r"KotarSearch\.TotalBooks\s*=\s*(\d+)", raw)
    if not books and not (total and int(total.group(1)) == 0):
        raise ValueError("Kotar search HTML is unrecognized; no valid book cards or explicit zero result count.")
    return list(books.values())


def _parse_details(data, ident):
    root = _document(data)
    panels = [p for p in _by_class(root, "InfoBook") if p.xpath(".//h1")]
    if not panels:
        raise ValueError("Kotar book page is missing its catalog metadata panel.")
    panel = panels[0]
    links = panel.xpath(".//a[h1]/@href")
    if not links or _book_id(links[0]) != str(ident):
        raise ValueError("Kotar returned a different book identity.")
    fields = {}
    for div in panel.xpath("./div[b]"):
        label = _text(div.xpath("./b")).rstrip(":").strip()
        fields[label] = _text(div.xpath("./text()|./a"))
    description = root.xpath('//meta[@name="description"]/@content')
    synopsis = _flatten_html(description[0]) if description else ""
    images = [src for n in _by_class(root, "bookThumbnail") for src in n.xpath(".//img/@src")]
    publishers = [alt.strip() for alt in root.xpath('//img[contains(@src,"/publishers/")]/@alt') if alt and alt.strip()]
    return {
        "id": str(ident),
        "title": _text(panel.xpath(".//h1")),
        "authors": _authors_from_text(fields.get("מחבר", fields.get("מחברים", fields.get("עורך", "")))),
        "year": _publication_year(fields.get("שנת ההוצאה", "")),
        "publisher": ", ".join(dict.fromkeys(publishers)),
        "comments": synopsis,
        "tags": [s.strip() for s in fields.get("מילות מפתח", "").split(";") if s.strip()],
        "cover": _cover_url(images[0]) if images else None,
    }


def _preview_url(data, ident):
    source = data.decode("utf-8-sig", errors="replace") if isinstance(data, bytes) else data
    if not re.search(r"BV_Init\(\s*" + re.escape(str(ident)) + r"\s*,", source):
        return None
    first = re.search(r'var\s+oPagesInfo\s*=\s*\{\s*"pages"\s*:\s*\[\s*(\{[^}]+\})', source)
    if not first:
        return None
    record = first.group(1)
    if not re.search(r"'o'\s*:\s*true\b", record) or not re.search(r"'lbl'\s*:\s*'C1'", record):
        return None
    token = re.search(r"'gid'\s*:\s*'([0-9a-fA-F-]{36})'", record)
    version = re.search(r"'v'\s*:\s*(\d+)", record)
    template = re.search(r"var\s+BV_sOpenPageUrlFormat\s*=\s*'([^']+)'", source)
    cdn = re.search(r"var\s+BV_sPageBackgroundImageUrlFormat\s*=\s*'([^']+)'", source)
    quality = re.search(r"var\s+BV_nHighQualitySizeStepID\s*=\s*'?(\d+)'?", source)
    if not all((token, version, template, cdn, quality)):
        return None
    host = _cover_url(cdn.group(1))
    if not host or not 0 <= int(quality.group(1)) <= 8:
        return None
    result = template.group(1).replace("{CDN}", "https://" + urlsplit(host).hostname)
    result = result.replace("{gPageToken}", token.group(1)).replace("{nVersion}", version.group(1))
    result = result.replace("{nStep}", str(int(quality.group(1)) + 1))
    return _cover_url(result) if "{" not in result else None


class _KotarFetcher:
    """Single-attempt HTTP client that paces requests and stops on blocking responses."""

    def __init__(self, deadline: Optional[float] = None):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.delay = Kotar.REQUEST_DELAY
        self.deadline = deadline
        self.stopped = False
        self._last_request = None

    def close(self):
        self.session.close()

    def get(self, url: str, params: Optional[Dict[str, str]] = None) -> Optional[requests.Response]:
        if self.stopped:
            return None
        if self.deadline is not None and time.monotonic() >= self.deadline:
            log.warning("Kotar search time budget exceeded; stopping requests")
            self.stopped = True
            return None
        if self._last_request is not None and self.delay:
            remaining = self.delay - (time.monotonic() - self._last_request)
            if remaining > 0:
                time.sleep(remaining)
        try:
            response = self.session.get(url, params=params, timeout=(5, 20))
        except requests.RequestException as exc:
            log.warning("Kotar request failed for %s: %s", url, exc)
            self._last_request = time.monotonic()
            return None
        self._last_request = time.monotonic()
        if response.status_code in (403, 429):
            log.warning("Kotar returned HTTP %s for %s; stopping without retrying", response.status_code, url)
            self.stopped = True
            return None
        if response.status_code != 200:
            log.info("Kotar returned HTTP %s for %s", response.status_code, url)
            return None
        if self._is_challenge(response):
            log.warning("Kotar returned a bot challenge for %s; stopping without retrying", url)
            self.stopped = True
            return None
        return response

    @staticmethod
    def _is_challenge(response: requests.Response) -> bool:
        try:
            text = response.text[:4000].lower()
        except Exception:
            return False
        return any(marker in text for marker in CHALLENGE_MARKERS)


class Kotar(Metadata):
    __name__ = "Kotar"
    __id__ = "kotar"
    title_alone = True

    DESCRIPTION = "Kotar"
    META_URL = "https://kotar.cet.ac.il"
    SEARCH_URL = "https://kotar.cet.ac.il/KotarApp/Search.aspx"
    DETAIL_URL = "https://kotar.cet.ac.il/KotarApp/Index/Book.aspx"
    VIEWER_URL = "https://kotar.cet.ac.il/KotarApp/Viewer.aspx"
    MAX_RESULTS = 5
    REQUEST_DELAY = 0.3
    MAX_SEARCH_SECONDS = 45

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query or not query.strip():
            return []
        if isbn_from_query(query):
            log.info("Kotar does not support ISBN-only search; ignoring query: %s", query)
            return []
        fetcher = _KotarFetcher(deadline=time.monotonic() + self.MAX_SEARCH_SECONDS)
        try:
            response = fetcher.get(
                self.SEARCH_URL,
                params={
                    "bAdvanced": "true",
                    "nAdvType": "title",
                    "sSearchText": query,
                    "p": "0",
                },
            )
            if response is None:
                return []
            try:
                candidates = _parse_search(response.content)
            except ValueError as exc:
                log.warning("Kotar search page not recognized for %r: %s", query, exc)
                return []
            if not candidates:
                log.info("No Kotar results found for query: %s", query)
                return []
            candidates = candidates[: self.MAX_RESULTS]
            first_id = candidates[0]["id"]
            records = []
            for candidate in candidates:
                if fetcher.stopped:
                    break
                record = self._fetch_record(
                    fetcher, candidate, generic_cover, candidate["id"] == first_id
                )
                if record is not None:
                    records.append(record)
            return records
        except Exception:
            log.exception("Kotar search failed for query: %s", query)
            return []
        finally:
            fetcher.close()

    def _fetch_record(self, fetcher, candidate, generic_cover, with_preview):
        ident = candidate["id"]
        response = fetcher.get(self.DETAIL_URL, params={"nBookID": ident})
        if response is None:
            return None
        try:
            details = _parse_details(response.content, ident)
        except ValueError as exc:
            log.warning("Skipping Kotar candidate %s: %s", ident, exc)
            return None
        except Exception:
            log.exception("Could not parse Kotar candidate %s", ident)
            return None
        if not details["title"]:
            log.warning("Skipping Kotar candidate %s: missing title", ident)
            return None
        cover = details["cover"] or candidate.get("cover") or generic_cover
        if with_preview:
            preview = self._fetch_preview(fetcher, ident)
            if preview:
                cover = preview
        return self._build_record(ident, details, cover, generic_cover)

    def _fetch_preview(self, fetcher, ident):
        response = fetcher.get(self.VIEWER_URL, params={"nBookID": ident})
        if response is None:
            return None
        try:
            preview = _preview_url(response.content, ident)
        except Exception:
            log.exception("Could not parse Kotar viewer page for %s; keeping thumbnail", ident)
            return None
        if not preview:
            log.info("Kotar viewer for %s has no open front-cover preview; keeping thumbnail", ident)
        return preview

    def _build_record(self, ident, details, cover, generic_cover):
        return MetaRecord(
            id=str(ident),
            title=details["title"],
            authors=details["authors"],
            url=f"{self.DETAIL_URL}?nBookID={ident}",
            source=MetaSourceInfo(id=self.__id__, description=self.DESCRIPTION, link=self.META_URL),
            cover=cover or generic_cover,
            description=details["comments"],
            publisher=details["publisher"],
            publishedDate=f"{details['year']}-01-01" if details["year"] else None,
            rating=0,
            languages=["Hebrew"],
            tags=details["tags"],
            identifiers={"kotar": str(ident)},
        )

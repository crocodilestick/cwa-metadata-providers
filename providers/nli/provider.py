# SPDX-License-Identifier: GPL-3.0-or-later
"""National Library of Israel (NLI): the National Library of Israel catalogue.

Searches the Israel Union Catalogue (ULI) through the public Ex Libris Primo VE
discovery API that NLI's own search interface calls. The pnxs search response
already carries the full pnx record, so one search request supplies titles,
authors, publishers, descriptions, publication dates, ISBNs, languages,
subjects/genres, and series. For covers, each returned record's checksum-valid
ISBNs are checked in order against the Syndetics URL the Primo UI uses (at most
four ISBNs per record, eight probes per search, paced at least 0.3 s apart,
with a small cache and no retries); the first URL that returns an image is used
and otherwise the generic cover is kept.

Written from scratch for Calibre-Web Automated (CWA) from NLI's public Primo VE
discovery API; no prior Calibre plugin exists for NLI. See the library's page at
https://www.nli.org.il/en/at-your-service/who-we-are
"""

import re
import time
from typing import List, Optional, Tuple

import requests

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import language_names

log = logger.create()

META_URL = "https://www.nli.org.il"
SEARCH_URL = "https://nli.primo.exlibrisgroup.com/primaws/rest/pub/pnxs"
RECORD_URL = (
    "https://nli.primo.exlibrisgroup.com/discovery/fulldisplay"
    "?docid=alma{mmsid}&context=L&vid=972NNL_ULI_C:MAIN&lang=en"
)
COVER_URL = (
    "https://proxy-eu.hosted.exlibrisgroup.com/exl_rewrite/syndetics.com/index.php"
    "?client=primo&isbn={isbn}/lc.jpg"
)

MAX_ISBN_PROBES_PER_RECORD = 4
MAX_COVER_PROBES = 8
COVER_PROBE_INTERVAL = 0.3
COVER_CACHE_LIMIT = 256
_COVER_CACHE = {}
_last_cover_probe_at = None
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
    "Accept": "application/json",
}
# The query parameters the Primo VE discovery UI sends for the ULI view.
SEARCH_PARAMS = {
    "acTriggered": "false",
    "blendFacetsSeparately": "false",
    "citationTrailFilterByAvailability": "true",
    "disableCache": "false",
    "getMore": "0",
    "inst": "972NNL_ULI_C",
    "isCDSearch": "false",
    "lang": "en",
    "limit": "10",
    "newspapersActive": "false",
    "newspapersSearch": "false",
    "offset": "0",
    "otbRanking": "false",
    "pcAvailability": "true",
    "rapido": "false",
    "refEntryActive": "false",
    "rtaLinks": "true",
    "scope": "ULIC",
    "searchInFulltextUserSelection": "true",
    "skipDelivery": "Y",
    "sort": "rank",
    "tab": "ULIC_slot",
    "vid": "972NNL_ULI_C:MAIN",
}
YEAR_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
SERIES_INDEX_RE = re.compile(r";\s*(\d+)\.\s*$")
ROLE_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s+)(?:"
    r"author|editor|translator|compiler|contributor|creator|illustrator|photographer|"
    r"מחבר|מחברת|מתרגם|מתרגמת|עורך|עורכת|מאייר|מאיירת|מלקט|מלקטת|יוצר|יוצרת"
    r")\.?\s*$",
    re.IGNORECASE,
)


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _before_search_form(value) -> str:
    """Drop Primo's "$$Q..." search form from a display field."""
    text = str(value or "")
    if "$$Q" in text:
        text = text.split("$$Q", 1)[0]
    return text.strip()


def normalize_isbn(value) -> str:
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def is_valid_isbn(value) -> bool:
    isbn = normalize_isbn(value)
    if re.fullmatch(r"\d{9}[\dX]", isbn):
        total = sum((10 - position) * (10 if char == "X" else int(char)) for position, char in enumerate(isbn))
        return total % 11 == 0
    if re.fullmatch(r"97[89]\d{10}", isbn):
        total = sum(int(char) * (3 if position % 2 else 1) for position, char in enumerate(isbn[:12]))
        return (10 - total % 10) % 10 == int(isbn[12])
    return False


def _mmsid(pnx: dict) -> str:
    control = pnx.get("control") or {}
    display = pnx.get("display") or {}
    for values in (
        _as_list(control.get("sourcerecordid")),
        _as_list(display.get("mms")),
        _as_list(control.get("recordid")),
    ):
        for value in values:
            text = str(value or "").strip()
            if text.startswith("alma"):
                text = text[4:]
            if text:
                return text
    return ""


def _authors(pnx: dict) -> List[str]:
    display = pnx.get("display") or {}
    addata = pnx.get("addata") or {}
    authors = [str(value).strip() for value in _as_list(addata.get("au")) if str(value or "").strip()]
    if authors:
        return authors
    fallback = []
    for value in _as_list(display.get("creator")):
        name = ROLE_SUFFIX_RE.sub("", _before_search_form(value)).strip()
        if name:
            fallback.append(name)
    return fallback


def _publisher(pnx: dict) -> Optional[str]:
    display = pnx.get("display") or {}
    addata = pnx.get("addata") or {}
    publishers = [str(value).strip() for value in _as_list(addata.get("pub")) if str(value or "").strip()]
    if publishers:
        return ", ".join(publishers)
    for value in _as_list(display.get("publisher")):
        text = str(value or "").strip()
        if text:
            return text
    return None


def _description(pnx: dict) -> str:
    display = pnx.get("display") or {}
    addata = pnx.get("addata") or {}
    descriptions = []
    for value in _as_list(display.get("description")):
        text = str(value or "").strip()
        if text and text not in descriptions:
            descriptions.append(text)
    if descriptions:
        return "\n\n".join(descriptions)
    for value in _as_list(addata.get("abstract")):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _years(values) -> set:
    years = set()
    for value in _as_list(values):
        years.update(YEAR_RE.findall(str(value or "")))
    return years


def _published_date(pnx: dict) -> Optional[str]:
    display = pnx.get("display") or {}
    addata = pnx.get("addata") or {}
    years = _years(addata.get("date"))
    if not years:
        years = _years(display.get("creationdate"))
    if len(years) == 1:
        return f"{next(iter(years))}-01-01"
    return None


def isbn_candidates(pnx: dict) -> List[str]:
    addata = pnx.get("addata") or {}
    candidates = []
    for value in _as_list(addata.get("isbn")):
        isbn = normalize_isbn(value)
        if not is_valid_isbn(isbn) or isbn in candidates:
            continue
        candidates.append(isbn)
        if len(candidates) >= MAX_ISBN_PROBES_PER_RECORD:
            break
    return candidates


def _isbn(pnx: dict) -> str:
    candidates = isbn_candidates(pnx)
    return candidates[0] if candidates else ""


def _languages(pnx: dict, locale: str) -> List[str]:
    display = pnx.get("display") or {}
    codes = []
    for value in _as_list(display.get("language")):
        for code in str(value or "").split(";"):
            code = code.strip().lower()
            if code:
                codes.append(code)
    return language_names(codes, locale)


def _tags(pnx: dict) -> List[str]:
    display = pnx.get("display") or {}
    tags = []
    for field in ("subject", "genre"):
        for value in _as_list(display.get(field)):
            text = _before_search_form(value)
            if text and text not in tags:
                tags.append(text)
    return tags


def _series(pnx: dict) -> Tuple[Optional[str], int]:
    display = pnx.get("display") or {}
    addata = pnx.get("addata") or {}
    series = None
    for value in _as_list(addata.get("seriestitle")):
        text = str(value or "").strip()
        if text:
            series = text
            break
    if not series:
        for value in _as_list(display.get("series")):
            text = _before_search_form(value)
            if text:
                series = text
                break
    numbers = set()
    for value in _as_list(display.get("series")):
        match = SERIES_INDEX_RE.search(_before_search_form(value))
        if match:
            numbers.add(int(match.group(1)))
    series_index = next(iter(numbers)) if len(numbers) == 1 else 0
    return series, series_index


def _store_cover_result(isbn: str, available: bool) -> None:
    if isbn not in _COVER_CACHE and len(_COVER_CACHE) >= COVER_CACHE_LIMIT:
        _COVER_CACHE.pop(next(iter(_COVER_CACHE)), None)
    _COVER_CACHE[isbn] = available


def _pace_cover_probe() -> None:
    global _last_cover_probe_at
    if _last_cover_probe_at is not None:
        wait = COVER_PROBE_INTERVAL - (time.monotonic() - _last_cover_probe_at)
        if wait > 0:
            time.sleep(wait)
    _last_cover_probe_at = time.monotonic()


def _probe_cover(isbn: str) -> str:
    """Check one Syndetics cover URL without downloading the image."""
    url = COVER_URL.format(isbn=isbn)
    _pace_cover_probe()
    try:
        response = requests.get(
            url,
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=(5, 20),
            stream=True,
        )
    except Exception as exc:
        log.debug("NLI cover probe failed for ISBN %s: %s", isbn, exc)
        return "error"
    try:
        status = response.status_code
        content_type = str(response.headers.get("Content-Type") or "").strip().lower()
        if status in (403, 429):
            log.warning("NLI cover probe blocked with HTTP %s for ISBN %s", status, isbn)
            return "blocked"
        if status == 200:
            if content_type.startswith("image/"):
                _store_cover_result(isbn, True)
                return "hit"
            _store_cover_result(isbn, False)
            return "miss"
        log.debug("NLI cover probe for ISBN %s returned HTTP %s", isbn, status)
        return "error"
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def resolve_covers(records: List[MetaRecord], candidate_lists: List[List[str]], generic_cover: str) -> None:
    probes_used = 0
    blocked = False
    for record, candidates in zip(records, candidate_lists):
        record.cover = generic_cover
        if blocked or probes_used >= MAX_COVER_PROBES:
            continue
        for isbn in candidates:
            if isbn in _COVER_CACHE:
                if _COVER_CACHE[isbn]:
                    record.cover = COVER_URL.format(isbn=isbn)
                    break
                continue
            if probes_used >= MAX_COVER_PROBES:
                break
            probes_used += 1
            outcome = _probe_cover(isbn)
            if outcome == "blocked":
                blocked = True
                break
            if outcome == "hit":
                record.cover = COVER_URL.format(isbn=isbn)
                break


def parse_doc(doc, generic_cover: str, locale: str, source: MetaSourceInfo) -> Optional[MetaRecord]:
    if not isinstance(doc, dict):
        return None
    pnx = doc.get("pnx")
    if not isinstance(pnx, dict):
        return None
    display = pnx.get("display")
    if not isinstance(display, dict):
        return None
    types = [str(value).strip().lower() for value in _as_list(display.get("type"))]
    if "books" not in types:
        return None
    mmsid = _mmsid(pnx)
    titles = _as_list(display.get("title"))
    title = str(titles[0]).strip() if titles else ""
    if not mmsid or not title:
        return None
    isbn = _isbn(pnx)
    identifiers = {"nli": mmsid}
    if isbn:
        identifiers["isbn"] = isbn
    match = MetaRecord(
        id=mmsid,
        title=title,
        authors=_authors(pnx),
        url=RECORD_URL.format(mmsid=mmsid),
        source=source,
        cover=generic_cover,
        description=_description(pnx),
        publisher=_publisher(pnx),
        publishedDate=_published_date(pnx),
        rating=0,
        languages=_languages(pnx, locale),
        tags=_tags(pnx),
        identifiers=identifiers,
    )
    match.series, match.series_index = _series(pnx)
    return match


class Nli(Metadata):
    __name__ = "National Library of Israel"
    __id__ = "nli"
    MAX_RESULTS = 5
    MAX_ISBN_PROBES_PER_RECORD = 4
    MAX_COVER_PROBES = 8
    title_alone = True

    def search(self, query: str, generic_cover: str = "", locale: str = "en") -> Optional[List[MetaRecord]]:
        if not self.active or not query or not str(query).strip():
            return []
        try:
            params = dict(SEARCH_PARAMS)
            params["q"] = f"any,contains,{query}"
            response = requests.get(SEARCH_URL, params=params, headers=HEADERS, timeout=(5, 20))
            if response.status_code in (403, 429):
                log.warning("NLI search blocked with HTTP %s", response.status_code)
                return []
            if response.status_code != 200:
                log.warning("NLI search failed with HTTP %s", response.status_code)
                return []
            try:
                data = response.json()
            except ValueError:
                log.warning("NLI search returned a non-JSON response")
                return []
            if not isinstance(data, dict) or not isinstance(data.get("docs"), list):
                log.warning("NLI search returned an unexpected response")
                return []
            source = MetaSourceInfo(id=self.__id__, description=self.__name__, link=META_URL)
            records = []
            candidate_lists = []
            for doc in data["docs"]:
                if len(records) >= self.MAX_RESULTS:
                    break
                try:
                    match = parse_doc(doc, generic_cover, locale, source)
                except Exception as exc:
                    log.debug("NLI: skipping malformed record: %s", exc)
                    continue
                if match is not None:
                    records.append(match)
                    pnx = doc.get("pnx") if isinstance(doc, dict) else None
                    candidate_lists.append(isbn_candidates(pnx) if isinstance(pnx, dict) else [])
            if records:
                resolve_covers(records, candidate_lists, generic_cover)
            if not records:
                log.info("No NLI results found for query: %s", query)
            return records
        except Exception as exc:
            log.warning("NLI search failed for %s: %s", query, exc)
            return []

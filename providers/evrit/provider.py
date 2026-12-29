# SPDX-License-Identifier: GPL-3.0-or-later
"""Evrit: Israeli e-book store metadata provider.

Searches Evrit's public JSON API and maps product details to CWA metadata
records: titles, authors, descriptions, covers, publishers, publication dates,
ratings, tags and series.

Based on yoavp13/calibre-evrit-plugin (GPLv3, https://github.com/yoavp13/calibre-evrit-plugin), a fork of HebrewReader's original Evrit plugin (MobileRead thread 351377), and dandman2/sfarim_evrit (https://github.com/dandman2/sfarim_evrit).
"""

import concurrent.futures
import re
import threading
import time
import uuid
from typing import List, Optional

import requests

from cps import logger
from cps.services.Metadata import MetaRecord, MetaSourceInfo, Metadata
from cps.services.bookshop_metadata import isbn_from_query

log = logger.create()

BASE_URL = "https://www.e-vrit.co.il"
META_URL = "https://www.e-vrit.co.il"
SEARCH_URL = f"{BASE_URL}/api/search"
PRODUCT_URL = f"{BASE_URL}/api/product/{{}}"
EXTRA_URL = f"{BASE_URL}/api/product/extra/{{}}"
COVER_URL = "https://images.e-vrit.co.il/cdn-cgi/image/width=1200,format=auto,quality=85/{}"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
TIMEOUT = (5, 20)
BLOCKED_STATUSES = {403, 429}
WAF_MARKERS = (
    "just a moment",
    "cf-chl",
    "challenge-platform",
    "captcha",
    "access denied",
    "request blocked",
)
DETAIL_TIMEOUT = 25


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def _is_waf_challenge(response: requests.Response) -> bool:
    content_type = (response.headers.get("Content-Type") or "").lower()
    if "json" in content_type:
        return False
    if "html" in content_type:
        return True
    text = (response.text or "")[:4096].lower()
    return any(marker in text for marker in WAF_MARKERS)


def parse_publication_date(extra: dict) -> Optional[str]:
    """Build a YYYY-MM-DD date from Evrit's PublishYear/PublishMonth fields.

    Follows sfarim_evrit's validation: a valid PublishYear is 1..9999, an
    invalid PublishMonth becomes January, and a disagreement between
    PublishYear and a four-digit year in PublishDate leaves the year unknown.
    """
    raw_year = extra.get("PublishYear")
    years = set(re.findall(r"(?<!\d)\d{4}(?!\d)", str(extra.get("PublishDate") or "")))
    if raw_year not in (None, "", 0, "0", "0000"):
        if not str(raw_year).isdigit() or not 1 <= int(raw_year) <= 9999:
            return None
        years.add(str(int(raw_year)))
    years.discard("0000")
    if len(years) > 1:
        return None
    if not years:
        return None
    year = int(next(iter(years)))
    month = extra.get("PublishMonth") or 1
    if not str(month).isdigit() or not 1 <= int(month) <= 12:
        month = 1
    return f"{year:04d}-{int(month):02d}-01"


def _parse_rating(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return 0
    return rating if rating > 0 else 0


class Evrit(Metadata):
    __name__ = "Evrit"
    __id__ = "evrit"
    title_alone = True
    MAX_RESULTS = 3
    DETAIL_WORKERS = 2
    REQUEST_GAP = 0.3

    def __init__(self):
        super().__init__()
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/",
            "Cookie": f"iv_guest_cart={uuid.uuid4()}",
        })
        self._pace_lock = threading.Lock()
        self._last_request_at = None

    def _pace_request(self):
        """Space requests so consecutive starts are at least REQUEST_GAP apart."""
        with self._pace_lock:
            if self._last_request_at is not None:
                wait = self._last_request_at + self.REQUEST_GAP - time.monotonic()
                while wait > 0:
                    time.sleep(wait)
                    wait = self._last_request_at + self.REQUEST_GAP - time.monotonic()
            self._last_request_at = time.monotonic()
            return self._last_request_at

    def search(
        self, query: str, generic_cover: str = "", locale: str = "en"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query:
            return []
        try:
            query = query.strip()
            if not query:
                return []
            # Evrit's search API returns no products for ISBNs; skip the request.
            if isbn_from_query(query):
                log.info("Evrit does not support ISBN search: %s", query)
                return []
            stop = threading.Event()
            candidates = self._search_candidates(query, stop)
            if not candidates:
                log.info("No Evrit results found for query: %s", query)
                return []
            return self._fetch_records(candidates, generic_cover, stop)
        except Exception as exc:
            log.warning("Evrit search failed for query %s: %s", query, exc)
            return []

    def _search_candidates(self, query: str, stop: threading.Event) -> List[dict]:
        data = self._request_json(
            "POST",
            SEARCH_URL,
            stop=stop,
            json={"q": query, "p": 1, "filters": ["product"]},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        if data is None:
            return []
        results = data.get("results")
        group = results.get("product") if isinstance(results, dict) else None
        if not isinstance(group, dict) or not isinstance(group.get("r"), list):
            log.warning("Evrit search response is missing product results")
            return []
        candidates = []
        seen = set()
        for row in group["r"]:
            if len(candidates) >= Evrit.MAX_RESULTS:
                break
            item = row.get("pd") if isinstance(row, dict) else None
            if not isinstance(item, dict):
                continue
            product_id = item.get("productId")
            if not isinstance(product_id, int) or isinstance(product_id, bool) or product_id <= 0:
                log.warning("Evrit search result has an invalid product ID")
                continue
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                log.warning("Evrit search result %s is missing its title", product_id)
                continue
            if product_id in seen:
                continue
            seen.add(product_id)
            image = item.get("img")
            candidates.append({"id": product_id, "img": image if isinstance(image, str) else ""})
        return candidates

    def _fetch_records(
        self, candidates: List[dict], generic_cover: str, stop: threading.Event
    ) -> List[MetaRecord]:
        collected = {}
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=Evrit.DETAIL_WORKERS)
        try:
            futures = {
                executor.submit(self._fetch_record, candidate, generic_cover, stop): index
                for index, candidate in enumerate(candidates[: Evrit.MAX_RESULTS])
            }
            try:
                for future in concurrent.futures.as_completed(futures, timeout=DETAIL_TIMEOUT):
                    index = futures[future]
                    try:
                        record = future.result()
                    except Exception as exc:
                        log.warning("Evrit detail request failed: %s", exc)
                        continue
                    if record is not None:
                        collected[index] = record
            except concurrent.futures.TimeoutError:
                log.warning("Evrit detail requests timed out")
                stop.set()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return [collected[index] for index in sorted(collected)]

    def _fetch_record(
        self, candidate: dict, generic_cover: str, stop: threading.Event
    ) -> Optional[MetaRecord]:
        product_id = candidate["id"]
        try:
            product = self._request_json("GET", PRODUCT_URL.format(product_id), stop=stop)
            if product is None:
                return None
            if product.get("ProductID") != product_id:
                log.warning("Evrit returned another product for ID %s", product_id)
                return None
            title = product.get("ProductName")
            if not isinstance(title, str) or not title.strip():
                log.warning("Evrit product %s is missing its title", product_id)
                return None
            extra = {}
            try:
                extra_data = self._request_json("GET", EXTRA_URL.format(product_id), stop=stop)
                if extra_data is None:
                    extra = {}
                elif extra_data.get("ProductID") == product_id:
                    extra = extra_data
                else:
                    log.warning("Evrit extra details are for another product than ID %s", product_id)
            except Exception as exc:
                log.warning("Evrit extra details failed for %s: %s", product_id, exc)
                extra = {}
            return self._to_record(product, extra, candidate, generic_cover)
        except Exception as exc:
            log.warning("Evrit details failed for %s: %s", product_id, exc)
            return None

    def _to_record(
        self, product: dict, extra: dict, candidate: dict, generic_cover: str
    ) -> MetaRecord:
        product_id = product["ProductID"]
        title = product["ProductName"].strip()
        authors = []
        for author in _as_list(product.get("Authors")):
            name = author.get("Name") if isinstance(author, dict) else None
            if isinstance(name, str) and name.strip():
                authors.append(name.strip())
        publishers = []
        for publisher in _as_list(product.get("Publishers")):
            name = publisher.get("Name") if isinstance(publisher, dict) else None
            if isinstance(name, str) and name.strip():
                publishers.append(name.strip())

        description = extra.get("LongDescription")
        if not isinstance(description, str) or not description.strip():
            description = product.get("LongDescription")
        if not isinstance(description, str):
            description = ""

        cover_path = product.get("ProductImage")
        cover_path = cover_path.strip() if isinstance(cover_path, str) else ""
        if cover_path:
            cover_path = cover_path.lstrip("/")
        else:
            cover_path = candidate.get("img")
            cover_path = cover_path.strip() if isinstance(cover_path, str) else ""
            if "/image_" in cover_path:
                cover_path = cover_path.replace("/image_", "/")
            cover_path = cover_path.lstrip("/")
        cover = COVER_URL.format(cover_path) if cover_path else generic_cover

        tags = []
        for group in _as_list(product.get("CategoryList")) + _as_list(extra.get("ContentGroupList")):
            name = group.get("Name") if isinstance(group, dict) else None
            if isinstance(name, str):
                name = name.strip()
                if name and name not in tags:
                    tags.append(name)

        series = None
        series_index = 0
        related = _as_list(extra.get("RelatedSeries"))
        if related and isinstance(related[0], dict):
            name = related[0].get("ItemName")
            if isinstance(name, str) and name.strip():
                series = name.strip()

        return MetaRecord(
            id=str(product_id),
            title=title,
            authors=authors,
            url=f"{BASE_URL}/product/{product_id}",
            source=MetaSourceInfo(
                id=self.__id__,
                description=self.__name__,
                link=META_URL,
            ),
            cover=cover,
            description=description,
            publisher=", ".join(publishers),
            publishedDate=parse_publication_date(extra),
            rating=_parse_rating(product.get("AvgReviews")),
            languages=["Hebrew"],
            tags=tags,
            identifiers={self.__id__: str(product_id)},
            series=series,
            series_index=series_index,
        )

    def _request_json(
        self, method: str, url: str, stop: Optional[threading.Event] = None, **kwargs
    ) -> Optional[dict]:
        if stop is not None and stop.is_set():
            return None
        self._pace_request()
        if stop is not None and stop.is_set():
            return None
        try:
            # One attempt only; no retry adapters are configured on the session.
            response = self.session.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            log.warning("Evrit request failed for %s: %s", url, exc)
            return None
        if response.status_code in BLOCKED_STATUSES or _is_waf_challenge(response):
            log.warning("Evrit blocked the request (HTTP %s) for %s", response.status_code, url)
            if stop is not None:
                stop.set()
            return None
        if response.status_code != 200:
            log.warning("Evrit answered HTTP %s for %s", response.status_code, url)
            return None
        try:
            data = response.json()
        except ValueError as exc:
            log.warning("Evrit returned invalid JSON for %s: %s", url, exc)
            return None
        if not isinstance(data, dict):
            log.warning("Evrit returned unexpected JSON for %s", url)
            return None
        return data

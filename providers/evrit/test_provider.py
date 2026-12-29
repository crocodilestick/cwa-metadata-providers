import copy
import json
import re
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests

import provider as provider_module
from provider import (
    COVER_URL,
    EXTRA_URL,
    PRODUCT_URL,
    SEARCH_URL,
    Evrit,
    parse_publication_date,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


SEARCH_MOBY = fixture("search_moby_dick.json")
SEARCH_HARRY = fixture("search_harry_potter.json")
SEARCH_EMPTY = fixture("search_empty.json")
PRODUCT_373 = fixture("product_373.json")
EXTRA_373 = fixture("extra_373.json")
PRODUCT_9404 = fixture("product_9404.json")
EXTRA_9404 = fixture("extra_9404.json")


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def fake_clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(provider_module, "time", clock)
    return clock

PRODUCT_PATTERN = re.compile(re.escape(PRODUCT_URL.split("{}")[0]) + r"\d+$")
EXTRA_PATTERN = re.compile(re.escape(EXTRA_URL.split("{}")[0]) + r"\d+$")

ROW_373 = SEARCH_MOBY["results"]["product"]["r"][0]


def search_with_rows(*rows):
    return {"query": "q", "results": {"product": {"res": len(rows), "r": list(rows)}}}


def answer(requests_mock, search=None, products=None, extras=None):
    """Answer search/product/extra calls from canned payloads; missing products are 404."""
    products = products or {}
    extras = extras or {}
    requests_mock.post(
        SEARCH_URL,
        text=json.dumps(search if search is not None else SEARCH_EMPTY, ensure_ascii=False),
    )

    def canned(values):
        def respond(request, context):
            product_id = int(urlparse(request.url).path.rstrip("/").rsplit("/", 1)[-1])
            value = values.get(product_id)
            if value is None:
                context.status_code = 404
                return "{}"
            if isinstance(value, tuple):
                context.status_code, value = value
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            return str(value)

        return respond

    requests_mock.get(PRODUCT_PATTERN, text=canned(products))
    requests_mock.get(EXTRA_PATTERN, text=canned(extras))


def numbered_fixture(count):
    base_row = copy.deepcopy(ROW_373)
    rows = []
    products = {}
    extras = {}
    for product_id in range(1, count + 1):
        row = copy.deepcopy(base_row)
        row["pd"]["productId"] = product_id
        row["pd"]["title"] = f"ספר {product_id}"
        rows.append(row)
        products[product_id] = {
            **PRODUCT_373,
            "ProductID": product_id,
            "ProductName": f"ספר {product_id}",
        }
        extras[product_id] = {**EXTRA_373, "ProductID": product_id}
    return search_with_rows(*rows), products, extras


def test_provider_identity():
    provider = Evrit()
    assert provider.__id__ == "evrit"
    assert provider.__name__ == "Evrit"
    assert Evrit.title_alone is True
    assert Evrit.MAX_RESULTS == 3
    assert Evrit.DETAIL_WORKERS == 2
    assert Evrit.REQUEST_GAP == 0.3


def test_maps_moby_dick_fixture(requests_mock):
    answer(requests_mock, search=SEARCH_MOBY, products={373: PRODUCT_373}, extras={373: EXTRA_373})

    records = Evrit().search("מובי דיק הרמן מלוויל")

    assert [record.id for record in records] == ["373"]
    match = records[0]
    assert match.title == "מובי דיק"
    assert match.authors == ["הרמן מלוויל"]
    assert match.publisher == "ידיעות ספרים"
    assert match.description == EXTRA_373["LongDescription"]
    assert match.cover == (
        "https://images.e-vrit.co.il/cdn-cgi/image/width=1200,format=auto,quality=85/"
        "Images/Products/covers_2017/moby_dick_master.jpg"
    )
    assert match.publishedDate == "2009-01-01"
    assert match.rating == 4.4
    assert match.tags == ["פרוזה תרגום", "קלאסיקה", "זיקה לטבע", "ים 🌊"]
    assert match.series is None
    assert match.series_index == 0
    assert match.identifiers == {"evrit": "373"}
    assert match.url == "https://www.e-vrit.co.il/product/373"
    assert match.languages == ["Hebrew"]
    assert match.source.id == "evrit"
    assert match.source.description == "Evrit"
    assert match.source.link == "https://www.e-vrit.co.il"


def test_maps_series_book_fixture(requests_mock):
    answer(requests_mock, search=SEARCH_HARRY, products={9404: PRODUCT_9404}, extras={9404: EXTRA_9404})

    [match] = Evrit().search("הארי פוטר")

    assert match.id == "9404"
    assert match.title == "הארי פוטר ואבן החכמים (1)"
    assert match.authors == ["ג'יי. קיי. רולינג"]
    assert match.publisher == "ידיעות ספרים, ספרי עליית הגג"
    assert match.description == EXTRA_9404["LongDescription"]
    assert match.cover == COVER_URL.format(PRODUCT_9404["ProductImage"])
    assert match.publishedDate == "1999-01-01"
    assert match.rating == 5.0
    assert match.tags == ["מד\"ב ופנטזיה", "פנטזיה צעירה", "ספרים שעובדו לסרטים", "יתמות"]
    assert match.series == "סדרת הארי פוטר"
    assert match.series_index == 0
    assert match.identifiers == {"evrit": "9404"}
    assert match.url == "https://www.e-vrit.co.il/product/9404"


@pytest.mark.parametrize(
    "product",
    [
        None,
        (500, "server error"),
        (403, "Forbidden"),
        (429, "Too Many Requests"),
        "not json",
        "<html><title>Just a moment...</title></html>",
        {**PRODUCT_373, "ProductID": 999},
    ],
    ids=[
        "not-found",
        "http-error",
        "forbidden",
        "rate-limited",
        "invalid-json",
        "waf-challenge",
        "id-mismatch",
    ],
)
def test_candidate_is_skipped_when_product_details_fail(requests_mock, product):
    products = {} if product is None else {373: product}
    answer(requests_mock, search=search_with_rows(ROW_373), products=products, extras={373: EXTRA_373})

    assert Evrit().search("מובי דיק") == []
    assert [request for request in requests_mock.request_history if "/extra/" in request.url] == []


@pytest.mark.parametrize(
    "extra",
    [
        None,
        (500, "server error"),
        (429, "Too Many Requests"),
        "not json",
        {**EXTRA_373, "ProductID": 999},
    ],
    ids=["not-found", "http-error", "rate-limited", "invalid-json", "id-mismatch"],
)
def test_extra_failure_builds_product_only_record(requests_mock, extra):
    extras = {} if extra is None else {373: extra}
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: PRODUCT_373}, extras=extras)

    [match] = Evrit().search("מובי דיק")

    assert match.title == "מובי דיק"
    assert match.authors == ["הרמן מלוויל"]
    assert match.publisher == "ידיעות ספרים"
    assert match.description == PRODUCT_373["LongDescription"]
    assert match.cover == COVER_URL.format(PRODUCT_373["ProductImage"])
    assert match.publishedDate is None
    assert match.rating == 4.4
    assert match.tags == ["פרוזה תרגום"]
    assert match.series is None
    assert match.series_index == 0
    assert match.identifiers == {"evrit": "373"}


def test_extra_description_is_preferred_over_product(requests_mock):
    product = {**PRODUCT_373, "LongDescription": "<p>product</p>"}
    extra = {**EXTRA_373, "LongDescription": "<p>extra</p>"}
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: product}, extras={373: extra})

    [match] = Evrit().search("מובי דיק")

    assert match.description == "<p>extra</p>"


def test_blank_extra_description_falls_back_to_product(requests_mock):
    product = {**PRODUCT_373, "LongDescription": "<p>product</p>"}
    extra = {**EXTRA_373, "LongDescription": "   "}
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: product}, extras={373: extra})

    [match] = Evrit().search("מובי דיק")

    assert match.description == "<p>product</p>"


def test_cover_falls_back_to_cleaned_search_image(requests_mock):
    product = {**PRODUCT_373, "ProductImage": ""}
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: product}, extras={})

    [match] = Evrit().search("מובי דיק")

    assert match.cover == COVER_URL.format("Images/Products/covers_2017/moby_dick_master.jpg")


def test_cover_falls_back_to_generic_cover(requests_mock):
    row = copy.deepcopy(ROW_373)
    row["pd"]["img"] = ""
    product = {**PRODUCT_373, "ProductImage": ""}
    answer(requests_mock, search=search_with_rows(row), products={373: product}, extras={})

    [match] = Evrit().search("מובי דיק", generic_cover="generic.svg")

    assert match.cover == "generic.svg"


def test_author_names_are_not_split(requests_mock):
    product = copy.deepcopy(PRODUCT_373)
    product["Authors"][0]["Name"] = "מלוויל, הרמן "
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: product}, extras={373: EXTRA_373})

    [match] = Evrit().search("מובי דיק")

    assert match.authors == ["מלוויל, הרמן"]


@pytest.mark.parametrize(
    ("avg", "expected"),
    [(4.4, 4.4), (5, 5.0), (0, 0), (None, 0), (-1, 0), ("bad", 0)],
)
def test_rating_uses_positive_numeric_avg_reviews(requests_mock, avg, expected):
    product = {**PRODUCT_373, "AvgReviews": avg}
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: product}, extras={373: EXTRA_373})

    [match] = Evrit().search("מובי דיק")

    assert match.rating == expected


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"PublishYear": 2009, "PublishMonth": 7, "PublishDate": "2009"}, "2009-07-01"),
        ({"PublishYear": 2009, "PublishMonth": 13, "PublishDate": "2009"}, "2009-01-01"),
        ({"PublishYear": 2009, "PublishMonth": "abc", "PublishDate": "2009"}, "2009-01-01"),
        ({"PublishYear": 2009, "PublishDate": "2010"}, None),
        ({"PublishDate": "2010"}, "2010-01-01"),
        ({"PublishYear": 0, "PublishDate": "2010"}, "2010-01-01"),
        ({"PublishYear": 10000}, None),
        ({"PublishYear": "2009", "PublishMonth": "12"}, "2009-12-01"),
        ({}, None),
    ],
)
def test_parse_publication_date(extra, expected):
    assert parse_publication_date(extra) == expected


def test_zero_results_returns_empty_list(requests_mock):
    answer(requests_mock, search=SEARCH_EMPTY)

    assert Evrit().search("zzqqxx") == []
    assert requests_mock.call_count == 1


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.post(SEARCH_URL, exc=requests.ConnectionError("connection refused"))

    assert Evrit().search("מובי דיק") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize(
    "response",
    [
        {"status_code": 403, "text": "Forbidden"},
        {"status_code": 429, "text": "Too Many Requests"},
        {
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "text": "<html><title>Just a moment...</title></html>",
        },
    ],
    ids=["403", "429", "waf-challenge"],
)
def test_blocked_search_response_returns_empty_without_retry(requests_mock, response):
    requests_mock.post(SEARCH_URL, **response)

    assert Evrit().search("מובי דיק") == []
    assert requests_mock.call_count == 1


def test_search_without_product_results_returns_empty_list(requests_mock):
    answer(requests_mock, search={"query": "x", "results": {}})

    assert Evrit().search("x") == []


def test_isbn_query_returns_empty_without_requests(requests_mock):
    provider = Evrit()

    assert provider.search("9780142437230") == []
    assert provider.search("isbn: 978-0-14-243723-0") == []
    assert provider.search("0142437239") == []
    assert requests_mock.call_count == 0


def test_search_fetches_at_most_three_candidates(requests_mock):
    search, products, extras = numbered_fixture(7)
    answer(requests_mock, search=search, products=products, extras=extras)

    records = Evrit().search("ספר")

    assert [record.id for record in records] == ["1", "2", "3"]
    detail_requests = [request for request in requests_mock.request_history if request.method == "GET"]
    product_ids = {
        int(urlparse(request.url).path.rsplit("/", 1)[-1])
        for request in detail_requests
        if "/extra/" not in request.url
    }
    assert product_ids == {1, 2, 3}
    assert len([request for request in detail_requests if "/extra/" in request.url]) == 3


def test_detail_fetches_use_at_most_two_workers(requests_mock, monkeypatch):
    search, products, extras = numbered_fixture(3)
    answer(requests_mock, search=search, products=products, extras=extras)
    lock = threading.Lock()
    reached_workers = threading.Event()
    active = 0
    max_active = 0
    original = Evrit._fetch_record

    def tracked(self, candidate, generic_cover, stop):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            if active == Evrit.DETAIL_WORKERS:
                reached_workers.set()
        try:
            reached_workers.wait(timeout=1)
            return original(self, candidate, generic_cover, stop)
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(Evrit, "_fetch_record", tracked)

    records = Evrit().search("ספר")

    assert len(records) == 3
    assert max_active <= 2


def test_duplicate_search_candidates_are_fetched_once(requests_mock):
    answer(
        requests_mock,
        search=search_with_rows(ROW_373, ROW_373),
        products={373: PRODUCT_373},
        extras={373: EXTRA_373},
    )

    records = Evrit().search("מובי דיק")

    assert [record.id for record in records] == ["373"]
    assert len([request for request in requests_mock.request_history if request.method == "GET"]) == 2


def test_request_shape_and_headers(requests_mock):
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: PRODUCT_373}, extras={373: EXTRA_373})

    Evrit().search("  מובי דיק  ")

    search_request = requests_mock.request_history[0]
    assert search_request.method == "POST"
    assert search_request.url == SEARCH_URL
    assert json.loads(search_request.body) == {"q": "מובי דיק", "p": 1, "filters": ["product"]}
    assert search_request.headers["Origin"] == "https://www.e-vrit.co.il"
    assert search_request.headers["Referer"] == "https://www.e-vrit.co.il/"
    assert search_request.headers["Accept"] == "application/json, text/plain, */*"
    assert search_request.headers["Content-Type"] == "application/json; charset=utf-8"
    assert "Mozilla/5.0" in search_request.headers["User-Agent"]
    cookie = search_request.headers["Cookie"]
    assert cookie.startswith("iv_guest_cart=")
    uuid.UUID(cookie.split("=", 1)[1])
    assert search_request.timeout == (5, 20)

    detail_requests = requests_mock.request_history[1:]
    assert len(detail_requests) == 2
    for request in detail_requests:
        assert request.method == "GET"
        assert request.headers["Cookie"] == cookie
        assert request.headers["Origin"] == "https://www.e-vrit.co.il"
        assert request.headers["Referer"] == "https://www.e-vrit.co.il/"
        assert request.headers["User-Agent"] == search_request.headers["User-Agent"]
        assert request.timeout == (5, 20)


def test_inactive_provider_makes_no_requests(requests_mock):
    provider = Evrit()
    provider.set_status(False)

    assert provider.search("מובי דיק") == []
    assert requests_mock.call_count == 0


def test_empty_query_makes_no_requests(requests_mock):
    assert Evrit().search("   ") == []
    assert requests_mock.call_count == 0


def test_request_starts_are_paced_in_the_request_path(requests_mock, fake_clock, monkeypatch):
    answer(requests_mock, search=search_with_rows(ROW_373), products={373: PRODUCT_373}, extras={373: EXTRA_373})
    provider = Evrit()
    starts = []
    original_request = provider.session.request

    def recording_request(method, url, **kwargs):
        starts.append((fake_clock.monotonic(), url))
        return original_request(method, url, **kwargs)

    monkeypatch.setattr(provider.session, "request", recording_request)

    [match] = provider.search("מובי דיק")

    assert match.id == "373"
    assert [url for _, url in starts] == [
        SEARCH_URL,
        PRODUCT_URL.format(373),
        EXTRA_URL.format(373),
    ]
    gaps = [later - earlier for (earlier, _), (later, _) in zip(starts, starts[1:])]
    assert all(gap >= Evrit.REQUEST_GAP - 1e-9 for gap in gaps)
    positive_sleeps = [amount for amount in fake_clock.sleeps if amount > 1e-9]
    assert len(positive_sleeps) == 2
    assert all(amount == pytest.approx(Evrit.REQUEST_GAP) for amount in positive_sleeps)


def test_concurrent_detail_requests_are_paced(requests_mock, fake_clock, monkeypatch):
    search, products, extras = numbered_fixture(2)
    answer(requests_mock, search=search, products=products, extras=extras)
    provider = Evrit()
    starts = []
    lock = threading.Lock()
    original_pace = provider._pace_request

    def recording_pace():
        started_at = original_pace()
        with lock:
            starts.append(started_at)
        return started_at

    monkeypatch.setattr(provider, "_pace_request", recording_pace)

    records = provider.search("ספר")

    assert [record.id for record in records] == ["1", "2"]
    starts.sort()
    assert len(starts) == 5
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert all(gap >= Evrit.REQUEST_GAP - 1e-9 for gap in gaps)

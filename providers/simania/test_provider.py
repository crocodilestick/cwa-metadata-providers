import json
import re
import threading
import time
from pathlib import Path

import pytest
import requests

import provider

from provider import (
    Simania,
    book_id,
    clean_isbn,
    image_url,
    isbn13,
    isbn_matches,
    language_names,
    parse_details,
    parse_search,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def fast_pacing(monkeypatch):
    """Skip real pacing waits in tests; the pacing test supplies its own fake clock."""
    monkeypatch.setattr(provider, "_wait", lambda delay, stop=None: bool(stop and stop.is_set()))
    provider.PACE_GATE.reset()
    yield
    provider.PACE_GATE.reset()


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


# Captured 2026-12-29 from simania.co.il and trimmed (search.json keeps the first
# three books with their exact recorded keys; book_15183.html keeps the exact
# JSON-LD Book script inside a minimal HTML shell).
SEARCH = json.loads(fixture("search.json"))
EMPTY_SEARCH = json.loads(fixture("empty_search.json"))
BOOK_HTML = fixture("book_15183.html")


def answer_details(requests_mock, pages=None):
    """Serve recorded detail pages by item_id; other ids answer 404."""
    pages = pages or {}

    def details_response(request, context):
        ident = request.qs["item_id"][0]
        if ident not in pages:
            context.status_code = 404
            return ""
        return pages[ident]

    requests_mock.get(Simania.DETAILS_URL, text=details_response)


def search_payload(count):
    return {
        "success": True,
        "data": {
            "books": [
                {"BOOK_ID": i, "ID": i, "NAME": f"ספר {i}", "AUTHOR": "סופר"}
                for i in range(1, count + 1)
            ]
        },
    }


def test_search_maps_real_book_details(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    answer_details(requests_mock, {"15183": BOOK_HTML})

    [match] = Simania().search("מרגרט וייס")

    assert match.id == "15183"
    assert match.title == "דרקונים של ליל החורף"
    assert match.authors == ["מרגרט וייס", "טרייסי היקמן"]
    assert match.url == "https://simania.co.il/bookdetails.php?item_id=15183"
    assert match.source.id == "simania"
    assert match.source.description == "Simania"
    assert match.source.link == "https://simania.co.il"
    assert match.cover == "https://cdn.simania.co.il/bookimages/covers1/15183.jpg"
    assert match.description.startswith("רשומות רומח הדרקון היא אחת מסדרות הפנטסיה")
    assert match.description.endswith("מטרה משותפת.")
    assert "\n" not in match.description
    assert match.series == "רשומות רומח הדרקון"
    assert match.series_index == 2.0
    assert match.identifiers == {"simania": "15183", "isbn": "965401002X"}
    assert match.publisher == "אופוס"
    assert match.publishedDate == "1999-01-01"
    assert match.rating == 0
    assert match.languages == ["Hebrew"]
    assert match.tags == ["ספרות", "מדע בדיוני ופנטזיה"]
    assert Simania.title_alone is True

    search_request = requests_mock.request_history[0]
    assert search_request.path == "/api/search"
    assert search_request.qs == {"query": ["מרגרט וייס"], "page": ["1"]}
    assert search_request.headers["User-Agent"].startswith("Mozilla/5.0")

    detail_requests = [request for request in requests_mock.request_history
                       if request.path == "/bookdetails.php"]
    assert len(detail_requests) == 3
    assert {request.qs["item_id"][0] for request in detail_requests} == {"15182", "15183", "38488"}
    assert all(request.headers["User-Agent"].startswith("Mozilla/5.0") for request in detail_requests)


def test_invalid_isbn_is_dropped_and_untrusted_cover_falls_back(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    page = BOOK_HTML.replace('"isbn": "965401002X"', '"isbn": "9654010020"')
    page = page.replace(
        '"image": "https://cdn.simania.co.il/bookimages/covers1/15183.jpg"',
        '"image": "https://cdn.simania.co.il/bookimages/loadJpg.php?imageName=covers1/15183.jpg"',
    )
    answer_details(requests_mock, {"15183": page})

    [match] = Simania().search("מרגרט וייס", generic_cover="generic.svg")

    assert match.identifiers == {"simania": "15183"}
    assert match.cover == "generic.svg"


def test_mismatched_sku_is_rejected():
    page = BOOK_HTML.replace('"sku": "15183"', '"sku": "99999"')

    assert parse_details(page, "15183") is None


def test_mismatched_id_is_rejected(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    page = BOOK_HTML.replace(
        '"url": "https://simania.co.il/bookdetails.php?item_id=15183"',
        '"url": "https://simania.co.il/bookdetails.php?item_id=99999"',
    )
    answer_details(requests_mock, {"15183": page})

    assert Simania().search("מרגרט וייס") == []


def test_missing_year_and_cover_use_defaults(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    page = re.sub(r'^\s*"datePublished": "1999",\n', "", BOOK_HTML, flags=re.M)
    page = re.sub(r'^\s*"image": "https://cdn\.simania\.co\.il/[^"]+",\n', "", page, flags=re.M)
    answer_details(requests_mock, {"15183": page})

    [match] = Simania().search("מרגרט וייס", generic_cover="generic.svg")

    assert match.publishedDate is None
    assert match.cover == "generic.svg"


def test_search_without_results_returns_empty_list(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=EMPTY_SEARCH)

    assert Simania().search("zzqqxx nonexistent book") == []
    assert requests_mock.call_count == 1
    assert requests_mock.last_request.path == "/api/search"
    assert requests_mock.last_request.qs == {"query": ["zzqqxx nonexistent book"], "page": ["1"]}


@pytest.mark.parametrize("response_kwargs", [
    {"text": "not json"},
    {"json": {"success": False, "data": {"books": []}}},
    {"json": {"success": True, "data": {"books": "not a list"}}},
])
def test_invalid_search_response_returns_empty_list(requests_mock, response_kwargs):
    requests_mock.get(Simania.SEARCH_URL, **response_kwargs)

    assert Simania().search("מובי דיק") == []
    assert requests_mock.call_count == 1


def test_unparseable_detail_page_is_skipped(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    answer_details(requests_mock, {"15183": "<html><body>not a book</body></html>"})

    assert Simania().search("מרגרט וייס") == []


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, exc=requests.ConnectionError("connection refused"))

    assert Simania().search("מרגרט וייס") == []


def test_detail_network_error_skips_candidate(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    requests_mock.get(Simania.DETAILS_URL, exc=requests.Timeout("timed out"))

    assert Simania().search("מרגרט וייס") == []
    assert requests_mock.call_count == 4


@pytest.mark.parametrize("status", [403, 429])
def test_search_blocked_status_returns_empty_without_retry(requests_mock, status):
    requests_mock.get(Simania.SEARCH_URL, status_code=status)

    assert Simania().search("מרגרט וייס") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
def test_detail_blocked_status_stops_remaining_requests(requests_mock, monkeypatch, status):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    requests_mock.get(Simania.DETAILS_URL, status_code=status)

    def wait_for_stop(delay, stop=None):
        if stop is not None:
            return stop.wait(0.05)
        return False

    monkeypatch.setattr(provider, "_wait", wait_for_stop)
    provider.PACE_GATE.reset()

    assert Simania().search("מרגרט וייס") == []

    detail_requests = [request for request in requests_mock.request_history
                       if request.path == "/bookdetails.php"]
    assert len(detail_requests) == 1
    assert requests_mock.call_count == 2


def test_request_starts_are_spaced_by_at_least_request_gap(requests_mock, monkeypatch):
    single = json.loads(json.dumps(SEARCH))
    single["data"]["books"] = single["data"]["books"][1:2]  # real recorded book 15183
    now = {"value": 100.0}
    starts = []
    lock = threading.Lock()

    def fake_clock():
        return now["value"]

    def fake_wait(delay, stop=None):
        if stop is not None and stop.is_set():
            return True
        now["value"] += delay
        return False

    def search_response(request, context):
        with lock:
            starts.append((fake_clock(), request.path))
        return json.dumps(single, ensure_ascii=False)

    def details_response(request, context):
        with lock:
            starts.append((fake_clock(), request.path))
        return BOOK_HTML

    monkeypatch.setattr(provider, "_clock", fake_clock)
    monkeypatch.setattr(provider, "_wait", fake_wait)
    provider.PACE_GATE.reset()
    requests_mock.get(Simania.SEARCH_URL, text=search_response)
    requests_mock.get(Simania.DETAILS_URL, text=details_response)

    assert Simania().search("מרגרט וייס")[0].id == "15183"
    assert Simania().search("מרגרט וייס")[0].id == "15183"

    assert [path for _, path in starts] == [
        "/api/search", "/bookdetails.php", "/api/search", "/bookdetails.php",
    ]
    times = [stamp for stamp, _ in starts]
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    assert all(gap >= provider.REQUEST_GAP - 1e-6 for gap in gaps)


def test_isbn_query_with_no_search_results_returns_empty_list(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=EMPTY_SEARCH)

    assert Simania().search("9780142437230") == []
    assert requests_mock.call_count == 1
    assert requests_mock.last_request.qs == {"query": ["9780142437230"], "page": ["1"]}


def test_isbn_query_returns_record_only_when_detail_isbn_matches(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    answer_details(requests_mock, {"15183": BOOK_HTML})

    [match] = Simania().search("isbn: 965-401002-X")
    assert match.id == "15183"

    [match] = Simania().search("9789654010023")
    assert match.id == "15183"

    assert Simania().search("9780142437230") == []


def test_search_fetches_at_most_five_details(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=search_payload(7))
    requests_mock.get(Simania.DETAILS_URL, status_code=404)

    assert Simania().search("ספר") == []

    detail_requests = [request for request in requests_mock.request_history
                       if request.path == "/bookdetails.php"]
    assert len(detail_requests) == 5
    assert {request.qs["item_id"][0] for request in detail_requests} == {"1", "2", "3", "4", "5"}


def test_detail_requests_are_bounded_to_two_concurrent(requests_mock):
    active = 0
    maximum = 0
    lock = threading.Lock()

    def details_response(request, context):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        context.status_code = 404
        return ""

    requests_mock.get(Simania.SEARCH_URL, json=search_payload(5))
    requests_mock.get(Simania.DETAILS_URL, text=details_response)

    assert Simania().search("ספר") == []
    assert requests_mock.call_count == 6
    assert maximum <= 2


def test_inactive_provider_makes_no_requests(requests_mock):
    requests_mock.get(Simania.SEARCH_URL, json=SEARCH)
    provider = Simania()
    provider.set_status(False)

    assert provider.search("מרגרט וייס") == []
    assert requests_mock.call_count == 0


def test_parse_search_keeps_combined_author_and_dedupes():
    payload = json.loads(json.dumps(SEARCH))
    first = payload["data"]["books"][0]
    payload["data"]["books"] = [
        first,
        dict(first),
        {"BOOK_ID": 0, "ID": 0, "NAME": "bad", "AUTHOR": "x"},
        {"BOOK_ID": "1", "ID": "1", "NAME": " ", "AUTHOR": "x"},
    ]

    assert parse_search(payload) == [{
        "id": str(first["BOOK_ID"]),
        "title": first["NAME"],
        "authors": [first["AUTHOR"]],
    }]
    assert parse_search({"success": False}) is None
    assert parse_search({"success": True, "data": {"books": "not a list"}}) is None


def test_clean_isbn_validates_checksums():
    assert clean_isbn("965-401002-X") == "965401002X"
    assert clean_isbn("965-286-054-9") == "9652860549"
    assert clean_isbn("978-0-14-243723-0") == "9780142437230"
    assert clean_isbn("9654010020") == ""
    assert clean_isbn("9780142437231") == ""
    assert clean_isbn("0") == ""
    assert clean_isbn("1234567890123") == ""
    assert clean_isbn(None) == ""


def test_isbn_matches_handles_isbn10_and_isbn13():
    assert isbn13("965401002X") == "9789654010023"
    assert isbn_matches("965401002X", "9789654010023")
    assert isbn_matches("965401002X", "965-401002-x")
    assert not isbn_matches("965401002X", "9654010020")
    assert not isbn_matches("", "965401002X")


def test_image_url_only_accepts_original_catalog_covers():
    assert image_url("https://cdn.simania.co.il/bookimages/covers1/15183.jpg") == (
        "https://cdn.simania.co.il/bookimages/covers1/15183.jpg")
    assert image_url("/bookimages/covers0/2364.jpg?v=1781633373459") == (
        "https://cdn.simania.co.il/bookimages/covers0/2364.jpg?v=1781633373459")
    assert image_url("https://www.simania.co.il/bookimages/covers12/123.png") == (
        "https://www.simania.co.il/bookimages/covers12/123.png")
    assert image_url("http://cdn.simania.co.il/bookimages/covers1/15183.jpg") is None
    assert image_url("https://example.com/bookimages/covers1/15183.jpg") is None
    assert image_url(
        "https://cdn.simania.co.il/bookimages/loadJpg.php?imageName=covers1/15183.jpg") is None
    assert image_url("https://cdn.simania.co.il/avatars/15183.jpg") is None
    assert image_url(None) is None


def test_book_id_accepts_only_simania_detail_urls():
    assert book_id("https://simania.co.il/bookdetails.php?item_id=15183") == "15183"
    assert book_id("https://www.simania.co.il/bookdetails.php?item_id=15183") == "15183"
    assert book_id("http://simania.co.il/bookdetails.php?item_id=15183") is None
    assert book_id("https://simania.co.il/bookdetails.php?item_id=0") is None
    assert book_id("https://simania.co.il/bookdetails.php?item_id=abc") is None
    assert book_id("https://simania.co.il/other.php?item_id=15183") is None
    assert book_id(None) is None


def test_language_names_maps_simania_values():
    assert language_names("he") == ["Hebrew"]
    assert language_names("עברית") == ["Hebrew"]
    assert language_names("אנגלית") == ["English"]
    assert language_names("ערבית") == ["Arabic"]
    assert language_names("רוסית") == ["Russian"]
    assert language_names("en") == ["English"]
    assert language_names("Klingon") == []
    assert language_names("") == []

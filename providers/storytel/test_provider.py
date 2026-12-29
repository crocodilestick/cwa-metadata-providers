import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from cps.services import provider_settings
from provider import Storytel

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


SEARCH = fixture_json("search.json")
NO_RESULTS = fixture_json("no_results.json")
BOOK_PAGE = (FIXTURES / "book_page.html").read_text(encoding="utf-8")
MORDARE, HUNDARNA = [item for item in SEARCH["items"] if item["resultType"] == "book"]
DETAIL_RE = re.compile(r"^https://www\.storytel\.com/.*")


@pytest.fixture(autouse=True)
def clear_settings():
    provider_settings.set_values("storytel", {})
    yield
    provider_settings.set_values("storytel", {})


def detail_url(item):
    return item["shareUrl"].split("?", 1)[0]


def detail_calls(requests_mock):
    return [request for request in requests_mock.request_history if DETAIL_RE.match(request.url)]


def book_page_without_is_part_of():
    match = re.search(r'(<script type="application/ld\+json">)(.*?)(</script>)', BOOK_PAGE, re.S)
    assert match is not None
    data = json.loads(match.group(2))
    for node in data.get("@graph", []):
        if isinstance(node, dict) and str(node.get("@id") or "").endswith("#book"):
            node.pop("isPartOf", None)
    return BOOK_PAGE[: match.start(2)] + json.dumps(data, ensure_ascii=False) + BOOK_PAGE[match.end(2) :]


def test_provider_attributes_and_settings():
    assert Storytel.__id__ == "storytel"
    assert Storytel.__name__ == "Storytel"
    assert Storytel.title_alone is True
    fields = {field["key"]: field for field in Storytel.settings_fields}
    assert fields["country"]["default"] == "SE"
    assert len(fields["country"]["choices"]) == 21
    assert ["IL", "Israel"] in fields["country"]["choices"]
    assert fields["languages"]["default"] == ""
    assert Storytel.MAX_RESULTS == 5
    assert Storytel.DETAIL_WORKERS <= 2
    assert Storytel.DETAIL_DELAY >= 0.3


def test_search_maps_book_page_json_ld_to_record(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(
        detail_url(MORDARE),
        text=BOOK_PAGE,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )
    requests_mock.get(detail_url(HUNDARNA), status_code=404)

    [match] = Storytel().search("Henning Mankell")

    assert match.id == "10392381"
    assert match.title == "Mördare utan ansikte"
    assert match.authors == ["Henning Mankell"]
    assert match.url == detail_url(MORDARE)
    assert match.source.id == "storytel"
    assert match.source.description == "Storytel"
    assert match.source.link == "https://www.storytel.com"
    assert match.cover == "https://covers.storytel.com/jpg-640/9789113139890.3c38ad75-833b-463b-8556-286443204db3?optimize=high"
    assert match.description.startswith("En natt i januari mördas ett äldre bondepar i Skåne.")
    assert match.publisher == "Norstedts"
    assert match.publishedDate == "2024-07-18"
    assert match.series == "Wallander"
    assert match.series_index == 1.0
    assert match.tags == [
        "Sverige",
        "Bladvändare",
        "Svenska deckare",
        "Filmatisering",
        "TV-serie baserad på en roman",
        "Deckare",
    ]
    assert match.rating == 4.0
    assert match.languages == ["Swedish"]
    assert match.identifiers == {"isbn": "9789113139906", "storytel": "10392381"}
    assert len([r for r in requests_mock.request_history if r.url.startswith(Storytel.SEARCH_URL)]) == 1
    assert len(detail_calls(requests_mock)) == 2


def test_series_order_parsing_accepts_numeric_and_ignores_invalid():
    assert Storytel._series_order({"orderInSeries": 2}) == 2.0
    assert Storytel._series_order({"orderInSeries": 1.5}) == 1.5
    assert Storytel._series_order({"orderInSeries": " 3 "}) == 3.0
    assert Storytel._series_order({"orderInSeries": True}) == 0
    assert Storytel._series_order({"orderInSeries": float("nan")}) == 0
    assert Storytel._series_order({"orderInSeries": float("inf")}) == 0
    assert Storytel._series_order({"orderInSeries": "abc"}) == 0
    assert Storytel._series_order({"orderInSeries": None}) == 0
    assert Storytel._series_order(None) == 0


def test_series_without_order_in_series_keeps_zero_index(requests_mock):
    data = json.loads(json.dumps(SEARCH))
    item = next(item for item in data["items"] if item["id"] == "10392381")
    item["seriesInfo"].pop("orderInSeries", None)
    requests_mock.get(Storytel.SEARCH_URL, json=data)
    requests_mock.get(
        detail_url(MORDARE),
        text=BOOK_PAGE,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )
    requests_mock.get(detail_url(HUNDARNA), status_code=404)

    [match] = Storytel().search("Henning Mankell")

    assert match.series == "Wallander"
    assert match.series_index == 0


def test_series_falls_back_to_search_item_series_info_without_json_ld_series(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(
        detail_url(MORDARE),
        text=book_page_without_is_part_of(),
        headers={"Content-Type": "text/html; charset=utf-8"},
    )
    requests_mock.get(detail_url(HUNDARNA), status_code=404)

    [match] = Storytel().search("Henning Mankell")

    assert match.series == "Wallander"
    assert match.series_index == 1.0


def test_no_series_anywhere_keeps_none_and_zero(requests_mock):
    data = json.loads(json.dumps(SEARCH))
    item = next(item for item in data["items"] if item["id"] == "10392381")
    item.pop("seriesInfo", None)
    requests_mock.get(Storytel.SEARCH_URL, json=data)
    requests_mock.get(
        detail_url(MORDARE),
        text=book_page_without_is_part_of(),
        headers={"Content-Type": "text/html; charset=utf-8"},
    )
    requests_mock.get(detail_url(HUNDARNA), status_code=404)

    [match] = Storytel().search("Henning Mankell")

    assert match.series is None
    assert match.series_index == 0


def test_default_settings_make_request_for_sweden_without_language_filter(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=NO_RESULTS)

    assert Storytel().search("Henning Mankell") == []

    [request] = requests_mock.request_history
    query = parse_qs(urlparse(request.url).query)
    assert query["query"] == ["Henning Mankell"]
    assert query["store"] == ["STHP-SE"]
    assert query["searchFor"] == ["omni"]
    assert query["includeFormats"] == ["ebook"]
    assert "includeLanguages" not in query
    assert request.headers["Accept"] == "application/json"
    assert "Mozilla/5.0" in request.headers["User-Agent"]


def test_saved_settings_change_store_and_languages(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=NO_RESULTS)
    provider_settings.set_values("storytel", {"country": "IL", "languages": "he"})

    Storytel().search("אהבה")

    first = parse_qs(urlparse(requests_mock.request_history[0].url).query)
    assert first["query"] == ["אהבה"]
    assert first["store"] == ["STHP-IL"]
    assert first["includeLanguages"] == ["he"]

    provider_settings.set_values("storytel", {"country": "IL", "languages": " sv, en "})

    Storytel().search("אהבה")

    second = parse_qs(urlparse(requests_mock.request_history[1].url).query)
    assert second["store"] == ["STHP-IL"]
    assert second["includeLanguages"] == ["sv,en"]


def test_isbn_query_makes_no_request(requests_mock):
    assert Storytel().search("9789173434306") == []
    assert Storytel().search("isbn: 978-91-7343-430-6") == []
    assert requests_mock.call_count == 0


def test_search_without_hits_returns_empty_list(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=NO_RESULTS)

    assert Storytel().search("zzqqxx") == []
    assert requests_mock.call_count == 1


def test_search_404_returns_empty_list(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, status_code=404)

    assert Storytel().search("Henning Mankell") == []
    assert requests_mock.call_count == 1


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, exc=requests.ConnectionError("connection refused"))

    assert Storytel().search("Henning Mankell") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_search_returns_empty_list_without_retry(requests_mock, status):
    requests_mock.get(Storytel.SEARCH_URL, status_code=status)

    assert Storytel().search("Henning Mankell") == []
    assert requests_mock.call_count == 1


def test_search_bot_challenge_returns_empty_list(requests_mock):
    requests_mock.get(
        Storytel.SEARCH_URL,
        text="<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>",
        headers={"Content-Type": "text/html"},
    )

    assert Storytel().search("Henning Mankell") == []
    assert requests_mock.call_count == 1


def test_page_without_json_ld_falls_back_to_search_item_fields(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(detail_url(MORDARE), text="<html><body><h1>No metadata</h1></body></html>")
    requests_mock.get(detail_url(HUNDARNA), status_code=404)

    [match] = Storytel().search("Henning Mankell")

    assert match.id == "10392381"
    assert match.title == "Mördare utan ansikte"
    assert match.authors == ["Henning Mankell"]
    assert match.url == detail_url(MORDARE)
    assert match.cover == MORDARE["formats"][0]["cover"]["url"]
    assert match.description == ""
    assert match.publisher is None
    assert match.publishedDate == "2024-07-18"
    assert match.series == "Wallander"
    assert match.series_index == 1.0
    assert match.rating == 3.95
    assert match.languages == ["Swedish"]
    assert match.tags == []
    assert match.identifiers == {"storytel": "10392381"}


def test_detail_fetch_failures_are_skipped(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(DETAIL_RE, status_code=404)

    assert Storytel().search("Henning Mankell") == []
    assert len(detail_calls(requests_mock)) == 2


def test_only_ebook_book_items_are_fetched_and_at_most_five(requests_mock):
    data = json.loads(json.dumps(SEARCH))
    author = next(item for item in data["items"] if item["resultType"] == "author")
    template = json.loads(json.dumps(MORDARE))
    abook_only = json.loads(json.dumps(template))
    abook_only["id"] = "90000000"
    abook_only["shareUrl"] = "https://www.storytel.com/se/books/abook-only-90000000"
    abook_only["formats"] = [fmt for fmt in abook_only["formats"] if fmt["type"] != "ebook"]
    books = []
    for index in range(7):
        item = json.loads(json.dumps(template))
        item["id"] = str(91000000 + index)
        item["shareUrl"] = f"https://www.storytel.com/se/books/book-{index}-{91000000 + index}?utm_source=test"
        books.append(item)
    data["items"] = [abook_only, author, *books]
    requests_mock.get(Storytel.SEARCH_URL, json=data)
    requests_mock.get(DETAIL_RE, status_code=404)

    assert Storytel().search("Henning Mankell") == []

    search_calls = [r for r in requests_mock.request_history if r.url.startswith(Storytel.SEARCH_URL)]
    calls = detail_calls(requests_mock)
    assert len(search_calls) == 1
    assert len(calls) == 5
    assert {request.url for request in calls} == {
        f"https://www.storytel.com/se/books/book-{index}-{91000000 + index}" for index in range(5)
    }


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_detail_stops_remaining_requests(requests_mock, status):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(DETAIL_RE, status_code=status)

    assert Storytel().search("Henning Mankell") == []
    assert len(detail_calls(requests_mock)) == 1


def test_detail_bot_challenge_stops_remaining_requests(requests_mock):
    requests_mock.get(Storytel.SEARCH_URL, json=SEARCH)
    requests_mock.get(
        DETAIL_RE,
        text="<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>",
        headers={"Content-Type": "text/html"},
    )

    assert Storytel().search("Henning Mankell") == []
    assert len(detail_calls(requests_mock)) == 1


def test_inactive_provider_makes_no_requests(requests_mock):
    provider = Storytel()
    provider.set_status(False)

    assert provider.search("Henning Mankell") == []
    assert requests_mock.call_count == 0

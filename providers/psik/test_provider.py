import json
from pathlib import Path
from urllib.parse import quote

import pytest
import requests

import provider as psik_provider
from provider import (
    Psik,
    extract_book_ids,
    parse_series,
    valid_isbn,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# Real GraphQL captures; detail fixtures keep the recorded fields and values.
SEARCH_SINGLE = fixture("search_boudrillard.json")
SEARCH_MULTI = fixture("search_multi.json")
SEARCH_EMPTY = fixture("search_empty.json")
DETAIL_1407 = fixture("detail_1407.json")
DETAIL_9586 = fixture("detail_9586.json")
DETAIL_9517 = fixture("detail_9517.json")
DETAIL_12804 = fixture("detail_12804.json")
DETAIL_2879 = fixture("detail_2879.json")
GRAPHQL_ERROR = fixture("graphql_error.json")

QUERY = "בודריאר וסימולקרת הכסף אושי קראוס"
TITLE_1407 = "בודריאר וסימולקרת הכסף : על כסף, שוקי הון גלובליים ומשברים פיננסיים"


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    recorded = []
    monkeypatch.setattr(psik_provider.time, "sleep", recorded.append)
    return recorded


def book(name):
    return fixture(name)["data"]["get_book_biblio_by_book_id"]


def request_body(request):
    return json.loads(request.body)


def answer(requests_mock, search, details):
    """Answers search and detail calls from canned payloads; a missing detail is a 404."""
    details = details or {}

    def callback(request, context):
        body = request_body(request)
        if body["operationName"] == "search_books":
            return search
        book_id = body.get("variables", {}).get("book_id")
        if book_id not in details:
            context.status_code = 404
            return {"errors": [{"message": "not found"}]}
        return details[book_id]

    requests_mock.post(Psik.API_URL, json=callback)


def test_provider_identity():
    assert Psik.__id__ == "psik"
    assert Psik.__name__ == "Psik"
    assert Psik.title_alone is True


def test_search_request_body_and_headers(requests_mock, sleeps):
    answer(requests_mock, SEARCH_SINGLE, {"1407": DETAIL_1407})

    Psik().search(QUERY)

    assert len(requests_mock.request_history) == 2
    search_request, detail_request = requests_mock.request_history

    assert search_request.method == "POST"
    assert search_request.url == Psik.API_URL
    assert search_request.headers["Content-Type"].startswith("application/json")
    assert search_request.headers["Origin"] == "https://ebooks.psik.io"
    assert search_request.headers["Referer"] == "https://ebooks.psik.io/"
    assert search_request.headers["User-Agent"] == Psik.HEADERS["User-Agent"]

    search_body = request_body(search_request)
    assert search_body["operationName"] == "search_books"
    assert search_body["variables"] == {
        "IPuniversityID": -1,
        "queryParam": QUERY,
        "all_metadata": True,
        "from_results": 0,
        "maxResults": 5,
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
    assert "query search_books" in search_body["query"]
    assert "max_results: $maxResults" in search_body["query"]
    assert "IPuniversityID: $IPuniversityID" in search_body["query"]

    detail_body = request_body(detail_request)
    assert detail_body["operationName"] == "Get_book_biblio_by_book_id"
    assert detail_body["variables"] == {"book_id": "1407"}
    for field in (
        "book_id",
        "book_name",
        "book_authors",
        "book_description",
        "book_year",
        "book_isbn",
        "book_cover",
        "book_cover_small",
        "book_tags",
        "book_pages",
        "release_date",
        "categories",
        "journal",
        "issue",
        "book_publisher",
        "book_publishers",
    ):
        assert field in detail_body["query"]
    assert sleeps == [0.3]


def test_search_maps_real_detail_to_meta_record(requests_mock):
    answer(requests_mock, SEARCH_SINGLE, {"1407": DETAIL_1407})

    [match] = Psik().search(QUERY)

    assert match.id == "1407"
    assert match.title == TITLE_1407
    assert match.authors == ["אושי קראוס"]
    assert match.description == book("detail_1407.json")["book_description"].strip()
    assert match.description.startswith("<br>")
    assert match.publisher == "רסלינג"
    assert match.publishedDate == "2010-01-01"
    assert match.cover == "https://covers.psik.io/59e7a235b300f931406c38a09a1c070d_cover.jpg"
    assert match.tags == [
        "ביקורת תרבות",
        "פוסט-סטרוקטורליזם",
        "פילוסופיה של המאה העשרים ואחת",
        "החברה המערבית",
        "כלכלה עסקים וניהול",
        "פילוסופיה",
    ]
    assert match.languages == ["Hebrew"]
    assert match.rating == 0
    assert match.identifiers == {"psik": "1407"}
    assert match.series is None
    assert match.series_index == 0
    assert match.url == f"https://ebooks.psik.io/book/1407/{quote(TITLE_1407, safe='')}"
    assert match.source.id == "psik"
    assert match.source.description == "Psik"
    assert match.source.link == "https://ebooks.psik.io"


def test_multiple_results_keep_order_and_skip_failed_detail(requests_mock, sleeps):
    answer(
        requests_mock,
        SEARCH_MULTI,
        {
            "9586": DETAIL_9586,
            "9517": DETAIL_9517,
            "1407": DETAIL_1407,
        },
    )

    records = Psik().search("בודריאר")

    assert [record.id for record in records] == ["9586", "9517", "1407"]
    assert [record.title for record in records] == [
        "סימולקרות וסימולציה",
        "בודריאר : והמילניום",
        TITLE_1407,
    ]
    assert records[0].authors == ["ז'אן בודריאר"]
    assert records[0].publisher == "הקיבוץ המאוחד"
    assert records[0].publishedDate == "2007-01-01"
    assert records[0].identifiers == {"psik": "9586"}

    assert records[1].authors == ["כריסטופר הורקוס"]
    assert records[1].publisher == "הקיבוץ המאוחד, ספרית פועלים"
    assert records[1].publishedDate == "2002-01-01"
    assert records[1].identifiers == {"psik": "9517", "isbn": "965042511X"}
    assert records[1].tags == [
        "תקשורת",
        "זהות",
        "פוסטמודרניזם",
        "תרבות המונים",
        "אסונות טבע",
        "פילוסופיה",
    ]
    assert records[1].series is None
    assert records[1].series_index == 0

    detail_ids = [
        request_body(request)["variables"]["book_id"]
        for request in requests_mock.request_history[1:]
    ]
    assert detail_ids == ["9586", "9517", "1407", "1313"]
    assert len(requests_mock.request_history) == 5
    assert sleeps == [0.3, 0.3, 0.3, 0.3]


def test_journal_issue_maps_to_series_without_isbn():
    match = Psik()._to_record(book("detail_12804.json"), "generic.svg")

    detail = book("detail_12804.json")
    assert match.id == "12804"
    assert match.title == "בהשת זהרא, בית הקברות של טהראן — מחוז זיכרון בשירות המשטר"
    assert match.authors == ["שחר בשן"]
    assert match.description == detail["book_description"].strip()
    assert match.publisher == "פרדס, אילמא"
    assert match.publishedDate == "2025-01-01"
    assert match.cover == "https://covers.psik.io/Journals/9e5e15ab337bb615d4ed2287146d5484_cover.jpg"
    assert match.tags == detail["book_tags"] + ["היסטוריה", "מדיניות ופוליטיקה"]
    assert match.languages == ["Hebrew"]
    assert match.rating == 0
    assert match.identifiers == {"psik": "12804"}
    assert match.series == "המזרח החדש : כתב עת ללימודי המזרח התיכון והאסלאם"
    assert match.series_index == 64.0
    assert match.url == (
        "https://ebooks.psik.io/book/12804/"
        + quote("בהשת זהרא, בית הקברות של טהראן — מחוז זיכרון בשירות המשטר", safe="")
    )
    assert match.source.id == "psik"


def test_isbn13_checksum_valid_is_kept():
    match = Psik()._to_record(book("detail_2879.json"), "generic.svg")

    assert match.id == "2879"
    assert match.publisher == "הקיבוץ המאוחד"
    assert match.identifiers == {"psik": "2879", "isbn": "9789650210779"}


@pytest.mark.parametrize(
    "value, expected",
    [
        ("965042511X", "965042511X"),
        ("9789650210779", "9789650210779"),
        ("978-0-14-243723-0", "9780142437230"),
        ("9789650210778", None),
        ("9650425110", None),
        ("965042511", None),
        ("", None),
        (None, None),
    ],
)
def test_valid_isbn(value, expected):
    assert valid_isbn(value) == expected


def test_search_with_no_results_returns_empty_list(requests_mock):
    requests_mock.post(Psik.API_URL, json=SEARCH_EMPTY)

    assert Psik().search("הארי פוטר") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"search_books": "not a search result"}},
        {"data": {"search_books": ""}},
        {"data": {"search_books": None}},
        {"data": {}},
    ],
)
def test_malformed_search_string_returns_empty(requests_mock, payload):
    requests_mock.post(Psik.API_URL, json=payload)

    assert Psik().search("anything") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("status", [200, 500])
def test_graphql_errors_return_empty(requests_mock, status):
    requests_mock.post(Psik.API_URL, status_code=status, json=GRAPHQL_ERROR)

    assert Psik().search("anything") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_search_returns_empty_without_retry(requests_mock, status):
    requests_mock.post(
        Psik.API_URL, status_code=status, json={"errors": [{"message": "rate limited"}]}
    )

    assert Psik().search("בודריאר") == []
    assert requests_mock.call_count == 1


def test_network_error_returns_empty(requests_mock):
    requests_mock.post(Psik.API_URL, exc=requests.ConnectionError("connection refused"))

    assert Psik().search("בודריאר") == []
    assert requests_mock.call_count == 1


def test_block_during_detail_fetch_stops_and_keeps_collected(requests_mock, sleeps):
    detail_calls = []

    def callback(request, context):
        body = request_body(request)
        if body["operationName"] == "search_books":
            return SEARCH_MULTI
        detail_calls.append(body["variables"]["book_id"])
        if len(detail_calls) == 1:
            return DETAIL_9586
        context.status_code = 429
        return {"errors": [{"message": "Too many requests"}]}

    requests_mock.post(Psik.API_URL, json=callback)

    records = Psik().search("בודריאר")

    assert [record.id for record in records] == ["9586"]
    assert detail_calls == ["9586", "9517"]
    assert requests_mock.call_count == 3
    assert sleeps == [0.3, 0.3]


@pytest.mark.parametrize("query", ["9780142437230", "isbn: 978-0-14-243723-0", "965042511X"])
def test_isbn_query_returns_empty_without_any_request(requests_mock, query):
    assert Psik().search(query) == []
    assert requests_mock.call_count == 0


def test_failed_detail_is_skipped(requests_mock):
    answer(requests_mock, SEARCH_SINGLE, {})

    assert Psik().search(QUERY) == []
    assert requests_mock.call_count == 2


def test_detail_with_mismatched_book_id_is_skipped(requests_mock):
    answer(requests_mock, SEARCH_SINGLE, {"1407": DETAIL_9586})

    assert Psik().search(QUERY) == []
    assert requests_mock.call_count == 2


def test_at_most_five_detail_requests(requests_mock, sleeps):
    raw = "[7,'[" + ",".join(
        "{\\'_source\\':{\\'book_id\\':%d}}" % number for number in range(1, 8)
    ) + "]']"

    def callback(request, context):
        body = request_body(request)
        if body["operationName"] == "search_books":
            return {"data": {"search_books": raw}}
        book_id = body["variables"]["book_id"]
        return {"data": {"get_book_biblio_by_book_id": {"book_id": book_id, "book_name": f"Book {book_id}"}}}

    requests_mock.post(Psik.API_URL, json=callback)

    records = Psik().search("books")

    assert [record.id for record in records] == ["1", "2", "3", "4", "5"]
    assert len(requests_mock.request_history) == 6
    assert sleeps == [0.3, 0.3, 0.3, 0.3, 0.3]


def test_cover_publisher_and_date_fallbacks():
    detail = json.loads(json.dumps(book("detail_1407.json")))
    detail["book_cover"] = "http://covers.psik.io/insecure.jpg"
    detail["book_cover_public"] = "https://covers.psik.io/public.jpg"
    detail["book_year"] = None
    detail["release_date"] = "2010-05-17"
    detail["book_publishers"] = []

    match = Psik()._to_record(detail, "generic.svg")

    assert match.cover == "https://covers.psik.io/public.jpg"
    assert match.publishedDate == "2010-05-17"
    assert match.publisher == "רסלינג"

    detail["book_cover_public"] = "http://insecure.example/public.jpg"
    detail["book_cover_small"] = "https://covers.psik.io/small.jpg"
    detail["release_date"] = "2010-13-45"
    detail["book_publisher"] = None

    match = Psik()._to_record(detail, "generic.svg")

    assert match.cover == "https://covers.psik.io/small.jpg"
    assert match.publishedDate is None
    assert match.publisher is None

    detail["book_cover_small"] = "http://insecure.example/small.jpg"
    match = Psik()._to_record(detail, "generic.svg")
    assert match.cover == "generic.svg"


def test_extract_book_ids_dedupes_and_keeps_order():
    raw = "[3,'[{\\'_source\\':{\\'book_id\\':5}},{\\'_source\\':{\\'book_id\\':3}},{\\'_source\\':{\\'book_id\\':5}}]']"

    assert extract_book_ids(raw) == ["5", "3"]
    assert extract_book_ids(raw, limit=1) == ["5"]
    assert extract_book_ids(None) == []


def test_parse_series_edge_cases():
    assert parse_series(None, None) == (None, 0)
    assert parse_series({"journal_hebrew_name": "כתב עת"}, {"issue_num": "12"}) == ("כתב עת", 12.0)
    assert parse_series({"journal_english_name": "Journal"}, {"issue_num": "Spring"}) == ("Journal", 0.0)


def test_empty_query_and_inactive_provider_make_no_requests(requests_mock):
    assert Psik().search("   ") == []
    provider = Psik()
    provider.set_status(False)
    assert provider.search(QUERY) == []
    assert requests_mock.call_count == 0

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from provider import Steimatzky, valid_isbn

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_HTML = (FIXTURES / "search_moby_dick.html").read_bytes()
NONBOOK_HTML = (FIXTURES / "search_nonbook.html").read_bytes()
EMPTY_HTML = (FIXTURES / "search_empty.html").read_bytes()
DETAIL_HTML = (FIXTURES / "detail_moby_dick.html").read_bytes()
DETAIL_URL = "https://www.steimatzky.co.il/{}"
DETAIL_SKUS = ("010072702", "011322245", "013621643")
EXPECTED_DESCRIPTION = 'מובי דיק מלוויל הרמן ”קִראו לי ישמעאל. לפני שנים אחדות – אין זה חשוב כמה בדיוק – בעת שלא היה, או כמעט לא היה, כסף בארנקי, ולא היה לי דבר שיעניין אותי על החוף, אמרתי בלבי שאולי אפליג מעט כה-וכה ואֶ ראֶה את חלקו המימי של העולם.” אלה הן שורות הפתיחה המהדהדות של אחד הרומנים הגדולים שנכתבו בשפה האנגלית ואולי הרומן האמריקאי הגדול ביותר. מוֹבּי דיק, שראה אור לראשונה ב-1851, הוא רומן אדירים, רב קולות ופנים, הממשיך לטרוד את תודעת הקוראים והחוקרים גם במאה העשרים ואחת. אלבר קאמי הגדירו כספר האבסורדי ביותר שנכתב מעולם, ורבים רואים בו את ”התרומה המעולה ביותר של אמריקה לספרות העולם”. אך מספר הפרשנים של מוֹבּי דיק כמספר הקוראים אותו, או מספר הרואים את הלווייתן בספר עצמו – נוצרים ומתנגדי הנצרות, סימבוליסטים וריאליסטים, מבקשי טרגדיה ומבקשי קומדיה, בעלי שירה ובעלי פרוזה, בעלי פשט ובעלי דרש. מסע הציד האֶפּי של הקברניט אחאב על סיפונה של ”פיקווד” בעקבות הלווייתן הלבן הוא המשל הגדול שהעניק הֶרמן מֶלוויל לספרות העולם. מוֹבּי דיק פורש בפני קוראיו מסע רב טלטלות, טראגי ומטאפיזי, המתחולל בעולם ובנפשו של האדם גם יחד. הביקורת הכתירה את תרגומו הווירטואוזי של אהרן אמיר, חתן פרס ישראל לתרגום, ”עשיר, שובה לב, בהיר ורחב נשימה”.'
EXPECTED_COVER = (
    "https://www.steimatzky.co.il/pub/media/catalog/product/cache/"
    "ecd051e9670bd57df35c8f0b122d8aea/0/1/010072702-172612789526091.jpg"
)
EXPECTED_OG_IMAGE = (
    "https://www.steimatzky.co.il/pub/media/catalog/product/cache/"
    "07c27feb0b57ff821c444b41a5827060/0/1/010072702-172612789526091.jpg"
)


def provider():
    instance = Steimatzky()
    instance.REQUEST_GAP = 0
    return instance


def mock_search(requests_mock, body=SEARCH_HTML):
    requests_mock.get(Steimatzky.SEARCH_URL, content=body)


def mock_details(requests_mock, mapping=None):
    mapping = mapping or {}
    for sku in DETAIL_SKUS:
        spec = mapping.get(sku, (404, b"not found"))
        if isinstance(spec, bytes):
            requests_mock.get(DETAIL_URL.format(sku), content=spec)
        else:
            status, body = spec
            requests_mock.get(DETAIL_URL.format(sku), status_code=status, content=body)


def request_paths(requests_mock):
    return [urlparse(request.url).path for request in requests_mock.request_history]


def test_provider_declares_its_identity():
    assert Steimatzky.__id__ == "steimatzky"
    assert Steimatzky.__name__ == "Steimatzky"
    assert Steimatzky.title_alone is True
    assert Steimatzky.MAX_RESULTS == 3


def test_meta_json_declares_provider():
    meta = json.loads((Path(__file__).parent / "meta.json").read_text(encoding="utf-8"))
    assert meta["name"] == "Steimatzky"
    assert "steimatzky.co.il" in meta["description"]
    assert meta["languages"] == ["he"]
    assert meta["regions"] == ["IL"]
    assert meta["author"] == "raphaelbahat"
    assert meta["homepage"] == "https://www.steimatzky.co.il"
    assert meta["version"] == "1.0.0"
    assert meta["api_version"] == 1
    assert meta["min_cwa"] == "5.0.0"
    assert meta["broken"] is False
    assert meta["broken_reason"] == ""


def test_search_maps_real_fixture(requests_mock):
    mock_search(requests_mock)
    mock_details(requests_mock, {"010072702": DETAIL_HTML})

    records = provider().search("מובי דיק הרמן מלוויל")
    assert records is not None
    [match] = records

    assert match.id == "010072702"
    assert match.title == "מובי דיק"
    assert match.authors == ["הרמן מלוויל"]
    assert match.url == "https://www.steimatzky.co.il/010072702"
    assert match.source.id == "steimatzky"
    assert match.source.description == "Steimatzky"
    assert match.source.link == "https://www.steimatzky.co.il"
    assert match.cover == EXPECTED_COVER
    assert match.description == EXPECTED_DESCRIPTION
    assert match.publisher == "כתר"
    # The live book page supplies neither a publication year nor an ISBN.
    assert match.publishedDate is None
    assert match.identifiers == {"steimatzky": "010072702"}
    assert match.rating == 0
    assert match.languages == ["Hebrew"]
    assert match.tags == ["סיפורת", "סיפורת תרגום"]
    assert match.series is None

    history = requests_mock.request_history
    assert len(history) == 4
    search_request = history[0]
    parsed = urlparse(search_request.url)
    assert parsed.path == "/catalogsearch/result/"
    assert parse_qs(parsed.query) == {"q": ["מובי דיק הרמן מלוויל"]}
    assert "p" not in parse_qs(parsed.query)
    assert search_request.headers["User-Agent"].startswith("Mozilla/5.0")
    assert "text/html" in search_request.headers["Accept"]
    assert [urlparse(request.url).path for request in history[1:]] == [
        "/010072702",
        "/011322245",
        "/013621643",
    ]
    for request in history:
        assert request.headers["User-Agent"].startswith("Mozilla/5.0")
        assert "text/html" in request.headers["Accept"]


def test_search_sends_query_as_given(requests_mock):
    mock_search(requests_mock, EMPTY_HTML)

    assert provider().search("  מובי דיק  ") == []

    parsed = urlparse(requests_mock.request_history[0].url)
    assert parse_qs(parsed.query)["q"] == ["  מובי דיק  "]


def test_cards_without_book_flag_are_ignored(requests_mock):
    no_flag = SEARCH_HTML.replace(b"product-is_book", b"product-is-missing")
    assert no_flag != SEARCH_HTML
    mock_search(requests_mock, no_flag)

    assert provider().search("מובי דיק") == []
    assert request_paths(requests_mock) == ["/catalogsearch/result/"]


def test_non_book_product_is_excluded(requests_mock):
    mock_search(requests_mock, NONBOOK_HTML)

    assert provider().search("Dune") == []
    assert request_paths(requests_mock) == ["/catalogsearch/result/"]


def test_flag_other_than_one_is_excluded(requests_mock):
    zero_flag = re.sub(
        rb'(product-is_book\s*">)\s*1\s*<', rb"\g<1> 0 <", SEARCH_HTML
    )
    assert zero_flag != SEARCH_HTML
    mock_search(requests_mock, zero_flag)

    assert provider().search("מובי דיק") == []
    assert request_paths(requests_mock) == ["/catalogsearch/result/"]


def test_empty_search_returns_empty_list(requests_mock):
    mock_search(requests_mock, EMPTY_HTML)

    assert provider().search("zzqqxxnoresult") == []
    assert len(requests_mock.request_history) == 1


@pytest.mark.parametrize("body", [b"", b"<html><body><ul class='product-item'><li"])
def test_malformed_search_html_returns_empty_list(requests_mock, body):
    mock_search(requests_mock, body)

    assert provider().search("x") == []


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.get(
        Steimatzky.SEARCH_URL, exc=requests.ConnectionError("connection refused")
    )

    assert provider().search("מובי דיק") == []
    assert requests_mock.call_count == 1


def test_detail_network_error_skips_candidate_and_keeps_others(requests_mock):
    mock_search(requests_mock)
    requests_mock.get(DETAIL_URL.format("010072702"), content=DETAIL_HTML)
    requests_mock.get(
        DETAIL_URL.format("011322245"),
        exc=requests.ConnectionError("connection refused"),
    )
    requests_mock.get(
        DETAIL_URL.format("013621643"), status_code=404, content=b"not found"
    )

    records = provider().search("מובי דיק")
    assert records is not None
    [match] = records

    assert match.id == "010072702"
    assert len(requests_mock.request_history) == 4


def test_isbn_query_returns_empty_without_request(requests_mock):
    assert provider().search("978-0-306-40615-7") == []
    assert provider().search("isbn: 9780306406157") == []
    # A real ISBN tested against the live catalog returned an unrelated book.
    assert provider().search("9789650712565") == []
    assert requests_mock.call_count == 0


def test_inactive_provider_makes_no_requests(requests_mock):
    instance = provider()
    instance.set_status(False)

    assert instance.search("מובי דיק") == []
    assert requests_mock.call_count == 0


def test_malformed_json_ld_returns_empty_list(requests_mock):
    broken = re.sub(
        rb'(<script type="application/ld\+json">).*?(</script>)',
        rb"\1{bad json\2",
        DETAIL_HTML,
        count=1,
        flags=re.S,
    )
    assert broken != DETAIL_HTML
    mock_search(requests_mock)
    mock_details(requests_mock, {"010072702": broken})

    assert provider().search("מובי דיק") == []
    assert len(requests_mock.request_history) == 4


def test_wrong_sku_in_json_ld_is_rejected():
    wrong = DETAIL_HTML.replace(b'"sku":"010072702"', b'"sku":"999999999"')
    assert wrong != DETAIL_HTML

    assert Steimatzky()._parse_detail_html(wrong, "010072702") is None


def test_malformed_gallery_falls_back_to_og_image():
    broken = re.sub(
        rb'(data-gallery-role="gallery-placeholder" data-mage-init=\')[^\']*(\')',
        rb"\1{not json\2",
        DETAIL_HTML,
        count=1,
    )
    assert broken != DETAIL_HTML

    book = Steimatzky()._parse_detail_html(broken, "010072702")
    assert book is not None

    assert book["cover"] == EXPECTED_OG_IMAGE


def test_image_url_restrictions():
    assert Steimatzky._image_url(EXPECTED_COVER) == EXPECTED_COVER
    assert Steimatzky._image_url("https://example.com/cover.jpg") is None
    assert (
        Steimatzky._image_url(
            "https://www.steimatzky.co.il/pub/media/catalog/product/placeholder/book_back.jpg"
        )
        is None
    )


def test_search_fetches_at_most_three_details(requests_mock, monkeypatch):
    candidates = [
        {"id": f"00000000{i}", "title": f"Book {i}", "authors": []}
        for i in range(5)
    ]
    monkeypatch.setattr(
        Steimatzky, "_parse_search_html", lambda self, data: candidates
    )
    mock_search(requests_mock, EMPTY_HTML)
    for candidate in candidates:
        requests_mock.get(
            DETAIL_URL.format(candidate["id"]), status_code=404, content=b"not found"
        )

    assert provider().search("בוק") == []
    assert request_paths(requests_mock)[1:] == [
        "/000000000",
        "/000000001",
        "/000000002",
    ]


def test_search_deduplicates_cards_and_keeps_leading_zeros():
    starts = [
        match.start()
        for match in re.finditer(rb'<li[^>]*class="product-item[^"]*"', SEARCH_HTML)
    ]
    assert len(starts) == 3
    first_card = SEARCH_HTML[starts[0]:starts[1]]
    end = SEARCH_HTML.rfind(b"</ul>")
    duplicated = SEARCH_HTML[:end] + first_card + SEARCH_HTML[end:]

    candidates = Steimatzky()._parse_search_html(duplicated)

    assert [candidate["id"] for candidate in candidates] == [
        "010072702",
        "011322245",
        "013621643",
    ]
    assert Steimatzky._book_id("/0123") == "0123"
    assert Steimatzky._book_id("https://www.steimatzky.co.il/010072702") == "010072702"
    assert Steimatzky._book_id("https://steimatzky.co.il.evil.test/0123") is None
    assert Steimatzky._book_id("/checkout/cart/add") is None


@pytest.mark.parametrize("status", [403, 429])
def test_refused_search_returns_empty_list_without_retry(requests_mock, status):
    requests_mock.get(
        Steimatzky.SEARCH_URL, status_code=status, text="Too Many Requests"
    )

    assert provider().search("מובי דיק") == []
    assert requests_mock.call_count == 1


def test_bot_challenge_returns_empty_list_without_retry(requests_mock):
    challenge = (
        b"<html><head><title>Just a moment...</title></head>"
        b"<body>Checking your browser before accessing steimatzky.co.il.</body></html>"
    )
    mock_search(requests_mock, challenge)

    assert provider().search("מובי דיק") == []
    assert requests_mock.call_count == 1


def test_detail_rate_limit_stops_remaining_candidates(requests_mock):
    mock_search(requests_mock)
    mock_details(
        requests_mock,
        {
            "010072702": DETAIL_HTML,
            "011322245": (429, b"Too Many Requests"),
        },
    )

    records = provider().search("מובי דיק")
    assert records is not None
    [match] = records

    assert match.id == "010072702"
    assert request_paths(requests_mock) == [
        "/catalogsearch/result/",
        "/010072702",
        "/011322245",
    ]
    assert len(requests_mock.request_history) == 3


def test_valid_isbn():
    assert valid_isbn("9780306406157") == "9780306406157"
    assert valid_isbn("978-0-306-40615-7") == "9780306406157"
    assert valid_isbn("0306406152") == "0306406152"
    assert valid_isbn("0") is None
    assert valid_isbn("9780306406158") is None
    assert valid_isbn("0000000000") is None
    assert valid_isbn("") is None
    assert valid_isbn(None) is None


def test_optional_year_and_isbn_fields_are_mapped(requests_mock):
    extra_rows = (
        '<li class="product-detail"><span>שנת הוצאה:</span><span>2021</span></li>'
        '<li class="product-detail"><span>ISBN:</span><span>978-0-306-40615-7</span></li>'
    ).encode("utf-8")
    modified = DETAIL_HTML.replace(b"</ul>", extra_rows + b"</ul>", 1)
    assert modified != DETAIL_HTML
    mock_search(requests_mock)
    mock_details(requests_mock, {"010072702": modified})

    records = provider().search("מובי דיק")
    assert records is not None
    [match] = records

    assert match.publishedDate == "2021-01-01"
    assert match.identifiers == {
        "steimatzky": "010072702",
        "isbn": "9780306406157",
    }


def test_invalid_isbn_field_is_dropped():
    extra = (
        '<li class="product-detail"><span>ISBN:</span><span>0</span></li>'
    ).encode("utf-8")
    modified = DETAIL_HTML.replace(b"</ul>", extra + b"</ul>", 1)

    book = Steimatzky()._parse_detail_html(modified, "010072702")
    assert book is not None

    assert book["isbn"] == ""

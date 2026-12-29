from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import provider
from provider import (
    Kotar,
    _authors_from_text,
    _cover_url,
    _preview_url,
    _publication_year,
)

FIXTURES = Path(__file__).parent / "fixtures"

SEARCH_HTML = (FIXTURES / "search_results.html").read_bytes()
ZERO_HTML = (FIXTURES / "search_zero.html").read_bytes()
DETAIL_HTML = (FIXTURES / "detail_book.html").read_bytes()
VIEWER_HTML = (FIXTURES / "viewer_book.html").read_bytes()

PREVIEW_COVER = (
    "https://kotarimagesstg.cet.ac.il/GetPageImg_v2.ashx"
    "?Type=page_img&gPageToken=10d8ee58-d008-45b3-9971-2ae547dde41d&nStep=5&nVersion=11"
)
THUMBNAIL_COVER = (
    "https://kotarimagesstg.cet.ac.il/GetPageImg_v2.ashx"
    "?Type=thumbnail&nBookID=100234881"
)
TITLE = "המאה החצויה : ממודרניזם לפוסט-מודרניזם - המאה החצויה : כרך ראשון - מיטא-ריאליזם וריאליזם"
DESCRIPTION = (
    "סידרה על הנושא: המאה החצויה, ממודרניזם לפוסט־מודרניזם, הספרות ורוח התקופה. "
    "מטרת הסידרה: בחינה של תמורות יסוד בסיפורת העברית, במאה שנחצתה על ידי מלחמה ושואה, "
    "מאה שסימני ההיכר שלה עשן־כבשני־המוות ופצצות־האטום על הירושימה ונגסקי. "
    "הכרך הראשון: מיטא־ריאליזם — ריאליזם. כלולים בו מבואות עיוניים, הצגה ודיון ביצירות "
    "מיטא ריאליסטיות, רום ותהום, של קפקא, עגנון, ביאליק בפרוזה פיוטית, חיים הזז, לרבות "
    "יצירות של הותורן, מלוויל ועוד יצירות מספרות העולם. הדיון בריאליזם מתייחס לגרשון שופמן, "
    "י. ד. ברקוביץ, דבורה בארון, יהודה בורלא, יצחק שנהר, לאה גולדברג בסיפורת, יצחק שנהר, "
    "יוסף אריכא, מרדכי טביב, יהושע בר־יוסף ומשה שמיר."
)


@pytest.fixture(autouse=True)
def no_request_delay(request, monkeypatch):
    if "real_request_delay" in request.fixturenames:
        return
    monkeypatch.setattr(Kotar, "REQUEST_DELAY", 0)


@pytest.fixture
def real_request_delay():
    assert Kotar.REQUEST_DELAY == 0.3


def query_param(request, name):
    return parse_qs(urlparse(request.url).query).get(name, [None])[0]


def mock_details_by_id(requests_mock, answers):
    def callback(request, context):
        ident = query_param(request, "nBookID")
        if ident in answers:
            return answers[ident]
        context.status_code = 404
        return b""

    requests_mock.get(Kotar.DETAIL_URL, content=callback)


def test_identity_and_contract():
    assert Kotar.__id__ == "kotar"
    assert Kotar.__name__ == "Kotar"
    assert Kotar.title_alone is True
    assert Kotar.MAX_RESULTS == 5


def test_search_maps_real_detail_and_first_candidate_preview_cover(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    mock_details_by_id(requests_mock, {"100234881": DETAIL_HTML})
    requests_mock.get(Kotar.VIEWER_URL, content=VIEWER_HTML)

    [match] = Kotar().search("המאה החצויה", generic_cover="generic.svg")

    assert match.id == "100234881"
    assert match.title == TITLE
    assert match.authors == ["הלל ברזל"]
    assert match.url == "https://kotar.cet.ac.il/KotarApp/Index/Book.aspx?nBookID=100234881"
    assert match.source.id == "kotar"
    assert match.source.description == "Kotar"
    assert match.source.link == "https://kotar.cet.ac.il"
    assert match.cover == PREVIEW_COVER
    assert match.description == DESCRIPTION
    assert match.publisher == "הקיבוץ המאוחד"
    assert match.publishedDate == "2011-01-01"
    assert match.rating == 0
    assert match.languages == ["Hebrew"]
    assert match.tags == [
        "ספרות עברית",
        "פוסט-מודרניזם",
        "מודרניזם",
        "סיפרות",
        "ספרות",
        "פוסטמודרניזם",
        "פוסט מודרניזם",
        "מודרניזציה",
    ]
    assert match.identifiers == {"kotar": "100234881"}
    assert match.series is None
    assert match.series_index == 0

    search_request = requests_mock.request_history[0]
    assert query_param(search_request, "bAdvanced") == "true"
    assert query_param(search_request, "nAdvType") == "title"
    assert query_param(search_request, "sSearchText") == "המאה החצויה"
    assert query_param(search_request, "p") == "0"
    assert search_request.headers["User-Agent"].startswith("Mozilla/5.0")

    # Site order: first candidate detail + its one viewer request, then second detail.
    paths = [urlparse(request.url).path for request in requests_mock.request_history]
    assert paths == [
        "/KotarApp/Search.aspx",
        "/KotarApp/Index/Book.aspx",
        "/KotarApp/Viewer.aspx",
        "/KotarApp/Index/Book.aspx",
    ]
    detail_ids = [
        query_param(request, "nBookID")
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Index/Book.aspx"
    ]
    assert detail_ids == ["100234881", "100243883"]
    viewer_ids = [
        query_param(request, "nBookID")
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Viewer.aspx"
    ]
    assert viewer_ids == ["100234881"]


def test_identity_mismatch_page_is_rejected(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    # Candidate 2 gets the detail page for candidate 1; candidate 1 is a 404.
    mock_details_by_id(requests_mock, {"100243883": DETAIL_HTML})
    requests_mock.get(Kotar.VIEWER_URL, content=VIEWER_HTML)

    assert Kotar().search("המאה החצויה") == []
    assert requests_mock.call_count == 3
    assert all("Viewer.aspx" not in request.url for request in requests_mock.request_history)


@pytest.mark.parametrize(
    "viewer_answer",
    [
        {"text": "<html><body>no preview data</body></html>"},
        {"exc": requests.ConnectionError("viewer down")},
    ],
)
def test_viewer_failure_keeps_thumbnail_cover(requests_mock, viewer_answer):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    mock_details_by_id(requests_mock, {"100234881": DETAIL_HTML})
    if "exc" in viewer_answer:
        requests_mock.get(Kotar.VIEWER_URL, exc=viewer_answer["exc"])
    else:
        requests_mock.get(Kotar.VIEWER_URL, text=viewer_answer["text"])

    [match] = Kotar().search("המאה החצויה", generic_cover="generic.svg")

    assert match.cover == THUMBNAIL_COVER
    assert match.title == TITLE


def test_closed_front_cover_keeps_thumbnail_cover(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    mock_details_by_id(requests_mock, {"100234881": DETAIL_HTML})
    closed_viewer = VIEWER_HTML.replace(b"'o':true, 'pid':100234882", b"'o':false, 'pid':100234882")
    assert closed_viewer != VIEWER_HTML
    requests_mock.get(Kotar.VIEWER_URL, content=closed_viewer)

    [match] = Kotar().search("המאה החצויה")

    assert match.cover == THUMBNAIL_COVER


def test_search_with_explicit_zero_results_returns_empty(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=ZERO_HTML)

    assert Kotar().search("שום ספר שלא קיים") == []
    assert requests_mock.call_count == 1


def test_unrecognized_search_page_returns_empty(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, text="<html><body>maintenance page</body></html>")

    assert Kotar().search("המאה החצויה") == []
    assert requests_mock.call_count == 1


def test_search_network_error_returns_empty(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, exc=requests.ConnectionError("connection refused"))

    assert Kotar().search("המאה החצויה") == []


@pytest.mark.parametrize("query", ["9789650729974", "isbn: 978-965-07-2997-4"])
def test_isbn_query_returns_empty_without_a_request(requests_mock, query):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)

    assert Kotar().search(query) == []
    assert requests_mock.call_count == 0


def test_inactive_provider_makes_no_requests(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    provider = Kotar()
    provider.set_status(False)

    assert provider.search("המאה החצויה") == []
    assert requests_mock.call_count == 0


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_search_stops_without_retry(requests_mock, status):
    requests_mock.get(Kotar.SEARCH_URL, status_code=status, text="blocked")

    assert Kotar().search("המאה החצויה") == []
    assert requests_mock.call_count == 1


def test_rate_limited_detail_stops_without_further_requests(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    requests_mock.get(Kotar.DETAIL_URL, status_code=429, text="too many requests")

    assert Kotar().search("המאה החצויה") == []
    detail_requests = [
        request
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Index/Book.aspx"
    ]
    assert len(detail_requests) == 1


def test_viewer_rate_limit_returns_collected_record_with_thumbnail(requests_mock):
    requests_mock.get(Kotar.SEARCH_URL, content=SEARCH_HTML)
    mock_details_by_id(requests_mock, {"100234881": DETAIL_HTML})
    requests_mock.get(Kotar.VIEWER_URL, status_code=429, text="too many requests")

    [match] = Kotar().search("המאה החצויה")

    assert match.cover == THUMBNAIL_COVER
    detail_requests = [
        request
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Index/Book.aspx"
    ]
    assert len(detail_requests) == 1


def test_authors_split_only_on_semicolon_or_newline():
    assert _authors_from_text("יאיר זקוביץ, אביגדור שנאן; דוד טנא\nפנינה גלפז-פלר") == [
        "יאיר זקוביץ, אביגדור שנאן",
        "דוד טנא",
        "פנינה גלפז-פלר",
    ]
    assert _authors_from_text("") == []


def test_publication_year_needs_single_explicit_gregorian_year():
    assert _publication_year('תשע"א - 2011') == 2011
    assert _publication_year("2010 - 2011") is None
    assert _publication_year('תשע"א') is None
    assert _publication_year("") is None


def test_preview_url_requires_open_c1_and_matching_init():
    assert _preview_url(VIEWER_HTML, "100234881") == PREVIEW_COVER
    assert _preview_url(VIEWER_HTML, "100243883") is None
    assert _preview_url(VIEWER_HTML.replace(b"'lbl':'C1'", b"'lbl':'C2'"), "100234881") is None
    assert _preview_url(b"<html><body></body></html>", "100234881") is None


def test_cover_url_only_accepts_cet_over_https():
    assert _cover_url("http://kotarimagesSTG.cet.ac.il/GetPageImg_v2.ashx?Type=thumbnail&nBookID=1") == (
        "https://kotarimagesstg.cet.ac.il/GetPageImg_v2.ashx?Type=thumbnail&nBookID=1"
    )
    assert _cover_url("https://example.org/cover.jpg") is None
    assert _cover_url("https://cet.ac.il.example.org/cover.jpg") is None
    assert _cover_url("") is None


def test_requests_are_paced_across_search_details_and_viewer(
    requests_mock, monkeypatch, real_request_delay
):
    class FakeClock:
        def __init__(self):
            self.now = 0.0
            self.sleeps = []

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.sleeps.append(seconds)
            self.now += seconds

    clock = FakeClock()
    monkeypatch.setattr(provider, "time", clock)
    starts = []

    def search_callback(request, context):
        starts.append(("search", clock.monotonic()))
        return SEARCH_HTML

    def detail_callback(request, context):
        ident = query_param(request, "nBookID")
        starts.append((f"detail:{ident}", clock.monotonic()))
        if ident == "100234881":
            return DETAIL_HTML
        context.status_code = 404
        return b""

    def viewer_callback(request, context):
        starts.append(("viewer", clock.monotonic()))
        return VIEWER_HTML

    requests_mock.get(Kotar.SEARCH_URL, content=search_callback)
    requests_mock.get(Kotar.DETAIL_URL, content=detail_callback)
    requests_mock.get(Kotar.VIEWER_URL, content=viewer_callback)

    records = Kotar().search("המאה החצויה")
    assert records is not None
    assert len(records) == 1
    match = records[0]

    assert match.id == "100234881"
    assert [name for name, _ in starts] == [
        "search",
        "detail:100234881",
        "viewer",
        "detail:100243883",
    ]
    assert Kotar.REQUEST_DELAY == 0.3
    times = [when for _, when in starts]
    gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    assert all(gap >= Kotar.REQUEST_DELAY - 1e-9 for gap in gaps)
    assert gaps == pytest.approx([0.3, 0.3, 0.3])
    assert clock.sleeps == pytest.approx([0.3, 0.3, 0.3])


def test_search_caps_details_at_five_and_fetches_one_viewer(requests_mock):
    text = SEARCH_HTML.decode("utf-8")
    marker = '<div class="bookinfopanel detailed">'
    first_start = text.index(marker)
    second_start = text.index(marker, first_start + 1)
    body_end = text.index("\n</body>", second_start)
    card1 = text[first_start:second_start]
    card2 = text[second_start:body_end]
    extra_cards = [card1.replace("100234881", f"20000000{n}") for n in range(1, 5)]
    page = (
        text[:first_start] + card1 + card2 + "".join(extra_cards) + text[body_end:]
    ).encode("utf-8")
    assert page.count(marker.encode("utf-8")) == 6

    requests_mock.get(Kotar.SEARCH_URL, content=page)

    def detail_callback(request, context):
        ident = query_param(request, "nBookID")
        if ident == "100234881":
            return DETAIL_HTML
        context.status_code = 404
        return b""

    requests_mock.get(Kotar.DETAIL_URL, content=detail_callback)
    requests_mock.get(Kotar.VIEWER_URL, content=VIEWER_HTML)

    records = Kotar().search("המאה החצויה")
    assert records is not None

    assert [record.id for record in records] == ["100234881"]
    detail_ids = [
        query_param(request, "nBookID")
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Index/Book.aspx"
    ]
    assert detail_ids == [
        "100234881",
        "100243883",
        "200000001",
        "200000002",
        "200000003",
    ]
    viewer_ids = [
        query_param(request, "nBookID")
        for request in requests_mock.request_history
        if urlparse(request.url).path == "/KotarApp/Viewer.aspx"
    ]
    assert viewer_ids == ["100234881"]

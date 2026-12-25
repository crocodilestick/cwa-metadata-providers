from pathlib import Path

import pytest
import requests
import requests_mock as rm

import provider
from provider import BASE_URL, MAX_BOOKS, DatabazeKnih

FIXTURES = Path(__file__).parent / "fixtures"
COVERS = "https://www.databazeknih.cz/img/books/45_/455/"
BOOK = "/prehled-knihy/uzasna-zemeplocha-uzasna-plochozem-mort-455"
STORY = "/povidky/cerny-kocour-58197"
EMPTY = "<html><body></body></html>"
IMAGE = {"Content-Type": "image/jpeg"}


# Trimmed from real pages, with the descriptions replaced
def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(provider, "REQUEST_INTERVAL", 0)


@pytest.fixture
def site(requests_mock):
    """The site with one book and one story; every other page is empty."""
    requests_mock.get(rm.ANY, text=EMPTY)
    requests_mock.head(rm.ANY, status_code=302)
    requests_mock.get(f"{BASE_URL}/search?in=books", text=fixture("search_books.html"))
    requests_mock.get(f"{BASE_URL}/search?in=tales", text=fixture("search_stories.html"))
    requests_mock.get(BASE_URL + BOOK, text=fixture("book.html"))
    requests_mock.get(BASE_URL + STORY, text=fixture("story.html"))
    requests_mock.head(COVERS + "big_mort-S4D-455.jpg", headers=IMAGE)
    return requests_mock


def requested_paths(site):
    return [request.path for request in site.request_history]


def test_identity():
    assert DatabazeKnih.__id__ == "databazeknih"


def test_book_becomes_meta_record(site):
    [match] = DatabazeKnih().search("mort")  # the page of the other hit is empty

    assert match.id == "455"
    assert match.title == "Mort"
    assert match.authors == ["Terry Pratchett"]
    assert match.url == BASE_URL + BOOK
    assert match.description == "<p>První odstavec &amp; ukázka.</p><p>Druhý odstavec.</p>"
    assert (match.series, match.series_index) == ("Úžasná Zeměplocha", 4.0)
    assert match.publisher == "Talpress"
    assert match.publishedDate == "1994-01-01"
    assert match.rating == 5
    assert match.languages == ["Czech"]
    assert match.tags == ["Literatura světová", "Humor", "Fantasy"]
    assert match.identifiers == {"databazeknih": BOOK.rsplit("/", 1)[-1], "isbn": "80-85609-55-X"}
    assert match.source.id == "databazeknih"


def test_story_has_its_author_in_the_nominative(site):
    *_, match = DatabazeKnih().search("cerny kocour")

    assert (match.title, match.authors) == ("Černý kocour", ["Iva Hoňková"])
    assert match.description == "<p>Popis povídky.</p><p>Z knihy: Pověsti o čertech</p>"
    assert match.publishedDate == "2007-01-01"
    assert match.rating == 4
    assert match.tags == ["Povídky"]
    # CWA links the databazeknih identifier to /knihy/<id>, which is wrong for a story
    assert match.identifiers == {}


@pytest.mark.parametrize("query, expected", [
    ("Mort Terry Pratchett", [BOOK, "/prehled-knihy/smrt-422651"]),
    ("Smrt", ["/prehled-knihy/smrt-422651", BOOK]),
])
def test_books_are_ordered_by_similarity_without_unrelated_stories(site, query, expected):
    assert DatabazeKnih()._find(query) == expected


def test_search_fetches_a_limited_number_of_books(site):
    links = "".join(f"<a type='book' href='/prehled-knihy/kniha-{i}'>Kniha</a>" for i in range(20))
    site.get(f"{BASE_URL}/search?in=books", text=links)

    DatabazeKnih().search("kniha")

    assert len([path for path in requested_paths(site) if path.startswith("/prehled-knihy/")]) == MAX_BOOKS


def test_isbn_redirects_to_the_book(site):
    site.get(f"{BASE_URL}/search?in=books", status_code=302, headers={"Location": BASE_URL + BOOK})

    [match] = DatabazeKnih().search("9788085609554")

    assert match.title == "Mort"


@pytest.mark.parametrize("link, title", [
    (f"{BASE_URL}{BOOK}", "Mort"),
    (f"{BASE_URL}/knihy/uzasna-zemeplocha-uzasna-plochozem-mort-455?tab=1", "Mort"),
    (f"{BASE_URL}{STORY}", "Černý kocour"),
])
def test_pasted_link_skips_the_search(site, link, title):
    [match] = DatabazeKnih().search(link)

    assert match.title == title
    assert "/search" not in requested_paths(site)


def test_medium_cover_when_there_is_no_large_one(site):
    site.head(COVERS + "big_mort-S4D-455.jpg", status_code=302, headers={"Location": COVERS + "mort-S4D-455.jpg"})
    site.head(COVERS + "mid_mort-S4D-455.jpg", headers=IMAGE)
    [match] = DatabazeKnih().search(BASE_URL + BOOK)
    assert match.cover == COVERS + "mid_mort-S4D-455.jpg"


def test_large_cover_and_thumbnail_fallback(site):
    [match] = DatabazeKnih().search(BASE_URL + BOOK)
    assert match.cover == COVERS + "big_mort-S4D-455.jpg"

    site.head(COVERS + "big_mort-S4D-455.jpg", exc=requests.ConnectionError)
    [match] = DatabazeKnih().search(BASE_URL + BOOK)
    assert match.cover == COVERS + "mort-S4D-455.jpg"


def test_placeholder_cover_is_not_used(site):
    page = fixture("book.html").replace("45_/455/mort-S4D-455.jpg", "empty_n.jpg")
    site.get(BASE_URL + BOOK, text=page)
    [match] = DatabazeKnih().search(BASE_URL + BOOK, generic_cover="generic.svg")
    assert match.cover == "generic.svg"


def test_no_results_page_gives_no_records(requests_mock):
    requests_mock.register_uri(rm.ANY, rm.ANY, text=EMPTY)
    assert DatabazeKnih().search("zzqx no such book 000") == []


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.register_uri(rm.ANY, rm.ANY, exc=requests.ConnectionError)
    assert DatabazeKnih().search("mort") == []


def test_inactive_provider_makes_no_requests(site):
    databazeknih = DatabazeKnih()
    databazeknih.set_status(False)
    assert databazeknih.search("mort") == []
    assert site.call_count == 0

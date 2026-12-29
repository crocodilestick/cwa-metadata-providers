import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import provider as provider_module
from provider import COVER_URL, Nli, SEARCH_URL, is_valid_isbn, normalize_isbn

FIXTURES = Path(__file__).parent / "fixtures"

HARRY_DESCRIPTION = "בקצה מסדרון דומם ניצבת דלת. הדלת הזאת רודפת את הארי פוטר בחלומותיו. מדוע הוא מתעורר באמצע הלילה בצרחות אימה? הנה רק כמה מהדברים שמטרידים את הארי השנה:* מורָה להתגוננות מפני כוחות האופל, בעלת אישיות של דבש מורעל* גמדון-בית ממורמר ונוטף ארס* רון בתפקיד השומר בקבוצת הקווידיץ' של גריפינדור* האימה של בחינות הבגרות בסוף שנה ... וכמובן, גם האיום הגובר מצד זה-שאין-לנקוב-בשמו. בכרך החמישי, והעשיר ביותר עד כה בסידרת שבעת הספרים של ג'יי. קיי. רולינג, הארי פוטר נאלץ להתמודד עם הממשל ההפכפך של עולם הקסמים ועם אוזלת ידם של השלטונות בהוגוורטס. למרות זאת (ואולי בזכות זאת) הוא מגלה בחבריו עומקים שלא הכיר עד כה, וזוכה לקבל מהם כוח, נאמנות חסרת גבולות והקרבה קשה מנשוא. ולצד כל הקשיים וההרפתקאות – הארי בן ה - 15 טועם את טעמה ראשונה של נשיקה ראשונה ואהבת נעורים. העלילה כבדה (וגם הספר שוקל לא מעט), אבל הקוראים יגמעו כל מילה בשקיקה, וכשיגיע הזמן להיפרד מהוגוורטס, גם הם, כמו הארי, ישתוקקו כבר לעלות על הרכבת הבאה בחזרה לשם. -- אתר עברית"


def fixture_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fixture_text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def answer(requests_mock, name):
    requests_mock.get(SEARCH_URL, json=fixture_json(name))


@pytest.fixture(autouse=True)
def reset_cover_state():
    provider_module._COVER_CACHE.clear()
    provider_module._last_cover_probe_at = None
    yield
    provider_module._COVER_CACHE.clear()
    provider_module._last_cover_probe_at = None


def cover_url(isbn):
    return COVER_URL.format(isbn=isbn)


def mock_cover_hit(requests_mock, isbn):
    requests_mock.get(
        cover_url(isbn),
        status_code=200,
        headers={"Content-Type": "image/jpeg"},
        content=b"\xff\xd8\xff\xd9",
    )


def mock_cover_placeholder(requests_mock, isbn, status_code=200):
    requests_mock.get(
        cover_url(isbn),
        status_code=status_code,
        content=(FIXTURES / "syndetics_noimage.html").read_bytes(),
        headers={"Content-Type": "text/html;charset=utf-8"},
    )


def cover_requests(requests_mock):
    return [request for request in requests_mock.request_history if "syndetics.com" in request.url]

def test_identity_and_flags():
    provider = Nli()
    assert provider.__id__ == "nli"
    assert provider.__name__ == "National Library of Israel"
    assert provider.MAX_RESULTS == 5
    assert provider.title_alone is True
    assert provider.MAX_ISBN_PROBES_PER_RECORD == 4
    assert provider.MAX_COVER_PROBES == 8
    assert provider_module.MAX_ISBN_PROBES_PER_RECORD == 4
    assert provider_module.MAX_COVER_PROBES == 8


def test_harry_record_maps_all_fields(requests_mock):
    answer(requests_mock, "search_harry.json")
    mock_cover_hit(requests_mock, "965511564X")

    records = Nli().search("הארי פוטר ומסדר עוף החול", generic_cover="generic_cover.svg")

    assert [record.id for record in records] == [
        "99309317508422",
        "99477654908422",
        "996402079908422",
    ]
    match = records[0]
    assert match.id == "99309317508422"
    assert match.title == "הארי פוטר ומסדר עוף החול"
    assert match.authors == ["רולינג, ג'יי. קיי."]
    assert match.url == (
        "https://nli.primo.exlibrisgroup.com/discovery/fulldisplay"
        "?docid=alma99309317508422&context=L&vid=972NNL_ULI_C:MAIN&lang=en"
    )
    assert match.cover == (
        "https://proxy-eu.hosted.exlibrisgroup.com/exl_rewrite/syndetics.com/index.php"
        "?client=primo&isbn=965511564X/lc.jpg"
    )
    assert match.description == HARRY_DESCRIPTION
    assert match.publisher == "משכל"
    assert match.publishedDate == "2003-01-01"
    assert match.rating == 0
    assert match.languages == ["Hebrew"]
    assert match.tags == [
        "Granger, Hermione (Fictitious character)",
        "Potter, Harry (Fictitious character)",
        "Weasley, Ron (Fictitious character)",
        "English literature Translations into Hebrew -- 21st century",
        "Hogwarts School of Witchcraft and Wizardry (Imaginary organization) Juvenile fiction",
        "Magic Juvenile fiction",
        "Schools Juvenile fiction",
        "Wizards Juvenile fiction",
        "England Juvenile fiction",
        "Translations into Hebrew",
        "Juvenile fiction",
        "Young adult fiction",
    ]
    assert match.series == "ספרי עלית הגג"
    assert match.series_index == 5
    assert match.identifiers == {"nli": "99309317508422", "isbn": "965511564X"}
    assert match.source.id == "nli"
    assert match.source.description == "National Library of Israel"
    assert match.source.link == "https://www.nli.org.il"

    assert [request.url for request in cover_requests(requests_mock)] == [cover_url("965511564X")]

    second = records[1]
    assert second.title == "הארי פוטר : ומסדר עוף החול"
    assert second.cover == "generic_cover.svg"
    assert second.identifiers == {"nli": "99477654908422"}
    assert second.series == "הארי פוטר ; 5"
    assert second.series_index == 0


def test_invalid_isbn_is_dropped_and_cover_falls_back(requests_mock):
    answer(requests_mock, "search_harry.json")
    mock_cover_hit(requests_mock, "965511564X")

    records = Nli().search("הארי פוטר ומסדר עוף החול", generic_cover="generic_cover.svg")

    match = records[2]
    assert match.id == "996402079908422"
    assert match.title == "هاري بوتر وجماعة العنقاء"
    assert match.authors == ["رولينج، ج. ك.،"]
    assert match.publisher == "نهضة مصر،"
    assert match.languages == ["Arabic"]
    assert match.identifiers == {"nli": "996402079908422"}
    assert match.cover == "generic_cover.svg"
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url("965511564X")]


def test_isbn_checksum_validation():
    assert is_valid_isbn("965511564X")
    assert is_valid_isbn("9789655115642")
    assert is_valid_isbn("0-06-304380-7")
    assert not is_valid_isbn("6221133323512")
    assert not is_valid_isbn("9789655115643")
    assert not is_valid_isbn("965511564")
    assert normalize_isbn("0-06-304380-7") == "0063043807"


def test_tel_bet_yerah_english_record(requests_mock):
    answer(requests_mock, "search_tel_bet_yerah.json")
    mock_cover_placeholder(requests_mock, "9654061864")
    mock_cover_hit(requests_mock, "9654065665")

    records = Nli().search("The Tel Bet Yerah excavations 1994-1995", generic_cover="generic_cover.svg")

    assert [record.id for record in records] == ["99449002308422", "99478136708422"]
    match = records[0]
    assert match.title == "The Tel Bet Yerah excavations, 1994-1995"
    assert match.authors == ["Getzov, Nimrod"]
    assert match.publisher == "Israel Antiquities Authority"
    assert match.publishedDate == "2006-01-01"
    assert match.description == ""
    assert match.languages == ["English"]
    assert match.tags == [
        "Excavations (Archaeology) -- Israel",
        "Bet Yerah, Tel (Israel) -- Antiquities",
        "Eretz Israel -- Antiquities",
    ]
    assert match.series == "IAA reports ; no. 28"
    assert match.series_index == 0
    assert match.identifiers == {"nli": "99449002308422", "isbn": "9654061864"}
    assert match.cover == (
        "https://proxy-eu.hosted.exlibrisgroup.com/exl_rewrite/syndetics.com/index.php"
        "?client=primo&isbn=9654065665/lc.jpg"
    )
    assert len((FIXTURES / "syndetics_noimage.html").read_bytes()) == 467
    assert [request.url for request in cover_requests(requests_mock)] == [
        cover_url("9654061864"),
        cover_url("9654065665"),
    ]
    assert match.url == (
        "https://nli.primo.exlibrisgroup.com/discovery/fulldisplay"
        "?docid=alma99449002308422&context=L&vid=972NNL_ULI_C:MAIN&lang=en"
    )
    assert records[1].identifiers == {"nli": "99478136708422"}
    assert records[1].cover == "generic_cover.svg"


def test_non_book_docs_are_filtered_order_kept_and_capped_at_five(requests_mock):
    answer(requests_mock, "search_mixed.json")

    records = Nli().search("Jerusalem", generic_cover="generic_cover.svg")

    assert [record.id for record in records] == [
        "99531508908422",
        "99269898908422",
        "99142091908422",
        "99343017908422",
        "99357667308422",
    ]
    assert [record.title for record in records] == [
        "Jerusalem",
        "Jerusalem.",
        "Jerusalem.",
        "Jerusalem",
        "Jerusalem",
    ]
    returned_ids = {record.id for record in records}
    # Image, video and map records are skipped; the sixth book is dropped by the cap.
    assert "99444663408422" not in returned_ids
    assert "99648494308422" not in returned_ids
    assert "99319674808422" not in returned_ids
    assert "99342939208422" not in returned_ids
    assert cover_requests(requests_mock) == []


def test_n_d_multilanguage_multiyear_and_series_index(requests_mock):
    answer(requests_mock, "search_fallbacks.json")
    mock_cover_hit(requests_mock, "1585673439")

    records = Nli().search("Bialik", generic_cover="generic_cover.svg")

    assert [record.id for record in records] == [
        "99653657308422",
        "99706907408422",
        "99658860208422",
    ]
    no_date = records[0]
    assert no_date.title == "Bialik"
    assert no_date.publishedDate is None
    assert no_date.languages == ["Hungarian"]
    assert no_date.description == ""
    assert no_date.identifiers == {"nli": "99653657308422"}

    multilingual = records[1]
    assert multilingual.title == "C.N. Bialik : selected poems"
    assert multilingual.languages == ["English", "Hebrew"]
    assert multilingual.publishedDate == "2004-01-01"
    assert multilingual.series == "Jewish classics"
    assert multilingual.series_index == 0
    assert multilingual.identifiers == {"nli": "99706907408422", "isbn": "1585673439"}
    assert multilingual.cover == cover_url("1585673439")
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url("1585673439")]

    multiyear = records[2]
    assert multiyear.title == "Poemas"
    assert multiyear.publishedDate is None
    assert multiyear.languages == ["Spanish"]
    assert multiyear.series == "Biblioteca Israel. Ediciones judías en castellano ; 4"
    assert multiyear.series_index == 4
    assert multiyear.tags == [
        "Hebrew poetry Translations into Spanish",
        "Translations into Spanish",
    ]
    assert multiyear.publisher == "Editorial Israel"
    assert multiyear.authors == ["Bialik, Hayyim Nahman"]


def test_creator_fallback_strips_search_form_and_role(requests_mock):
    answer(requests_mock, "search_creator_fallback.json")

    [match] = Nli().search("Herzl", generic_cover="generic_cover.svg")

    assert match.title == "Herzl."
    assert match.authors == ["ha-Bonim Deror (North America)"]
    assert match.publisher == "[Habonim Labor Zionist Youth]"
    assert match.publishedDate == "1950-01-01"
    assert match.description == (
        '"Objective: to create a picture of Herzl the man, and look through his life and '
        'activities, the concept and ideology of the World Zionist Movement"--page 1.'
    )
    assert match.tags == [
        "Herzl, Theodor, 1860-1904 -- Study and teaching",
        "Zionist Organization",
        "ha-Bonim Deror (North America)",
        "Jews -- Education -- North America",
        "Zionism -- North America",
    ]
    assert match.identifiers == {"nli": "99621377408422"}
    assert match.cover == "generic_cover.svg"
    assert cover_requests(requests_mock) == []


def test_publisher_fallback_uses_display_publisher(requests_mock):
    answer(requests_mock, "search_publisher_fallback.json")

    [match] = Nli().search("לשון ורפואה בתנ\"ך", generic_cover="generic_cover.svg")

    assert match.title == 'לשון ורפואה בתנ"ך; פשוטו של מקרא.'
    assert match.authors == ["מרגלית, דוד"]
    assert match.publisher == "Tel Aviv"
    assert match.publishedDate == "1950-01-01"
    assert match.languages == ["Hebrew"]
    assert match.tags == ["Bible", "Medicine -- Religious aspects -- Judaism"]
    assert match.description == ""
    assert match.series is None
    assert match.series_index == 0
    assert match.cover == "generic_cover.svg"
    assert cover_requests(requests_mock) == []


def test_multiple_descriptions_are_joined(requests_mock):
    answer(requests_mock, "search_multi_description.json")
    mock_cover_hit(requests_mock, "8478887423")

    [match] = Nli().search("Harry Potter", generic_cover="generic_cover.svg")

    assert match.description == (
        "Las tediosas vacaciones de verano en la casa de los tíos de Harry todavía no han "
        "acabado cuando Harry presiente que algo extraño está sucediento en academia Hogwarts. "
        "Cuando por fin comienza otro curso en el famoso colegio de magia y hechicería, sus "
        "temores vuelven realidad.\n\nAs Harry faces his upcoming fifth year at Hogwarts "
        "Academy, there are increasing rumors of dark times coming and of Lord Voldemort's "
        "return to power, and a secret anti-Voldemort society, The Order of the Phoenix, "
        "begins meeting again."
    )
    assert match.series == "Serie Harry Potter ; 5"
    assert match.series_index == 5
    assert match.languages == ["Spanish"]
    assert match.identifiers == {"nli": "99626333308422", "isbn": "8478887423"}
    assert match.cover == cover_url("8478887423")


def test_duplicate_descriptions_are_dropped(requests_mock):
    data = fixture_json("search_multi_description.json")
    descriptions = data["docs"][0]["pnx"]["display"]["description"]
    data["docs"][0]["pnx"]["display"]["description"] = [descriptions[0], descriptions[0], descriptions[1]]
    requests_mock.get(SEARCH_URL, json=data)
    mock_cover_hit(requests_mock, "8478887423")

    [match] = Nli().search("Harry Potter", generic_cover="generic_cover.svg")

    assert match.description == descriptions[0] + "\n\n" + descriptions[1]


def test_abstract_is_used_when_display_description_is_missing(requests_mock):
    data = fixture_json("search_creator_fallback.json")
    pnx = data["docs"][0]["pnx"]
    del pnx["display"]["description"]
    requests_mock.get(SEARCH_URL, json=data)

    [match] = Nli().search("Herzl", generic_cover="generic_cover.svg")

    assert match.description == pnx["addata"]["abstract"][0]
    assert match.description.startswith('"Objective: to create a picture of Herzl the man')


def test_isbn_query_is_not_short_circuited(requests_mock):
    answer(requests_mock, "search_isbn.json")
    mock_cover_hit(requests_mock, "965511564X")

    records = Nli().search("9789655115642")

    search_requests = [request for request in requests_mock.request_history if request.url.startswith(SEARCH_URL)]
    assert len(search_requests) == 1
    params = parse_qs(urlparse(search_requests[0].url).query)
    assert params["q"] == ["any,contains,9789655115642"]
    assert [record.id for record in records] == ["993151022408422", "99309317508422"]
    assert records[0].title == "הארי פוטר ומסדר עוף החול"
    assert records[1].identifiers == {"nli": "99309317508422", "isbn": "965511564X"}
    assert records[0].cover == cover_url("965511564X")
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url("965511564X")]


def test_cover_probe_first_isbn_image_hit(requests_mock):
    answer(requests_mock, "search_harry.json")
    mock_cover_hit(requests_mock, "965511564X")

    records = Nli().search("הארי פוטר ומסדר עוף החול", generic_cover="generic_cover.svg")

    assert records[0].cover == cover_url("965511564X")
    probes = cover_requests(requests_mock)
    assert [request.url for request in probes] == [cover_url("965511564X")]
    assert probes[0].headers["User-Agent"].startswith("Mozilla/5.0")


def test_all_isbns_placeholders_uses_generic_after_four_probes(requests_mock):
    answer(requests_mock, "search_tel_bet_yerah.json")
    isbns = ["9654061864", "9654065665", "9789654061865", "9789654065665"]
    for isbn in isbns:
        mock_cover_placeholder(requests_mock, isbn)

    records = Nli().search("The Tel Bet Yerah excavations 1994-1995", generic_cover="generic_cover.svg")

    assert [record.cover for record in records] == ["generic_cover.svg", "generic_cover.svg"]
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url(isbn) for isbn in isbns]


def test_per_record_candidate_cap_is_four(requests_mock):
    answer(requests_mock, "search_multi_description.json")
    first_four = ["8478887423", "847888744X", "8478888535", "8478888756"]
    fifth = "8478888845"
    for isbn in first_four:
        mock_cover_placeholder(requests_mock, isbn)
    mock_cover_hit(requests_mock, fifth)

    [match] = Nli().search("Harry Potter", generic_cover="generic_cover.svg")

    assert match.cover == "generic_cover.svg"
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url(isbn) for isbn in first_four]


def test_global_cover_probe_budget_is_eight(requests_mock):
    answer(requests_mock, "search_many_isbns.json")
    isbns = [
        "1583308644",
        "0967471605",
        "9780967471600",
        "1467553891",
        "9781467553896",
        "164739628X",
        "9781647396282",
        "9781647396275",
        "1647393825",
        "9781647393823",
        "9781647396107",
    ]
    for isbn in isbns:
        mock_cover_placeholder(requests_mock, isbn)

    records = Nli().search("cookbook", generic_cover="generic_cover.svg")

    assert len(records) == 5
    assert [record.cover for record in records] == ["generic_cover.svg"] * 5
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url(isbn) for isbn in isbns[:8]]


@pytest.mark.parametrize("status", [403, 429])
def test_cover_probe_blocked_stops_further_probing(requests_mock, status):
    answer(requests_mock, "search_many_isbns.json")
    requests_mock.get(
        cover_url("1583308644"),
        status_code=status,
        content=(FIXTURES / "syndetics_noimage.html").read_bytes(),
        headers={"Content-Type": "text/html;charset=utf-8"},
    )

    records = Nli().search("cookbook", generic_cover="generic_cover.svg")

    assert len(records) == 5
    assert [record.cover for record in records] == ["generic_cover.svg"] * 5
    assert [request.url for request in cover_requests(requests_mock)] == [cover_url("1583308644")]

    again = Nli().search("cookbook", generic_cover="generic_cover.svg")
    assert [record.cover for record in again] == ["generic_cover.svg"] * 5
    assert [request.url for request in cover_requests(requests_mock)] == [
        cover_url("1583308644"),
        cover_url("1583308644"),
    ]


def test_cover_probe_cache_avoids_second_search_probes(requests_mock):
    answer(requests_mock, "search_tel_bet_yerah.json")
    mock_cover_placeholder(requests_mock, "9654061864")
    mock_cover_hit(requests_mock, "9654065665")

    first = Nli().search("The Tel Bet Yerah excavations 1994-1995", generic_cover="generic_cover.svg")
    second = Nli().search("The Tel Bet Yerah excavations 1994-1995", generic_cover="generic_cover.svg")

    assert first[0].cover == cover_url("9654065665")
    assert second[0].cover == cover_url("9654065665")
    assert [request.url for request in cover_requests(requests_mock)] == [
        cover_url("9654061864"),
        cover_url("9654065665"),
    ]


def test_no_valid_isbn_uses_generic_cover_without_probes(requests_mock):
    answer(requests_mock, "search_creator_fallback.json")

    [match] = Nli().search("Herzl", generic_cover="generic_cover.svg")

    assert match.cover == "generic_cover.svg"
    assert cover_requests(requests_mock) == []


def test_cover_cache_is_bounded():
    provider_module._COVER_CACHE.clear()
    for index in range(provider_module.COVER_CACHE_LIMIT + 10):
        provider_module._store_cover_result(f"isbn{index}", True)
    assert len(provider_module._COVER_CACHE) == provider_module.COVER_CACHE_LIMIT
    assert "isbn0" not in provider_module._COVER_CACHE


def test_request_shape(requests_mock):
    answer(requests_mock, "search_empty.json")

    Nli().search("הארי פוטר ומסדר עוף החול")

    request = requests_mock.last_request
    assert request.method == "GET"
    url = urlparse(request.url)
    assert f"{url.scheme}://{url.netloc}{url.path}" == SEARCH_URL
    params = parse_qs(url.query, keep_blank_values=True)
    assert params == {
        "acTriggered": ["false"],
        "blendFacetsSeparately": ["false"],
        "citationTrailFilterByAvailability": ["true"],
        "disableCache": ["false"],
        "getMore": ["0"],
        "inst": ["972NNL_ULI_C"],
        "isCDSearch": ["false"],
        "lang": ["en"],
        "limit": ["10"],
        "newspapersActive": ["false"],
        "newspapersSearch": ["false"],
        "offset": ["0"],
        "otbRanking": ["false"],
        "pcAvailability": ["true"],
        "q": ["any,contains,הארי פוטר ומסדר עוף החול"],
        "rapido": ["false"],
        "refEntryActive": ["false"],
        "rtaLinks": ["true"],
        "scope": ["ULIC"],
        "searchInFulltextUserSelection": ["true"],
        "skipDelivery": ["Y"],
        "sort": ["rank"],
        "tab": ["ULIC_slot"],
        "vid": ["972NNL_ULI_C:MAIN"],
    }
    assert request.headers["Accept"] == "application/json"
    assert request.headers["User-Agent"].startswith("Mozilla/5.0")


def test_empty_results_returns_empty_list(requests_mock):
    answer(requests_mock, "search_empty.json")

    assert Nli().search("zzqqxxnoresult987654321") == []
    assert requests_mock.call_count == 1


def test_cloudflare_challenge_html_returns_empty_list(requests_mock):
    requests_mock.get(SEARCH_URL, text=fixture_text("cloudflare_403.html"), headers={"Content-Type": "text/html"})

    assert Nli().search("Harry Potter") == []
    assert requests_mock.call_count == 1


def test_malformed_json_returns_empty_list(requests_mock):
    requests_mock.get(SEARCH_URL, text="{not json", headers={"Content-Type": "application/json"})

    assert Nli().search("Harry Potter") == []
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_status_returns_empty_list(requests_mock, status):
    requests_mock.get(
        SEARCH_URL,
        status_code=status,
        text=fixture_text("cloudflare_403.html"),
        headers={"Content-Type": "text/html"},
    )

    assert Nli().search("Harry Potter") == []
    assert requests_mock.call_count == 1


def test_network_error_returns_empty_list(requests_mock):
    requests_mock.get(SEARCH_URL, exc=requests.ConnectionError("connection refused"))

    assert Nli().search("Harry Potter") == []
    assert requests_mock.call_count == 1


def test_inactive_provider_or_blank_query_makes_no_requests(requests_mock):
    provider = Nli()
    provider.set_status(False)

    assert provider.search("Harry Potter") == []
    assert Nli().search("") == []
    assert Nli().search("   ") == []
    assert requests_mock.call_count == 0

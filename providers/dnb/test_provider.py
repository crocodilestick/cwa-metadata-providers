from pathlib import Path

import requests_mock as rm

from cps.services import bookshop_metadata
from provider import DNB

# Trimmed from a real DNB response
WALDLAEUFER = (Path(__file__).parent / "fixtures" / "waldlaeufer.xml").read_bytes()


def test_identity():
    assert DNB.__id__ == "dnb"


def test_no_results_page_gives_no_records(requests_mock):
    """A store that finds nothing (empty page, empty JSON) must not raise."""
    requests_mock.register_uri(rm.ANY, rm.ANY, text="<html><body></body></html>", headers={"Content-Type": "text/html"})
    records = DNB().search("zzqx no such book 000", "", "en")
    assert not records


def test_language_uses_the_locale_cwa_passes_in(requests_mock, monkeypatch):
    """CWA fetches metadata for new books outside a request, where get_locale() has no locale."""
    asked = []
    monkeypatch.setattr(bookshop_metadata, "get_language_name",
                        lambda locale, code: asked.append((locale, code)) or "Deutsch")
    requests_mock.register_uri(rm.ANY, rm.ANY, content=WALDLAEUFER)
    records = DNB().search("isbn:9783596800148", "", "de")
    assert asked == [("de", "deu")]
    assert len(records) == 1
    assert records[0].title == "Die Waldläufer"
    assert records[0].languages == ["Deutsch"]

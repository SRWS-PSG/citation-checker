import json
from email.utils import formatdate

import pytest
import requests

from refaudit.arxiv import ArxivClient
from refaudit.bibtex_parser import load_bibtex_entries
from refaudit.budget import NO_BUDGET, TimeBudget
from refaudit.crossref import CrossrefClient
from refaudit.report import make_json_report
from refaudit.transport import LookupLog, get


def response(status, payload=None, retry=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload or {}).encode()
    if retry:
        result.headers["Retry-After"] = retry
    return result


@pytest.fixture
def waits(monkeypatch):
    sleeps = []
    monkeypatch.setattr("refaudit.transport.time.sleep", sleeps.append)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    return sleeps


@pytest.mark.parametrize(("header", "delay"), [
    (None, 1), ("0", 1), ("5", 5), (formatdate(1010, usegmt=True), 10), ("bad", 1),
])
def test_recovery(monkeypatch, waits, header, delay):
    monkeypatch.setattr("refaudit.transport.time.time", lambda: 1000)
    replies = iter([response(429, retry=header), response(200)])
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: next(replies))
    log = LookupLog()
    assert get(requests.Session(), "url", NO_BUDGET, log, "pubmed").status_code == 200
    assert log.answered == {"pubmed"} and not log.failed
    assert waits == [delay]


@pytest.mark.parametrize(("code", "retry", "seconds", "expected"), [
    (429, None, 100, [1, 2, 4, 8]), (503, None, 100, [1, 2, 4, 8]),
    (500, "61", 100, []), (429, "4", 4, []), (502, None, 1.5, []),
    (404, None, 100, []), (400, None, 100, []), (406, None, 100, []),
    (422, None, 100, []), (451, None, 100, []),
    (410, None, 100, []), (401, None, 100, []), (403, None, 100, []), (408, None, 100, []),
])
def test_limits(monkeypatch, waits, code, retry, seconds, expected):
    calls = []

    def fake(*args, **kwargs):
        calls.append(1)
        return response(code, retry=retry)

    monkeypatch.setattr(requests.Session, "get", fake)
    log = LookupLog()
    with pytest.raises(requests.HTTPError):
        get(requests.Session(), "url", TimeBudget(seconds), log, "jalc")
    assert waits == expected and len(calls) == 1 + len(expected)
    if code in {400, 404, 406, 410}:
        assert log.answered == {"jalc"} and not log.failed
    else:
        assert log.failed == {"jalc": f"HTTP {code}"} and not log.answered


def test_skip_failed_source_until_reset(monkeypatch, waits):
    log = LookupLog()
    log.fail("pubmed", "HTTP 503")
    session = requests.Session()
    with pytest.raises(requests.ConnectionError):
        get(session, "url", NO_BUDGET, log, "pubmed")
    assert not waits and log.failed == {"pubmed": "HTTP 503"}
    log.reset()
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(200))
    assert get(session, "url", NO_BUDGET, log, "pubmed").status_code == 200


def test_other_request_exception(monkeypatch, waits):
    error = requests.TooManyRedirects()
    replies = iter([error])

    def fake(*args, **kwargs):
        raise next(replies)

    monkeypatch.setattr(requests.Session, "get", fake)
    log = LookupLog()
    with pytest.raises(requests.TooManyRedirects) as caught:
        get(requests.Session(), "url", NO_BUDGET, log, "pubmed")
    assert caught.value is error and not waits
    assert log.failed == {"pubmed": "TooManyRedirects"}


@pytest.mark.parametrize("error", [
    requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
])
def test_private_exception(monkeypatch, waits, error, caplog):
    caplog.set_level("INFO")
    def fake(*args, **kwargs):
        raise error("https://example.com/?email=user@example.com")

    monkeypatch.setattr(requests.Session, "get", fake)
    client = CrossrefClient()
    assert client.get_work("10.1234/test") is None
    assert waits == [1]
    assert client.lookup_log.failed == {"crossref": error.__name__}
    assert "@" not in caplog.text


def test_expired_arxiv_and_unlimited_cli(monkeypatch, waits):
    calls = []

    def fake(*args, **kwargs):
        calls.append(kwargs["timeout"])
        return response(429)

    monkeypatch.setattr(requests.Session, "get", fake)
    client = ArxivClient(budget=TimeBudget(0))
    assert client.lookup_by_id("2307.06464") is None
    assert calls == [10] and not waits
    assert NO_BUDGET.remaining == float("inf")
    assert NO_BUDGET.http_timeout() == 10
    json.dumps(NO_BUDGET.diagnostics(), allow_nan=False)


@pytest.mark.parametrize("text", ["DOI: 10.1234/test", "A study of fictional examples"])
@pytest.mark.parametrize("code", [429, 404])
def test_failure_vs_miss(monkeypatch, waits, text, code):
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(code))
    result = CrossrefClient().check_one(text)
    assert not result.retraction_checked
    if code == 429:
        assert result.status == result.note == "lookup_failed"
        assert result.verification_status == "partial"
        assert result.source_errors["crossref"] == "HTTP 429"
        if text.startswith("DOI"):
            assert result.doi == "10.1234/test"
            assert result.source_errors["doi.org"] == "HTTP 429"
        else:
            assert result.source_errors["pubmed"] == "HTTP 429"
    else:
        assert result.status == "not_found"
        assert "crossref" in result.sources_checked
        assert not result.source_errors


BIB = """@article{k, title={Cloud patterns}, author={Moss, Anne},
journal={Weather}, volume={3}, number={2}, year={2020}, doi={10.1234/cloud}}"""
WORK = {
    "DOI": "10.1234/cloud", "author": [{"family": "Moss"}], "title": ["Cloud patterns"],
    "container-title": ["Weather"], "volume": "3", "issue": "2",
    "issued": {"date-parts": [[2020]]},
}


def unreadable():
    result = response(200)
    result._content = b"<html>Maintenance"
    return result


@pytest.mark.parametrize(("source", "lookup"), [
    ("crossref", lambda c: c.get_work("10.1234/test")),
    ("pubmed", lambda c: c._pubmed._get_json("url", {})),
    ("jalc", lambda c: c._jalc._get({})),
    ("nlm-catalog", lambda c: c._nlm._get_json("url", {})),
    ("doi-ra", lambda c: c._resolver.detect_ra("10.1234/test")),
    ("datacite", lambda c: c._resolver.resolve_via_datacite("10.1234/test")),
    ("arxiv", lambda c: c._arxiv._get_xml({})),
])
def test_unreadable_response(monkeypatch, waits, source, lookup):
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: unreadable())
    client = CrossrefClient()
    assert lookup(client) is None
    reason = "ParseError" if source == "arxiv" else "JSONDecodeError"
    assert client.lookup_log.failed == {source: reason}


def test_unreadable_efetch(monkeypatch, waits):
    replies = iter([response(200, {"result": {"1": {}}}), unreadable(), unreadable()])
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: next(replies))
    client = CrossrefClient()
    client._pubmed._fetch_details(["1"])
    client._nlm._fetch_aliases("1")
    assert client.lookup_log.failed == {"pubmed": "ParseError", "nlm-catalog": "ParseError"}


def test_publisher_html_is_answered(monkeypatch, waits):
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: unreadable())
    client = CrossrefClient()
    assert client._resolver.resolve_via_content_negotiation("10.1234/test") is None
    assert client.lookup_log.answered == {"doi.org"} and not client.lookup_log.failed


def test_failed_source_excluded_after_answer(monkeypatch, waits):
    client = CrossrefClient()

    def fake(self, url, **kwargs):
        if "doiRA" in url:
            return response(200, [{"RA": "JaLC"}])
        return response(403)

    monkeypatch.setattr(requests.Session, "get", fake)
    result = client.check_one("doi:10.1234/test")
    assert result.sources_checked == []
    assert result.source_errors == {"doi.org": "HTTP 403"}


@pytest.mark.parametrize("target", ["work", "updates", "broken-json"])
def test_retry_same_entry_and_cached_sources(monkeypatch, waits, target):
    broken = True

    def fake(self, url, **kwargs):
        if "doiRA" in url:
            return response(200, [{"RA": "Crossref"}])
        work = "/works/" in url
        if broken and work == (target == "work"):
            return unreadable() if target == "broken-json" else response(429)
        return response(200, {"message": WORK if work else {"items": []}})

    monkeypatch.setattr(requests.Session, "get", fake)
    client = CrossrefClient()
    entry = load_bibtex_entries(BIB)[0][0]
    first = client.check_entry(entry)
    assert first.verification_status == "partial"
    assert make_json_report([first], [])["results"][0]["retracted"] is None
    if target != "work":
        assert first.status == "found" and not first.retraction_checked
        reason = "JSONDecodeError" if target == "broken-json" else "HTTP 429"
        assert first.source_errors == {"crossref-updates": reason}
        assert "crossref-updates" not in first.sources_checked
        assert WORK["DOI"] not in client._retraction_cache
    else:
        assert first.status == "lookup_failed"
    broken = False
    second = client.check_entry(entry)
    assert second.status == "found" and second.retraction_checked
    assert second.verification_status == "complete" and not second.source_errors
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("cache miss"))
    assert client.check_entry(entry).sources_checked == ["crossref", "crossref-updates"]


def test_budget_prevents_updates(monkeypatch, waits):
    client = CrossrefClient(budget=TimeBudget(0))
    monkeypatch.setattr(client, "_resolve_doi_work", lambda doi: (WORK, "doi-crossref"))
    result = client.check_entry(load_bibtex_entries(BIB)[0][0])
    assert not result.retraction_checked and result.verification_status == "partial"
    assert result.source_errors == {"crossref-updates": "budget"}


@pytest.mark.parametrize(("author", "status"), [("Moss", "found"), ("Other", "likely_wrong")])
def test_search_with_failed_source(monkeypatch, waits, author, status):
    def fake(self, url, **kwargs):
        if "crossref" in url:
            return response(200, {"message": {"items": [WORK]}})
        return response(503)

    monkeypatch.setattr(requests.Session, "get", fake)
    bib = BIB.split(", doi=")[0] + "}"
    entry = load_bibtex_entries(bib.replace("Moss", author))[0][0]
    client = CrossrefClient()
    result = client.check_entry(entry)
    assert result.status == status
    if status == "found":
        assert result.verification_status == "complete" and not result.source_errors
    else:
        assert result.verification_status == "partial"
        assert result.source_errors["pubmed"] == "HTTP 503"
    assert client.check_entry(entry).sources_checked == ["crossref", "crossref-updates"]


def test_alias_failure_then_answer(monkeypatch, waits):
    client = CrossrefClient()
    entry = load_bibtex_entries(BIB.replace("Weather", "Botany").replace("Moss", "Other"))[0][0]
    monkeypatch.setattr(client, "_resolve_doi_work", lambda doi: (WORK, "doi-crossref"))
    monkeypatch.setattr(client, "is_retracted", lambda doi: (False, []))
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(503))
    result = client.check_entry(entry)
    assert result.status == "likely_wrong" and result.retraction_checked
    assert result.source_errors == {"nlm-catalog": "HTTP 503"}
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(200))
    result = client.check_entry(entry)
    assert "nlm-catalog" in client.lookup_log.answered
    assert not result.sources_checked and result.verification_status == "complete"
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("cache miss"))
    client.check_entry(entry)
    assert "nlm-catalog" in client.lookup_log.answered


@pytest.mark.parametrize(("agency", "source"), [
    ("DataCite", "datacite"), ("JaLC", "doi.org"), ("Crossref", "crossref"),
])
def test_agency_failure_and_cached_miss(monkeypatch, waits, agency, source):
    status = 503

    def fake(self, url, **kwargs):
        if "doiRA" in url:
            return response(200, [{"RA": agency}])
        return response(status)

    monkeypatch.setattr(requests.Session, "get", fake)
    client = CrossrefClient()
    text = "doi:10.1234/test"
    result = client.check_one(text)
    assert result.source_errors == {source: "HTTP 503"}
    assert result.status == "lookup_failed"
    status = 404
    assert client.check_one(text).status == "not_found"
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("cache miss"))
    assert client.check_one(text).sources_checked == [source]


def test_metadata_after_ra_failure(monkeypatch, waits):
    def fake(self, url, **kwargs):
        if "doiRA" in url:
            return response(503)
        return response(200, {"message": WORK if "/works/" in url else {"items": []}})

    monkeypatch.setattr(requests.Session, "get", fake)
    entry = load_bibtex_entries(BIB.replace("Moss", "Other"))[0][0]
    result = CrossrefClient().check_entry(entry)
    assert result.status == "likely_wrong"
    assert result.verification_status == "complete" and not result.source_errors


def test_jalc_failure_and_nlm_exclusion(monkeypatch, waits):
    def fake(self, url, **kwargs):
        return response(503 if "japanlinkcenter" in url else 404)

    monkeypatch.setattr(requests.Session, "get", fake)
    client = CrossrefClient()
    entry = load_bibtex_entries("@article{k, title={架空の研究}}")[0][0]
    result = client.check_entry(entry)
    assert result.status == "lookup_failed" and result.source_errors == {"jalc": "HTTP 503"}

    def empty(*args):
        client.lookup_log.fail("nlm-catalog", "HTTP 503")
        return [], None, None, None, [], {}

    monkeypatch.setattr(client, "_collect_candidates_parallel", empty)
    assert client.check_entry(entry).status == "not_found"


def test_no_doi_and_html_title(monkeypatch, waits):
    work = dict(WORK, title=["Clouds &amp; rain"], DOI=None)

    def fake(self, url, **kwargs):
        if "crossref" in url:
            assert "filter" not in kwargs["params"]
            return response(200, {"message": {"items": [work]}})
        return response(404)

    monkeypatch.setattr(requests.Session, "get", fake)
    bib = BIB.split(", doi=")[0].replace("Cloud patterns", "Clouds & rain") + "}"
    result = CrossrefClient().check_entry(load_bibtex_entries(bib)[0][0])
    assert result.status == "found" and result.title == "Clouds & rain"
    assert not result.retraction_checked and result.verification_status == "complete"


@pytest.mark.parametrize("code", [302, 400, 404, 406, 410])
def test_rejected_updates(monkeypatch, waits, code):
    client = CrossrefClient()
    monkeypatch.setattr(client, "_resolve_doi_work", lambda doi: (WORK, "doi-crossref"))
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(code))
    result = client.check_entry(load_bibtex_entries(BIB)[0][0])
    assert result.source_errors == {"crossref-updates": f"HTTP {code}"}
    assert make_json_report([result], [])["results"][0]["retracted"] is None
    assert WORK["DOI"] not in client._retraction_cache


@pytest.mark.parametrize("code", [200, 404])
def test_content_negotiation_after_ra_failure(monkeypatch, waits, code):
    def fake(self, url, **kwargs):
        if "doiRA" in url:
            return response(503)
        if "/works/" in url:
            return response(404)
        if "doi.org" in url:
            return response(code, {**WORK, "title": "Cloud patterns", "container-title": "Weather"})
        return response(200, {"message": {"items": []}})

    monkeypatch.setattr(requests.Session, "get", fake)
    client = CrossrefClient()
    result = client.check_entry(load_bibtex_entries(BIB)[0][0])
    assert client.lookup_log.failed == {"doi-ra": "HTTP 503"}
    assert result.status == ("found" if code == 200 else "not_found")
    assert "doi.org" in result.sources_checked and not result.source_errors


def test_arxiv_retry_timeout(monkeypatch, waits):
    timeouts = []
    replies = iter([response(503), response(404)])

    def fake(self, url, **kwargs):
        timeouts.append(kwargs["timeout"])
        return next(replies)

    monkeypatch.setattr(requests.Session, "get", fake)
    client = ArxivClient(budget=TimeBudget(5))
    assert client.lookup_by_id("2307.06464") is None
    assert len(timeouts) == 2 and timeouts[0] == 10 and 0 < timeouts[1] <= 4

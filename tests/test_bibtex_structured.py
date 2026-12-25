import json

import pytest
import requests

from refaudit.bibtex_parser import entry_to_citation_text, load_bibtex_entries
from refaudit.crossref import CrossrefClient
from refaudit.latex import latex_to_text
from refaudit.main import run
from refaudit.scoring import ReferenceRecord, normalize_author_name, score_candidate

SMELA = r"""@article{smela2023,
  title = {Systematic literature reviews over the years},
  author = {Smela, Beata and Toumi, Mondher and {\'S}wierk, Karolina and
            Gawlik, Konrad and Clay, Emilie and Boyer, Laurent},
  journal = {Journal of market access \& health policy},
  volume = {11}, number = {1}, pages = {2244305}, year = {2023},
  doi = {10.1080/20016689.2023.2244305}
}"""
WORK = {
    "DOI": "10.1080/20016689.2023.2244305",
    "title": ["Systematic literature reviews over the years"],
    "container-title": ["Journal of Market Access &amp; Health Policy"],
    "published-print": {"date-parts": [[2023]]},
    "volume": "11",
    "issue": "1",
    "author": [{"family": name} for name in "Smela Toumi Świerk Gawlik Clay Boyer".split()],
}


@pytest.fixture
def http(monkeypatch):
    def fake_get(self, url, **kwargs):
        if "doiRA" in url:
            payload = [{"RA": "Crossref"}]
        elif "/works/" in url:
            payload = {"message": WORK}
        else:
            payload = {"message": {"items": []}}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.Session, "get", fake_get)
    monkeypatch.setattr("refaudit.transport.time.sleep", lambda seconds: None)


@pytest.mark.parametrize("amp", [r"\&", r"\&amp;"])
def test_structured_run(amp, http, capsys):
    bib = SMELA.replace(r"\&", amp)
    (entry,), skipped = load_bibtex_entries(bib)
    assert not skipped
    assert entry.key == "smela2023"
    record = entry.record
    assert record.authors == "smela toumi świerk gawlik clay boyer".split()
    assert (record.volume, record.issue, record.page) == ("11", "1", "2244305")
    assert record.article_number == record.page
    assert record.doi == WORK["DOI"]
    assert record.venue == "Journal of market access & health policy"
    assert run(bib, None, json_output=True) == 0
    result, = json.loads(capsys.readouterr().out)["results"]
    assert result["status"] == "found"
    assert result["citation_key"] == entry.key
    assert result["retracted"] is False
    for field in ("title", "venue", "pages"):
        assert result["field_diffs"][field]["state"] == "ok"


def test_disagreements(http):
    client = CrossrefClient()
    bib = SMELA.replace("{11}", "{99}")
    result = client.check_entry(load_bibtex_entries(bib)[0][0])
    assert result.field_diffs["pages"]["state"] == "mismatch"
    wrong = SMELA.replace(WORK["title"][0], "Orbital motion")
    wrong = wrong.replace("\n".join(wrong.splitlines()[2:4]), "author={Other, Anne},")
    result = client.check_entry(load_bibtex_entries(wrong)[0][0])
    assert result.status == "likely_wrong"
    assert result.field_diffs["authors"]["state"] == "mismatch"
    assert result.field_diffs["title"]["state"] != "ok"


@pytest.mark.parametrize(("value", "expected"), [
    (None, ""),
    (r"{\'S} \'{S} \'S {\"{o}}", "Ś Ś Ś ö"),
    (r"\v{c} \v c \c{c} \k{a} \H{o} \u{g} \r{a}", "č č ç ą ő ğ å"),
    (r"\=o \.z \~n \^{\i}", "ō ż ñ î"),
    ("\\\x60e", "è"),
    (r"\ss \o \O \l \L \ae \AE \oe \OE \aa \AA \i \j \dh \th \DH \TH{}", "ßøØłŁæÆœŒåÅıȷðþÐÞ"),
    (r"\&amp; &amp; \% \_ \# \$ \{ \} 5% < 9", "& & % _ # $ { } 5% < 9"),
    (r"\cite{abc} \varepsilon{x} {\em word} \emph{A} \textit{B} $x\textsubscript{2}$",
     "abc ϵx word A B x2"),
    (r"TNF-$\alpha$ $\omega\Gamma\Delta\Theta\Lambda\Xi\Pi\Sigma\Upsilon\Phi\Psi\Omega$",
     "TNF-α ωΓΔΘΛΞΠΣΥΦΨΩ"),
    (r"\varphi\vartheta\textendash{}a\textemdash{}b\times\pm\textquoteright", "ϕϑ-a-b×±’"),
    (r"a\,b\;c\:d\ e\-f\/g", "a b c d efg"),
    ("\x60\x60a~b''---c--d", '"a b"-c-d'),
])
def test_latex(value, expected):
    assert latex_to_text(value) == expected


def test_family_boundaries():
    author = r'Rock-and-Roll and Maria {Garcia Lopez} and Karl {\"O}zkan and Karl {\"O} and 片岡 裕貴'
    assert entry_to_citation_text({"author": author}) == "Rock-and-Roll, Garcia Lopez, Özkan, Ö, 片岡"


def test_names_and_fallback_fields():
    bib = """@article{x,
    author={Last, Jr, First and Ben van Calster and {Arts and Sciences} and others},
    title={Title.}, date={June 1999}, year={in press}, pages={12 — 15},
    journaltitle={Journal}, issue={2}, eid={e42}}"""
    (entry,), _ = load_bibtex_entries(bib)
    assert entry.text.startswith("Last, van Calster, Arts and Sciences.")
    record = entry.record
    assert record.authors == [
        normalize_author_name(n) for n in ["Last", "van Calster", "Arts and Sciences"]
    ]
    assert (record.title, record.year, record.venue) == ("Title", 1999, "Journal")
    assert (record.issue, record.page, record.article_number) == ("2", "12-15", "e42")


@pytest.mark.parametrize(("fields", "doi", "aid"), [
    (r"doi={doi:10.1234/a\_b--c~d}", "10.1234/a_b--c~d", None),
    ("doi={https://doi.org/10.1234/foo(bar)).,;}", "10.1234/foo(bar)", None),
    ("doi={invalid}, url={https://dx.doi.org/10.1234/x}", "10.1234/x", None),
    ("url={https://example.com/10.1234/x}", None, None),
    ("eprint={arXiv:2307.06464}, eprinttype={ARXIV}", None, "2307.06464"),
    ("eprint={hep-th/9901001}, archiveprefix={arXiv}", None, "hep-th/9901001"),
    ("journal={arXiv preprint arXiv:2307.06464}", None, "2307.06464"),
])
def test_identifiers(fields, doi, aid):
    (entry,), _ = load_bibtex_entries("@misc{k, title={Example}, " + fields + "}")
    assert (entry.record.doi, entry.arxiv_id) == (doi, aid)


def test_skipped_headers():
    entries, skipped = load_bibtex_entries("""@comment{abc, text}
@article{k, title={OK}}
@online{x, title={Site}}
@report(y, title={Report})
@misc{blank, note={nothing}}
@article{k, title={Unclosed}
""")
    assert [entry.key for entry in entries] == ["k"]
    assert [(s.key, s.reason) for s in skipped] == [
        ("x", "unsupported_type"), ("y", "unsupported_type"),
        ("blank", "malformed"), ("k", "malformed"),
    ]


@pytest.mark.parametrize("field", [
    "doi={10.1234/x}", "journal={Venue}", "eprint={2307.06464}, eprinttype={arxiv}",
])
def test_structured_identifiers_override_website(field, monkeypatch, http):
    def unexpected(*args):
        pytest.fail("structured fields must not be inferred from display text")

    for name in ("parse_reference_metadata", "extract_doi", "extract_title_candidate",
                 "is_website_reference"):
        monkeypatch.setattr("refaudit.crossref." + name, unexpected)
    (entry,), _ = load_bibtex_entries("@misc{k, title={AI research assistant}, " + field + "}")
    assert CrossrefClient().check_entry(entry).status != "website"


@pytest.mark.parametrize("dash", ["--", "–", "−", "‑"])
def test_range_is_not_article_number(dash):
    bib = "@inproceedings{k, title={T}, booktitle={Proceedings}, pages={9 " + dash + " 20}}"
    record = load_bibtex_entries(bib)[0][0].record
    assert record.page == "9-20" and record.article_number is None
    assert record.venue == "Proceedings"
    explicit = bib[:-1] + ", article-number={e99}}"
    assert load_bibtex_entries(explicit)[0][0].record.article_number == "e99"


@pytest.mark.parametrize(("left", "right", "conflict"), [
    ("100-110", "200-210", True),
    ("123-30", "123-130", False),
    ("2055–7", "2055--2057", False),
    ("123-30", "123-131", True),
    ("S1—S4", "s1-s4", False),
    ("123-130", "123", False),
    ("123", "124-130", True),
])
def test_page_conflicts(left, right, conflict):
    ref = ReferenceRecord(volume="3", issue="2", page=left)
    candidate = ReferenceRecord(volume="3", issue="2", page=right)
    diffs = score_candidate(ref, candidate).field_diffs
    assert diffs["pages"]["state"] == "ok"
    expected = [{"field": "page", "input_value": left, "candidate_value": right}]
    assert diffs["pages"]["conflicts"] == (expected if conflict else [])
    assert all("conflicts" not in diff for key, diff in diffs.items() if key != "pages")


def test_volume_issue_and_article_conflicts():
    ref = ReferenceRecord(volume="3", issue="2", page="e10")
    candidate = ReferenceRecord(volume="4", issue="1", article_number="E11")
    assert score_candidate(ref, candidate).field_diffs["pages"]["conflicts"] == [
        {"field": "volume", "input_value": "3", "candidate_value": "4"},
        {"field": "issue", "input_value": "2", "candidate_value": "1"},
        {"field": "page", "input_value": "e10", "candidate_value": "E11"},
    ]
    candidate = ReferenceRecord(volume="(3)", article_number="E10")
    assert score_candidate(ref, candidate).field_diffs["pages"]["conflicts"] == []


def test_top_level_headers():
    entries, skipped = load_bibtex_entries("""outside user@example (contact)
@article{ok, title={Title}, note={See
@online{nested, title={Ignored}}
}}
@online(a, note={)}) @online{b, title={Site}}
@article{missingcomma}
@article{}
@article{broken, title={Unclosed}
@online{next, title={Site}}
""")
    assert [entry.key for entry in entries] == ["ok"]
    assert [(s.key, s.reason) for s in skipped] == [
        ("a", "unsupported_type"), ("b", "unsupported_type"),
        ("missingcomma", "malformed"), ("", "malformed"),
        ("broken", "malformed"), ("next", "unsupported_type"),
    ]


@pytest.mark.parametrize(("field", "value", "expected"), [
    ("url", "https://doi.org/10.1234/x?utm_source=a#b", "10.1234/x"),
    ("doi", "https://doi.org/10.1234/x%23y%3Fz?a#b", "10.1234/x#y?z"),
    ("doi", "10.1234/x%23y?a#b", "10.1234/x%23y?a#b"),
    ("doi", "10.1234/x.", "10.1234/x"),
    ("doi", "10.1234/x(y)).", "10.1234/x(y)"),
])
def test_doi_url_path(field, value, expected):
    bib = "@misc{k, title={Example}, " + field + "={" + value + "}}"
    (entry,), _ = load_bibtex_entries(bib)
    assert entry.record.doi == expected
    assert entry.text.endswith("DOI: " + expected)


def test_undefined_macros():
    entries, skipped = load_bibtex_entries("""@article{a, title={First}, month=sept}
@article{b, title={Second}, journal=undefinedname}
@article{c, title={Third}}
""")
    assert not skipped
    assert [entry.key for entry in entries] == ["a", "b", "c"]
    assert entries[1].record.venue == "undefinedname"

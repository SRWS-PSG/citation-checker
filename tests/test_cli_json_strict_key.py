import io
import json
import sys

import pytest
import requests

from refaudit import __version__
from refaudit.crossref import CrossrefClient, MatchResult
from refaudit.main import main, run
from refaudit.report import make_markdown_bad_only, make_markdown_full

BIB = """@article{a, title={First}}
@article{b, title={Second}}
@book{a, title={Third}}
@online{web, title={Website}}
"""


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr("refaudit.transport.time.sleep", lambda seconds: None)


def invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["citeguard", *args])
    with pytest.raises(SystemExit) as exit_info:
        main()
    return exit_info.value.code


def match(status, text="文献", key=None, retracted=False):
    return MatchResult(
        text, "10.1234/test", "Title", status == "found", retracted, [],
        status=status, citation_key=key,
    )


@pytest.mark.parametrize(("status", "code"), [
    ("found", 0), ("website", 0), ("not_found", 1), ("likely_wrong", 1), ("lookup_failed", 1),
])
def test_strict_json(monkeypatch, capsys, status, code):
    result = match(status, retracted=status == "found")
    monkeypatch.setattr(CrossrefClient, "check_one", lambda self, text: result)
    assert invoke(monkeypatch, "--text", "文献", "--json", "--strict") == code
    output = capsys.readouterr().out
    assert output.endswith("\n")
    payload = json.loads(output)
    assert payload["version"] == __version__
    assert payload["tool"] == "citeguard" and payload["schema_version"] == 1
    assert payload["summary"]["total"] == payload["summary"][status] == 1
    assert payload["summary"]["retracted"] == int(status == "found")
    item, = payload["results"]
    assert item["index"] == 1 and item["citation_key"] is None
    assert item["field_diffs"] == item["source_errors"] == {}
    assert item["unchecked_sources"] == item["candidates"] == item["sources_checked"] == []
    assert run("文献", None) == 0


def test_encoding_and_website(monkeypatch, tmp_path):
    text = "文献 https://example.com"
    out = tmp_path / "results.json"
    assert invoke(monkeypatch, "--text", text, "--json", "--all", "--out", str(out)) == 0
    raw = out.read_text(encoding="utf-8")
    assert text in raw and raw.endswith("\n")
    item = json.loads(raw)["results"][0]
    assert item["status"] == "website" and item["retracted"] is None
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    assert run(text, None, json_output=True) == 0
    assert json.loads(stream.buffer.getvalue())["results"][0]["input_text"] == text


def test_keys(monkeypatch, capsys):
    def fake(self, entry):
        return match("found", entry.text, entry.key)

    monkeypatch.setattr(CrossrefClient, "check_entry", fake)
    for args, expected in [
        (["--key", "a"], ["First", "Third"]),
        (["--key", "b", "a"], ["First", "Second", "Third"]),
        (["--key", "b", "--key", "a"], ["First", "Second", "Third"]),
    ]:
        assert invoke(monkeypatch, "--text", BIB, "--json", *args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert [r["input_text"] for r in payload["results"]] == expected
        assert payload["skipped_entries"] == []
    assert invoke(monkeypatch, "--text", BIB, "--key", "b", "--show-clean") == 0
    assert capsys.readouterr().out == "1. Second\n"


@pytest.mark.parametrize(("text", "args", "error"), [
    ("plain", ["--key", "b"], "BibTeX"),
    (BIB, ["--key", "a", "B"], "B"),
    (BIB, ["--key", "web"], "unsupported_type"),
    (BIB + "@article{a, title={Bad}", ["--key", "a"], "malformed"),
    (BIB, ["--key", "b", "--pdf"], "--pdf"),
    (BIB, ["--show-clean", "--json"], "--show-clean"),
])
def test_invalid_before_client(monkeypatch, capsys, text, args, error):
    monkeypatch.setattr("refaudit.crossref.CrossrefClient", lambda **kw: pytest.fail("client"))
    assert invoke(monkeypatch, "--text", text, *args) == 2
    captured = capsys.readouterr()
    assert not captured.out and error in captured.err


@pytest.mark.parametrize("kind", ["online", "electronic", "www", "report", "article"])
def test_skips(monkeypatch, capsys, kind):
    monkeypatch.setattr(CrossrefClient, "check_entry", lambda self, e: match("found"))
    bib = "@article{ok, title={OK}}\n@" + kind + "{skip, note={unused}}"
    assert run(bib, None, json_output=True, strict=True) == int(kind in {"report", "article"})
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    reason = "malformed" if kind == "article" else "unsupported_type"
    assert payload["skipped_entries"] == [
        {"citation_key": "skip", "entry_type": kind, "reason": reason}
    ]
    assert payload["summary"]["skipped"] == 1
    assert f"skip (@{kind}): {reason}" in captured.err


@pytest.mark.parametrize(
    "status", ["found", "likely_wrong", "not_found", "website", "lookup_failed"],
)
def test_key_markdown(status):
    result = match(status)
    result.source_errors = {"pubmed": "HTTP 429"}
    plain = make_markdown_full([result])
    assert "引用キー" not in plain
    result.citation_key = "key"
    prefix = "- 引用キー: `key`\n"
    assert make_markdown_full([result]) == plain.replace("- 入力:", prefix + "- 入力:")
    if status == "lookup_failed":
        for report in (make_markdown_full, make_markdown_bad_only):
            text = report([result])
            assert "## 📡 照合できなかった（通信）" in text
            assert prefix in text and "pubmed" in text and "HTTP 429" in text
            assert result.doi in text and "再照合" in text


@pytest.mark.parametrize("variant", ["year_warning", "partial", "retracted"])
def test_key_on_found_warnings(variant):
    result = match("found", key="warn")
    if variant == "year_warning":
        result.note = variant
    elif variant == "partial":
        result.verification_status = variant
    else:
        result.retracted = True
    for report in (make_markdown_bad_only, make_markdown_full):
        assert "- 引用キー: `warn`\n- 入力: `文献`" in report([result])


def test_parenthesized_entry(capsys):
    assert run("@article(key, title={First})", None, show_clean=True, keys=["key"]) == 0
    assert capsys.readouterr().out == "1. First\n"


def test_online_only(capsys):
    assert run("@online{web, title={Website}}", None, json_output=True) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["results"] == []
    assert payload["skipped_entries"] == [
        {"citation_key": "web", "entry_type": "online", "reason": "unsupported_type"}
    ]
    assert "Skipped web (@online): unsupported_type" in captured.err

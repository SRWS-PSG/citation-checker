"""Parse BibTeX into structured records and display lines."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import bibtexparser
from bibtexparser.bibdatabase import STANDARD_TYPES, UndefinedString

from .latex import latex_to_text
from .parser import DOI_REGEX, contains_japanese_text, extract_arxiv_id
from .scoring import ReferenceRecord, normalize_author_name


@dataclass
class BibEntry:
    key: str
    entry_type: str
    record: ReferenceRecord
    text: str
    arxiv_id: str | None = None


@dataclass
class SkippedEntry:
    key: str
    entry_type: str
    reason: str


def parse_bibtex(text: str) -> list[dict]:
    """Parse BibTeX text into a list of entry dicts."""
    defined = set()
    while True:
        try:
            return bibtexparser.loads(text).entries
        except UndefinedString as exc:
            if not isinstance(exc, KeyError) or not exc.args:
                raise
            name = exc.args[0]
            if not isinstance(name, str) or not name or name != name.lower() or name in defined:
                raise
            defined.add(name)
            text = f'@string{{{name} = "{name}"}}\n{text}'


def _grouped(raw: str) -> bool:
    """Check that the outer group spans the entire name."""
    if not raw.startswith("{"):
        return False
    depth = 0
    for token in re.finditer(r"(?<!\\)[{}]", raw):
        depth += 1 if token[0] == "{" else -1
        if not depth:
            return token.end() == len(raw)
    return False


def _families(author: str) -> list[str]:
    """Split at top-level 'and' and retain family names and organizations."""
    depth = start = 0
    names = []
    for token in re.finditer(r"(?<!\\)[{}]|(?<=\s)and(?=\s)", author, re.I):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
        elif not depth:
            names.append(author[start:token.start()].strip())
            start = token.end()
    names.append(author[start:].strip())

    families = []
    for raw in names:
        name = latex_to_text(raw)
        if not name or name.lower() == "others":
            continue
        if _grouped(raw):
            families.append(name)
        elif "," in name:
            families.append(name.split(",", 1)[0].strip())
        elif contains_japanese_text(name):
            families.append(name.split()[0])
        else:
            trailing = next(
                (raw[m.start():] for m in re.finditer(r"(?<=\s)\{", raw)
                 if _grouped(raw[m.start():])),
                None,
            )
            if trailing:
                families.append(latex_to_text(trailing))
                continue
            words = name.split()
            first = len(words) - 1
            while first and words[first - 1][0].islower():
                first -= 1
            families.append(" ".join(words[first:]))
    return families


def _doi(entry: dict) -> str | None:
    for field in ("doi", "url"):
        value = re.sub("[{}]", "", entry.get(field, "")).replace(r"\_", "_").strip()
        if re.match(r"https?://(?:dx\.)?doi\.org/", value, re.I):
            value = unquote(urlsplit(value).path)
        elif field == "url":
            continue
        if match := DOI_REGEX.search(value):
            doi = match[1].rstrip(".,;")
            while doi.endswith(")") and doi.count(")") > doi.count("("):
                doi = doi[:-1].rstrip(".,;")
            if doi.partition("/")[2]:
                return doi
    return None


def _eprint(entry: dict) -> str | None:
    if any(entry.get(k, "").strip().lower() == "arxiv" for k in ("archiveprefix", "eprinttype")):
        return re.sub(r"^arxiv:\s*", "", entry.get("eprint", "").strip(), flags=re.I) or None
    return None


def _record(entry: dict) -> ReferenceRecord:
    def field(*keys: str) -> str | None:
        return next((v for k in keys if (v := latex_to_text(entry.get(k)))), None)

    year = re.search(r"(?:19|20)\d{2}", f"{entry.get('year', '')} {entry.get('date', '')}")
    page = re.sub(r"\s*[-‐‑‒–—―−]+\s*", "-", field("pages") or "") or None
    article = field("eid", "article-number")
    families = _families(entry.get("author", ""))
    return ReferenceRecord(
        title=(field("title") or "").rstrip(".").strip() or None,
        authors=[n for family in families if (n := normalize_author_name(family))],
        year=int(year[0]) if year else None,
        venue=field("journal", "journaltitle", "booktitle"),
        volume=field("volume"),
        issue=field("number", "issue"),
        page=page,
        article_number=article or (page if page and "-" not in page else None),
        doi=_doi(entry),
    )


def entry_to_citation_text(entry: dict) -> str:
    """Build one line for display and free-text search."""
    parts = [
        ", ".join(_families(entry.get("author", ""))),
        latex_to_text(entry.get("year") or entry.get("date")),
        latex_to_text(entry.get("title")),
        latex_to_text(entry.get("journal") or entry.get("journaltitle") or entry.get("booktitle")),
    ]
    if doi := _doi(entry):
        parts.append(f"DOI: {doi}")
    if arxiv := _eprint(entry):
        parts.append(f"arXiv:{arxiv}")
    return ". ".join(filter(None, parts))


def load_bibtex_references(text: str) -> list[str]:
    """Return a display line for each nonempty entry."""
    return [line for entry in parse_bibtex(text) if (line := entry_to_citation_text(entry))]


def _entry_headers(text: str) -> Iterator[tuple[str, str, bool]]:
    header = re.compile(r"(?<!\w)@([\w-]+)\s*([{(])")
    restart = re.compile(r"^[ \t]*(?=@[\w-]+\s*[{(])", re.M)
    citation_key = re.compile(r"\s*([^,\s{}()=]*)")
    delimiters = re.compile(r"\\.|[{})]")
    pos = 0
    while match := header.search(text, pos):
        start = match.end()
        key = citation_key.match(text, start)[1]
        depth = int(match[2] == "{")
        for token in delimiters.finditer(text, start):
            if token[0] == "{":
                depth += 1
            elif token[0] == "}" and depth:
                depth -= 1
                if not depth and match[2] == "{":
                    break
            elif token[0] == ")" and not depth:
                break
        else:
            yield match[1].lower(), key, False
            following = restart.search(text, start)
            if not following:
                return
            pos = following.end()
            continue
        yield match[1].lower(), key, True
        pos = token.end()


def load_bibtex_entries(text: str) -> tuple[list[BibEntry], list[SkippedEntry]]:
    """Account for dropped headers, including duplicate citation keys."""
    entries = []
    parsed = Counter()
    empty = Counter()
    for entry in parse_bibtex(text):
        line = entry_to_citation_text(entry)
        key, kind = entry["ID"], entry["ENTRYTYPE"].lower()
        if line:
            parsed[key, kind] += 1
            aid = _eprint(entry) or extract_arxiv_id(line)
            entries.append(BibEntry(key, kind, _record(entry), line, aid))
        else:
            empty[key, kind] += 1

    skipped = []
    for kind, key, closed in _entry_headers(text):
        if kind in {"comment", "string", "preamble"}:
            continue
        if not closed:
            skipped.append(SkippedEntry(key, kind, "malformed"))
        elif parsed[key, kind]:
            parsed[key, kind] -= 1
        else:
            if empty[key, kind]:
                empty[key, kind] -= 1
            reason = "malformed" if kind in STANDARD_TYPES else "unsupported_type"
            skipped.append(SkippedEntry(key, kind, reason))
    for key, kind in empty.elements():
        skipped.append(SkippedEntry(key, kind, "malformed"))
    return entries, skipped

from __future__ import annotations

import re
import unicodedata

from .scoring import ReferenceRecord, normalize_author_name

DOI_REGEX = re.compile(r"(10\.\d{4,9}/[^\s\"<>]+)", re.IGNORECASE)
JAPANESE_CHAR_REGEX = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
# Sentence-splitting period: a period immediately followed by a digit (e.g. the
# decimal point in "0.2%") is not treated as a sentence boundary.
_SENTENCE_PERIOD_SPLIT_REGEX = re.compile(r"\.(?!\d)")

# arXiv ID patterns:
# New format: 2307.06464, 2307.06464v1, 2307.06464v2
# Old format: hep-th/9901001, math.AG/0601001v1
ARXIV_ID_REGEX = re.compile(
    r"(?:arXiv:\s*|arxiv\.org/abs/)"
    r"((?:\d{4}\.\d{4,5}(?:v\d+)?)"
    r"|(?:[a-zA-Z][a-zA-Z\-\.]+/\d{7}(?:v\d+)?))",
    re.IGNORECASE,
)
# Bare arXiv ID (without arXiv: prefix) for fallback
ARXIV_ID_BARE_REGEX = re.compile(
    r"\b(\d{4}\.\d{4,5}(?:v\d+)?)\b"
)


BIBTEX_ENTRY_REGEX = re.compile(
    r"@\s*(?:article|book|inproceedings|incollection|conference|phdthesis|mastersthesis"
    r"|techreport|misc|unpublished|proceedings|inbook|manual|booklet)\s*\{",
    re.IGNORECASE,
)


def detect_bibtex(text: str) -> bool:
    """Return True if text appears to be BibTeX format."""
    return bool(BIBTEX_ENTRY_REGEX.search(text or ""))


def split_references(pasted_text: str, *, force_pdf: bool | None = None) -> list[str]:
    """貼り付けテキストを文献ごとに分割する。

    ``force_pdf`` で行番号付きPDFのクリーニングを制御する:
    True=強制適用 / False=自動検出を無効化 / None=自動検出（既定）。
    """
    from .pdf_cleaner import detect_line_numbered_pdf, split_pdf_references

    # --pdf 明示時は他の検出より優先してクリーニングする。
    if force_pdf is True:
        return split_pdf_references(pasted_text)

    # BibTeX形式を自動検出
    if detect_bibtex(pasted_text):
        from .bibtex_parser import load_bibtex_references
        return load_bibtex_references(pasted_text)

    # 行番号付きPDFを自動検出（--no-pdf 指定時はスキップ）。
    if force_pdf is None and detect_line_numbered_pdf(pasted_text):
        return split_pdf_references(pasted_text)

    # シンプル：改行ごとに1書誌。空行と番号プレフィックス、明らかなラベル行を除去。
    refs: list[str] = []
    skip_labels = {
        "article",
        "pubmed",
        "pubmed central",
        "google scholar",
        "cas",
        "references",
    }
    for raw in (pasted_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower() in skip_labels:
            continue
        # 例: [1] , 1) , 1. , 1． , 1） などを剥がす（全角番号・区切りにも対応）
        line = re.sub(r"^\s*(\[[0-9０-９]+\]|[0-9０-９]+[\.\)．）]\s*)", "", line).strip()
        refs.append(line)

    # 改行が失われた番号付きブロブ（"…doi: 10.x/y.2．Schön…"）へのフォールバック。
    # 行分割で実質分割できていない場合のみ、連番マーカーによる分割を試す。
    if len(refs) <= 2:
        from .pdf_cleaner import split_numbered_blob

        blob_refs = split_numbered_blob(pasted_text)
        if len(blob_refs) > len(refs):
            return blob_refs
    return refs


def extract_doi(text: str) -> str | None:
    m = DOI_REGEX.search(text)
    if not m:
        return None
    doi = m.group(1).rstrip(").,;")
    return doi


def extract_arxiv_id(text: str) -> str | None:
    """Extract arXiv ID from text.

    Supports:
    - arXiv:2307.06464 / arXiv:2307.06464v1
    - arxiv.org/abs/2307.06464
    - arXiv:hep-th/9901001
    - Bare new-format IDs like 2307.06464 (only when 'arXiv' context is present)
    """
    # Try explicit arXiv: prefix or URL first
    m = ARXIV_ID_REGEX.search(text)
    if m:
        return m.group(1)
    # Fallback: bare new-format ID, but only if 'arxiv' appears somewhere in the text
    if re.search(r"arxiv", text, re.IGNORECASE):
        m = ARXIV_ID_BARE_REGEX.search(text)
        if m:
            return m.group(1)
    return None


def contains_japanese_text(text: str | None) -> bool:
    return bool(JAPANESE_CHAR_REGEX.search(text or ""))


def is_website_reference(text: str) -> bool:
    """Detect if a reference line is a website/software reference (not a journal article).

    These references should not be searched in academic databases as they will
    produce false positive matches.
    """
    lower = text.lower()
    # Check for URL-dominant references (short text with a URL)
    url_match = re.search(r"https?://[^\s]+", text)
    if url_match:
        # Remove the URL and see what remains
        remaining = text[:url_match.start()] + text[url_match.end():]
        remaining = re.sub(r"[\s.,;:]+", " ", remaining).strip()
        # If remaining text is very short (just a name/label), it's a website ref
        word_count = len([w for w in remaining.split() if len(w) > 1])
        if word_count <= 8:
            return True
    # Known software/website patterns
    website_indicators = [
        "systematic review software",
        "ai-powered tool",
        "ai research assistant",
        "evidence partners",
        "installation documentation",
    ]
    for indicator in website_indicators:
        if indicator in lower:
            return True
    return False


# APA style: "Author, A. A., & Author, B. B. (2019). Title. Journal, 1(2), 3-4."
APA_HEAD_REGEX = re.compile(
    r"^(?P<authors>.{3,500}?)\(\s*(?P<year>(?:19|20)\d{2})[a-z]?\s*\)\s*\.\s*(?P<rest>.+)$"
)
APA_SENTENCE_SPLIT_REGEX = re.compile(r"(?<=[.?!])\s+")
APA_VENUE_REGEX = re.compile(r"^(?P<venue>[^,]{2,120}),\s*\d")
# 著者イニシャル（"E."）を除いてもピリオド区切りの文が残るなら、その (year) は著者位置ではない
# （"…outcomes. JAMA. (2019). 321(4):345-350." のように誌名や出版社の後に来た括弧年）。
APA_AUTHOR_INITIAL_REGEX = re.compile(r"\b[A-Z]\.")
APA_SENTENCE_IN_AUTHORS_REGEX = re.compile(r"\.\s+\S")
# "321(4):345-350" のような巻号ページ断片をタイトルとして採用しないための語らしさ判定。
APA_TITLE_WORD_REGEX = re.compile(r"[A-Za-z]{3,}|[\u3040-\u30ff\u3400-\u9fff]")

# Elsevier/Harvard style: "Author, A.B., Author, C., 2019. Title. J. Abbrev. 12, 34-45."
HARVARD_HEAD_REGEX = re.compile(
    r"^(?P<authors>.{3,600}?),\s*(?P<year>(?:19|20)\d{2})[a-z]?\.\s+(?P<rest>.+)$"
)
# 掲載誌は巻（"Nurs. 34," / "Health (Lond.) 15,"）の手前まで。
HARVARD_VENUE_REGEX = re.compile(r"^(?P<venue>[^,]{2,150}?)\s+\d+\s*[,(]")

# Colon-separated-author format (EndNote BMC/Vancouver output):
# "Authors: Title. Journal Year, Vol(Issue):Pages." -- the author list is
# immediately followed by a colon and then the title. This is only accepted when
# the text before the colon structurally matches a comma-separated list of
# "Surname Initials" tokens (optionally including "Jr." or "et al"), so that an
# APA/Vancouver reference whose title happens to contain a colon (e.g.
# "Smith J. COVID-19: a review. Lancet. 2020;1:1-2.") is never misdetected as
# this colon-author format.
_COLON_AUTHOR_NAME_TOKEN_REGEX = re.compile(
    r"^(?:[^\W\d_]+(?:['\u2019-][^\W\d_]+)*\s+)+[A-Z]{1,4}\.?$"
)
_COLON_AUTHOR_SUFFIX_TOKEN_REGEX = re.compile(
    r"^(?:Jr|Sr|2nd|3rd|4th|II|III|IV)\.?$", re.IGNORECASE
)
_COLON_AUTHOR_ET_AL_REGEX = re.compile(r"\s+et\s+al\.?\s*$", re.IGNORECASE)
# Splits what follows the author colon (Title. Journal Year, Vol(Issue):Page.).
# The venue is assumed not to contain periods (abbreviations with embedded
# periods, e.g. "N. Engl. J. Med.", are out of scope). The title match is
# non-greedy, so a decimal point such as in "0.2%" is not treated as a sentence
# boundary unless it is followed by whitespace.
COLON_AUTHOR_TAIL_REGEX = re.compile(
    r"^(?P<title>.+?)\.\s+"
    r"(?P<venue>[^.]+?)\s+"
    r"(?P<year>(?:19|20)\d{2}),\s*"
    r"(?P<volume>\d+)"
    r"(?:\((?P<issue>[^)]+)\))?"
    r"(?::(?P<page>[A-Za-z]*\d[\w-]*))?"
    r"(?:;.*)?"
    r"\.?\s*$"
)


def _split_apa(ref_line: str) -> dict[str, str] | None:
    """Split an APA-style reference into author / year / title / venue parts."""
    head = APA_HEAD_REGEX.match(ref_line or "")
    if not head:
        return None
    authors = head.group("authors").strip()
    if APA_SENTENCE_IN_AUTHORS_REGEX.search(APA_AUTHOR_INITIAL_REGEX.sub("", authors)):
        return None
    sentences = APA_SENTENCE_SPLIT_REGEX.split(head.group("rest").strip())
    # タイトルは原則1文目。"?"/"!" で終わる見出し（"…Who are they? The EPOS study."）のときだけ、
    # 掲載誌らしい文に当たるまで続きを取り込む。誌名の略記（"N. Engl. J. Med."）でも
    # 文分割は起きるため、掲載誌を前方走査してその手前を全てタイトルにするのは避ける。
    end = 1
    while (
        end < len(sentences)
        and sentences[end - 1].rstrip().endswith(("?", "!"))
        and not APA_VENUE_REGEX.match(sentences[end])
    ):
        end += 1
    title = " ".join(sentences[:end]).strip().rstrip(".").strip()
    if len(title) < 10 or not APA_TITLE_WORD_REGEX.search(title):
        return None
    venue_match = APA_VENUE_REGEX.match(sentences[end]) if end < len(sentences) else None
    venue = venue_match.group("venue").strip(" ,.:;") if venue_match else ""
    return {
        "authors": authors,
        "year": head.group("year"),
        "title": title,
        "venue": venue,
    }


def _split_harvard(ref_line: str) -> dict[str, str] | None:
    """Split an Elsevier/Harvard-style reference into author / year / title / venue parts."""
    head = HARVARD_HEAD_REGEX.match(ref_line or "")
    if not head:
        return None
    authors = head.group("authors").strip()
    # 著者イニシャルを除いてもピリオド区切りの文が残るなら、その年は著者位置ではない。
    if APA_SENTENCE_IN_AUTHORS_REGEX.search(APA_AUTHOR_INITIAL_REGEX.sub("", authors)):
        return None
    if not APA_AUTHOR_INITIAL_REGEX.search(authors) and not contains_japanese_text(authors):
        return None
    sentences = APA_SENTENCE_SPLIT_REGEX.split(head.group("rest").strip())
    end = 1
    while (
        end < len(sentences)
        and sentences[end - 1].rstrip().endswith(("?", "!"))
    ):
        end += 1
    title = " ".join(sentences[:end]).strip().rstrip(".").strip()
    if len(title) < 10 or not APA_TITLE_WORD_REGEX.search(title):
        return None
    tail = " ".join(sentences[end:]).strip()
    venue_match = HARVARD_VENUE_REGEX.match(tail)
    venue = venue_match.group("venue").strip(" ,.:;") if venue_match else ""
    return {
        "authors": authors,
        "year": head.group("year"),
        "title": title,
        "venue": venue,
    }


def _split_styled(ref_line: str) -> dict[str, str] | None:
    return _split_apa(ref_line) or _split_harvard(ref_line)


def _colon_author_name_tokens(authors_raw: str) -> list[str] | None:
    """コロンより前の文字列を検査し、著者リストとして構造的に妥当なら姓+イニシャルの
    トークン列を返す。妥当でなければ None（colon-author 形式ではないと判断する）。"""
    text = _COLON_AUTHOR_ET_AL_REGEX.sub("", authors_raw.strip())
    if not text:
        return None
    tokens = [t.strip() for t in text.split(",") if t.strip()]
    if not tokens:
        return None
    names: list[str] = []
    for tok in tokens:
        if _COLON_AUTHOR_SUFFIX_TOKEN_REGEX.match(tok):
            continue
        if not _COLON_AUTHOR_NAME_TOKEN_REGEX.match(tok):
            return None
        names.append(tok)
    return names or None


def _authors_from_colon_name_tokens(name_tokens: list[str]) -> list[str]:
    authors: list[str] = []
    seen: set[str] = set()
    for tok in name_tokens:
        surname = tok.split()[0]
        token = normalize_author_name(surname)
        if token and token not in seen:
            seen.add(token)
            authors.append(token)
    return authors


def _split_colon_author(ref_line: str) -> dict[str, object] | None:
    """"Authors: Title. Journal Year, Vol(Issue):Pages." 形式（EndNote BMC/Vancouver
    出力）を著者/タイトル/誌名/年/巻/号/頁に分割する。形式に一致しなければ None。"""
    colon_idx = ref_line.find(":")
    if colon_idx <= 0:
        return None
    name_tokens = _colon_author_name_tokens(ref_line[:colon_idx])
    if not name_tokens:
        return None
    tail = COLON_AUTHOR_TAIL_REGEX.match(ref_line[colon_idx + 1:].strip())
    if not tail:
        return None
    title = tail.group("title").strip().rstrip(".").strip()
    if len(title) < 3:
        return None
    return {
        "name_tokens": name_tokens,
        "title": title,
        "venue": (tail.group("venue") or "").strip(" ,.:;") or None,
        "year": tail.group("year"),
        "volume": tail.group("volume"),
        "issue": (tail.group("issue") or "").strip() or None,
        "page": (tail.group("page") or "").strip() or None,
    }


def extract_title_candidate(ref_line: str) -> str | None:
    if not ref_line:
        return None
    normalized = _normalize_reference_line(ref_line)
    styled = _split_styled(normalized)
    if styled:
        return styled["title"]
    return _title_from_segments(normalized)


def _title_from_segments(ref_line: str) -> str | None:
    # 小数点（"0.2%"、"2.5 mg" 等）ではピリオドの直後に数字が続くので、文の区切りとは
    # 扱わない。単純な `split(".")` だと小数点でも割れてタイトルが断片化する。
    parts = [p.strip() for p in _SENTENCE_PERIOD_SPLIT_REGEX.split(ref_line)]
    parts = [p for p in parts if p]
    if not parts:
        return None
    
    def looks_like_authors(seg: str) -> bool:
        comma_count = seg.count(',')
        has_et_al = 'et al' in seg.lower()
        has_initials = bool(re.search(r'\b[A-Z]{1,3}\b', seg))
        return comma_count >= 2 or has_et_al or (comma_count >= 1 and has_initials)
    
    def score_as_title(seg: str) -> int:
        words = seg.split()
        word_count = len(words)
        digit_count = sum(1 for c in seg if c.isdigit())
        score = word_count * 10 - digit_count * 3
        if re.search(r"\b(?:19|20)\d{2}\b", seg):
            score -= 80
        if re.search(r"\d+\s*\(\d+\)", seg):
            score -= 60
        return score
    
    candidates = []
    for i, seg in enumerate(parts[:4]):
        if i == 0 and looks_like_authors(seg):
            continue
        if len(seg) >= 15:
            score = score_as_title(seg)
            candidates.append((score, seg))
    
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    
    return parts[1] if len(parts) > 1 else (parts[0] if parts else None)


def _normalize_reference_line(ref_line: str) -> str:
    text = unicodedata.normalize("NFKC", ref_line or "")
    text = text.replace("．", ".").replace("，", ",").replace("：", ":").replace("；", ";")
    text = text.replace("（", "(").replace("）", ")").replace("・", " ・ ")
    text = re.sub(r"(?<=[\u3040-\u30ff\u3400-\u9fff])\s+(?=[\u3040-\u30ff\u3400-\u9fff])", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _author_segment(ref_line: str) -> str:
    text = _normalize_reference_line(ref_line)
    if not text:
        return ""

    title = extract_title_candidate(text)
    if title and title in text:
        candidate = text.split(title, 1)[0]
    else:
        first_period = text.find(".")
        candidate = text[:first_period] if first_period > 0 else text

    year_match = re.search(r"\b(?:19|20)\d{2}\b", candidate)
    if year_match:
        candidate = candidate[:year_match.start()]
    doi_match = re.search(r"\bDOI:", candidate, re.IGNORECASE)
    if doi_match:
        candidate = candidate[:doi_match.start()]
    return candidate.strip(" .,:;")


def extract_authors(ref_line: str) -> list[str]:
    if not ref_line:
        return []
    return _authors_from_segment(_author_segment(ref_line))


def _authors_from_segment(author_segment: str) -> list[str]:
    if not author_segment:
        return []

    normalized = _normalize_reference_line(author_segment)
    normalized = re.sub(r"\bet\s+al\.?\b", "", normalized, flags=re.IGNORECASE)
    normalized = normalized.replace(" and ", ", ")
    normalized = normalized.replace(" & ", ", ")
    normalized = normalized.replace(" ・ ", ", ")
    normalized = normalized.replace("・", ", ")
    normalized = normalized.replace(";", ",")

    authors: list[str] = []
    seen: set[str] = set()
    for part in re.split(r",|\band\b", normalized, flags=re.IGNORECASE):
        chunk = part.strip()
        if not chunk:
            continue
        chunk = re.sub(r"\b[A-Z]{1,3}\b", "", chunk)
        chunk = chunk.replace(".", " ").strip()
        if not chunk:
            continue
        token = normalize_author_name(chunk)
        if token and token not in seen:
            seen.add(token)
            authors.append(token)

    return authors


YEAR_REGEX = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
# Vancouver style: "J Clin Oncol 2021;39(19):2055-7" — year directly precedes the volume
VANCOUVER_YEAR_REGEX = re.compile(r"(?<!\d)((?:19|20)\d{2})[a-z]?\s*[;:]\s*\d")


def _is_locator_number(text: str, match: re.Match[str]) -> bool:
    """True when a 4-digit number sits in a volume/issue/page slot rather than a year slot."""
    prefix = text[: match.start()].rstrip()
    return bool(prefix) and prefix[-1] in ":-–("


def _extract_year(text: str) -> int | None:
    normalized = _normalize_reference_line(text)
    vancouver = VANCOUVER_YEAR_REGEX.search(normalized)
    if vancouver:
        return int(vancouver.group(1))
    matches = list(YEAR_REGEX.finditer(normalized))
    if not matches:
        return None
    outside_locators = [m for m in matches if not _is_locator_number(normalized, m)]
    return int((outside_locators or matches)[-1].group(1))


def _extract_volume_issue_page(text: str) -> tuple[str | None, str | None, str | None]:
    normalized = _normalize_reference_line(text)
    patterns = [
        r"(?P<volume>\d+)\s*\((?P<issue>[^)]+)\)\s*[:,]\s*(?P<page>[A-Za-z]?\d[\w\-–]*)",
        r"(?P<volume>\d+)\s*[:,]\s*(?P<page>[A-Za-z]?\d[\w\-–]*)",
    ]
    for pattern in patterns:
        match = re.search(pattern, normalized)
        if match:
            return (
                (match.groupdict().get("volume") or "").strip() or None,
                (match.groupdict().get("issue") or "").strip() or None,
                (match.groupdict().get("page") or "").strip() or None,
            )
    return None, None, None


def _extract_article_number(page: str | None) -> str | None:
    if not page:
        return None
    stripped = page.strip()
    if re.fullmatch(r"[A-Za-z]?\d[\w-]*", stripped) and "-" not in stripped:
        return stripped
    return None


def _extract_venue(ref_line: str, title: str | None) -> str | None:
    normalized = _normalize_reference_line(ref_line)
    tail = normalized
    if title and title in normalized:
        tail = normalized.split(title, 1)[1]
    tail = re.sub(r"\bDOI:\s*10\.\S+", "", tail, flags=re.IGNORECASE)
    year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", tail)
    if year_match:
        tail = tail[:year_match.start()]
    tail = tail.strip(" .,:;")
    return tail or None


def parse_reference_metadata(ref_line: str) -> ReferenceRecord:
    normalized = _normalize_reference_line(ref_line)
    colon = _split_colon_author(normalized)
    styled = _split_styled(normalized) if not colon else None
    if colon:
        title = colon["title"]
        authors = _authors_from_colon_name_tokens(colon["name_tokens"])
        year = int(colon["year"])
        venue = colon["venue"]
        volume, issue, page = colon["volume"], colon["issue"], colon["page"]
    elif styled:
        title = styled["title"]
        authors = _authors_from_segment(styled["authors"])
        year = int(styled["year"])
        venue = styled["venue"]
        volume, issue, page = _extract_volume_issue_page(normalized)
    else:
        title = _title_from_segments(normalized)
        authors = extract_authors(normalized)
        year = _extract_year(normalized)
        venue = None
        volume, issue, page = _extract_volume_issue_page(normalized)

    if title:
        title = re.sub(r",\s*arxiv.*$", "", title, flags=re.IGNORECASE).strip(" ,.;:")
    venue = venue or _extract_venue(normalized, title)
    if "arxiv" in normalized.lower() and venue == "Available from":
        venue = "arXiv"
    article_number = _extract_article_number(page)
    return ReferenceRecord(
        title=title,
        authors=authors,
        year=year,
        venue=venue,
        volume=volume,
        issue=issue,
        page=page,
        article_number=article_number,
    )

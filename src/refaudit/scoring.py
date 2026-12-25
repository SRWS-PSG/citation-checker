from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Literal


ACCEPT_THRESHOLD = 0.74
SUGGEST_THRESHOLD = 0.45
AUTHOR_OVERLAP_ACCEPT = 0.5
AUTHOR_OVERLAP_SUGGEST = 0.25
TITLE_ACCEPT = 0.72
TITLE_SUGGEST = 0.45
YEAR_WARNING_DELTA = 1
PREPRINT_PENALTY = 0.1


@dataclass
class ReferenceRecord:
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    venue: str | None = None
    venue_aliases: list[str] = field(default_factory=list)
    issns: list[str] = field(default_factory=list)
    volume: str | None = None
    issue: str | None = None
    page: str | None = None
    article_number: str | None = None
    doi: str | None = None
    source: str | None = None
    source_id: str | None = None
    is_preprint: bool = False
    aliases_resolved: bool = False


@dataclass
class CandidateScore:
    total: float
    decision: Literal["accept", "suggest", "reject"]
    signals: dict[str, float]
    field_states: dict[str, str]
    summary: str
    field_diffs: dict[str, dict] = field(default_factory=dict)
    note: str | None = None


def normalize_text(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_venue(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").lower()
    text = re.sub(r"\[(?:internet|online|electronic resource|print)\]", " ", text)
    text = re.sub(r"\b(?:internet|online|electronic resource)\b", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_token(value: str | None) -> str:
    token = unicodedata.normalize("NFKC", value or "").strip().lower()
    token = re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff-]", "", token)
    return token


def normalize_author_name(name: str | None) -> str:
    raw = unicodedata.normalize("NFKC", name or "").strip()
    token = normalize_token(raw)
    if not token:
        return ""
    if re.fullmatch(r"[\u3040-\u30ff\u3400-\u9fff]+", token):
        return token[:2] if len(token) >= 2 else token
    if "," in raw:
        token = normalize_token(raw.split(",", 1)[0])
        if token:
            return token
    raw = raw.replace(".", " ")
    parts = [normalize_token(part) for part in re.split(r"\s+", raw) if len(normalize_token(part)) > 1]
    if not parts:
        return token
    return parts[0]


def _token_overlap(left: str | None, right: str | None) -> float:
    left_tokens = {token for token in normalize_text(left).split() if len(token) > 1}
    right_tokens = {token for token in normalize_text(right).split() if len(token) > 1}
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / max(len(left_tokens), len(right_tokens))


def _sequence_similarity(left: str | None, right: str | None) -> float:
    a = normalize_text(left)
    b = normalize_text(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def title_similarity(left: str | None, right: str | None) -> float:
    overlap = _token_overlap(left, right)
    seq = _sequence_similarity(left, right)
    return round(max(overlap, seq), 3)


def author_overlap(input_authors: list[str], candidate_authors: list[str]) -> float:
    left = {normalize_author_name(author) for author in input_authors if normalize_author_name(author)}
    right = {normalize_author_name(author) for author in candidate_authors if normalize_author_name(author)}
    if not left or not right:
        return 0.0
    # 分母は入力著者数のみ（"et al." で末尾を省略した引用は、候補側に
    # それ以上の共著者がいても不一致として扱わない）。
    return round(len(left & right) / len(left), 3)


def first_author_match(input_authors: list[str], candidate_authors: list[str]) -> float:
    if not input_authors or not candidate_authors:
        return 0.0
    left = normalize_author_name(input_authors[0])
    right = normalize_author_name(candidate_authors[0])
    return 1.0 if left and right and left == right else 0.0


def year_similarity(input_year: int | None, candidate_year: int | None) -> float:
    if input_year is None or candidate_year is None:
        return 0.0
    delta = abs(input_year - candidate_year)
    if delta == 0:
        return 1.0
    if delta == 1:
        return 0.7
    if delta == 2:
        return 0.3
    return 0.0


def venue_similarity(left: str | None, right: str | None) -> float:
    left_norm = normalize_venue(left)
    right_norm = normalize_venue(right)
    if left_norm and right_norm and left_norm == right_norm:
        return 1.0
    overlap = _token_overlap(left_norm, right_norm)
    seq = _sequence_similarity(left_norm, right_norm)
    return round(max(overlap, seq), 3)


def _normalize_numeric(value: str | None) -> str:
    return re.sub(r"[^\w]", "", normalize_text(value))


def volume_issue_similarity(
    input_volume: str | None,
    input_issue: str | None,
    candidate_volume: str | None,
    candidate_issue: str | None,
) -> float:
    if not input_volume and not input_issue:
        return 0.0
    if input_volume and candidate_volume and _normalize_numeric(input_volume) != _normalize_numeric(candidate_volume):
        return 0.0
    if input_issue and candidate_issue and _normalize_numeric(input_issue) != _normalize_numeric(candidate_issue):
        return 0.0
    score = 0.0
    if input_volume and candidate_volume:
        score += 0.7
    elif input_volume or candidate_volume:
        score += 0.2
    if input_issue and candidate_issue:
        score += 0.3
    elif input_issue or candidate_issue:
        score += 0.1
    return round(min(score, 1.0), 3)


def page_similarity(
    input_page: str | None,
    input_article_number: str | None,
    candidate_page: str | None,
    candidate_article_number: str | None,
) -> float:
    left_values = [_normalize_numeric(input_page), _normalize_numeric(input_article_number)]
    right_values = [_normalize_numeric(candidate_page), _normalize_numeric(candidate_article_number)]
    left_values = [value for value in left_values if value]
    right_values = [value for value in right_values if value]
    if not left_values or not right_values:
        return 0.0
    for left in left_values:
        for right in right_values:
            if left == right:
                return 1.0
            if left in right or right in left:
                return 0.8
    return 0.0


def is_preprint_like(record: ReferenceRecord) -> bool:
    if record.is_preprint:
        return True
    source = normalize_text(record.source)
    venue = normalize_text(record.venue)
    title = normalize_text(record.title)
    preprint_markers = {"arxiv", "preprints", "biorxiv", "medrxiv"}
    return any(marker in source or marker in venue or marker in title for marker in preprint_markers)


def _field_state(score: float, available: bool) -> str:
    if not available:
        return "?"
    if score >= 0.7:
        return "ok"
    if score >= 0.35:
        return "~"
    return "x"


def _build_summary(field_states: dict[str, str]) -> str:
    keys = ("title", "authors", "year", "venue", "pages")
    return " / ".join(f"{key} {field_states.get(key, '?')}" for key in keys)


def _format_authors_display(authors: list[str]) -> str | None:
    if not authors:
        return None
    head = ", ".join(authors[:3])
    if len(authors) > 3:
        head += ", et al."
    return head


def _format_pages_display(record: ReferenceRecord) -> str | None:
    parts: list[str] = []
    if record.volume:
        if record.issue:
            parts.append(f"{record.volume}({record.issue})")
        else:
            parts.append(str(record.volume))
    elif record.issue:
        parts.append(f"({record.issue})")
    page = record.page or record.article_number
    if page:
        if parts:
            parts.append(f": {page}")
        else:
            parts.append(str(page))
    if not parts:
        return None
    return "".join(parts)


def _looks_like_abbrev(short: str | None, long: str | None) -> bool:
    """簡易判定: 短い側のトークンが順序を保って長い側トークンの prefix になっている"""
    if not short or not long:
        return False
    short_tokens = [tok for tok in normalize_venue(short).split() if tok]
    long_tokens = [tok for tok in normalize_venue(long).split() if tok]
    if not short_tokens or not long_tokens or len(short_tokens) > len(long_tokens):
        return False
    j = 0
    for tok in short_tokens:
        while j < len(long_tokens) and not long_tokens[j].startswith(tok):
            j += 1
        if j >= len(long_tokens):
            return False
        j += 1
    return True


def _venue_variants(record: ReferenceRecord) -> list[str]:
    variants: list[str] = []
    seen: set[str] = set()
    for value in [record.venue, *record.venue_aliases]:
        normalized = normalize_venue(value)
        if normalized and normalized not in seen:
            seen.add(normalized)
            variants.append(normalized)
    return variants


def venue_match_analysis(reference: ReferenceRecord, candidate: ReferenceRecord) -> tuple[float, str | None]:
    left_variants = _venue_variants(reference)
    right_variants = _venue_variants(candidate)
    if not left_variants or not right_variants:
        return 0.0, None
    if set(left_variants) & set(right_variants):
        return 1.0, "alias"

    best = 0.0
    abbrev = False
    for left in left_variants:
        for right in right_variants:
            if _looks_like_abbrev(left, right) or _looks_like_abbrev(right, left):
                abbrev = True
                best = max(best, 0.95)
            else:
                best = max(best, venue_similarity(left, right))
    if abbrev:
        return round(best, 3), "abbrev"
    return round(best, 3), None


def _classify_field(
    name: str,
    score: float,
    input_value: str | None,
    candidate_value: str | None,
    *,
    has_input: bool,
    has_candidate: bool,
    input_year: int | None = None,
    candidate_year: int | None = None,
    venue_match_kind: str | None = None,
    identity_strong: bool = False,
) -> tuple[str, str | None]:
    if not has_input and not has_candidate:
        return "missing_both", None
    if not has_input:
        return "missing_input", "入力に記載なし"
    if not has_candidate:
        return "missing_candidate", "Crossref から取得できず"
    if score >= 0.7:
        if name == "year" and input_year is not None and candidate_year is not None and input_year != candidate_year:
            return "near", "1年ずれ（オンライン公開／印刷年の差の可能性）"
        if name == "venue" and venue_match_kind == "abbrev":
            return "ok", "正式誌名・略誌名の差として許容"
        if (
            name == "venue"
            and identity_strong
            and normalize_venue(input_value) != normalize_venue(candidate_value)
            and venue_match_kind != "alias"
        ):
            return "unverified", "論文自体は一致。掲載誌名だけ別表記の可能性"
        return "ok", None
    if name == "venue":
        if venue_match_kind == "abbrev" or _looks_like_abbrev(input_value, candidate_value) or _looks_like_abbrev(candidate_value, input_value):
            return "abbrev", "略記の可能性。許容するか確認"
        if identity_strong:
            return "unverified", "論文自体は一致。掲載誌名だけ別表記の可能性"
    if score >= 0.35:
        return "near", None
    return "mismatch", None


def _page_range(value: str) -> tuple[str, str]:
    first, _, last = re.sub(r"\s*[-‐‑‒–—―−]+\s*", "-", value.strip().casefold()).partition("-")
    if last.isdecimal() and (digits := re.search(r"\d+$", first)):
        if len(last) < len(digits[0]):
            last = first[:-len(last)] + last
    return first, last


def _page_conflicts(reference: ReferenceRecord, candidate: ReferenceRecord) -> list[dict]:
    conflicts = []
    for name, left, right in (
        ("volume", reference.volume, candidate.volume),
        ("issue", reference.issue, candidate.issue),
        ("page", reference.page or reference.article_number, candidate.page or candidate.article_number),
    ):
        if not left or not right:
            continue
        if name == "page":
            first, last = _page_range(left)
            other_first, other_last = _page_range(right)
            if first == other_first and (not last or not other_last or last == other_last):
                continue
        elif _normalize_numeric(left) == _normalize_numeric(right):
            continue
        conflicts.append({"field": name, "input_value": left, "candidate_value": right})
    return conflicts


def _build_field_diffs(
    reference: ReferenceRecord,
    candidate: ReferenceRecord,
    signals: dict[str, float],
) -> dict[str, dict]:
    title_score = signals["title_similarity"]
    author_score = max(signals["author_overlap"], signals["first_author_match"])
    year_score = signals["year_similarity"]
    venue_score, venue_match_kind = venue_match_analysis(reference, candidate)
    pages_score = max(signals["volume_issue_similarity"], signals["page_similarity"])
    identity_strong = (
        title_score >= TITLE_ACCEPT
        and (author_score >= AUTHOR_OVERLAP_ACCEPT or author_score == 1.0)
        and (
            reference.year is None
            or candidate.year is None
            or year_score >= 0.7
        )
    )

    ref_pages_display = _format_pages_display(reference)
    cand_pages_display = _format_pages_display(candidate)
    has_ref_pages = bool(reference.page or reference.article_number or reference.volume or reference.issue)
    has_cand_pages = bool(candidate.page or candidate.article_number or candidate.volume or candidate.issue)

    fields = [
        (
            "title",
            title_score,
            reference.title,
            candidate.title,
            bool(reference.title),
            bool(candidate.title),
        ),
        (
            "authors",
            author_score,
            _format_authors_display(reference.authors),
            _format_authors_display(candidate.authors),
            bool(reference.authors),
            bool(candidate.authors),
        ),
        (
            "year",
            year_score,
            str(reference.year) if reference.year is not None else None,
            str(candidate.year) if candidate.year is not None else None,
            reference.year is not None,
            candidate.year is not None,
        ),
        (
            "venue",
            venue_score,
            reference.venue,
            candidate.venue,
            bool(reference.venue),
            bool(candidate.venue),
        ),
        (
            "pages",
            pages_score,
            ref_pages_display,
            cand_pages_display,
            has_ref_pages,
            has_cand_pages,
        ),
    ]

    diffs: dict[str, dict] = {}
    for name, score_value, in_val, cand_val, has_in, has_cand in fields:
        state, reason = _classify_field(
            name,
            score_value,
            in_val,
            cand_val,
            has_input=has_in,
            has_candidate=has_cand,
            input_year=reference.year if name == "year" else None,
            candidate_year=candidate.year if name == "year" else None,
            venue_match_kind=venue_match_kind if name == "venue" else None,
            identity_strong=identity_strong if name == "venue" else False,
        )
        diffs[name] = {
            "state": state,
            "input_value": in_val,
            "candidate_value": cand_val,
            "reason": reason,
            "score": round(score_value, 3),
        }
    diffs["pages"]["conflicts"] = _page_conflicts(reference, candidate)
    return diffs


def score_candidate(
    reference: ReferenceRecord,
    candidate: ReferenceRecord,
    mode: Literal["verification", "correction"] = "verification",
    strict: bool = True,
) -> CandidateScore:
    title_score = title_similarity(reference.title, candidate.title)
    author_score = author_overlap(reference.authors, candidate.authors)
    first_author_score = first_author_match(reference.authors, candidate.authors)
    year_score = year_similarity(reference.year, candidate.year)
    venue_score, _ = venue_match_analysis(reference, candidate)
    volume_issue_score = volume_issue_similarity(
        reference.volume,
        reference.issue,
        candidate.volume,
        candidate.issue,
    )
    page_score = page_similarity(
        reference.page,
        reference.article_number,
        candidate.page,
        candidate.article_number,
    )

    signals = {
        "title_similarity": title_score,
        "author_overlap": author_score,
        "first_author_match": first_author_score,
        "year_similarity": year_score,
        "venue_similarity": venue_score,
        "volume_issue_similarity": volume_issue_score,
        "page_similarity": page_score,
    }

    total = (
        title_score * 0.3
        + author_score * 0.2
        + first_author_score * 0.1
        + year_score * 0.1
        + venue_score * 0.1
        + volume_issue_score * 0.08
        + page_score * 0.12
    )
    note = None
    if is_preprint_like(candidate):
        total -= PREPRINT_PENALTY
        note = "preprint_only"
    total = round(max(total, 0.0), 3)

    field_states = {
        "title": _field_state(title_score, bool(reference.title and candidate.title)),
        "authors": _field_state(
            max(author_score, first_author_score),
            bool(reference.authors and candidate.authors),
        ),
        "year": _field_state(year_score, reference.year is not None and candidate.year is not None),
        "venue": _field_state(venue_score, bool(reference.venue and candidate.venue)),
        "pages": _field_state(
            max(volume_issue_score, page_score),
            bool(reference.page or reference.article_number or reference.volume or reference.issue)
            and bool(candidate.page or candidate.article_number or candidate.volume or candidate.issue),
        ),
    }

    accept_threshold = ACCEPT_THRESHOLD if strict else ACCEPT_THRESHOLD - 0.06
    hard_title_threshold = TITLE_ACCEPT if strict else TITLE_SUGGEST
    hard_author_threshold = AUTHOR_OVERLAP_ACCEPT if strict else AUTHOR_OVERLAP_SUGGEST
    hard_title_ok = title_score >= hard_title_threshold
    hard_author_ok = first_author_score == 1.0 or author_score >= hard_author_threshold
    strong_support_count = sum(
        score >= threshold
        for score, threshold in (
            (title_score, TITLE_SUGGEST),
            (author_score, AUTHOR_OVERLAP_SUGGEST),
            (first_author_score, 1.0),
            (year_score, 0.7),
            (venue_score, 0.6),
            (page_score, 0.8),
            (volume_issue_score, 0.7),
        )
    )
    conflicting_year = reference.year is not None and candidate.year is not None and year_score == 0.0

    if (
        total >= accept_threshold
        and hard_title_ok
        and hard_author_ok
        and not conflicting_year
        and not is_preprint_like(candidate)
    ):
        decision: Literal["accept", "suggest", "reject"] = "accept"
    elif total >= SUGGEST_THRESHOLD and strong_support_count >= 2:
        decision = "suggest"
        note = note or "candidate_mismatch"
    else:
        decision = "reject"

    if mode == "correction" and decision == "reject" and total >= SUGGEST_THRESHOLD and strong_support_count >= 2:
        decision = "suggest"
        note = note or "candidate_mismatch"

    return CandidateScore(
        total=total,
        decision=decision,
        signals=signals,
        field_states=field_states,
        summary=_build_summary(field_states),
        field_diffs=_build_field_diffs(reference, candidate, signals),
        note=note,
    )

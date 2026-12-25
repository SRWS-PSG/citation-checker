from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from threading import Lock
import html
import logging
import time
from typing import Literal
import urllib.parse

import requests

from .arxiv import ArxivClient, ArxivMatch
from .transport import LookupLog, decode_json, get
from .budget import NO_BUDGET, TimeBudget
from .bibtex_parser import BibEntry
from .doi_resolver import DOIResolver, doi_source
from .jalc import JALCClient
from .nlm import NLMCatalogClient
from .etiquette import build_user_agent
from .parser import (
    contains_japanese_text,
    extract_arxiv_id,
    extract_doi,
    extract_title_candidate,
    is_website_reference,
    parse_reference_metadata,
)
from .pubmed import PubMedClient, PubMedMatch
from .scoring import (
    CandidateScore,
    ReferenceRecord,
    SUGGEST_THRESHOLD,
    normalize_author_name,
    score_candidate,
    year_similarity,
)

logger = logging.getLogger(__name__)

DOI_SOURCES = {"crossref", "datacite", "doi.org"}
CANDIDATE_SOURCES = DOI_SOURCES | {"pubmed", "arxiv", "jalc"}
API = "https://api.crossref.org/works"
RETRACTION_TYPES = {"retraction", "withdrawal", "removal", "partial_retraction"}
ALIAS_ENRICH_FLOOR = max(0.0, SUGGEST_THRESHOLD - 0.1)


@dataclass
class MatchResult:
    input_text: str
    doi: str | None
    title: str | None
    found: bool
    retracted: bool
    retraction_details: list[dict]
    status: Literal["found", "likely_wrong", "not_found", "lookup_failed", "website"] = "not_found"
    method: str | None = None
    note: str | None = None
    candidates: list[dict] | None = None
    suggestions: list[str] | None = None
    input_authors: list[str] | None = None
    matched_authors: list[str] | None = None
    arxiv_id: str | None = None
    arxiv_doi: str | None = None
    journal_ref: str | None = None
    is_website: bool = False
    best_candidate: dict | None = None
    comparison_summary: str | None = None
    field_signals: dict[str, str] | None = None
    field_diffs: dict[str, dict] | None = None
    verification_status: Literal["complete", "partial"] = "complete"
    unchecked_sources: list[str] | None = None
    source_errors: dict[str, str] | None = None
    citation_key: str | None = None
    retraction_checked: bool = True
    sources_checked: list[str] | None = None


@dataclass
class CandidateMatch:
    record: ReferenceRecord
    method: str
    score: CandidateScore


@dataclass
class SourceCollectionResult:
    source: str
    candidates: list[tuple[ReferenceRecord, str]]
    unchecked_reason: str | None = None
    error: str | None = None
    arxiv_id: str | None = None
    arxiv_doi: str | None = None
    journal_ref: str | None = None


def _published_year(work: dict) -> int | None:
    for field in ("published-print", "issued", "published-online"):
        value = work.get(field)
        if isinstance(value, dict):
            parts = value.get("date-parts") or []
            if parts and parts[0]:
                return parts[0][0]
    return None


def _extract_crossref_authors(work: dict) -> list[str]:
    authors: list[str] = []
    for author in work.get("author", []):
        family = normalize_author_name(author.get("family") or author.get("name") or "")
        if family:
            authors.append(family)
    return authors


def _page_to_article_number(page: str | None) -> str | None:
    if not page:
        return None
    if "-" in page:
        return None
    return page.strip()


def _is_preprint_work(work: dict) -> bool:
    work_type = (work.get("type") or "").lower()
    container = " ".join(work.get("container-title") or []).lower()
    return work_type == "posted-content" or "preprint" in container or "arxiv" in container


def _merge_records(primary: ReferenceRecord, secondary: ReferenceRecord | None) -> ReferenceRecord:
    if secondary is None:
        return primary
    venue_aliases: list[str] = []
    seen_aliases: set[str] = set()
    for value in [*primary.venue_aliases, *secondary.venue_aliases]:
        cleaned = (value or "").strip()
        if cleaned and cleaned not in seen_aliases:
            seen_aliases.add(cleaned)
            venue_aliases.append(cleaned)
    return ReferenceRecord(
        title=primary.title or secondary.title,
        authors=primary.authors or secondary.authors,
        year=primary.year or secondary.year,
        venue=primary.venue or secondary.venue,
        venue_aliases=venue_aliases,
        issns=primary.issns or secondary.issns,
        volume=primary.volume or secondary.volume,
        issue=primary.issue or secondary.issue,
        page=primary.page or secondary.page,
        article_number=primary.article_number or secondary.article_number,
        doi=primary.doi or secondary.doi,
        source=primary.source or secondary.source,
        source_id=primary.source_id or secondary.source_id,
        is_preprint=primary.is_preprint and secondary.is_preprint,
        aliases_resolved=primary.aliases_resolved or secondary.aliases_resolved,
    )


class CrossrefClient:
    def __init__(
        self,
        pause_sec: float = 0.2,
        strict: bool = True,
        debug: bool = False,
        email: str | None = None,
        budget: TimeBudget | None = None,
    ):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": build_user_agent(email)})
        self.pause_sec = pause_sec
        self.strict = strict
        self.debug = debug
        self.email = email
        self.budget = budget or NO_BUDGET
        self._lock = Lock()
        self._doi_cache: dict[str, tuple[dict | None, str]] = {}
        self._retraction_cache: dict[str, tuple[bool, list[dict]]] = {}
        self._bibliographic_cache: dict[tuple[str, int], list[dict]] = {}
        self.lookup_log = LookupLog()
        shared = {"budget": self.budget, "lookup_log": self.lookup_log}
        self._nlm = NLMCatalogClient(pause_sec=pause_sec, email=email, **shared)
        self._resolver = DOIResolver(pause_sec=pause_sec, email=email, **shared)
        self._pubmed = PubMedClient(pause_sec=pause_sec, email=email, **shared)
        self._arxiv = ArxivClient(pause_sec=max(pause_sec, 3.0), **shared)
        self._jalc = JALCClient(pause_sec=pause_sec, email=email, **shared)

    def _source_exception(self, exc: Exception) -> str:
        return type(exc).__name__

    def _get(self, url: str, params: dict | None = None, *, source: str | None = None):
        if self.budget.expired:
            if source == "crossref-updates":
                self.lookup_log.fail(source, "budget")
            return None
        lookup_source = "crossref-updates" if source == "crossref-updates" else "crossref"
        try:
            response = get(
                self.session, url, self.budget, self.lookup_log,
                lookup_source,
                params=params,
            )
            time.sleep(self.pause_sec)
            return decode_json(response, self.lookup_log, lookup_source)
        except requests.HTTPError as exc:
            resp = exc.response
            status = resp.status_code if resp is not None else "?"
            body = (resp.text[:200] if resp is not None else "").replace("\n", " ").strip()
            logger.warning("Crossref HTTP %s for %s | %s", status, url, body)
            # 4xx is almost always a client/code bug — surface it in diagnostics
            # so the next regression of this kind is visible to the user.
            if source and isinstance(status, int) and 400 <= status < 500:
                self.budget.mark_source_error(source, f"HTTP {status}: {body[:140]}")
            return None
        except requests.RequestException as exc:
            logger.info("Crossref request failed for %s: %s", url, type(exc).__name__)
            return None

    def search_bibliographic(self, ref: str) -> dict | None:
        items = self.search_bibliographic_items(ref)
        return items[0] if items else None

    def search_bibliographic_items(self, ref: str, rows: int = 5) -> list[dict]:
        cache_key = (ref, rows)
        with self._lock:
            if cache_key in self._bibliographic_cache:
                self.lookup_log.answer("crossref")
                return self._bibliographic_cache[cache_key]
        params = {
            "query.bibliographic": ref,
            "rows": rows,
            "select": "DOI,title,issued,published-print,published-online,container-title,ISSN,volume,issue,page,type,author",
        }
        payload = self._get(API, params, source="crossref-bibliographic")
        if not payload:
            return []
        items = payload.get("message", {}).get("items", [])
        with self._lock:
            self._bibliographic_cache[cache_key] = items
        return items

    def get_work(self, doi: str) -> dict | None:
        # Crossref's /works/{doi} endpoint does not support the `select` parameter
        # (returns HTTP 400 "This route does not support select"), unlike the
        # /works search endpoint. Always request the full work record.
        payload = self._get(f"{API}/{urllib.parse.quote(doi)}", source="crossref-doi")
        if not payload:
            return None
        return payload.get("message")

    def find_updates_for(self, doi: str) -> list[dict]:
        payload = self._get(
            API,
            {"filter": f"updates:{doi},is-update:true", "rows": 1000, "select": "DOI,update-to"},
            source="crossref-updates",
        )
        if not payload:
            return []
        return payload.get("message", {}).get("items", [])

    def is_retracted(self, doi: str | None) -> tuple[bool, list[dict]]:
        if not doi:
            return False, []
        with self._lock:
            if doi in self._retraction_cache:
                self.lookup_log.answer("crossref-updates")
                return self._retraction_cache[doi]
        notices = self.find_updates_for(doi)
        hits: list[dict] = []
        seen: set[tuple[str | None, str | None]] = set()
        for notice in notices:
            for update in notice.get("update-to", []):
                update_type = (update.get("type") or "").lower()
                if update_type not in RETRACTION_TYPES:
                    continue
                key = (notice.get("DOI"), update_type)
                if key in seen:
                    continue
                seen.add(key)
                hits.append(
                    {
                        "notice_doi": notice.get("DOI"),
                        "update_type": update.get("type"),
                        "source": update.get("source"),
                        "updated": update.get("updated", {}),
                        "label": update.get("label"),
                    }
                )
        result = (bool(hits), hits)
        if self.lookup_log.can_cache("crossref-updates"):
            with self._lock:
                self._retraction_cache[doi] = result
        return result

    def _doi_metadata_to_work(self, doi_meta) -> dict:
        work = {
            "DOI": doi_meta.doi,
            "title": [doi_meta.title] if doi_meta.title else [],
            "author": [
                {"family": author.get("family", ""), "given": author.get("given", "")}
                for author in doi_meta.authors
            ],
            "container-title": [doi_meta.container_title] if doi_meta.container_title else [],
            "volume": doi_meta.volume,
            "issue": doi_meta.issue,
            "page": doi_meta.page,
            "type": "journal-article",
        }
        if doi_meta.year:
            work["issued"] = {"date-parts": [[doi_meta.year]]}
        return work

    def _resolve_doi_work(self, doi: str) -> tuple[dict | None, str]:
        with self._lock:
            if doi in self._doi_cache:
                cached = self._doi_cache[doi]
                self.lookup_log.answer(doi_source(cached[1]))
                return cached

        ra = self._resolver.detect_ra(doi)
        if ra == "Crossref":
            result = (self.get_work(doi), "doi-crossref")
        elif ra == "DataCite":
            doi_meta = self._resolver.resolve_via_datacite(doi)
            result = ((self._doi_metadata_to_work(doi_meta) if doi_meta else None), "doi-datacite")
        elif ra == "JaLC":
            doi_meta = self._resolver.resolve_via_content_negotiation(doi)
            result = ((self._doi_metadata_to_work(doi_meta) if doi_meta else None), "doi-jalc")
        elif ra:
            doi_meta = self._resolver.resolve_via_content_negotiation(doi)
            result = ((self._doi_metadata_to_work(doi_meta) if doi_meta else None), f"doi-{ra.lower()}")
        else:
            work = self.get_work(doi)
            if work:
                result = (work, "doi-crossref")
            else:
                doi_meta = self._resolver.resolve_via_content_negotiation(doi)
                result = ((self._doi_metadata_to_work(doi_meta) if doi_meta else None), "doi-content-negotiation")

        source = doi_source(result[1])
        blockers = None if result[0] else DOI_SOURCES
        if not self.budget.expired and self.lookup_log.can_cache(source, blockers):
            with self._lock:
                self._doi_cache[doi] = result
        return result

    def _work_to_record(
        self,
        work: dict,
        source: str,
        source_id: str | None = None,
        *,
        resolve_aliases: bool = True,
    ) -> ReferenceRecord:
        page = work.get("page")
        venue = html.unescape((work.get("container-title") or [""])[0] or "") or None
        issns = work.get("ISSN") or []
        venue_aliases = self._nlm.journal_aliases(title=venue, issns=issns) if resolve_aliases else []
        return ReferenceRecord(
            title=html.unescape((work.get("title") or [""])[0] or "") or None,
            authors=_extract_crossref_authors(work),
            year=_published_year(work),
            venue=venue,
            venue_aliases=venue_aliases,
            issns=[issn for issn in issns if issn],
            volume=work.get("volume"),
            issue=work.get("issue"),
            page=page,
            article_number=_page_to_article_number(page),
            doi=work.get("DOI"),
            source=source,
            source_id=source_id,
            is_preprint=_is_preprint_work(work),
            aliases_resolved=resolve_aliases,
        )

    def _pubmed_to_record(self, hit: PubMedMatch) -> ReferenceRecord:
        venue_aliases = [value for value in (hit.journal, hit.journal_full) if value]
        return ReferenceRecord(
            title=hit.title,
            authors=[normalize_author_name(author) for author in hit.authors if normalize_author_name(author)],
            year=hit.year,
            venue=hit.journal,
            venue_aliases=venue_aliases,
            volume=hit.volume,
            issue=hit.issue,
            page=hit.pages,
            article_number=_page_to_article_number(hit.pages),
            doi=hit.doi,
            source="pubmed",
            source_id=hit.pmid,
            aliases_resolved=True,
        )

    def _arxiv_to_record(self, match: ArxivMatch) -> ReferenceRecord:
        year = None
        if match.published:
            try:
                year = datetime.fromisoformat(match.published.replace("Z", "+00:00")).year
            except ValueError:
                year = None
        authors = [normalize_author_name(author) for author in match.authors if normalize_author_name(author)]
        return ReferenceRecord(
            title=match.title,
            authors=authors,
            year=year,
            venue=match.journal_ref or "arXiv",
            page=None,
            article_number=None,
            doi=match.doi,
            source="arxiv",
            source_id=match.arxiv_id,
            is_preprint=True,
            aliases_resolved=True,
        )

    def _record_with_aliases(self, record: ReferenceRecord) -> ReferenceRecord:
        if record.aliases_resolved:
            return record
        if not record.venue and not record.issns:
            return replace(record, aliases_resolved=True)
        aliases = self._nlm.journal_aliases(title=record.venue, issns=record.issns)
        return replace(record, venue_aliases=aliases, aliases_resolved=True)

    def _should_enrich_aliases(
        self,
        input_record: ReferenceRecord,
        candidate: CandidateMatch,
    ) -> bool:
        if not input_record.venue or not candidate.record.venue:
            return False
        if candidate.record.aliases_resolved:
            return False
        if candidate.score.total < ALIAS_ENRICH_FLOOR:
            return False
        return candidate.score.signals.get("venue_similarity", 0.0) < 1.0

    def _candidate_payload(self, candidate: CandidateMatch) -> dict:
        record = candidate.record
        return {
            "title": record.title,
            "doi": record.doi,
            "source": record.source,
            "method": candidate.method,
            "score": candidate.score.total,
            "decision": candidate.score.decision,
            "field_summary": candidate.score.summary,
            "field_states": candidate.score.field_states,
            "field_diffs": candidate.score.field_diffs,
            "signals": candidate.score.signals,
            "year": record.year,
            "container": record.venue,
            "page": record.page,
            "volume": record.volume,
            "issue": record.issue,
        }

    def _result_from_candidate(
        self,
        input_text: str,
        input_record: ReferenceRecord,
        candidate: CandidateMatch,
        status: Literal["found", "likely_wrong"],
        note: str | None,
        extra_candidates: list[CandidateMatch] | None = None,
        arxiv_id: str | None = None,
        arxiv_doi: str | None = None,
        journal_ref: str | None = None,
        verification_status: Literal["complete", "partial"] = "complete",
        unchecked_sources: list[str] | None = None,
        source_errors: dict[str, str] | None = None,
    ) -> MatchResult:
        retracted, details = self.is_retracted(candidate.record.doi)
        candidates_payload = [self._candidate_payload(item) for item in (extra_candidates or [])] or None
        suggestions = None
        if candidates_payload:
            suggestions = [
                f"{item['title']} ({item.get('doi') or 'DOIなし'})"
                for item in candidates_payload
                if item.get("title")
            ] or None
        return MatchResult(
            input_text=input_text,
            doi=candidate.record.doi,
            title=candidate.record.title,
            found=status == "found",
            retracted=retracted,
            retraction_details=details,
            status=status,
            method=candidate.method,
            note=note,
            candidates=candidates_payload,
            suggestions=suggestions,
            input_authors=input_record.authors or None,
            matched_authors=candidate.record.authors[:5] or None,
            arxiv_id=arxiv_id,
            arxiv_doi=arxiv_doi,
            journal_ref=journal_ref,
            best_candidate=self._candidate_payload(candidate),
            comparison_summary=candidate.score.summary,
            field_signals=candidate.score.field_states,
            field_diffs=candidate.score.field_diffs,
            verification_status=verification_status,
            unchecked_sources=unchecked_sources or None,
            source_errors=source_errors or None,
        )

    def _sort_candidates(self, candidates: list[CandidateMatch]) -> list[CandidateMatch]:
        decision_rank = {"accept": 2, "suggest": 1, "reject": 0}
        return sorted(
            candidates,
            key=lambda candidate: (
                decision_rank[candidate.score.decision],
                candidate.score.total,
                0 if candidate.record.is_preprint else 1,
            ),
            reverse=True,
        )

    def _enrich_pubmed_candidate(
        self,
        input_record: ReferenceRecord,
        candidate: CandidateMatch,
        mode: Literal["verification", "correction"],
    ) -> CandidateMatch:
        if not candidate.method.startswith("pubmed") or not candidate.record.doi:
            return candidate

        work, doi_method = self._resolve_doi_work(candidate.record.doi)
        if not work:
            return candidate

        enriched_record = _merge_records(
            candidate.record,
            self._work_to_record(
                work,
                source="pubmed-doi",
                source_id=candidate.record.source_id,
                resolve_aliases=False,
            ),
        )
        enriched_score = score_candidate(
            input_record,
            enriched_record,
            mode=mode,
            strict=self.strict,
        )
        return CandidateMatch(
            record=enriched_record,
            method=f"{candidate.method}+{doi_method}",
            score=enriched_score,
        )

    def _collect_crossref_candidates(self, input_text: str) -> list[tuple[ReferenceRecord, str]]:
        items = self.search_bibliographic_items(input_text, rows=5)
        return [
            (self._work_to_record(item, source="crossref", resolve_aliases=False), "bibliographic")
            for item in items
        ]

    def _collect_pubmed_candidates(self, input_text: str, title_guess: str | None) -> list[tuple[ReferenceRecord, str]]:
        seen: set[tuple[str | None, str | None]] = set()
        collected: list[tuple[ReferenceRecord, str]] = []
        for hit in self._pubmed.search_full_citation(input_text):
            record = self._pubmed_to_record(hit)
            key = (record.doi, record.title)
            if key not in seen:
                seen.add(key)
                collected.append((record, "pubmed-full-citation"))
        if title_guess:
            for hit in self._pubmed.search_title_exact(title_guess):
                record = self._pubmed_to_record(hit)
                key = (record.doi, record.title)
                if key not in seen:
                    seen.add(key)
                    collected.append((record, "pubmed-title"))
        return collected

    def _collect_arxiv_candidates(
        self,
        arxiv_id: str | None,
        title_guess: str | None,
        input_authors: list[str],
    ) -> tuple[list[tuple[ReferenceRecord, str]], str | None, str | None, str | None]:
        if not arxiv_id and not title_guess:
            return [], None, None, None

        collected: list[tuple[ReferenceRecord, str]] = []
        match: ArxivMatch | None = None
        method = "arxiv-no-query"
        if arxiv_id:
            match, method = self._arxiv.verify_reference(arxiv_id=arxiv_id)
        elif title_guess:
            match, method = self._arxiv.verify_reference(title=title_guess, authors=input_authors)

        if not match:
            return [], arxiv_id, None, None

        arxiv_record = self._arxiv_to_record(match)
        collected.append((arxiv_record, method))
        if match.doi:
            work, doi_method = self._resolve_doi_work(match.doi)
            if work:
                collected.insert(
                    0,
                    (self._work_to_record(work, source="arxiv-published", resolve_aliases=False), doi_method),
                )
        elif match.title:
            query = f"{match.title} {' '.join(input_authors[:2])}".strip()
            for item in self.search_bibliographic_items(query, rows=3):
                collected.append(
                    (self._work_to_record(item, source="arxiv-crossref", resolve_aliases=False), "arxiv-crossref")
                )
        return collected, match.arxiv_id, match.doi, match.journal_ref

    def _collect_jalc_candidates(self, title_guess: str | None) -> list[tuple[ReferenceRecord, str]]:
        if not title_guess or not contains_japanese_text(title_guess):
            return []

        collected: list[tuple[ReferenceRecord, str]] = []
        for hit in self._jalc.search_title(title_guess, rows=5):
            doi = hit.get("doi")
            title = hit.get("title")
            if not doi:
                continue
            work, doi_method = self._resolve_doi_work(doi)
            if work:
                collected.append(
                    (
                        self._work_to_record(work, source="jalc", source_id=doi, resolve_aliases=False),
                        f"jalc-title+{doi_method}",
                    )
                )
                continue
            collected.append(
                (
                    ReferenceRecord(
                        title=title,
                        doi=doi,
                        source="jalc-search",
                        source_id=doi,
                        aliases_resolved=True,
                    ),
                    "jalc-title",
                )
            )
        return collected

    def _collect_crossref_source(self, input_text: str) -> SourceCollectionResult:
        if self.budget.expired:
            return SourceCollectionResult(source="crossref", candidates=[], unchecked_reason="budget")
        try:
            return SourceCollectionResult(
                source="crossref",
                candidates=self._collect_crossref_candidates(input_text),
            )
        except Exception as exc:
            return SourceCollectionResult(source="crossref", candidates=[], error=self._source_exception(exc))

    def _collect_pubmed_source(self, input_text: str, title_guess: str | None) -> SourceCollectionResult:
        if self.budget.expired:
            return SourceCollectionResult(source="pubmed", candidates=[], unchecked_reason="budget")
        try:
            return SourceCollectionResult(
                source="pubmed",
                candidates=self._collect_pubmed_candidates(input_text, title_guess),
            )
        except Exception as exc:
            return SourceCollectionResult(source="pubmed", candidates=[], error=self._source_exception(exc))

    def _collect_arxiv_source(
        self,
        arxiv_id: str | None,
        title_guess: str | None,
        input_authors: list[str],
    ) -> SourceCollectionResult:
        if not arxiv_id and not title_guess:
            return SourceCollectionResult(source="arxiv", candidates=[])
        if self.budget.expired and not arxiv_id:
            return SourceCollectionResult(source="arxiv", candidates=[], unchecked_reason="budget")
        try:
            candidates, aid, adoi, jref = self._collect_arxiv_candidates(
                arxiv_id,
                title_guess if not self.budget.expired else None,
                input_authors,
            )
            return SourceCollectionResult(
                source="arxiv",
                candidates=candidates,
                arxiv_id=aid,
                arxiv_doi=adoi,
                journal_ref=jref,
            )
        except Exception as exc:
            return SourceCollectionResult(
                source="arxiv", candidates=[], error=self._source_exception(exc), arxiv_id=arxiv_id,
            )

    def _collect_jalc_source(self, title_guess: str | None) -> SourceCollectionResult:
        if not title_guess or not contains_japanese_text(title_guess):
            return SourceCollectionResult(source="jalc", candidates=[])
        if self.budget.expired:
            return SourceCollectionResult(source="jalc", candidates=[], unchecked_reason="budget")
        try:
            return SourceCollectionResult(
                source="jalc",
                candidates=self._collect_jalc_candidates(title_guess),
            )
        except Exception as exc:
            return SourceCollectionResult(source="jalc", candidates=[], error=self._source_exception(exc))

    def _collect_candidates_parallel(
        self,
        input_text: str,
        title_guess: str | None,
        input_arxiv_id: str | None,
        input_authors: list[str],
    ) -> tuple[list[tuple[ReferenceRecord, str]], str | None, str | None, str | None, list[str], dict[str, str]]:
        tasks = [
            lambda: self._collect_crossref_source(input_text),
            lambda: self._collect_pubmed_source(input_text, title_guess),
        ]
        if input_arxiv_id or title_guess:
            tasks.append(lambda: self._collect_arxiv_source(input_arxiv_id, title_guess, input_authors))
        if title_guess and contains_japanese_text(title_guess):
            tasks.append(lambda: self._collect_jalc_source(title_guess))

        outcomes: list[SourceCollectionResult] = []
        with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
            futures = [executor.submit(task) for task in tasks]
            for future in futures:
                outcomes.append(future.result())

        raw_candidates: list[tuple[ReferenceRecord, str]] = []
        unchecked_sources: list[str] = []
        source_errors: dict[str, str] = {}
        arxiv_id = None
        arxiv_doi = None
        journal_ref = None

        for outcome in outcomes:
            raw_candidates.extend(outcome.candidates)
            if outcome.unchecked_reason == "budget":
                unchecked_sources.append(outcome.source)
                self.budget.mark_skipped(outcome.source)
            if outcome.error:
                source_errors[outcome.source] = outcome.error
                self.budget.mark_source_error(outcome.source, outcome.error)
            if outcome.source == "arxiv":
                arxiv_id = outcome.arxiv_id
                arxiv_doi = outcome.arxiv_doi
                journal_ref = outcome.journal_ref

        return raw_candidates, arxiv_id, arxiv_doi, journal_ref, unchecked_sources, source_errors

    def _evaluate_candidates(
        self,
        input_record: ReferenceRecord,
        raw_candidates: list[tuple[ReferenceRecord, str]],
        mode: Literal["verification", "correction"] = "verification",
    ) -> list[CandidateMatch]:
        deduped: list[tuple[ReferenceRecord, str]] = []
        seen: set[tuple[str | None, str | None, str | None]] = set()
        for record, method in raw_candidates:
            key = (record.doi, record.title, record.source_id)
            if key in seen:
                continue
            seen.add(key)
            deduped.append((record, method))

        evaluated = [
            CandidateMatch(
                record=record,
                method=method,
                score=score_candidate(input_record, record, mode=mode, strict=self.strict),
            )
            for record, method in deduped
        ]
        if input_record.venue:
            alias_enriched: list[CandidateMatch] = []
            for candidate in evaluated:
                if self._should_enrich_aliases(input_record, candidate):
                    record = self._record_with_aliases(candidate.record)
                    candidate = CandidateMatch(
                        record=record,
                        method=candidate.method,
                        score=score_candidate(input_record, record, mode=mode, strict=self.strict),
                    )
                alias_enriched.append(candidate)
            evaluated = alias_enriched
        if mode == "verification":
            verified_enriched: list[CandidateMatch] = []
            for candidate in evaluated:
                if candidate.score.decision == "accept":
                    candidate = self._enrich_pubmed_candidate(input_record, candidate, mode)
                verified_enriched.append(candidate)
            evaluated = verified_enriched
        return self._sort_candidates(evaluated)

    def check_one(self, input_text: str) -> MatchResult:
        record = parse_reference_metadata(input_text)
        return self._check(
            input_text, record, extract_doi(input_text), extract_arxiv_id(input_text),
            record.title or extract_title_candidate(input_text), is_website_reference(input_text),
        )

    def check_entry(self, entry: BibEntry) -> MatchResult:
        """Match the supplied fields without parsing the display line."""
        record = entry.record
        website = not (record.doi or entry.arxiv_id or record.venue) and is_website_reference(
            entry.text
        )
        result = self._check(
            entry.text, record, record.doi, entry.arxiv_id, record.title, website,
        )
        result.citation_key = entry.key
        return result

    def _check(
        self,
        input_text: str,
        input_record: ReferenceRecord,
        input_doi: str | None,
        input_arxiv_id: str | None,
        title_guess: str | None,
        website: bool,
    ) -> MatchResult:
        self.lookup_log.reset()
        result = self._match(
            input_text, input_record, input_doi, input_arxiv_id, title_guess, website,
        )
        failures = self.lookup_log.failed
        result.sources_checked = sorted(
            self.lookup_log.answered - failures.keys() - {"nlm-catalog", "doi-ra"}
        )
        result.retraction_checked = bool(
            result.doi and result.status in {"found", "likely_wrong"}
            and "crossref-updates" not in failures
        )
        relevant = {"crossref-updates"}
        if result.status == "not_found":
            relevant = DOI_SOURCES if input_doi else CANDIDATE_SOURCES
            if relevant.intersection(failures):
                result.status = "lookup_failed"
                result.note = "lookup_failed"
        elif result.status == "likely_wrong":
            relevant.add("nlm-catalog")
            if not input_doi:
                relevant.update(CANDIDATE_SOURCES)
        errors = {key: failures[key] for key in sorted(relevant.intersection(failures))}
        if errors:
            result.verification_status = "partial"
            result.source_errors = {**(result.source_errors or {}), **errors}
        return result

    def _match(
        self,
        input_text: str,
        input_record: ReferenceRecord,
        input_doi: str | None,
        input_arxiv_id: str | None,
        title_guess: str | None,
        website: bool,
    ) -> MatchResult:
        if website:
            return MatchResult(
                input_text=input_text,
                doi=None,
                title=None,
                found=True,
                retracted=False,
                retraction_details=[],
                status="website",
                method="website",
                note="website_reference",
                is_website=True,
                input_authors=input_record.authors or None,
            )

        if input_doi:
            work, method = self._resolve_doi_work(input_doi)
            if not work:
                return MatchResult(
                    input_text=input_text,
                    doi=input_doi,
                    title=None,
                    found=False,
                    retracted=False,
                    retraction_details=[],
                    status="not_found",
                    method=method,
                    note="doi_not_resolved",
                    input_authors=input_record.authors or None,
                    suggestions=[
                        f"DOI解決失敗: {input_doi}",
                        f"doi.orgで確認: https://doi.org/{input_doi}",
                    ],
                )

            record = self._work_to_record(work, source="doi", source_id=input_doi, resolve_aliases=False)
            score = score_candidate(input_record, record, mode="verification", strict=self.strict)
            if self._should_enrich_aliases(
                input_record,
                CandidateMatch(record=record, method=method, score=score),
            ):
                record = self._record_with_aliases(record)
                score = score_candidate(input_record, record, mode="verification", strict=self.strict)
            note = None
            if input_record.year is not None and record.year is not None and year_similarity(input_record.year, record.year) == 0.7:
                note = "year_warning"
            candidate = CandidateMatch(record=record, method=method, score=score)
            status: Literal["found", "likely_wrong"] = "found" if score.decision == "accept" else "likely_wrong"
            if status == "likely_wrong":
                note = score.note or note or "candidate_mismatch"
            return self._result_from_candidate(input_text, input_record, candidate, status, note)

        raw_candidates, arxiv_id, arxiv_doi, journal_ref, unchecked_sources, source_errors = self._collect_candidates_parallel(
            input_text,
            title_guess,
            input_arxiv_id,
            input_record.authors,
        )
        verified = self._evaluate_candidates(input_record, raw_candidates, mode="verification")
        accepted = [candidate for candidate in verified if candidate.score.decision == "accept"]
        if accepted:
            chosen = accepted[0]
            note = None
            if input_record.year is not None and chosen.record.year is not None and year_similarity(input_record.year, chosen.record.year) == 0.7:
                note = "year_warning"
            return self._result_from_candidate(
                input_text,
                input_record,
                chosen,
                "found",
                note,
                arxiv_id=arxiv_id,
                arxiv_doi=arxiv_doi,
                journal_ref=journal_ref,
            )

        verification_status: Literal["complete", "partial"] = (
            "partial" if unchecked_sources or source_errors else "complete"
        )

        correction = self._evaluate_candidates(input_record, raw_candidates, mode="correction")
        suggestions = [candidate for candidate in correction if candidate.score.decision == "suggest"]
        if suggestions:
            chosen = suggestions[0]
            top = suggestions[:3]
            note = chosen.score.note or "candidate_mismatch"
            return self._result_from_candidate(
                input_text,
                input_record,
                chosen,
                "likely_wrong",
                note,
                extra_candidates=top,
                arxiv_id=arxiv_id,
                arxiv_doi=arxiv_doi,
                journal_ref=journal_ref,
                verification_status=verification_status,
                unchecked_sources=unchecked_sources,
                source_errors=source_errors,
            )

        debug_candidates = None
        if self.debug and correction:
            debug_candidates = [self._candidate_payload(candidate) for candidate in correction[:3]]
        suggestions_text = None
        if title_guess:
            suggestions_text = [
                f"タイトル候補でウェブ検索: \"{title_guess}\"",
                "Google検索: https://www.google.com/search?q=" + urllib.parse.quote_plus(title_guess),
            ]
        return MatchResult(
            input_text=input_text,
            doi=None,
            title=None,
            found=False,
            retracted=False,
            retraction_details=[],
            status="not_found",
            method="bibliographic",
            note="no_match",
            candidates=debug_candidates,
            suggestions=suggestions_text,
            input_authors=input_record.authors or None,
            arxiv_id=arxiv_id,
            arxiv_doi=arxiv_doi,
            journal_ref=journal_ref,
            verification_status=verification_status,
            unchecked_sources=unchecked_sources or None,
            source_errors=source_errors or None,
        )

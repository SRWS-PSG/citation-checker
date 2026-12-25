from __future__ import annotations

from typing import Iterable

from . import __version__
from .bibtex_parser import SkippedEntry
from .crossref import MatchResult


FIELD_LABEL = {
    "title": "📄 タイトル",
    "authors": "👤 著者",
    "year": "📅 出版年",
    "venue": "📚 掲載先",
    "pages": "📖 巻号・ページ",
}
FIELD_ORDER = ("title", "authors", "year", "venue", "pages")
ATTENTION_STATES = {"mismatch", "abbrev", "near", "missing_input", "missing_candidate"}


def _field_diffs(result: MatchResult) -> dict[str, dict] | None:
    if result.field_diffs:
        return result.field_diffs
    if result.best_candidate:
        return result.best_candidate.get("field_diffs")
    return None


def _render_field_diffs(diffs: dict[str, dict] | None) -> list[str]:
    if not diffs:
        return []
    needs: list[tuple[str, dict]] = []
    oks: list[str] = []
    for key in FIELD_ORDER:
        d = diffs.get(key)
        if not d:
            continue
        state = d.get("state")
        if state == "ok":
            oks.append(FIELD_LABEL[key])
        elif state in ATTENTION_STATES:
            needs.append((key, d))
    lines: list[str] = []
    if needs:
        lines.append(f"- ⚠ 要確認 ({len(needs)}件):")
        for key, d in needs:
            label = FIELD_LABEL[key]
            iv = d.get("input_value") or "(なし)"
            cv = d.get("candidate_value") or "(取得不可)"
            state = d.get("state")
            if state in {"missing_input", "missing_candidate"}:
                lines.append(f"  - {label}: 入力={iv} / Crossref={cv}")
            else:
                lines.append(f'  - {label}: "{iv}" → Crossref では "{cv}"')
            if d.get("reason"):
                lines.append(f"    （{d['reason']}）")
    if oks:
        lines.append(f"- ✓ 一致 ({len(oks)}件): {', '.join(oks)}")
    return lines


def _candidate_lines(result: MatchResult) -> list[str]:
    lines: list[str] = []
    for candidate in result.candidates or []:
        title = candidate.get("title") or "(no title)"
        lines.append(f"- **{title}**")
        if candidate.get("doi"):
            lines.append(f"- DOI: `{candidate['doi']}`")
        if candidate.get("field_summary"):
            lines.append(f"- 比較: {candidate['field_summary']}")
        if candidate.get("container") or candidate.get("year"):
            venue = candidate.get("container") or "N/A"
            year = candidate.get("year") or "N/A"
            lines.append(f"- 書誌: {venue} / {year}")
        lines.append("")
    return lines


def _verification_lines(result: MatchResult) -> list[str]:
    if result.verification_status != "partial":
        return []
    lines = ["- 検証状態: 一部ソースを検証できませんでした。"]
    if result.unchecked_sources:
        lines.append("- 未検証ソース: " + ", ".join(f"`{source}`" for source in result.unchecked_sources))
    if result.source_errors:
        joined = ", ".join(f"`{source}`={message}" for source, message in result.source_errors.items())
        lines.append(f"- ソースエラー: {joined}")
    return lines


def _input_lines(result: MatchResult) -> list[str]:
    lines = [f"- 引用キー: `{result.citation_key}`"] if result.citation_key else []
    return [*lines, f"- 入力: `{result.input_text}`"]


def _section_lookup_failed(result: MatchResult) -> list[str]:
    lines = ["## 📡 照合できなかった（通信）", "", *_input_lines(result)]
    if result.doi:
        lines.append(f"- DOI: `{result.doi}`")
    for source, reason in (result.source_errors or {}).items():
        lines.append(f"- `{source}`: {reason}")
    lines.extend(["- 文献が存在しないことを示す結果ではありません。時間をおいて再照合してください。", ""])
    return lines


def _section_year_warning(result: MatchResult) -> list[str]:
    lines = [
        "## △ 出版年注意",
        "",
        *_input_lines(result),
    ]
    if result.title:
        lines.append(f"- マッチ: **{result.title}**")
    if result.doi:
        lines.append(f"- DOI: `{result.doi}`")
    diff_lines = _render_field_diffs(_field_diffs(result))
    if diff_lines:
        lines.extend(diff_lines)
    else:
        lines.append("- 注: タイトル・著者は一致していますが、出版年が参照と異なる可能性があります。")
    lines.extend(_verification_lines(result))
    lines.append("")
    return lines


def _section_not_found(result: MatchResult) -> list[str]:
    lines = [
        "## ❌ 未発見",
        "",
        *_input_lines(result),
        f"- 理由: {result.note or '候補なし'}",
        "",
    ]
    lines.extend(_verification_lines(result))
    lines.append("")
    if result.candidates:
        lines += ["### 候補", ""]
        lines += _candidate_lines(result)
    if result.suggestions:
        lines += ["### 次のチェック候補", ""]
        lines.extend(f"- {item}" for item in result.suggestions)
        lines.append("")
    return lines


def _section_likely_wrong(result: MatchResult) -> list[str]:
    lines = [
        "## ⚠️ Likely Wrong Citation",
        "",
        *_input_lines(result),
    ]
    if result.title:
        lines.append(f"- 最有力候補: **{result.title}**")
    if result.doi:
        lines.append(f"- DOI: `{result.doi}`")
    lines.extend(_render_field_diffs(_field_diffs(result)))
    if result.note:
        lines.append(f"- 注記: {result.note}")
    lines.extend(_verification_lines(result))
    lines.append("")
    if result.candidates:
        lines += ["### 修正候補", ""]
        lines += _candidate_lines(result)
    return lines


def _section_retracted(result: MatchResult) -> list[str]:
    lines = [
        "## 🚩 撤回・撤回相当（Crossref 更新通知）",
        "",
        *_input_lines(result),
        f"- マッチ: **{result.title or '(no title)'}**",
        f"- DOI: `{result.doi}`",
        "",
        "### 参照された更新（通知）",
        "",
    ]
    for detail in result.retraction_details:
        updated = detail.get("updated", {}).get("date-time") or "N/A"
        lines.append(
            f"- 種別: **{detail.get('update_type')}**, 通知DOI: `{detail.get('notice_doi')}`, "
            f"source: `{detail.get('source') or 'N/A'}`, date: `{updated}`"
        )
    lines.extend(_verification_lines(result))
    lines.append("")
    return lines


def _section_website(result: MatchResult) -> list[str]:
    return [
        "### 🌐 ウェブサイト参照",
        *_input_lines(result),
        "- 説明: ソフトウェア/ウェブサイト参照のため学術DB検索はスキップしました。",
        "",
    ]


def _section_partial(result: MatchResult) -> list[str]:
    lines = [
        "## ⏱ 検証未完了",
        "",
        *_input_lines(result),
    ]
    if result.title:
        lines.append(f"- 現時点のマッチ: **{result.title}**")
    if result.doi:
        lines.append(f"- DOI: `{result.doi}`")
    if result.comparison_summary:
        lines.append(f"- 比較: {result.comparison_summary}")
    lines.extend(_verification_lines(result))
    lines.append("")
    return lines


def make_markdown_bad_only(results: Iterable[MatchResult]) -> str:
    bad = [
        result
        for result in results
        if result.status in {"likely_wrong", "not_found", "lookup_failed"}
        or result.retracted
        or result.note == "year_warning"
        or result.verification_status == "partial"
    ]
    lines = [
        "# Reference Audit Report",
        "",
        "対象：貼り付けテキストのうち **問題があった書誌**（未発見／誤引用候補／撤回系）だけを列挙しています。",
        "",
    ]
    if not bad:
        lines.append("_問題のある書誌は見つかりませんでした。_")
        return "\n".join(lines)

    for result in bad:
        if result.status == "lookup_failed":
            lines += _section_lookup_failed(result)
        elif result.retracted:
            lines += _section_retracted(result)
        elif result.verification_status == "partial" and result.status == "found":
            lines += _section_partial(result)
        elif result.note == "year_warning" and result.status == "found":
            lines += _section_year_warning(result)
        elif result.status == "likely_wrong":
            lines += _section_likely_wrong(result)
        else:
            lines += _section_not_found(result)
    return "\n".join(lines)


def make_markdown_full(results: Iterable[MatchResult]) -> str:
    results = list(results)
    bad = [
        result
        for result in results
        if result.status in {"likely_wrong", "not_found", "lookup_failed"}
        or result.retracted
        or result.note == "year_warning"
        or result.verification_status == "partial"
    ]
    ok = [
        result
        for result in results
        if result.status == "found"
        and not result.retracted
        and result.note != "year_warning"
        and result.verification_status != "partial"
    ]
    websites = [result for result in results if result.status == "website"]
    lines = [
        "# Reference Audit Report (Full)",
        "",
        f"合計: {len(results)}、正常: {len(ok)}、問題あり: {len(bad)}、ウェブサイト: {len(websites)}",
        "",
        "## 問題あり",
        "",
    ]
    if not bad:
        lines.append("_問題のある書誌は見つかりませんでした。_")
    else:
        for result in bad:
            if result.status == "lookup_failed":
                lines += _section_lookup_failed(result)
            elif result.retracted:
                lines += _section_retracted(result)
            elif result.verification_status == "partial" and result.status == "found":
                lines += _section_partial(result)
            elif result.note == "year_warning" and result.status == "found":
                lines += _section_year_warning(result)
            elif result.status == "likely_wrong":
                lines += _section_likely_wrong(result)
            else:
                lines += _section_not_found(result)

    lines += ["## 正常", ""]
    if not ok:
        lines.append("_該当なし_")
    else:
        for result in ok:
            lines += [
                "### ✅ 正常",
                *_input_lines(result),
                f"- マッチ: **{result.title or '(no title)'}**",
            ]
            if result.doi:
                lines.append(f"- DOI: `{result.doi}`")
            if result.comparison_summary:
                lines.append(f"- 比較: {result.comparison_summary}")
            lines.append("")

    if websites:
        lines += ["## ウェブサイト/ソフトウェア参照（検証対象外）", ""]
        for result in websites:
            lines += _section_website(result)
    return "\n".join(lines)


def make_json_report(results: list[MatchResult], skipped: list[SkippedEntry]) -> dict:
    """Build the versioned CLI payload, including successful matches."""
    statuses = ("found", "likely_wrong", "not_found", "lookup_failed", "website")
    return {
        "schema_version": 1,
        "tool": "citeguard",
        "version": __version__,
        "summary": {
            "total": len(results),
            **{name: sum(r.status == name for r in results) for name in statuses},
            "retracted": sum(r.retraction_checked and r.retracted for r in results),
            "skipped": len(skipped),
        },
        "results": [
            {
                "index": index,
                "citation_key": r.citation_key,
                "input_text": r.input_text,
                "status": r.status,
                "note": r.note,
                "doi": r.doi,
                "title": r.title,
                "method": r.method,
                "retracted": r.retracted if r.retraction_checked else None,
                "retraction_details": r.retraction_details,
                "field_diffs": _field_diffs(r) or {},
                "sources_checked": r.sources_checked or [],
                "verification_status": r.verification_status,
                "source_errors": r.source_errors or {},
                "unchecked_sources": r.unchecked_sources or [],
                "candidates": r.candidates or [],
            }
            for index, r in enumerate(results, 1)
        ],
        "skipped_entries": [
            {"citation_key": e.key, "entry_type": e.entry_type, "reason": e.reason}
            for e in skipped
        ],
    }

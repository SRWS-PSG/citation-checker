import argparse
import json
import os
import pathlib
import re
import sys

from . import __version__


def write_stdout(text: str) -> None:
    """Write to stdout, tolerating consoles that cannot encode every character.

    Reports embed emoji (🚩 / ❌) and references carry arbitrary Unicode, both of
    which raise UnicodeEncodeError on legacy codepages such as Windows cp932.
    Fall back to the console's own encoding with replacement characters so that
    Japanese text still renders and only the unencodable glyphs degrade to '?'.
    """
    try:
        sys.stdout.write(text)
        return
    except UnicodeEncodeError:
        pass

    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        # Stream without a byte layer (e.g. captured stdout): degrade in-place.
        sys.stdout.write(text.encode("ascii", errors="replace").decode("ascii"))
        return

    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    buffer.write(text.encode(encoding, errors="replace"))
    buffer.flush()


def run(
    text: str,
    out_path: pathlib.Path | None,
    show_all: bool = False,
    debug: bool = False,
    force_pdf: bool | None = None,
    show_clean: bool = False,
    json_output: bool = False,
    strict: bool = False,
    keys: list[str] | None = None,
) -> int:
    from .parser import detect_bibtex, split_references

    entries = None
    skipped = []
    if force_pdf is not True and (
        detect_bibtex(text) or re.search(r"^\s*@[\w-]+\s*[{(]", text, re.M)
    ):
        from .bibtex_parser import load_bibtex_entries

        entries, skipped = load_bibtex_entries(text)
        for item in skipped:
            print(f"Skipped {item.key} (@{item.entry_type}): {item.reason}", file=sys.stderr)
        if keys:
            requested = set(keys)
            dropped = {item.key for item in skipped}
            missing = requested - dropped - {entry.key for entry in entries}
            for key in sorted(missing):
                print(f"Missing BibTeX key: {key}", file=sys.stderr)
            if missing or requested & dropped:
                return 2
            entries = [entry for entry in entries if entry.key in requested]
            skipped = []
        refs = [entry.text for entry in entries]
    elif keys:
        print(f"--key requires BibTeX input: {', '.join(keys)}", file=sys.stderr)
        return 2
    else:
        refs = split_references(text, force_pdf=force_pdf)

    skipped_error = strict and any(
        item.entry_type not in {"online", "electronic", "www"} for item in skipped
    )
    # --show-clean: 再構成した文献リストを stdout に出して終了（API照合なし）。
    if show_clean:
        body = "".join(f"{i}. {ref}\n" for i, ref in enumerate(refs, 1))
        write_stdout(body)
        return int(skipped_error)

    from .crossref import CrossrefClient
    from .report import make_json_report, make_markdown_bad_only, make_markdown_full

    client = CrossrefClient(debug=debug, email=os.getenv("CONTACT_EMAIL"))
    if entries is not None:
        results = [client.check_entry(entry) for entry in entries]
    else:
        results = [client.check_one(line) for line in refs]
    if json_output:
        encoding = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "")
        escape = out_path is None and encoding != "utf8"
        report = json.dumps(make_json_report(results, skipped), ensure_ascii=escape) + "\n"
    else:
        report = make_markdown_full(results) if show_all else make_markdown_bad_only(results)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report, encoding="utf-8")
    else:
        write_stdout(report)
    unresolved = any(result.status not in {"found", "website"} for result in results)
    return int(skipped_error or (strict and unresolved))


def main() -> None:
    p = argparse.ArgumentParser(
        prog="citeguard",
        description="Audit references via Crossref, PubMed, and arXiv. Detect missing or retracted citations.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    input_group = p.add_mutually_exclusive_group()
    input_group.add_argument("--text", help="Inline pasted references text.", default=None)
    input_group.add_argument(
        "--input-file", type=pathlib.Path,
        help="Path to a file containing references (one per line).", default=None,
    )

    p.add_argument("--out", help="Path to report. If omitted, print to stdout.", default=None)
    p.add_argument("--all", action="store_true", help="Include all references (not just problems).")
    p.add_argument("--debug", action="store_true", help="Show Crossref candidates for unmatched refs.")
    p.add_argument(
        "--pdf", dest="force_pdf", action="store_true", default=None,
        help="Force line-numbered PDF cleaning (footers, marginal line numbers).",
    )
    p.add_argument(
        "--no-pdf", dest="force_pdf", action="store_false",
        help="Disable automatic PDF cleaning detection.",
    )
    p.add_argument(
        "--show-clean", action="store_true",
        help="Print the reconstructed reference list to stdout and exit (no API calls).",
    )
    p.add_argument(
        "--email",
        help="Contact email for API etiquette (Crossref/PubMed). "
             "Alternatively set CONTACT_EMAIL env var or .env file.",
        default=None,
    )
    p.add_argument("--json", action="store_true", help="Write all results as JSON.")
    p.add_argument("--strict", action="store_true", help="Exit 1 on unresolved or skipped items.")
    p.add_argument("--key", nargs="+", action="extend", help="Select BibTeX citation keys.")
    args = p.parse_args()
    if args.key and args.force_pdf:
        p.error("--key cannot be combined with --pdf")
    if args.json and args.show_clean:
        p.error("--json cannot be combined with --show-clean")

    if args.email:
        os.environ["CONTACT_EMAIL"] = args.email

    if args.text is not None:
        text = args.text
    elif args.input_file is not None:
        text = args.input_file.read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty():
            p.print_usage(sys.stderr)
            print("error: provide --text, --input-file, or pipe text via stdin", file=sys.stderr)
            sys.exit(2)
        text = sys.stdin.read()

    out = pathlib.Path(args.out) if args.out else None
    sys.exit(run(
        text, out,
        show_all=args.all,
        debug=args.debug,
        force_pdf=args.force_pdf,
        show_clean=args.show_clean,
        json_output=args.json,
        strict=args.strict,
        keys=args.key,
    ))


if __name__ == "__main__":
    main()

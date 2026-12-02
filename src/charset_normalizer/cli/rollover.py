from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from charset_normalizer.rollover import RolloverConfigError, RolloverResult, rollover


def _parse_protected_spec(spec: str) -> Any:
    if spec == "comments":
        return "comments"
    if spec.startswith("literal:"):
        return spec[len("literal:") :]
    if spec.startswith("span:"):
        parts = spec[len("span:") :].split(":")
        if len(parts) != 2:
            raise argparse.ArgumentTypeError(
                "Protected span must be written as span:START:END (byte offsets)."
            )
        try:
            return (int(parts[0]), int(parts[1]))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"Invalid protected span {spec!r}."
            ) from exc
    if spec.startswith("bytes-hex:"):
        try:
            return bytes.fromhex(spec[len("bytes-hex:") :])
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Invalid hex bytes in {spec!r}.") from exc
    raise argparse.ArgumentTypeError(
        "Unknown --protect spec {!r}; use 'comments', 'literal:TEXT', "
        "'span:START:END' or 'bytes-hex:HEX'.".format(spec)
    )


class _FileType:
    """Open a path as binary (``-`` means stdin/stdout buffer)."""

    def __init__(self, mode: str = "rb") -> None:
        self._mode = mode

    def __call__(self, string: str) -> Any:
        if string == "-":
            return sys.stdin.buffer if "r" in self._mode else sys.stdout.buffer
        try:
            return open(string, self._mode)
        except OSError as exc:
            raise argparse.ArgumentTypeError(f"can't open '{string}': {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="charset-normalizer-rollover",
        description=(
            "Optional HTML encoding rollover. Try the allowed target encodings in "
            "order, relabel only the permitted meta declaration(s), keep protected "
            "byte regions verbatim, and publish the first volume that both reading "
            "stations (Charset Normalizer lookup and head-only meta reader) decode "
            "back to the original body."
        ),
    )
    parser.add_argument(
        "files",
        type=_FileType("rb"),
        nargs="+",
        help="HTML file(s) to roll over; '-' reads raw bytes from stdin.",
    )
    parser.add_argument(
        "--source-encoding",
        "-s",
        required=True,
        help="Authoritative original encoding from the delivery note (never guessed).",
    )
    parser.add_argument(
        "--targets",
        "-t",
        required=True,
        help="Comma-separated allowed target encodings in attempt order, "
        "e.g. 'utf-8,iso-8859-1,windows-1252'.",
    )
    parser.add_argument(
        "--modifiable",
        choices=["first-head-meta", "all-head-meta", "none"],
        default="first-head-meta",
        help="Which meta charset declaration may be relabelled (default: first-head-meta).",
    )
    parser.add_argument(
        "--protect",
        action="append",
        default=[],
        metavar="SPEC",
        help=(
            "Region that must be preserved byte-for-byte; repeatable. SPEC is "
            "'comments' (every HTML comment), 'literal:TEXT', 'span:START:END' "
            "or 'bytes-hex:HEX'."
        ),
    )
    parser.add_argument(
        "--protect-comments",
        action="store_true",
        default=False,
        help="Shortcut for --protect comments (freeze every HTML comment span).",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Exact output path (only allowed with a single input file).",
    )
    parser.add_argument(
        "--output-dir",
        "-d",
        help="Directory for published volumes; names become '<stem>.<target><ext>'.",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        default=False,
        help="Write the winning volume bytes to stdout instead of a file.",
    )
    parser.add_argument(
        "--report",
        metavar="PATH",
        help="Write the full structured attempt/incompatibility report as JSON to PATH.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print the structured report as one JSON document to stdout.",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        default=False,
        help="Suppress the human-readable per-file summary on stderr.",
    )
    return parser


def _derived_destination(
    source_name: str, result: RolloverResult, output_dir: str | None
) -> Path:
    source_path = Path(source_name)
    label = result.declaration_label or result.selected_target or "unknown"
    safe_label = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in label)
    filename = f"{source_path.stem}.{safe_label}{source_path.suffix}"
    if output_dir:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / filename
    return source_path.with_name(filename)


def cli_rollover(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.output is not None and len(args.files) != 1:
        parser.error("--output can only be used with exactly one input file.")
    if args.stdout and args.output is not None:
        parser.error("--stdout and --output are mutually exclusive.")
    if args.stdout and args.json:
        parser.error("--stdout and --json are mutually exclusive (one owns stdout).")

    targets = [item.strip() for item in args.targets.split(",") if item.strip()]
    if not targets:
        parser.error("--targets must list at least one encoding.")

    protected = [_parse_protected_spec(value) for value in args.protect]
    if args.protect_comments:
        protected.append("comments")

    reports: list[RolloverResult] = []
    exit_code = 0

    for input_fp in args.files:
        input_name = getattr(input_fp, "name", "-")
        try:
            raw = input_fp.read()
        except OSError as exc:
            print(f"error: cannot read '{input_name}': {exc}", file=sys.stderr)
            exit_code = 2
            continue
        finally:
            try:
                input_fp.close()
            except Exception:  # pragma: no cover - defensive close
                pass

        if (
            input_name == "-"
            and not args.stdout
            and args.output is None
            and args.output_dir is None
        ):
            print(
                "error: stdin input requires --output PATH, --output-dir DIR or --stdout.",
                file=sys.stderr,
            )
            exit_code = 2
            continue

        try:
            result = rollover(
                raw,
                source_encoding=args.source_encoding,
                target_encodings=targets,
                modifiable_declarations=args.modifiable,
                protected_regions=protected or None,
            )
        except RolloverConfigError as exc:
            print(f"error: configuration problem: {exc}", file=sys.stderr)
            return 2

        reports.append(result)

        if not result.ok:
            exit_code = 3
            if not args.quiet:
                print(f"[FAIL] {input_name}: no acceptable volume", file=sys.stderr)
                print(result.message, file=sys.stderr)
            continue

        destination: str | None = None
        if args.stdout:
            assert result.data is not None
            sys.stdout.buffer.write(result.data)
            sys.stdout.buffer.flush()
            destination = "<stdout>"
        elif args.output is not None:
            destination = result.write(args.output)
        else:
            destination_path = _derived_destination(input_name, result, args.output_dir)
            destination = result.write(destination_path)

        if not args.quiet and not args.json:
            selected_number = (
                result.selected_index + 1
                if result.selected_index is not None
                else len(result.attempts)
            )
            print(
                f"[OK]   {input_name}: published target={result.selected_target!r} "
                f"canonical={result.selected_canonical} label={result.declaration_label!r} "
                f"attempts={selected_number}/{len(result.attempts)} -> {destination}",
                file=sys.stderr,
            )

    if args.report:
        report_payload: Any = (
            reports[0].to_report()
            if len(reports) == 1
            else [item.to_report() for item in reports]
        )
        Path(args.report).write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if args.json:
        payload: Any = (
            reports[0].to_report()
            if len(reports) == 1
            else [item.to_report() for item in reports]
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    return exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(cli_rollover())

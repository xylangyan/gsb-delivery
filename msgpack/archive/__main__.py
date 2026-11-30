"""Command-line interface for the archive."""

from __future__ import annotations

import argparse
import json
import sys

from .archive import Archive
from .errors import ArchiveError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m msgpack.archive")
    parser.add_argument("--root", required=True, help="archive directory")
    parser.add_argument(
        "--stations",
        required=True,
        help="comma-separated station names in conflict-resolution order",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="ingest one complete batch file")
    ingest.add_argument("--station", required=True)
    ingest.add_argument("--confirm", type=int, default=None)
    ingest.add_argument("file", help="file containing one or more reports; '-' for stdin")

    feed = sub.add_parser("feed", help="append bytes to a spooled batch")
    feed.add_argument("--station", required=True)
    feed.add_argument("--confirm", type=int, default=None)
    feed.add_argument("file", nargs="?", default="-")
    feed.add_argument("--resume", action="store_true")

    sub.add_parser("commit", help="finish a spooled batch")
    sub.add_parser("abort", help="discard a spooled batch")

    confirm = sub.add_parser("confirm", help="advance a station watermark")
    confirm.add_argument("--station", required=True)
    confirm.add_argument("time", type=int)

    seal = sub.add_parser("seal", help="seal all members up to a time")
    seal.add_argument("time_value", type=int, metavar="time")

    show = sub.add_parser("show", help="print archive state as JSON")
    show.add_argument("--volume", type=int, default=None)
    show.add_argument("--station", default=None)
    show.add_argument("--id", default=None)

    sub.add_parser("verify", help="verify sealed volumes")
    return parser


def _read_bytes(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    with open(path, "rb") as fp:
        return fp.read()


def _chunks(path: str, size: int = 1024 * 1024):
    fp = sys.stdin.buffer if path == "-" else open(path, "rb")
    try:
        while True:
            chunk = fp.read(size)
            if not chunk:
                break
            yield chunk
    finally:
        if fp is not sys.stdin.buffer:
            fp.close()


def _id_from_arg(text: str):
    try:
        return int(text)
    except ValueError:
        return text


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    stations = tuple(item.strip() for item in args.stations.split(",") if item.strip())
    try:
        with Archive(args.root, stations=stations) as archive:
            if args.command == "ingest":
                result = archive.ingest_chunks(
                    args.station, _chunks(args.file), confirm_to=args.confirm
                )
                print(json.dumps(_result(result), indent=2))
            elif args.command == "feed":
                if args.resume:
                    archive.resume_batch()
                else:
                    archive.begin_batch(args.station, args.confirm)
                written = 0
                for chunk in _chunks(args.file):
                    written += archive.feed(chunk)
                print(json.dumps({"spooled_bytes": written, "total": archive.resume_batch().bytes_written}))
            elif args.command == "commit":
                print(json.dumps(_result(archive.commit_batch()), indent=2))
            elif args.command == "abort":
                archive.abort_batch()
                print("{}")
            elif args.command == "confirm":
                archive.confirm(args.station, args.time)
                print(json.dumps({"station": args.station, "confirm_to": archive.confirmation(args.station)}))
            elif args.command == "seal":
                volume = archive.seal_until(args.time_value)
                print(json.dumps(archive.opening(volume.volume_id), indent=2))
            elif args.command == "show":
                if args.volume is not None:
                    payload = archive.opening(args.volume)
                elif args.station is not None and args.id is not None:
                    entry = archive.get(args.station, _id_from_arg(args.id))
                    payload = entry.as_dict() if entry is not None else None
                else:
                    payload = {
                        "stations": {
                            name: {
                                "confirm_to": archive.confirmation(name),
                                "stream_length": archive.station_stream_length(name),
                            }
                            for name in archive.stations
                        },
                        "last_sealed_time": archive.last_sealed_time,
                        "volumes": [volume.as_dict() for volume in archive.volumes()],
                    }
                print(json.dumps(payload, indent=2, default=str))
            elif args.command == "verify":
                archive.verify()
                print(json.dumps({"ok": True}))
    except ArchiveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _result(result) -> dict:
    return {
        "station": result.station,
        "confirm_to": result.confirm_to,
        "accepted": result.accepted_count,
        "duplicates": result.duplicate_count,
        "bytes": result.batch_length,
        "reports": result.report_count,
        "batch_id": result.batch_id,
        "sha256": result.batch_sha256,
    }


if __name__ == "__main__":
    raise SystemExit(main())

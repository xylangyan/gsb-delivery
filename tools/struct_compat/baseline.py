"""Streaming release baselines (newline-delimited JSON).

A baseline has one record per declaration site, written and read one line at a
time.  Records contain the site verdict, its witness, and every native read-back
that was measured.  Verification re-probes the live types first, then compares
each fresh read-back with the stored one, so a release that flips a trailing
default produces an explicit terminal diff instead of reusing an old verdict.

The live run never holds more than one site's record in memory.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from .model import Candidate, Failure, Readback, SiteResult

FORMAT = 1


def _read_to_json(read: Readback) -> dict[str, Any]:
    return {
        "member": read.member,
        "version": read.version,
        "protocol": read.protocol,
        "candidate": read.candidate,
        "role": read.role,
        "ok": read.ok,
        "cls": read.cls,
        "display": read.display,
        "value": read.value,
        "error": read.error,
        "bytes_len": read.bytes_len,
    }


def _candidate_to_json(candidate: Candidate | None) -> dict[str, Any] | None:
    if candidate is None:
        return None
    return {
        "source": candidate.source,
        "member": candidate.member,
        "value": candidate.value,
        "source_version": candidate.source_version,
    }


def record(site: SiteResult) -> dict[str, Any]:
    """The on-disk record for one fully evaluated site."""
    return {
        "format": FORMAT,
        "site": site.site,
        "compatible": site.compatible,
        "witness": _candidate_to_json(site.witness),
        "member_witnesses": {
            k: _candidate_to_json(v) for k, v in site.member_witnesses.items()
        },
        "reads": [_read_to_json(r) for r in site.reads],
    }


def _read_from_json(obj: dict[str, Any]) -> Readback:
    return Readback(
        site=obj.get("site", ""),
        member=obj["member"],
        version=obj["version"],
        protocol=obj["protocol"],
        candidate=obj["candidate"],
        role=obj["role"],
        ok=obj["ok"],
        cls=obj.get("cls", ""),
        display=obj.get("display", ""),
        value=obj.get("value"),
        error=obj.get("error"),
        bytes_len=obj.get("bytes_len"),
    )


def _describe(key: tuple[str, str, str, str, str]) -> str:
    return f"{key[0]}/{key[1]} {key[2]} {key[3]} ({key[4]})"


def compare_record(
    stored: dict[str, Any], fresh: SiteResult, *, strict_verdict: bool = True
) -> list[Failure]:
    """Differences between a stored baseline record and a fresh live result.

    The fresh site has just been re-probed, so its read-backs are measurements,
    not assumptions.  Every stored entry must still be present and equal; a
    disappearing entry is reported too, because it means the candidate matrix
    or schema changed.
    """
    if stored.get("format") != FORMAT:
        return [
            Failure("baseline", f"unsupported baseline format {stored.get('format')!r}")
        ]
    if stored.get("site") != fresh.site:
        raise ValueError(
            f"baseline site order mismatch: stored {stored.get('site')!r}, "
            f"live {fresh.site!r}"
        )

    stored_reads = [_read_from_json(obj) for obj in stored.get("reads", [])]
    want = {read.key: _read_payload(read) for read in stored_reads}
    got = {read.key: _read_payload(read) for read in fresh.reads}

    failures: list[Failure] = []
    for key in sorted(set(got) | set(want)):
        if key not in got:
            failures.append(
                Failure(
                    "baseline",
                    f"read-back no longer measured: {_describe(key)}",
                    site=fresh.site,
                    member=key[0],
                )
            )
        elif key not in want:
            failures.append(
                Failure(
                    "baseline",
                    f"new read-back: {_describe(key)}",
                    site=fresh.site,
                    member=key[0],
                )
            )
        elif want[key] != got[key]:
            old, new = want[key], got[key]
            failures.append(
                Failure(
                    "baseline",
                    f"changed read-back: {_describe(key)}",
                    site=fresh.site,
                    member=key[0],
                    versions=(key[1],),
                    expected=old["value"] if old["ok"] else old["error"],
                    actual=new["value"] if new["ok"] else new["error"],
                    path="$",
                )
            )
    if strict_verdict and bool(stored.get("compatible")) != fresh.compatible:
        failures.append(
            Failure(
                "baseline",
                f"verdict changed: baseline says {stored.get('compatible')!r}, "
                f"live says {fresh.compatible!r}",
                site=fresh.site,
            )
        )
    return failures


def _read_payload(read: Readback) -> dict[str, Any]:
    return {
        "ok": read.ok,
        "cls": read.cls,
        "display": read.display,
        "value": read.value,
        "error": read.error,
        "bytes_len": read.bytes_len,
    }


def iter_records(path: str | os.PathLike) -> Iterable[dict[str, Any]]:
    """Yield baseline records in file order."""
    with Path(path).open("r", encoding="utf-8") as file:
        for line_no, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path}:{line_no}: invalid baseline JSON: {exc}"
                ) from exc


def write_records(records: Iterable[dict[str, Any]], path: str | os.PathLike) -> None:
    """Atomically write records to ``path``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as file:
        for obj in records:
            file.write(json.dumps(obj, sort_keys=True, ensure_ascii=False))
            file.write("\n")
    os.replace(temp, path)


def render_diff(failures: list[Failure], *, limit: int = 20) -> str:
    lines = [f"baseline differences: {len(failures)}"]
    for failure in failures[:limit]:
        lines.append("  " + failure.summary())
    if len(failures) > limit:
        lines.append(f"  ... and {len(failures) - limit} more")
    return "\n".join(lines)

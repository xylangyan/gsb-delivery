"""Handover documents, sealed archives and the survey command line.

A run writes a self-contained handover directory:

``register.json``
    every marker, its effective base station generation, original photo id,
    ellipsoid position, the observations received and every accepted common
    attitude/profile;
``handover.json``
    one complete whole-line handover per accepted alternative;
``conflicts.json``
    exact remeasurement stations and incoming records when no single
    generation can be adopted;
``seal.json``
    hashes of every document and of the incoming materials, plus the closed
    version number.  Re-opening reads the sealed incoming materials so an old
    version can be reproduced without the current workspace state.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import pathlib
import sys
from typing import Any, Sequence

from .model import IdentityTicket, SurveyData, SurveyDataError, load_survey
from .reconcile import RegisterResult, survey_register

__all__ = [
    "document_register",
    "document_conflicts",
    "write_handover",
    "reopen_version",
    "reissue_version",
    "list_versions",
    "main",
]


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _write(path: pathlib.Path, value: Any) -> str:
    text = _json_text(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return sha256(text.encode("utf-8")).hexdigest()


def document_register(
    data: SurveyData,
    result: RegisterResult,
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """Build the repaired and auditable survey register."""

    markers: list[dict[str, Any]] = []
    for marker in data.markers:
        assessment = result.markers.get(marker.id)
        selected = result.selected.get(marker.id)
        entry: dict[str, Any] = {
            "marker_id": marker.id,
            "handover_code": marker.code,
            "signed_position": marker.signed.to_dict(),
            "photo": marker.photo,
            "signed_station_code": marker.station_code,
            "signed_generation": marker.generation,
        }
        if selected is not None:
            entry.update(
                {
                    "effective_station_code": selected.solution.station_code,
                    "effective_generation": selected.solution.generation.id,
                    "physical_station": selected.solution.generation.physical_id,
                    "origin": selected.solution.generation.origin.to_dict(),
                    "common_attitude": selected.solution.attitude.to_dict(),
                    "common_profile": selected.solution.profile.to_dict(),
                    "maximum_residual": selected.maximum_residual,
                    "observations_received": [
                        {
                            "observation": item.observation.id,
                            "station_code": item.observation.station_code,
                            "generation": item.observation.generation,
                            "reading": list(item.observation.reading),
                            "profile": item.observation.profile.to_dict(),
                            "attitude_used": (
                                None
                                if item.observation.attitude is None
                                else item.observation.attitude.to_dict()
                            ),
                            "residual_limit": item.observation.residual_limit,
                            "residual": item.residual,
                            "computed_position": item.position.to_dict(),
                            "photo": item.observation.photo,
                            "source": item.observation.source,
                        }
                        for item in selected.evaluations
                    ],
                }
            )
        else:
            entry["status"] = "unresolved"
        if assessment is not None:
            entry["accepted_alternatives"] = [
                {
                    "station_code": candidate.solution.station_code,
                    "generation": candidate.solution.generation.id,
                    "attitude": candidate.solution.attitude.to_dict(),
                    "profile": candidate.solution.profile.to_dict(),
                    "maximum_residual": candidate.maximum_residual,
                }
                for candidate in assessment.candidates
            ]
            entry["conflicts"] = [conflict.to_dict() for conflict in assessment.conflicts]
        markers.append(entry)

    stations: list[dict[str, Any]] = []
    for station in data.stations:
        for generation in station.generations:
            report = result.station_reports.get(station.code + "\0" + generation.id)
            if report is None:
                continue
            stations.append(
                {
                    "station_code": station.code,
                    "physical_station": generation.physical_id,
                    "generation": generation.id,
                    "valid_from": None if generation.valid_from is None else generation.valid_from.isoformat(),
                    "valid_to": None if generation.valid_to is None else generation.valid_to.isoformat(),
                    "origin": generation.origin.to_dict(),
                    "approved_profiles": [profile.to_dict() for profile in generation.axis_profiles],
                    "approved_attitudes": [attitude.to_dict() for attitude in generation.attitudes],
                    "accepted": [
                        {
                            "profile": solution.profile.to_dict(),
                            "attitude": solution.attitude.to_dict(),
                            "maximum_residual": solution.maximum_residual,
                            "observation_ids": [item.observation.id for item in solution.evaluations],
                        }
                        for solution in report.solutions
                    ],
                    "conflict": None if report.conflict is None else report.conflict.to_dict(),
                    "notes": list(report.notes),
                }
            )

    return {
        "status": result.status,
        "unique": result.unique,
        "ellipsoid": data.ellipsoid,
        "incoming": incoming,
        "markers": markers,
        "stations": stations,
        "all_alternatives": [handover.to_dict() for handover in result.handovers],
        "summary": {
            "marker_count": len(data.markers),
            "confirmed": len(result.selected),
            "handovers": len(result.handovers),
            "conflicts": len(result.conflicts),
        },
    }


def document_conflicts(result: RegisterResult) -> dict[str, Any]:
    """Build the exact conflict and remeasurement report."""

    return {
        "status": "conflict" if result.conflicts else "clear",
        "headline": result.status,
        "conflicts": [conflict.to_dict() for conflict in result.conflicts],
        "warning": list(result.warnings),
        "note": list(result.notes),
        "station_remeasurements": [
            {"station_code": code, "generation": generation, "sources": sources}
            for code, generation, sources in sorted(
                {
                    (
                        conflict.station_code,
                        conflict.generation,
                        tuple(sorted(conflict.sources)),
                    )
                    for conflict in result.conflicts
                    if conflict.kind in {
                        "no_common_attitude",
                        "missing_attitude",
                        "unapproved_axis_mix",
                        "marker_residual",
                        "control_point_deviation",
                        "scope_drift",
                    }
                }
            )
        ],
    }


def _incoming_digest(path: pathlib.Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return {
        "path": str(path),
        "bytes": len(raw),
        "sha256": sha256(raw).hexdigest(),
    }


def write_handover(
    data: SurveyData,
    result: RegisterResult,
    output_dir: str | pathlib.Path,
    *,
    incoming_path: str | pathlib.Path | None = None,
    incoming_data: SurveyData | None = None,
    version: int | None = None,
    material_note: str = "",
) -> dict[str, Any]:
    """Write register, handover, conflict and seal documents."""

    output = pathlib.Path(output_dir)

    previous = list_versions(output)
    resolved_version = (
        max((int(v["version"]) for v in previous), default=0) + 1
        if version is None
        else int(version)
    )
    if any(int(v["version"]) == resolved_version for v in previous):
        raise SurveyDataError(
            f"version {resolved_version} is already sealed in {output}; "
            "write the supplement under a new version"
        )

    archived_material: dict[str, Any] = {}
    if incoming_data is not None:
        payload = _json_text(incoming_data.to_dict())
        material_dir = output / "materials"
        material_dir.mkdir(parents=True, exist_ok=True)
        material_path = material_dir / f"v{resolved_version}-packet.json"
        material_path.write_text(payload, encoding="utf-8")
        digest = sha256(payload.encode("utf-8")).hexdigest()
        source_path = str(incoming_path) if incoming_path else ""
        archived_material = {
            "path": str(material_path),
            "sha256": digest,
            "source_path": source_path,
        }
        incoming = {
            "path": source_path,
            "bytes": len(payload.encode("utf-8")),
            "sha256": digest,
            "archived": archived_material,
        }
    elif incoming_path:
        source = pathlib.Path(incoming_path)
        incoming = _incoming_digest(source)
        material_dir = output / "materials"
        material_dir.mkdir(parents=True, exist_ok=True)
        material_path = material_dir / f"v{resolved_version}-packet.json"
        material_path.write_bytes(source.read_bytes())
        actual = sha256(material_path.read_bytes()).hexdigest()
        if actual != incoming["sha256"]:
            raise SurveyDataError(
                f"archived incoming materials for version {resolved_version} do not match the source"
            )
        archived_material = {
            "path": str(material_path),
            "sha256": actual,
            "source_path": incoming["path"],
        }
        incoming = {**incoming, "archived": archived_material}
    else:
        incoming = {}

    register = document_register(data, result, incoming)
    version_dir = output / f"v{resolved_version}"
    files: dict[str, str] = {}
    register_key = f"v{resolved_version}/register.json"
    files[register_key] = _write(version_dir / "register.json", register)
    conflicts_key = f"v{resolved_version}/conflicts.json"
    files[conflicts_key] = _write(version_dir / "conflicts.json", document_conflicts(result))
    handovers: list[str] = []
    for index, handover in enumerate(result.handovers, start=1):
        name = f"handover-{index}.json"
        handovers.append(name)
        key = f"v{resolved_version}/{name}"
        files[key] = _write(version_dir / name, handover.to_dict())

    seal_path = output / "seal.json"
    if seal_path.exists():
        archive = output / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        current = json.loads(seal_path.read_text(encoding="utf-8"))
        current_version = int(current.get("version", 0))
        target = archive / f"seal-{current_version:04d}.json"
        target.write_text(_json_text(current), encoding="utf-8")
    seal = {
        "version": resolved_version,
        "created": datetime.now(timezone.utc).isoformat(),
        "incoming": incoming,
        "documents": files,
        "status": result.status,
        "material_note": material_note,
        "ticket_ids": [ticket.id for ticket in result.tickets_applied],
    }
    files["seal.json"] = _write(seal_path, seal)
    return {
        "version": resolved_version,
        "files": files,
        "status": result.status,
        "handovers": handovers,
        "archived_material": archived_material,
    }


def list_versions(output_dir: str | pathlib.Path) -> list[dict[str, Any]]:
    """Return every sealed version found in a handover directory."""

    output = pathlib.Path(output_dir)
    seal_path = output / "seal.json"
    if not seal_path.exists():
        return []
    try:
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    versions = [seal] if isinstance(seal, dict) and "version" in seal else []
    if versions:
        versions[0] = {**versions[0], "_source": "current"}
    archive = output / "archive"
    if archive.is_dir():
        for path in sorted(archive.glob("seal-*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(item, dict) and "version" in item:
                versions.append({**item, "_source": "archive"})
    versions.sort(key=lambda item: int(item.get("version", -1)))
    return versions


def reopen_version(
    output_dir: str | pathlib.Path,
    version: int,
    *,
    material_override: str | pathlib.Path | None = None,
    apply_tickets: Sequence[IdentityTicket] = (),
) -> tuple[SurveyData, RegisterResult]:
    """Re-open a sealed version from its archived field materials.

    The archived incoming materials are the authoritative source; the current
    workspace packet is not consulted.  The version's document hashes are
    verified before the run, so re-opening cannot silently drift.
    """

    output = pathlib.Path(output_dir)
    seals = list_versions(output)
    matching = [item for item in seals if int(item.get("version", -1)) == int(version)]
    if not matching:
        raise SurveyDataError(f"no sealed version {version} in {output}")
    seal = matching[0]

    documents = seal.get("documents", {})
    if not isinstance(documents, dict):
        raise SurveyDataError(f"sealed version {version} has no document list")
    for name, digest in documents.items():
        path = output / name
        if not path.exists():
            raise SurveyDataError(f"sealed version {version}: missing document {name}")
        actual = sha256(path.read_bytes()).hexdigest()
        if actual != digest:
            raise SurveyDataError(
                f"sealed version {version}: document {name} changed since sealing"
            )

    incoming = seal.get("incoming", {})
    archived = incoming.get("archived") if isinstance(incoming, dict) else None
    if material_override is not None:
        source = pathlib.Path(material_override)
    elif isinstance(archived, dict) and archived.get("path"):
        source = pathlib.Path(archived["path"])
    elif isinstance(incoming, dict) and incoming.get("path"):
        source = pathlib.Path(incoming["path"])
    else:
        raise SurveyDataError(f"sealed version {version} does not record incoming materials")
    if not source.exists():
        raise SurveyDataError(f"sealed version {version}: incoming materials not found at {source}")
    expected = None
    if isinstance(archived, dict) and source == pathlib.Path(archived.get("path", "")):
        expected = archived.get("sha256")
    elif isinstance(incoming, dict):
        expected = incoming.get("sha256")
    if expected:
        actual = sha256(source.read_bytes()).hexdigest()
        if actual != expected:
            raise SurveyDataError(
                f"sealed version {version}: incoming materials at {source} do not match the seal"
            )

    data = load_survey(source)
    result = survey_register(data, tickets=apply_tickets)
    return data, result


def _load_tickets(path: str | pathlib.Path | None) -> list[IdentityTicket]:
    if not path:
        return []
    payload = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("tickets", [payload])
    return [IdentityTicket.from_value(item, f"tickets[{index}]") for index, item in enumerate(payload)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pymap3d-survey", description="field survey handover")
    parser.add_argument("packet", nargs="?", help="incoming survey packet (JSON)")
    parser.add_argument("--output", "-o", default="handover", help="handover directory")
    parser.add_argument("--tickets", help="supplemented identity tickets (JSON)")
    parser.add_argument("--version", type=int, default=None, help="sealed version to write")
    parser.add_argument("--note", default="", help="material note recorded in the seal")
    parser.add_argument("--reopen", type=int, default=None, help="re-open a sealed version")
    parser.add_argument("--supplement", type=int, default=None, help="re-issue a sealed version with tickets")
    parser.add_argument("--versions", action="store_true", help="list sealed versions")
    parser.add_argument("--json", action="store_true", help="print machine readable result")
    args = parser.parse_args(argv)

    output = pathlib.Path(args.output)

    try:
        if (
            not args.packet
            and args.reopen is None
            and args.supplement is None
            and not args.versions
        ):
            parser.error(
                "an incoming survey packet is required unless --reopen, --supplement "
                "or --versions is used"
            )
        if args.versions:
            print(_json_text(list_versions(output)))
            return 0
        if args.reopen is not None:
            data, result = reopen_version(output, args.reopen)
            if args.json:
                print(_json_text(result.to_dict()))
            else:
                print(f"reopened version {args.reopen}: {result.status}")
            return 0
        if args.supplement is not None:
            tickets = _load_tickets(args.tickets)
            if not tickets:
                parser.error("--supplement requires --tickets")
            written = reissue_version(output, args.supplement, tickets, note=args.note)
            if args.json:
                print(_json_text(written))
            else:
                print(
                    f"sealed version {written['version']} from version {args.supplement}; "
                    f"rechecked {len(written['scope']['affected_station_generations'])} station "
                    f"generation(s) and {len(written['scope']['affected_lines'])} line(s)"
                )
            return 0 if not written["scope"]["drift"] else 1

        data = load_survey(args.packet)
        tickets = _load_tickets(args.tickets)
        result = survey_register(data, tickets=tickets)
        written = write_handover(
            data,
            result,
            output,
            incoming_path=args.packet,
            version=args.version,
            material_note=args.note,
        )
    except (SurveyDataError, OSError, json.JSONDecodeError) as exc:
        print(f"pymap3d-survey: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(_json_text({"result": result.to_dict(), "written": written}))
    else:
        print(f"{result.status}: {len(result.handovers)} handover result(s), {len(result.conflicts)} conflict(s)")
        print(f"sealed version {written['version']} in {output}")
    return 0 if result.status in {"confirmed", "ambiguous"} else 1



def _scope_fingerprint(result: RegisterResult) -> dict[str, Any]:
    """Stable content used to decide what a supplement actually changed."""

    station_entries = {}
    for key, report in result.station_reports.items():
        station_entries[key] = [
            (
                solution.profile.mapping_key(),
                solution.profile.kind,
                solution.attitude.key(),
                solution.generation.physical_id,
                solution.generation.origin.to_dict(),
                None if solution.generation.valid_from is None else solution.generation.valid_from.isoformat(),
                None if solution.generation.valid_to is None else solution.generation.valid_to.isoformat(),
            )
            for solution in report.solutions
        ]
    marker_entries = {}
    for marker_id, assessment in result.markers.items():
        marker_entries[marker_id] = sorted(
            (
                candidate.solution.station_code,
                candidate.solution.generation.id,
                candidate.solution.generation.physical_id,
                candidate.solution.profile.mapping_key(),
                candidate.solution.attitude.key(),
                candidate.marker.code,
                candidate.marker.photo,
                candidate.marker.station_code,
                candidate.marker.generation,
            )
            for candidate in assessment.candidates
        )
    line_entries = {}
    for handover in result.handovers:
        for line in handover.lines:
            line_entries[line.line_id] = tuple(
                sorted(
                    (
                        point.get("marker"),
                        point.get("code"),
                        point.get("station_code"),
                        point.get("generation"),
                        tuple(point.get("profile", {}).get("axes", ())),
                        tuple(
                            point.get("attitude", {}).get(key)
                            for key in ("yaw", "pitch", "roll")
                        ),
                    )
                    for point in line.points
                )
            ) + (
                tuple(
                    (
                        point.get("control_point"),
                        point.get("station_code"),
                        point.get("generation"),
                        point.get("status"),
                        point.get("deviation"),
                    )
                    for point in line.control_points
                ),
            )
    return {
        "stations": station_entries,
        "markers": marker_entries,
        "lines": line_entries,
        "status": result.status,
    }


def reissue_version(
    output_dir: str | pathlib.Path,
    base_version: int,
    tickets: Sequence[IdentityTicket],
    *,
    note: str = "",
) -> dict[str, Any]:
    """Supplement a sealed version and report the exact re-checked scope.

    The archived materials of ``base_version`` are the source.  The previous
    result is recomputed from them, then only the affected station generations,
    markers and lines are allowed to change.  Any drift outside that scope is
    returned as a ``scope_drift`` conflict in the new version's conflicts
    document rather than being written silently.
    """

    output = pathlib.Path(output_dir)
    sealed_data, previous = reopen_version(output, base_version)
    from .reconcile import apply_identity_tickets

    data, _, _, ticket_conflicts = apply_identity_tickets(sealed_data, tickets)
    updated = survey_register(data)
    if ticket_conflicts:
        updated = RegisterResult(
            status="conflict",
            markers=updated.markers,
            selected=updated.selected,
            handovers=[],
            conflicts=list(updated.conflicts) + list(ticket_conflicts),
            warnings=updated.warnings,
            station_reports=updated.station_reports,
            notes=updated.notes,
            tickets_applied=updated.tickets_applied,
        )
    before = _scope_fingerprint(previous)
    after = _scope_fingerprint(updated)

    affected_stations = sorted(
        key
        for key in set(before["stations"]) | set(after["stations"])
        if before["stations"].get(key) != after["stations"].get(key)
    )
    affected_markers = sorted(
        marker_id
        for marker_id in set(before["markers"]) | set(after["markers"])
        if before["markers"].get(marker_id) != after["markers"].get(marker_id)
    )
    affected_lines = sorted(
        line_id
        for line_id in set(before["lines"]) | set(after["lines"])
        if before["lines"].get(line_id) != after["lines"].get(line_id)
    )

    declared_stations = set()
    declared_markers = set()
    declared_lines = set()
    for ticket in tickets:
        if ticket.station_code:
            declared_stations.add(
                f"{ticket.station_code}\0{ticket.generation}" if ticket.generation else ticket.station_code
            )
        if ticket.marker_id:
            declared_markers.add(ticket.marker_id)
            marker = next((item for item in sealed_data.markers if item.id == ticket.marker_id), None)
            if marker is not None:
                declared_stations.add(
                    f"{marker.station_code}\0{marker.generation}"
                    if marker.generation
                    else marker.station_code
                )
                declared_lines.update(
                    line.id for line in data.lines if marker.id in line.markers
                )
        if ticket.line_id:
            declared_lines.add(ticket.line_id)

    declared_station_codes = {
        item.split("\0", 1)[0] for item in declared_stations
    }
    station_drift = [
        key
        for key in affected_stations
        if key not in declared_stations
        and key.split("\0", 1)[0] not in declared_station_codes
    ]
    line_drift = [line_id for line_id in affected_lines if line_id not in declared_lines]

    if station_drift or line_drift:
        drift = "unaffected station generation or line changed: " + ", ".join(
            station_drift + line_drift
        )
        updated = RegisterResult(
            status="conflict",
            markers=updated.markers,
            selected=updated.selected,
            handovers=[],
            conflicts=list(updated.conflicts)
            + [
                Conflict(
                    kind="scope_drift",
                    station_code="",
                    generation="",
                    marker_id="",
                    observation_ids=[],
                    sources=[],
                    detail=drift,
                )
            ],
            warnings=updated.warnings,
            station_reports=updated.station_reports,
            notes=updated.notes,
            tickets_applied=updated.tickets_applied,
        )

    material_path = None
    seal = next(
        item
        for item in list_versions(output)
        if int(item.get("version", -1)) == int(base_version)
    )
    archived = seal.get("incoming", {}).get("archived", {})
    if isinstance(archived, dict) and archived.get("path"):
        material_path = pathlib.Path(archived["path"])

    written = write_handover(
        data,
        updated,
        output,
        incoming_path=material_path,
        incoming_data=data,
        material_note=note or f"supplement to version {base_version}",
    )
    scope = {
        "base_version": base_version,
        "new_version": written["version"],
        "tickets": [ticket.to_dict() for ticket in tickets],
        "affected_station_generations": affected_stations,
        "affected_markers": affected_markers,
        "affected_lines": affected_lines,
        "declared_station_generations": sorted(declared_stations),
        "declared_markers": sorted(declared_markers),
        "declared_lines": sorted(declared_lines),
        "drift": station_drift + line_drift,
    }
    scope_path = output / f"v{written['version']}" / "scope.json"
    scope_digest = _write(scope_path, scope)

    # The scope document belongs to the sealed version; amend its seal entry.
    seal_path = output / "seal.json"
    current = json.loads(seal_path.read_text(encoding="utf-8"))
    current.setdefault("documents", {})[f"v{written['version']}/scope.json"] = scope_digest
    seal_path.write_text(_json_text(current), encoding="utf-8")
    return {**written, "scope": scope}


if __name__ == "__main__":
    raise SystemExit(main())

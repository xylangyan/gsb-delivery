# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Ticket/adapter helpers for legacy verification-code reconciliation."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from spdx_tools.common.spdx_licensing import spdx_licensing
from spdx_tools.spdx.legacy_verification.exclusions import exclusion_text_from_raw_line
from spdx_tools.spdx.legacy_verification.model import (
    PackageFile,
    PackageRevision,
    SameOriginal,
)
from spdx_tools.spdx.legacy_verification.reconcile import reconcile_revisions
from spdx_tools.spdx.model import Actor, ActorType, ChecksumAlgorithm, CreationInfo, Document, Package


def _first(mapping: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _actor(value: Any) -> Optional[Actor]:
    if isinstance(value, Actor):
        return value
    if isinstance(value, str):
        parts = value.split(":", 1)
        if len(parts) == 2:
            actor_type, name = parts[0].strip().lower(), parts[1].strip()
            return Actor(
                ActorType.PERSON
                if actor_type == "person"
                else ActorType.ORGANIZATION
                if actor_type == "organization"
                else ActorType.TOOL,
                name,
            )
        return Actor(ActorType.TOOL, value)
    if isinstance(value, dict):
        actor_type = str(_first(value, "actorType", "type", "actor_type") or "Tool").lower()
        return Actor(
            ActorType.PERSON
            if actor_type == "person"
            else ActorType.ORGANIZATION
            if actor_type == "organization"
            else ActorType.TOOL,
            str(_first(value, "name", "Name") or "unknown"),
            _first(value, "email", "Email"),
        )
    return None


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if not value:
        return datetime(1970, 1, 1)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return datetime(1970, 1, 1)


def creation_info_from_dict(data: Any) -> Optional[CreationInfo]:
    if data is None or isinstance(data, CreationInfo):
        return data
    if not isinstance(data, dict):
        return None
    nested = data.get("creationInfo")
    if not isinstance(nested, dict):
        nested = data
    creators_data = _first(nested, "creators", "creator") or []
    if isinstance(creators_data, (str, dict)):
        creators_data = [creators_data]
    creators = [actor for actor in (_actor(value) for value in creators_data) if actor is not None]
    if not creators:
        creators = [Actor(ActorType.TOOL, "spdx-tools")]
    return CreationInfo(
        spdx_version=str(_first(data, "spdxVersion", "spdx_version") or "SPDX-2.3"),
        spdx_id=str(_first(data, "SPDXID", "spdx_id") or "SPDXRef-DOCUMENT"),
        name=str(_first(data, "name", "documentName", "document_name") or "Reconciled legacy verification codes"),
        document_namespace=str(
            _first(data, "documentNamespace", "document_namespace")
            or "https://spdx.org/spdxdocs/reconciled-legacy-verification"
        ),
        creators=creators,
        created=_parse_datetime(_first(nested, "created", "createdAt", "created_at")),
        data_license=str(_first(data, "dataLicense", "data_license") or "CC0-1.0"),
    )


def _file_from_dict(
    data: Any, hashes: Optional[Dict[str, str]] = None, default_id: Optional[str] = None
) -> PackageFile:
    if isinstance(data, PackageFile):
        return data
    if isinstance(data, str):
        path = data
        record: Dict[str, Any] = {}
    elif isinstance(data, dict):
        path = str(_first(data, "path", "name", "fileName", "file_name") or "")
        record = data
    else:
        raise TypeError(f"cannot interpret file evidence: {data!r}")

    content = _first(record, "content", "body", "text")
    sha1 = _first(record, "sha1", "hash", "bodyHash", "body_hash", "checksum")
    checksums = record.get("checksums")
    if sha1 is None and isinstance(checksums, list):
        for checksum in checksums:
            if isinstance(checksum, dict):
                algorithm = str(_first(checksum, "algorithm", "type") or "").upper().replace("-", "")
                if algorithm in ("SHA1", "SHA-1"):
                    sha1 = _first(checksum, "checksumValue", "value")
                    break
    if sha1 is None and data is not None and not isinstance(data, str):
        sha1 = _first(record, "sha1")
    if sha1 is None and hashes is not None:
        sha1 = hashes.get(path)
    if content is None and sha1 is None:
        raise ValueError(f"file {path!r} has neither content nor a SHA1 body hash")

    source_file = _first(record, "file", "spdx_file", "spdxFile")
    return PackageFile(
        path=path,
        sha1=None if content is not None else str(sha1),
        content=content.encode("utf-8") if isinstance(content, str) else content,
        spdx_id=_first(record, "spdx_id", "SPDXID", "spdxId") or default_id,
        file=source_file,
    )


def _parse_license(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    try:
        return spdx_licensing.parse(value)
    except Exception:
        return value


def _parse_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() == "true"
    return default


def _package_from_dict(data: Any) -> Optional[Package]:
    if data is None or isinstance(data, Package):
        return data
    if not isinstance(data, dict):
        return None
    if "spdx_id" not in data and "SPDXID" not in data:
        return None
    return Package(
        spdx_id=str(_first(data, "spdx_id", "SPDXID")),
        name=str(_first(data, "name", "PackageName") or _first(data, "spdx_id", "SPDXID")),
        download_location=_first(data, "download_location", "downloadLocation") or "NOASSERTION",
        version=_first(data, "version", "versionInfo"),
        file_name=_first(data, "file_name", "packageFileName"),
        files_analyzed=_parse_bool(data.get("files_analyzed", data.get("filesAnalyzed", True))),
        homepage=_first(data, "homepage", "homepageUrl"),
        source_info=_first(data, "source_info", "sourceInfo"),
        license_concluded=_parse_license(_first(data, "license_concluded", "licenseConcluded")),
        license_declared=_parse_license(_first(data, "license_declared", "licenseDeclared")),
        copyright_text=_first(data, "copyright_text", "copyrightText"),
        summary=_first(data, "summary"),
        description=_first(data, "description"),
        comment=_first(data, "comment"),
    )


def _revision_from_dict(data: Dict[str, Any], package_id: Optional[str] = None) -> PackageRevision:
    package_id = str(
        package_id or _first(data, "package_id", "packageId", "id", "SPDXID", "package") or "package"
    )
    hashes = data.get("hashes") or data.get("body_hashes") or data.get("file_hashes") or {}
    raw_files = _first(data, "files", "paths", "entries") or []
    files: List[PackageFile] = []
    for index, raw_file in enumerate(raw_files):
        files.append(
            _file_from_dict(
                raw_file,
                hashes if isinstance(hashes, dict) else None,
                default_id=f"SPDXRef-File-{package_id}-{index + 1}",
            )
        )

    code = str(_first(data, "verification_code", "verificationCode", "code", "value") or "")
    raw_line = _first(data, "raw_line", "rawLine", "original_line", "originalLine", "line")
    excluded_text = _first(data, "excluded_text", "excludedText", "excludes", "exclusion_text")
    if excluded_text is None and raw_line:
        excluded_text = exclusion_text_from_raw_line(str(raw_line))
    if not code and raw_line:
        match = re.match(r"\s*(?:PackageVerificationCode\s*:\s*)?([0-9a-fA-F]{40})", str(raw_line))
        if match:
            code = match.group(1)
    if not code:
        raise ValueError(f"revision for package {package_id!r} has no trusted verification code")

    confirmed_excluded = _first(
        data, "confirmed_excluded", "confirmedExcluded", "excluded_paths", "excludedPaths"
    ) or ()
    if isinstance(confirmed_excluded, str):
        confirmed_excluded = (confirmed_excluded,)
    confirmed_included = _first(
        data, "confirmed_included", "confirmedIncluded", "included_paths", "includedPaths"
    ) or ()
    if isinstance(confirmed_included, str):
        confirmed_included = (confirmed_included,)

    return PackageRevision(
        package_id=package_id,
        files=files,
        verification_code=code,
        raw_line=str(raw_line) if raw_line else None,
        excluded_text=str(excluded_text) if excluded_text is not None else None,
        exclusion_list_id=_first(data, "exclusion_list_id", "exclusionListId", "exclusion_sheet", "list_id"),
        revision=_first(data, "revision", "version"),
        signed=bool(data.get("signed", bool(_first(data, "signature", "signed_by", "signedBy")))),
        signed_exclusion_list=_first(data, "signed_exclusion_list", "signedExclusionList", "same_as"),
        confirmed_excluded=tuple(str(value) for value in confirmed_excluded),
        confirmed_included=tuple(str(value) for value in confirmed_included),
        include_in_output=bool(data.get("include_in_output", data.get("includeInOutput", True))),
        package=_package_from_dict(_first(data, "package", "package_info", "packageInfo")),
        creation_info=creation_info_from_dict(
            _first(data, "creation_info", "creationInfo", "document_creation_info")
        ),
        metadata={key: value for key, value in data.items() if key not in {"files", "paths", "entries"}},
    )


def _originals_from_data(data: Any) -> List[SameOriginal]:
    originals: List[SameOriginal] = []
    if not data:
        return originals
    if isinstance(data, dict):
        data = data.get("same_originals") or data.get("sameOriginals") or data.get("originals")
    for entry in data or []:
        if isinstance(entry, SameOriginal):
            originals.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        if "occurrences" in entry:
            occurrences = []
            for occurrence in entry["occurrences"]:
                if isinstance(occurrence, dict):
                    occurrences.append(
                        (
                            str(_first(occurrence, "package_id", "packageId", "package")),
                            str(_first(occurrence, "path", "name")),
                        )
                    )
                else:
                    occurrences.append((str(occurrence[0]), str(occurrence[1])))
            originals.append(
                SameOriginal(
                    tuple(occurrences),
                    label=entry.get("label"),
                    evidence=entry.get("evidence"),
                )
            )
            continue
        package_ids = _first(entry, "package_ids", "packageIds", "packages", "package")
        if package_ids is None:
            continue
        if isinstance(package_ids, str):
            package_ids = [package_ids]
        path = _first(entry, "path", "name")
        if path is not None:
            originals.append(
                SameOriginal(
                    tuple((str(package_id), str(path)) for package_id in package_ids),
                    label=entry.get("label"),
                    evidence=entry.get("evidence"),
                )
            )
        else:
            paths = _first(entry, "paths", "names")
            if isinstance(paths, str):
                paths = [paths]
            if not paths or len(paths) != len(package_ids):
                continue
            originals.append(
                SameOriginal(
                    tuple((str(package_id), str(path)) for package_id, path in zip(package_ids, paths)),
                    label=entry.get("label"),
                    evidence=entry.get("evidence"),
                )
            )
    return originals


def revision_from_document(
    document: Document,
    package_id: str,
    verification_code: Optional[str] = None,
    raw_line: Optional[str] = None,
) -> PackageRevision:
    """Build evidence from an existing SPDX document/packages and its files."""
    package = next((package for package in document.packages if package.spdx_id == package_id), None)
    if package is None:
        raise KeyError(f"package {package_id!r} not found in document")
    code = verification_code or (package.verification_code.value if package.verification_code else "")
    if not code:
        raise ValueError(f"package {package_id!r} has no verification code")
    file_ids = {
        relationship.related_spdx_element_id
        for relationship in document.relationships
        if relationship.spdx_element_id == package_id
        and relationship.relationship_type.name == "CONTAINS"
    }
    files = []
    for file in document.files:
        if file.spdx_id not in file_ids:
            continue
        sha1 = next(
            (checksum.value for checksum in file.checksums if checksum.algorithm == ChecksumAlgorithm.SHA1),
            None,
        )
        files.append(PackageFile(path=file.name, sha1=sha1, spdx_id=file.spdx_id, file=file))
    excluded_text = None
    if package.verification_code:
        excluded_text = package.verification_code.excluded_text
        if excluded_text is None and package.verification_code.excluded_files:
            excluded_text = " ".join(package.verification_code.excluded_files)
    return PackageRevision(
        package_id=package_id,
        files=files,
        verification_code=code,
        raw_line=raw_line
        or f"PackageVerificationCode: {code} (excludes: {excluded_text or ''})".rstrip(),
        excluded_text=excluded_text,
        package=package,
        creation_info=document.creation_info,
    )


def reconcile_ticket(
    data: Dict[str, Any],
    require_exactly_once: bool = True,
):
    """Reconcile a ticket-shaped dictionary.

    Accepted keys are intentionally liberal: ``revisions``/``packages``,
    ``same_originals``/``originals``/``identity``, and per-revision
    ``raw_line``, ``excluded_text``, ``files``/``paths``, ``hashes``,
    ``confirmed_excluded`` and ``signed_exclusion_list``.
    """
    if isinstance(data, str):
        data = json.loads(data)
    raw_revisions = _first(data, "revisions", "packages", "entries", "package_revisions") or []
    revisions = []
    for item in raw_revisions:
        if isinstance(item, PackageRevision):
            revisions.append(item)
        elif isinstance(item, dict):
            revisions.append(_revision_from_dict(item))

    # A ticket may mix ready-made package revisions with package entries
    # generated by an SPDX document parse. Normalize both into one list.
    originals = _originals_from_data(
        _first(data, "same_originals", "sameOriginals", "originals", "identity", "identities")
    )
    result = reconcile_revisions(revisions, originals, require_exactly_once)
    if result.creation_info is None:
        result.creation_info = creation_info_from_dict(
            _first(data, "creation_info", "creationInfo", "document_creation_info")
        )
    return result


def load_ticket(path: str | Path, require_exactly_once: bool = True):
    if str(path) == "-":
        return reconcile_ticket(sys.stdin.read(), require_exactly_once)
    with open(path, encoding="utf-8") as ticket_file:
        return reconcile_ticket(json.load(ticket_file), require_exactly_once)

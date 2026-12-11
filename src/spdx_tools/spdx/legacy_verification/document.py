# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Build a normal SPDX document from a unique reconciliation result."""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from spdx_tools.spdx.legacy_verification.model import (
    PackageRevision,
    ReconciliationResult,
    ReconciliationStatus,
    Resolution,
)
from spdx_tools.spdx.model import (
    Actor,
    ActorType,
    Checksum,
    ChecksumAlgorithm,
    CreationInfo,
    Document,
    File,
    Package,
    PackageVerificationCode,
    Relationship,
    RelationshipType,
    SpdxNoAssertion,
)


_SUPPLEMENT_NAMESPACE = "https://spdx.org/spdxdocs/reconciled-legacy-verification"


def _sanitize_spdx_id(value: str, fallback: str) -> str:
    if value.startswith("SPDXRef-"):
        cleaned = re.sub(r"[^A-Za-z0-9.-]+", "-", value[len("SPDXRef-") :]).strip("-")
        return f"SPDXRef-{cleaned or fallback}"
    cleaned = re.sub(r"[^A-Za-z0-9.-]+", "-", value).strip("-")
    if not cleaned:
        cleaned = fallback
    return f"SPDXRef-{cleaned}"


def _default_creation_info(name: str) -> CreationInfo:
    return CreationInfo(
        spdx_version="SPDX-2.3",
        spdx_id="SPDXRef-DOCUMENT",
        name=name,
        document_namespace=_SUPPLEMENT_NAMESPACE,
        creators=[Actor(ActorType.TOOL, "spdx-tools")],
        created=datetime.now(timezone.utc).replace(microsecond=0),
        data_license="CC0-1.0",
    )


def _as_creation_info(value: object, name: str) -> CreationInfo:
    if isinstance(value, CreationInfo):
        return deepcopy(value)
    if isinstance(value, dict):
        parsed = _creation_info_from_dict(value, name)
        if parsed is not None:
            return parsed
    return _default_creation_info(name)


def _creation_info_from_dict(data: dict, name: str) -> Optional[CreationInfo]:
    """Parse the common JSON shape of a trusted creation-info record."""
    nested = data.get("creationInfo") or data.get("creation_info")
    if nested is None and "spdxVersion" not in data and "spdx_version" not in data:
        # A bare creation-info dict.
        nested = data
    if not isinstance(nested, dict):
        return None
    if "spdxVersion" in data or "spdx_version" in data:
        spdx_version = data.get("spdxVersion") or data.get("spdx_version")
        spdx_id = data.get("SPDXID") or data.get("spdx_id") or "SPDXRef-DOCUMENT"
        document_namespace = data.get("documentNamespace") or data.get("document_namespace")
        data_license = data.get("dataLicense") or data.get("data_license") or "CC0-1.0"
        document_name = data.get("name") or name
        creators_data = nested.get("creators")
        created_data = nested.get("created")
    else:
        spdx_version = nested.get("spdx_version") or nested.get("spdxVersion") or "SPDX-2.3"
        spdx_id = nested.get("spdx_id") or nested.get("SPDXID") or "SPDXRef-DOCUMENT"
        document_namespace = (
            nested.get("document_namespace")
            or nested.get("documentNamespace")
            or _SUPPLEMENT_NAMESPACE
        )
        data_license = nested.get("data_license") or nested.get("dataLicense") or "CC0-1.0"
        document_name = nested.get("name") or name
        creators_data = nested.get("creators")
        created_data = nested.get("created")
    if not document_namespace or not creators_data or not created_data:
        return None

    creators: List[Actor] = []
    for creator in creators_data:
        if isinstance(creator, Actor):
            creators.append(creator)
        elif isinstance(creator, str):
            creators.append(_actor_from_string(creator))
        elif isinstance(creator, dict):
            actors = creator.get("actor") or creator
            creators.append(
                Actor(
                    _actor_type_from_string(actors.get("actorType") or actors.get("type") or "Tool"),
                    actors.get("name") or "unknown",
                    actors.get("email"),
                )
            )
    if not creators:
        creators = [Actor(ActorType.TOOL, "spdx-tools")]

    created = created_data
    if isinstance(created, str):
        created = _parse_datetime(created)
    return CreationInfo(
        spdx_version=spdx_version,
        spdx_id=spdx_id,
        name=document_name,
        document_namespace=document_namespace,
        creators=creators,
        created=created,
        data_license=data_license,
    )


def _parse_datetime(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _actor_from_string(value: str) -> Actor:
    parts = value.split(":", 1)
    if len(parts) != 2:
        return Actor(ActorType.TOOL, value)
    actor_type, rest = parts[0].strip(), parts[1].strip()
    email = None
    match = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", rest)
    if match:
        rest, email = match.group(1), match.group(2)
    return Actor(_actor_type_from_string(actor_type), rest, email)


def _actor_type_from_string(value: str) -> ActorType:
    normalized = value.lower().replace("-", "_")
    if normalized == "person":
        return ActorType.PERSON
    if normalized == "organization":
        return ActorType.ORGANIZATION
    return ActorType.TOOL


def _file_element(revision: PackageRevision, path: str, spdx_id: str) -> File:
    source_file = revision.file_for_path(path)
    if source_file is not None and isinstance(source_file.file, File):
        result = deepcopy(source_file.file)
        result.spdx_id = spdx_id
        if not result.name:
            result.name = path
        return result
    assert source_file is not None
    checksum = Checksum(ChecksumAlgorithm.SHA1, source_file.sha1)  # type: ignore[arg-type]
    return File(name=path, spdx_id=spdx_id, checksums=[checksum])


def _package_element(revision: PackageRevision, resolution: Resolution, package_id: str) -> Package:
    if revision.package is not None:
        package = deepcopy(revision.package)
        package.spdx_id = package_id
    else:
        package = Package(
            spdx_id=package_id,
            name=package_id,
            download_location=SpdxNoAssertion(),
            files_analyzed=True,
        )
    package.files_analyzed = True
    package.verification_code = PackageVerificationCode(
        value=revision.verification_code,
        excluded_files=list(resolution.excluded_paths),
    )
    if not package.license_concluded:
        package.license_concluded = SpdxNoAssertion()
    if not package.license_declared:
        package.license_declared = SpdxNoAssertion()
    if package.copyright_text is None:
        package.copyright_text = SpdxNoAssertion()
    return package


def _unique_id(base: str, used: set) -> str:
    candidate = base
    counter = 1
    while candidate in used:
        counter += 1
        candidate = f"{base}-{counter}"
    used.add(candidate)
    return candidate


def build_spdx_document(
    result: ReconciliationResult,
    creation_info: Optional[object] = None,
    document_name: str = "Reconciled legacy verification codes",
) -> Document:
    """Build a normal SPDX document from a unique reconciliation.

    The caller may pass trusted creation info as a ``CreationInfo`` or in the
    usual JSON dictionary shape. Package identity fields are taken from the
    selected revision's ``package`` object when available.
    """
    if result.status != ReconciliationStatus.UNIQUE:
        raise ValueError(
            "a supplement can only be produced from a unique reconciliation; "
            f"current status is {result.status.value}"
        )

    selected: Dict[str, Tuple[PackageRevision, Resolution]] = {}
    for package_id, resolution in result.resolutions.items():
        # Use the revision that actually produced this resolution. Selecting by
        # package alone could pair a resolved exclusion list with a different
        # revision's body hashes.
        candidates = [
            revision
            for revision in result.revisions
            if revision.package_id == package_id and revision.include_in_output
        ]
        revision = next(
            (
                candidate
                for candidate in candidates
                if candidate.source_id == resolution.source_id
                and (candidate.revision or "") == (resolution.revision or "")
            ),
            candidates[-1] if candidates else None,
        )
        if revision is not None:
            selected[package_id] = (revision, resolution)

    creation = _as_creation_info(creation_info or result.creation_info, document_name)
    packages: List[Package] = []
    files: List[File] = []
    relationships: List[Relationship] = []
    used_package_ids: set = {creation.spdx_id}
    used_file_ids: set = set()

    for package_id, (revision, resolution) in selected.items():
        package_spdx_id = _unique_id(
            _sanitize_spdx_id(revision.package.spdx_id if revision.package else package_id, "Package"),
            used_package_ids,
        )
        package = _package_element(revision, resolution, package_spdx_id)
        packages.append(package)
        relationships.append(
            Relationship(creation.spdx_id, RelationshipType.DESCRIBES, package_spdx_id)
        )
        for path in resolution.included_paths:
            file_base = _sanitize_spdx_id(
                f"{package_id}-{path.lstrip('./').replace('/', '-').replace(' ', '-')}", "File"
            )
            file_spdx_id = _unique_id(file_base, used_file_ids)
            files.append(_file_element(revision, path, file_spdx_id))
            relationships.append(
                Relationship(package_spdx_id, RelationshipType.CONTAINS, file_spdx_id)
            )

    return Document(
        creation_info=creation,
        packages=packages,
        files=files,
        relationships=relationships,
    )


def write_supplement(
    result: ReconciliationResult,
    file_name: str,
    creation_info: Optional[object] = None,
    document_name: str = "Reconciled legacy verification codes",
) -> Document:
    """Build and write a normal SPDX JSON supplement, then read it back."""
    from spdx_tools.spdx.parser.json.json_parser import parse_from_file
    from spdx_tools.spdx.writer.json.json_writer import write_document_to_file

    document = build_spdx_document(result, creation_info, document_name)
    write_document_to_file(document, file_name, validate=False)
    return parse_from_file(file_name)


def supplement_document(
    result: ReconciliationResult,
    creation_info: Optional[object] = None,
    document_name: str = "Reconciled legacy verification codes",
) -> Document:
    """Alias for :func:`build_spdx_document`."""
    return build_spdx_document(result, creation_info, document_name)

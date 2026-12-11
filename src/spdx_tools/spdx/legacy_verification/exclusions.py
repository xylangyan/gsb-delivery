# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Parsing and verification of old, space separated exclusion lists.

The old Tag-Value dialect joined excluded paths with spaces. A path can itself
contain spaces, so the same text can describe more than one legal exclusion
list. We enumerate every split that consists solely of paths known in the
package, then reject splits whose verification code does not match the
trusted code.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

from spdx_tools.spdx.legacy_verification.model import (
    ExclusionInterpretation,
    PackageFile,
    PackageRevision,
    sha1_of_bytes,
)

_BODY_SEPARATOR = ""


def exclusion_text_from_raw_line(raw_line: str) -> Optional[str]:
    """Return the text after ``(excludes:``, without the closing parenthesis."""
    marker = "(excludes:"
    position = raw_line.find(marker)
    if position == -1:
        return None
    text = raw_line[position + len(marker) :]
    if text.endswith(")"):
        text = text[:-1]
    return text.strip()


def split_exclusion_text(exclusion_text: str) -> List[str]:
    """Split by spaces, dropping empty fields.

    This is only a lexical view. It is intentionally *not* presented as the
    resolved exclusion list; use :func:`parse_exclusion_interpretations` for
    that.
    """
    return [part for part in re.split(r"\s+", exclusion_text.strip()) if part]


def _tokens_with_offsets(text: str) -> List[Tuple[str, int, int]]:
    tokens = []
    for match in re.finditer(r"\S+", text):
        tokens.append((match.group(0), match.start(), match.end()))
    return tokens


def enumerate_exclusion_splits(
    exclusion_text: str, known_paths: Sequence[str]
) -> List[ExclusionInterpretation]:
    """Enumerate all ways to partition ``exclusion_text`` into known paths.

    A candidate must use every token, in order, without overlap. Paths that
    consist of several space separated words (for example ``"./b ./c"``) are
    matched as one unit.
    """
    text = exclusion_text.strip()
    if not text:
        return [ExclusionInterpretation(())]

    known = set(known_paths)
    tokens = _tokens_with_offsets(text)
    token_values = [token[0] for token in tokens]

    # Build candidate spans over tokens. A known path matches a contiguous
    # token span if joining those tokens with one space reproduces it exactly.
    spans_by_start: Dict[int, List[Tuple[int, str]]] = {}
    for start in range(len(tokens)):
        for end in range(start + 1, len(tokens) + 1):
            value = " ".join(token_values[start:end])
            if value in known:
                spans_by_start.setdefault(start, []).append((end, value))

    results: List[ExclusionInterpretation] = []

    def walk(start: int, prefix: Tuple[str, ...]) -> None:
        if start == len(tokens):
            results.append(ExclusionInterpretation(prefix))
            return
        for end, value in spans_by_start.get(start, []):
            walk(end, prefix + (value,))

    walk(0, ())

    # Preserve evidence order while dropping duplicate splits.
    unique: List[ExclusionInterpretation] = []
    for candidate in results:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def verification_code_for_hashes(hashes: Sequence[str]) -> str:
    """Compute an SPDX package verification code from body hashes."""
    normalized = sorted(value.lower() for value in hashes)
    return sha1_of_bytes("".join(normalized).encode("utf-8"))


def verification_code_for_files(files: Sequence[PackageFile]) -> str:
    return verification_code_for_hashes([file.sha1 for file in files])  # type: ignore[list-item]


def code_matches(
    files: Sequence[PackageFile],
    excluded_paths: Sequence[str],
    trusted_code: str,
) -> bool:
    excluded = set(excluded_paths)
    included_hashes = [file.sha1 for file in files if file.path not in excluded]
    return verification_code_for_hashes(included_hashes) == trusted_code.lower()  # type: ignore[arg-type]


def parse_exclusion_interpretations(
    exclusion_text: str,
    files: Sequence[PackageFile],
    trusted_code: str,
    confirmed_excluded: Sequence[str] = (),
    confirmed_included: Sequence[str] = (),
) -> List[ExclusionInterpretation]:
    """Return every split whose remaining bodies produce ``trusted_code``.

    ``confirmed_excluded`` and ``confirmed_included`` are audit facts. They are
    applied in addition to, not instead of, the verification-code check.
    """
    candidates = enumerate_exclusion_splits(exclusion_text, [file.path for file in files])
    required_excluded = set(confirmed_excluded)
    required_included = set(confirmed_included)
    return [
        candidate
        for candidate in candidates
        if code_matches(files, candidate.excluded_paths, trusted_code)
        and required_excluded <= set(candidate.excluded_paths)
        and not (required_included & set(candidate.excluded_paths))
    ]


def interpretations_for_revision(revision: PackageRevision) -> List[ExclusionInterpretation]:
    """Compute the code-consistent interpretations for one revision."""
    confirmed_excluded = revision.confirmed_excluded
    signed_excluded = revision.metadata.get("confirmed_excluded")
    if signed_excluded and not confirmed_excluded:
        confirmed_excluded = tuple(signed_excluded)  # type: ignore[arg-type]
    confirmed_included = revision.confirmed_included
    signed_included = revision.metadata.get("confirmed_included")
    if signed_included and not confirmed_included:
        confirmed_included = tuple(signed_included)  # type: ignore[arg-type]
    return parse_exclusion_interpretations(
        revision.excluded_text or "",
        revision.files,
        revision.verification_code,
        confirmed_excluded,
        confirmed_included,
    )


def parse_legacy_exclusion_line(
    raw_line: str,
    files: Sequence[PackageFile],
    trusted_code: Optional[str] = None,
) -> List[ExclusionInterpretation]:
    """Parse one complete ``PackageVerificationCode`` Tag-Value line.

    This is the convenience entry point for an archive line and a package file
    inventory. If ``trusted_code`` is omitted, the code embedded in the line is
    used.
    """
    code = trusted_code
    if code is None:
        match = re.search(r"([0-9a-fA-F]{40})", raw_line)
        if match is None:
            raise ValueError("the original line does not contain a 40-digit verification code")
        code = match.group(1)
    excluded_text = exclusion_text_from_raw_line(raw_line)
    if excluded_text is None:
        raise ValueError("the original line does not contain an '(excludes:' field")
    return parse_exclusion_interpretations(excluded_text, files, code)

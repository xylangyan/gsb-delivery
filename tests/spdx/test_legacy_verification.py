# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0

from spdx_tools.spdx.legacy_verification import (
    PackageFile,
    PackageRevision,
    PathStatus,
    ReconciliationStatus,
    SameOriginal,
    enumerate_exclusion_splits,
    interpretations_for_revision,
    parse_exclusion_interpretations,
    reconcile_incremental,
    reconcile_revisions,
    verification_code_for_files,
)
from spdx_tools.spdx.legacy_verification.document import build_spdx_document, write_supplement

PATHS = ["./a", "./b ./c", "./a ./b", "./c"]
BODIES = "abab"
TRUSTED_CODE = "5463504435e4dbf2b93a3a8a00ca78e36ea40e24"
RAW_LINE = f"PackageVerificationCode: {TRUSTED_CODE} (excludes: ./a ./b ./c)"


def file_set(bodies=BODIES):
    return [PackageFile.from_content(path, body) for path, body in zip(PATHS, bodies)]


def revision(package_id, bodies=BODIES, **kwargs):
    files = file_set(bodies)
    return PackageRevision(
        package_id=package_id,
        files=files,
        verification_code=TRUSTED_CODE,
        raw_line=RAW_LINE,
        **kwargs,
    )


def test_both_legal_interpretations_are_discoverable():
    files = file_set()

    interpretations = parse_exclusion_interpretations("./a ./b ./c", files, TRUSTED_CODE)

    assert [item.excluded_paths for item in interpretations] == [
        ("./a", "./b ./c"),
        ("./a ./b", "./c"),
    ]
    assert len(enumerate_exclusion_splits("./a ./b ./c", PATHS)) == 2


def test_signed_revision_that_reuses_exclusion_list_disambiguates():
    initial = revision("P", exclusion_list_id="sheet-1")
    later = revision("P", bodies="abxb", exclusion_list_id="sheet-1", revision="2", signed=True)

    assert [item.excluded_paths for item in interpretations_for_revision(initial)] == [
        ("./a", "./b ./c"),
        ("./a ./b", "./c"),
    ]
    assert [item.excluded_paths for item in interpretations_for_revision(later)] == [
        ("./a ./b", "./c")
    ]

    result = reconcile_revisions([initial, later])

    assert result.status == ReconciliationStatus.UNIQUE
    assert result.excluded_paths("P") == ("./a ./b", "./c")


def test_only_q_excludes_a_forces_p_to_exclude_last_two():
    p = revision("P")
    q = revision("Q", confirmed_excluded=("./a",))
    same_a = SameOriginal.for_packages(["P", "Q"], "./a")

    result = reconcile_revisions([p, q], [same_a])

    assert result.status == ReconciliationStatus.UNIQUE
    assert result.excluded_paths("P") == ("./a ./b", "./c")
    assert result.excluded_paths("Q") == ("./a", "./b ./c")
    assert result.included_paths("P") == ("./a", "./b ./c")
    assert result.included_paths("Q") == ("./a ./b", "./c")


def test_both_excluding_a_conflicts_at_a_even_though_each_code_matches():
    p = revision("P", confirmed_excluded=("./a",))
    q = revision("Q", confirmed_excluded=("./a",))
    same_a = SameOriginal.for_packages(["P", "Q"], "./a")

    result = reconcile_revisions([p, q], [same_a])

    assert result.status == ReconciliationStatus.CONFLICT
    assert result.conflict_paths == ["./a"]
    assert result.conflicts[0].included_count == 0
    assert result.conflicts[0].package_ids == ("P", "Q")


def test_two_packages_without_identity_evidence_are_ambiguous():
    result = reconcile_revisions([revision("P"), revision("Q")])

    assert result.status == ReconciliationStatus.AMBIGUOUS
    assert len(result.solutions) == 4
    assert result.causes["segmentation"]
    assert result.unresolved


def test_unique_result_builds_normal_spdx_json(tmp_path):
    p = revision("SPDXRef-P")
    q = revision("SPDXRef-Q", confirmed_excluded=("./a",))
    same_a = SameOriginal.for_packages(["SPDXRef-P", "SPDXRef-Q"], "./a")
    result = reconcile_revisions([p, q], [same_a])

    document = build_spdx_document(result)
    assert [package.verification_code.excluded_files for package in document.packages] == [
        ["./a ./b", "./c"],
        ["./a", "./b ./c"],
    ]

    path = tmp_path / "supplement.spdx.json"
    parsed = write_supplement(result, str(path))

    assert [package.verification_code.excluded_files for package in parsed.packages] == [
        ["./a ./b", "./c"],
        ["./a", "./b ./c"],
    ]
    assert {file.name for file in parsed.files} == set(PATHS)


def test_ambiguous_result_refuses_supplement():
    result = reconcile_revisions([revision("P"), revision("Q")])

    try:
        build_spdx_document(result)
    except ValueError as error:
        assert "unique reconciliation" in str(error)
    else:
        raise AssertionError("ambiguous result must not produce a supplement")


def test_incremental_proof_only_uses_new_package():
    p = revision("P", confirmed_excluded=("./a",))
    base = reconcile_revisions([p])

    q = revision("Q")
    same_a = SameOriginal.for_packages(["P", "Q"], "./a")
    result = reconcile_incremental(base, q, [same_a])

    assert result.status == ReconciliationStatus.UNIQUE
    assert result.excluded_paths("P") == ("./a", "./b ./c")
    assert result.excluded_paths("Q") == ("./a ./b", "./c")


def test_unrelated_revisions_of_same_package_are_not_merged():
    initial = revision("P", exclusion_list_id="sheet-a")
    changed = revision("P", bodies="abxb", exclusion_list_id="sheet-b")
    changed.signed = False

    result = reconcile_revisions([initial, changed])

    assert result.status == ReconciliationStatus.UNIQUE
    assert result.excluded_paths("P") == ("./a ./b", "./c")


def test_signed_revision_without_list_id_continues_previous_list():
    initial = revision("P")
    changed = revision("P", bodies="abxb", signed=True)

    result = reconcile_revisions([initial, changed])

    assert result.status == ReconciliationStatus.UNIQUE
    assert result.excluded_paths("P") == ("./a ./b", "./c")


def test_incremental_proof_does_not_accept_conflicting_existing_result():
    p = revision("P", confirmed_excluded=("./a",))
    q = revision("Q", confirmed_excluded=("./a",))
    base = reconcile_revisions([p, q], [SameOriginal.for_packages(["P", "Q"], "./a")])
    assert base.status == ReconciliationStatus.CONFLICT

    try:
        reconcile_incremental(base, revision("R"))
    except ValueError as error:
        assert "base result" in str(error)
    else:
        raise AssertionError("a conflict must not be extended into a supplement")


def test_known_paths_may_contain_spaces():
    files = [PackageFile.from_content(path, body) for path, body in zip(PATHS, BODIES)]
    splits = enumerate_exclusion_splits("./b ./c", ["./b ./c"])

    assert len(splits) == 1
    assert splits[0].excluded_paths == ("./b ./c",)
    code = verification_code_for_files([files[0], files[2]])
    assert code == "f0e868ce4087e8cb368983411ac2f1e3a740ef01"

from normality import normalize
from normality.script_audit import audit_scripts

LATIN = {"sku": ["latin"]}
LATIN_OR_CYRILLIC = {"sku": ["latin", "cyrillic"]}


def test_all_latin_part_number_is_accepted():
    result = audit_scripts("AC-10", [LATIN])
    assert result.possible_profiles == (0,)
    assert result.is_consistent
    assert result.shortest_violation() is None
    word = result.words[0]
    assert word.text == "AC-10"
    assert word.scripts == frozenset({2})
    assert word.constrained
    # Digits and the hyphen are script-neutral and stay in place.
    assert word.start == 0 and word.end == 5


def test_cyrillic_homoglyph_is_rejected_before_transliteration():
    mixed = audit_scripts("AС-10", [LATIN])
    assert mixed.possible_profiles == ()
    assert not mixed.is_consistent
    violation = mixed.shortest_violation()
    assert violation is not None
    assert violation.reason == "script_not_allowed"
    # The raw Cyrillic ES at offset 1 proves the Latin-only profile impossible.
    assert (violation.text, violation.start, violation.end) == ("С", 1, 2)

    # The raw codepoints differ even though they look alike.
    assert "AС-10" != "AC-10"
    # ...and the audit does not accept any transliterated form as evidence.
    assert mixed.possible_profiles != audit_scripts("AC-10", [LATIN]).possible_profiles


def test_mixed_word_names_the_shortest_proof():
    result = audit_scripts("AС-10", [LATIN_OR_CYRILLIC])
    assert result.possible_profiles == ()
    violation = result.shortest_violation()
    assert violation is not None
    assert violation.reason == "mixed_scripts"
    # A longest common run of two conflicting letters is still the whole
    # prefix, and the earliest equal-length span wins.
    assert (violation.text, violation.start, violation.end) == ("AС", 0, 2)
    assert violation.length == 2


def test_earliest_position_breaks_ties():
    # Both letters are equally short proofs against a Latin-only profile.
    result = audit_scripts("СД", [{"sku": ["latin"]}])
    violations = result.profiles[0].violations
    assert len(violations) == 1
    violation = result.shortest_violation()
    assert violation is not None
    assert violation.text == "С"
    assert violation.start == 0
    assert violation.length == 1

    # Reversing the word moves the earliest proof to the new first letter.
    reversed_result = audit_scripts("ДС", [{"sku": ["latin"]}])
    reversed_violation = reversed_result.shortest_violation()
    assert reversed_violation is not None
    assert reversed_violation.text == "Д"
    assert reversed_violation.start == 0


def test_two_fields_must_share_one_profile():
    fields = {"sku": "AC-10", "brand": "AС"}
    profiles = [
        {"sku": ["latin"], "brand": ["latin"]},
        {"sku": ["latin", "cyrillic"], "brand": ["latin", "cyrillic"]},
    ]
    result = audit_scripts(fields, profiles)
    assert result.possible_profiles == ()
    assert not result.is_consistent

    bank = result.profiles[0]
    assert not bank.possible
    assert [(v.text, v.start) for v in bank.violations] == [("С", 1)]

    tolerant = result.profiles[1]
    assert not tolerant.possible
    assert tolerant.shortest_violation() is not None
    assert tolerant.shortest_violation().text == "AС"


def test_consistent_two_field_submission_keeps_both_profiles():
    fields = {"sku": "AC-10", "brand": "AC"}
    profiles = [
        {"sku": ["latin"], "brand": ["latin"]},
        {"sku": ["latin", "cyrillic"], "brand": ["latin", "cyrillic"]},
    ]
    result = audit_scripts(fields, profiles)
    assert result.possible_profiles == (0, 1)
    assert result.is_consistent
    for profile in result.profiles:
        assert profile.possible
        assert profile.violations == ()


def test_ambiguous_word_keeps_all_scripts_until_other_fields_decide():
    # The SKU alone is acceptable as Latin or Cyrillic.  The brand pins the
    # submission to the Latin profile; the audit must not narrow the SKU
    # first and then claim a conflict.
    fields = {"sku": "АС", "brand": "AC"}
    profiles = [
        {"sku": ["latin", "cyrillic"], "brand": ["latin"]},
        {"sku": ["latin", "cyrillic"], "brand": ["cyrillic"]},
    ]
    result = audit_scripts(fields, profiles)
    assert result.possible_profiles == (0,)

    sku = result.words[0]
    # Both characters are Cyrillic, so the word's own evidence is Cyrillic
    # only; the allowed Latin choice is not fabricated.
    assert sku.scripts == frozenset({3})

    # Without the brand, both profiles remain possible.
    alone = audit_scripts({"sku": "АС"}, profiles)
    assert alone.words[0].scripts == frozenset({3})
    assert alone.profiles[0].possible
    assert alone.profiles[1].possible


def test_word_with_shared_scripts_keeps_both():
    # ㄱ is tagged as both Hangul and CJK, so the word keeps both choices.
    result = audit_scripts("ㄱ", [{"sku": ["hangul"]}])
    word = result.words[0]
    assert word.scripts == frozenset({6, 7})
    assert result.profiles[0].possible


def test_combining_marks_follow_their_letter():
    # The combining acute accent is a mark, not a script of its own.
    attached = audit_scripts("ÁC-10", [LATIN])
    assert attached.is_consistent
    assert attached.words[0].scripts == frozenset({2})
    assert attached.errors == ()

    # A Cyrillic mark after a Latin letter likewise does not change script.
    titlo = audit_scripts("A҃C-10", [LATIN])
    assert titlo.is_consistent
    assert titlo.words[0].scripts == frozenset({2})


def test_orphan_combining_mark_is_reported_in_place():
    leading = audit_scripts("́AC-10", [LATIN])
    assert not leading.is_consistent
    assert len(leading.errors) == 1
    error = leading.errors[0]
    assert error.kind == "orphan_combining_mark"
    assert error.index == 0
    assert leading.profiles[0].shortest_violation().text == "́"

    # A mark directly after a digit has no base letter either.
    after_digit = audit_scripts("10́", [LATIN])
    assert [e.index for e in after_digit.errors] == [2]
    violation = after_digit.shortest_violation()
    assert violation is not None
    assert (violation.start, violation.end) == (2, 3)


def test_script_neutral_words_are_unconstrained():
    result = audit_scripts("10-20", [LATIN])
    assert result.is_consistent
    word = result.words[0]
    assert not word.constrained
    assert word.scripts == frozenset()


def test_profile_can_be_supplied_by_name_or_tag():
    from normality.scripts import LATIN as LATIN_TAG

    named = audit_scripts("AC-10", [LATIN])
    tagged = audit_scripts("AC-10", [{"sku": [LATIN_TAG]}])
    assert named.possible_profiles == tagged.possible_profiles == (0,)


def test_missing_role_is_not_silently_allowed():
    result = audit_scripts({"sku": "AC-10"}, [{"brand": ["latin"]}])
    assert result.possible_profiles == ()
    violation = result.shortest_violation()
    assert violation is not None
    assert violation.reason == "role_not_in_profile"

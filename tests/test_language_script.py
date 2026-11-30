import json
import re

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from pydantic_extra_types import language_code
from pydantic_extra_types.language_code import ISO639_3, LanguageAlpha2, LanguageName
from pydantic_extra_types.language_script import (
    AlignmentReceipt,
    CatalogEntry,
    LanguageScript,
    SubtitleCatalog,
    SubtitleStatus,
    SubtitleTrack,
    TrackRef,
    align_language_script,
    align_tracks,
)
from pydantic_extra_types.script_code import ISO_15924


class Tagged(BaseModel):
    tag: LanguageScript


class Tracked(BaseModel):
    track: SubtitleTrack


class Received(BaseModel):
    receipt: AlignmentReceipt


@pytest.mark.parametrize(
    'value, expected',
    [
        ('Chinese', 'zho'),
        ('zho', 'zho'),
        ('zh', 'zho'),
        ('chi', 'zho'),
        ('Mandarin Chinese', 'cmn'),
        ('cmn', 'cmn'),
        ('cmn-Hans', 'cmn-Hans'),
        ('cmn-Hant', 'cmn-Hant'),
        ('zh-Hant-TW', 'zho-Hant'),
        ('Chinese_Zzzz', 'zho'),
        (LanguageAlpha2('zh'), 'zho'),
        (LanguageName('Chinese'), 'zho'),
        (ISO639_3('cmn'), 'cmn'),
        ('Hant', None),
    ],
)
def test_language_script_alignment(value, expected):
    if expected is None:
        # An ISO 15924 code is a script, not a language label.
        with pytest.raises(ValidationError):
            Tagged(tag=value)
        return
    assert Tagged(tag=value).tag == expected


def test_language_script_from_parts():
    assert LanguageScript('Chinese', 'hant') == 'zho-Hant'
    assert LanguageScript.align('Mandarin Chinese', 'Hans') == 'cmn-Hans'
    assert LanguageScript.from_parts('cmn', 'Hant') == 'cmn-Hant'
    assert align_language_script('Chinese', 'Hans') == 'zho-Hans'


def test_language_script_properties():
    tag = LanguageScript('cmn-Hant')
    assert tag.language == 'cmn'
    assert tag.alpha3 == 'cmn'
    assert tag.name == 'Mandarin Chinese'
    assert tag.script == 'Hant'
    assert tag.script_code == 'Hant'
    assert tag.script_name == 'Han (Traditional variant)'
    assert tag.has_script and not tag.unknown_script
    assert tag.key == ('cmn', 'Hant')
    assert tag.tag == 'cmn-Hant'
    assert tag.matches('Mandarin Chinese-Hant')
    assert not tag.matches('cmn-Hans')
    assert tag.matches('cmn-Hans', ignore_script=True)


def test_broad_label_and_unknown_script():
    broad = LanguageScript('Chinese')
    assert broad.broad and broad.is_broad
    assert broad.unknown_script and broad.has_unknown_script
    assert not broad.has_script
    assert not LanguageScript('cmn-Hans').broad


def test_language_family_label_is_broad():
    family = LanguageScript('gem')
    assert family.language == 'gem'
    assert family.name == 'Germanic languages'
    assert family.broad and family.unknown_script


def test_unknown_script_sentinels():
    for sentinel in ('Zzzz', 'Zyyy', 'Zinh', 'und', 'unknown', '?', ''):
        assert LanguageScript('Chinese', sentinel).script is None
    assert LanguageScript('Chinese', None).script is None


@pytest.mark.parametrize('value', ['', 'zzzz', 'xxx', 42])
def test_invalid_language_script(value):
    if value == 'Chinese-Zzzz-extra!':
        assert LanguageScript(value) == 'zho'
    else:
        with pytest.raises(ValidationError):
            Tagged(tag=value)


def test_invalid_script():
    with pytest.raises(ValidationError, match='Invalid ISO 15924 script code'):
        Tagged(tag='cmn-Klin')


def test_language_script_mapping_and_serialization():
    model = Tagged(tag={'language': 'Chinese', 'script': 'Hans'})
    assert model.tag == 'zho-Hans'
    assert model.model_dump() == {'tag': 'zho-Hans'}
    assert json.loads(model.model_dump_json()) == {'tag': 'zho-Hans'}
    assert TypeAdapter(LanguageScript).validate_python(('Mandarin Chinese', 'Hant')) == 'cmn-Hant'


def test_language_script_json_schema():
    schema = Tagged.model_json_schema()['properties']['tag']
    assert schema['type'] == 'string'
    assert re.match(schema['pattern'], 'cmn-Hant')


def test_alignment_through_existing_types():
    assert LanguageName('Mandarin Chinese').align('Hant') == 'cmn-Hant'
    assert ISO639_3('cmn').with_script('Hans') == 'cmn-Hans'
    assert LanguageAlpha2('zh').language_script('Hant') == 'zho-Hant'
    assert ISO_15924('Hant').align('Mandarin Chinese') == 'cmn-Hant'
    assert language_code.ISO639_5('gem').align('Latn') == 'gem-Latn'


def test_track_identity_requires_source():
    first = SubtitleTrack('A', 1, 'Mandarin Chinese', 'Hans')
    second = SubtitleTrack('B', 1, 'Mandarin Chinese', 'Hant')
    third = SubtitleTrack('C', 1, 'Chinese')
    assert first.track_number == second.track_number == third.track_number == 1
    assert len({first.track_ref, second.track_ref, third.track_ref}) == 3
    assert first.track_ref == TrackRef('A', 1)


def test_track_pydantic_roundtrip():
    model = Tracked(track={'source': 'A', 'track_number': 1, 'language': 'Mandarin Chinese', 'script': 'Hans'})
    assert model.track.tag == 'cmn-Hans'
    assert model.model_dump()['track'] == {
        'source': 'A',
        'track_number': 1,
        'tag': 'cmn-Hans',
        'has_source': True,
    }


def _three_tracks_catalog():
    catalog = SubtitleCatalog(refinements={'zho': ['cmn', 'yue']})
    catalog.register(SubtitleTrack('A', 1, 'Mandarin Chinese', 'Hans'))
    catalog.register(SubtitleTrack('B', 1, 'Mandarin Chinese', 'Hant'))
    catalog.register(SubtitleTrack('C', 1, 'Chinese'))
    return catalog


def test_same_track_number_does_not_collapse_languages():
    catalog = _three_tracks_catalog()
    entries = catalog.entries
    assert [entry.tag for entry in entries] == ['cmn-Hans', 'cmn-Hant', 'zho']
    assert entries[0].track_refs == (TrackRef('A', 1),)
    assert entries[1].track_refs == (TrackRef('B', 1),)
    assert entries[2].track_refs == (TrackRef('C', 1),)
    assert entries[2].status is SubtitleStatus.BROAD_LABEL
    assert entries[2].broad_label and entries[2].unknown_script


def test_broad_label_is_not_guessed_into_simplified():
    catalog = _three_tracks_catalog()
    c_entry = catalog.entry(('C', 1))
    assert c_entry.language == 'zho'
    assert c_entry.script is None
    assert ('C', 1) not in catalog.entry(('A', 1))
    assert catalog.declared_tag(('C', 1)) == 'zho'


def test_receipt_aligns_with_traditional_track_and_keeps_declaration():
    catalog = _three_tracks_catalog()
    entry = catalog.apply_receipt(
        AlignmentReceipt(track=('C', 1), language='cmn', script='Hant', shares_with=('B', 1))
    )
    assert isinstance(entry, CatalogEntry)
    assert entry.tag == 'cmn-Hant'
    assert entry.track_refs == (TrackRef('B', 1), TrackRef('C', 1))
    assert catalog.entry(('C', 1)) == entry
    # Read back the adopted language/script and the old broad declaration.
    assert entry.language == 'cmn' and entry.script == 'Hant'
    assert catalog.declared_tag(('C', 1)) == 'zho'
    assert catalog.tag(('C', 1)) == 'cmn-Hant'
    assert catalog.declared_tag(('B', 1)) == 'cmn-Hant'
    assert len(catalog.entries) == 2


def test_receipt_infers_script_from_shared_track():
    catalog = _three_tracks_catalog()
    entry = catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', shares_with=('B', 1)))
    assert entry.tag == 'cmn-Hant'


def test_receipt_requires_matching_shared_track():
    catalog = _three_tracks_catalog()
    with pytest.raises(ValueError, match='registered as'):
        catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hant', shares_with=('A', 1)))


def test_receipt_rejects_disallowed_refinement():
    catalog = SubtitleCatalog(refinements={'zho': ['cmn']})
    catalog.register(SubtitleTrack('C', 1, 'Chinese'))
    with pytest.raises(ValueError, match='not an allowed refinement'):
        catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='yue'))


def test_receipt_rejects_unregistered_track():
    catalog = _three_tracks_catalog()
    with pytest.raises(ValueError, match='No track is registered'):
        catalog.apply_receipt(AlignmentReceipt(track=('D', 1), language='cmn'))


def test_refinement_rules_can_target_full_tag():
    catalog = SubtitleCatalog(refinements={'zho-Hans': ['cmn'], 'zho': ['yue']})
    catalog.register(SubtitleTrack('C', 1, 'Chinese', 'Hans'))
    entry = catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hans'))
    assert entry.tag == 'cmn-Hans'
    with pytest.raises(ValueError, match='not an allowed refinement'):
        catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='yue', script='Hans'))


def test_second_receipt_must_agree():
    catalog = _three_tracks_catalog()
    catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hant'))
    catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hant'))
    with pytest.raises(ValueError, match='already been refined'):
        catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hans'))


def test_missing_subtitle_source_is_still_missing():
    catalog = SubtitleCatalog()
    track = SubtitleTrack.missing('D', 1, 'English')
    assert track.tag == 'eng'
    assert track.missing_source and not track.has_source
    catalog.register(track)
    entry = catalog.entry(('D', 1))
    assert entry.language == 'eng'
    assert entry.status is SubtitleStatus.MISSING_SOURCE
    assert entry.missing_source
    assert catalog.missing == (entry,)
    assert not catalog.resolved


def test_missing_source_cannot_prove_shared_original():
    catalog = SubtitleCatalog()
    catalog.register(SubtitleTrack.missing('D', 1, 'English'))
    catalog.register(SubtitleTrack('C', 1, 'Chinese'))
    with pytest.raises(ValueError, match='missing subtitle'):
        catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='eng', shares_with=('D', 1)))


def test_missing_item_cannot_adopt_refinement():
    catalog = SubtitleCatalog(refinements={'zho': ['cmn']})
    catalog.register(SubtitleTrack.missing('D', 1, 'Chinese'))
    assert catalog.entry(('D', 1)).language == 'zho'
    with pytest.raises(ValueError, match='without an original'):
        catalog.apply_receipt(AlignmentReceipt(track=('D', 1), language='cmn', script='Hans'))


def test_entry_distinguishes_broad_unknown_and_missing():
    catalog = SubtitleCatalog()
    catalog.register(SubtitleTrack('A', 1, 'French'))
    catalog.register(SubtitleTrack.missing('D', 1, 'English'))
    broad = catalog.register(SubtitleTrack('C', 1, 'Chinese')) and catalog.entry(('C', 1))
    unknown = catalog.entry(('A', 1))
    missing = catalog.entry(('D', 1))
    assert broad.status is SubtitleStatus.BROAD_LABEL
    assert broad.broad_label and broad.unknown_script and not broad.missing_source
    assert unknown.status is SubtitleStatus.UNKNOWN_SCRIPT
    assert not unknown.broad_label and unknown.unknown_script
    assert missing.status is SubtitleStatus.MISSING_SOURCE
    assert missing.missing_source and missing.unknown_script


def test_entry_flags_expose_all_conditions():
    catalog = SubtitleCatalog()
    catalog.register(SubtitleTrack.missing('D', 1, 'Chinese'))
    entry = catalog.entry(('D', 1))
    assert entry.flags == (
        SubtitleStatus.BROAD_LABEL,
        SubtitleStatus.UNKNOWN_SCRIPT,
        SubtitleStatus.MISSING_SOURCE,
    )
    assert entry.status is SubtitleStatus.MISSING_SOURCE


def test_export_reads_back_adopted_values_and_declarations():
    catalog = _three_tracks_catalog()
    catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', shares_with=('B', 1)))
    exported = catalog.export()
    by_tag = {item['tag']: item for item in exported}
    traditional = by_tag['cmn-Hant']
    assert traditional['language'] == 'cmn'
    assert traditional['script'] == 'Hant'
    assert traditional['declarations'][str(TrackRef('C', 1))] == 'zho'
    assert traditional['unknown_script_declarations'] == [str(TrackRef('C', 1))]
    assert json.loads(json.dumps(exported)) == exported


def test_align_tracks_helper():
    entries = align_tracks(
        [
            SubtitleTrack('A', 1, 'Mandarin Chinese', 'Hans'),
            SubtitleTrack('B', 1, 'Mandarin Chinese', 'Hant'),
            SubtitleTrack('C', 1, 'Chinese'),
        ],
        refinements={'zho': ['cmn']},
        receipts=[AlignmentReceipt(track=('C', 1), language='cmn', script='Hant', shares_with=('B', 1))],
    )
    assert [entry.tag for entry in entries] == ['cmn-Hans', 'cmn-Hant']
    assert len(entries[1]) == 2


def test_receipt_pydantic_roundtrip():
    model = Received(
        receipt={
            'track': {'source': 'C', 'track_number': 1},
            'language': 'cmn',
            'script': 'Hant',
            'shares_with': {'source': 'B', 'track_number': 1},
        }
    )
    assert model.receipt.track == TrackRef('C', 1)
    assert model.receipt.tag == 'cmn-Hant'
    assert model.receipt.shares_with == TrackRef('B', 1)


def test_receipt_positional_forms():
    receipt = AlignmentReceipt(('C', 1), 'cmn', 'Hant', shares_with=('B', 1))
    assert receipt.track == TrackRef('C', 1)
    assert receipt.language == 'cmn'
    assert receipt.script == 'Hant'
    assert receipt.shares_with == TrackRef('B', 1)


def test_duplicate_track_registration_is_rejected():
    catalog = SubtitleCatalog()
    catalog.register(SubtitleTrack('A', 1, 'English'))
    catalog.register(SubtitleTrack('A', 1, 'English'))
    with pytest.raises(ValueError, match='already registered'):
        catalog.register(SubtitleTrack('A', 1, 'French'))


def test_catalog_query_helpers():
    catalog = _three_tracks_catalog()
    assert len(catalog.find('Mandarin Chinese', 'Hans')) == 1
    assert catalog.entry_by_tag('cmn-Hant').tag == 'cmn-Hant'
    assert catalog.entry_by_tag('eng') is None
    assert TrackRef('A', 1) in catalog
    assert ('A', 1) in catalog
    assert 'A:1' in catalog
    with pytest.raises(KeyError):
        catalog.entry(('missing', 1))


def test_expired_validation_still_validates_language():
    with pytest.raises(ValidationError):
        Tagged(tag='zzzz')
    assert Tagged(tag=' eng ').tag == 'eng'
    assert LanguageScript('Chinese-Zzzz-extra!') == 'zho'

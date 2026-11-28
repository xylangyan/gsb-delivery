import datetime

import pytest

from pydantic_extra_types import epoch


@pytest.mark.parametrize('type_,cls_', [(int, epoch.Integer), (float, epoch.Number)], ids=['integer', 'number'])
def test_type(type_, cls_):
    from pydantic import BaseModel

    class A(BaseModel):
        epoch: cls_

    now = datetime.datetime.now(tz=datetime.timezone.utc)
    ts = type_(now.timestamp())
    a = A.model_validate({'epoch': ts})
    v = a.model_dump()
    assert v['epoch'] == ts

    b = A.model_construct(epoch=now)

    v = b.model_dump()
    assert v['epoch'] == ts

    c = A.model_validate({'epoch': ts})
    v = c.model_dump()
    assert v['epoch'] == ts


@pytest.mark.parametrize('cls_', [(epoch.Integer), (epoch.Number)], ids=['integer', 'number'])
def test_schema(cls_):
    from pydantic import BaseModel

    class A(BaseModel):
        dt: cls_

    v = A.model_json_schema()
    assert (dt := v['properties']['dt'])['type'] == cls_.TYPE and dt['format'] == 'date-time'


@pytest.mark.parametrize('cls_', [epoch.Integer, epoch.Number], ids=['integer', 'number'])
def test_out_of_range_raises_validation_error(cls_):
    # A too-large timestamp (e.g. a JS millisecond epoch accidentally fed to a seconds
    # field) overflows past datetime.max. It must surface as a ValidationError, not a raw
    # OverflowError that escapes validate_python.
    from pydantic import TypeAdapter, ValidationError

    ta = TypeAdapter(cls_)
    with pytest.raises(ValidationError):
        ta.validate_python(1_721_000_000_000)


@pytest.mark.parametrize(
    'value', [10**400, -(10**400), '1' + '0' * 400], ids=['positive', 'negative', 'numeric-string']
)
def test_integer_too_large_for_float_raises_validation_error(value):
    # math.isfinite() cannot convert an int this large to a float and raises
    # OverflowError, which must not escape validate_python.
    from pydantic import TypeAdapter, ValidationError

    ta = TypeAdapter(epoch.Integer)
    with pytest.raises(ValidationError, match='timestamp is out of the supported datetime range'):
        ta.validate_python(value)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_non_finite_raises_validation_error(value):
    from pydantic import TypeAdapter, ValidationError

    ta = TypeAdapter(epoch.Number)
    with pytest.raises(ValidationError, match='timestamp must be a finite number'):
        ta.validate_python(value)


def _ledger():
    from pydantic_extra_types import epoch

    return epoch


def test_backfill_overlap_commits_only_unambiguous_rows():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    result = ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))

    assert [(record.row, record.time, record.bucket) for record in result.committed] == [(12, '0', epoch.Bucket.MIDDLE)]
    assert [record.row for record in result.pending] == [10, 11, 13, 14]
    assert result.changes == []


def test_calibration_resolves_overlap_and_skips_already_committed_row():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))

    result = ledger.calibrate(epoch.Calibration(device='dev', page='B', row=14, time='0.002'))

    assert result.status == 'applied'
    assert [(record.row, record.time, record.bucket) for record in result.committed] == [
        (10, '-0.002', epoch.Bucket.MIDDLE),
        (11, '-0.001', epoch.Bucket.MIDDLE),
        (12, '0', epoch.Bucket.MIDDLE),
        (13, '0.001', epoch.Bucket.MIDDLE),
        (14, '0.002', epoch.Bucket.MIDDLE),
    ]
    assert result.pending == []
    assert [change.row for change in result.changes] == [10, 11, 13, 14]


def test_conflicting_calibration_is_refused_without_touching_committed_rows():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))
    ledger.calibrate(epoch.Calibration(device='dev', page='B', row=14, time='0.002'))
    before = [record.model_dump() for record in ledger.committed]

    result = ledger.calibrate(epoch.Calibration(device='dev', page='A', row=10, time='-2'))

    assert result.status == 'conflict'
    assert len(result.conflicts) == 1
    assert result.changes == []
    assert [record.model_dump() for record in ledger.committed] == before


def test_correction_is_atomic_and_only_net_changes_are_reported():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))
    ledger.calibrate(epoch.Calibration(device='dev', page='B', row=14, time='0.002'))

    result = ledger.correct(
        epoch.Correction(
            device='dev',
            withdraw=[epoch.Calibration(device='dev', page='B', row=14, time='0.002')],
            apply=[epoch.Calibration(device='dev', page='A', row=10, time='-2')],
        )
    )

    assert result.status == 'applied'
    assert [(change.row, change.time, change.bucket) for change in result.changes] == [
        (10, '-2', epoch.Bucket.EARLY),
        (11, '-1', epoch.Bucket.MIDDLE),
        (13, '1', epoch.Bucket.LATE),
        (14, '2', epoch.Bucket.LATE),
    ]
    assert [(record.row, record.time) for record in ledger.committed] == [
        (10, '-2'),
        (11, '-1'),
        (12, '0'),
        (13, '1'),
        (14, '2'),
    ]


def test_replacement_page_retracts_missing_rows_and_keeps_other_sources():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))
    ledger.calibrate(epoch.Calibration(device='dev', page='B', row=14, time='0.002'))
    ledger.correct(
        epoch.Correction(
            device='dev',
            withdraw=[epoch.Calibration(device='dev', page='B', row=14, time='0.002')],
            apply=[epoch.Calibration(device='dev', page='A', row=10, time='-2')],
        )
    )

    result = ledger.add_page(epoch.Page(device='dev', page='B', rows={12: 0, 13: 1, 14: 2}))

    assert [(change.op, change.row, change.reason) for change in result.changes] == [
        ('retract', 13, 'ambiguous'),
        ('retract', 14, 'ambiguous'),
    ]
    assert [(record.row, record.time, record.bucket) for record in ledger.committed] == [
        (10, '-2', epoch.Bucket.EARLY),
        (11, '-1', epoch.Bucket.MIDDLE),
        (12, '0', epoch.Bucket.MIDDLE),
    ]
    assert [record.row for record in ledger.pending] == [13, 14]
    assert ledger.raw_value('dev', 'A', 11) == -1
    assert ledger.raw_value('dev', 'B', 11) is None


def test_receipt_round_trip_lookup_and_duplicate_delivery(tmp_path):
    import json

    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', rows={10: -2, 11: -1, 12: 0}))
    ledger.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2}))
    ledger.calibrate(epoch.Calibration(device='dev', page='B', row=14, time='0.002'))

    path = tmp_path / 'receipt.json'
    ledger.save(path)
    receipt = json.loads(path.read_text())
    restored = epoch.Ledger.load(path)

    assert receipt['committed'][1]['time'] == '-0.001'
    assert restored.lookup('dev', 'B', 14) == epoch.SourceRef(page='B', value=2)
    assert restored.raw_value('dev', 'A', 10) == -2

    calibration = epoch.Calibration(device='dev', page='B', row=14, time='0.002')
    assert restored.calibrate(calibration).status == 'duplicate'
    assert (
        restored.add_page(epoch.Page(device='dev', page='B', rows={11: -1, 12: 0, 13: 1, 14: 2})).status == 'duplicate'
    )

    reloaded = epoch.Ledger.load(json.dumps(restored.receipt()))
    assert [(record.row, record.time) for record in reloaded.committed] == [
        (10, '-0.002'),
        (11, '-0.001'),
        (12, '0'),
        (13, '0.001'),
        (14, '0.002'),
    ]


def test_omitted_unit_accepts_seconds_or_integer_milliseconds():
    epoch = _ledger()
    seconds = epoch.Ledger()
    seconds.add_page(epoch.Page(device='dev', page='A', unit='s', rows={10: -2, 11: -1}))
    assert [(record.row, record.time) for record in seconds.committed] == [(10, '-2'), (11, '-1')]

    milliseconds = epoch.Ledger()
    milliseconds.add_page(epoch.Page(device='dev', page='A', unit='ms', rows={10: -2000, 11: -1}))
    assert [(record.row, record.time) for record in milliseconds.committed] == [(10, '-2'), (11, '-0.001')]

    fractional = epoch.Ledger()
    fractional.add_page(epoch.Page(device='dev', page='A', rows={10: -2.5, 11: 0.5}))
    assert [(record.row, record.time) for record in fractional.committed] == [(10, '-2.5'), (11, '0.5')]


def test_page_outside_window_is_refused():
    epoch = _ledger()
    ledger = epoch.Ledger()

    result = ledger.add_page(epoch.Page(device='dev', page='A', unit='s', rows={10: 4}))

    assert result.status == 'conflict'
    assert result.conflicts[0].kind == 'page'
    assert ledger.committed == []


def test_bucket_boundaries_are_inclusive_on_the_early_edge():
    epoch = _ledger()
    ledger = epoch.Ledger()
    ledger.add_page(epoch.Page(device='dev', page='A', unit='s', rows={10: -3, 11: -1, 12: 0, 13: 1, 14: 3}))

    assert [(record.row, record.time, record.bucket) for record in ledger.committed] == [
        (10, '-3', epoch.Bucket.EARLY),
        (11, '-1', epoch.Bucket.MIDDLE),
        (12, '0', epoch.Bucket.MIDDLE),
        (13, '1', epoch.Bucket.LATE),
        (14, '3', epoch.Bucket.LATE),
    ]

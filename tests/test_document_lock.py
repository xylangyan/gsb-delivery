"""Multi-vendor / archived revision loading through DocumentLock.

The fixtures model two supply agreements shipping a same-named
``shipment.thrift``:

* the root file, the first-level ``route.thrift`` and the shared attachment
  library ``attachments/common.thrift`` are byte-identical between vendors;
* the second-level ``detail/catalog.thrift`` differs by one enum value
  (``Priority.EXPRESS`` is 1 for vendor A, 11 for vendor B);
* a record that omits a substruct therefore picks up a different default
  depending on which batch parsed it;
* ``common.Money`` has no divergent dependency and must keep a single class
  identity across both vendors, while same-looking ``Route``/``Shipment``
  declarations pulled over the changed enum must not be shared.
"""

import json
import shutil
import sys
from io import BytesIO
from pathlib import Path

import pytest

from thriftpy2 import DocumentLock, load
from thriftpy2.parser import parser as parser_mod
from thriftpy2.parser.exc import ThriftParserError
from thriftpy2.thrift import TType

# This environment has no compiled cython transports for its interpreter;
# force the pure-Python fallback before importing the protocol package, whose
# __init__ otherwise eagerly imports the cython transport modules.
import thriftpy2._compat as _compat  # noqa: E402

_compat.CYTHON = False
from thriftpy2.protocol.binary import TBinaryProtocol  # noqa: E402

FIXTURE = Path(__file__).parent / 'multivendor'
VENDOR_A = FIXTURE / 'vendor_a'
VENDOR_B = FIXTURE / 'vendor_b'


def _round_trip(obj):
    """Pure-Python binary round trip over BytesIO.

    The environment ships no compiled cython transports, and building them
    would add interpreter-specific binaries to the tree. The binary protocol
    itself is pure Python and only needs a file-like transport.
    """
    buf = BytesIO()
    obj.write(TBinaryProtocol(buf))
    buf.seek(0)
    rebuilt = obj.__class__()
    rebuilt.read(TBinaryProtocol(buf))
    return rebuilt


def _load_both(name='multi'):
    lock = DocumentLock(name=name)
    mod_a = lock.load(VENDOR_A / 'shipment.thrift')
    mod_b = lock.load(VENDOR_B / 'shipment.thrift')
    return lock, mod_a, mod_b


def _entry_by_name(lock, basename, load_id=0):
    matches = [entry for entry in lock.entries
               if Path(entry.path).name == basename
               and entry.load_id == load_id]
    assert matches, f'{basename} not found in lock entries'
    return matches[0]


def test_identical_inputs_except_second_level_enum():
    # The whole point of the fixture: only the second-level enum differs.
    assert (VENDOR_A / 'shipment.thrift').read_bytes() == \
        (VENDOR_B / 'shipment.thrift').read_bytes()
    assert (VENDOR_A / 'route.thrift').read_bytes() == \
        (VENDOR_B / 'route.thrift').read_bytes()
    assert (VENDOR_A / 'attachments/common.thrift').read_bytes() == \
        (VENDOR_B / 'attachments/common.thrift').read_bytes()
    assert (VENDOR_A / 'detail/catalog.thrift').read_bytes() != \
        (VENDOR_B / 'detail/catalog.thrift').read_bytes()


def test_two_vendors_coexist_with_distinct_types_and_defaults():
    lock, mod_a, mod_b = _load_both()

    # Top-level type names and field numbers are identical ...
    assert mod_a.Shipment.__name__ == mod_b.Shipment.__name__ == 'Shipment'
    assert list(mod_a.Shipment.thrift_spec) == \
        list(mod_b.Shipment.thrift_spec) == [1, 2, 3]
    assert mod_a.route.catalog.Detail.thrift_spec[1][0] == TType.I32
    assert mod_b.route.catalog.Detail.thrift_spec[1][0] == TType.I32

    # ... but they are distinct classes because their dependency chains differ.
    assert mod_a.Shipment is not mod_b.Shipment
    assert mod_a.route.Route is not mod_b.route.Route
    assert mod_a.route.catalog.Detail is not mod_b.route.catalog.Detail
    assert mod_a.route.catalog.Priority is not mod_b.route.catalog.Priority

    # The changed enum value follows each batch's own bytes.
    assert mod_a.route.catalog.Priority.EXPRESS == 1
    assert mod_b.route.catalog.Priority.EXPRESS == 11

    # Defaulted records: a missing substruct picks the batch's own default,
    # never a value left behind by the previously parsed vendor.
    default_a = mod_a.route.catalog.Detail()
    default_b = mod_b.route.catalog.Detail()
    assert default_a.level == mod_a.route.catalog.Priority.EXPRESS == 1
    assert default_b.level == mod_b.route.catalog.Priority.EXPRESS == 11
    assert mod_a.route.Route().detail.level == 1
    assert mod_b.route.Route().detail.level == 11


def test_valued_records_keep_types_ids_and_business_fields():
    lock, mod_a, mod_b = _load_both()

    valued_a = mod_a.Shipment(
        shipment_id=42,
        route=mod_a.route.Route(
            detail=mod_a.route.catalog.Detail(
                level=mod_a.route.catalog.Priority.STANDARD, code=9)),
        money=mod_a.common.Money(currency='EUR', amount=500),
    )
    valued_b = mod_b.Shipment(
        shipment_id=7,
        route=mod_b.route.Route(
            detail=mod_b.route.catalog.Detail(
                level=mod_b.route.catalog.Priority.STANDARD, code=3)),
        money=mod_b.common.Money(currency='JPY', amount=800),
    )

    assert valued_a.shipment_id == 42
    assert valued_b.shipment_id == 7
    assert valued_a.route.detail.code == 9
    assert valued_b.route.detail.code == 3
    assert valued_a.money.currency == 'EUR'
    assert valued_b.money.currency == 'JPY'

    # Business values are carried by each batch's own classes.
    assert isinstance(valued_a, mod_a.Shipment)
    assert isinstance(valued_b, mod_b.Shipment)
    assert not isinstance(valued_a, mod_b.Shipment)
    assert not isinstance(valued_b, mod_a.Shipment)


def test_shared_attachment_library_keeps_single_class_identity():
    lock, mod_a, mod_b = _load_both()

    # common.thrift is a byte-identical leaf with no divergent dependency,
    # so both vendors resolve it to the exact same class. Copying every type
    # into independent classes would break this downstream isinstance check.
    assert mod_a.common.Money is mod_b.common.Money
    money = mod_a.common.Money(currency='USD', amount=12)
    assert isinstance(money, mod_b.common.Money)
    assert isinstance(money, mod_a.common.Money)

    common_a = _entry_by_name(lock, 'common.thrift', load_id=0)
    common_b = _entry_by_name(lock, 'common.thrift', load_id=1)
    assert common_a.closure_hash == common_b.closure_hash
    assert common_b.reused is True

    # Same-named route/shipment files are byte-identical but their closure
    # includes the changed enum, so they must not be shared.
    route_a = _entry_by_name(lock, 'route.thrift', load_id=0)
    route_b = _entry_by_name(lock, 'route.thrift', load_id=1)
    ship_a = _entry_by_name(lock, 'shipment.thrift', load_id=0)
    ship_b = _entry_by_name(lock, 'shipment.thrift', load_id=1)
    assert route_a.content_hash == route_b.content_hash
    assert route_a.closure_hash != route_b.closure_hash
    assert ship_a.content_hash == ship_b.content_hash
    assert ship_a.closure_hash != ship_b.closure_hash
    assert lock.shared_with(lock)  # at least the common module is self-shared


def test_re_reading_a_vendor_returns_its_original_classes():
    lock, mod_a, mod_b = _load_both()
    again_a = lock.load(VENDOR_A / 'shipment.thrift')

    # Re-reading A after B does not rebuild or re-interpret A with B's enum.
    assert again_a is mod_a
    assert again_a.Shipment is mod_a.Shipment
    assert again_a.route.catalog.Detail is mod_a.route.catalog.Detail
    assert again_a.route.Route().detail.level == 1
    assert mod_b.route.Route().detail.level == 11
    assert lock.root_module(0) is mod_a
    assert lock.root_module(1) is mod_b


def test_defaulted_and_valued_records_survive_binary_round_trip():
    lock, mod_a, mod_b = _load_both()

    for mod, express in ((mod_a, 1), (mod_b, 11)):
        defaulted = mod.route.Route()
        rebuilt_default = _round_trip(defaulted)
        assert isinstance(rebuilt_default.detail, mod.route.catalog.Detail)
        assert rebuilt_default.detail.level == express
        assert rebuilt_default.route_id == 100

        valued = mod.Shipment(
            shipment_id=99,
            route=mod.route.Route(
                detail=mod.route.catalog.Detail(level=express, code=5)),
            money=mod.common.Money(currency='GBP', amount=321),
        )
        rebuilt = _round_trip(valued)
        assert isinstance(rebuilt, mod.Shipment)
        assert rebuilt.shipment_id == 99
        assert rebuilt.route.detail.level == express
        assert rebuilt.route.detail.code == 5
        assert rebuilt.money.currency == 'GBP'
        assert isinstance(rebuilt.money, mod_a.common.Money)


def test_manifest_captures_real_include_chain_and_hashes():
    lock, mod_a, mod_b = _load_both()
    manifest = lock.manifest()

    assert manifest['version'] == 1
    assert manifest['name'] == 'multi'
    documents = manifest['documents']
    # Two roots (one per load) plus each root's include tree.
    roots = [doc for doc in documents if doc['included_by'] is None]
    assert len(roots) == 2
    assert all(Path(doc['path']).name == 'shipment.thrift' for doc in roots)

    # The include edges come from the parsed modules, not path guessing.
    edges = {(edge['parent'], edge['child'])
             for edge in manifest['include_edges']}
    ship_hash = mod_a.__thrift_closure_hash__
    route_hash = mod_a.route.__thrift_closure_hash__
    common_hash = mod_a.common.__thrift_closure_hash__
    assert (ship_hash, route_hash) in edges
    assert (ship_hash, common_hash) in edges
    assert (route_hash, mod_a.route.catalog.__thrift_closure_hash__) in edges

    # JSON-serializable and stable.
    encoded = json.dumps(manifest)
    assert json.loads(encoded)['documents'] == documents


def test_manifest_reload_restores_exact_classes(tmp_path):
    lock, mod_a, mod_b = _load_both('reloadable')
    manifest_path = tmp_path / 'manifest.json'
    lock.write_manifest(manifest_path)

    restored = DocumentLock.from_manifest(manifest_path)
    assert restored.root_module(0).Shipment is mod_a.Shipment
    assert restored.root_module(1).Shipment is mod_b.Shipment
    assert restored.root_module(0).common.Money is mod_b.common.Money
    assert restored.root_module(0).route.Route().detail.level == 1
    assert restored.root_module(1).route.Route().detail.level == 11


def test_manifest_reload_rejects_corrected_file_and_accepts_archive(tmp_path):
    # Work on copies so the checked-in fixtures stay pristine.
    work_a = tmp_path / 'vendor_a'
    work_b = tmp_path / 'vendor_b'
    shutil.copytree(VENDOR_A, work_a)
    shutil.copytree(VENDOR_B, work_b)

    lock = DocumentLock(name='archived')
    old_a = lock.load(work_a / 'shipment.thrift')
    lock.load(work_b / 'shipment.thrift')
    old_default = old_a.route.Route().detail.level
    assert old_default == 1
    old_closure = old_a.route.catalog.__thrift_closure_hash__
    manifest_path = tmp_path / 'manifest.json'
    lock.write_manifest(manifest_path)

    # A correction arrives while old batches are already parsed: change the
    # archived vendor A enum value on disk.
    catalog = work_a / 'detail/catalog.thrift'
    corrected = catalog.read_text().replace('EXPRESS = 1,', 'EXPRESS = 99,')
    catalog.write_text(corrected)

    # Already-parsed modules are immutable and keep the dependencies of the
    # moment they were built; the correction cannot reach them.
    assert old_a.route.Route().detail.level == 1
    assert old_a.route.catalog.__thrift_closure_hash__ == old_closure

    # Reloading against the corrected tree must fail loudly rather than
    # silently interpret the locked manifest with new bytes.
    with pytest.raises(ThriftParserError, match='no longer matches'):
        DocumentLock.from_manifest(manifest_path)

    # An archived snapshot with the original bytes reloads the old revision.
    archive = tmp_path / 'archive'
    shutil.copytree(VENDOR_A, archive)
    restored = DocumentLock.from_manifest(
        manifest_path,
        path_resolver=lambda recorded:
            archive / Path(recorded).relative_to(work_a)
            if str(recorded).startswith(str(work_a)) else recorded,
    )
    reloaded_a = restored.root_module(0)
    assert reloaded_a.route.catalog.__thrift_closure_hash__ == old_closure
    assert reloaded_a.Shipment is old_a.Shipment
    assert reloaded_a.route.Route().detail.level == old_default


def test_correction_creates_new_identity_without_touching_old_one(tmp_path):
    work = tmp_path / 'vendor_a'
    shutil.copytree(VENDOR_A, work)

    first_lock = DocumentLock(name='before-correction')
    old = first_lock.load(work / 'shipment.thrift')
    old_ship_hash = old.__thrift_closure_hash__
    old_detail_cls = old.route.catalog.Detail

    catalog = work / 'detail/catalog.thrift'
    catalog.write_text(
        catalog.read_text().replace('EXPRESS = 1,', 'EXPRESS = 41,'))

    second_lock = DocumentLock(name='after-correction')
    new = second_lock.load(work / 'shipment.thrift')

    # New bytes => new closure identity and new classes; old ones survive.
    assert new.__thrift_closure_hash__ != old_ship_hash
    assert new.Shipment is not old.Shipment
    assert new.route.catalog.Detail is not old_detail_cls
    assert new.route.catalog.Priority.EXPRESS == 41
    assert old.route.catalog.Priority.EXPRESS == 1
    assert old.route.Route().detail.level == 1
    assert new.route.Route().detail.level == 41


def test_locks_do_not_touch_sys_modules_or_name_cache():
    before = set(sys.modules)
    name_cache_before = dict(parser_mod._thrift_cache)

    lock = DocumentLock(name='isolated')
    locked = lock.load(VENDOR_A / 'shipment.thrift')

    # Locks live entirely in the content-addressed cache.
    assert set(sys.modules) == before
    assert parser_mod._thrift_cache == name_cache_before
    assert locked.__thrift_closure_hash__ in parser_mod._thrift_content_cache


def test_regular_load_entry_point_keeps_name_cache_behaviour():
    # The conventional single-protocol entry is unchanged: same name returns
    # the same module, and it stays independent of document-lock modules.
    one = load(VENDOR_A / 'shipment.thrift',
               module_name='legacy_shipment_thrift')
    two = load(VENDOR_A / 'shipment.thrift',
               module_name='legacy_shipment_thrift')
    assert one is two
    assert sys.modules['legacy_shipment_thrift'] is one

    lock = DocumentLock(name='beside-legacy')
    locked = lock.load(VENDOR_A / 'shipment.thrift')
    assert locked is not one
    assert locked.Shipment is not one.Shipment


def test_approved_external_include_dir_is_persisted_and_reloaded(tmp_path):
    external = FIXTURE / 'external_lib'
    lock = DocumentLock(name='external-refs')
    root = lock.load(VENDOR_A / 'external_root.thrift',
                     include_dirs=[external])

    # The external reference resolves through the approved include dir.
    assert root.extra.ExternalNote().note == 'external'
    root_entry = lock.roots[0]
    assert [Path(d) for d in root_entry.include_dirs] == [external]
    extra_entry = next(entry for entry in lock.entries
                       if Path(entry.path).name == 'extra.thrift')
    assert extra_entry.included_by == root_entry.closure_hash

    manifest_path = tmp_path / 'manifest.json'
    lock.write_manifest(manifest_path)
    restored = DocumentLock.from_manifest(manifest_path)
    restored_root = restored.root_module(0)
    assert restored_root.extra.ExternalNote is root.extra.ExternalNote
    assert restored_root.ExternalShipment.thrift_spec[1][2] is \
        restored_root.extra.ExternalNote
    shipment = restored_root.ExternalShipment(
        note=restored_root.extra.ExternalNote())
    assert shipment.note.note == 'external'


def test_concurrent_loads_keep_distinct_roots_and_consistent_manifest():
    import threading

    lock = DocumentLock(name='concurrent')
    roots = {}
    errors = []

    def worker(vendor, key):
        try:
            roots[key] = lock.load(vendor / 'shipment.thrift')
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(VENDOR_A, 'a')),
        threading.Thread(target=worker, args=(VENDOR_B, 'b')),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(lock.roots) == 2
    load_ids = sorted(entry.load_id for entry in lock.roots)
    assert load_ids == [0, 1]
    assert roots['a'] is not roots['b']
    # Both roots reach the shared attachment class.
    assert roots['a'].common.Money is roots['b'].common.Money
    # The manifest remains well formed after interleaved loads.
    assert DocumentLock.from_manifest(lock.manifest()).roots and True

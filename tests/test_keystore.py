import sqlite3
import time
import tracemalloc

import pytest

from normality import normalize
from normality.constants import UNICODE_CATEGORIES
from normality.keystore import (
    KeyStore,
    KeyStoreError,
    RevisionConflictError,
)


@pytest.fixture()
def rules():
    return dict(UNICODE_CATEGORIES)


@pytest.fixture()
def store(tmp_path, rules):
    store = KeyStore.create(tmp_path / "keys.db", rules)
    yield store
    store.close()


def test_generate_and_lookup_real_unicode(store):
    originals = [
        "Škoda Auto",
        "Müller",
        "Привет Мир",
        "مُرحبا",
        "北京 公司",
        "Wide　Space",
        "  Many\t\tSpaces  ",
        "!!!",
    ]
    version = store.generate(originals)
    assert version == 1
    assert store.confirmed_version == 1
    for original in originals:
        expected = normalize(original, replace_categories=UNICODE_CATEGORIES)
        assert store.lookup(original) == expected
    # Real transforms: diacritics, arabic harakat and whitespace are gone.
    assert store.lookup("Škoda Auto") == "skoda auto"
    assert store.lookup("مُرحبا") == "مرحبا"
    assert store.lookup("  Many\t\tSpaces  ") == "many spaces"
    # Punctuation-only input normalizes to nothing.
    assert store.lookup("!!!") is None
    with pytest.raises(KeyError):
        store.lookup("not in the store")


def test_keys_are_persisted(tmp_path, rules):
    path = tmp_path / "keys.db"
    store = KeyStore.create(path, rules)
    store.generate(["Müller", "a🚀b"])
    store.close()
    assert path.exists()
    reopened = KeyStore(path)
    assert reopened.lookup("Müller") == "muller"
    assert reopened.lookup("a🚀b") == "a b"
    reopened.close()


def test_collisions_remain_retrievable_by_original(store):
    colliding = ["Müller", "Muller", "MÜLLER"]
    store.generate(colliding + ["Mueller"])
    for original in colliding:
        assert store.lookup(original) == "muller"
    assert store.lookup("Mueller") == "mueller"
    assert sorted(store.find_originals("muller")) == sorted(colliding)
    assert store.find_originals("nobody") == []


def test_draft_revision_is_isolated(store, rules):
    store.generate(["a🚀b", "plain"])
    revision = store.begin_revision()
    revision.set("So", None)
    # Editing the draft changes neither the confirmed rules nor reads.
    assert store.rules() == rules
    assert revision.rules["So"] is None
    assert store.lookup("a🚀b") == "a b"
    result = revision.commit()
    assert result.version == 2
    assert store.confirmed_version == 2
    assert store.rules()["So"] is None
    assert store.lookup("a🚀b") == "ab"
    # The historical version still reads with the old rules.
    view = store.at_version(1)
    assert view.rules()["So"] == " "
    assert view.lookup("a🚀b") == "a b"


def test_partial_revision_returns_actual_changes(store):
    store.generate(["beta!gamma", "beta!", "gamma", "delta"])
    revision = store.begin_revision()
    revision.set("Po", None)
    result = revision.commit()
    # "beta!" contains a changed-category char but its value is unchanged;
    # only actual value changes are returned.
    assert [(c.original, c.old_key, c.new_key) for c in result.changes] == [
        ("beta!gamma", "beta gamma", "betagamma")
    ]
    assert store.lookup("beta!gamma") == "betagamma"
    assert store.lookup("beta!") == "beta"
    assert store.at_version(1).lookup("beta!gamma") == "beta gamma"


def test_history_survives_revert(store, rules):
    store.generate(["beta!gamma", "plain"])
    revision = store.begin_revision()
    revision.set("Po", None)
    revision.commit()
    # Revert to the historical standard.
    revert = store.begin_revision(base_version=1)
    assert revert.rules == rules
    result = revert.commit()
    assert result.version == 3
    assert store.rules() == rules
    assert store.lookup("beta!gamma") == "beta gamma"
    # Even though v1 and v3 display the same key, the history still shows
    # which originals were affected by the interim version.
    history = store.history("beta!gamma")
    assert [(h.version, h.old_key, h.new_key) for h in history] == [
        (2, "beta gamma", "betagamma"),
        (3, "betagamma", "beta gamma"),
    ]
    assert [c.original for c in store.version_changes(2)] == ["beta!gamma"]
    assert store.history("plain") == []


def test_noop_revision_creates_empty_version(store):
    store.generate(["alpha!"])
    revision = store.begin_revision()
    revision.set("Po", " ")  # same effective replacement as before
    result = revision.commit()
    assert result.version == 2
    assert result.changes == []
    assert store.lookup("alpha!") == "alpha"
    assert store.verify()


def test_failed_generate_keeps_committed_and_resumes(tmp_path, rules):
    path = tmp_path / "keys.db"
    store = KeyStore.create(path, rules)
    originals = [f"Name {i}" for i in range(10_000)]

    class Boom(Exception):
        pass

    calls = 0

    def flaky(version, done):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise Boom

    with pytest.raises(Boom):
        store.generate(originals, chunk_size=1_000, on_chunk=flaky)
    # Results committed before the failure are on disk.
    probe = sqlite3.connect(str(path))
    count = probe.execute("SELECT COUNT(*) FROM nkeys").fetchone()[0]
    probe.close()
    assert count == 2_000
    # Re-running with the same originals resumes and completes.
    version = store.generate(originals, chunk_size=1_000)
    assert version == 1
    assert store.confirmed_version == 1
    for original in originals[:50] + originals[-50:]:
        assert store.lookup(original) == normalize(
            original, replace_categories=UNICODE_CATEGORIES
        )
    assert store.verify()
    store.close()


def test_failed_revision_preserves_committed_results(tmp_path, rules):
    path = tmp_path / "keys.db"
    store = KeyStore.create(path, rules)
    originals = [f"na★me{i}" for i in range(5_000)]
    store.generate(originals)
    revision = store.begin_revision()
    revision.set("So", None)

    class Boom(Exception):
        pass

    calls = 0

    def flaky(version, done):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise Boom

    with pytest.raises(Boom):
        revision.commit(chunk_size=500, on_chunk=flaky)
    # The confirmed state is untouched by the failed batch.
    assert store.confirmed_version == 1
    assert store.lookup("na★me1") == "na me1"
    # Chunks committed before the failure survived.
    probe = sqlite3.connect(str(path))
    count = probe.execute("SELECT COUNT(*) FROM nkeys WHERE version = 2").fetchone()[0]
    probe.close()
    assert count > 0
    store.close()
    # After re-opening, the interrupted batch can be resumed.
    reopened = KeyStore(path)
    result = reopened.resume(chunk_size=500)
    assert result.version == 2
    assert len(result.changes) == 5_000
    assert reopened.confirmed_version == 2
    assert reopened.lookup("na★me1") == "name1"
    assert reopened.at_version(1).lookup("na★me1") == "na me1"
    assert reopened.verify()
    reopened.close()


def test_resume_without_incomplete_batch_fails(store):
    store.generate(["alpha"])
    with pytest.raises(KeyStoreError):
        store.resume()


def test_conflicting_revision_is_rejected(store):
    store.generate([f"na★me{i}" for i in range(1_000)])
    revision = store.begin_revision()
    revision.set("So", None)

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        revision.commit(chunk_size=100, on_chunk=lambda v, d: (_ for _ in ()).throw(Boom()))
    other = store.begin_revision()
    other.set("Po", None)
    with pytest.raises(RevisionConflictError):
        other.commit()
    store.abort()
    # After aborting, the incomplete batch is gone and new revisions work.
    assert store.confirmed_version == 1
    result = other.commit()
    assert result.version == 3
    assert store.verify()


def test_reopen_verifies_history(tmp_path, rules):
    path = tmp_path / "keys.db"
    store = KeyStore.create(path, rules)
    store.generate(["beta!gamma", "a🚀b", "plain"])
    revision = store.begin_revision()
    revision.set("So", None)
    revision.commit()
    store.close()
    reopened = KeyStore(path)
    assert reopened.verify()
    assert [h.version for h in reopened.history("a🚀b")] == [2]
    assert reopened.at_version(1).lookup("a🚀b") == "a b"
    # Tampering with a persisted key is detected.
    probe = sqlite3.connect(str(path))
    probe.execute("UPDATE nkeys SET nkey = 'forged' WHERE version = 1 AND nkey = 'a b'")
    probe.commit()
    probe.close()
    assert not reopened.verify()
    reopened.close()


def test_concurrent_readers_get_their_own_versions(tmp_path, rules):
    path = tmp_path / "keys.db"
    writer = KeyStore.create(path, rules)
    writer.generate(["a🚀b", "beta!gamma"])
    reader = KeyStore(path)
    reader_view = reader.at_version(1)
    revision = writer.begin_revision()
    revision.set("So", None)

    # While the new batch is being committed chunk by chunk, readers of
    # the previous version still get their own consistent results.
    def check_isolation(version, done):
        assert writer.confirmed_version == 1
        assert reader_view.lookup("a🚀b") == "a b"

    revision.commit(chunk_size=1, on_chunk=check_isolation)
    assert writer.confirmed_version == 2
    # The pinned reader keeps its version; fresh readers see the new one.
    assert reader_view.lookup("a🚀b") == "a b"
    assert reader.lookup("a🚀b") == "ab"
    assert writer.lookup("a🚀b") == "ab"
    reader.close()
    writer.close()


def test_validation_errors(tmp_path, rules):
    with pytest.raises(FileExistsError):
        KeyStore.create(tmp_path, rules)  # existing directory
    store = KeyStore.create(tmp_path / "keys.db", rules)
    store.generate(["alpha"])
    with pytest.raises(KeyStoreError):
        store.generate(["beta"])
    revision = store.begin_revision()
    with pytest.raises(ValueError):
        revision.set("XX", None)
    with pytest.raises(ValueError):
        revision.keep("XX")
    with pytest.raises(KeyStoreError):
        store.at_version(99)
    with pytest.raises(KeyError):
        store.history("ghost")
    with pytest.raises(FileNotFoundError):
        KeyStore(tmp_path / "missing.db")
    store.close()


def test_rules_cache_isolation_across_stores(tmp_path):
    # Many stores with different rules in one process must not leak
    # normality's id-keyed translate table cache into each other.
    import gc

    for i in range(20):
        rules = dict(UNICODE_CATEGORIES)
        rules["So"] = None if i % 2 else " "
        store = KeyStore.create(tmp_path / f"k{i}.db", rules)
        store.generate(["a🚀b"])
        assert store.lookup("a🚀b") == ("ab" if i % 2 else "a b")
        store.close()
        del store
        gc.collect()


def test_duplicate_originals_in_batch(store):
    store.generate(["dup", "dup", "other", "dup"])
    assert store.lookup("dup") == "dup"
    assert store.lookup("other") == "other"
    assert store.verify()


def test_empty_and_none_keys(store):
    store.generate(["", "  ", "!!!", "real"])
    assert store.lookup("") is None
    assert store.lookup("!!!") is None
    assert sorted(store.find_originals(None)) == ["", "  ", "!!!"]


def test_partial_recompute_performance(tmp_path, rules):
    # One million originals, a revision touching a single character
    # category: recompute must stay under 40% of full generation time and
    # under 64 MiB of extra peak memory.
    originals = [
        (f"Na★me {i} Example" if i % 50 == 0 else f"Name {i} Example")
        for i in range(1_000_000)
    ]
    store = KeyStore.create(tmp_path / "keys.db", rules)
    start = time.perf_counter()
    store.generate(originals)
    full_time = time.perf_counter() - start

    revision = store.begin_revision()
    revision.set("So", None)
    tracemalloc.start()
    start = time.perf_counter()
    result = revision.commit()
    recompute_time = time.perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert len(result.changes) == 20_000
    assert recompute_time < 0.4 * full_time
    assert peak < 64 * 1024 * 1024
    assert store.lookup("Na★me 0 Example") == "name 0 example"
    assert store.at_version(1).lookup("Na★me 0 Example") == "na me 0 example"
    store.close()

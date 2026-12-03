"""Tests for the opt-in in-process shared read credential entry point.

These exercise the POSIX-only shared reader path: several in-process callers
acquire independent credentials on the same real lock-file inode (including
through hard links), and the process's OS shared lock survives until the
last credential is released. A real independent writer process must not be
able to take the lock while any in-process hold remains, and a same-process
writer attempt must not silently replace the shared lock.
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

import pytest

from fasteners.process_lock import (
    InterProcessReaderWriterLock as ReaderWriterLock,
)

POSIX_ONLY = pytest.mark.skipif(
    os.name != 'posix',
    reason='shared read credentials are POSIX only')


@pytest.fixture()
def index_dir():
    directory = tempfile.mkdtemp()
    yield Path(directory)


def _hardlinked_index(index_dir):
    """One real index file plus a hard link resolving to the same inode."""
    primary = index_dir / 'index.lock'
    primary.write_text('')
    link = index_dir / 'index.lock.hardlink'
    os.link(str(primary), str(link))
    assert os.stat(str(primary)).st_ino == os.stat(str(link)).st_ino
    return str(primary), str(link)


_EXTERNAL_WRITE_BODY = """
import sys
sys.path.insert(0, {root!r})
from fasteners.process_lock import InterProcessReaderWriterLock

lock = InterProcessReaderWriterLock(sys.argv[1])
gotten = lock.acquire_write_lock(blocking=False)
print('granted' if gotten else 'denied')
if gotten:
    lock.release_write_lock()
"""

_EXTERNAL_WRITE_OTHER_BODY = """
import sys
sys.path.insert(0, {root!r})
from fasteners.process_lock import InterProcessReaderWriterLock

other = InterProcessReaderWriterLock(sys.argv[2])
gotten_other = other.acquire_write_lock(blocking=False)
if gotten_other:
    other.release_write_lock()
primary = InterProcessReaderWriterLock(sys.argv[1])
gotten = primary.acquire_write_lock(blocking=False)
if gotten:
    primary.release_write_lock()
print(('other-granted ' if gotten_other else 'other-denied ') +
      ('primary-granted' if gotten else 'primary-denied'))
"""

_VERSION_SWAP_BODY = """
import sys
sys.path.insert(0, {root!r})
from fasteners.process_lock import InterProcessReaderWriterLock

lock = InterProcessReaderWriterLock(sys.argv[1])
gotten = lock.acquire_write_lock(blocking=False)
if not gotten:
    print('denied')
else:
    with open(sys.argv[2], 'w') as f:
        f.write(sys.argv[3])
    lock.release_write_lock()
    print('swapped')
"""


def _run_external(index_dir, body, *paths):
    """Run a real independent writer process and return its verdict."""
    script = index_dir / 'external_actor.py'
    root = str(Path(__file__).resolve().parents[1])
    script.write_text(body.format(root=root))
    result = subprocess.run(
        [sys.executable, str(script)] + list(paths),
        capture_output=True, timeout=10, check=True)
    return result.stdout.decode().strip()


@POSIX_ONLY
def test_two_credentials_via_two_hardlinked_paths(index_dir):
    primary, link = _hardlinked_index(index_dir)
    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)

    assert cred_a
    assert cred_b
    assert cred_a.sequence != cred_b.sequence
    assert cred_a.inode == cred_b.inode
    assert cred_a.path != cred_b.path

    cred_a.release()
    cred_b.release()


@POSIX_ONLY
def test_receipts_for_first_last_and_repeated_close(index_dir):
    primary, link = _hardlinked_index(index_dir)
    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)

    receipt_a = cred_a.release()
    assert receipt_a.released is True
    assert receipt_a.last is False
    assert receipt_a.remaining == 1
    assert receipt_a.status == 'reader-released'

    receipt_a_again = cred_a.close()
    assert receipt_a_again.released is False
    assert receipt_a_again.already_released is True
    assert receipt_a_again.remaining == 1

    receipt_b = cred_b.release()
    assert receipt_b.released is True
    assert receipt_b.last is True
    assert receipt_b.remaining == 0
    assert receipt_b.status == 'last-reader-released'


@POSIX_ONLY
def test_external_writer_blocked_until_last_shared_reader(index_dir):
    primary, link = _hardlinked_index(index_dir)

    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)
    assert cred_a and cred_b

    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'

    assert cred_a.release().last is False
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'

    # Re-closing the already-released first credential changes nothing: the
    # still-held second credential keeps the external writer out.
    assert cred_a.close().released is False
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'

    assert cred_b.release().last is True
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'granted'


@POSIX_ONLY
def test_local_write_denied_while_shared_read_held(index_dir):
    primary, link = _hardlinked_index(index_dir)
    writer = ReaderWriterLock(primary)
    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)

    assert writer.acquire_write_lock(blocking=False) is False
    assert writer.last_write_attempt.acquired is False
    assert writer.last_write_attempt.reason == 'shared-read-held'

    cred_a.release()
    assert writer.acquire_write_lock(blocking=False) is False
    assert writer.last_write_attempt.reason == 'shared-read-held'

    cred_b.release()
    assert writer.acquire_write_lock(blocking=False) is True
    assert writer.last_write_attempt.reason == 'acquired'
    writer.release_write_lock()


@POSIX_ONLY
def test_other_inode_is_independent(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    other = index_dir / 'other-index.lock'
    other.write_text('')

    cred = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    assert cred
    assert _run_external(index_dir, _EXTERNAL_WRITE_OTHER_BODY,
                         primary, str(other)) == \
        'other-granted primary-denied'

    # A same-process writer on the other inode proceeds, and leaves the
    # primary inode's shared hold intact.
    writer = ReaderWriterLock(str(other))
    assert writer.acquire_write_lock(blocking=False) is True
    writer.release_write_lock()
    assert _run_external(index_dir, _EXTERNAL_WRITE_OTHER_BODY,
                         primary, str(other)) == \
        'other-granted primary-denied'

    cred.release()


@POSIX_ONLY
def test_existing_single_holder_usage_still_works(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    lock = ReaderWriterLock(primary)
    assert lock.acquire_read_lock(blocking=False) is True
    lock.release_read_lock()
    assert lock.acquire_write_lock(blocking=False) is True
    lock.release_write_lock()


@POSIX_ONLY
def test_shared_read_denied_during_local_writer(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    writer = ReaderWriterLock(primary)
    assert writer.acquire_write_lock(blocking=False) is True
    denial = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    assert denial is not None
    assert not denial
    assert denial.reason == 'shared-read-denied'
    writer.release_write_lock()


@POSIX_ONLY
def test_shared_read_context_manager(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    lock = ReaderWriterLock(primary)
    with lock.shared_read_lock() as cred:
        assert cred
        receipt = cred.release()
        assert receipt.last is True
    assert not cred


@POSIX_ONLY
def test_shared_read_created_file_then_external_writer(index_dir):
    primary = str(index_dir / 'fresh-index.lock')
    assert not os.path.exists(primary)
    cred = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    assert cred
    assert os.path.exists(primary)
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'
    cred.release()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'granted'


@POSIX_ONLY
def test_shared_read_after_local_writer_created_file(index_dir):
    primary = str(index_dir / 'fresh-index.lock')
    writer = ReaderWriterLock(primary)
    assert writer.acquire_write_lock(blocking=False) is True
    writer.release_write_lock()

    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    assert cred_a and cred_b
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'
    cred_a.release()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'
    cred_b.release()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'granted'


@POSIX_ONLY
def test_external_writer_can_swap_version_after_last_reader(index_dir):
    primary, link = _hardlinked_index(index_dir)
    version = index_dir / 'index.version'
    version.write_text('v1')

    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)
    assert cred_a and cred_b

    swap_denied = _run_external(index_dir, _VERSION_SWAP_BODY, primary,
                                str(version), 'v2')
    assert swap_denied == 'denied'
    assert version.read_text() == 'v1'

    receipt_a = cred_a.release()
    assert receipt_a.last is False
    assert _run_external(index_dir, _VERSION_SWAP_BODY, primary,
                         str(version), 'v2') == 'denied'
    assert version.read_text() == 'v1'

    # Exactly at the final release the independent writer may enter and
    # publish the new version.
    receipt_b = cred_b.release()
    assert receipt_b.last is True
    assert _run_external(index_dir, _VERSION_SWAP_BODY, primary,
                         str(version), 'v2') == 'swapped'
    assert version.read_text() == 'v2'


@POSIX_ONLY
def test_blocking_local_write_waits_for_last_reader(index_dir):
    primary, link = _hardlinked_index(index_dir)
    writer = ReaderWriterLock(primary)
    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(link).acquire_shared_read(blocking=False)
    assert cred_a and cred_b

    result = {}

    def attempt():
        result['gotten'] = writer.acquire_write_lock(
            delay=0.001, max_delay=0.005, timeout=10)

    thread = threading.Thread(target=attempt)
    thread.start()
    # The writer must not have gotten the lock while readers still hold.
    assert thread.is_alive()
    assert not result.get('gotten')

    cred_a.release()
    assert thread.is_alive()

    cred_b.release()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert result.get('gotten') is True
    writer.release_write_lock()


@POSIX_ONLY
def test_denied_local_write_does_not_disturb_guard(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    cred_a = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    cred_b = ReaderWriterLock(primary).acquire_shared_read(blocking=False)
    assert cred_a and cred_b

    writer = ReaderWriterLock(primary)
    assert writer.acquire_write_lock(blocking=False) is False
    # External POSIX writer is still excluded after the failed local attempt.
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'

    cred_a.release()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'
    cred_b.release()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'granted'


@POSIX_ONLY
def test_second_local_writer_reports_local_writer_held(index_dir):
    primary, _link = _hardlinked_index(index_dir)
    first = ReaderWriterLock(primary)
    assert first.acquire_write_lock(blocking=False) is True
    second = ReaderWriterLock(primary)
    assert second.acquire_write_lock(blocking=False) is False
    assert second.last_write_attempt.reason == 'local-writer-held'
    # Releasing a never-granted writer must not disturb the real holder.
    second.release_write_lock()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'denied'
    first.release_write_lock()
    assert _run_external(index_dir, _EXTERNAL_WRITE_BODY, primary) == 'granted'

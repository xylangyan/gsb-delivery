import datetime
import os
import threading
from pathlib import Path

import pytest

import loguru
from loguru import logger
from loguru._file_sink import ByteRotation, ByteRotationError

BOM_UTF8 = b"\xef\xbb\xbf"


def test_byte_rotation_bom_failure_retry_oversized_and_boundary(freeze_time, tmp_path):
    """Exercise the GSB-59988 BOM scenario with failure, retry and oversized record."""
    path = tmp_path / "volume.log"
    compressed = []

    def compression_callback(old_path):
        compressed.append((str(old_path), Path(old_path).read_bytes()))

    policy = ByteRotation(10, date="daily")

    fail_state = {"armed": False}

    def flaky_opener(filepath, flags, mode=0o777):
        if fail_state["armed"]:
            fail_state["armed"] = False
            raise OSError("simulated failure while creating new volume")
        return os.open(filepath, flags, mode)

    with freeze_time("2020-01-01 00:00:00") as frozen:
        handler_id = logger.add(
            path,
            format="{message}",
            encoding="utf-8-sig",
            rotation=policy,
            compression=compression_callback,
            opener=flaky_opener,
            catch=False,
        )

        logger.info("abcd")
        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"
        assert path.stat().st_size == 8
        assert policy._volume_bytes == 8

        frozen.move_to("2020-01-02 00:00:00")

        # The first record of the new cycle is "甲\n" (4 UTF-8 bytes); the old
        # volume would reach 8 + 4 = 12 > 10 and the daily boundary is due too.
        fail_state["armed"] = True
        with pytest.raises(OSError, match="simulated failure while creating new volume"):
            logger.info("甲")

        # The failed attempt must not touch the valid old volume or its callbacks,
        # and the date cursor must stay on the same new-cycle boundary.
        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"
        assert path.stat().st_size == 8
        assert compressed == []
        assert policy.rotation_count == 0
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 2, 0, 0)
        assert policy._volume_bytes == 8

        # Resend the same record in the same cycle: exactly one successful switch.
        logger.info("甲")

        assert policy.rotation_count == 1
        assert len(compressed) == 1
        archive_path, archive_bytes = compressed[0]
        assert archive_bytes == BOM_UTF8 + b"abcd\n"
        assert path.read_bytes() == BOM_UTF8 + "甲\n".encode("utf-8")
        assert path.stat().st_size == 7
        assert policy._volume_bytes == 7
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 3, 0, 0)

        # An oversized record inserted before the two final records is rejected:
        # it must not rotate, write, compress, or move the date boundary.
        with pytest.raises(ByteRotationError):
            logger.info("z" * 16)
        assert policy.rotation_count == 1
        assert len(compressed) == 1
        assert path.read_bytes() == BOM_UTF8 + "甲\n".encode("utf-8")
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 3, 0, 0)

        # "b\n" -> 9 bytes, bare LF -> 10 bytes: the hard cap is reached but the
        # strict comparison (>) does not rotate, and the date stays on 2020-01-03.
        logger.info("b")
        logger.info("")

        expected_final = BOM_UTF8 + "甲\nb\n\n".encode("utf-8")
        assert path.read_bytes() == expected_final
        assert path.stat().st_size == 10
        assert policy._volume_bytes == 10
        assert policy.rotation_count == 1
        assert len(compressed) == 1
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 3, 0, 0)

        logger.remove(handler_id)

    archives = [item for item in tmp_path.iterdir() if item != path]
    assert len(archives) == 1
    assert archives[0].read_bytes() == BOM_UTF8 + b"abcd\n"
    assert os.path.basename(archive_path) == archives[0].name


def test_byte_rotation_no_bom_two_queued_producers_in_sink_order(
    freeze_time, tmp_path, capsys
):
    """Verify no-BOM queued byte rotation against actual sink order and callback counts."""
    path = tmp_path / "queued.log"
    compressed = []

    def compression_callback(old_path):
        with open(old_path, "rb") as handle:
            compressed.append((str(old_path), handle.read()))

    policy = ByteRotation(12, date="daily")

    # Record the exact order in which the single sink writer sees records and
    # committed rotations, without adding instrumentation to the library class.
    sink_order = []
    original_commit_rotation = policy.commit_rotation
    original_account_record = policy.account_record

    def recording_commit_rotation(message):
        sink_order.append(("rotate",))
        return original_commit_rotation(message)

    def recording_account_record(message, record_bytes):
        sink_order.append(("write", str(message), record_bytes))
        return original_account_record(message, record_bytes)

    policy.commit_rotation = recording_commit_rotation
    policy.account_record = recording_account_record

    def time_patcher(record):
        when = record["extra"].get("when")
        if when is not None:
            record["time"] = when

    patched_logger = logger.patch(time_patcher)

    with freeze_time("2020-01-01 00:00:00"):
        handler_id = logger.add(
            path,
            format="{message}",
            encoding="utf-8",
            rotation=policy,
            compression=compression_callback,
            enqueue=True,
            catch=True,
        )

        # Prime the initial volume at the frozen creation day so the date anchor
        # matches the ordinary daily rotation policy.
        logger.info("prime")
        logger.complete()

        utc = datetime.timezone.utc

        def day(day_offset, hour=12):
            return datetime.datetime(2020, 1, day_offset, hour, 0, 0, tzinfo=utc)

        producer_a_script = [
            ("aaaa", day(2)),   # 5 record bytes, new cycle
            ("BBBBBB", day(1)),  # out-of-sync earlier time
            ("甲", day(5)),       # multibyte + far future date jump
            ("cccc", day(3)),    # out-of-sync again
            ("dd", day(7)),
        ]
        producer_b_script = [
            ("eeeeee", day(2)),
            ("乙乙", day(2)),    # 6 UTF-8 bytes payload
            ("ffff", day(3)),
            ("gggggggg", day(5)),
            ("h", day(9)),
        ]

        seen_producers = []
        thread_errors = []
        barrier = threading.Barrier(2)

        def producer(name, script):
            try:
                barrier.wait(timeout=10)
                for text, when in script:
                    patched_logger.bind(when=when).info(text)
                seen_producers.append(name)
            except BaseException as error:  # pragma: no cover - reported below
                thread_errors.append(error)

        thread_a = threading.Thread(target=producer, args=("A", producer_a_script))
        thread_b = threading.Thread(target=producer, args=("B", producer_b_script))
        thread_a.start()
        thread_b.start()
        thread_a.join(timeout=30)
        thread_b.join(timeout=30)

        assert thread_errors == []
        assert set(seen_producers) == {"A", "B"}

        logger.complete()
        logger.remove(handler_id)

    out, err = capsys.readouterr()
    assert out == ""
    assert "Logging error in Loguru Handler" not in err

    # Replay the exact sink-received order: rotate markers delimit volumes and
    # write entries carry the exact formatted records and byte counts.
    groups = [[]]
    total_record_bytes = 0
    for entry in sink_order:
        if entry[0] == "rotate":
            groups.append([])
        else:
            _kind, message, record_bytes = entry
            groups[-1].append(message)
            total_record_bytes += record_bytes

    expected_volumes = ["".join(group).encode("utf-8") for group in groups]
    rotation_count = policy.rotation_count

    assert rotation_count == len(compressed)
    assert len(expected_volumes) == rotation_count + 1
    assert len(list(tmp_path.iterdir())) == rotation_count + 1

    for index, (callback_path, archive_bytes) in enumerate(compressed):
        assert archive_bytes == expected_volumes[index]
        assert os.path.exists(callback_path)

    assert path.read_bytes() == expected_volumes[-1]

    assert sum(len(volume) for volume in expected_volumes) == total_record_bytes
    assert all(len(volume) <= 12 for volume in expected_volumes)

    # Every producer payload reached the sink in some volume.
    all_bytes = b"".join(expected_volumes)
    for text, _ in producer_a_script + producer_b_script:
        assert text.encode("utf-8") + b"\n" in all_bytes

    # The date policy advanced through the out-of-order scripted times using the
    # original ctime-anchored stepping rather than a naive last-seen-day check.
    assert policy._date_rotation._limit is not None
    assert policy._date_rotation._limit >= datetime.datetime(2020, 1, 9, 0, 0)


def test_byte_rotation_keyword_combo_failure_retry(freeze_time, tmp_path):
    """Verify the byte_rotation keyword composes with date rotation and retry semantics."""
    path = tmp_path / "keyword_combo.log"
    compressed = []
    fail_state = {"armed": False}

    def flaky_opener(filepath, flags, mode=0o777):
        if fail_state["armed"]:
            fail_state["armed"] = False
            raise OSError("simulated new-volume creation failure")
        return os.open(filepath, flags, mode)

    with freeze_time("2020-01-01 00:00:00") as frozen:
        handler_id = logger.add(
            path,
            format="{message}",
            encoding="utf-8-sig",
            rotation="daily",
            byte_rotation=10,
            compression=lambda old_path: compressed.append(Path(old_path).read_bytes()),
            opener=flaky_opener,
            catch=False,
        )

        policy = logger._core.handlers[handler_id]._sink._byte_policy
        assert isinstance(policy, ByteRotation)

        logger.info("abcd")
        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"

        frozen.move_to("2020-01-02 00:00:00")

        fail_state["armed"] = True
        with pytest.raises(OSError, match="simulated new-volume creation failure"):
            logger.info("甲")

        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"
        assert compressed == []
        assert policy.rotation_count == 0

        logger.info("甲")

        assert policy.rotation_count == 1
        assert len(compressed) == 1
        assert compressed[0] == BOM_UTF8 + b"abcd\n"
        new_volume = BOM_UTF8 + "甲\n".encode("utf-8")
        assert new_volume == b"\xef\xbb\xbf\xe7\x94\xb2\n"
        assert path.read_bytes() == new_volume
        logger.remove(handler_id)


def test_byte_rotation_keyword_entry_and_public_aliases(tmp_path):
    assert loguru.ByteRotation is ByteRotation
    assert loguru.ByteSizeRotation is ByteRotation
    assert loguru.ByteAccurateRotation is ByteRotation
    assert loguru.Utf8ByteRotation is ByteRotation
    assert loguru.ActualByteRotation is ByteRotation
    assert isinstance(loguru.create_byte_rotation(8), ByteRotation)

    path = tmp_path / "keyword.log"
    handler_id = logger.add(
        path,
        format="{message}",
        encoding="utf-8",
        rotation="daily",
        byte_rotation=8,
        catch=False,
    )

    logger.info("甲")
    logger.info("甲乙")
    logger.remove(handler_id)

    assert path.read_bytes() == "甲乙\n".encode("utf-8")
    other_files = [item for item in tmp_path.iterdir() if item != path]
    assert len(other_files) == 1
    assert other_files[0].read_bytes() == "甲\n".encode("utf-8")


def test_byte_rotation_oversized_record_never_evicts_current_volume(tmp_path):
    path = tmp_path / "oversized.log"
    compression_calls = []
    policy = ByteRotation(5, date=None)

    handler_id = logger.add(
        path,
        format="{message}",
        encoding="utf-8",
        rotation=policy,
        compression=lambda old_path: compression_calls.append(old_path),
        catch=False,
    )

    logger.info("ab")
    assert path.read_bytes() == b"ab\n"

    with pytest.raises(ByteRotationError):
        logger.info("abcdefgh")

    assert path.read_bytes() == b"ab\n"
    assert compression_calls == []
    assert policy.rotation_count == 0

    logger.info("c")
    assert path.read_bytes() == b"ab\nc\n"
    logger.remove(handler_id)
    assert compression_calls == []


def test_byte_rotation_caught_failure_retry(freeze_time, tmp_path, capsys):
    """Verify catch=True intercepts the failed switch and the resend rotates once."""
    path = tmp_path / "caught.log"

    compressed = []
    policy = ByteRotation(10, date="daily")
    fail_state = {"armed": False}

    def flaky_opener(filepath, flags, mode=0o777):
        if fail_state["armed"]:
            fail_state["armed"] = False
            raise OSError("simulated new-volume creation failure")
        return os.open(filepath, flags, mode)

    with freeze_time("2020-01-01 00:00:00") as frozen:
        handler_id = logger.add(
            path,
            format="{message}",
            encoding="utf-8-sig",
            rotation=policy,
            compression=lambda old_path: compressed.append(Path(old_path).read_bytes()),
            opener=flaky_opener,
        )

        logger.info("abcd")
        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"

        frozen.move_to("2020-01-02 00:00:00")

        fail_state["armed"] = True
        logger.info("甲")  # caught by the handler error interceptor

        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"
        assert compressed == []
        assert policy.rotation_count == 0
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 2, 0, 0)

        logger.info("甲")  # resend in the same cycle

        assert policy.rotation_count == 1
        assert len(compressed) == 1
        assert compressed[0] == BOM_UTF8 + b"abcd\n"
        assert path.read_bytes() == BOM_UTF8 + "甲\n".encode("utf-8")
        assert policy._date_rotation._limit == datetime.datetime(2020, 1, 3, 0, 0)
        logger.remove(handler_id)

    _out, err = capsys.readouterr()
    assert "simulated new-volume creation failure" in err


def test_byte_rotation_failure_retry_under_enqueue(freeze_time, tmp_path):
    """Failure and resend driven through the queued writer keep order and counts."""
    path = tmp_path / "queued_failure.log"
    compressed = []
    policy = ByteRotation(10, date="daily")
    fail_state = {"armed": False}

    def flaky_opener(filepath, flags, mode=0o777):
        if fail_state["armed"]:
            fail_state["armed"] = False
            raise OSError("simulated new-volume creation failure")
        return os.open(filepath, flags, mode)

    with freeze_time("2020-01-01 00:00:00") as frozen:
        handler_id = logger.add(
            path,
            format="{message}",
            encoding="utf-8-sig",
            rotation=policy,
            compression=lambda old_path: compressed.append(Path(old_path).read_bytes()),
            opener=flaky_opener,
            enqueue=True,
        )

        logger.info("abcd")
        logger.complete()
        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"

        frozen.move_to("2020-01-02 00:00:00")

        fail_state["armed"] = True
        logger.info("甲")
        logger.complete()

        assert path.read_bytes() == BOM_UTF8 + b"abcd\n"
        assert compressed == []
        assert policy.rotation_count == 0

        logger.info("甲")
        logger.complete()

        assert policy.rotation_count == 1
        assert len(compressed) == 1
        assert compressed[0] == BOM_UTF8 + b"abcd\n"
        assert path.read_bytes() == BOM_UTF8 + "甲\n".encode("utf-8")
        logger.remove(handler_id)


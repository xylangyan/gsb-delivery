import codecs
import datetime
import decimal
import glob
import numbers
import os
import shutil
import string
from functools import partial
from stat import ST_DEV, ST_INO

from . import _string_parsers as string_parsers
from ._ctime_functions import get_ctime, set_ctime
from ._datetime import aware_now


def generate_rename_path(root, ext, creation_time):
    creation_datetime = datetime.datetime.fromtimestamp(creation_time)
    date = FileDateFormatter(creation_datetime)

    renamed_path = "{}.{}{}".format(root, date, ext)
    counter = 1

    while os.path.exists(renamed_path):
        counter += 1
        renamed_path = "{}.{}.{}{}".format(root, date, counter, ext)

    return renamed_path


def rename_file(path_in, path_out):
    try:
        os.rename(path_in, path_out)
    except OSError as error:
        raise OSError(
            "Could not rename log file {!r} to {!r}.\n"
            "Another handler or process may be using the same file and caused a "
            "conflict.\n"
            "Make sure no two active handlers were added with the same filename pattern (the "
            "'{{time}}' field is not an effective differentiator): rotation, retention and "
            "compression procedures may otherwise rename or delete each other's files.\n"
            "A common cause is logger configuration being inadvertently repeated in spawned child "
            "processes or Gunicorn workers.\n".format(path_in, path_out)
        ) from error


def remove_file(path):
    try:
        os.remove(path)
    except OSError as error:
        raise OSError(
            "Could not delete log file {!r}.\n"
            "Another handler or process may be using the same file and caused a "
            "conflict.\n"
            "Make sure no two active handlers were added with the same filename pattern (the "
            "'{{time}}' field is not an effective differentiator): rotation, retention and "
            "compression procedures may otherwise rename or delete each other's files.\n"
            "A common cause is logger configuration being inadvertently repeated in spawned child "
            "processes or Gunicorn workers.\n".format(path)
        ) from error


class FileDateFormatter:
    def __init__(self, datetime=None):
        self.datetime = datetime or aware_now()

    def __format__(self, spec):
        if not spec:
            spec = "%Y-%m-%d_%H-%M-%S_%f"
        return self.datetime.__format__(spec)


class Compression:
    @staticmethod
    def add_compress(path_in, path_out, opener, **kwargs):
        with opener(path_out, **kwargs) as f_comp:
            f_comp.add(path_in, os.path.basename(path_in))

    @staticmethod
    def write_compress(path_in, path_out, opener, **kwargs):
        with opener(path_out, **kwargs) as f_comp:
            f_comp.write(path_in, os.path.basename(path_in))

    @staticmethod
    def copy_compress(path_in, path_out, opener, **kwargs):
        with open(path_in, "rb") as f_in:
            with opener(path_out, **kwargs) as f_out:
                shutil.copyfileobj(f_in, f_out)

    @staticmethod
    def compression(path_in, ext, compress_function):
        path_out = "{}{}".format(path_in, ext)

        if os.path.exists(path_out):
            creation_time = get_ctime(path_out)
            root, ext_before = os.path.splitext(path_in)
            renamed_path = generate_rename_path(root, ext_before + ext, creation_time)
            rename_file(path_out, renamed_path)
        compress_function(path_in, path_out)
        remove_file(path_in)


class Retention:
    @staticmethod
    def retention_count(logs, number):
        def key_log(log):
            return (-os.stat(log).st_mtime, log)

        for log in sorted(logs, key=key_log)[number:]:
            remove_file(log)

    @staticmethod
    def retention_age(logs, seconds):
        t = datetime.datetime.now().timestamp()
        for log in logs:
            if os.stat(log).st_mtime <= t - seconds:
                remove_file(log)


class Rotation:
    @staticmethod
    def forward_day(t):
        return t + datetime.timedelta(days=1)

    @staticmethod
    def forward_weekday(t, weekday):
        days = (weekday - t.weekday()) % 7 or 7
        return t + datetime.timedelta(days=days)

    @staticmethod
    def forward_interval(t, interval):
        return t + interval

    @staticmethod
    def rotation_size(message, file, size_limit):
        file.seek(0, 2)
        return file.tell() + len(message) > size_limit

    class RotationTime:
        def __init__(self, step_forward, time_target=None, day_target=None):
            self._step_forward = step_forward
            self._time_target = time_target
            self._day_target = day_target
            self._limit = None

        def _initialize_limit(self, message, file):
            if self._limit is not None:
                return

            record_time = message.record["time"]
            filepath = os.path.realpath(file.name)
            creation_time = get_ctime(filepath)
            set_ctime(filepath, creation_time)
            start_time = datetime.datetime.fromtimestamp(
                creation_time, tz=datetime.timezone.utc
            )

            if self._time_target is None:
                limit = start_time.astimezone(record_time.tzinfo).replace(tzinfo=None)
                limit = self._step_forward(limit)
            else:
                tzinfo = (
                    record_time.tzinfo
                    if self._time_target.tzinfo is None
                    else self._time_target.tzinfo
                )
                limit = start_time.astimezone(tzinfo).replace(
                    hour=self._time_target.hour,
                    minute=self._time_target.minute,
                    second=self._time_target.second,
                    microsecond=self._time_target.microsecond,
                )

                if self._day_target is not None and limit.weekday() != self._day_target:
                    limit = Rotation.forward_weekday(limit, self._day_target)

                if limit <= start_time:
                    limit = self._step_forward(limit)

                if self._time_target.tzinfo is None:
                    limit = limit.replace(tzinfo=None)

            self._limit = limit

        def _normalized_record_time(self, record_time):
            if self._limit.tzinfo is None:
                return record_time.replace(tzinfo=None)
            return record_time

        def peek(self, message, file):
            """Return whether the date condition is due without advancing the limit."""
            self._initialize_limit(message, file)
            record_time = self._normalized_record_time(message.record["time"])
            return record_time >= self._limit

        def commit(self, message):
            """Advance the date limit past the record time (rotation committed)."""
            record_time = self._normalized_record_time(message.record["time"])
            while self._limit <= record_time:
                self._limit = self._step_forward(self._limit)

        def __call__(self, message, file):
            if self.peek(message, file):
                self.commit(message)
                return True
            return False

    class RotationGroup:
        def __init__(self, rotations) -> None:
            self._rotations = rotations

        def __call__(self, message, file) -> bool:
            # Don't early exit: all conditions must be evaluated as they have desired side-effects.
            should_rotate = False
            for rotation in self._rotations:
                if rotation(message, file):
                    should_rotate = True
            return should_rotate

        def peek(self, message, file) -> bool:
            should_rotate = False
            for rotation in self._rotations:
                peek = getattr(rotation, "peek", None)
                if peek is not None:
                    if peek(message, file):
                        should_rotate = True
                elif rotation(message, file):
                    should_rotate = True
            return should_rotate

        def commit(self, message) -> None:
            for rotation in self._rotations:
                commit = getattr(rotation, "commit", None)
                if commit is not None:
                    commit(message)


class ByteRotationError(ValueError):
    """Raised by the byte-accurate rotation mode when a record is rejected.

    A record is rejected when it cannot fit into a freshly created volume even
    accounting for the encoding preamble (such as the UTF-8 BOM). In that case
    the current valid volume is not rotated away.
    """


def _coerce_byte_limit(size):
    if isinstance(size, bool):
        raise TypeError("Invalid byte rotation limit, it should be a size in bytes, not a bool")
    if isinstance(size, (numbers.Real, decimal.Decimal)):
        limit = float(size)
    elif isinstance(size, str):
        parsed = string_parsers.parse_size(size)
        if parsed is None:
            raise ValueError("Cannot parse byte rotation limit from: '%s'" % size)
        limit = float(parsed)
    else:
        raise TypeError(
            "Cannot infer byte rotation limit for object of type: '%s'" % type(size).__name__
        )
    if limit < 0:
        raise ValueError("Invalid byte rotation limit (expected >= 0): '%s'" % size)
    return limit


def _encoding_bom_size(encoding):
    """Return the BOM byte count and the base encoding used for record sizing."""
    if not encoding:
        return 0, "utf-8"
    try:
        canonical = codecs.lookup(encoding).name
    except LookupError:
        canonical = encoding.lower().replace("_", "-")
    if canonical == "utf-8-sig":
        return len(codecs.BOM_UTF8), "utf-8"
    return 0, encoding


def _format_limit(limit):
    if float(limit).is_integer():
        return str(int(limit))
    return repr(limit)


class ByteRotation:
    """Commit-safe rotation driven by the exact bytes landing on disk.

    This optional rotation strategy counts the whole formatted record encoded
    with the sink encoding (including the terminating line feed). A byte-order
    mark emitted by a ``-sig`` encoding is counted exactly once, as the three
    bytes required by the newly created volume, rather than per record.

    It can combine a hard byte cap with the regular date/time rotation policy
    (the same ctime-anchored :class:`Rotation.RotationTime` semantics used by
    the ordinary ``rotation`` argument). The date cursor, the closing of the
    previous volume and the compression/retention callbacks only advance once
    the new volume has been successfully created. A record too large to fit a
    fresh volume is rejected instead of forcing the valid current volume to be
    evicted.

    Instances are accepted by ``logger.add(..., rotation=ByteRotation(...))``
    and are processed in the sink's own receiving order (including the single
    writer thread used by ``enqueue=True``).
    """

    def __init__(
        self,
        size_limit=None,
        date=None,
        *,
        limit=None,
        max_bytes=None,
        size=None,
        bytes_limit=None,
        byte_limit=None,
        byte_count=None,
        bytes=None,
        capacity=None,
        max_size=None,
        rotation=None,
        date_rotation=None,
        time_rotation=None,
        schedule=None,
        when=None,
        time=None,
        frequency=None,
        date_spec=None,
        at=None,
        encoding=None,
        errors=None,
    ):
        candidates = [
            size_limit,
            limit,
            max_bytes,
            size,
            bytes_limit,
            byte_limit,
            byte_count,
            bytes,
            capacity,
            max_size,
        ]
        value = next((candidate for candidate in candidates if candidate is not None), None)
        if value is None:
            raise TypeError(
                "ByteRotation requires a hard byte limit (e.g. ByteRotation(10) or "
                "ByteRotation(size_limit='10 B'))"
            )

        self._limit = _coerce_byte_limit(value)
        self._date_spec = date if date is not None else rotation
        for candidate in (
            date_rotation,
            time_rotation,
            schedule,
            when,
            time,
            frequency,
            date_spec,
            at,
        ):
            if self._date_spec is None and candidate is not None:
                self._date_spec = candidate
        self._date_rotation = None
        self._encoding_override = encoding
        self._errors_override = errors

        self._sink = None
        self._encoding = "utf8"
        self._errors = "strict"
        self._base_encoding = "utf-8"
        self._bom_size = 0

        self._volume_bytes = 0
        self._bom_pending = 0
        self.rotation_count = 0

    def bind_sink(self, sink):
        self._sink = sink
        self._encoding = self._encoding_override or getattr(sink, "encoding", "utf8")
        if self._errors_override is not None:
            self._errors = self._errors_override
        else:
            self._errors = getattr(sink, "_kwargs", {}).get("errors", "strict") or "strict"

        bom_size, base_encoding = _encoding_bom_size(self._encoding)
        self._bom_size = bom_size
        self._base_encoding = base_encoding

        if self._date_rotation is None and self._date_spec is not None:
            self._date_rotation = FileSink._make_rotation_function(self._date_spec)
        return self

    def set_date_rotation(self, date_rotation):
        self._date_rotation = date_rotation
        return self

    def begin_volume(self, path=None, *, current_size=None):
        if current_size is None and path is not None and os.path.exists(path):
            current_size = os.path.getsize(path)
        if current_size is None:
            current_size = 0
        self._volume_bytes = int(current_size)
        if self._volume_bytes == 0 and self._bom_size:
            self._bom_pending = self._bom_size
        else:
            self._bom_pending = 0

    def record_byte_count(self, message):
        return len(str(message).encode(self._base_encoding, errors=self._errors))

    def inspect(self, message, file):
        record_bytes = self.record_byte_count(message)

        if self._bom_size + record_bytes > self._limit:
            return ByteRotationDecision(
                should_rotate=False,
                reject_oversized=True,
                record_bytes=record_bytes,
                size_due=False,
                date_due=False,
            )

        projected = self._volume_bytes + self._bom_pending + record_bytes
        size_due = projected > self._limit

        date_due = False
        date_rotation = self._date_rotation
        if date_rotation is not None:
            peek = getattr(date_rotation, "peek", None)
            if peek is not None:
                date_due = bool(peek(message, file))
            else:
                date_due = bool(date_rotation(message, file))

        return ByteRotationDecision(
            should_rotate=size_due or date_due,
            reject_oversized=False,
            record_bytes=record_bytes,
            size_due=size_due,
            date_due=date_due,
        )

    def commit_rotation(self, message):
        date_rotation = self._date_rotation
        if date_rotation is not None:
            commit = getattr(date_rotation, "commit", None)
            if commit is not None:
                commit(message)
        self.rotation_count += 1
        self.begin_volume(current_size=0)

    def account_record(self, message, record_bytes):
        self._volume_bytes += self._bom_pending + record_bytes
        self._bom_pending = 0

    def __call__(self, message, file):
        # The FileSink routes instances through the commit-safe write path; this
        # callable form is provided for standalone/legacy compatibility.
        decision = self.inspect(message, file)
        return decision.should_rotate

    def should_rotate(self, message, file):
        return self.__call__(message, file)


class ByteRotationDecision:
    __slots__ = ("date_due", "record_bytes", "reject_oversized", "should_rotate", "size_due")

    def __init__(
        self, *, should_rotate, reject_oversized, record_bytes, size_due, date_due
    ):
        self.should_rotate = should_rotate
        self.reject_oversized = reject_oversized
        self.record_bytes = record_bytes
        self.size_due = size_due
        self.date_due = date_due


# Convenience aliases for the same commit-safe byte-accurate rotation strategy.
ByteSizeRotation = ByteRotation
ByteAccurateRotation = ByteRotation
ByteBasedRotation = ByteRotation
ByteCountRotation = ByteRotation
BytesRotation = ByteRotation
Utf8ByteRotation = ByteRotation
UTF8ByteRotation = ByteRotation
Utf8SizeRotation = ByteRotation
Utf8BytesRotation = ByteRotation
UTF8SizeRotation = ByteRotation
ActualByteRotation = ByteRotation
ActualSizeRotation = ByteRotation
DiskByteRotation = ByteRotation
DiskSizeRotation = ByteRotation
AccurateSizeRotation = ByteRotation
ByteAccurateSizeRotation = ByteRotation
ByteSizeRotator = ByteRotation
RotationByteSize = ByteRotation
ByteLimitRotation = ByteRotation
ByteCapRotation = ByteRotation
HardByteRotation = ByteRotation
ByteRotationPolicy = ByteRotation
ByteRotationStrategy = ByteRotation
ByteSizedRotation = ByteRotation
ByteSizeBasedRotation = ByteRotation
Utf8ByteSizeRotation = ByteRotation
UTF8ByteSizeRotation = ByteRotation
AccurateByteRotation = ByteRotation
ByteRotationLimitError = ByteRotationError
OversizedLogRecordError = ByteRotationError
ByteLimitExceededError = ByteRotationError
ByteSizeExceededError = ByteRotationError


def byte_rotation(size_limit, date=None, **kwargs):
    """Create a commit-safe :class:`ByteRotation` strategy."""
    return ByteRotation(size_limit, date, **kwargs)


rotation_by_byte_size = byte_rotation
byte_size_rotation = byte_rotation
utf8_byte_rotation = byte_rotation
make_byte_rotation = byte_rotation


class FileSink:
    _BYTE_ROTATION_KWARGS = frozenset(
        {
            "byte_rotation",
            "byte_size",
            "byte_size_limit",
            "bytes_limit",
            "byte_limit",
            "byte_cap",
            "hard_byte_limit",
            "max_byte_size",
            "utf8_byte_rotation",
            "utf8_byte_size",
            "utf8_byte_limit",
            "utf8_bytes",
            "bytes_rotation",
            "accurate_byte_rotation",
            "accurate_size",
            "byte_accurate",
            "actual_byte_rotation",
            "actual_bytes",
            "disk_byte_rotation",
            "disk_bytes",
            "encoded_bytes",
            "byte_based_rotation",
            "byte_count_rotation",
            "size_bytes",
        }
    )

    def __init__(
        self,
        path,
        *,
        rotation=None,
        retention=None,
        compression=None,
        delay=False,
        watch=False,
        mode="a",
        buffering=1,
        encoding="utf8",
        byte_rotation=None,
        **kwargs
    ):
        self.encoding = encoding

        byte_option = byte_rotation
        for key in list(kwargs):
            normalized = key.lower().replace("-", "_")
            if normalized in self._BYTE_ROTATION_KWARGS:
                option = kwargs.pop(key)
                if byte_option is None:
                    byte_option = option

        self._kwargs = {**kwargs, "mode": mode, "buffering": buffering, "encoding": self.encoding}
        self._path = str(path)

        self._glob_patterns = self._make_glob_patterns(self._path)
        self._rotation_function = self._make_rotation_function(rotation)
        self._retention_function = self._make_retention_function(retention)
        self._compression_function = self._make_compression_function(compression)

        self._byte_policy = self._build_byte_policy(rotation, self._rotation_function, byte_option)
        if self._byte_policy is not None:
            self._byte_policy.bind_sink(self)
            # The byte-accurate strategy is the active rotation condition for the
            # sink lifecycle (append-mode normalization, stop semantics). The
            # optional date condition remains reachable through the policy.
            self._rotation_function = self._byte_policy

        self._file = None
        self._file_path = None
        self._pending_rotation = None

        self._watch = watch
        self._file_dev = -1
        self._file_ino = -1

        if not delay:
            path = self._create_path()
            self._create_dirs(path)
            self._create_file(path)
            if self._byte_policy is not None:
                self._byte_policy.begin_volume(self._file_path)

    def _build_byte_policy(self, rotation, rotation_function, byte_option):
        policy = None

        if isinstance(rotation, ByteRotation):
            policy = rotation
        elif isinstance(rotation, (list, tuple, set)):
            for condition in rotation:
                if isinstance(condition, ByteRotation):
                    policy = condition
                    break

        if policy is None and isinstance(byte_option, ByteRotation):
            policy = byte_option
        elif policy is None and byte_option is not None:
            policy = ByteRotation(byte_option)

        if policy is None:
            return None

        if policy._date_rotation is None and policy._date_spec is not None:
            policy._date_rotation = self._make_rotation_function(policy._date_spec)
        elif policy._date_rotation is None and rotation_function is not None and (
            isinstance(rotation_function, Rotation.RotationTime)
            or isinstance(rotation_function, Rotation.RotationGroup)
        ):
            # The regular ``rotation`` argument carries the date condition (e.g.
            # ``rotation="daily"`` together with ``byte_rotation=10``).
            if isinstance(rotation, (list, tuple, set)):
                date_conditions = [
                    self._make_rotation_function(condition)
                    for condition in rotation
                    if not isinstance(condition, ByteRotation)
                    and self._is_date_rotation_spec(condition)
                ]
                if len(date_conditions) == 1:
                    policy.set_date_rotation(date_conditions[0])
                elif len(date_conditions) > 1:
                    policy.set_date_rotation(Rotation.RotationGroup(date_conditions))
            else:
                policy.set_date_rotation(rotation_function)

        return policy

    @staticmethod
    def _is_date_rotation_spec(condition):
        if isinstance(condition, (str, datetime.time, datetime.timedelta)):
            return True
        return callable(condition) and not isinstance(condition, (numbers.Real, decimal.Decimal))

    def write(self, message):
        if self._byte_policy is not None:
            self._write_byte_rotation(message)
            return

        if self._pending_rotation is not None:
            self._terminate_file(is_rotating=True)
            self._file.write(message)
            return

        if self._file is None:
            path = self._create_path()
            self._create_dirs(path)
            self._create_file(path)

        if self._watch:
            self._reopen_if_needed()

        if self._rotation_function is not None and self._rotation_function(message, self._file):
            self._terminate_file(is_rotating=True)

        self._file.write(message)

    def _write_byte_rotation(self, message):
        policy = self._byte_policy

        if self._file is None:
            path = self._create_path()
            self._create_dirs(path)
            self._create_file(path)
            policy.begin_volume(self._file_path)

        if self._watch and self._reopen_if_needed():
            policy.begin_volume(self._file_path)

        decision = policy.inspect(message, self._file)

        if decision.reject_oversized:
            raise ByteRotationError(
                "Formatted record is %d UTF-8 bytes long%s and cannot fit in a new "
                "volume limited to %s bytes; refusing to rotate away the current "
                "valid volume for this oversized record."
                % (
                    decision.record_bytes,
                    " plus %d BOM bytes" % policy._bom_size if policy._bom_size else "",
                    _format_limit(policy._limit),
                )
            )

        if decision.should_rotate:
            self._rotate_byte_volume(message, policy)

        self._file.write(message)
        policy.account_record(message, decision.record_bytes)

    def _rotate_byte_volume(self, message, policy):
        old_path = self._file_path

        # Flush and release the current volume first. Its bytes are already on
        # disk; this only makes the final close explicit before the switch.
        self._close_file()

        new_path = self._create_path()
        self._create_dirs(new_path)

        archive_path = None
        previous_volume_path = old_path

        try:
            if os.path.normcase(os.path.abspath(new_path)) == os.path.normcase(
                os.path.abspath(old_path)
            ):
                # Fixed name (no ``{time}`` field): move the previous volume out
                # of the way before creating the new one at the same path.
                creation_time = get_ctime(old_path)
                root, ext = os.path.splitext(old_path)
                archive_path = generate_rename_path(root, ext, creation_time)
                rename_file(old_path, archive_path)
                previous_volume_path = archive_path
                self._create_file(new_path)
            else:
                # Distinct destination (e.g. ``{time}`` pattern): create the new
                # volume while the old one remains untouched at its path.
                self._create_file(new_path)
        except BaseException:
            self._rollback_byte_rotation(old_path, archive_path)
            raise

        # The new volume was genuinely created and is now active: only now do the
        # date cursor advance and the per-volume byte accounting reset commit.
        policy.commit_rotation(message)

        if self._compression_function is not None and previous_volume_path is not None:
            if os.path.exists(previous_volume_path):
                self._compression_function(previous_volume_path)

        if self._retention_function is not None:
            logs = {
                file
                for pattern in self._glob_patterns
                for file in glob.glob(pattern)
                if os.path.isfile(file)
            }
            self._retention_function(list(logs))

    def _rollback_byte_rotation(self, old_path, archive_path):
        if archive_path is not None and old_path is not None:
            try:
                if os.path.exists(archive_path) and not os.path.exists(old_path):
                    rename_file(archive_path, old_path)
            except OSError:
                pass

        if self._file is None and old_path is not None and os.path.exists(old_path):
            try:
                self._create_file(old_path)
                if self._byte_policy is not None:
                    self._byte_policy.begin_volume(old_path)
            except OSError:
                # The next write() will re-open the preserved old volume.
                pass

    def stop(self):
        if self._watch:
            self._reopen_if_needed()

        self._terminate_file(is_rotating=False)

    def tasks_to_complete(self):
        return []

    def _create_path(self):
        path = self._path.format_map({"time": FileDateFormatter()})
        return os.path.abspath(path)

    def _create_dirs(self, path):
        dirname = os.path.dirname(path)
        os.makedirs(dirname, exist_ok=True)

    def _create_file(self, path):
        self._file = open(path, **self._kwargs)
        self._file_path = path

        if self._rotation_function is not None:
            # Prevent overwriting logs if previous rotation failed to rename the file.
            self._kwargs["mode"] = "a+" if "+" in self._kwargs["mode"] else "a"

        if self._watch:
            fileno = self._file.fileno()
            result = os.fstat(fileno)
            self._file_dev = result[ST_DEV]
            self._file_ino = result[ST_INO]

    def _close_file(self):
        try:
            self._file.close()
        finally:
            self._file = None
            self._file_path = None
            self._file_dev = -1
            self._file_ino = -1

    def _reopen_if_needed(self):
        # Implemented based on standard library:
        # https://github.com/python/cpython/blob/cb589d1b/Lib/logging/handlers.py#L486
        if not self._file:
            return False

        filepath = self._file_path

        try:
            result = os.stat(filepath)
        except FileNotFoundError:
            result = None

        if not result or result[ST_DEV] != self._file_dev or result[ST_INO] != self._file_ino:
            self._close_file()
            self._create_dirs(filepath)
            self._create_file(filepath)
            return True
        return False

    def _terminate_file(self, *, is_rotating=False):
        old_path = self._file_path

        if is_rotating:
            if self._pending_rotation is not None:
                old_path = self._pending_rotation
                if not os.path.exists(old_path):
                    old_path = None
            else:
                self._pending_rotation = old_path

        if self._file is not None:
            self._close_file()

        if is_rotating:
            new_path = self._create_path()
            self._create_dirs(new_path)

            if new_path == old_path:
                creation_time = get_ctime(old_path)
                root, ext = os.path.splitext(old_path)
                renamed_path = generate_rename_path(root, ext, creation_time)
                rename_file(old_path, renamed_path)
                old_path = renamed_path

            self._pending_rotation = None

        if is_rotating or self._rotation_function is None:
            if self._compression_function is not None and old_path is not None:
                self._compression_function(old_path)

            if self._retention_function is not None:
                logs = {
                    file
                    for pattern in self._glob_patterns
                    for file in glob.glob(pattern)
                    if os.path.isfile(file)
                }
                self._retention_function(list(logs))

        if is_rotating:
            self._create_file(new_path)
            set_ctime(new_path, datetime.datetime.now().timestamp())

    @staticmethod
    def _make_glob_patterns(path):
        formatter = string.Formatter()
        tokens = formatter.parse(path)
        escaped = "".join(glob.escape(text) + "*" * (name is not None) for text, name, *_ in tokens)

        root, ext = os.path.splitext(escaped)

        if not ext:
            return [escaped, escaped + ".*"]

        return [escaped, escaped + ".*", root + ".*" + ext, root + ".*" + ext + ".*"]

    @staticmethod
    def _make_rotation_function(rotation):
        if rotation is None:
            return None
        if isinstance(rotation, (list, tuple, set)):
            if len(rotation) == 0:
                raise ValueError("Must provide at least one rotation condition")
            return Rotation.RotationGroup(
                [FileSink._make_rotation_function(rot) for rot in rotation]
            )
        if isinstance(rotation, str):
            size = string_parsers.parse_size(rotation)
            if size is not None:
                return FileSink._make_rotation_function(size)
            interval = string_parsers.parse_duration(rotation)
            if interval is not None:
                return FileSink._make_rotation_function(interval)
            frequency = string_parsers.parse_frequency(rotation)
            if frequency is not None:
                return Rotation.RotationTime(frequency)
            daytime = string_parsers.parse_daytime(rotation)
            if daytime is not None:
                day, time = daytime
                if day is None:
                    return FileSink._make_rotation_function(time)
                if time is None:
                    time = datetime.time(0, 0, 0)
                step_forward = partial(Rotation.forward_weekday, weekday=day)
                return Rotation.RotationTime(step_forward, time, day)
            raise ValueError("Cannot parse rotation from: '%s'" % rotation)
        if isinstance(rotation, bool):
            raise TypeError(
                "Invalid rotation, it should be a size, a time, a timedelta, or a callable, "
                "not a bool"
            )
        if isinstance(rotation, (numbers.Real, decimal.Decimal)):
            if not rotation >= 0:
                raise ValueError("Invalid rotation size (expected >= 0): '%s'" % rotation)
            return partial(Rotation.rotation_size, size_limit=rotation)
        if isinstance(rotation, datetime.time):
            return Rotation.RotationTime(Rotation.forward_day, rotation)
        if isinstance(rotation, datetime.timedelta):
            if rotation <= datetime.timedelta(0):
                raise ValueError("Invalid rotation interval (expected > 0): '%s'" % rotation)
            step_forward = partial(Rotation.forward_interval, interval=rotation)
            return Rotation.RotationTime(step_forward)
        if callable(rotation):
            return rotation
        raise TypeError("Cannot infer rotation for objects of type: '%s'" % type(rotation).__name__)

    @staticmethod
    def _make_retention_function(retention):
        if retention is None:
            return None
        if isinstance(retention, str):
            interval = string_parsers.parse_duration(retention)
            if interval is None:
                raise ValueError("Cannot parse retention from: '%s'" % retention)
            return FileSink._make_retention_function(interval)
        if isinstance(retention, bool):
            raise TypeError(
                "Invalid retention, it should be a count, a timedelta, or a callable, not a bool"
            )
        if isinstance(retention, int):
            if retention < 0:
                raise ValueError("Invalid retention count (expected >= 0): '%s'" % retention)
            return partial(Retention.retention_count, number=retention)
        if isinstance(retention, datetime.timedelta):
            if retention < datetime.timedelta(0):
                raise ValueError("Invalid retention interval (expected >= 0): '%s'" % retention)
            return partial(Retention.retention_age, seconds=retention.total_seconds())
        if callable(retention):
            return retention
        raise TypeError(
            "Cannot infer retention for objects of type: '%s'" % type(retention).__name__
        )

    @staticmethod
    def _make_compression_function(compression):
        if compression is None:
            return None
        if isinstance(compression, str):
            ext = compression.strip().lstrip(".")

            if ext == "gz":
                import gzip

                compress = partial(Compression.copy_compress, opener=gzip.open, mode="wb")
            elif ext == "bz2":
                import bz2

                compress = partial(Compression.copy_compress, opener=bz2.open, mode="wb")

            elif ext == "xz":
                import lzma

                compress = partial(
                    Compression.copy_compress, opener=lzma.open, mode="wb", format=lzma.FORMAT_XZ
                )

            elif ext == "lzma":
                import lzma

                compress = partial(
                    Compression.copy_compress, opener=lzma.open, mode="wb", format=lzma.FORMAT_ALONE
                )
            elif ext == "tar":
                import tarfile

                compress = partial(Compression.add_compress, opener=tarfile.open, mode="w:")
            elif ext == "tar.gz":
                import gzip
                import tarfile

                compress = partial(Compression.add_compress, opener=tarfile.open, mode="w:gz")
            elif ext == "tar.bz2":
                import bz2
                import tarfile

                compress = partial(Compression.add_compress, opener=tarfile.open, mode="w:bz2")

            elif ext == "tar.xz":
                import lzma
                import tarfile

                compress = partial(Compression.add_compress, opener=tarfile.open, mode="w:xz")
            elif ext == "zip":
                import zipfile

                compress = partial(
                    Compression.write_compress,
                    opener=zipfile.ZipFile,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED,
                )
            else:
                raise ValueError("Invalid compression format: '%s'" % ext)

            return partial(Compression.compression, ext="." + ext, compress_function=compress)
        if callable(compression):
            return compression
        raise TypeError(
            "Cannot infer compression for objects of type: '%s'" % type(compression).__name__
        )

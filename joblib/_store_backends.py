"""Storage providers backends for Memory caching."""

import collections
import contextlib
import datetime
import json
import operator
import os
import os.path
import shutil
import threading
import time
import types
import uuid
import warnings
from abc import ABCMeta, abstractmethod
from pickle import PicklingError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from . import numpy_pickle
from .backports import concurrency_safe_rename
from .disk import memstr_to_bytes, mkdirp, rm_subdirs
from .logger import format_time

CacheItemInfo = collections.namedtuple("CacheItemInfo", "path size last_access")


class CacheWarning(Warning):
    """Warning to capture dump failures except for PicklingError."""

    pass


class BoundPublishError(RuntimeError):
    """Raised when a bound snapshot cannot be completed or published."""

    pass


BOUND_CURRENT = "current"
BOUND_REPLACED = "replaced"
BOUND_INCOMPLETE = "incomplete"

_BOUND_LOCKS = {}
_BOUND_LOCKS_GUARD = threading.Lock()


def _bound_thread_lock(path):
    with _BOUND_LOCKS_GUARD:
        lock = _BOUND_LOCKS.get(path)
        if lock is None:
            lock = threading.RLock()
            _BOUND_LOCKS[path] = lock
        return lock


class StoreBackendBase(metaclass=ABCMeta):
    """Helper Abstract Base Class which defines all methods that
    a StorageBackend must implement."""

    location = None

    @abstractmethod
    def _open_item(self, f, mode):
        """Opens an item on the store and return a file-like object.

        This method is private and only used by the StoreBackendMixin object.

        Parameters
        ----------
        f: a file-like object
            The file-like object where an item is stored and retrieved
        mode: string, optional
            the mode in which the file-like object is opened allowed valued are
            'rb', 'wb'

        Returns
        -------
        a file-like object
        """

    @abstractmethod
    def _item_exists(self, location):
        """Checks if an item location exists in the store.

        This method is private and only used by the StoreBackendMixin object.

        Parameters
        ----------
        location: string
            The location of an item. On a filesystem, this corresponds to the
            absolute path, including the filename, of a file.

        Returns
        -------
        True if the item exists, False otherwise
        """

    @abstractmethod
    def _unlink_item(self, location):
        """Unlink an item from the store.

        This method is private and only used by the StoreBackendMixin object.

        Parameters
        ----------
        location: string
            The location of an item. On a filesystem, this corresponds to the
            absolute path, including the filename, of a file.
        """

    @abstractmethod
    def _move_item(self, src, dst):
        """Moves an item from src to dst in the store.

        This method is private and only used by the StoreBackendMixin object.

        Parameters
        ----------
        src: string
            The source location of an item
        dst: string
            The destination location of an item
        """

    @abstractmethod
    def create_location(self, location):
        """Creates a location on the store.

        Parameters
        ----------
        location: string
            The location in the store. On a filesystem, this corresponds to a
            directory.
        """

    @abstractmethod
    def clear_location(self, location):
        """Clears a location on the store.

        Parameters
        ----------
        location: string
            The location in the store. On a filesystem, this corresponds to a
            directory or a filename absolute path
        """

    @abstractmethod
    def get_items(self):
        """Returns the whole list of items available in the store.

        Returns
        -------
        The list of items identified by their ids (e.g filename in a
        filesystem).
        """

    @abstractmethod
    def configure(self, location, verbose=0, backend_options=dict()):
        """Configures the store.

        Parameters
        ----------
        location: string
            The base location used by the store. On a filesystem, this
            corresponds to a directory.
        verbose: int
            The level of verbosity of the store
        backend_options: dict
            Contains a dictionary of named parameters used to configure the
            store backend.
        """


class StoreBackendMixin(object):
    """Class providing all logic for managing the store in a generic way.

    The StoreBackend subclass has to implement 3 methods: create_location,
    clear_location and configure. The StoreBackend also has to provide
    a private _open_item, _item_exists, _unlink_item and _move_item methods.
    The _open_item method has to have the same signature as the builtin open
    and return a file-like object.
    """

    def load_item(self, call_id, verbose=1, timestamp=None, metadata=None):
        """Load an item from the store given its id as a list of str."""
        full_path = os.path.join(self.location, *call_id)

        if verbose > 1:
            ts_string = (
                "{: <16}".format(format_time(time.time() - timestamp))
                if timestamp is not None
                else ""
            )
            signature = os.path.basename(call_id[0])
            if metadata is not None and "input_args" in metadata:
                kwargs = ", ".join(
                    "{}={}".format(*item) for item in metadata["input_args"].items()
                )
                signature += "({})".format(kwargs)
            msg = "[Memory]{}: Loading {}".format(ts_string, signature)
            if verbose < 10:
                print("{0}...".format(msg))
            else:
                print("{0} from {1}".format(msg, full_path))

        mmap_mode = None if not hasattr(self, "mmap_mode") else self.mmap_mode

        filename = os.path.join(full_path, "output.pkl")
        if not self._item_exists(filename):
            raise KeyError(
                "Non-existing item (may have been "
                "cleared).\nFile %s does not exist" % filename
            )

        # file-like object cannot be used when mmap_mode is set
        if mmap_mode is None:
            with self._open_item(filename, "rb") as f:
                item = numpy_pickle.load(f)
        else:
            item = numpy_pickle.load(filename, mmap_mode=mmap_mode)
        return item

    def dump_item(self, call_id, item, verbose=1):
        """Dump an item in the store at the id given as a list of str."""
        try:
            item_path = os.path.join(self.location, *call_id)
            if not self._item_exists(item_path):
                self.create_location(item_path)
            filename = os.path.join(item_path, "output.pkl")
            if verbose > 10:
                print("Persisting in %s" % item_path)

            def write_func(to_write, dest_filename):
                with self._open_item(dest_filename, "wb") as f:
                    try:
                        numpy_pickle.dump(to_write, f, compress=self.compress)
                    except PicklingError as e:
                        # TODO(1.5) turn into error
                        warnings.warn(
                            "Unable to cache to disk: failed to pickle "
                            "output. In version 1.5 this will raise an "
                            f"exception. Exception: {e}.",
                            FutureWarning,
                        )

            self._concurrency_safe_write(item, filename, write_func)
        except Exception as e:  # noqa: E722
            warnings.warn(
                "Unable to cache to disk. Possibly a race condition in the "
                f"creation of the directory. Exception: {e}.",
                CacheWarning,
            )

    def clear_item(self, call_id):
        """Clear the item at the id, given as a list of str."""
        item_path = os.path.join(self.location, *call_id)
        if self._item_exists(item_path):
            self.clear_location(item_path)

    def contains_item(self, call_id):
        """Check if there is an item at the id, given as a list of str."""
        item_path = os.path.join(self.location, *call_id)
        filename = os.path.join(item_path, "output.pkl")

        return self._item_exists(filename)

    def get_item_info(self, call_id):
        """Return information about item."""
        return {"location": os.path.join(self.location, *call_id)}

    def get_metadata(self, call_id):
        """Return actual metadata of an item."""
        try:
            item_path = os.path.join(self.location, *call_id)
            filename = os.path.join(item_path, "metadata.json")
            with self._open_item(filename, "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        except:  # noqa: E722
            return {}

    def store_metadata(self, call_id, metadata):
        """Store metadata of a computation."""
        try:
            item_path = os.path.join(self.location, *call_id)
            self.create_location(item_path)
            filename = os.path.join(item_path, "metadata.json")

            def write_func(to_write, dest_filename):
                with self._open_item(dest_filename, "wb") as f:
                    f.write(json.dumps(to_write).encode("utf-8"))

            self._concurrency_safe_write(metadata, filename, write_func)
        except:  # noqa: E722
            pass

    def contains_path(self, call_id):
        """Check cached function is available in store."""
        func_path = os.path.join(self.location, *call_id)
        return self._item_exists(func_path)

    def clear_path(self, call_id):
        """Clear all items with a common path in the store."""
        func_path = os.path.join(self.location, *call_id)
        if self._item_exists(func_path):
            self.clear_location(func_path)

    def store_cached_func_code(self, call_id, func_code=None):
        """Store the code of the cached function."""
        func_path = os.path.join(self.location, *call_id)
        if not self._item_exists(func_path):
            self.create_location(func_path)

        if func_code is not None:
            filename = os.path.join(func_path, "func_code.py")

            def write_func(to_write, dest_filename):
                with self._open_item(dest_filename, "wb") as f:
                    f.write(to_write.encode("utf-8"))

            # Written in place, another process could read it half-written and
            # take that for a changed function, wiping the cache (#1694)
            self._concurrency_safe_write(func_code, filename, write_func)

    def get_cached_func_code(self, call_id):
        """Store the code of the cached function."""
        filename = os.path.join(self.location, *call_id, "func_code.py")
        try:
            with self._open_item(filename, "rb") as f:
                return f.read().decode("utf-8")
        except:  # noqa: E722
            raise

    def get_cached_func_info(self, call_id):
        """Return information related to the cached function if it exists."""
        return {"location": os.path.join(self.location, *call_id)}

    def clear(self):
        """Clear the whole store content."""
        self.clear_location(self.location)

    def enforce_store_limits(self, bytes_limit, items_limit=None, age_limit=None):
        """
        Remove the store's oldest files to enforce item, byte, and age limits.
        """
        items_to_delete = self._get_items_to_delete(bytes_limit, items_limit, age_limit)

        for item in items_to_delete:
            if self.verbose > 10:
                print("Deleting item {0}".format(item))
            try:
                self.clear_location(item.path)
            except OSError:
                # Even with ignore_errors=True shutil.rmtree can raise OSError
                # with:
                # [Errno 116] Stale file handle if another process has deleted
                # the folder already.
                pass

    def _get_items_to_delete(self, bytes_limit, items_limit=None, age_limit=None):
        """
        Get items to delete to keep the store under size, file, & age limits.
        """
        if isinstance(bytes_limit, str):
            bytes_limit = memstr_to_bytes(bytes_limit)

        items = self.get_items()
        if not items:
            return []

        size = sum(item.size for item in items)

        if bytes_limit is not None:
            to_delete_size = size - bytes_limit
        else:
            to_delete_size = 0

        if items_limit is not None:
            to_delete_items = len(items) - items_limit
        else:
            to_delete_items = 0

        if age_limit is not None:
            older_item = min(item.last_access for item in items)
            if age_limit.total_seconds() < 0:
                raise ValueError("age_limit has to be a positive timedelta")
            deadline = datetime.datetime.now() - age_limit
        else:
            deadline = None

        if (
            to_delete_size <= 0
            and to_delete_items <= 0
            and (deadline is None or older_item > deadline)
        ):
            return []

        # We want to delete first the cache items that were accessed a
        # long time ago
        items.sort(key=operator.attrgetter("last_access"))

        items_to_delete = []
        size_so_far = 0
        items_so_far = 0

        for item in items:
            if (
                (size_so_far >= to_delete_size)
                and items_so_far >= to_delete_items
                and (deadline is None or deadline < item.last_access)
            ):
                break

            items_to_delete.append(item)
            size_so_far += item.size
            items_so_far += 1

        return items_to_delete

    def _concurrency_safe_write(self, to_write, filename, write_func):
        """Writes an object into a file in a concurrency-safe way."""

        # Temporary name is composed of UUID, process_id and thread_id to avoid
        # collisions due to concurrent write.
        # UUID is unique across nodes and time and help avoid collisions, even if
        # the cache folder is shared by several Python processes with the same pid and
        # thread id on different nodes of a cluster for instance.
        thread_id = id(threading.current_thread())
        temporary_filename = f"{filename}.{uuid.uuid4().hex}-{os.getpid()}-{thread_id}"

        try:
            write_func(to_write, temporary_filename)
        except BaseException:
            if self._item_exists(temporary_filename):
                self._unlink_item(temporary_filename)
            raise
        else:
            self._move_item(temporary_filename, filename)

    # ------------------------------------------------------------------
    # Generation-bound snapshots
    #
    # A regular cache entry is made of two independent files: output.pkl and
    # metadata.json.  Two concurrent computations can therefore leave a body
    # produced by one computation next to metadata produced by the other.
    # The helpers below stage each computation in its own generation
    # directory and only make it visible through a single atomic pointer.
    # They are opt-in: legacy items without a pointer keep using the regular
    # output.pkl/metadata.json semantics.
    # ------------------------------------------------------------------
    BOUND_DIR = "bound_snapshots"
    BOUND_POINTER = "bound_state.json"
    BOUND_COMPLETE = "complete.json"
    BOUND_CLAIM = "publishing"
    BOUND_LOCK = "bound.lock"

    def _bound_split_call_id(self, call_id):
        """Call ids as laid out by the backend, including the split directory."""
        splitter = getattr(self, "_split_id", None)
        if splitter is None:
            return tuple(call_id)
        return tuple(splitter(tuple(call_id)))

    def _bound_item_path(self, call_id):
        return os.path.join(self.location, *self._bound_split_call_id(call_id))

    @staticmethod
    def _bound_generation_dirname(generation):
        """Directory name for a generation, kept unambiguous with the store.

        The file-system backend splits ids whose last segment is a 32
        hexadecimal hash.  Prefix such generation names so that the staging
        directory and the id used to write it always agree.
        """
        if _check_hex(generation, 32):
            return "gen-" + generation
        return generation

    def _bound_generation_path(self, call_id, generation):
        return os.path.join(
            self._bound_item_path(call_id),
            self.BOUND_DIR,
            self._bound_generation_dirname(generation),
        )

    def _bound_generation_call_id(self, call_id, generation):
        return (
            *self._bound_split_call_id(call_id),
            self.BOUND_DIR,
            self._bound_generation_dirname(generation),
        )

    def _bound_read_json(self, filename):
        try:
            with self._open_item(filename, "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        except Exception:
            return None

    def _bound_write_json(self, filename, payload):
        def write_func(to_write, dest_filename):
            with self._open_item(dest_filename, "wb") as f:
                f.write(json.dumps(to_write).encode("utf-8"))

        self._concurrency_safe_write(payload, filename, write_func)

    def _bound_pointer(self, call_id):
        filename = os.path.join(
            self._bound_item_path(call_id), self.BOUND_POINTER
        )
        return self._bound_read_json(filename)

    @contextlib.contextmanager
    def _bound_guard(self, call_id):
        """Serialize pointer checks and pointer updates for one cache entry."""
        item_path = self._bound_item_path(call_id)
        thread_lock = _bound_thread_lock(item_path)
        with thread_lock:
            self.create_location(item_path)
            lock_file = None
            if fcntl is not None:
                lock_file = self._open_item(
                    os.path.join(item_path, self.BOUND_LOCK), "a+b"
                )
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if lock_file is not None:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_file.close()

    @staticmethod
    def _bound_validate_generation(generation):
        if not isinstance(generation, str) or not generation:
            raise ValueError(
                "A bound snapshot generation must be a non-empty string"
            )
        if os.path.basename(generation) != generation or "/" in generation:
            raise ValueError(
                "Invalid bound snapshot generation: {!r}".format(generation)
            )

    def _bound_copy_file(self, src, dst):
        with self._open_item(src, "rb") as f:
            payload = f.read()

        def write_func(to_write, dest_filename):
            with self._open_item(dest_filename, "wb") as f:
                f.write(to_write)

        self._concurrency_safe_write(payload, dst, write_func)

    def _bound_remove_generation(self, call_id, generation):
        gen_path = self._bound_generation_path(call_id, generation)
        if self._item_exists(gen_path):
            self.clear_location(gen_path)

    def _bound_prune(self, call_id, keep):
        """Remove older published or surrendered generations.

        Completed generations whose publisher is still staging are left
        alone until that publisher either becomes current or withdraws its
        claim.
        """
        snapshots = os.path.join(self._bound_item_path(call_id), self.BOUND_DIR)
        if not self._item_exists(snapshots):
            return
        try:
            entries = os.listdir(snapshots)
        except OSError:
            return
        keep_dirname = None if keep is None else self._bound_generation_dirname(keep)
        for generation in entries:
            if generation == keep_dirname:
                continue
            gen_path = os.path.join(snapshots, generation)
            complete_path = os.path.join(gen_path, self.BOUND_COMPLETE)
            if not self._item_exists(complete_path):
                continue
            claim_path = os.path.join(gen_path, self.BOUND_CLAIM)
            if self._item_exists(claim_path):
                claimed = self._bound_read_json(claim_path) or {}
                if not claimed.get("surrendered") and claimed.get(
                    "state", "publishing"
                ) == "publishing":
                    continue
            self.clear_location(gen_path)

    def _bound_mirror_regular_files(self, call_id, generation, verbose=0):
        """Keep the legacy output.pkl/metadata.json pair usable.

        The bound pointer remains the source of truth for bound receipts. The
        mirror only lets code paths that use the regular Memory entry points
        observe the most recently published generation.
        """
        gen_path = self._bound_generation_path(call_id, generation)
        item_path = self._bound_item_path(call_id)
        self.create_location(item_path)
        for filename in ("output.pkl", "metadata.json"):
            src = os.path.join(gen_path, filename)
            if self._item_exists(src):
                self._bound_copy_file(src, os.path.join(item_path, filename))

    def bound_publish(self, call_id, item, metadata, generation=None, verbose=1):
        """Stage an output/metadata pair and publish it atomically.

        The pair becomes visible through the pointer only once both files have
        been completely written.  A failure leaves the previously published
        generation untouched.  Returns the generation identifier.
        """
        if generation is None:
            generation = "gen-" + uuid.uuid4().hex
        self._bound_validate_generation(generation)
        gen_call_id = self._bound_generation_call_id(call_id, generation)
        gen_path = self._bound_generation_path(call_id, generation)
        published_metadata = dict(metadata)
        published_metadata["bound_generation"] = generation
        published_metadata["generation"] = generation

        try:
            self.create_location(gen_path)
            self._bound_write_json(
                os.path.join(gen_path, self.BOUND_CLAIM),
                {
                    "generation": generation,
                    "call_id": list(call_id),
                    "state": "publishing",
                    "surrendered": False,
                },
            )
            # Go through the regular per-item methods so that tests and
            # subclasses that instrument persistence still see the writes.
            # Their legacy error handling is deliberately silent; the
            # completeness checks below turn a missing or partial write into
            # an explicit publication failure.
            self.dump_item(gen_call_id, item, verbose=verbose)
            self.store_metadata(gen_call_id, published_metadata)

            output_path = os.path.join(gen_path, "output.pkl")
            if not self._item_exists(output_path):
                raise BoundPublishError(
                    "The staged output for generation {!r} is missing".format(
                        generation
                    )
                )
            staged_metadata = self.get_metadata(gen_call_id)
            if staged_metadata.get("bound_generation") != generation:
                raise BoundPublishError(
                    "The staged metadata for generation {!r} is missing or "
                    "incomplete".format(generation)
                )

            complete_path = os.path.join(gen_path, self.BOUND_COMPLETE)
            self._bound_write_json(
                complete_path,
                {
                    "generation": generation,
                    "call_id": list(call_id),
                },
            )
        except BaseException:
            self._bound_surrender(call_id, generation)
            raise

        with self._bound_guard(call_id):
            self._bound_write_json(
                os.path.join(self._bound_item_path(call_id), self.BOUND_POINTER),
                {
                    "generation": generation,
                    "call_id": list(call_id),
                    "published_at": time.time(),
                },
            )
            claim_path = os.path.join(gen_path, self.BOUND_CLAIM)
            if self._item_exists(claim_path):
                self._bound_write_json(
                    claim_path,
                    {
                        "generation": generation,
                        "call_id": list(call_id),
                        "state": "published",
                        "surrendered": False,
                    },
                )
            self._bound_mirror_regular_files(call_id, generation, verbose=verbose)
            self._bound_prune(call_id, keep=generation)

        return generation

    def _bound_surrender(self, call_id, generation):
        """Withdraw a generation so that pruning may remove it safely."""
        gen_path = self._bound_generation_path(call_id, generation)
        claim_path = os.path.join(gen_path, self.BOUND_CLAIM)
        if self._item_exists(claim_path):
            self._bound_write_json(
                claim_path,
                {
                    "generation": generation,
                    "call_id": list(call_id),
                    "state": "surrendered",
                    "surrendered": True,
                },
            )
        self._bound_remove_generation(call_id, generation)

    def bound_read(self, call_id, generation, verbose=0, timestamp=None):
        """Read a generation and report whether it is still current.

        Returns ``(status, value, metadata)``.  ``value`` and ``metadata``
        are only non-None when ``status == BOUND_CURRENT`` and both files
        belong to the requested generation.
        """
        self._bound_validate_generation(generation)
        with self._bound_guard(call_id):
            pointer = self._bound_pointer(call_id)
            if pointer is None:
                return BOUND_INCOMPLETE, None, None
            if pointer.get("generation") != generation:
                return BOUND_REPLACED, None, None
            gen_path = self._bound_generation_path(call_id, generation)
            if not self._item_exists(os.path.join(gen_path, self.BOUND_COMPLETE)):
                return BOUND_INCOMPLETE, None, None

            gen_call_id = self._bound_generation_call_id(call_id, generation)
            try:
                value = self.load_item(
                    gen_call_id,
                    verbose=verbose,
                    timestamp=timestamp,
                )
                metadata = self.get_metadata(gen_call_id)
            except Exception:
                return BOUND_INCOMPLETE, None, None
            if metadata.get("bound_generation") != generation:
                return BOUND_INCOMPLETE, None, None
            return BOUND_CURRENT, value, metadata

    def bound_status(self, call_id, generation):
        """Return the status of a generation without loading its body."""
        self._bound_validate_generation(generation)
        with self._bound_guard(call_id):
            pointer = self._bound_pointer(call_id)
            if pointer is None:
                return BOUND_INCOMPLETE
            if pointer.get("generation") != generation:
                return BOUND_REPLACED
            gen_path = self._bound_generation_path(call_id, generation)
            complete = os.path.join(gen_path, self.BOUND_COMPLETE)
            output = os.path.join(gen_path, "output.pkl")
            metadata = os.path.join(gen_path, "metadata.json")
            if not (
                self._item_exists(complete)
                and self._item_exists(output)
                and self._item_exists(metadata)
            ):
                return BOUND_INCOMPLETE
            return BOUND_CURRENT

    def bound_clear(self, call_id, generation):
        """Clear a generation only while it is the current one.

        The compare-and-delete is done under the same guard as publication.
        Returns the status observed at removal time: BOUND_CURRENT when the
        generation was removed, BOUND_REPLACED or BOUND_INCOMPLETE otherwise.
        """
        self._bound_validate_generation(generation)
        with self._bound_guard(call_id):
            pointer = self._bound_pointer(call_id)
            if pointer is None:
                self._bound_remove_generation(call_id, generation)
                return BOUND_INCOMPLETE

            if pointer.get("generation") != generation:
                # Never touch the newly published generation: only remove
                # leftovers of the generation this receipt was issued for.
                self._bound_remove_generation(call_id, generation)
                return BOUND_REPLACED

            gen_path = self._bound_generation_path(call_id, generation)
            complete = os.path.join(gen_path, self.BOUND_COMPLETE)
            output = os.path.join(gen_path, "output.pkl")
            metadata = os.path.join(gen_path, "metadata.json")
            if not (
                self._item_exists(complete)
                and self._item_exists(output)
                and self._item_exists(metadata)
            ):
                # The pointer still names this generation but its materialized
                # pair is no longer complete: clearing would not be acting on
                # the published result, so report it and leave it untouched.
                return BOUND_INCOMPLETE

            self._bound_remove_generation(call_id, generation)
            pointer_path = os.path.join(
                self._bound_item_path(call_id), self.BOUND_POINTER
            )
            if self._item_exists(pointer_path):
                self._unlink_item(pointer_path)

            item_path = self._bound_item_path(call_id)
            for filename in ("output.pkl", "metadata.json"):
                filename_path = os.path.join(item_path, filename)
                if self._item_exists(filename_path):
                    self._unlink_item(filename_path)
            return BOUND_CURRENT

    def bound_read_metadata(self, call_id, generation):
        """Return the metadata of a current generation, or its status."""
        status, _, metadata = self.bound_read(
            call_id, generation, verbose=0
        )
        if status != BOUND_CURRENT:
            return status, None
        return status, metadata

    def bound_active(self, call_id):
        """Whether this cache entry has opted into generation publishing."""
        item_path = self._bound_item_path(call_id)
        return self._item_exists(
            os.path.join(item_path, self.BOUND_POINTER)
        ) or self._item_exists(os.path.join(item_path, self.BOUND_DIR))

    def bound_invalidate(self, call_id):
        """Mark any bound generation as replaced after a plain recomputation.

        The regular cache entry keeps its historical semantics; bound receipts
        issued for older generations must not silently follow the new value.
        """
        if not self.bound_active(call_id):
            return False
        with self._bound_guard(call_id):
            pointer = self._bound_pointer(call_id)
            if pointer is None:
                return False
            previous = pointer.get("generation")
            self._bound_write_json(
                os.path.join(self._bound_item_path(call_id), self.BOUND_POINTER),
                {
                    "generation": None,
                    "call_id": list(call_id),
                    "published_at": time.time(),
                    "replaced_by": "regular",
                },
            )
            if previous:
                gen_path = self._bound_generation_path(call_id, previous)
                claim_path = os.path.join(gen_path, self.BOUND_CLAIM)
                if self._item_exists(claim_path):
                    self._bound_write_json(
                        claim_path,
                        {
                            "generation": previous,
                            "call_id": list(call_id),
                            "state": "published",
                            "surrendered": False,
                        },
                    )
            self._bound_prune(call_id, keep=None)
        return True

    def bound_current_generation(self, call_id):
        """Return the generation currently published for ``call_id``.

        Only a complete generation whose body/metadata pair is still present
        is returned.  ``None`` means there is nothing currently published for
        this generation-aware entry.
        """
        with self._bound_guard(call_id):
            pointer = self._bound_pointer(call_id)
            if pointer is None:
                return None
            generation = pointer.get("generation")
            if not isinstance(generation, str) or not generation:
                return None
            gen_path = self._bound_generation_path(call_id, generation)
            complete = os.path.join(gen_path, self.BOUND_COMPLETE)
            output = os.path.join(gen_path, "output.pkl")
            metadata = os.path.join(gen_path, "metadata.json")
            if not (
                self._item_exists(complete)
                and self._item_exists(output)
                and self._item_exists(metadata)
            ):
                return None
            return generation

    def bound_capture_regular(self, call_id, generation=None, verbose=0):
        """Publish the current regular output/metadata pair as a generation.

        This is used when a bound receipt is requested for an already cached
        result without recomputing it.
        """
        item_path = self._bound_item_path(call_id)
        output_path = os.path.join(item_path, "output.pkl")
        if not self._item_exists(output_path):
            raise BoundPublishError(
                "No regular cached output is available to bind for {!r}".format(
                    call_id
                )
            )
        # Capture the complete pair before publishing it, so the body and
        # metadata stored together belong to the same regular computation.
        value = self.load_item(call_id, verbose=verbose)
        metadata = self.get_metadata(call_id)
        if not metadata:
            raise BoundPublishError(
                "The regular cached metadata for {!r} is missing".format(call_id)
            )
        return self.bound_publish(
            call_id, value, metadata, generation=generation, verbose=verbose
        )

    def __repr__(self):
        """Printable representation of the store location."""
        return '{class_name}(location="{location}")'.format(
            class_name=self.__class__.__name__, location=self.location
        )


def _check_hex(s, length):
    if len(s) != length:
        return False
    try:
        if length % 2 == 1:
            # bytes.fromhex waits for pair sequences
            s += "0"
        bytes.fromhex(s)
        return True
    except ValueError:
        return False


def _old_split_id(self, call_id):
    info_path = os.path.join(self.location, "store_backend_info.json")
    try:
        with open(info_path, "rb") as file:
            info = json.loads(file.read().decode("utf-8"))
        if info["cache_version"] == 2:
            self._split_id = types.MethodType(FileSystemStoreBackend._split_id, self)
            return self._split_id(call_id)
    except OSError:
        pass
    return call_id


def _reconstructStoreBackend(cls, location, verbose, compress, mmap_mode):
    obj = cls.__new__(cls)
    obj.configure(location, verbose, dict(compress=compress, mmap_mode=mmap_mode))
    return obj


def _replace_cache_dir(old_dir, new_dir):
    """
    Move an old cache directory to a newer one depending on
    the last modification time of output.pkl
    """
    old_item = os.path.join(old_dir, "output.pkl")
    try:
        old_mtime = os.path.getmtime(old_item)
    except OSError:
        # "output.pkl" does not exist, so we don't replace
        shutil.rmtree(old_dir)
        return
    new_item = os.path.join(new_dir, "output.pkl")
    try:
        new_mtime = os.path.getmtime(new_item)
    except OSError:
        new_mtime = -1
    if new_mtime < old_mtime:
        # replace
        shutil.rmtree(new_dir)
        os.replace(old_dir, new_dir)
    else:
        # don't replace
        shutil.rmtree(old_dir)


def _split_decorator(cls):
    """Helper to split call_id in all relevant class methods.

    Use a decorator as all methods are not implemented directly
    in this class.
    """

    def split_method_decorator(method):
        def split_method(self, call_id, *args, **kwargs):
            call_id = self._split_id(call_id)
            return method(self, call_id, *args, **kwargs)

        return split_method

    for method in [
        "load_item",
        "dump_item",
        "clear_item",
        "contains_item",
        "get_item_info",
        "get_metadata",
        "store_metadata",
    ]:
        setattr(cls, method, split_method_decorator(getattr(StoreBackendMixin, method)))
    return cls


@_split_decorator
class FileSystemStoreBackend(StoreBackendBase, StoreBackendMixin):
    """A StoreBackend used with local or network file systems."""

    _open_item = staticmethod(open)
    _item_exists = staticmethod(os.path.exists)
    _unlink_item = staticmethod(os.unlink)
    _move_item = staticmethod(concurrency_safe_rename)

    def clear_location(self, location):
        """Delete location on store."""
        if location == self.location:
            rm_subdirs(location)
        else:
            shutil.rmtree(location, ignore_errors=True)

    def create_location(self, location):
        """Create object location on store"""
        mkdirp(location)

    def get_items(self):
        """Returns the whole list of items available in the store."""
        items = []

        for dirpath, _, filenames in os.walk(self.location):
            parent, basename = os.path.split(dirpath)
            if not _check_hex(basename, 32):
                if not _check_hex(basename, 29):
                    continue
                if not _check_hex(os.path.basename(parent), 3):
                    continue

            output_filename = os.path.join(dirpath, "output.pkl")
            try:
                last_access = os.path.getatime(output_filename)
            except OSError:
                try:
                    last_access = os.path.getatime(dirpath)
                except OSError:
                    # The directory has already been deleted
                    continue

            last_access = datetime.datetime.fromtimestamp(last_access)
            try:
                full_filenames = [os.path.join(dirpath, fn) for fn in filenames]
                dirsize = sum(os.path.getsize(fn) for fn in full_filenames)
            except OSError:
                # Either output_filename or one of the files in
                # dirpath does not exist any more. We assume this
                # directory is being cleaned by another process already
                continue

            items.append(CacheItemInfo(dirpath, dirsize, last_access))

        return items

    def configure(self, location, verbose=1, backend_options=None):
        """Configure the store backend.

        For this backend, valid store options are 'compress' and 'mmap_mode'
        """
        if backend_options is None:
            backend_options = {}

        # setup location directory
        self.location = location
        info = None
        if not os.path.exists(self.location):
            mkdirp(self.location)
            info = {"cache_version": 2, "require_update": False}

        # Get info
        info_path = os.path.join(self.location, "store_backend_info.json")
        if os.path.exists(info_path):
            with open(info_path, "rb") as file:
                info = json.loads(file.read().decode("utf-8"))
        else:
            if info is None:
                # Cache directory without info.
                # As long as it has subdirectories,
                # we consider it uses an old cache tree
                with os.scandir(self.location) as entries:
                    for entry in entries:
                        if entry.is_dir():
                            info = {"cache_version": 1, "require_update": True}
                            break
                if info is None:
                    info = {"cache_version": 2, "require_update": False}
            with open(info_path, "wb") as file:
                file.write(json.dumps(info).encode("utf-8"))

        # Warn if an update is required
        if info["require_update"]:
            true_location = (
                f"'{os.path.dirname(location)}'"
                if os.path.basename(location) == "joblib"
                else f"pathlib.Path('{location}')"
            )
            warnings.warn(
                f"The FileSystemStoreBackend at '{self.location}' may contains "
                "items using old cache storage tree.\n"
                "The joblib cache tree has recently been updated "
                "for efficiency reasons.\n"
                "Starting with joblib 1.9, the old cache tree "
                "will no longer be supported.\n"
                f"Please run `joblib.Memory({true_location}).update_cache_tree()` "
                "to update your cache tree."
            )

        # Using old split method for older cache version
        if info["cache_version"] == 1:
            self._split_id = types.MethodType(_old_split_id, self)

        # Automatically add `.gitignore` file to the cache folder.
        # XXX: the condition is necessary because in `Memory.__init__`, the user
        # passed `location` param is modified to be either `{location}` or
        # `{location}/joblib` depending on input type (`pathlib.Path` vs `str`).
        # The proper resolution of this inconsistency is tracked in:
        # https://github.com/joblib/joblib/issues/1684
        cache_directory = (
            os.path.dirname(location)
            if os.path.dirname(location) and os.path.basename(location) == "joblib"
            else location
        )
        gitignore = os.path.join(cache_directory, ".gitignore")
        if not os.path.exists(gitignore):
            try:
                with open(gitignore, "w") as file:
                    file.write("# Created by joblib automatically.\n")
                    file.write("*\n")
            except OSError as e:
                warnings.warn(f"Unable to write {gitignore}. Exception: {e}.")

        # item can be stored compressed for faster I/O
        self.compress = backend_options.get("compress", False)

        # FileSystemStoreBackend can be used with mmap_mode options under
        # certain conditions.
        mmap_mode = backend_options.get("mmap_mode")
        if self.compress and mmap_mode is not None:
            warnings.warn(
                "Compressed items cannot be memmapped in a "
                "filesystem store. Option will be ignored.",
                stacklevel=2,
            )

        self.mmap_mode = mmap_mode
        self.verbose = verbose

    def _split_id(self, call_id):
        if len(call_id) == 0 or not _check_hex(call_id[-1], 32):
            return call_id
        return (*call_id[:-1], call_id[-1][:3], call_id[-1][3:])

    # XXX: To remove in joblib 1.9
    def update_cache_tree(self):
        # First info update
        info_path = os.path.join(self.location, "store_backend_info.json")
        info = {"cache_version": 2, "require_update": True}
        with open(info_path, "wb") as file:
            file.write(json.dumps(info).encode("utf-8"))

        # Find old cache directories
        old_cache = []
        for dirpath, _, files in os.walk(self.location):
            if not _check_hex(os.path.basename(dirpath), 32):
                continue
            if not (("output.pkl" in files) or ("metadata.json" in files)):
                continue
            old_cache.append(dirpath)

        # Replace old cache directories
        for dirpath in old_cache:
            parent, basename = os.path.split(dirpath)
            newdir_parent = os.path.join(parent, basename[:3])
            newdir = os.path.join(newdir_parent, basename[3:])
            if os.path.exists(newdir):
                # If the new cache directory already exists,
                # it is replaced depending on the last modification time
                # of 'output.pkl'
                _replace_cache_dir(dirpath, newdir)
            else:
                os.makedirs(newdir_parent, exist_ok=True)
                os.replace(dirpath, newdir)

        # Second info update
        info["require_update"] = False
        with open(info_path, "wb") as file:
            file.write(json.dumps(info).encode("utf-8"))

    def __reduce__(self):
        return (
            _reconstructStoreBackend,
            (
                self.__class__,
                self.location,
                self.verbose,
                self.compress,
                self.mmap_mode,
            ),
        )

import copy
import json
import logging
import os
import re
import warnings
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Union, Pattern

# errors
from pysondb.errors.db_errors import IdNotFoundError
from pysondb.errors.db_errors import DataNotFoundError
from pysondb.errors.db_errors import SchemaError
from pysondb.query_index import QueryIndex

from filelock import FileLock

# constants
EMPTY_DATA: Dict[str, Any] = {"data": []}


# logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("pysondb")
logger.setLevel(logging.DEBUG)


# util functions
def create_db(filename: str, create_file: bool = True) -> True:
    def create(filename: str, data: str) -> None:
        with open(filename, "w") as db_file:
            db_file.write(data)

    if filename.endswith(".json"):
        if create_file and not os.path.exists(filename):
            create(filename, json.dumps(EMPTY_DATA))


# the JSON DB
class JsonDatabase:
    def __init__(
        self,
        filename: str,
        id_fieldname: str = "id",
        log: bool = False,
        query_index: bool = False,
        index: Optional[bool] = None,
        use_index: Optional[bool] = None,
        index_path: Optional[str] = None,
        index_fields: Optional[Sequence[str]] = None,
    ) -> None:
        create_db(filename)  # create the JSON file if it doesn't exists
        sdx = Path(filename)

        self._id_fieldname = id_fieldname
        self.filename = filename
        self.lock = FileLock("{}.lock".format(self.filename))

        if not log:
            self._stop_log()

        logger.info("Database Filename: {0}".format(sdx))

        # Optional local query index; disabled by default so the legacy
        # read/write path is untouched unless the caller opts in.
        self._query_index: Optional[QueryIndex] = None
        if query_index or bool(index) or bool(use_index):
            self.enable_query_index(index_path=index_path, fields=index_fields)

        # backwards compatability

    def enable_query_index(
        self,
        index_path: Optional[str] = None,
        fields: Optional[Sequence[str]] = None,
    ) -> QueryIndex:
        """Create (or reuse) the optional local query index for this database."""
        if self._query_index is None:
            self._query_index = QueryIndex(
                self, index_path=index_path, fields=fields
            )
        self._query_index.ensure_fresh()
        return self._query_index

    create_index = enable_query_index

    @property
    def query_index(self) -> Optional[QueryIndex]:
        """The active :class:`~pysondb.query_index.QueryIndex`, or ``None``."""
        return self._query_index

    def issue_query_ticket(
        self, query: Dict[str, Any], ticket_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """Issue a versioned result ticket for ``query`` via the index."""
        if self._query_index is None:
            self.enable_query_index()
        return self._query_index.issue_ticket(query, ticket_path)

    def _notify_index_added(self, record: Dict[str, Any]) -> None:
        if self._query_index is None:
            return
        try:
            self._query_index.apply_records_added([record])
        except Exception:  # pragma: no cover - index must never break writes
            logger.exception("Query index incremental add failed")
            self._query_index.invalidate()

    def _notify_index_added_many(self, records: List[Dict[str, Any]]) -> None:
        if self._query_index is None:
            return
        try:
            self._query_index.apply_records_added(records)
        except Exception:  # pragma: no cover - index must never break writes
            logger.exception("Query index incremental addMany failed")
            self._query_index.invalidate()

    def _notify_index_updated(
        self, pairs: List[tuple]
    ) -> None:
        if self._query_index is None:
            return
        try:
            self._query_index.apply_records_updated(pairs)
        except Exception:  # pragma: no cover - index must never break writes
            logger.exception("Query index incremental update failed")
            self._query_index.invalidate()

    def _notify_index_deleted(self, pk: int, old_record: Dict[str, Any]) -> None:
        if self._query_index is None:
            return
        try:
            self._query_index.apply_record_deleted(pk, old_record)
        except Exception:  # pragma: no cover - index must never break writes
            logger.exception("Query index incremental delete failed")
            self._query_index.invalidate()

    def _notify_index_reset(self) -> None:
        if self._query_index is None:
            return
        try:
            self._query_index.apply_reset()
        except Exception:  # pragma: no cover - index must never break writes
            logger.exception("Query index reset failed")
            self._query_index.invalidate()

    def _get_id(self) -> int:
        return int(str(uuid.uuid4().int)[:18])

    def _cast_id(self, pk) -> int:
        return int(pk)

    def _get_load_function(self) -> Callable[..., Any]:
        return json.load

    def _get_dump_function(self) -> Callable[..., Any]:
        return json.dump

    @staticmethod
    def _stop_log() -> None:
        logging.getLogger("pysondb").disabled = True
        logging.getLogger("filelock").disabled = True

    @property
    def id_fieldname(self) -> str:
        return self._id_fieldname

    def find(self, pk: int):
        warnings.warn(DeprecationWarning("The find 'method' will be removed. Use 'getById' instead"), stacklevel=2)
        return self.getById(pk)

    def update(self, db_dataset: Dict[str, Any], new_dataset: Dict[str, Any]):
        warnings.warn(DeprecationWarning("The 'update' method will be removed. Use 'updateByQuery' instead"), stacklevel=2)
        return self.updateByQuery(db_dataset, new_dataset)

    def getBy(self, query: Dict[str, Any]):
        warnings.warn(DeprecationWarning("The 'getBy' method will be removed. Use 'getByQuery' instead"), stacklevel=2)
        return self.getByQuery(query)

    def add(self, new_data: Dict[str, Any]) -> int:
        added_id: Optional[int] = None
        with self.lock:
            with open(self.filename, "r+", encoding='utf-8') as db_file:
                db_data = json.load(db_file)
                try:
                    if set(db_data["data"][0].keys()) == set(new_data.keys()).union(
                        [self.id_fieldname]
                    ):
                        new_data[self.id_fieldname] = self._get_id()

                        logger.debug("Append new data; {0}".format(new_data))

                        db_data["data"].append(new_data)
                        db_file.seek(0)
                        self._get_dump_function()(db_data, db_file, indent=3, ensure_ascii=False)
                        added_id = new_data[self.id_fieldname]
                    else:
                        raise SchemaError(
                            "db_keys: "
                            + ",".join(sorted(list(db_data["data"][0].keys()))),
                            "new_data_keys: "
                            + ",".join(
                                sorted(list(new_data.keys()) + [self.id_fieldname])
                            ),
                        )
                except IndexError:
                    new_data[self.id_fieldname] = self._get_id()
                    db_data["data"].append(new_data)
                    logger.debug("Add first data entry; {0}".format(new_data))
                    db_file.seek(0)
                    self._get_dump_function()(db_data, db_file, indent=3, ensure_ascii=False)
                    added_id = new_data[self.id_fieldname]
            # The file is closed and flushed before the index reads the
            # database signature, so the index version matches the bytes.
            if added_id is not None:
                self._notify_index_added(new_data)
            return added_id  # type: ignore[return-value]

    def addMany(self, new_data: List[Dict[str, Any]]) -> None:
        with self.lock:
            with open(self.filename, "r+", encoding='utf-8') as db_file:
                db_data = self._get_load_function()(db_file)
                if db_data['data']:
                    db_keys, index_keys = db_data["data"], [self.id_fieldname]
                else:
                    db_keys, index_keys = new_data, None

                keys = set(db_keys[0].keys())

                for d in new_data:
                    d_keys = set(d.keys() | index_keys) if index_keys else set(d.keys())
                    if keys == d_keys:
                        d[self.id_fieldname] = self._get_id()
                        db_data["data"].append(d)
                        db_file.seek(0)
                    else:
                        raise SchemaError(
                            "db_keys: "
                            + ",".join(sorted(list(db_data["data"][0].keys()))),
                            "new_data_keys: "
                            + ",".join(
                                sorted(list(d.keys()) + [self.id_fieldname])
                            ),
                        )
                self._get_dump_function()(db_data, db_file, indent=3, ensure_ascii=False)
            self._notify_index_added_many(new_data)

    def getAll(self) -> List[Dict[str, Any]]:
        with self.lock:
            with open(self.filename, "r", encoding="utf8") as db_file:
                db_data = self._get_load_function()(db_file)

            return (
                db_data["data"]
            )

    def get(self, num: int = 1) -> List[Dict[str, Any]]:
        with self.lock:
            try:
                with open(self.filename, "r", encoding='utf-8') as db_file:
                    db_data = self._get_load_function()(db_file)
                if num <= len(db_data["data"]):
                    data = db_data["data"][0: int(num)]
                    return (
                        data

                    )
                else:
                    logger.info(
                        "The length you have given {} \n Length of the database items= {}".format(
                            num, len(db_data["data"])
                        )
                    )
                    return [{"": ""}]
            except:
                return [{"": ""}]

    def getById(self, pk: int) -> List[Dict[str, Any]]:
        with self.lock:
            try:
                with open(self.filename, "r", encoding='utf-8') as db_file:
                    db_data = self._get_load_function()(db_file)
                for d in db_data["data"]:
                    if(d[self.id_fieldname]) == self._cast_id(pk):
                        return d
                raise IdNotFoundError(pk)

            except:
                raise IdNotFoundError(pk)

    def _get_by_query_scan(self, query: Dict[str, Any]) -> List[Dict[str, Any]]:
        # The original plain scan.  Callers must hold self.lock.
        result = []
        with open(self.filename, "r", encoding='utf-8') as db_file:
            db_data = self._get_load_function()(db_file)
            for d in db_data["data"]:
                if all(x in d and d[x] == query[x] for x in query):
                    result.append(d)
        return (
            result

        )

    def getByQuery(
        self,
        query: Dict[str, Any],
        use_index: Optional[bool] = None,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Return records matching ``query`` using Python equality semantics.

        When the database was opened with ``query_index=True`` (or
        ``enable_query_index`` was called), the optional local index is used
        by default.  Pass ``use_index=False`` (or ``index=False``) to force
        the legacy full-file scan; pass ``use_index=True`` on a database
        without an index to opt in on this call.  Indexed and plain results
        are identical in content and order.
        """
        prefer_index = use_index
        if prefer_index is None and "index" in kwargs:
            prefer_index = bool(kwargs["index"])

        with self.lock:
            if prefer_index is True and self._query_index is None:
                self.enable_query_index()
            if self._query_index is not None and prefer_index is not False:
                return self._query_index.query_locked(query)
            return self._get_by_query_scan(query)

    def reSearch(
        self, key: str, _re: Union[str, Pattern[str]]
    ) -> List[Dict[str, Any]]:

        pattern = _re
        if not isinstance(_re, re.Pattern):
            pattern = re.compile(str(_re))

        items = []
        data = self.getAll()

        for d in data:
            for k in d.keys():
                if re.match(pattern, str(d[k])) and k == key:
                    items.append(d)
                    continue

        return (
            items

        )

    def updateById(self, pk: int, new_data: Dict[str, Any]) -> None:
        updated = False
        index_pairs: List[tuple] = []

        with self.lock:
            with open(self.filename, "r+", encoding='utf-8') as db_file:
                db_data = self._get_load_function()(db_file)
                result = []
                if set(new_data.keys()).issubset(db_data["data"][0].keys()):
                    for d in db_data["data"]:
                        if d[self.id_fieldname] == self._cast_id(pk):
                            old_record = copy.deepcopy(d)
                            d.update(new_data)
                            updated = True
                            index_pairs.append((self._cast_id(pk), old_record, d))

                        result.append(d)

                    if not updated:
                        raise IdNotFoundError(pk)
                    db_data["data"] = result
                    db_file.seek(0)
                    db_file.truncate()
                    self._get_dump_function()(db_data, db_file, indent=3, ensure_ascii=False)
                else:
                    raise SchemaError(
                        "db_keys: " + ",".join(sorted(db_data.keys())),
                        "new_keys: " + ",".join(sorted(new_data.keys())),
                    )
            self._notify_index_updated(index_pairs)

    def deleteById(self, pk: int) -> bool:
        deleted_record: Optional[Dict[str, Any]] = None
        with self.lock:
            with open(self.filename, "r+", encoding='utf-8') as db_file:
                db_data = self._get_load_function()(db_file)
                result = []
                found = False

                for d in db_data["data"]:
                    if d[self.id_fieldname] == self._cast_id(pk):
                        found = True
                        deleted_record = copy.deepcopy(d)
                    else:
                        result.append(d)

                if not found:
                    raise IdNotFoundError(pk)

                db_data["data"] = result
                db_file.seek(0)
                db_file.truncate()
                self._get_dump_function()(db_data, db_file, ensure_ascii=False)
            if deleted_record is not None:
                self._notify_index_deleted(self._cast_id(pk), deleted_record)
            return True

    def deleteAll(self) -> None:
        with self.lock:
            with open(self.filename, "w", encoding='utf-8') as f:
                f.write(json.dumps(EMPTY_DATA))
            self._notify_index_reset()

    def updateByQuery(self, db_dataset: Dict[str, Any], new_dataset: Dict[str, Any]) -> None:
        index_pairs: List[tuple] = []
        with self.lock:
            with open(self.filename, "r+", encoding='utf-8') as db_file:
                db_data = self._get_load_function()(db_file)
                result = []
                found = False
                if set(db_dataset.keys()).issubset(db_data["data"][0].keys()) and set(
                    new_dataset.keys()
                ).issubset(db_data["data"][0].keys()):
                    for d in db_data["data"]:
                        if all(x in d and d[x] == db_dataset[x] for x in db_dataset):
                            if set(new_dataset.keys()).issubset(
                                db_data["data"][0].keys()
                            ):
                                old_record = copy.deepcopy(d)
                                d.update(new_dataset)
                                result.append(d)
                                found = True
                                index_pairs.append(
                                    (d[self.id_fieldname], old_record, d)
                                )
                        else:
                            result.append(d)

                    if not found:
                        raise DataNotFoundError(db_dataset)

                    db_data["data"] = result
                    db_file.seek(0)
                    db_file.truncate()
                    self._get_dump_function()(db_data, db_file, indent=3, ensure_ascii=False)
                else:
                    raise SchemaError(
                        "db_dataset_keys: " + ",".join(sorted(list(db_dataset.keys()))),
                        "db_keys: " + ",".join(sorted(list(db_data["data"][0].keys()))),
                        "new_dataset_keys: "
                        + ",".join(sorted(list(new_dataset.keys()))),
                    )
            self._notify_index_updated(index_pairs)


getDb = JsonDatabase  # for legacy support.


import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, TextIO

from pydantic import BaseModel, Field, PrivateAttr
from redbird import BaseRepo, BaseResult
from redbird.base import Data, Item
from redbird.templates import TemplateRepo
from redbird.exc import KeyFoundError
from redbird.oper import Operation
from redbird.dummy import DummySession
from redbird.utils.query import delete_items, read_items, update_items

from redbird.utils.query import QueryMatcher


class JSONLinesRepo(TemplateRepo):
    """JSON Lines file repository (``.jsonl`` / NDJSON)

    This repository has a JSON Lines file as a data store: each line
    is one JSON object and represents a single item (a record per line,
    ``一条一条 JSON``). The physical line order is the natural order
    of the collection, so pagination and "the rows the customer saw"
    stay stable across reads.

    Unlike :class:`redbird.repos.CSVFileRepo` and
    :class:`redbird.repos.JSONDirectoryRepo`, this repository does not
    normalize empty strings to ``None``. Therefore the three states
    ``key absent`` (not uploaded), explicit ``null`` and ``""``
    (blank) remain distinguishable on the returned items.

    Parameters
    ----------
    filename : path-like
        The repository file (one JSON object per line)
    model : Type
        Class of an item in the repository.
        Commonly dict or subclass of Pydantic
        BaseModel. By default dict
    id_field : str, optional
        Attribute or key that identifies each item
        in the repository.
    field_access : {'attr', 'key'}, optional
        How to access a field in an item. Either
        by attribute ('attr') or key ('item').
        By default guessed from the model.
    query : Type, optional
        Query model of the repository.
    errors_query : {'raise', 'warn', 'discard'}
        Whether to raise an exception, warn or discard
        the item in case of validation error in
        converting data to the item model from
        the repository. By default raise
    kwds_json_load : dict
        Keyword arguments passed to ``json.loads``.
    kwds_json_dump : dict
        Keyword arguments passed to ``json.dumps``.

    Examples
    --------

    .. code-block:: python

        repo = JSONLinesRepo(filename="repo.jsonl")
        repo.add({"id": "a", "location": "B-07-03"})
        repo.filter_by(region="华东").limit(3)
    """

    filename: Path
    kwds_json_load: dict = {}
    kwds_json_dump: dict = {}

    _session = PrivateAttr()
    ordered: bool = Field(default=True, const=True)

    def insert(self, item):
        file_non_zero = self.filename.exists() and self.filename.stat().st_size > 0
        if not file_non_zero:
            self.create(if_exists="ignore")
        if self.id_field is not None:
            id_ = self.get_field_value(item, self.id_field)
            if id_ in [self.get_field_value(col_item, self.id_field) for col_item in self.filter_by().all()]:
                raise KeyFoundError(f"Item {id_} already in the collection.")
        self.append_file(item)

    def query_items(self, query) -> Item:
        yield from read_items(self, self.read_file(), query)

    def query_update(self, query: dict, values: dict):
        new_items = update_items(self, self.read_file(), query, values, return_='all')
        self.write_file(list(new_items))

    def query_delete(self, query: dict):
        new_items = delete_items(self, self.read_file(), query, return_='remained')
        self.write_file(list(new_items))

    @property
    def session(self):
        if not hasattr(self, "_session"):
            self._session = DummySession()
        return self._session

    def read_file(self) -> Iterator[dict]:
        "Read repository file, yielding one parsed JSON object per line"
        if not self.filename.is_file():
            # The repository does not exists, creating
            self.create(if_exists="ignore")
            return
        with open(self.filename, "r", encoding="utf-8") as file:
            for line in file:
                line = line.strip()
                if not line:
                    # Tolerate blank separator lines without changing order
                    continue
                yield json.loads(line, **self.kwds_json_load)

    def write_file(self, items: List):
        "Write the file with new content of items (one JSON object per line)"
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        with open(self.filename, "w", encoding="utf-8", newline="\n") as file:
            for item in items:
                d = self.item_to_dict(item, exclude_unset=False)
                file.write(json.dumps(d, **self.kwds_json_dump))
                file.write("\n")

    def append_file(self, item: Item):
        "Write a single item at the end of the file as one JSON line"
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        with open(self.filename, "a", encoding="utf-8") as file:
            d = self.item_to_dict(item, exclude_unset=False)
            file.write(json.dumps(d, **self.kwds_json_dump))
            file.write("\n")

    def create(self, if_exists="raise"):
        "Create the repository file"
        if if_exists == "raise" and self.filename.exists():
            raise FileExistsError(f"Repository file {self.filename} already exists.")
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        self.filename.touch()

""" Classes for interacting with Salesforce Bulk 2.0 API """

import copy
import csv
import dataclasses
import datetime
import http.client as http
import io
import json
import math
import os
import re
import sys
import tempfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from enum import Enum
from functools import partial
from time import sleep
from typing import Any, AnyStr, Callable, Dict, Generator, List, \
    MutableMapping, Optional, Tuple, Type, TypeVar, Union
from typing_extensions import Literal, NotRequired, TypedDict

import requests
from more_itertools import chunked
from requests import Session

from .exceptions import (
    SalesforceBulk2DownloadStateError,
    SalesforceBulk2PagePrefixDivergence,
    SalesforceBulk2PageValidationError,
    SalesforceBulk2RecordCountMismatch,
    SalesforceBulk2UnterminatedQuote,
    SalesforceBulkV2ExtractError,
    SalesforceBulkV2LoadError,
    SalesforceOperationError,
    )
from .util import call_salesforce


# pylint: disable=missing-class-docstring,invalid-name,too-many-arguments,
# too-many-locals


class Operation(str,
                Enum
                ):
    insert = "insert"
    upsert = "upsert"
    update = "update"
    delete = "delete"
    hard_delete = "hardDelete"
    query = "query"
    query_all = "queryAll"


class JobState(str,
               Enum
               ):
    open = "Open"
    aborted = "Aborted"
    failed = "Failed"
    upload_complete = "UploadComplete"
    in_progress = "InProgress"
    job_complete = "JobComplete"


class ColumnDelimiter(str,
                      Enum
                      ):
    BACKQUOTE = "BACKQUOTE"  # (`)
    CARET = "CARET"  # (^)
    COMMA = "COMMA"  # (,)
    PIPE = "PIPE"  # (|)
    SEMICOLON = "SEMICOLON"  # (;)
    TAB = "TAB"  # (\t)


_delimiter_char = {
    ColumnDelimiter.BACKQUOTE: "`",
    ColumnDelimiter.CARET: "^",
    ColumnDelimiter.COMMA: ",",
    ColumnDelimiter.PIPE: "|",
    ColumnDelimiter.SEMICOLON: ";",
    ColumnDelimiter.TAB: "\t",
    }


class LineEnding(str,
                 Enum
                 ):
    LF = "LF"
    CRLF = "CRLF"


_line_ending_char = {
    LineEnding.LF: "\n",
    LineEnding.CRLF: "\r\n"
    }


class ResultsType(str,
                  Enum
                  ):
    failed = "failedResults"
    successful = "successfulResults"
    unprocessed = "unprocessedRecords"


class QueryParameters(TypedDict,
                      total=False
                      ):
    maxRecords: int
    locator: str


class QueryResult(TypedDict,
                  total=False
                  ):
    locator: str
    number_of_records: int
    records: NotRequired[str]
    file: NotRequired[str]


# https://developer.salesforce.com/docs/atlas.en-us.242.0
# .salesforce_app_limits_cheatsheet.meta/salesforce_app_limits_cheatsheet
# /salesforce_app_limits_platform_bulkapi.htm
# https://developer.salesforce.com/docs/atlas.en-us.api_asynch.meta
# /api_asynch/datafiles_prepare_csv.htm
MAX_INGEST_JOB_FILE_SIZE = 100 * 1024 * 1024
MAX_INGEST_JOB_PARALLELISM = 10  # TODO: ? Salesforce limits
DEFAULT_QUERY_PAGE_SIZE = 50000


def _split_csv(
        filename: Optional[str] = None,
        records: Optional[str] = None,
        max_records: Optional[int] = None,
        line_ending: LineEnding = LineEnding.LF,
        column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
        quoting: int = csv.QUOTE_MINIMAL
        ) -> Generator[Tuple[int, str], None, None]:
    """Split a CSV file into chunks to avoid exceeding the Salesforce
    bulk 2.0 API limits.

    Arguments:
        * filename -- csv file
        * max_records -- the number of records per chunk, None for auto size
    """
    total_records = _count_csv(filename=filename,
                               skip_header=True,
                               line_ending=line_ending,
                               column_delimiter=column_delimiter,
                               quoting=quoting
                               ) if \
        filename else \
        _count_csv(data=records,
                   skip_header=True,
                   line_ending=line_ending,
                   column_delimiter=column_delimiter,
                   quoting=quoting
                   )
    csv_data_size = os.path.getsize(filename) if filename else sys.getsizeof(
        records
        )
    _max_records: int = max_records or total_records
    _max_records = min(_max_records,
                       total_records
                       )
    max_bytes = min(
        csv_data_size,
        MAX_INGEST_JOB_FILE_SIZE - 1 * 1024 * 1024
        )  # -1 MB for sentinel

    dl = _delimiter_char[column_delimiter]
    le = _line_ending_char[line_ending]

    def _flush(header, records):
        buffer = io.StringIO()
        writer = csv.writer(
            buffer,
            delimiter=dl,
            lineterminator=le,
            quoting=quoting,
        )
        writer.writerow(header)
        writer.writerows(records)
        return buffer

    def _split(csv_reader) -> Generator[Tuple[int, str], None, None]:
        fieldnames = next(csv_reader)
        records_size = 0
        bytes_size = 0
        buff: List[List[str]] = []
        for line in csv_reader:
            line_data_size = len(f"{dl}".join(line).encode("utf-8"))  # rough estimate
            records_size += 1
            bytes_size += line_data_size
            if records_size > _max_records or bytes_size > max_bytes:
                if buff:
                    yield records_size - 1, _flush(fieldnames, buff).getvalue()
                records_size = 1
                bytes_size = line_data_size
                buff = [line]
            else:
                buff.append(line)
        if buff:
            yield records_size, _flush(fieldnames, buff).getvalue()

    if filename:
        with open(filename,
                  encoding="utf-8"
                  ) as bis:
            reader = csv.reader(
                bis, delimiter=dl, lineterminator=le, quoting=quoting
            )
            yield from _split(reader)
    elif records:
        reader = csv.reader(
            io.StringIO(records), delimiter=dl, lineterminator=le, quoting=quoting
        )
        yield from _split(reader)
    else:
        raise ValueError("Either filename or records must be provided")


def _count_csv(
        filename: Optional[str] = None,
        data: Optional[str] = None,
        skip_header: bool = False,
        line_ending: LineEnding = LineEnding.LF,
        column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
        quoting: int = csv.QUOTE_MINIMAL
        ) -> int:
    """Count the number of records in a CSV file."""
    dl = _delimiter_char[column_delimiter]
    le = _line_ending_char[line_ending]
    if filename:
        with open(filename,
                  encoding="utf-8"
                  ) as bis:
            reader = csv.reader(
                bis, delimiter=dl, lineterminator=le, quoting=quoting
            )
            if skip_header: next(reader)
            count = sum(1 for _ in reader)
    elif data:
        reader = csv.reader(
            io.StringIO(data), delimiter=dl, lineterminator=le, quoting=quoting
        )
        if skip_header: next(reader)
        count = sum(1 for _ in reader)
    else:
        raise ValueError("Either filename or data must be provided")

    return count


def _convert_dict_to_csv(
        data: Optional[List[Dict[str, str]]],
        column_delimiter: Union[ColumnDelimiter, str] = ColumnDelimiter.COMMA,
        line_ending: Union[LineEnding, str] = LineEnding.LF,
        quoting: int = csv.QUOTE_MINIMAL,
        sort_keys=False,
        ) -> Optional[str]:
    """Converts list of dicts to CSV like object."""
    if not data:
        return None
    dl = _delimiter_char[column_delimiter]
    le = _line_ending_char[line_ending]
    keys = set(i for s in [d.keys() for d in data] for i in s)
    if sort_keys:
        keys = list(sorted(keys))
    dict_to_csv_file = io.StringIO()
    writer = csv.DictWriter(dict_to_csv_file,
                            fieldnames=keys,
                            delimiter=dl,
                            lineterminator=le,
                            quoting=quoting
                            )
    writer.writeheader()
    for row in data:
        writer.writerow(row)
    return dict_to_csv_file.getvalue()


def _get_csv_fieldnames(
        filename: Optional[str] = None,
        records: Optional[List[Dict[str, str]]] = None,
        line_ending: LineEnding = LineEnding.LF,
        column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
        quoting: int = csv.QUOTE_MINIMAL
) -> List[str]:
    """Get fieldnames from a CSV file or list of records."""
    dl = _delimiter_char[column_delimiter]
    le = _line_ending_char[line_ending]
    if filename:
        with open(filename,
                  encoding="utf-8"
                  ) as bis:
            reader = csv.reader(
                bis, delimiter=dl, lineterminator=le, quoting=quoting
            )
            filenames = next(reader)
    elif records:
        filenames = list(records[0].keys())
    else:
        raise ValueError("Either filename or records must be provided")
    return filenames


class SFBulk2Handler:
    """Bulk 2.0 API request handler
    Intermediate class which allows us to use commands,
     such as 'sf.bulk2.Contacts.insert(...)'
    This is really just a middle layer, whose sole purpose is
    to allow the above syntax
    """

    def __init__(
            self,
            session_id: str,
            bulk2_url: str,
            proxies: Optional[MutableMapping[str, str]] = None,
            session: Optional[Session] = None
            ):
        """Initialize the instance with the given parameters.

        Arguments:

        * session_id -- the session ID for authenticating to Salesforce
        * bulk2_url -- 2.0 API endpoint set in Salesforce instance
        * proxies -- the optional map of scheme to proxy server
        * session -- Custom requests session, created in calling code. This
                     enables the use of requests Session features not otherwise
                     exposed by simple_salesforce.
        """
        self.session_id = session_id
        self.session = session or requests.Session()
        self.bulk2_url = bulk2_url
        # don't wipe out original proxies with None
        if not session and proxies is not None:
            self.session.proxies = proxies

        # Define these headers separate from Salesforce class,
        # as bulk uses a slightly different format
        self.headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.session_id,
            "X-PrettyPrint": "1",
            }

    def __getattr__(self,
                    name: str
                    ) -> "SFBulk2Type":
        return SFBulk2Type(
            object_name=name,
            bulk2_url=self.bulk2_url,
            headers=self.headers,
            session=self.session,
            )


class _Bulk2Client:
    """Bulk 2.0 API client"""

    JSON_CONTENT_TYPE = "application/json"
    CSV_CONTENT_TYPE = "text/csv; charset=UTF-8"

    DEFAULT_WAIT_TIMEOUT_SECONDS = 86400  # 24-hour bulk job running time
    MAX_CHECK_INTERVAL_SECONDS = 2.0

    def __init__(
            self,
            object_name: str,
            bulk2_url: str,
            headers: Dict[str, str],
            session: Session
            ):
        """
        Arguments:

        * object_name -- the name of the type of SObject this represents,
                         e.g. `Lead` or `Contact`
        * bulk2_url -- 2.0 API endpoint set in Salesforce instance
        * headers -- bulk 2.0 API headers
        * session -- Custom requests session, created in calling code. This
                     enables the use of requests Session features not otherwise
                     exposed by simple_salesforce.
        """
        self.object_name = object_name
        self.bulk2_url = bulk2_url
        self.session = session
        self.headers = headers

    def _get_headers(
            self,
            request_content_type: Optional[str] = None,
            accept_content_type: Optional[str] = None
            ) -> Dict[str, str]:
        """Get headers for bulk 2.0 API request"""
        headers = copy.deepcopy(self.headers)
        headers["Content-Type"] = request_content_type or self.JSON_CONTENT_TYPE
        headers["ACCEPT"] = accept_content_type or self.JSON_CONTENT_TYPE
        return headers

    def _construct_request_url(
            self,
            job_id: Optional[str],
            is_query: bool
            ) -> str:
        """Construct bulk 2.0 API request URL"""
        if not job_id:
            job_id = ""
        url: str
        if is_query:
            url = self.bulk2_url + "query"
        else:
            url = self.bulk2_url + "ingest"
        if job_id:
            url = f"{url}/{job_id}"
        return url

    def create_job(
            self,
            operation: Operation,
            query: Optional[str] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            external_id_field: Optional[str] = None,
            ) -> Any:
        """Create job

        Arguments:

        * operation -- Bulk operation to be performed by job
        * query -- SOQL query to be performed by job
        * column_delimiter -- The column delimiter used for CSV job data
        * line_ending -- The line ending used for CSV job data
        * external_id_field -- The external ID field in the object being updated
        """
        payload = {
            "operation": operation,
            "columnDelimiter": column_delimiter,
            "lineEnding": line_ending,
            }
        if external_id_field:
            payload["externalIdFieldName"] = external_id_field

        is_query = operation in (Operation.query, Operation.query_all)
        url = self._construct_request_url(None,
                                          is_query
                                          )
        if is_query:
            headers = self._get_headers(
                self.JSON_CONTENT_TYPE,
                self.CSV_CONTENT_TYPE
                )
            if not query:
                raise SalesforceBulkV2ExtractError(
                    "Query is required for query jobs"
                    )
            payload["query"] = query
        else:
            headers = self._get_headers(
                self.JSON_CONTENT_TYPE,
                self.JSON_CONTENT_TYPE
                )
            payload["object"] = self.object_name
            payload["contentType"] = "CSV"
        result = call_salesforce(
            url=url,
            method="POST",
            session=self.session,
            headers=headers,
            data=json.dumps(payload,
                            allow_nan=False
                            ),
            )
        return result.json(object_pairs_hook=OrderedDict)

    def wait_for_job(
            self,
            job_id: str,
            is_query: bool,
            wait: float = 0.5
            ) -> Literal[JobState.job_complete]:
        """Wait for job completion or timeout"""
        expiration_time: datetime.datetime = (
            datetime.datetime.now() +
            datetime.timedelta(seconds=self.DEFAULT_WAIT_TIMEOUT_SECONDS)
            )
        job_status = JobState.in_progress if is_query else JobState.open
        delay_timeout = 0.0
        delay_cnt = 0
        sleep(wait)
        while datetime.datetime.now() < expiration_time:
            job_info = self.get_job(job_id,
                                    is_query
                                    )
            job_status = job_info["state"]
            if job_status in [
                JobState.job_complete,
                JobState.aborted,
                JobState.failed,
                ]:
                if job_status != JobState.job_complete:
                    error_message = job_info.get("errorMessage") or job_info
                    raise SalesforceOperationError(
                        f"Job failure. Response content: {error_message}"
                        )
                return job_status  # JobComplete

            if delay_timeout < self.MAX_CHECK_INTERVAL_SECONDS:
                delay_timeout = wait + math.exp(delay_cnt) / 1000.0
                delay_cnt += 1
            sleep(delay_timeout)
        raise SalesforceOperationError(f"Job timeout. Job status: {job_status}")

    def abort_job(self,
                  job_id: str,
                  is_query: bool
                  ) -> Any:
        """Abort query/ingest job"""
        return self._set_job_state(job_id,
                                   is_query,
                                   JobState.aborted
                                   )

    def close_job(self,
                  job_id: str
                  ) -> Any:
        """Close ingest job"""
        return self._set_job_state(
            job_id,
            False,
            JobState.upload_complete
            )

    def delete_job(self,
                   job_id: str,
                   is_query: bool
                   ) -> Any:
        """Delete query/ingest job"""
        url = self._construct_request_url(job_id,
                                          is_query
                                          )
        headers = self._get_headers()
        result = call_salesforce(
            url=url,
            method="DELETE",
            session=self.session,
            headers=headers
            )
        return result.json(object_pairs_hook=OrderedDict)

    def _set_job_state(self,
                       job_id: str,
                       is_query: bool,
                       state: str
                       ) -> Any:
        """Set job state"""
        url = self._construct_request_url(job_id,
                                          is_query
                                          )
        headers = self._get_headers()
        payload = {
            "state": state
            }
        result = call_salesforce(
            url=url,
            method="PATCH",
            session=self.session,
            headers=headers,
            data=json.dumps(payload,
                            allow_nan=False
                            ),
            )
        return result.json(object_pairs_hook=OrderedDict)

    def get_job(self,
                job_id: str,
                is_query: bool
                ) -> Any:
        """Get job info"""
        url = self._construct_request_url(job_id,
                                          is_query
                                          )

        result = call_salesforce(
            url=url,
            method="GET",
            session=self.session,
            headers=self.headers
            )
        return result.json(object_pairs_hook=OrderedDict)

    def filter_null_bytes(self,
                          b: AnyStr
                          ) -> AnyStr:
        """
        https://github.com/airbytehq/airbyte/issues/8300
        """
        if isinstance(b,
                      str
                      ):
            return b.replace("\x00",
                             ""
                             )
        if isinstance(b,
                      bytes
                      ):
            return b.replace(b"\x00",
                             b""
                             )
        raise TypeError("Expected str or bytes")

    def get_query_results(
            self,
            job_id: str,
            locator: str = "",
            max_records: int = DEFAULT_QUERY_PAGE_SIZE
            ) -> QueryResult:
        """Get results for a query job"""
        url = self._construct_request_url(job_id,
                                          True
                                          ) + "/results"
        params: QueryParameters = {
            "maxRecords": max_records
            }
        if locator and locator != "null":
            params["locator"] = locator
        headers = self._get_headers(
            self.JSON_CONTENT_TYPE,
            self.CSV_CONTENT_TYPE
            )
        result = call_salesforce(
            url=url,
            method="GET",
            session=self.session,
            headers=headers,
            params=params,
            )
        locator = result.headers.get("Sforce-Locator",
                                     ""
                                     )
        if locator == "null":
            locator = ""
        number_of_records = int(result.headers["Sforce-NumberOfRecords"])
        return {
            "locator": locator,
            "number_of_records": number_of_records,
            "records": self.filter_null_bytes(result.content.decode('utf-8')),
            }

    def download_job_data(
            self,
            path: str,
            job_id: str,
            locator: str = "",
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            chunk_size: int = 1024,
            ) -> QueryResult:
        """Get results for a query job"""
        if not os.path.exists(path):
            raise SalesforceBulkV2LoadError(f"Path does not exist: {path}")

        url = self._construct_request_url(job_id,
                                          True
                                          ) + "/results"
        params: QueryParameters = {
            "maxRecords": max_records
            }
        if locator and locator != "null":
            params["locator"] = locator
        headers = self._get_headers(
            self.JSON_CONTENT_TYPE,
            self.CSV_CONTENT_TYPE
            )
        with closing(
                call_salesforce(
                    url=url,
                    method="GET",
                    session=self.session,
                    headers=headers,
                    params=params,
                    stream=True,
                    )
                ) as result, tempfile.NamedTemporaryFile(
            "wb",
            dir=path,
            suffix=".csv",
            delete=False
            ) as bos:
            locator = result.headers.get("Sforce-Locator",
                                         ""
                                         )
            if locator == "null":
                locator = ""
            number_of_records = int(
                result.headers["Sforce-NumberOfRecords"]
                )
            for chunk in result.iter_content(chunk_size=chunk_size):
                bos.write(self.filter_null_bytes(chunk))
            # check the file exists
            if os.path.isfile(bos.name):
                return {
                    "locator": locator,
                    "number_of_records": number_of_records,
                    "file": bos.name,
                    }
            raise SalesforceBulkV2LoadError(
                f"The IO/Error occured while verifying binary data. "
                f"File {bos.name} doesn't exist, url: {url}, "
                )

    def request_query_page(
            self,
            job_id: str,
            locator: str = "",
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            ) -> requests.Response:
        """Issue a single streaming GET for one query results page.

        The response is returned unread so that callers can preserve the
        raw bytes while streaming them to disk.  The caller is responsible
        for closing the response (e.g. via :func:`contextlib.closing`).
        """
        url = self._construct_request_url(job_id,
                                          True
                                          ) + "/results"
        params: QueryParameters = {
            "maxRecords": max_records
            }
        if locator and locator != "null":
            params["locator"] = locator
        headers = self._get_headers(
            self.JSON_CONTENT_TYPE,
            self.CSV_CONTENT_TYPE
            )
        return call_salesforce(
            url=url,
            method="GET",
            session=self.session,
            headers=headers,
            params=params,
            stream=True,
            )

    def upload_job_data(
            self,
            job_id: str,
            data: str,
            content_url: Optional[str] = None
            ) -> None:
        """Upload job data"""
        if not data:
            raise SalesforceBulkV2LoadError("Data is required for ingest jobs")

        # performance reduction here
        data_size = len(data.encode("utf-8"))
        if data_size > MAX_INGEST_JOB_FILE_SIZE:
            raise SalesforceBulkV2LoadError(
                f"Data size {data_size} exceeds the max file size accepted by "
                "Bulk V2 (100 MB)"
                )

        url = (
                content_url or
                self._construct_request_url(job_id,
                                            False
                                            ) + "/batches"
        )
        headers = self._get_headers(
            self.CSV_CONTENT_TYPE,
            self.JSON_CONTENT_TYPE
            )
        result = call_salesforce(
            url=url,
            method="PUT",
            session=self.session,
            headers=headers,
            data=data.encode("utf-8"),
            )
        if result.status_code != http.CREATED:
            raise SalesforceBulkV2LoadError(
                f"Failed to upload job data. Error Code {result.status_code}. "
                f"Response content: {result.content.decode()}"
                )

    def get_ingest_results(self,
                           job_id: str,
                           results_type: str
                           ) -> str:
        """Get record results"""
        url = self._construct_request_url(
            job_id,
            False
            ) + "/" + results_type
        headers = self._get_headers(
            self.JSON_CONTENT_TYPE,
            self.CSV_CONTENT_TYPE
            )
        result = call_salesforce(
            url=url,
            method="GET",
            session=self.session,
            headers=headers
            )
        return result.text

    def download_ingest_results(
            self,
            file: str,
            job_id: str,
            results_type: str,
            chunk_size: int = 1024
            ) -> None:
        """Download record results to a file"""
        url = self._construct_request_url(
            job_id,
            False
            ) + "/" + results_type
        headers = self._get_headers(
            self.JSON_CONTENT_TYPE,
            self.CSV_CONTENT_TYPE
            )
        with closing(
                call_salesforce(
                    url=url,
                    method="GET",
                    session=self.session,
                    headers=headers
                    )
                ) as result, open(file,
                                  "wb"
                                  ) as bos:
            for chunk in result.iter_content(chunk_size=chunk_size):
                bos.write(self.filter_null_bytes(chunk))

        if not os.path.exists(file):
            raise SalesforceBulkV2LoadError(
                f"The IO/Error occured while verifying binary data. "
                f"File {file} doesn't exist, url: {url}, "
                )


# ---------------------------------------------------------------------------
# Resumable, page-verified Bulk 2.0 query download
#
# A query result is a sequence of pages addressed by ``Sforce-Locator``.
# Every page is received as raw bytes into exactly one working file per
# page, parsed with the batch's explicit CSV configuration, and only handed
# to callers once the number of logical data rows matches the service
# reported ``Sforce-NumberOfRecords``.  Truncated attempts leave a raw
# prefix that a versioned re-fetch may append to only when the re-fetched
# prefix is byte-for-byte identical; any version or byte divergence
# voids the prefix and the page is re-received from the same locator.
# ---------------------------------------------------------------------------

RESUME_STATE_SCHEMA = "simple-salesforce.bulk2-resume/1"
RESUME_PARTIAL_SCHEMA = "simple-salesforce.bulk2-partial/1"
DEFAULT_PAGE_CHUNK_SIZE = 64 * 1024
DEFAULT_MAX_PAGE_ATTEMPTS = 10

#: Header names that may carry the page version credential, in preference
#: order.  Salesforce's standard headers are ``Sforce-Locator`` and
#: ``Sforce-NumberOfRecords``; the version credential is additionally read
#: from these common page-version/ETag headers and can be overridden with
#: ``version_header``.
PAGE_VERSION_HEADER_CANDIDATES: Tuple[str, ...] = (
    "Sforce-Page-Version",
    "Sforce-Result-Version",
    "Sforce-Query-Page-Version",
    "Sforce-Page-Etag",
    "Sforce-Version",
    "X-Page-Version",
    "ETag",
    )

PAGE_LOCATOR_HEADER_CANDIDATES: Tuple[str, ...] = (
    "Sforce-Locator",
    "Sforce-Query-Locator",
    )


_ConfigEnumT = TypeVar("_ConfigEnumT", bound=Enum)


def _now_iso() -> str:
    """Return a timezone-aware UTC ISO-8601 timestamp."""
    return datetime.datetime.now(
        datetime.timezone.utc
        ).isoformat(timespec="seconds")


def _coerce_config_enum(
        value: Union[_ConfigEnumT, str],
        enum_cls: Type[_ConfigEnumT],
        ) -> _ConfigEnumT:
    """Normalize an enum-or-string CSV configuration value."""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        return enum_cls(value)
    raise TypeError(
        f"Expected {enum_cls.__name__} or str, got {type(value).__name__}"
        )


def _resolve_csv_config(
        column_delimiter: Union[ColumnDelimiter, str],
        line_ending: Union[LineEnding, str],
        quoting: int,
        ) -> Tuple[int, bool, bool]:
    """Resolve batch CSV configuration to parser primitives.

    Returns the delimiter byte, whether the configured line ending is
    CRLF, and whether quote characters are honored (``csv.QUOTE_NONE``
    disables quote processing).
    """
    delimiter_enum = _coerce_config_enum(
        column_delimiter, ColumnDelimiter
        )
    line_ending_enum = _coerce_config_enum(line_ending, LineEnding)
    delimiter_char = _delimiter_char[delimiter_enum]
    return (
        ord(delimiter_char),
        line_ending_enum is LineEnding.CRLF,
        quoting != csv.QUOTE_NONE,
        )


def _header_value(
        headers: Any,
        name: str,
        ) -> Optional[str]:
    """Case-insensitive-ish header lookup supporting dict/Response headers."""
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except AttributeError:
        value = None
    if value is not None:
        return str(value)
    if isinstance(headers, MutableMapping):
        lowered = name.lower()
        for key, item in headers.items():
            if str(key).lower() == lowered:
                return str(item)
    return None


@dataclasses.dataclass(frozen=True)
class PageHeaders:
    """Headers actually returned for one page request."""

    locator: str
    number_of_records: int
    version: Optional[str]
    version_header: Optional[str]


def parse_query_page_headers(
        headers: Any,
        version_header: Optional[str] = None,
        ) -> PageHeaders:
    """Extract locator, record count and page version credential."""
    locator = ""
    for candidate in PAGE_LOCATOR_HEADER_CANDIDATES:
        value = _header_value(headers, candidate)
        if value is not None:
            locator = value
            break
    if locator == "null":
        locator = ""

    count_raw = _header_value(headers, "Sforce-NumberOfRecords")
    if count_raw is None:
        raise SalesforceBulkV2LoadError(
            "Bulk 2.0 results response is missing "
            "'Sforce-NumberOfRecords' header"
            )
    number_of_records = int(count_raw)

    version: Optional[str] = None
    version_header_used: Optional[str] = None
    if version_header:
        version_value = _header_value(headers, version_header)
        if version_value is not None and version_value != "":
            version = version_value
            version_header_used = version_header
    if version is None:
        for candidate in PAGE_VERSION_HEADER_CANDIDATES:
            version_value = _header_value(headers, candidate)
            if version_value and version_value != "":
                version = version_value
                version_header_used = candidate
                break
    if version is None and isinstance(headers, MutableMapping):
        for key, value in headers.items():
            key_lower = str(key).lower()
            if (
                    value and
                    "version" in key_lower and
                    (key_lower.startswith("sforce-") or
                     key_lower.startswith("x-") or
                     key_lower == "etag")
                    ):
                version = str(value)
                version_header_used = str(key)
                break
    return PageHeaders(
        locator=locator,
        number_of_records=number_of_records,
        version=version,
        version_header=version_header_used,
        )


@dataclasses.dataclass(frozen=True)
class CsvPageReport:
    """Result of validating a complete raw page."""

    byte_length: int
    header_byte_range: Optional[Tuple[int, int]]
    record_byte_ranges: Tuple[Tuple[int, int], ...]
    record_count: int
    unterminated_quote_offset: Optional[int]


class _ByteCsvInspector:
    """Streaming CSV scanner over raw bytes with exact byte ranges.

    All CSV structural characters (``"``, the configured delimiter and
    CR/LF) are ASCII, and UTF-8 continuation bytes are always >= ``0x80``,
    so scanning bytes directly preserves UTF-8 content exactly and never
    re-encodes the received prefix.  The scanner is stateful across
    ``feed`` calls, which lets a resumed page continue the same CSV state
    machine after a network truncation.
    """

    def __init__(
            self,
            delimiter_byte: int = ord(","),
            crlf_line_ending: bool = True,
            quote_aware: bool = True,
            ) -> None:
        self.delimiter_byte = delimiter_byte
        self.crlf_line_ending = crlf_line_ending
        self.quote_aware = quote_aware
        self.pos = 0
        self.in_quotes = False
        self.quote_pending = False
        self.after_cr = False
        self.quote_open_offset: Optional[int] = None
        self.record_start = 0
        self.record_has_data = False
        self.header_byte_range: Optional[Tuple[int, int]] = None
        self.record_byte_ranges: List[Tuple[int, int]] = []
        self.record_count = 0
        self.unterminated_quote_offset: Optional[int] = None

    def _emit_record(self, end_offset: int) -> None:
        if self.record_has_data:
            record_range = (self.record_start, end_offset)
            if self.header_byte_range is None:
                self.header_byte_range = record_range
            else:
                self.record_byte_ranges.append(record_range)
                self.record_count += 1
        self.record_start = end_offset
        self.record_has_data = False

    def _outside_newline(
            self,
            byte: int,
            offset: int,
            ) -> None:
        if byte == 0x0D:  # CR: wait for a possible LF to form CRLF
            self.after_cr = True
        elif byte == 0x0A:  # LF (possibly completing a CRLF)
            self.after_cr = False
            self._emit_record(offset + 1)

    def feed(self, chunk: bytes) -> None:
        data = chunk
        base = self.pos
        index = 0
        length = len(data)
        while index < length:
            byte = data[index]
            offset = base + index

            if self.quote_pending:
                # Previous byte was a quote inside an open quoted field;
                # this byte decides whether it is an escaped quote ("") or
                # the closing quote of the field.
                self.quote_pending = False
                if byte == 0x22 and self.quote_aware:
                    self.record_has_data = True
                elif self.quote_aware and byte == self.delimiter_byte:
                    self.in_quotes = False
                    self.record_has_data = True
                elif byte in (0x0D, 0x0A):
                    self.in_quotes = False
                    self.record_has_data = True
                    self._outside_newline(byte, offset)
                else:
                    # Lenient handling matching csv.reader: a quote may be
                    # followed by ordinary field content.
                    self.in_quotes = False
                    self.record_has_data = True
                    if byte == self.delimiter_byte:
                        pass
                    elif byte in (0x0D, 0x0A):
                        self._outside_newline(byte, offset)
                    else:
                        self.record_has_data = True
                index += 1
                continue

            if self.in_quotes:
                if self.quote_aware and byte == 0x22:
                    self.quote_pending = True
                else:
                    # Delimiters, CR/LF (including CRLF inside a quoted
                    # field) and UTF-8 bytes are all field data here.
                    self.record_has_data = True
                index += 1
                continue

            if self.after_cr:
                self.after_cr = False
                if byte == 0x0A:
                    # CRLF record terminator spanning two feed blocks.
                    self._emit_record(offset + 1)
                    index += 1
                    continue
                # Bare CR is itself a record terminator; the current byte
                # starts the next record and is processed below.
                self._emit_record(offset)

            if self.quote_aware and byte == 0x22:
                self.in_quotes = True
                self.quote_open_offset = offset
                self.record_has_data = True
            elif byte == self.delimiter_byte:
                self.record_has_data = True
            elif byte == 0x0D:
                self._outside_newline(byte, offset)
            elif byte == 0x0A:
                self._outside_newline(byte, offset)
            else:
                self.record_has_data = True
            index += 1
        self.pos += length

    def finish(self, byte_length: Optional[int] = None) -> CsvPageReport:
        total = self.pos if byte_length is None else byte_length
        if self.in_quotes and not self.quote_pending:
            self.unterminated_quote_offset = self.quote_open_offset
        if self.after_cr:
            # Trailing bare CR terminates the final record.
            self._emit_record(total)
        elif self.record_has_data or self.quote_pending:
            # Final record without a trailing line ending; a pending quote
            # is the closing quote at EOF and is therefore valid.
            self._emit_record(total)
        return CsvPageReport(
            byte_length=total,
            header_byte_range=self.header_byte_range,
            record_byte_ranges=tuple(self.record_byte_ranges),
            record_count=self.record_count,
            unterminated_quote_offset=self.unterminated_quote_offset,
            )


def inspect_csv_page_file(
        path: str,
        column_delimiter: Union[ColumnDelimiter, str] = ColumnDelimiter.COMMA,
        line_ending: Union[LineEnding, str] = LineEnding.LF,
        quoting: int = csv.QUOTE_MINIMAL,
        chunk_size: int = DEFAULT_PAGE_CHUNK_SIZE,
        ) -> CsvPageReport:
    """Validate a complete raw CSV page from disk with bounded memory."""
    delimiter_byte, _crlf, quote_aware = _resolve_csv_config(
        column_delimiter, line_ending, quoting
        )
    inspector = _ByteCsvInspector(
        delimiter_byte=delimiter_byte,
        crlf_line_ending=_crlf,
        quote_aware=quote_aware,
        )
    byte_length = os.path.getsize(path)
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            inspector.feed(block)
    return inspector.finish(byte_length)


def iter_csv_page_rows(
        path: str,
        column_delimiter: Union[ColumnDelimiter, str] = ColumnDelimiter.COMMA,
        line_ending: Union[LineEnding, str] = LineEnding.LF,
        quoting: int = csv.QUOTE_MINIMAL,
        ) -> Generator[List[str], None, None]:
    """Yield logical CSV rows (including the header) from a raw page.

    Uses :mod:`csv` with ``newline=''`` so quoted fields containing the
    configured line ending (including CRLF inside quotes) are parsed as
    single logical rows.
    """
    delimiter_enum = _coerce_config_enum(
        column_delimiter, ColumnDelimiter
        )
    delimiter_char = _delimiter_char[delimiter_enum]
    with open(path, "r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(
            handle,
            delimiter=delimiter_char,
            quoting=quoting,
            )
        for row in reader:
            yield row


@dataclasses.dataclass
class PageReceipt:
    """Accepted page: raw byte interval, confirmed count and next position."""

    index: int
    job_id: str
    request_locator: str
    locator: str
    number_of_records: int
    record_count: int
    raw_file: str
    byte_length: int
    header_byte_range: Optional[List[int]]
    record_byte_ranges: List[List[int]]
    version: Optional[str] = None
    version_header: Optional[str] = None
    raw_relpath: Optional[str] = None
    attempts: int = 1
    resumed: bool = False
    divergences: List[Dict[str, Any]] = dataclasses.field(
        default_factory=list
        )
    accepted_at: str = ""
    status: str = "accepted"

    @property
    def job(self) -> str:
        """Alias for :attr:`job_id` (the job that served the page)."""
        return self.job_id

    @property
    def next_locator(self) -> str:
        """Alias for :attr:`locator`, the continuation position."""
        return self.locator

    @property
    def page_version(self) -> Optional[str]:
        """Alias for the returned page version credential."""
        return self.version

    @property
    def byte_ranges(self) -> List[List[int]]:
        """Alias for :attr:`record_byte_ranges`."""
        return self.record_byte_ranges

    def __getitem__(self, key: str) -> Any:
        mapping: Dict[str, Any] = {
            "index": self.index,
            "job": self.job_id,
            "job_id": self.job_id,
            "locator": self.locator,
            "next_locator": self.locator,
            "request_locator": self.request_locator,
            "requested_locator": self.request_locator,
            "number_of_records": self.number_of_records,
            "service_record_count": self.number_of_records,
            "record_count": self.record_count,
            "version": self.version,
            "page_version": self.version,
            "version_credential": self.version,
            "version_header": self.version_header,
            "raw_file": self.raw_file,
            "file": self.raw_file,
            "byte_length": self.byte_length,
            "header_byte_range": self.header_byte_range,
            "record_byte_ranges": self.record_byte_ranges,
            "byte_ranges": self.record_byte_ranges,
            "ranges": self.record_byte_ranges,
            "attempts": self.attempts,
            "resumed": self.resumed,
            "divergences": self.divergences,
            "accepted_at": self.accepted_at,
            "status": self.status,
            }
        if key in mapping:
            return mapping[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        """Mapping-style access with a default (like ``dict.get``)."""
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: MutableMapping[str, Any]) -> "PageReceipt":
        return cls(
            index=int(data["index"]),
            job_id=str(data["job_id"]),
            request_locator=str(data.get("request_locator", "")),
            locator=str(data.get("locator", "")),
            number_of_records=int(data["number_of_records"]),
            record_count=int(data["record_count"]),
            raw_file=str(data["raw_file"]),
            byte_length=int(data["byte_length"]),
            header_byte_range=(
                list(data["header_byte_range"])
                if data.get("header_byte_range") is not None
                else None
                ),
            record_byte_ranges=[
                list(item) for item in data.get("record_byte_ranges", [])
                ],
            version=data.get("version"),
            version_header=data.get("version_header"),
            raw_relpath=data.get("raw_relpath"),
            attempts=int(data.get("attempts", 1)),
            resumed=bool(data.get("resumed", False)),
            divergences=list(data.get("divergences", [])),
            accepted_at=str(data.get("accepted_at", "")),
            status=str(data.get("status", "accepted")),
            )


@dataclasses.dataclass(frozen=True)
class _AttemptOutcome:
    headers: PageHeaders
    size: int
    resumed: bool


class _PageReceiveInterrupted(Exception):
    """Internal signal: a page stream ended before the page was complete."""

    def __init__(
            self,
            headers: PageHeaders,
            size: int,
            cause: Optional[BaseException] = None,
            ) -> None:
        self.headers = headers
        self.size = size
        self.cause = cause
        super().__init__(f"Page receive interrupted after {size} bytes")


@dataclasses.dataclass(frozen=True)
class _PrefixInfo:
    locator: str
    bytes: int
    version: Optional[str]
    version_header: Optional[str]


def _first_byte_difference(expected: bytes, actual: bytes) -> int:
    limit = min(len(expected), len(actual))
    for index in range(limit):
        if expected[index] != actual[index]:
            return index
    return limit


def _byte_repr(value: Optional[Union[bytes, str]]) -> Any:
    if isinstance(value, bytes):
        return list(value)
    return value


class ResumablePageDownloader:
    """Durable, resumable and page-verified Bulk 2.0 query downloader.

    The download state (manifest plus one raw byte file per accepted page)
    lives in ``state_dir``.  Accepted pages are committed to the manifest
    only after the complete raw CSV passes row-count and structure checks;
    in-flight pages are never exposed through :attr:`receipts` or
    :meth:`run`.

    Typical usage::

        downloader = ResumablePageDownloader(
            client=sf.bulk2.Contact._client,
            job_id=job_id,
            state_dir="./bulk2-state/job-1",
            column_delimiter=ColumnDelimiter.COMMA,
            line_ending=LineEnding.CRLF,
        )
        for receipt in downloader.run():
            ...  # receipt.record_byte_ranges, receipt.record_count, ...

    A later process can reopen the same state with
    :meth:`load` and call :meth:`verify_receipts` before continuing.
    """

    def __init__(
            self,
            client: Any,
            job_id: str,
            state_dir: str,
            *,
            column_delimiter: Union[ColumnDelimiter, str] = ColumnDelimiter.COMMA,
            line_ending: Union[LineEnding, str] = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            chunk_size: Optional[int] = None,
            max_page_attempts: Optional[int] = None,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> None:
        self.client = client
        self.job_id = job_id
        self.state_dir = os.path.abspath(state_dir)
        self.pages_dir = os.path.join(self.state_dir, "pages")
        self.manifest_path = os.path.join(self.state_dir, "state.json")
        self.on_event = on_event

        os.makedirs(self.pages_dir, exist_ok=True)
        manifest = self._read_manifest()
        if manifest is not None:
            if manifest.get("job_id") != job_id:
                raise SalesforceBulk2DownloadStateError(
                    f"State in {self.state_dir} belongs to job "
                    f"{manifest.get('job_id')!r}, not {job_id!r}"
                    )
            config = manifest.get("config", {})
            self.column_delimiter = _coerce_config_enum(
                config.get("column_delimiter", column_delimiter),
                ColumnDelimiter,
                )
            self.line_ending = _coerce_config_enum(
                config.get("line_ending", line_ending),
                LineEnding,
                )
            self.quoting = int(config.get("quoting", quoting))
            self.max_records = int(config.get("max_records", max_records))
            self.chunk_size = max(
                1,
                int(chunk_size
                    if chunk_size is not None
                    else config.get("chunk_size", DEFAULT_PAGE_CHUNK_SIZE)),
                )
            self.max_page_attempts = max(
                1,
                int(max_page_attempts
                    if max_page_attempts is not None
                    else config.get(
                        "max_page_attempts", DEFAULT_MAX_PAGE_ATTEMPTS)),
                )
            self.version_header_name = (
                version_header or config.get("version_header")
                )
            self._manifest = manifest
            self._receipts = [
                PageReceipt.from_dict(page)
                for page in manifest.get("pages", [])
                ]
            self._locator = str(manifest.get("current_locator", "") or "")
            self._finished = bool(manifest.get("finished", False))
        else:
            self.column_delimiter = _coerce_config_enum(
                column_delimiter, ColumnDelimiter
                )
            self.line_ending = _coerce_config_enum(
                line_ending, LineEnding
                )
            self.quoting = quoting
            self.max_records = max_records
            self.chunk_size = max(
                1, int(chunk_size if chunk_size is not None
                       else DEFAULT_PAGE_CHUNK_SIZE)
                )
            self.max_page_attempts = max(
                1, int(max_page_attempts if max_page_attempts is not None
                       else DEFAULT_MAX_PAGE_ATTEMPTS)
                )
            self.version_header_name = version_header
            self._receipts = []
            self._locator = ""
            self._finished = False
            self._manifest = {
                "schema": RESUME_STATE_SCHEMA,
                "job_id": job_id,
                "config": self._config_dict(),
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
                "finished": False,
                "current_locator": "",
                "pages": [],
                }
            self._save_manifest()

    @classmethod
    def load(
            cls,
            state_dir: str,
            client: Any = None,
            *,
            chunk_size: Optional[int] = None,
            max_page_attempts: Optional[int] = None,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> "ResumablePageDownloader":
        """Reopen a download state directory created by this class."""
        manifest_path = os.path.join(state_dir, "state.json")
        if not os.path.isfile(manifest_path):
            raise SalesforceBulk2DownloadStateError(
                f"No resumable download state at {manifest_path}"
                )
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        return cls(
            client,
            str(manifest["job_id"]),
            state_dir,
            chunk_size=chunk_size,
            max_page_attempts=max_page_attempts,
            version_header=version_header,
            on_event=on_event,
            )

    def _config_dict(self) -> Dict[str, Any]:
        return {
            "column_delimiter": str(self.column_delimiter.value),
            "line_ending": str(self.line_ending.value),
            "quoting": int(self.quoting),
            "max_records": int(self.max_records),
            "chunk_size": int(self.chunk_size),
            "max_page_attempts": int(self.max_page_attempts),
            "version_header": self.version_header_name,
            }

    def _read_manifest(self) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(self.manifest_path):
            return None
        with open(self.manifest_path, "r", encoding="utf-8") as handle:
            loaded: Dict[str, Any] = json.load(handle)
        return loaded

    def _save_manifest(self) -> None:
        self._manifest["updated_at"] = _now_iso()
        self._manifest["pages"] = [
            receipt.to_dict() for receipt in self._receipts
            ]
        self._manifest["current_locator"] = self._locator
        self._manifest["finished"] = self._finished
        temporary_path = self.manifest_path + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(self._manifest, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, self.manifest_path)

    def _emit(self, event: str, payload: Dict[str, Any]) -> None:
        if self.on_event is None:
            return
        event_payload = {"event": event, "at": _now_iso(), **payload}
        self.on_event(event_payload)

    @property
    def receipts(self) -> List[PageReceipt]:
        """Accepted page receipts only; incomplete pages are absent."""
        return list(self._receipts)

    @property
    def locator(self) -> str:
        """The locator that the next page request will use."""
        return self._locator

    @property
    def finished(self) -> bool:
        """True once the terminal zero-next-locator page is accepted."""
        return self._finished

    def verify_receipts(self) -> List[Dict[str, Any]]:
        """Re-parse every accepted raw page and confirm its receipt.

        This makes a reopened download state verifiable against the
        original receipt confirmations without any network access.
        """
        results: List[Dict[str, Any]] = []
        for receipt in self._receipts:
            raw_path = receipt.raw_file
            if not os.path.isfile(raw_path):
                if receipt.raw_relpath:
                    raw_path = os.path.join(
                        self.state_dir, receipt.raw_relpath
                        )
            if not os.path.isfile(raw_path):
                raise SalesforceBulk2DownloadStateError(
                    f"Raw page bytes missing for receipt {receipt.index}: "
                    f"{receipt.raw_file}"
                    )
            report = inspect_csv_page_file(
                raw_path,
                column_delimiter=self.column_delimiter,
                line_ending=self.line_ending,
                quoting=self.quoting,
                chunk_size=self.chunk_size,
                )
            ranges_match = [
                list(item) for item in report.record_byte_ranges
                ] == receipt.record_byte_ranges
            header_match = (
                list(report.header_byte_range)
                if report.header_byte_range is not None
                else None
            ) == receipt.header_byte_range
            count_match = report.record_count == receipt.record_count
            size_match = report.byte_length == receipt.byte_length
            ok = (
                ranges_match and header_match and count_match and size_match
                and report.unterminated_quote_offset is None
                )
            result = {
                "index": receipt.index,
                "raw_file": raw_path,
                "ok": ok,
                "record_count": report.record_count,
                "service_count": receipt.number_of_records,
                "byte_length": report.byte_length,
                "record_ranges": [
                    list(item) for item in report.record_byte_ranges
                    ],
                }
            results.append(result)
            if not ok:
                raise SalesforceBulk2DownloadStateError(
                    f"Receipt {receipt.index} verification failed for "
                    f"job {self.job_id!r}: count_match={count_match}, "
                    f"ranges_match={ranges_match}, "
                    f"header_match={header_match}, size_match={size_match}"
                    )
        return results

    def run(self) -> Generator[PageReceipt, None, None]:
        """Download and accept pages until the terminal page.

        Yields one :class:`PageReceipt` per validated page in occurrence
        order.  Truncated and divergent attempts are retried internally;
        CSV validation failures raise and leave the page uncommitted.
        """
        while not self._finished:
            receipt = self.download_next_page()
            if receipt is None:
                break
            yield receipt

    def download_next_page(self) -> Optional[PageReceipt]:
        """Receive, validate and commit exactly one page at ``locator``."""
        if self._finished:
            return None
        if self.client is None:
            raise SalesforceBulk2DownloadStateError(
                "A client/session is required to download new pages; "
                "use ResumablePageDownloader.load(..., client=...) or call "
                "verify_receipts()"
                )

        index = len(self._receipts)
        request_locator = self._locator
        sequence = f"{index:04d}"
        tmp_path = os.path.join(
            self.pages_dir, f"page-{sequence}.raw.tmp"
            )
        final_path = os.path.join(
            self.pages_dir, f"page-{sequence}.raw"
            )
        partial_path = os.path.join(
            self.pages_dir, f"page-{sequence}.partial.json"
            )

        divergences: List[Dict[str, Any]] = []
        attempts = 0
        used_resume = False
        last_error: Optional[BaseException] = None

        while True:
            attempts += 1
            if attempts > self.max_page_attempts:
                raise SalesforceBulkV2LoadError(
                    f"Giving up on job {self.job_id} locator "
                    f"{request_locator!r} after {self.max_page_attempts} "
                    f"attempts; last error: {last_error!r}"
                    )

            prefix = self._read_partial(partial_path, request_locator)
            if prefix is not None:
                used_resume = True

            try:
                outcome = self._receive_once(
                    request_locator, tmp_path, prefix
                    )
            except SalesforceBulk2PagePrefixDivergence as divergence:
                divergence_report = self._divergence_report(
                    divergence, attempts
                    )
                divergences.append(divergence_report)
                self._emit("page_prefix_divergence", divergence_report)
                # The prefix and its continuation eligibility are void;
                # remove the stale original and re-receive this position
                # from scratch.  Already accepted pages are untouched.
                self._discard_prefix(tmp_path, partial_path)
                used_resume = False
                last_error = divergence
                continue
            except _PageReceiveInterrupted as interrupted:
                last_error = interrupted.cause or interrupted
                self._write_partial(
                    partial_path,
                    request_locator,
                    interrupted.size,
                    interrupted.headers,
                    )
                self._emit(
                    "page_truncated",
                    {
                        "request_locator": request_locator,
                        "attempt": attempts,
                        "bytes_received": interrupted.size,
                        "version": interrupted.headers.version,
                        "error": repr(interrupted.cause
                                     or interrupted),
                        },
                    )
                continue
            except (requests.RequestException, OSError,
                    http.HTTPException, ConnectionError) as exc:
                last_error = exc
                # The response headers were not available; if a prefix
                # file exists from an earlier attempt keep its marker.
                if prefix is not None and os.path.isfile(tmp_path):
                    self._write_partial(
                        partial_path,
                        request_locator,
                        os.path.getsize(tmp_path),
                        PageHeaders(
                            locator=request_locator,
                            number_of_records=0,
                            version=prefix.version,
                            version_header=prefix.version_header,
                            ),
                        )
                self._emit(
                    "page_truncated",
                    {
                        "request_locator": request_locator,
                        "attempt": attempts,
                        "error": repr(exc),
                        },
                    )
                continue

            report = inspect_csv_page_file(
                tmp_path,
                column_delimiter=self.column_delimiter,
                line_ending=self.line_ending,
                quoting=self.quoting,
                chunk_size=self.chunk_size,
                )

            if report.unterminated_quote_offset is not None:
                raise SalesforceBulk2UnterminatedQuote(
                    self.job_id,
                    request_locator,
                    report.unterminated_quote_offset,
                    tmp_path,
                    )
            if report.record_count != outcome.headers.number_of_records:
                raise SalesforceBulk2RecordCountMismatch(
                    self.job_id,
                    request_locator,
                    outcome.headers.number_of_records,
                    report.record_count,
                    tmp_path,
                    )

            os.replace(tmp_path, final_path)
            if os.path.isfile(partial_path):
                os.remove(partial_path)

            receipt = PageReceipt(
                index=index,
                job_id=self.job_id,
                request_locator=request_locator,
                locator=outcome.headers.locator,
                number_of_records=outcome.headers.number_of_records,
                record_count=report.record_count,
                raw_file=final_path,
                byte_length=report.byte_length,
                header_byte_range=(
                    list(report.header_byte_range)
                    if report.header_byte_range is not None
                    else None
                    ),
                record_byte_ranges=[
                    list(record_range)
                    for record_range in report.record_byte_ranges
                    ],
                version=outcome.headers.version,
                version_header=outcome.headers.version_header,
                raw_relpath=os.path.relpath(
                    final_path, self.state_dir
                    ),
                attempts=attempts,
                resumed=used_resume,
                divergences=divergences,
                accepted_at=_now_iso(),
                )
            self._receipts.append(receipt)
            self._locator = receipt.locator
            self._finished = receipt.locator == ""
            self._save_manifest()
            self._emit("page_accepted", receipt.to_dict())
            return receipt

    def _receive_once(
            self,
            locator: str,
            tmp_path: str,
            prefix: Optional[_PrefixInfo],
            ) -> _AttemptOutcome:
        """Perform one HTTP attempt, preserving raw bytes to ``tmp_path``."""
        response = self.client.request_query_page(
            self.job_id, locator, self.max_records
            )
        try:
            headers = parse_query_page_headers(
                getattr(response, "headers", None),
                self.version_header_name,
                )
            if (
                    prefix is not None and prefix.version and
                    headers.version and
                    prefix.version != headers.version
                    ):
                divergence = SalesforceBulk2PagePrefixDivergence(
                    self.job_id,
                    locator,
                    reason="version",
                    offset=0,
                    expected=prefix.version,
                    actual=headers.version,
                    prefix_length=prefix.bytes,
                    )
                divergence.headers = headers
                raise divergence

            stored_prefix: Optional[_PrefixInfo] = None
            if (
                    prefix is not None and prefix.bytes > 0 and
                    os.path.isfile(tmp_path)
                    ):
                stored_prefix = prefix
            raw_handle = open(
                tmp_path,
                "r+b" if stored_prefix is not None else "wb",
                )
            prefix_handle = (
                open(tmp_path, "rb")
                if stored_prefix is not None else None
                )
            try:
                if stored_prefix is not None:
                    raw_handle.seek(0, os.SEEK_END)
                remaining = (
                    stored_prefix.bytes
                    if stored_prefix is not None else 0
                    )
                verified = 0
                try:
                    for chunk in response.iter_content(
                            chunk_size=self.chunk_size
                            ):
                        if not chunk:
                            continue
                        if stored_prefix is not None and remaining > 0:
                            assert prefix_handle is not None
                            compare_length = min(
                                len(chunk), remaining
                                )
                            expected_prefix = prefix_handle.read(
                                compare_length
                                )
                            actual_part = chunk[:compare_length]
                            if expected_prefix != actual_part:
                                difference = _first_byte_difference(
                                    expected_prefix, actual_part
                                    )
                                divergence = (
                                    SalesforceBulk2PagePrefixDivergence(
                                        self.job_id,
                                        locator,
                                        reason="bytes",
                                        offset=verified + difference,
                                        expected=expected_prefix[
                                            difference:difference + 1
                                            ],
                                        actual=actual_part[
                                            difference:difference + 1
                                            ],
                                        prefix_length=stored_prefix.bytes,
                                        )
                                    )
                                divergence.headers = headers
                                raise divergence
                            verified += compare_length
                            remaining -= compare_length
                            tail = chunk[compare_length:]
                            if tail:
                                raw_handle.write(tail)
                        else:
                            raw_handle.write(chunk)
                except SalesforceBulk2PagePrefixDivergence:
                    raise
                except Exception as exc:  # network truncation / reset
                    raw_handle.flush()
                    raise _PageReceiveInterrupted(
                        headers, os.path.getsize(tmp_path), exc
                        ) from exc
                raw_handle.flush()
            finally:
                raw_handle.close()
                if prefix_handle is not None:
                    prefix_handle.close()

            size = os.path.getsize(tmp_path)
            if stored_prefix is not None and remaining > 0:
                # The re-fetch ended before covering the stored prefix;
                # treat it as another truncation of this position.
                raise _PageReceiveInterrupted(
                    headers, size,
                    EOFError("re-fetch ended before the stored prefix "
                             "was verified"),
                    )
            return _AttemptOutcome(
                headers=headers,
                size=size,
                resumed=stored_prefix is not None,
                )
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def _read_partial(
            self,
            partial_path: str,
            request_locator: str,
            ) -> Optional[_PrefixInfo]:
        if not os.path.isfile(partial_path):
            return None
        try:
            with open(partial_path, "r", encoding="utf-8") as handle:
                marker = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        if marker.get("schema") != RESUME_PARTIAL_SCHEMA:
            return None
        if str(marker.get("locator", "")) != request_locator:
            return None
        prefix_bytes = int(marker.get("bytes", 0))
        raw_tmp = partial_path.replace(".partial.json", ".raw.tmp")
        if not os.path.isfile(raw_tmp) or \
                os.path.getsize(raw_tmp) != prefix_bytes:
            return None
        return _PrefixInfo(
            locator=request_locator,
            bytes=prefix_bytes,
            version=marker.get("version"),
            version_header=marker.get("version_header"),
            )

    def _write_partial(
            self,
            partial_path: str,
            request_locator: str,
            size: int,
            headers: PageHeaders,
            ) -> None:
        marker = {
            "schema": RESUME_PARTIAL_SCHEMA,
            "job_id": self.job_id,
            "locator": request_locator,
            "bytes": int(size),
            "version": headers.version,
            "version_header": headers.version_header,
            "updated_at": _now_iso(),
            }
        temporary_path = partial_path + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(marker, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, partial_path)

    @staticmethod
    def _discard_prefix(tmp_path: str, partial_path: str) -> None:
        for path in (tmp_path, partial_path):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    @staticmethod
    def _divergence_report(
            divergence: SalesforceBulk2PagePrefixDivergence,
            attempt: int,
            ) -> Dict[str, Any]:
        headers = getattr(divergence, "headers", None)
        return {
            "kind": "page_prefix_divergence",
            "reason": divergence.reason,
            "offset": divergence.offset,
            "expected": _byte_repr(divergence.expected),
            "actual": _byte_repr(divergence.actual),
            "prefix_length": divergence.prefix_length,
            "request_locator": divergence.locator,
            "attempt": attempt,
            "reported_next_locator": (
                headers.locator if headers is not None else None
                ),
            "reported_number_of_records": (
                headers.number_of_records
                if headers is not None else None
                ),
            "reported_version": (
                headers.version if headers is not None else None
                ),
            "at": _now_iso(),
            }


class SFBulk2Type:
    """Interface to Bulk 2.0 API functions"""

    def __init__(
            self,
            object_name: str,
            bulk2_url: str,
            headers: Dict[str, str],
            session: Session
            ):
        """Initialize the instance with the given parameters.

        Arguments:

        * object_name -- the name of the type of SObject this represents,
                         e.g. `Lead` or `Contact`
        * bulk2_url -- API endpoint set in Salesforce instance
        * headers -- bulk API headers
        * session -- Custom requests session, created in calling code. This
                     enables the use of requests Session features not otherwise
                     exposed by simple_salesforce.
        """
        self.object_name = object_name
        self.bulk2_url = bulk2_url
        self.session = session
        self.headers = headers
        self._client = _Bulk2Client(object_name,
                                    bulk2_url,
                                    headers,
                                    session
                                    )

    def _upload_data(
            self,
            operation: Operation,
            data: Union[str, Tuple[int, str]],
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            external_id_field: Optional[str] = None,
            wait: int = 5,
            ) -> Dict[str, int]:
        """Upload data to Salesforce"""
        unpacked_data: str
        if isinstance(data,
                      tuple
                      ):
            total, unpacked_data = data
        else:
            total = _count_csv(
                data=data,
                line_ending=line_ending,
                skip_header=True
                )
            unpacked_data = data
        res = self._client.create_job(
            operation,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            external_id_field=external_id_field,
            )
        job_id = res["id"]
        try:
            if res["state"] == JobState.open:
                self._client.upload_job_data(job_id,
                                             unpacked_data
                                             )
                self._client.close_job(job_id)
                self._client.wait_for_job(job_id,
                                          False,
                                          wait
                                          )
                res = self._client.get_job(job_id,
                                           False
                                           )
                return {
                    "numberRecordsFailed": int(res["numberRecordsFailed"]),
                    "numberRecordsProcessed": int(
                        res["numberRecordsProcessed"]
                        ),
                    "numberRecordsTotal": int(total),
                    "job_id": job_id,
                    }
            raise SalesforceBulkV2LoadError(
                f"Failed to upload job data. Response content: {res}"
                )
        except Exception:
            res = self._client.get_job(job_id,
                                       False
                                       )
            if res["state"] in (
                    JobState.upload_complete,
                    JobState.in_progress,
                    JobState.open,
                    ):
                self._client.abort_job(job_id,
                                       False
                                       )
            raise

    def _constrain_id_only(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            **kwargs,
    ):
        header = _get_csv_fieldnames(
            filename=csv_file,
            records=records,
            column_delimiter=kwargs["column_delimiter"],
            line_ending=kwargs["line_ending"],
            quoting=kwargs["quoting"]
        )
        if header != ["Id"]:
            raise SalesforceBulkV2LoadError(
                f"InvalidBatch: The 'delete/hard_delete' batch must contain "
                f"only 'Id', {header}"
                )


    # pylint:disable=too-many-locals
    def _upload_file(
            self,
            operation: Operation,
            csv_file: Optional[str] = None,
            records: Optional[str] = None,
            batch_size: Optional[int] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            external_id_field: Optional[str] = None,
            concurrency: int = 1,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """Upload csv file to Salesforce"""
        if csv_file and records:
            raise SalesforceBulkV2LoadError("Cannot include both file and "
                                            "records"
                                            )
        elif csv_file:
            if not os.path.exists(csv_file):
                raise SalesforceBulkV2LoadError(csv_file + " not found.")
        elif records:
            pass
        else:
            raise SalesforceBulkV2LoadError("Must include either file or records")

        results = []
        workers = min(concurrency,
                      MAX_INGEST_JOB_PARALLELISM
                      )
        split_data = _split_csv(filename=csv_file,
                                max_records=batch_size,
                                line_ending=line_ending,
                                column_delimiter=column_delimiter,
                                quoting=quoting
                                ) \
            if \
            csv_file else _split_csv(records=records,
                                     max_records=batch_size,
                                     line_ending=line_ending,
                                     column_delimiter=column_delimiter,
                                     quoting=quoting
                                     )
        if workers == 1:
            for data in split_data:
                result = self._upload_data(
                    operation,
                    data,
                    column_delimiter,
                    line_ending,
                    external_id_field,
                    wait,
                    )
                results.append(result)
        else:
            # OOM is possible if the file is too large
            for chunks in chunked(split_data,
                                  n=workers
                                  ):
                workers = min(workers,
                              len(chunks)
                              )
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    multi_thread_worker = partial(
                        self._upload_data,
                        operation,
                        column_delimiter=column_delimiter,
                        line_ending=line_ending,
                        external_id_field=external_id_field,
                        wait=wait,
                        )
                    _results = pool.map(multi_thread_worker,
                                        chunks
                                        )
                results.extend(list(_results))
        return results

    def delete(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            batch_size: Optional[int] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            external_id_field: Optional[str] = None,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """soft delete records"""
        self._constrain_id_only(
            csv_file=csv_file,
            records=records,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
        )
        return self._upload_file(
            Operation.delete,
            csv_file=csv_file,
            records=_convert_dict_to_csv(
                records,
                column_delimiter=column_delimiter,
                line_ending=line_ending,
                quoting=quoting
                ),
            batch_size=batch_size,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            external_id_field=external_id_field,
            wait=wait,
            )

    def insert(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            batch_size: Optional[int] = None,
            concurrency: int = 1,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """insert records"""
        return self._upload_file(
            Operation.insert,
            csv_file=csv_file,
            records=_convert_dict_to_csv(
                records,
                column_delimiter=column_delimiter,
                line_ending=line_ending,
                quoting=quoting
                ),
            batch_size=batch_size,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            concurrency=concurrency,
            wait=wait,
            )

    def upsert(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            external_id_field: str = 'Id',
            batch_size: Optional[int] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """upsert records based on a unique identifier"""
        return self._upload_file(
            Operation.upsert,
            csv_file=csv_file,
            records=_convert_dict_to_csv(
                records,
                column_delimiter=column_delimiter,
                line_ending=line_ending,
                quoting=quoting
                ),
            batch_size=batch_size,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            external_id_field=external_id_field,
            wait=wait,
            )

    def update(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            batch_size: Optional[int] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """update records"""
        return self._upload_file(
            Operation.update,
            csv_file=csv_file,
            records=_convert_dict_to_csv(
                records,
                column_delimiter=column_delimiter,
                line_ending=line_ending,
                quoting=quoting
                ),
            batch_size=batch_size,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            wait=wait,
            )

    def hard_delete(
            self,
            csv_file: Optional[str] = None,
            records: Optional[List[Dict[str, str]]] = None,
            batch_size: Optional[int] = None,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            ) -> List[Dict[str, int]]:
        """hard delete records"""
        self._constrain_id_only(
            csv_file=csv_file,
            records=records,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
        )
        return self._upload_file(
            Operation.hard_delete,
            csv_file=csv_file,
            records=_convert_dict_to_csv(
                records,
                column_delimiter=column_delimiter,
                line_ending=line_ending
                ),
            batch_size=batch_size,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            wait=wait,
            )

    def query(
            self,
            query: str,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            wait: int = 5,
            ) -> Generator[Union[str, int], None, None]:
        """bulk 2.0 query

        Arguments:
        * query -- SOQL query
        * max_records -- max records to retrieve per batch, default 50000

        Returns:
        * locator  -- the locator for the next set of results
        * number_of_records -- the number of records in this set
        * records -- records in this set
        """
        res = self._client.create_job(
            Operation.query,
            query,
            column_delimiter,
            line_ending
            )
        job_id = res["id"]
        self._client.wait_for_job(job_id,
                                  True,
                                  wait
                                  )

        locator = "INIT"
        while locator:
            if locator == "INIT":
                locator = ""
            result = self._client.get_query_results(
                job_id,
                locator,
                max_records
                )
            locator = result["locator"]
            yield result["records"]

    def query_all(
            self,
            query: str,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            wait: int = 5,
            ) -> Generator[str, None, None]:
        """bulk 2.0 query_all

        Arguments:
        * query -- SOQL query
        * max_records -- max records to retrieve per batch, default 50000

        Returns:
        * locator  -- the locator for the next set of results
        * number_of_records -- the number of records in this set
        * records -- records in this set
        """
        res = self._client.create_job(
            Operation.query_all,
            query,
            column_delimiter,
            line_ending
            )
        job_id = res["id"]
        self._client.wait_for_job(job_id,
                                  True,
                                  wait
                                  )

        locator = "INIT"
        while locator:
            if locator == "INIT":
                locator = ""
            result = self._client.get_query_results(
                job_id,
                locator,
                max_records
                )
            locator = result["locator"]
            yield result["records"]

    def download(
            self,
            query: str,
            path: str,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            wait: int = 5,
            ) -> List[QueryResult]:
        """bulk 2.0 query stream to file, avoiding high memory usage

        Arguments:
        * query -- SOQL query
        * max_records -- max records to retrieve per batch, default 50000

        Returns:
        * locator  -- the locator for the next set of results
        * number_of_records -- the number of records in this set
        * file -- downloaded file
        """
        if not os.path.exists(path):
            raise SalesforceBulkV2LoadError(f"Path does not exist: {path}")

        res = self._client.create_job(
            Operation.query,
            query,
            column_delimiter,
            line_ending
            )
        job_id = res["id"]
        self._client.wait_for_job(job_id,
                                  True,
                                  wait
                                  )

        results = []
        locator = "INIT"
        while locator:
            if locator == "INIT":
                locator = ""
            result = self._client.download_job_data(
                path,
                job_id,
                locator,
                max_records
                )
            locator = result["locator"]
            results.append(result)
        return results

    def _start_resumable_download(
            self,
            query: str,
            path: str,
            state_dir: Optional[str] = None,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            chunk_size: int = DEFAULT_PAGE_CHUNK_SIZE,
            max_page_attempts: int = DEFAULT_MAX_PAGE_ATTEMPTS,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> ResumablePageDownloader:
        """Create the query job and open a durable page downloader."""
        if not os.path.exists(path):
            raise SalesforceBulkV2LoadError(f"Path does not exist: {path}")

        res = self._client.create_job(
            Operation.query,
            query,
            column_delimiter,
            line_ending
            )
        job_id = res["id"]
        self._client.wait_for_job(job_id,
                                  True,
                                  wait
                                  )
        if state_dir is None:
            state_dir = os.path.join(path, f".bulk2-resume-{job_id}")
        return ResumablePageDownloader(
            self._client,
            job_id,
            state_dir,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            max_records=max_records,
            chunk_size=chunk_size,
            max_page_attempts=max_page_attempts,
            version_header=version_header,
            on_event=on_event,
            )

    def iter_download_pages(
            self,
            query: str,
            path: str,
            state_dir: Optional[str] = None,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            chunk_size: int = DEFAULT_PAGE_CHUNK_SIZE,
            max_page_attempts: int = DEFAULT_MAX_PAGE_ATTEMPTS,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> Generator[PageReceipt, None, None]:
        """Bulk 2.0 query download with resumable, verified pages.

        Each yielded :class:`PageReceipt` has passed acceptance: the complete
        raw CSV was parsed with the batch's explicit UTF-8/delimiter/line
        ending/quoting configuration and its logical data-row count equals
        the service ``Sforce-NumberOfRecords``.  Receipts carry the raw
        byte file, per-record byte intervals, the confirmed record count
        and the next locator.  Truncated streams are re-fetched from the
        same locator and a byte-identical versioned prefix is appended to;
        prefix/version divergence invalidates the prefix and re-receives
        the position.

        State (manifest and one raw file per page) is kept under
        ``state_dir`` (default ``<path>/.bulk2-resume-<job_id>``); use
        :meth:`resume_download` to reopen it after a restart.
        """
        downloader = self._start_resumable_download(
            query,
            path,
            state_dir=state_dir,
            max_records=max_records,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            wait=wait,
            chunk_size=chunk_size,
            max_page_attempts=max_page_attempts,
            version_header=version_header,
            on_event=on_event,
            )
        yield from downloader.run()

    # Generator-style alias: ``for page in sf.bulk2.Contact.download_pages(
    # query, path)`` yields verified :class:`PageReceipt` objects.
    download_pages = iter_download_pages

    def download_resumable(
            self,
            query: str,
            path: str,
            state_dir: Optional[str] = None,
            max_records: int = DEFAULT_QUERY_PAGE_SIZE,
            column_delimiter: ColumnDelimiter = ColumnDelimiter.COMMA,
            line_ending: LineEnding = LineEnding.LF,
            quoting: int = csv.QUOTE_MINIMAL,
            wait: int = 5,
            chunk_size: int = DEFAULT_PAGE_CHUNK_SIZE,
            max_page_attempts: int = DEFAULT_MAX_PAGE_ATTEMPTS,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> List[PageReceipt]:
        """Run :meth:`iter_download_pages` to completion and return receipts."""
        return list(self.iter_download_pages(
            query,
            path,
            state_dir=state_dir,
            max_records=max_records,
            column_delimiter=column_delimiter,
            line_ending=line_ending,
            quoting=quoting,
            wait=wait,
            chunk_size=chunk_size,
            max_page_attempts=max_page_attempts,
            version_header=version_header,
            on_event=on_event,
            ))

    def download_verified(
            self,
            query: str,
            path: str,
            **kwargs: Any,
            ) -> List[PageReceipt]:
        """Alias for :meth:`download_resumable`."""
        return self.download_resumable(query, path, **kwargs)

    def resume_download(
            self,
            state_dir: str,
            *,
            chunk_size: Optional[int] = None,
            max_page_attempts: Optional[int] = None,
            version_header: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            ) -> ResumablePageDownloader:
        """Reopen a :meth:`download_resumable` state directory.

        The returned downloader can :meth:`~ResumablePageDownloader.verify_receipts`
        the already accepted pages from their raw bytes and then
        :meth:`~ResumablePageDownloader.run` from the recorded next locator.
        """
        return ResumablePageDownloader.load(
            state_dir,
            client=self._client,
            chunk_size=chunk_size,
            max_page_attempts=max_page_attempts,
            version_header=version_header,
            on_event=on_event,
            )

    def _retrieve_ingest_records(
            self,
            job_id: str,
            results_type: str,
            file: Optional[str] = None
            ) -> str:
        """Retrieve the results of an ingest job"""
        if not file:
            return self._client.get_ingest_results(job_id,
                                                   results_type
                                                   )
        self._client.download_ingest_results(file,
                                             job_id,
                                             results_type
                                             )
        return ""

    def get_failed_records(
            self,
            job_id: str,
            file: Optional[str] = None
            ) -> str:
        """Get failed record results

        Results Property:
            sf__Id:	[string] ID of the record
            sf__Error:	[Error]	Error code and message
            Fields from the original CSV request data:	various
        """
        return self._retrieve_ingest_records(job_id,
                                             ResultsType.failed,
                                             file
                                             )

    def get_unprocessed_records(
            self,
            job_id: str,
            file: Optional[str] = None
            ) -> str:
        """Get unprocessed record results

        Results Property:
            Fields from the original CSV request data:	[various]
        """
        return self._retrieve_ingest_records(
            job_id,
            ResultsType.unprocessed,
            file
            )

    def get_successful_records(
            self,
            job_id: str,
            file: Optional[str] = None
            ) -> str:
        """Get successful record results.

        Results Property:
            sf__Id:	[string] ID of the record
            sf__Created: [boolean] Indicates if the record was created
            Fields from the original CSV request data:	[various]
        """
        return self._retrieve_ingest_records(
            job_id,
            ResultsType.successful,
            file
            )

    def get_all_ingest_records(
            self,
            job_id: str,
            file: Optional[str] = None
            ) -> Dict[str, List[Any]]:
        """Get all ingest record results for job

        Results Property:
            sf__Id:	[string] ID of the record
            sf__Created: [boolean] Indicates if the record was created
            Fields from the original CSV request data:	[various]
            Fields: [various] Fields from the original CSV request data
        """
        successful_records = csv.DictReader(self.get_successful_records(
            job_id=job_id,
            file=file
            ).splitlines(),
                                            delimiter=',',
                                            lineterminator='\n', )
        failed_records = csv.DictReader(self.get_failed_records(
            job_id=job_id,
            file=file
            ).splitlines(),
                                        delimiter=',',
                                        lineterminator='\n', )
        unprocessed_records = csv.DictReader(self.get_unprocessed_records(
            job_id=job_id,
            file=file
            ).splitlines(),
                                             delimiter=',',
                                             lineterminator='\n', )
        return {
            'successfulRecords': list(successful_records),
            'failedRecords': list(failed_records),
            'unprocessedRecords': list(unprocessed_records)
            }


# Descriptive aliases for the resumable page-acceptance entry point.
Bulk2PageDownloader = ResumablePageDownloader
PageDownloader = ResumablePageDownloader
Bulk2PageReceipt = PageReceipt

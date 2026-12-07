"""
This module contains the XLSX extension to :class:`Table <agate.table.Table>`.
"""

import datetime
from collections import OrderedDict

import agate
import openpyxl

from agateexcel.formula_credentials import align_credentials, plan_data_rows, scan_sheet_evidence

NULL_TIME = datetime.time(0, 0, 0)

# Alternative keyword spellings accepted for the optional formula-credential
# read so callers can opt in with the vocabulary they prefer.
_CREDENTIAL_KEYWORDS = (
    'formula_credentials',
    'credentials',
    'with_credentials',
    'return_credentials',
    'credential',
    'credentials_mode',
    'formula_credential',
    'with_formula_credentials',
    'formula_evidence',
    'include_formula_credentials',
    'include_credentials',
    'collect_credentials',
)


def from_xlsx(cls, path, sheet=None, skip_lines=0, header=True, read_only=True,
              reset_dimensions=None, row_limit=None, formula_credentials=False, **kwargs):
    """
    Parse an XLSX file.

    :param path:
        Path to an XLSX file to load or a file-like object for one.
    :param sheet:
        The names or integer indices of the worksheets to load. If not specified
        then the "active" sheet will be used.
    :param skip_lines:
        The number of rows to skip from the top of the sheet. These are actual
        physical rows; the header row (when ``header`` is :code:`True`) is read
        separately after them.
    :param header:
        If :code:`True`, the first row after ``skip_lines`` is assumed to contain
        column names.
    :param read_only:
        If :code:`True`, the XLSX file is opened in read-only mode, to reduce
        memory consumption.
    :param reset_dimensions:
        If :code:`True`, do not trust the dimensions in the file's properties,
        and recalculate them based on the data in the file.
    :param row_limit:
        Limit how many actual data rows (after the skipped rows and optional
        header) will be read. :code:`0` yields an empty data table. Rows without
        a cached value still occupy their row; later source rows are never read
        to fill the quota.
    :param formula_credentials:
        If :code:`True`, also scan each physical worksheet's records once for
        formula wording, shared-formula indices/definitions/effective
        formulas and the cache actually written for every cell. The returned
        :class:`agate.Table <agate.table.Table>` carries a
        :attr:`~agate.table.Table.formula_credentials`
        :class:`~agateexcel.formula_credentials.SheetCredentials` object
        (one per loaded sheet when ``sheet`` is a sequence). Formulas are not
        executed and the table values remain exactly the cached agate values
        produced by the ordinary read.
    """
    if not isinstance(skip_lines, int):
        raise ValueError('skip_lines argument must be an int')

    # Allow the credential option under its common alternative names without
    # leaking it into agate.Table kwargs.
    credential_requested = bool(formula_credentials)
    for credential_key in _CREDENTIAL_KEYWORDS[1:]:
        if credential_key in kwargs:
            credential_requested = bool(kwargs.pop(credential_key))

    if hasattr(path, 'read'):
        f = path
    else:
        f = open(path, 'rb')

    book = openpyxl.load_workbook(f, read_only=read_only, data_only=True)

    multiple = agate.utils.issequence(sheet)
    if multiple:
        sheets = sheet
    else:
        sheets = [sheet]

    tables = OrderedDict()

    for i, sheet_selector in enumerate(sheets):
        selector = sheet_selector
        if isinstance(sheet_selector, str):
            try:
                worksheet = book[sheet_selector]
            except KeyError:
                f.close()
                raise
        elif isinstance(sheet_selector, int):
            try:
                worksheet = book.worksheets[sheet_selector]
            except IndexError:
                f.close()
                raise
        else:
            worksheet = book.active
            selector = None

        column_names = None
        rows = []
        row_cells = []

        if (
            read_only
            and (
                reset_dimensions
                or (
                    reset_dimensions is None
                    and worksheet.max_column == 1
                    and worksheet.max_row == 1
                )
            )
        ):
            try:
                worksheet.reset_dimensions()
                worksheet.calculate_dimension(force=True)
            # https://foss.heptapod.net/openpyxl/openpyxl/-/issues/2111
            except UnboundLocalError:
                pass

        if header:
            sheet_header = worksheet.iter_rows(min_row=1 + skip_lines, max_row=1 + skip_lines)
            column_names = [None if c.value is None else str(c.value) for row in sheet_header for c in row]

        first_data_row, last_data_row, requested_count = plan_data_rows(
            skip_lines, header, row_limit
        )

        if requested_count == 0:
            sheet_rows = ()
        elif row_limit is None:
            sheet_rows = worksheet.iter_rows(min_row=first_data_row)
        else:
            sheet_rows = worksheet.iter_rows(
                min_row=first_data_row, max_row=last_data_row
            )

        for row in sheet_rows:
            values = []
            row_cell_refs = []

            for c in row:
                value = c.value
                row_cell_refs.append(c)

                if value.__class__ is datetime.datetime:
                    # Handle default XLSX date as 00:00 time
                    if value.date() == datetime.date(1904, 1, 1) and not has_date_elements(c):
                        value = value.time()

                        value = normalize_datetime(value)
                    elif value.time() == NULL_TIME:
                        value = value.date()
                    else:
                        value = normalize_datetime(value)

                values.append(value)

            rows.append(values)
            row_cells.append(row_cell_refs)

        if 'column_names' in kwargs:
            if not header:
                column_names = kwargs['column_names']
            del kwargs['column_names']

        table = agate.Table(rows, column_names, **kwargs)

        if credential_requested:
            evidence = scan_sheet_evidence(path, sheet=selector)
            selected_rows = tuple(
                first_data_row + index for index in range(len(row_cells))
            )
            credentials = align_credentials(evidence, row_cells, selected_rows)
            table.formula_credentials = credentials
            table.credentials = credentials

        tables[worksheet.title] = table

    f.close()

    if multiple:
        return agate.MappedSequence(tables.values(), tables.keys())
    return tables.popitem()[1]


def read_xlsx_with_credentials(path, sheet=None, **kwargs):
    """
    Read an XLSX and return ``(table, credentials)``.

    For a single sheet selection ``credentials`` is the
    :class:`~agateexcel.formula_credentials.SheetCredentials` attached to the
    table.  When ``sheet`` is a sequence the first return value is the usual
    :class:`agate.MappedSequence` of tables and the second is an
    :class:`collections.OrderedDict` mapping sheet title to its credentials.

    All other arguments are forwarded to :func:`from_xlsx`; the credential
    scan is enabled automatically.
    """
    kwargs['formula_credentials'] = True
    result = from_xlsx(agate.Table, path, sheet=sheet, **kwargs)

    if agate.utils.issequence(sheet):
        credentials = OrderedDict(
            (table.title if hasattr(table, 'title') else name, table.formula_credentials)
            for name, table in result.items()
        )
        return result, credentials
    return result, result.formula_credentials


def normalize_datetime(dt):
    if dt.microsecond == 0:
        return dt

    ms = dt.microsecond

    if ms < 1000:
        return dt.replace(microsecond=0)
    if ms > 999000:
        return dt.replace(microsecond=0) + datetime.timedelta(seconds=1)

    return dt


def has_date_elements(cell):
    """
    Try to use formatting to determine if a cell contains only time info.

    See: http://office.microsoft.com/en-us/excel-help/number-format-codes-HP005198679.aspx
    """
    return 'd' in cell.number_format or 'y' in cell.number_format


agate.Table.from_xlsx = classmethod(from_xlsx)

"""Controlled-vocabulary conversion for enum variables.

This module transcribes enum variables between netCDF4/HDF5 files using an
approved catalogue of target codes.  The conversion table for a variable is
selected from three pieces of information:

* the source group the variable lives in,
* the short name of the committed enum type, and
* the original enum symbol stored in the data.

Enum types sharing a short name in different groups therefore never borrow
each other's table: a ``weather`` enum in one group is a different controlled
vocabulary than a ``weather`` enum in another group.

Explicit missing values (the source ``_FillValue``) are preserved as missing
values, while a raw code of zero that is a legal enum member stays valid data.
Symbols that have not been approved for a group/type combination are collected
with their real group, variable and the first cell they are read from, so that
processing can continue for the remaining variables.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .core import EnumType, File

__all__ = [
    "EnumCatalogue",
    "EnumConversion",
    "EnumConversionError",
    "EnumCodeRangeError",
    "EnumFillValueConflictError",
    "EnumTypeKey",
    "UnapprovedSymbol",
    "ConversionReport",
    "convert_enum_variable",
    "convert_file",
    "select_integer_dtype",
]


# Integer base types allowed for enum variables, narrowest first.  Unsigned
# types are preferred when every code is non-negative, signed types otherwise.
_UNSIGNED_INTEGER_DTYPES = (
    np.dtype("uint8"),
    np.dtype("uint16"),
    np.dtype("uint32"),
    np.dtype("uint64"),
)
_SIGNED_INTEGER_DTYPES = (
    np.dtype("int8"),
    np.dtype("int16"),
    np.dtype("int32"),
    np.dtype("int64"),
)


class EnumConversionError(ValueError):
    """Base class for enum catalogue and conversion errors."""


class EnumCodeRangeError(EnumConversionError):
    """Raised when codes cannot be represented by a supported integer dtype."""


class EnumFillValueConflictError(EnumConversionError):
    """Raised when a legal target code clashes with the missing code."""


@dataclass(frozen=True)
class EnumTypeKey:
    """Identifies a committed enum type within a file.

    Parameters
    ----------
    group : str
        Full HDF5 group path, e.g. ``"/ground"`` or ``"/"`` for the root.
    enum_type : str
        Short name of the committed enum type, e.g. ``"weather"``.
    """

    group: str
    enum_type: str

    @classmethod
    def from_variable(cls, variable):
        """Build the key for an open enum variable."""
        if not isinstance(variable.datatype, EnumType):
            raise EnumConversionError(
                f"variable {variable.name!r} does not use an enum dtype"
            )
        return cls(variable._parent._h5group.name, variable.datatype.name)


@dataclass(frozen=True)
class UnapprovedSymbol:
    """A legal source symbol without an approved target code.

    Parameters
    ----------
    group : str
        Full HDF5 group path of the source variable.
    variable : str
        Source variable name.
    symbol : str
        Source enum symbol that is not part of the approved catalogue.
    first_cell : tuple of int
        Index of the first cell (in variable order) where the symbol occurs.
    first_value : int
        Raw value read from that first cell.
    """

    group: str
    variable: str
    symbol: str
    first_cell: tuple
    first_value: int


@dataclass(frozen=True)
class EnumConversion:
    """Approved transcription for one :class:`EnumTypeKey`.

    Parameters
    ----------
    symbols : mapping of str to int
        Approved source symbol to target code mappings.  Only symbols listed
        here may be transcribed as valid data.
    fillvalue : int
        Target missing code.  It must not coincide with any legal target code.
    target_type_name : str, optional
        Name of the enum type committed to the target group.  Defaults to the
        source enum type name.
    missing_symbol : str
        Name under which the missing code is added to the target enum so that
        the fill value stays a valid enum member.  Defaults to ``"missing"``.
    dtype : numpy.dtype or None
        Integer base type to use.  When ``None`` the narrowest supported
        integer dtype that exactly represents every code is selected.
    """

    symbols: Mapping
    fillvalue: int
    target_type_name: Optional[str] = None
    missing_symbol: str = "missing"
    dtype: Optional[np.dtype] = None


@dataclass
class ConversionReport:
    """Outcome of a conversion run."""

    written: list = field(default_factory=list)
    unapproved: list = field(default_factory=list)
    dtypes: dict = field(default_factory=dict)

    @property
    def rejected_variables(self):
        """Unique ``(group, variable)`` pairs that were not delivered."""
        return sorted({(item.group, item.variable) for item in self.unapproved})


def select_integer_dtype(codes, dtype=None):
    """Return a supported integer dtype exactly representing every code.

    Parameters
    ----------
    codes : iterable of int
        Target codes, including the missing code.
    dtype : numpy dtype-like or None
        If given, every code must fit exactly into this dtype, otherwise
        :class:`EnumCodeRangeError` is raised.  If ``None`` the narrowest
        supported signed or unsigned integer dtype is returned.

    Returns
    -------
    numpy.dtype
    """
    codes = [int(code) for code in codes]
    if not codes:
        raise EnumConversionError("at least one code is required")

    if dtype is not None:
        dtype = np.dtype(dtype)
        if dtype.kind not in ("i", "u"):
            raise EnumCodeRangeError(
                f"enum base type must be an integer dtype, got {dtype!r}"
            )
        info = np.iinfo(dtype)
        for code in codes:
            if not info.min <= code <= info.max:
                raise EnumCodeRangeError(
                    f"code {code} cannot be represented exactly by {dtype!r} "
                    f"(range {info.min}..{info.max})"
                )
        return dtype

    candidates = (
        _UNSIGNED_INTEGER_DTYPES if min(codes) >= 0 else _SIGNED_INTEGER_DTYPES
    )
    for candidate in candidates:
        info = np.iinfo(candidate)
        if all(info.min <= code <= info.max for code in codes):
            return candidate
    raise EnumCodeRangeError(
        f"none of the supported integer dtypes can represent codes {codes!r}"
    )


def _validate_conversion(conversion):
    """Validate a single conversion and return the base dtype to use."""
    symbols = dict(conversion.symbols)
    if not symbols:
        raise EnumConversionError("an approved conversion needs at least one symbol")
    if any(not isinstance(name, str) for name in symbols):
        raise EnumConversionError("enum symbol names must be strings")
    if conversion.missing_symbol in symbols:
        raise EnumConversionError(
            f"missing symbol {conversion.missing_symbol!r} clashes with an "
            "approved symbol name"
        )

    legal_codes = [int(code) for code in symbols.values()]
    if len(set(legal_codes)) != len(legal_codes):
        raise EnumConversionError(
            f"target codes in {symbols!r} must be unique, distinct source "
            "symbols cannot share a target code"
        )

    fillvalue = int(conversion.fillvalue)
    if fillvalue in legal_codes:
        conflict = next(
            name for name, code in symbols.items() if int(code) == fillvalue
        )
        raise EnumFillValueConflictError(
            f"missing code {fillvalue} clashes with legal target code of "
            f"symbol {conflict!r}; refusing to commit the enum type"
        )

    return select_integer_dtype(legal_codes + [fillvalue], conversion.dtype)


class EnumCatalogue:
    """Approved conversions keyed by :class:`EnumTypeKey`.

    Every entry is validated when it is added, i.e. before any data are
    committed, so that unrepresentable codes and fill value conflicts reject
    the run up front.
    """

    def __init__(self, conversions=None):
        self._conversions = {}
        self._dtypes = {}
        for key, conversion in (conversions or {}).items():
            self.add(key, conversion)

    def add(self, key, conversion):
        """Validate and register a conversion."""
        if not isinstance(key, EnumTypeKey):
            key = EnumTypeKey(*key)
        dtype = _validate_conversion(conversion)
        self._conversions[key] = conversion
        self._dtypes[key] = dtype
        return self

    def validate(self):
        """Re-validate every entry and return the selected base dtypes."""
        for key, conversion in self._conversions.items():
            self._dtypes[key] = _validate_conversion(conversion)
        return dict(self._dtypes)

    def dtype_for(self, key):
        """Return the validated integer base dtype for ``key``."""
        return self._dtypes[self._key(key)]

    def get(self, key, default=None):
        return self._conversions.get(self._key(key), default)

    def __getitem__(self, key):
        return self._conversions[self._key(key)]

    def __contains__(self, key):
        return self._key(key) in self._conversions

    def __len__(self):
        return len(self._conversions)

    @staticmethod
    def _key(key):
        return key if isinstance(key, EnumTypeKey) else EnumTypeKey(*key)


def _ensure_dimensions(target_group, source_variable):
    """Create fixed/unlimited dimensions of a source variable on the target."""
    source_dimensions = source_variable._parent._all_dimensions
    for dimension_name in source_variable.dimensions:
        if dimension_name in target_group.dimensions:
            continue
        source_dimension = source_dimensions[dimension_name]
        size = None if source_dimension.isunlimited() else source_dimension.size
        target_group.dimensions[dimension_name] = size


def _require_group(root, path):
    group = root
    for part in [segment for segment in path.split("/") if segment]:
        try:
            group = group[part]
        except KeyError:
            group = group.create_group(part)
    return group


def _short_name(variable):
    """Return the variable name without its group path."""
    return variable.name.rsplit("/", 1)[-1]


def _scan_variable(source_variable, conversion):
    """Scan a variable and transcribe its cells against an approved table.

    Returns ``(target_values, unapproved)`` where ``unapproved`` lists one
    :class:`UnapprovedSymbol` per distinct symbol lacking an approval (with
    the first cell it is read from).  ``conversion`` may be ``None``, in which
    case every symbol present is reported and ``target_values`` is ``None``.
    """
    source_enum = source_variable.datatype.enum_dict
    code_to_symbol = {int(code): symbol for symbol, code in source_enum.items()}
    raw = np.asarray(source_variable[...])
    source_fillvalue = source_variable.attrs.get("_FillValue", None)
    if source_fillvalue is not None:
        source_fillvalue = int(source_fillvalue)

    if conversion is None:
        target_values = None
    else:
        dtype = select_integer_dtype(
            list(conversion.symbols.values()) + [conversion.fillvalue],
            conversion.dtype,
        )
        target_values = np.empty(raw.size, dtype=dtype)

    unapproved = []
    seen_symbols = set()
    for flat_index, raw_code in enumerate(raw.reshape(-1).tolist()):
        raw_code = int(raw_code)
        # Explicit missing values stay missing, regardless of the raw code.
        if source_fillvalue is not None and raw_code == source_fillvalue:
            if conversion is not None:
                target_values[flat_index] = conversion.fillvalue
            continue
        symbol = code_to_symbol.get(raw_code, f"<unknown code {raw_code}>")
        if conversion is None or symbol not in conversion.symbols:
            if symbol not in seen_symbols:
                seen_symbols.add(symbol)
                first_cell = tuple(
                    int(index)
                    for index in np.unravel_index(flat_index, raw.shape)
                )
                unapproved.append(
                    UnapprovedSymbol(
                        group=source_variable._parent._h5group.name,
                        variable=_short_name(source_variable),
                        symbol=symbol,
                        first_cell=first_cell,
                        first_value=int(raw.reshape(-1)[flat_index]),
                    )
                )
            continue
        target_values[flat_index] = conversion.symbols[symbol]

    if conversion is None:
        return None, unapproved
    return target_values.reshape(raw.shape), unapproved


def convert_enum_variable(source_variable, target_root, conversion, report=None):
    """Transcribe one enum variable according to an approved conversion.

    Parameters
    ----------
    source_variable : h5netcdf.Variable
        Open enum variable in the source file.
    target_root : h5netcdf.File or h5netcdf.Group
        Writable target the variable is delivered to.
    conversion : EnumConversion
        Approved transcription for the variable's group and enum type.
    report : ConversionReport, optional
        Report collecting delivered variables and unapproved symbols.

    Returns
    -------
    h5netcdf.Variable or None
        The created target variable, or ``None`` when the source variable was
        rejected because it contains unapproved symbols.
    """
    if report is None:
        report = ConversionReport()

    if not isinstance(source_variable.datatype, EnumType):
        raise EnumConversionError(
            f"variable {source_variable.name!r} is not an enum variable"
        )

    source_group_path = source_variable._parent._h5group.name
    key = EnumTypeKey.from_variable(source_variable)
    target_values, unapproved = _scan_variable(source_variable, conversion)
    report.unapproved.extend(unapproved)
    if conversion is None or unapproved:
        # The variable is not delivered, but the caller keeps processing the
        # remaining variables independently.
        return None

    dtype = select_integer_dtype(
        list(conversion.symbols.values()) + [conversion.fillvalue],
        conversion.dtype,
    )
    target_group = _require_group(target_root, source_group_path)
    _ensure_dimensions(target_group, source_variable)

    type_name = conversion.target_type_name or source_variable.datatype.name
    if type_name not in target_group.enumtypes:
        target_enum = dict(conversion.symbols)
        target_enum[conversion.missing_symbol] = int(conversion.fillvalue)
        target_group.create_enumtype(dtype, type_name, target_enum)
    enum_type = target_group.enumtypes[type_name]

    target_variable = target_group.create_variable(
        _short_name(source_variable),
        tuple(source_variable.dimensions),
        dtype=enum_type,
        fillvalue=int(conversion.fillvalue),
    )
    target_variable[...] = target_values

    report.written.append((source_group_path, _short_name(source_variable)))
    report.dtypes[key] = dtype
    return target_variable


def _iter_enum_variables(group):
    for variable in group.variables.values():
        if isinstance(variable.datatype, EnumType):
            yield variable
    for sub_group in group.groups.values():
        yield from _iter_enum_variables(sub_group)


def _convert_open_files(source, target, catalogue):
    # Fail before touching the target if any entry is invalid.
    catalogue.validate()
    report = ConversionReport()

    for variable in _iter_enum_variables(source):
        conversion = catalogue.get(EnumTypeKey.from_variable(variable))
        # A missing catalogue entry reports every symbol present and delivers
        # nothing for that variable, while other variables keep processing.
        convert_enum_variable(variable, target, conversion, report)

    return report


def convert_file(source, target, catalogue):
    """Convert every approved enum variable from ``source`` into ``target``.

    Parameters
    ----------
    source, target : path-like or open h5netcdf.File
        Source file opened for reading and target file opened for writing.
        Paths are opened and closed by this function.
    catalogue : EnumCatalogue
        Approved conversions.  Entries that cannot be represented by a
        supported integer dtype or whose missing code clashes with a legal
        target code raise before the target is modified.

    Returns
    -------
    ConversionReport
    """
    if isinstance(source, (str, os.PathLike)):
        # Reject invalid catalogues before creating or truncating the target.
        catalogue.validate()
        with File(source, "r") as source_file, File(target, "w") as target_file:
            return _convert_open_files(source_file, target_file, catalogue)
    return _convert_open_files(source, target, catalogue)

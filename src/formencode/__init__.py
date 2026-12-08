"""The formencode package"""

try:
    from importlib.metadata import version, PackageNotFoundError
except ImportError:  # Python < 3.8
    from pkg_resources import get_distribution
    from pkg_resources import DistributionNotFound as PackageNotFoundError

    def version(distribution_name):
        return get_distribution(distribution_name).version

from formencode.api import (
    NoDefault, Invalid, Validator, Identity,
    FancyValidator, is_empty, is_validator)
from formencode.schema import Schema
from formencode.compound import CompoundValidator, Any, All, Pipe
from formencode.foreach import ForEach
from formencode import validators
from formencode import national
from formencode.variabledecode import NestedVariables
from formencode import cellgrid
from formencode.cellgrid import (
    CellTrace, CellLedger, Correction, CorrectionResult, CellEntry,
    CellRecord, CellLocation, NameMapping, TranslatedErrors,
    AliasGroup, AliasReport, AliasControl, InspectionForm, CellForm,
    GridForm, FormOutcome, CellGridError, CellMemoryLimitExceeded,
    CorrectionConflict, parse_field_name, extract_field_names,
    decode_with_trace, traced_decode, translate_error_tree,
    render_with_cells, iter_error_leaves, estimate_object_memory,
    normalize_signature, MEMORY_LIMIT_8_MIB,
    CellMap, GridTrace, PositionMap, CellPositionMap, CellTracker,
    CellRegistry, GridLedger, CellVersionRegistry, CellGridForm,
    decode_cells, reposition_error_tree,
)

__all__ = [
    'NoDefault', 'Invalid', 'Validator', 'Identity', 'FancyValidator',
    'is_empty', 'is_validator',
    'Schema', 'CompoundValidator', 'Any', 'All', 'Pipe',
    'ForEach', 'validators', 'national', 'NestedVariables',
    'cellgrid',
    'CellTrace', 'CellLedger', 'Correction', 'CorrectionResult',
    'CellEntry', 'CellRecord', 'CellLocation', 'NameMapping',
    'TranslatedErrors', 'AliasGroup', 'AliasReport', 'AliasControl',
    'InspectionForm', 'CellForm', 'GridForm', 'FormOutcome',
    'CellGridError', 'CellMemoryLimitExceeded', 'CorrectionConflict',
    'parse_field_name', 'extract_field_names',
    'decode_with_trace', 'traced_decode', 'translate_error_tree',
    'render_with_cells', 'iter_error_leaves', 'estimate_object_memory',
    'normalize_signature', 'MEMORY_LIMIT_8_MIB',
    'CellMap', 'GridTrace', 'PositionMap', 'CellPositionMap',
    'CellTracker', 'CellRegistry', 'GridLedger',
    'CellVersionRegistry', 'CellGridForm', 'decode_cells',
    'reposition_error_tree',
    '__version__']

try:
    __version__ = version(__name__)
except PackageNotFoundError:  # package is not installed
    __version__ = 'local-test'

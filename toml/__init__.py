"""Python module which parses and emits TOML.

Released under the MIT license.
"""

from toml import encoder
from toml import decoder
from toml.dossier import (
    Conflict,
    DATE_LOCAL,
    DATE_OFFSET,
    DATE_ONLY,
    Dossier,
    FieldChange,
    FieldObservation,
    FieldValue,
    ProvenanceEntry,
    Reconstruction,
    ROOT_ENTITY,
    StagePermit,
    StageReceipt,
    StageVolume,
    STATUS_APPROVED,
    STATUS_CARRIED,
    STATUS_OBSERVED_UNSIGNED,
    STATUS_PERMITTED_UNOBSERVED,
    STATUS_SIGNED_UNPERMITTED,
    STATUS_VIOLATION,
    date_type_of,
    snapshot_data,
)

__version__ = "0.10.2"
_spec_ = "0.5.0"

load = decoder.load
loads = decoder.loads
TomlDecoder = decoder.TomlDecoder
TomlDecodeError = decoder.TomlDecodeError
TomlPreserveCommentDecoder = decoder.TomlPreserveCommentDecoder

dump = encoder.dump
dumps = encoder.dumps
TomlEncoder = encoder.TomlEncoder
TomlArraySeparatorEncoder = encoder.TomlArraySeparatorEncoder
TomlPreserveInlineDictEncoder = encoder.TomlPreserveInlineDictEncoder
TomlNumpyEncoder = encoder.TomlNumpyEncoder
TomlPreserveCommentEncoder = encoder.TomlPreserveCommentEncoder
TomlPathlibEncoder = encoder.TomlPathlibEncoder

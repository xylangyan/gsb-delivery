import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT_ENTITY = ...  # type: Tuple[str]
DATE_OFFSET = ...  # type: str
DATE_LOCAL = ...  # type: str
DATE_ONLY = ...  # type: str
TIME_ONLY = ...  # type: str

STATUS_CARRIED = ...  # type: str
STATUS_APPROVED = ...  # type: str
STATUS_OBSERVED_UNSIGNED = ...  # type: str
STATUS_SIGNED_UNPERMITTED = ...  # type: str
STATUS_PERMITTED_UNOBSERVED = ...  # type: str
STATUS_VIOLATION = ...  # type: str

def date_type_of(value: Any) -> Optional[str]: ...

class FieldValue(object):
    value = ...  # type: Any
    date_type = ...  # type: Optional[str]
    style = ...  # type: str
    def __init__(self, value: Any, date_type: Optional[str] = ...,
                 style: str = ...) -> None: ...

class FieldChange(object):
    stage = ...  # type: str
    entity = ...  # type: Tuple[str, ...]
    field = ...  # type: Tuple[str, ...]
    before = ...  # type: Any
    after = ...  # type: Any
    status = ...  # type: str
    sources = ...  # type: List[str]
    def __init__(self, stage: str, entity: Tuple[str, ...],
                 field: Tuple[str, ...], before: Any, after: Any,
                 status: str, sources: Optional[List[str]] = ...) -> None: ...

class ProvenanceEntry(object):
    stage = ...  # type: str
    value = ...  # type: Any
    date_type = ...  # type: Optional[str]
    source = ...  # type: str
    certain = ...  # type: bool

class Conflict(object):
    stage = ...  # type: str
    entity = ...  # type: Tuple[str, ...]
    field = ...  # type: Tuple[str, ...]
    sources = ...  # type: List[str]
    values = ...  # type: List[Any]

class StageVolume(object):
    name = ...  # type: str
    stage = ...  # type: str
    text = ...  # type: Optional[str]
    path = ...  # type: Optional[str]
    work_orders = ...  # type: List[str]
    inferred = ...  # type: bool
    label = ...  # type: str
    uncertain_fields = ...  # type: List[Tuple[Tuple[str, ...], Tuple[str, ...]]]
    def __init__(self, name: str, stage: str, text: Optional[str] = ...,
                 path: Optional[str] = ...,
                 work_orders: Optional[Sequence[str]] = ...,
                 inferred: bool = ..., label: Optional[str] = ...) -> None: ...
    def hold_data(self, data: Any) -> "StageVolume": ...
    def load(self, reader: Optional[Any] = ...) -> Any: ...
    def to_toml(self) -> str: ...
    def reopen(self) -> Any: ...

class FieldObservation(object):
    field = ...  # type: Tuple[str, ...]
    value = ...  # type: Any
    date_type = ...  # type: Optional[str]
    def __init__(self, field: Sequence[str], value: Any,
                 date_type: Optional[str] = ...) -> None: ...

class StageReceipt(object):
    receipt_id = ...  # type: str
    stage = ...  # type: str
    work_orders = ...  # type: List[str]
    suppliers = ...  # type: List[Any]
    observations = ...  # type: List[FieldObservation]
    signed = ...  # type: bool
    def __init__(self, receipt_id: str, stage: str,
                 work_orders: Sequence[str], suppliers: Sequence[Any],
                 observations: Sequence[FieldObservation],
                 signed: bool = ...) -> None: ...

class StagePermit(object):
    permit_id = ...  # type: str
    stage = ...  # type: str
    supplier = ...  # type: Tuple[str, ...]
    field = ...  # type: Tuple[str, ...]
    allow_from = ...  # type: Optional[List[Any]]
    allow_to = ...  # type: Optional[List[Any]]
    source = ...  # type: str
    def __init__(self, permit_id: str, stage: str,
                 supplier: Sequence[str], field: Sequence[str],
                 allow_from: Optional[Sequence[Any]] = ...,
                 allow_to: Optional[Sequence[Any]] = ...,
                 source: Optional[str] = ...) -> None: ...

def snapshot_data(data: Any) -> Dict[Tuple[str, ...], Any]: ...

class Reconstruction(object):
    stages = ...  # type: List[str]
    volumes = ...  # type: Dict[str, StageVolume]
    presumed_volumes = ...  # type: List[StageVolume]
    snapshots = ...  # type: Dict[str, Any]
    changes = ...  # type: List[FieldChange]
    provenance = ...  # type: Dict[Any, Any]
    uncertain = ...  # type: List[Any]
    conflicts = ...  # type: List[Conflict]
    interpretation_count = ...  # type: int
    load_count = ...  # type: int
    peak_volumes_held = ...  # type: int
    loaded_names = ...  # type: List[str]
    def get_change(self, stage: str, entity: Tuple[str, ...],
                   field: Sequence[str]) -> Optional[FieldChange]: ...
    def field_provenance(self, entity: Tuple[str, ...],
                         field: Sequence[str]) -> List[ProvenanceEntry]: ...
    def final_value(self, entity: Tuple[str, ...],
                    field: Sequence[str]) -> Optional[FieldValue]: ...
    def reopen(self, volume: StageVolume) -> Any: ...

class Dossier(object):
    load_count = ...  # type: int
    held_names = ...  # type: List[str]
    peak_held = ...  # type: int
    def __init__(self, stages: Optional[Sequence[str]] = ...,
                 reader: Optional[Any] = ...,
                 streaming: bool = ...) -> None: ...
    def add_volume(self, volume: StageVolume) -> StageVolume: ...
    def add_receipt(self, receipt: StageReceipt) -> StageReceipt: ...
    def add_permit(self, permit: StagePermit) -> StagePermit: ...
    def review(self, work_order: str) -> "Dossier": ...
    def reconstruct(self) -> Reconstruction: ...

def main(argv: Optional[Sequence[str]] = ...) -> int: ...

from collections import namedtuple

from .query import LayoutVersionError


class UnapprovedOriginError(Exception):
  pass


class StaleEvidenceError(Exception):
  pass


Approval = namedtuple('Approval', ['source', 'sheet_id', 'name', 'part',
                                    'version', 'labels', 'columns'])
EvidenceRecord = namedtuple('EvidenceRecord', [
  'source', 'sheet', 'sheet_id', 'address', 'row', 'column', 'kind',
  'formula', 'version', 'approved_version', 'status', 'value', 'blank',
  'revision'])


KIND_MAP = {
  'number': 'constant',
  'bool': 'constant',
  'string': 'constant',
  'error': 'error',
  'formula_number': 'formula-cache',
  'formula_bool': 'formula-cache',
  'formula_string': 'formula-cache',
  'formula_error': 'formula-error-cache',
  'blank': 'stored-blank',
  None: 'missing',
}


class ApprovalLedger(object):
  """Approved header versions and physical-to-business column mappings.

  A ledger can be snapshotted to plain JSON and replayed later.  Evidence
  registered after a correction, and evidence from another workbook, is never
  retroactively approved.
  """

  def __init__(self, approvals=None, workbook=None):
    self._approvals = {}
    self._workbook = workbook
    self._registered = {}
    for approval in approvals or []:
      self.register(approval)

  @classmethod
  def from_dict(cls, data, workbook=None):
    if not isinstance(data, dict):
      raise TypeError('approval ledger must be a mapping')
    return cls(data.get('approvals', []), workbook=workbook)

  def register(self, approval):
    if not isinstance(approval, Approval):
      approval = Approval(**approval)
    self._approvals[(approval.source, approval.sheet_id,
                     approval.version)] = approval
    return approval

  def approval_for(self, identity, version):
    return self._approvals.get((identity.source, identity.sheet_id, version))

  def snapshot(self):
    return {'approvals': [dict(value._asdict()) for value in
                          sorted(self._approvals.values(),
                                 key=lambda value: (str(value.source),
                                                    str(value.sheet_id),
                                                    value.version))]}

  def to_dict(self):
    return self.snapshot()

  def verify(self, sheet, version=None, approved_version=None):
    identity = sheet.sheet_identity()
    if version is None:
      version = sheet.layout.version if sheet.layout else approved_version
    approval = self.approval_for(identity, version)
    if approval is None:
      raise LayoutVersionError(
        'header version {} is not approved for {}'.format(version,
                                                          identity.name))
    return approval

  def replay(self, sheet):
    return self.verify(sheet)

  def audit(self, sheet, r1, c1, r2, c2, layout=None, approved_version=None):
    identity = sheet.sheet_identity()
    version = layout.version if layout is not None else approved_version
    approval = self.approval_for(identity, version)
    records = []
    for row in sheet.row_index():
      if row < r1 or row > r2:
        continue
      for cell in sheet.cells(row, c1, row, c2):
        status = 'unapproved'
        if approval is not None:
          if cell.revision is not None and approval.part == identity.part:
            status = 'verified' if cell.approved_version == version else 'stale'
          else:
            status = 'verified' if cell.approved_version == version else 'stale'
        records.append(EvidenceRecord(identity.source, identity.name,
                                      identity.sheet_id, cell.address, cell.r,
                                      cell.c, KIND_MAP.get(cell.kind,
                                                           'unknown'),
                                      cell.formula, version,
                                      cell.approved_version, status, cell.v,
                                      cell.is_blank, cell.revision))
    return records


def make_approval(source, sheet_id, version, labels, columns=None, name=None,
                  part=None):
  return Approval(source, sheet_id, name, part, version, list(labels),
                  dict(columns or {}))


def evidence_kind(cell):
  return KIND_MAP.get(cell.kind, 'unknown')

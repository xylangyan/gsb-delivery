"""Top-level alias for :mod:`ply.receipt` (称重机收件器)."""

from ply.receipt import *  # noqa: F401,F403
from ply.receipt import (  # noqa: F401
    Span, Marker, Record, ErrorReceipt, Outcome,
    RollProgress, BranchSnapshot, Roll, Branch, Recorder, ReceiptReceiver,
    Receiver, WeighingReceiver, WeightReceiver, RollReceiver,
    RecordReceiver, ReceiptEngine, Inbox, WeighingMachineReceiver,
    parse_record, parse_record_text, story_scenario, main,
)

__all__ = getattr(__import__("ply.receipt", fromlist=["__all__"]), "__all__")

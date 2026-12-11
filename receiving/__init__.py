"""TTP-based receiving ticket aggregation, subgroup attribution and acceptance."""

from .model import AcceptanceReceipt, CheckGroup, DetailEntry, Ticket
from .pipeline import ReceivingDesk, TicketIncoming, parse_ticket
from .scenario import ScenarioReport, run_scenario

__all__ = [
    "AcceptanceReceipt",
    "CheckGroup",
    "DetailEntry",
    "ReceivingDesk",
    "ScenarioReport",
    "Ticket",
    "TicketIncoming",
    "parse_ticket",
    "run_scenario",
]

__version__ = "1.0.0"

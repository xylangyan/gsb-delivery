# -*- coding: utf-8 -*-
"""Scheduling service over sparse legacy records, built on parsedatetime."""
from .calendar_rules import ANCHOR, CLAMPED, CONVENTIONS
from .parsing import parse_date
from .service import QueryResult, SchedulingService

__all__ = [
    'ANCHOR',
    'CLAMPED',
    'CONVENTIONS',
    'QueryResult',
    'SchedulingService',
    'parse_date',
]

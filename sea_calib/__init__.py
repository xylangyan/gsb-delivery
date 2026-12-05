"""Calibration-board selection along a straight survey segment.

The package implements the directory/cold-store workflow described in the
GSB1109-PERSONAL-60076 task:

* an R-tree directory stores axis-aligned bounding boxes keyed by local board
  numbers;
* each board's real calibration coordinate is read from a cold store using
  its original number;
* each board may be approved only on a parameter interval, with explicit
  endpoint inclusion;
* selection at a station is the approved board with the nearest actual
  Euclidean coordinate, ties broken by original number;
* bounding boxes are used only as provable distance lower bounds, so cold
  objects are not fetched when the bound cannot change the decision;
* unreadable cold objects produce explicit undecided ranges instead of
  guesses.
"""

from .model import Approval, BoardRecord, Segment, SurveySpec
from .runner import run_profile

__all__ = [
    "Approval",
    "BoardRecord",
    "Segment",
    "SurveySpec",
    "run_profile",
]

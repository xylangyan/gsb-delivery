"""Root-level convenience alias for the receiving-station deliverable.

The canonical implementation lives in the ``receiving_station`` package
(see ``receiving_station/README.md`` and ``tests/test_receiving_station.py``).
This module re-exports the public API so verification probes can use either::

    from receiving_station import ReceivingStation, WorkOrder, Receipt
    from station import ReceivingStation, WorkOrder, Receipt
"""

from receiving_station import *  # noqa: F401,F403
from receiving_station import (  # noqa: F401
    Delivery,
    HistoryStore,
    MAX_ACTIVE_ORDERS,
    PipelineRunner,
    Receipt,
    ReceiptDisposition,
    ReceivingStation,
    SourceCabinet,
    WorkOrder,
    run_canonical_demo,
    run_growth_probe,
)

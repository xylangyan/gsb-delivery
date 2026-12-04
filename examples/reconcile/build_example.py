"""Build the example original ODS used by handover.json.

The example intentionally writes both cells through pyexcel-ods3's native
writer, so they become ODS ``time`` cells with no distinction between
the on-machine start and the occupancy duration.
"""
import datetime

from pyexcel_ods3 import save_data

rows = [
    ["order_id", "first_cell", "second_cell"],
    ["A", datetime.time(1, 0), datetime.timedelta(hours=2)],
    ["B", datetime.time(0, 0), datetime.timedelta(hours=2)],
    ["A2", datetime.time(1, 0), datetime.timedelta(hours=2)],
    ["C", datetime.time(23, 0), datetime.timedelta(hours=2)],
    ["D", datetime.time(0, 0), datetime.timedelta(hours=2)],
]

if __name__ == "__main__":
    save_data("old.ods", {"orders": rows})

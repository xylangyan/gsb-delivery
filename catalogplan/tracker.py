"""Counts how many times original volume bodies are read.

The read budget for a cold run of a naming plan is: at most one full body
read per volume, plus a 10% margin. Every read of an original file made by
the planner goes through this tracker so the plan can report verifiable
read statistics.
"""

import math


class ReadTracker:
    def __init__(self):
        self.reads = 0
        self.bytes_read = 0
        self.per_file = {}

    def read_bytes(self, path):
        with open(path, 'rb') as handle:
            data = handle.read()
        self.reads += 1
        self.bytes_read += len(data)
        self.per_file[path] = self.per_file.get(path, 0) + 1
        return data

    @staticmethod
    def budget(volume_count):
        """Maximum allowed body reads for `volume_count` volumes."""
        return int(math.ceil(volume_count * 1.1))

    def within_budget(self, volume_count):
        return self.reads <= self.budget(volume_count)

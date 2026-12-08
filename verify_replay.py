# -*- coding: utf-8 -*-
"""Process entry point for an independent full replay."""

import pickle
import sys

from edn_format.intake import _replay_worker


if __name__ == '__main__':
    _replay_worker(sys.argv[1], sys.argv[2])

#!/usr/bin/env python
"""Command-line entry point for the reindex ledger.

Usage:
    python scripts/reindex_ledger.py task.json [--old K ...] [--new J ...]
    python scripts/reindex_ledger.py --sample
"""

import sys

from tiktoken.reindex_ledger import main

if __name__ == "__main__":
    sys.exit(main())

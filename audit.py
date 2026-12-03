#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Root convenience entry for the edition-relation audit CLI.

Usage:
    python audit.py pair 9780826497529 9780201616224 --ledger sample
    python audit.py roster --ledger sample
    python audit.py selftest
"""

import sys

from edition_audit.cli import main

if __name__ == "__main__":
    sys.exit(main())

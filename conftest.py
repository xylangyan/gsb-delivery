import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
for _path in (SRC, ROOT):
    if os.path.isdir(_path) and _path not in sys.path:
        sys.path.insert(0, _path)

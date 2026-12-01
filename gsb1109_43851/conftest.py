"""确保从任意目录运行 pytest 时都能导入本目录的 audit 与工作区的 redbird。"""

import sys
from pathlib import Path

TASK_DIR = Path(__file__).resolve().parent
WORKSPACE = TASK_DIR.parent
for path in (str(TASK_DIR), str(WORKSPACE)):
    if path not in sys.path:
        sys.path.insert(0, path)
